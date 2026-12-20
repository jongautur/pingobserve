# SPDX-License-Identifier: AGPL-3.0-or-later
"""Host pages: add a host with several checks, see them together, and act on all of them."""

from datetime import UTC, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import db
from .i18n import _
from .services import Invalid, NotFound, ServiceError
from .services import hosts as service
from .web import current_user, flash, render

router = APIRouter(prefix="/hosts")

EMPTY = {"name": "", "address": "", "tags": [], "notes": ""}
# What "Add host" ticks by default: ping, and nothing that might not answer.
NEW_CHECKS = {"ping": True, "ports": "", "https": False, "certificate": False}


def _flash(request: Request, exc: ServiceError) -> None:
    for e in exc.errors or [exc.message]:
        flash(request, e, "error")


def _ports(text: str) -> list[int]:
    ports = []
    for part in (text or "").replace(";", ",").replace(" ", ",").split(","):
        if part.strip():
            if not part.strip().isdigit() or not 1 <= int(part) <= 65535:
                raise Invalid(_("Ports are numbers from 1 to 65535, separated by commas."))
            ports.append(int(part))
    return sorted(set(ports))


@router.get("")
def hosts_index():
    return RedirectResponse("/", status_code=303)


@router.get("/new")
def host_new(request: Request, user: dict = Depends(current_user)):
    return render(request, "host_form.html", user, h=EMPTY, checks=NEW_CHECKS, is_new=True)


@router.post("/new")
async def host_create(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    data = {k: form.get(k) or "" for k in service.FIELDS}
    picked = {
        "ping": form.get("check_ping") == "on",
        "ports": form.get("check_ports") or "",
        "https": form.get("check_https") == "on",
        "certificate": form.get("check_certificate") == "on",
    }
    try:
        checks = service.starter_checks(data["address"].strip(), picked["ping"], _ports(picked["ports"]),
                                        picked["https"], picked["certificate"])  # fmt: skip
        with db.conn() as c:
            h, made = service.create(c, user, data, checks)
    except Invalid as exc:
        _flash(request, exc)
        shown = data | {"tags": [t.strip() for t in data["tags"].split(",") if t.strip()]}
        return render(request, "host_form.html", user, h=shown, checks=picked, is_new=True, status_code=400)
    flash(request, _("Host '{name}' added with {n} check(s).", name=h["name"], n=len(made)), "success")
    return RedirectResponse(f"/hosts/{h['id']}", status_code=303)


def _host(c, hid: int) -> dict:
    try:
        return service.get(c, hid)
    except NotFound:
        raise HTTPException(404, "Host not found") from None


@router.get("/{hid}")
def host_detail(request: Request, hid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        h = _host(c, hid)
        checks = service.checks_of(c, hid)
        events = c.execute(
            """SELECT e.*, m.name AS monitor_name FROM events e JOIN monitors m ON m.id = e.monitor_id
               WHERE m.host_id = %s ORDER BY e.time DESC LIMIT 20""",
            (hid,),
        ).fetchall()
    h["phase"] = service.worst(checks)
    return render(request, "host_detail.html", user, h=h, checks=checks, events=events,
                  muted=any(m["muted"] for m in checks))  # fmt: skip


@router.get("/{hid}/edit")
def host_edit(request: Request, hid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        h = _host(c, hid)
    return render(request, "host_form.html", user, h=h, checks=None, is_new=False)


@router.post("/{hid}/edit")
async def host_update(request: Request, hid: int, user: dict = Depends(current_user)):
    form = await request.form()
    data = {k: form.get(k) or "" for k in service.FIELDS}
    try:
        with db.conn() as c:
            h = service.update(c, user, hid, data)
    except NotFound:
        raise HTTPException(404, "Host not found") from None
    except Invalid as exc:
        _flash(request, exc)
        shown = data | {"id": hid, "tags": [t.strip() for t in data["tags"].split(",") if t.strip()]}
        return render(request, "host_form.html", user, h=shown, checks=None, is_new=False, status_code=400)
    flash(request, _("Host '{name}' saved.", name=h["name"]), "success")
    return RedirectResponse(f"/hosts/{hid}", status_code=303)


@router.post("/{hid}/mute")
async def host_mute(request: Request, hid: int, user: dict = Depends(current_user)):
    form = await request.form()
    minutes = int(form.get("for") or 0) if str(form.get("for") or "0").isdigit() else 60
    until = datetime.now(UTC) + timedelta(minutes=minutes) if minutes else None
    try:
        with db.conn() as c:
            service.mute(c, user, hid, until)
    except NotFound:
        raise HTTPException(404, "Host not found") from None
    flash(request, _("Every check of this host is muted.") if until else _("Notifications are back on."), "success")
    return RedirectResponse(f"/hosts/{hid}", status_code=303)


@router.post("/{hid}/delete")
async def host_delete(request: Request, hid: int, user: dict = Depends(current_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            h = service.delete(c, user, hid, with_checks=form.get("with_checks") == "on")
    except NotFound:
        raise HTTPException(404, "Host not found") from None
    flash(request, _("Host '{name}' deleted.", name=h["name"]), "success")
    return RedirectResponse("/", status_code=303)
