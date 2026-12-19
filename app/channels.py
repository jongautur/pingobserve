# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notification channels: email lists, generic webhooks, Slack and Microsoft Teams.

A channel receives a monitor's notifications if it is set to get all of them, if the monitor
has one of the channel's tags, or if the channel was picked on the monitor itself. Messages are
queued in the outbox and sent by the core process; the channel's settings are read at send time,
so fixing a wrong URL also fixes the retries that are still waiting.
"""

import hashlib
import hmac
import json
import logging
from urllib.parse import urlparse

import httpx
from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse
from psycopg.types.json import Jsonb

from . import __version__, audit, db, mailer
from .i18n import N_, _
from .mailer import parse_recipients
from .monitor_form import parse_tags
from .web import admin_user, flash, render

log = logging.getLogger(__name__)

KINDS = {
    "email": N_("Email list"),
    "webhook": N_("Webhook (JSON)"),
    "slack": N_("Slack"),
    "teams": N_("Microsoft Teams"),
}
TIMEOUT = 10


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #
def for_monitor(c, m: dict) -> list[dict]:
    """Enabled channels that should receive this monitor's notifications."""
    return c.execute(
        """SELECT * FROM channels ch
           WHERE enabled AND (
                 all_monitors
              OR tags && %s::text[]
              OR EXISTS (SELECT 1 FROM monitor_channels mc WHERE mc.channel_id = ch.id AND mc.monitor_id = %s))
           ORDER BY id""",
        (list(m.get("tags") or []), m["id"]),
    ).fetchall()


# --------------------------------------------------------------------------- #
# Senders (row = an outbox row joined with its channel's config)
# --------------------------------------------------------------------------- #
def _post(url: str, body: bytes, headers: dict) -> None:
    r = httpx.post(
        url,
        content=body,
        headers={"Content-Type": "application/json", "User-Agent": f"PingObserve/{__version__}"} | headers,
        timeout=TIMEOUT,
    )
    r.raise_for_status()


def text_of(row: dict) -> str:
    return f"{row['subject']}\n\n{row['body']}".strip()


def send_webhook(row: dict) -> None:
    cfg = row["config"]
    body = json.dumps(row["payload"] or {"subject": row["subject"], "body": row["body"]}, default=str).encode()
    headers = {"X-PingObserve-Event": (row["payload"] or {}).get("event", "message")}
    if cfg.get("secret"):
        sig = hmac.new(cfg["secret"].encode(), body, hashlib.sha256).hexdigest()
        headers["X-PingObserve-Signature"] = f"sha256={sig}"
    _post(cfg["url"], body, headers)


def send_slack(row: dict) -> None:
    _post(row["config"]["url"], json.dumps({"text": f"*{row['subject']}*\n```{row['body'].strip()}```"}).encode(), {})


def send_teams(row: dict) -> None:
    """Teams 'Workflows' webhook (Post to a channel when a webhook request is received): an Adaptive Card."""
    card = {
        "type": "AdaptiveCard",
        "$schema": "http://adaptivecards.io/schemas/adaptive-card.json",
        "version": "1.4",
        "body": [
            {"type": "TextBlock", "text": row["subject"], "weight": "Bolder", "wrap": True},
            {"type": "TextBlock", "text": row["body"].strip(), "wrap": True, "fontType": "Monospace"},
        ],
    }
    msg = {
        "type": "message",
        "attachments": [{"contentType": "application/vnd.microsoft.card.adaptive", "content": card}],
    }
    _post(row["config"]["url"], json.dumps(msg).encode(), {})


def send_email(row: dict) -> None:
    to = row["recipients"] or parse_recipients((row.get("config") or {}).get("recipients", ""))
    mailer.deliver(to, row["subject"], row["body"])


SENDERS = {"email": send_email, "webhook": send_webhook, "slack": send_slack, "teams": send_teams}


# --------------------------------------------------------------------------- #
# Admin UI
# --------------------------------------------------------------------------- #
router = APIRouter(prefix="/settings/channels")


def _valid_url(url: str) -> bool:
    p = urlparse(url)
    return p.scheme in ("http", "https") and bool(p.hostname)


def parse_form(form) -> tuple[dict, list[str]]:
    kind = form.get("kind") or ""
    d = {
        "name": (form.get("name") or "").strip(),
        "kind": kind,
        "enabled": form.get("enabled") == "on",
        "all_monitors": form.get("all_monitors") == "on",
        "tags": parse_tags(form.get("tags") or ""),
        "config": {},
    }
    errors = []
    if not d["name"]:
        errors.append(_("Give the channel a name."))
    if kind not in KINDS:
        errors.append(_("Unknown channel type."))
    elif kind == "email":
        recipients = parse_recipients(form.get("recipients") or "")
        if not recipients or any("@" not in a for a in recipients):
            errors.append(_("List one or more email addresses."))
        d["config"] = {"recipients": ", ".join(recipients)}
    else:
        url = (form.get("url") or "").strip()
        if not _valid_url(url):
            errors.append(_("The webhook URL must start with http:// or https://."))
        d["config"] = {"url": url}
        if kind == "webhook" and (form.get("secret") or "").strip():
            d["config"]["secret"] = form.get("secret").strip()
    return d, errors


