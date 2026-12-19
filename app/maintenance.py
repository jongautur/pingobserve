# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance windows: planned work during which nothing is sent and uptime isn't counted.

A window is one-off, or repeats daily or weekly at the same local time (APP_TIMEZONE), so
"every Tuesday 02:00–04:00" stays at 02:00 across daylight-saving changes. It applies to all
monitors, to monitors with one of its tags, or to monitors picked one by one.
"""

from datetime import UTC, date, datetime, timedelta

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import RedirectResponse

from . import audit, db
from .config import settings
from .i18n import N_, _
from .monitor_form import parse_local_dt, parse_tags
from .web import current_user, flash, render

STEP_DAYS = {"daily": 1, "weekly": 7}
MAX_OCCURRENCES = 2000  # per query, so a year of a daily window is fine


def applies(w: dict, m: dict) -> bool:
    return bool(w["all_monitors"] or m["id"] in w["monitor_ids"] or set(w["tags"]) & set(m.get("tags") or ()))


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

REPEATS = {"none": N_("once"), "daily": N_("every day"), "weekly": N_("every week")}


def parse_form(form) -> tuple[dict, list[str]]:
    errors = []
    d = {
        "reason": (form.get("reason") or "").strip(),
        "repeat": form.get("repeat") or "none",
        "all_monitors": form.get("scope") == "all",
        "tags": parse_tags(form.get("tags") or "") if form.get("scope") == "tags" else [],
        "monitor_ids": sorted({int(v) for v in form.getlist("monitor_ids") if v.isdigit()})
        if form.get("scope") == "monitors"
        else [],
        "scope": form.get("scope") or "all",
    }
    try:
        d["starts_at"] = parse_local_dt(form.get("starts_at"))
        d["ends_at"] = parse_local_dt(form.get("ends_at"))
        d["repeat_until"] = parse_local_dt(form.get("repeat_until"))
    except ValueError:
        errors.append(_("Invalid date/time."))
        d["starts_at"] = d["ends_at"] = d["repeat_until"] = None
    if not d["reason"]:
        errors.append(_("Say what the maintenance is for."))
    if d["repeat"] not in REPEATS:
        errors.append(_("Unknown repeat."))
    if not d["starts_at"] or not d["ends_at"]:
        errors.append(_("Maintenance needs a start and end time."))
    elif d["ends_at"] <= d["starts_at"]:
        errors.append(_("End time must be after start time."))
    elif d["repeat"] in STEP_DAYS and d["ends_at"] - d["starts_at"] > timedelta(days=STEP_DAYS[d["repeat"]]):
        errors.append(_("A repeating window can't be longer than the time between repeats."))
    if d["scope"] == "tags" and not d["tags"]:
        errors.append(_("List the tags it applies to."))
    if d["scope"] == "monitors" and not d["monitor_ids"]:
        errors.append(_("Pick the monitors it applies to."))
    if d["repeat"] == "none":
        d["repeat_until"] = None
    return d, errors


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
    upcoming, past = [], []
    for w in rows:
        w["active"] = active(w, now)
        w["next"] = next_occurrence(w, now)
        w["monitor_names"] = [names.get(i, f"#{i}") for i in w["monitor_ids"]]
        (upcoming if w["active"] or w["next"] else past).append(w)
    upcoming.sort(key=lambda w: (not w["active"], w["next"][0] if w["next"] else now))
    return render(request, "maintenance.html", user, upcoming=upcoming, past=past[:20], repeats=REPEATS)


def _form(request, user, w, is_new, status_code=200):
    with db.conn() as c:
        monitors = _monitors(c)
    return render(
        request,
        "maintenance_form.html",
        user,
        w=w,
        is_new=is_new,
        monitors=monitors,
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
        "starts_at": start,
        "ends_at": start + timedelta(hours=2),
        "repeat_until": None,
    }
    if request.query_params.get("monitor", "").isdigit():  # "plan maintenance" from a monitor page
        w |= {"scope": "monitors", "monitor_ids": [int(request.query_params["monitor"])]}
    return _form(request, user, w, True)


@router.post("/new")
async def maintenance_create(request: Request, user: dict = Depends(current_user)):
    d, errors = parse_form(await request.form())
    if errors:
        for e in errors:
            flash(request, e, "error")
        return _form(request, user, d, True, status_code=400)
    with db.conn() as c:
        c.execute(
            """INSERT INTO maintenance (reason, starts_at, ends_at, repeat, repeat_until, all_monitors, tags,
                                        monitor_ids, created_by)
               VALUES (%(reason)s, %(starts_at)s, %(ends_at)s, %(repeat)s, %(repeat_until)s, %(all_monitors)s,
                       %(tags)s, %(monitor_ids)s, %(uid)s)""",
            d | {"uid": user["id"]},
        )
    audit.log(user, "create", "maintenance", None, d["reason"])
    flash(request, _("Maintenance '{reason}' planned.", reason=d["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


def _get(wid: int) -> dict:
    with db.conn() as c:
        w = c.execute("SELECT * FROM maintenance WHERE id = %s", (wid,)).fetchone()
    if not w:
        raise HTTPException(404, "Maintenance not found")
    w["scope"] = "all" if w["all_monitors"] else ("tags" if w["tags"] else "monitors")
    return w


@router.get("/{wid}")
def maintenance_edit(request: Request, wid: int, user: dict = Depends(current_user)):
    return _form(request, user, _get(wid), False)


@router.post("/{wid}")
async def maintenance_update(request: Request, wid: int, user: dict = Depends(current_user)):
    _get(wid)
    d, errors = parse_form(await request.form())
    if errors:
        for e in errors:
            flash(request, e, "error")
        return _form(request, user, d | {"id": wid}, False, status_code=400)
    with db.conn() as c:
        c.execute(
            """UPDATE maintenance SET reason=%(reason)s, starts_at=%(starts_at)s, ends_at=%(ends_at)s,
                      repeat=%(repeat)s, repeat_until=%(repeat_until)s, all_monitors=%(all_monitors)s,
                      tags=%(tags)s, monitor_ids=%(monitor_ids)s
               WHERE id=%(id)s""",
            d | {"id": wid},
        )
    audit.log(user, "update", "maintenance", wid, d["reason"])
    flash(request, _("Maintenance '{reason}' saved.", reason=d["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


@router.post("/{wid}/end")
def maintenance_end(request: Request, wid: int, user: dict = Depends(current_user)):
    """End it now: a one-off window ends, a repeating one stops repeating."""
    w = _get(wid)
    now = datetime.now(UTC)
    with db.conn() as c:
        if w["repeat"] == "none":
            c.execute(
                "UPDATE maintenance SET ends_at = greatest(starts_at + interval '1 second', %s) WHERE id = %s",
                (now, wid),
            )
        else:
            c.execute(
                "UPDATE maintenance SET repeat_until = %s WHERE id = %s", (now - (w["ends_at"] - w["starts_at"]), wid)
            )
    audit.log(user, "end", "maintenance", wid, w["reason"])
    flash(request, _("Maintenance '{reason}' ended.", reason=w["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)


@router.post("/{wid}/delete")
def maintenance_delete(request: Request, wid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        row = c.execute("DELETE FROM maintenance WHERE id = %s RETURNING reason", (wid,)).fetchone()
    if row:
        audit.log(user, "delete", "maintenance", wid, row["reason"])
        flash(request, _("Deleted '{name}'.", name=row["reason"]), "success")
    return RedirectResponse("/maintenance", status_code=303)
