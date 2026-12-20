# SPDX-License-Identifier: AGPL-3.0-or-later
"""Notification channels: create, change, delete, send a test. Delivery is in app/channels.py."""

from urllib.parse import urlparse

from psycopg.types.json import Jsonb

from .. import audit, mailer, netguard
from ..i18n import N_, _
from ..mailer import parse_recipients
from ..monitor_form import parse_tags
from . import Invalid, NotFound, ServiceError, as_form

KINDS = {
    "email": N_("Email list"),
    "webhook": N_("Webhook (JSON)"),
    "slack": N_("Slack"),
    "teams": N_("Microsoft Teams"),
}
COLUMNS = ("name", "kind", "config", "enabled", "all_monitors", "tags", "escalate_after_min")
MAX_ESCALATE_MIN = 7 * 24 * 60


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
        "escalate_after_min": None,
    }
    errors = []
    raw = (form.get("escalate_after_min") or "").strip()
    if raw not in ("", "0"):
        if not raw.isdigit() or not 1 <= int(raw) <= MAX_ESCALATE_MIN:
            errors.append(_("Escalate after: a whole number of minutes, 1 to {max}.", max=MAX_ESCALATE_MIN))
        else:
            d["escalate_after_min"] = int(raw)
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
        elif reason := netguard.refusal(urlparse(url).hostname or ""):
            errors.append(reason)
        d["config"] = {"url": url}
        if kind == "webhook" and (form.get("secret") or "").strip():
            d["config"]["secret"] = form.get("secret").strip()
    return d, errors


def get(c, cid: int) -> dict:
    ch = c.execute("SELECT * FROM channels WHERE id = %s", (cid,)).fetchone()
    if not ch:
        raise NotFound(_("No such channel."))
    return ch


def public(ch: dict) -> dict:
    """A channel for API output: the webhook signing secret is never shown, only whether one is set."""
    config = {k: v for k, v in (ch.get("config") or {}).items() if k != "secret"}
    if ch.get("kind") == "webhook":
        config["has_secret"] = bool((ch.get("config") or {}).get("secret"))
    return {k: ch[k] for k in ("id", *COLUMNS) if k in ch} | {"config": config}


def _valid(c, form, cid: int | None = None) -> dict:
    form = form if hasattr(form, "getlist") else as_form(dict(form))
    d, errors = parse_form(form)
    if not errors and c.execute("SELECT 1 FROM channels WHERE name = %s AND id IS DISTINCT FROM %s",
                                (d["name"], cid)).fetchone():  # fmt: skip
        errors.append(_("A channel with that name already exists."))
    if errors:
        raise Invalid(errors=errors)
    return d


def create(c, actor: dict, form) -> dict:
    with c.transaction():
        d = _valid(c, form)
        cid = c.execute(
            """INSERT INTO channels (name, kind, config, enabled, all_monitors, tags, escalate_after_min)
               VALUES (%(name)s, %(kind)s, %(config)s, %(enabled)s, %(all_monitors)s, %(tags)s, %(escalate_after_min)s)
               RETURNING id""",
            d | {"config": Jsonb(d["config"])},
        ).fetchone()["id"]
        audit.record(c, actor, "create", "channel", cid, d["name"])
        return get(c, cid)


def update(c, actor: dict, cid: int, form) -> dict:
    """An empty or missing secret keeps the stored one, so editing doesn't need it typed again."""
    with c.transaction():
        old = get(c, cid)
        d = _valid(c, form, cid)
        if d["kind"] == "webhook" and "secret" not in d["config"] and old["config"].get("secret"):
            d["config"]["secret"] = old["config"]["secret"]
        c.execute(
            """UPDATE channels SET name=%(name)s, kind=%(kind)s, config=%(config)s, enabled=%(enabled)s,
                      all_monitors=%(all_monitors)s, tags=%(tags)s, escalate_after_min=%(escalate_after_min)s
               WHERE id=%(id)s""",
            d | {"config": Jsonb(d["config"]), "id": cid},
        )
        changes = audit.diff(public(old), public(d), COLUMNS)  # without the secret
        audit.record(c, actor, "update", "channel", cid, d["name"], changes)
        return get(c, cid)


def delete(c, actor: dict, cid: int) -> dict:
    with c.transaction():
        ch = get(c, cid)
        c.execute("DELETE FROM channels WHERE id = %s", (cid,))
        audit.record(c, actor, "delete", "channel", cid, ch["name"])
        return ch


def send_test(c, actor: dict, cid: int) -> dict:
    """Send a test message through the channel now (not through the outbox), so a failure shows at once."""
    from .. import channels as delivery  # here: that module imports this one

    ch = get(c, cid)
    subject = _("[Ping Observe] Test message")
    body = _("If you can read this, the channel '{name}' works.", name=ch["name"])
    row = {"subject": subject, "body": body, "recipients": [], "config": ch["config"],
           "payload": {"event": "test", "subject": subject, "body": body}}  # fmt: skip
    try:
        delivery.SENDERS[ch["kind"]](row)
    except mailer.MailNotConfigured:
        raise ServiceError(_("SMTP isn't configured, so email can't be sent.")) from None
    except Exception as e:  # noqa: BLE001 – show the admin what went wrong
        raise ServiceError(_("Sending failed: {error}", error=f"{type(e).__name__}: {e}"[:300])) from None
    return ch
