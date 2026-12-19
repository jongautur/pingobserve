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

from . import db, outbox
from .config import settings
from .i18n import N_, _
from .services import Invalid, NotFound, ServiceError
from .services import probes as service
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
    try:
        with db.conn() as c:
            p, secret = service.create(c, user, await request.form())
    except Invalid as exc:
        _flash(request, exc)
        return RedirectResponse("/settings/probes", status_code=303)
    _show_once(request, p["name"], secret["token"], secret["pull_secret"])
    flash(request, _("Probe '{name}' added. Start it with the settings below.", name=p["name"]), "success")
    return RedirectResponse("/settings/probes", status_code=303)


def _flash(request: Request, exc: ServiceError) -> None:
    for e in exc.errors:
        flash(request, e, "error")


@router.post("/settings/probes/{pid}")
async def probe_update(request: Request, pid: int, user: dict = Depends(admin_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            p, pull_secret = service.update(c, user, pid, form)
    except NotFound:
        raise HTTPException(404, "No such probe") from None
    except Invalid as exc:
        _flash(request, exc)
        return RedirectResponse("/settings/probes", status_code=303)
    if pull_secret:
        _show_once(request, p["name"], "", pull_secret)
    flash(request, _("Saved."), "success")
    return RedirectResponse("/settings/probes", status_code=303)


@router.post("/settings/probes/{pid}/token")
def probe_new_token(request: Request, pid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            p, secret = service.new_token(c, user, pid)
    except NotFound:
        raise HTTPException(404, "No such probe") from None
    except Invalid as exc:
        raise HTTPException(400, exc.message) from None
    _show_once(request, p["name"], secret["token"], secret["pull_secret"])
    flash(request, _("New token made; the old one stopped working."), "success")
    return RedirectResponse("/settings/probes", status_code=303)


@router.post("/settings/probes/{pid}/delete")
def probe_delete(request: Request, pid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            p = service.delete(c, user, pid)
    except NotFound:
        raise HTTPException(404, "No such probe") from None
    except Invalid as exc:
        raise HTTPException(400, exc.message) from None
    flash(request, _("Deleted '{name}'. Its measurements are kept.", name=p["name"]), "success")
    return RedirectResponse("/settings/probes", status_code=303)
