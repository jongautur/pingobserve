# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance windows: plan, change, end early, delete. The timing rules are in app/maintenance.py."""

from datetime import UTC, datetime, timedelta

from .. import audit
from ..i18n import N_, _
from ..monitor_form import parse_local_dt, parse_tags
from . import Invalid, NotFound, as_form

REPEATS = {"none": N_("once"), "daily": N_("every day"), "weekly": N_("every week")}


def parse_form(form) -> tuple[dict, list[str]]:
    """``scope`` is all, tags, monitors or hosts; times are local (APP_TIMEZONE) or ISO 8601 with an offset."""
    from .. import maintenance as timing  # here: that module imports this one

    errors = []
    d = {
        "reason": (form.get("reason") or "").strip(),
        "repeat": form.get("repeat") or "none",
        "all_monitors": form.get("scope") == "all",
        "tags": parse_tags(form.get("tags") or "") if form.get("scope") == "tags" else [],
        "monitor_ids": sorted({int(v) for v in form.getlist("monitor_ids") if str(v).isdigit()})
        if form.get("scope") == "monitors"
        else [],
        "host_ids": sorted({int(v) for v in form.getlist("host_ids") if str(v).isdigit()})
        if form.get("scope") == "hosts"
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
    elif d["ends_at"] - d["starts_at"] > timedelta(days=timing.STEP_DAYS.get(d["repeat"], 10**6)):
        errors.append(_("A repeating window can't be longer than the time between repeats."))
    if d["scope"] == "tags" and not d["tags"]:
        errors.append(_("List the tags it applies to."))
    if d["scope"] == "monitors" and not d["monitor_ids"]:
        errors.append(_("Pick the monitors it applies to."))
    if d["scope"] == "hosts" and not d["host_ids"]:
        errors.append(_("Pick the hosts it applies to."))
    if d["repeat"] == "none":
        d["repeat_until"] = None
    return d, errors


COLUMNS = (
    "reason",
    "starts_at",
    "ends_at",
    "repeat",
    "repeat_until",
    "all_monitors",
    "tags",
    "monitor_ids",
    "host_ids",
)


def scope_of(w: dict) -> str:
    if w["all_monitors"]:
        return "all"
    if w["tags"]:
        return "tags"
    return "hosts" if w.get("host_ids") else "monitors"


def get(c, wid: int) -> dict:
    w = c.execute("SELECT * FROM maintenance WHERE id = %s", (wid,)).fetchone()
    if not w:
        raise NotFound(_("No such maintenance window."))
    w["scope"] = scope_of(w)
    return w


def _valid(form) -> dict:
    d, errors = parse_form(form if hasattr(form, "getlist") else as_form(dict(form)))
    if errors:
        raise Invalid(errors=errors)
    return d


def create(c, actor: dict, form) -> dict:
    d = _valid(form)
    with c.transaction():
        wid = c.execute(
            f"""INSERT INTO maintenance ({", ".join(COLUMNS)}, created_by)
                VALUES ({", ".join(f"%({k})s" for k in COLUMNS)}, %(uid)s) RETURNING id""",
            d | {"uid": actor.get("id")},
        ).fetchone()["id"]
        audit.record(c, actor, "create", "maintenance", wid, d["reason"])
        return get(c, wid)


def update(c, actor: dict, wid: int, form) -> dict:
    with c.transaction():
        old = get(c, wid)
        d = _valid(form)
        c.execute(
            f"UPDATE maintenance SET {', '.join(f'{k}=%({k})s' for k in COLUMNS)} WHERE id=%(id)s", d | {"id": wid}
        )
        audit.record(c, actor, "update", "maintenance", wid, d["reason"], audit.diff(old, d, COLUMNS))
        return get(c, wid)


def end(c, actor: dict, wid: int) -> dict:
    """End it now: a one-off window ends, a repeating one stops repeating."""
    now = datetime.now(UTC)
    with c.transaction():
        w = get(c, wid)
        if w["repeat"] == "none":
            c.execute(
                "UPDATE maintenance SET ends_at = greatest(starts_at + interval '1 second', %s) WHERE id = %s",
                (now, wid),
            )
        else:
            c.execute(
                "UPDATE maintenance SET repeat_until = %s WHERE id = %s", (now - (w["ends_at"] - w["starts_at"]), wid)
            )
        audit.record(c, actor, "end", "maintenance", wid, w["reason"])
        return get(c, wid)


def delete(c, actor: dict, wid: int) -> dict:
    with c.transaction():
        w = get(c, wid)
        c.execute("DELETE FROM maintenance WHERE id = %s", (wid,))
        audit.record(c, actor, "delete", "maintenance", wid, w["reason"])
        return w
