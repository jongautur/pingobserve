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

from . import __version__, db, mailer, netguard
from .i18n import _
from .mailer import parse_recipients
from .services import Invalid, NotFound, ServiceError
from .services import channels as service
from .web import admin_user, flash, render

log = logging.getLogger(__name__)
KINDS = service.KINDS

TIMEOUT = 10


# --------------------------------------------------------------------------- #
# Routing
# --------------------------------------------------------------------------- #
ROUTED = """(ch.all_monitors
              OR ch.tags && m.tags
              OR EXISTS (SELECT 1 FROM monitor_channels mc WHERE mc.channel_id = ch.id AND mc.monitor_id = m.id))"""


def for_monitor(c, m: dict) -> list[dict]:
    """Enabled channels that get this monitor's notifications at once (escalation channels wait, see
    app/alerts.py escalate())."""
    return c.execute(
        """SELECT * FROM channels ch
           WHERE enabled AND escalate_after_min IS NULL AND (
                 all_monitors
              OR tags && %s::text[]
              OR EXISTS (SELECT 1 FROM monitor_channels mc WHERE mc.channel_id = ch.id AND mc.monitor_id = %s))
           ORDER BY id""",
        (list(m.get("tags") or []), m["id"]),
    ).fetchall()


def escalation_for(c, m: dict) -> list[dict]:
    """Enabled escalation channels this monitor's alerts can escalate to."""
    return c.execute(
        f"""SELECT ch.* FROM channels ch, monitors m
            WHERE m.id = %s AND ch.enabled AND ch.escalate_after_min IS NOT NULL AND {ROUTED}
            ORDER BY ch.escalate_after_min, ch.id""",
        (m["id"],),
    ).fetchall()


def escalated_for(c, monitor_id: int, alert_since) -> list[dict]:
    """Enabled channels this alert was escalated to: they get its recovery too."""
    return c.execute(
        """SELECT ch.* FROM escalations e JOIN channels ch ON ch.id = e.channel_id
           WHERE ch.enabled AND e.monitor_id = %s AND e.alert_since = %s ORDER BY ch.id""",
        (monitor_id, alert_since),
    ).fetchall()


# --------------------------------------------------------------------------- #
# Senders (row = an outbox row joined with its channel's config)
# --------------------------------------------------------------------------- #
def _post(url: str, body: bytes, headers: dict) -> None:
    parts = urlparse(url)
    netguard.resolve_sync(parts.hostname or "", parts.port or 0)  # raises Refused: retried, then given up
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
    form = await request.form()
    try:
        with db.conn() as c:
            ch = service.create(c, user, form)
    except Invalid as exc:
        _flash(request, exc)
        d = service.parse_form(form)[0]
        return render(request, "channel_form.html", user, ch=d, kinds=KINDS, is_new=True, status_code=400)
    flash(request, _("Channel '{name}' created.", name=ch["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)


def _flash(request: Request, exc: ServiceError) -> None:
    for e in exc.errors:
        flash(request, e, "error")


def _get(cid: int) -> dict:
    try:
        with db.conn() as c:
            return service.get(c, cid)
    except NotFound:
        raise HTTPException(404, "Channel not found") from None


@router.get("/{cid}")
def channel_edit(request: Request, cid: int, user: dict = Depends(admin_user)):
    return render(request, "channel_form.html", user, ch=_get(cid), kinds=KINDS, is_new=False)


@router.post("/{cid}")
async def channel_update(request: Request, cid: int, user: dict = Depends(admin_user)):
    _get(cid)
    form = await request.form()
    try:
        with db.conn() as c:
            ch = service.update(c, user, cid, form)
    except Invalid as exc:
        _flash(request, exc)
        d = service.parse_form(form)[0]
        return render(
            request, "channel_form.html", user, ch=d | {"id": cid}, kinds=KINDS, is_new=False, status_code=400
        )
    flash(request, _("Channel '{name}' saved.", name=ch["name"]), "success")
    return RedirectResponse("/settings/channels", status_code=303)


@router.post("/{cid}/delete")
def channel_delete(request: Request, cid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            ch = service.delete(c, user, cid)
        flash(request, _("Deleted '{name}'.", name=ch["name"]), "success")
    except NotFound:
        pass
    return RedirectResponse("/settings/channels", status_code=303)


@router.post("/{cid}/test")
def channel_test(request: Request, cid: int, user: dict = Depends(admin_user)):
    _get(cid)
    try:
        with db.conn() as c:
            ch = service.send_test(c, user, cid)
        flash(request, _("Test message sent to '{name}'.", name=ch["name"]), "success")
    except ServiceError as exc:
        _flash(request, exc)
    return RedirectResponse("/settings/channels", status_code=303)
