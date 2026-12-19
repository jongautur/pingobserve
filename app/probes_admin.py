# SPDX-License-Identifier: AGPL-3.0-or-later
"""Managing probes (measuring locations), and noticing when one goes silent.

A remote probe is the same image run as ``python -m app probe`` somewhere else, given
PROBE_SERVER_URL and the token made here (push mode, the default: the probe calls the server over
HTTPS). Where the probe can't reach the server, set a pull URL instead: the server then calls
the probe, which listens with PROBE_LISTEN and checks PROBE_PULL_SECRET (see app/pull.py).
"""

import logging
import secrets
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import audit, db, outbox
from .config import settings
from .i18n import N_, _
from .probes import valid_host
from .security import hash_token
from .web import admin_user, flash, render

log = logging.getLogger(__name__)
router = APIRouter()

OFFLINE_AFTER = timedelta(minutes=2)
OFFLINE_BODY = N_(
    "The probe {name} hasn't been heard from since {time}. Its monitors are not measured from there until it is back.\n\n{url}"  # noqa: E501
)
NAME_MAX = 40


def new_token() -> str:
    return "po_" + secrets.token_urlsafe(32)


def is_online(p: dict, now: datetime | None = None) -> bool:
    now = now or datetime.now(UTC)
    return bool(p["last_seen"] and now - p["last_seen"] < OFFLINE_AFTER)


def list_probes(c) -> list[dict]:
    return c.execute(
        """SELECT p.*, (SELECT count(*) FROM monitors m WHERE p.id = ANY(m.probe_ids) AND m.enabled) AS monitors
           FROM probes p ORDER BY p.id"""
    ).fetchall()


def _notify_admins(c, subject: str, body: str) -> None:
    emails = [r["email"] for r in c.execute("SELECT email FROM users WHERE is_admin AND NOT disabled AND email <> ''")]
    outbox.enqueue(c, emails, subject, body)
    for ch in c.execute("SELECT * FROM channels WHERE enabled AND all_monitors").fetchall():
        outbox.enqueue(c, [], subject, body, channel=ch, payload={"event": "probe", "subject": subject, "body": body})


def check_offline(c, now: datetime | None = None) -> int:
    """Tell admins once when an enabled remote probe that has reported before goes silent, and
    when it comes back. Returns how many changed."""
    now = now or datetime.now(UTC)
    changed = 0
    for p in c.execute("SELECT * FROM probes WHERE enabled AND id <> 1 AND last_seen IS NOT NULL").fetchall():
        online = is_online(p, now)
        if not online and not p["offline_notified"]:
            log.warning("Probe %s is offline (last seen %s)", p["name"], p["last_seen"].isoformat())
            _notify_admins(
                c,
                _("[Ping Observe] Probe {name} is offline", name=p["name"]),
                _(OFFLINE_BODY, name=p["name"],
                  time=p["last_seen"].astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M %Z"),
                  url=f"{settings.base_url}/settings/probes"),
            )  # fmt: skip
            c.execute("UPDATE probes SET offline_notified = TRUE WHERE id = %s", (p["id"],))
            changed += 1
        elif online and p["offline_notified"]:
            log.info("Probe %s is back", p["name"])
            _notify_admins(c, _("[Ping Observe] Probe {name} is back", name=p["name"]),
                           _("The probe {name} is reporting again.", name=p["name"]))  # fmt: skip
            c.execute("UPDATE probes SET offline_notified = FALSE WHERE id = %s", (p["id"],))
            changed += 1
    return changed


