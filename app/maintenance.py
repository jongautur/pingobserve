# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance windows: planned work during which nothing is sent and uptime isn't counted.

A window is one-off, or repeats daily or weekly at the same local time (APP_TIMEZONE), so
"every Tuesday 02:00–04:00" stays at 02:00 across daylight-saving changes. It applies to all
monitors, to monitors with one of its tags, or to monitors picked one by one.
"""

from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import db
from .config import settings
from .i18n import _
from .services import Invalid, NotFound, ServiceError
from .services import maintenance as service
from .web import current_user, flash, render

STEP_DAYS = {"daily": 1, "weekly": 7}
MAX_OCCURRENCES = 2000  # per query, so a year of a daily window is fine


def applies(w: dict, m: dict) -> bool:
    return bool(
        w["all_monitors"]
        or m["id"] in w["monitor_ids"]
        or (m.get("host_id") and m["host_id"] in (w.get("host_ids") or ()))
        or set(w["tags"]) & set(m.get("tags") or ())
    )


def _at(day: date, like: datetime) -> datetime:
    """``like``'s local time of day, on ``day``, in the app's time zone."""
    return datetime.combine(day, like.timetz().replace(tzinfo=None), tzinfo=settings.timezone)


def occurrences(w: dict, start: datetime, end: datetime) -> list[tuple[datetime, datetime]]:
    """The window's (start, end) intervals that overlap [start, end)."""
    first, last = w["starts_at"], w["ends_at"]
    step = STEP_DAYS.get(w["repeat"])
    if step is None:
        return [(first, last)] if first < end and last > start else []

    local_first = first.astimezone(settings.timezone)
    length = last - first
    until = w.get("repeat_until")
    # first occurrence that could still be running at `start`
    k = max(0, ((start - length).astimezone(settings.timezone).date() - local_first.date()).days // step)
    found = []
    while len(found) < MAX_OCCURRENCES:
        s = _at(local_first.date() + timedelta(days=k * step), local_first)
        if s >= end or (until and s > until):
            break
        if s + length > start:
            found.append((s, s + length))
        k += 1
    return found


def active(w: dict, at: datetime) -> bool:
    return bool(occurrences(w, at, at + timedelta(microseconds=1)))


def load(c) -> list[dict]:
    """Windows that can matter now or later (one-off windows that ended a day ago can't)."""
    return c.execute(
        """SELECT * FROM maintenance
           WHERE (repeat = 'none' AND ends_at > now() - interval '1 day')
              OR (repeat <> 'none' AND (repeat_until IS NULL OR repeat_until > now() - interval '1 day'))"""
    ).fetchall()


def covering(windows: list[dict], m: dict, at: datetime) -> dict | None:
    """The first window that covers monitor ``m`` at time ``at``, if any."""
    for w in windows:
        if applies(w, m) and active(w, at):
            return w
    return None


def intervals_for(c, m: dict, start: datetime, end: datetime) -> list[dict]:
    """Maintenance periods of one monitor between start and end, for shading graphs."""
    rows = c.execute(
        """SELECT * FROM maintenance
           WHERE starts_at < %s AND (
                 (repeat = 'none' AND ends_at > %s)
              OR (repeat <> 'none' AND (repeat_until IS NULL OR repeat_until + (ends_at - starts_at) > %s)))""",
        (end, start, start),
    ).fetchall()
    out = []
    for w in rows:
        if applies(w, m):
            out += [
                {"start": s.timestamp(), "end": e.timestamp(), "reason": w["reason"]}
                for s, e in occurrences(w, start, end)
            ]
    return sorted(out, key=lambda i: i["start"])


# --------------------------------------------------------------------------- #
# UI
# --------------------------------------------------------------------------- #
router = APIRouter(prefix="/maintenance")

REPEATS = service.REPEATS


def _monitors(c) -> list[dict]:
    return c.execute("SELECT id, name, tags FROM monitors ORDER BY name").fetchall()


def next_occurrence(w: dict, now: datetime) -> tuple[datetime, datetime] | None:
    found = occurrences(w, now, now + timedelta(days=400))
    return found[0] if found else None


@router.get("")
def maintenance_list(request: Request, user: dict = Depends(current_user)):
    now = datetime.now(UTC)
    with db.conn() as c:
        rows = c.execute("SELECT * FROM maintenance ORDER BY starts_at DESC").fetchall()
        names = {m["id"]: m["name"] for m in _monitors(c)}
        host_names = {h["id"]: h["name"] for h in c.execute("SELECT id, name FROM hosts")}
    upcoming, past = [], []
    for w in rows:
        w["active"] = active(w, now)
        w["next"] = next_occurrence(w, now)
        w["monitor_names"] = [names.get(i, f"#{i}") for i in w["monitor_ids"]]
        w["host_names"] = [host_names.get(i, f"#{i}") for i in w["host_ids"]]
        (upcoming if w["active"] or w["next"] else past).append(w)
    upcoming.sort(key=lambda w: (not w["active"], w["next"][0] if w["next"] else now))
    return render(request, "maintenance.html", user, upcoming=upcoming, past=past[:20], repeats=REPEATS)


def _form(request, user, w, is_new, status_code=200):
    with db.conn() as c:
        monitors = _monitors(c)
        hosts = c.execute("SELECT id, name, address FROM hosts ORDER BY name").fetchall()
    return render(
        request,
        "maintenance_form.html",
        user,
        w=w,
        is_new=is_new,
        monitors=monitors,
        hosts=hosts,
        repeats=REPEATS,
        status_code=status_code,
    )


@router.get("/new")
def maintenance_new(request: Request, user: dict = Depends(current_user)):
    start = (datetime.now(UTC) + timedelta(hours=1)).replace(minute=0, second=0, microsecond=0)
    w = {
        "reason": "",
        "repeat": "none",
        "scope": "all",
        "tags": [],
        "monitor_ids": [],
        "host_ids": [],
        "starts_at": start,
        "ends_at": start + timedelta(hours=2),
        "repeat_until": None,
    }
    if request.query_params.get("monitor", "").isdigit():  # "plan maintenance" from a monitor page
        w |= {"scope": "monitors", "monitor_ids": [int(request.query_params["monitor"])]}
    if request.query_params.get("host", "").isdigit():  # "plan maintenance" from a host page
        w |= {"scope": "hosts", "host_ids": [int(request.query_params["host"])]}
    return _form(request, user, w, True)


@router.post("/new")
async def maintenance_create(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            w = service.create(c, user, form)
    except Invalid as exc:
        _flash(request, exc)
        return _form(request, user, service.parse_form(form)[0], True, status_code=400)
    flash(request, _("Maintenance '{reason}' planned.", reason=w["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


def _flash(request: Request, exc: ServiceError) -> None:
    for e in exc.errors:
        flash(request, e, "error")


def _get(wid: int) -> dict:
    try:
        with db.conn() as c:
            return service.get(c, wid)
    except NotFound:
        raise HTTPException(404, "Maintenance not found") from None


@router.get("/{wid}")
def maintenance_edit(request: Request, wid: int, user: dict = Depends(current_user)):
    return _form(request, user, _get(wid), False)


@router.post("/{wid}")
async def maintenance_update(request: Request, wid: int, user: dict = Depends(current_user)):
    _get(wid)
    form = await request.form()
    try:
        with db.conn() as c:
            w = service.update(c, user, wid, form)
    except Invalid as exc:
        _flash(request, exc)
        return _form(request, user, service.parse_form(form)[0] | {"id": wid}, False, status_code=400)
    flash(request, _("Maintenance '{reason}' saved.", reason=w["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


@router.post("/{wid}/end")
def maintenance_end(request: Request, wid: int, user: dict = Depends(current_user)):
    """End it now: a one-off window ends, a repeating one stops repeating."""
    _get(wid)
    with db.conn() as c:
        w = service.end(c, user, wid)
    flash(request, _("Maintenance '{reason}' ended.", reason=w["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


@router.post("/{wid}/delete")
def maintenance_delete(request: Request, wid: int, user: dict = Depends(current_user)):
    try:
        with db.conn() as c:
            w = service.delete(c, user, wid)
        flash(request, _("Deleted '{name}'.", name=w["reason"]), "success")
    except NotFound:
        pass
    return RedirectResponse("/maintenance", status_code=303)