def _get(cid: int) -> dict:
    with db.conn() as c:
        ch = c.execute("SELECT * FROM channels WHERE id = %s", (cid,)).fetchone()
    if not ch:
        raise HTTPException(404, "Channel not found")
    return ch


@router.get("")
def channel_list(request: Request, user: dict = Depends(admin_user)):
    with db.conn() as c:
        channels = c.execute(
            """SELECT ch.*, (SELECT count(*) FROM monitor_channels mc WHERE mc.channel_id = ch.id) AS picked
               FROM channels ch ORDER BY name"""
        ).fetchall()
    return render(request, "channels.html", user, channels=channels, kinds=KINDS)


@router.get("/new")
def channel_new(request: Request, user: dict = Depends(admin_user)):
    ch = {"name": "", "kind": "email", "enabled": True, "all_monitors": False, "tags": [], "config": {}}
    return render(request, "channel_form.html", user, ch=ch, kinds=KINDS, is_new=True)


@router.post("/new")
async def channel_create(request: Request, user: dict = Depends(admin_user)):
    d, errors = parse_form(await request.form())
    if not errors:
        with db.conn() as c:
            if c.execute("SELECT 1 FROM channels WHERE name = %s", (d["name"],)).fetchone():
                errors.append(_("A channel with that name already exists."))
            else:
                c.execute(
                    """INSERT INTO channels (name, kind, config, enabled, all_monitors, tags)
                       VALUES (%(name)s, %(kind)s, %(config)s, %(enabled)s, %(all_monitors)s, %(tags)s)""",
                    d | {"config": Jsonb(d["config"])},
                )
    if errors:
        for e in errors:
            flash(request, e, "error")
        return render(request, "channel_form.html", user, ch=d, kinds=KINDS, is_new=True, status_code=400)
    audit.log(user, "create", "channel", None, d["name"])
    flash(request, _("Channel '{name}' created.", name=d["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)


@router.get("/{cid}")
def channel_edit(request: Request, cid: int, user: dict = Depends(admin_user)):
    return render(request, "channel_form.html", user, ch=_get(cid), kinds=KINDS, is_new=False)


@router.post("/{cid}")
async def channel_update(request: Request, cid: int, user: dict = Depends(admin_user)):
    old = _get(cid)
    form = await request.form()
    d, errors = parse_form(form)
    # An empty secret field keeps the stored secret, so editing doesn't need it typed again.
    if d["kind"] == "webhook" and not (form.get("secret") or "").strip() and old["config"].get("secret"):
        d["config"]["secret"] = old["config"]["secret"]
    if errors:
        for e in errors:
            flash(request, e, "error")
        return render(
            request, "channel_form.html", user, ch=d | {"id": cid}, kinds=KINDS, is_new=False, status_code=400
        )
    with db.conn() as c:
        c.execute(
            """UPDATE channels SET name=%(name)s, kind=%(kind)s, config=%(config)s, enabled=%(enabled)s,
                      all_monitors=%(all_monitors)s, tags=%(tags)s WHERE id=%(id)s""",
            d | {"config": Jsonb(d["config"]), "id": cid},
        )
    audit.log(user, "update", "channel", cid, d["name"])
    flash(request, _("Channel '{name}' saved.", name=d["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)


@router.post("/{cid}/delete")
def channel_delete(request: Request, cid: int, user: dict = Depends(admin_user)):
    with db.conn() as c:
        row = c.execute("DELETE FROM channels WHERE id = %s RETURNING name", (cid,)).fetchone()
    if row:
        audit.log(user, "delete", "channel", cid, row["name"])
        flash(request, _("Deleted '{name}'.", name=row["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)


@router.post("/{cid}/test")
def channel_test(request: Request, cid: int, user: dict = Depends(admin_user)):
    ch = _get(cid)
    subject = _("[Ping Observe] Test message")
    body = _("If you can read this, the channel '{name}' works.", name=ch["name"])
    row = {
        "subject": subject,
        "body": body,
        "recipients": [],
        "config": ch["config"],
        "payload": {"event": "test", "subject": subject, "body": body},
    }
    try:
        SENDERS[ch["kind"]](row)
    except mailer.MailNotConfigured:
        flash(request, _("SMTP isn't configured, so email can't be sent."), "error")
    except Exception as e:  # noqa: BLE001 – show the admin what went wrong
        flash(request, _("Sending failed: {error}", error=f"{type(e).__name__}: {e}"[:300]), "error")
    else:
        flash(request, _("Test message sent to '{name}'.", name=ch["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)