def _parse(form) -> tuple[dict, list[str]]:
    d = {
        "name": (form.get("name") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "pull_url": (form.get("pull_url") or "").strip().rstrip("/"),
        "enabled": form.get("enabled") == "on",
    }
    errors = []
    if not d["name"] or len(d["name"]) > NAME_MAX or not valid_host(d["name"].replace(" ", "-")):
        errors.append(_("Give the probe a short name, e.g. rvk-1 or akureyri."))
    if d["pull_url"] and not d["pull_url"].startswith(("https://", "http://")):
        errors.append(_("The pull URL must start with https:// or http://."))
    return d, errors


@router.get("/settings/probes")
def probes_page(request: Request, user: dict = Depends(admin_user)):
    with db.conn() as c:
        rows = list_probes(c)
    return render(request, "probes.html", user, probes=rows, now=datetime.now(UTC), is_online=is_online,
                  new_secret=request.session.pop("new_probe_secret", None))  # fmt: skip


def _show_once(request: Request, name: str, token: str, pull_secret: str | None) -> None:
    request.session["new_probe_secret"] = {"name": name, "token": token, "pull_secret": pull_secret,
                                           "server": settings.base_url}  # fmt: skip


@router.post("/settings/probes")
async def probe_create(request: Request, user: dict = Depends(admin_user)):
    d, errors = _parse(await request.form())
    with db.conn() as c:
        if not errors and c.execute("SELECT 1 FROM probes WHERE lower(name) = lower(%s)", (d["name"],)).fetchone():
            errors.append(_("A probe with that name exists."))
        if errors:
            for e in errors:
                flash(request, e, "error")
            return RedirectResponse("/settings/probes", status_code=303)
        token = new_token()
        pull_secret = secrets.token_urlsafe(32) if d["pull_url"] else None
        c.execute(
            """INSERT INTO probes (name, description, kind, token_hash, pull_url, pull_secret, enabled)
               VALUES (%s, %s, 'remote', %s, %s, %s, TRUE)""",
            (d["name"], d["description"], hash_token(token), d["pull_url"], pull_secret),
        )
    _show_once(request, d["name"], token, pull_secret)
    audit.log(user, "create", "probe", None, d["name"])
    flash(request, _("Probe '{name}' added. Start it with the settings below.", name=d["name"]), "success")
    return RedirectResponse("/settings/probes", status_code=303)


def _get(c, pid: int) -> dict:
    p = c.execute("SELECT * FROM probes WHERE id = %s", (pid,)).fetchone()
    if p is None:
        raise HTTPException(404, "No such probe")
    return p


@router.post("/settings/probes/{pid}")
async def probe_update(request: Request, pid: int, user: dict = Depends(admin_user)):
    d, errors = _parse(await request.form())
    with db.conn() as c:
        p = _get(c, pid)
        if pid == 1:  # the built-in probe: only the description can change
            d |= {"name": p["name"], "pull_url": "", "enabled": True}
            errors = []
        if errors:
            for e in errors:
                flash(request, e, "error")
            return RedirectResponse("/settings/probes", status_code=303)
        pull_secret = p["pull_secret"] or (secrets.token_urlsafe(32) if d["pull_url"] else None)
        c.execute(
            """UPDATE probes SET name=%s, description=%s, pull_url=%s, pull_secret=%s, enabled=%s, pull_revision=0
               WHERE id=%s""",
            (d["name"], d["description"], d["pull_url"], pull_secret if d["pull_url"] else None, d["enabled"], pid),
        )
    if d["pull_url"] and not p["pull_secret"]:
        _show_once(request, d["name"], "", pull_secret)
    audit.log(user, "update", "probe", pid, d["name"])
    flash(request, _("Saved."), "success")
    return RedirectResponse("/settings/probes", status_code=303)


@router.post("/settings/probes/{pid}/token")
def probe_new_token(request: Request, pid: int, user: dict = Depends(admin_user)):
    if pid == 1:
        raise HTTPException(400, "The built-in probe's token follows SECRET_KEY")
    token = new_token()
    with db.conn() as c:
        p = _get(c, pid)
        pull_secret = secrets.token_urlsafe(32) if p["pull_url"] else None
        c.execute("UPDATE probes SET token_hash = %s, pull_secret = %s, pull_revision = 0 WHERE id = %s",
                  (hash_token(token), pull_secret, pid))  # fmt: skip
    _show_once(request, p["name"], token, pull_secret)
    audit.log(user, "new_token", "probe", pid, p["name"])
    flash(request, _("New token made; the old one stopped working."), "success")
    return RedirectResponse("/settings/probes", status_code=303)


@router.post("/settings/probes/{pid}/delete")
def probe_delete(request: Request, pid: int, user: dict = Depends(admin_user)):
    if pid == 1:
        raise HTTPException(400, "The built-in probe can't be deleted")
    with db.conn() as c:
        with c.transaction():
            p = _get(c, pid)
            # Monitors measured only from here fall back to the built-in probe.
            c.execute(
                """UPDATE monitors SET probe_ids = CASE WHEN probe_ids = ARRAY[%s]::smallint[] THEN '{1}'
                                                   ELSE array_remove(probe_ids, %s::smallint) END
                   WHERE %s = ANY(probe_ids)""",
                (pid, pid, pid),
            )
            c.execute("DELETE FROM probes WHERE id = %s", (pid,))
    audit.log(user, "delete", "probe", pid, p["name"])
    flash(request, _("Deleted '{name}'. Its measurements are kept.", name=p["name"]), "success")
    return RedirectResponse("/settings/probes", status_code=303)
