# SPDX-License-Identifier: AGPL-3.0-or-later
"""Status pages and their incidents. Computing and showing a page is in app/status.py.

A page is a dict (slug, title, description, logo_url, public, show_latency) and a list of entries,
each ``{"group_name", "monitor_id" or "tag", "public_name"}``. Targets are never shown on a status
page, so every entry needs its own public name.
"""

import re

from .. import audit
from ..i18n import N_, _
from . import Invalid, NotFound

SEVERITIES = {"info": N_("Information"), "minor": N_("Minor"), "major": N_("Major")}
UPDATE_STATUSES = {
    "investigating": N_("Investigating"),
    "identified": N_("Identified"),
    "monitoring": N_("Monitoring"),
    "update": N_("Update"),
    "resolved": N_("Resolved"),
}
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")
PAGE_FIELDS = ("slug", "title", "description", "logo_url", "public", "show_latency")


def clean_page(data: dict) -> dict:
    return {
        "slug": str(data.get("slug") or "").strip().lower(),
        "title": str(data.get("title") or "").strip(),
        "description": str(data.get("description") or "").strip(),
        "logo_url": str(data.get("logo_url") or "").strip(),
        "public": bool(data.get("public")),
        "show_latency": bool(data.get("show_latency")),
    }


def clean_entries(rows) -> list[dict]:
    """Rows with a monitor_id, a tag or a host_id; anything else is dropped."""
    out = []
    for r in rows or ():
        e = {"group_name": str(r.get("group_name") or "").strip(),
             "public_name": str(r.get("public_name") or "").strip(),
             "monitor_id": None, "tag": None, "host_id": None}  # fmt: skip
        if str(r.get("monitor_id") or "").isdigit():
            out.append(e | {"monitor_id": int(r["monitor_id"])})
        elif str(r.get("host_id") or "").isdigit():
            out.append(e | {"host_id": int(r["host_id"])})
        elif str(r.get("tag") or "").strip():
            out.append(e | {"tag": str(r["tag"]).strip().lower()})
    return out


def page_errors(d: dict, entries: list[dict]) -> list[str]:
    errors = []
    if not SLUG.match(d["slug"]):
        errors.append(_("The address may use a–z, 0–9 and dashes, and must start with a letter or digit."))
    if not d["title"]:
        errors.append(_("Give the page a title."))
    if d["logo_url"] and not d["logo_url"].startswith(("https://", "http://", "/")):
        errors.append(_("The logo must be an http(s) URL."))
    if any(not e["public_name"] for e in entries):
        errors.append(_("Every row needs a public name: targets are never shown on a status page."))
    return errors


def parse_page_form(form) -> tuple[dict, list[dict], list[str]]:
    """The web form: entry rows come as parallel lists (entry_kind, entry_monitor, entry_tag, …)."""
    checks = {"public": form.get("public") == "on", "show_latency": form.get("show_latency") == "on"}
    d = clean_page({k: form.get(k) for k in PAGE_FIELDS} | checks)
    cols = {k: form.getlist(f"entry_{k}") for k in ("kind", "group", "monitor", "tag", "host", "name")}
    rows = []
    for i, kind in enumerate(cols["kind"]):
        at = {k: (v[i] if i < len(v) else "") for k, v in cols.items()}
        rows.append({"group_name": at["group"], "public_name": at["name"],
                     "monitor_id": at["monitor"] if kind == "monitor" else None,
                     "tag": at["tag"] if kind == "tag" else None,
                     "host_id": at["host"] if kind == "host" else None})  # fmt: skip
    entries = clean_entries(rows)
    return d, entries, page_errors(d, entries)


def get(c, pid: int) -> dict:
    page = c.execute("SELECT * FROM status_pages WHERE id = %s", (pid,)).fetchone()
    if not page:
        raise NotFound(_("No such status page."))
    return page


def entries_of(c, pid: int) -> list[dict]:
    return c.execute("SELECT * FROM status_entries WHERE page_id = %s ORDER BY position, id", (pid,)).fetchall()


def _touch(c, pid: int) -> None:
    """Changes show at once: the cache is keyed on updated_at."""
    c.execute("UPDATE status_pages SET updated_at = now() WHERE id = %s", (pid,))


def _save_entries(c, pid: int, entries: list[dict]) -> None:
    c.execute("DELETE FROM status_entries WHERE page_id = %s", (pid,))
    for pos, e in enumerate(entries):
        c.execute(
            """INSERT INTO status_entries (page_id, group_name, position, monitor_id, tag, host_id, public_name)
               SELECT %(pid)s, %(group_name)s, %(pos)s, %(monitor_id)s, %(tag)s, %(host_id)s, %(public_name)s
               WHERE (%(monitor_id)s::int IS NULL OR EXISTS (SELECT 1 FROM monitors WHERE id = %(monitor_id)s))
                 AND (%(host_id)s::int IS NULL OR EXISTS (SELECT 1 FROM hosts WHERE id = %(host_id)s))""",
            e | {"pid": pid, "pos": pos},
        )


def _check(c, d: dict, entries: list[dict], pid: int | None = None) -> None:
    errors = page_errors(d, entries)
    if not errors and c.execute("SELECT 1 FROM status_pages WHERE slug = %s AND id IS DISTINCT FROM %s",
                                (d["slug"], pid)).fetchone():  # fmt: skip
        errors.append(_("That address is taken."))
    if errors:
        raise Invalid(errors=errors)


def create_page(c, actor: dict, d: dict, entries: list[dict]) -> dict:
    with c.transaction():
        _check(c, d, entries)
        pid = c.execute(
            """INSERT INTO status_pages (slug, title, description, logo_url, public, show_latency)
               VALUES (%(slug)s, %(title)s, %(description)s, %(logo_url)s, %(public)s, %(show_latency)s)
               RETURNING id""",
            d,
        ).fetchone()["id"]
        _save_entries(c, pid, entries)
        audit.record(c, actor, "create", "status_page", pid, d["title"])
        return get(c, pid)


def update_page(c, actor: dict, pid: int, d: dict, entries: list[dict] | None) -> dict:
    """``entries`` None keeps the page's rows."""
    with c.transaction():
        old = get(c, pid)
        _check(c, d, entries if entries is not None else [], pid)
        c.execute(
            """UPDATE status_pages SET slug=%(slug)s, title=%(title)s, description=%(description)s,
                      logo_url=%(logo_url)s, public=%(public)s, show_latency=%(show_latency)s, updated_at=now()
               WHERE id=%(id)s""",
            d | {"id": pid},
        )
        if entries is not None:
            _save_entries(c, pid, entries)
        audit.record(c, actor, "update", "status_page", pid, d["title"], audit.diff(old, d, PAGE_FIELDS))
        return get(c, pid)


def delete_page(c, actor: dict, pid: int) -> dict:
    from .. import status as pages  # here: that module imports this one

    with c.transaction():
        page = get(c, pid)
        c.execute("DELETE FROM status_pages WHERE id = %s", (pid,))
        audit.record(c, actor, "delete", "status_page", pid, page["title"])
    pages._cache.pop(pid, None)
    return page


def incidents_of(c, pid: int, limit: int = 30) -> list[dict]:
    """Newest first, each with its updates (newest first)."""
    incidents = c.execute(
        "SELECT * FROM incidents WHERE page_id = %s ORDER BY created_at DESC LIMIT %s", (pid, limit)
    ).fetchall()
    updates = c.execute(
        "SELECT * FROM incident_updates WHERE incident_id = ANY(%s) ORDER BY created_at DESC",
        ([i["id"] for i in incidents],),
    ).fetchall()
    for i in incidents:
        i["updates"] = [u for u in updates if u["incident_id"] == i["id"]]
    return incidents


def _incident(c, pid: int, iid: int) -> dict:
    i = c.execute("SELECT * FROM incidents WHERE id = %s AND page_id = %s", (iid, pid)).fetchone()
    if not i:
        raise NotFound(_("No such incident."))
    return i


def open_incident(c, actor: dict, pid: int, title: str, message: str, severity: str = "minor") -> dict:
    title, message = (title or "").strip(), (message or "").strip()
    if not title or not message:
        raise Invalid(_("An incident needs a title and a first message."))
    severity = severity if severity in SEVERITIES else "minor"
    with c.transaction():
        get(c, pid)
        iid = c.execute(
            "INSERT INTO incidents (page_id, title, severity, created_by) VALUES (%s, %s, %s, %s) RETURNING id",
            (pid, title, severity, actor.get("id")),
        ).fetchone()["id"]
        c.execute(
            "INSERT INTO incident_updates (incident_id, status, message) VALUES (%s, 'investigating', %s)",
            (iid, message),
        )
        _touch(c, pid)
        audit.record(c, actor, "create", "incident", iid, title)
        return _incident(c, pid, iid)


def update_incident(c, actor: dict, pid: int, iid: int, status: str, message: str) -> dict:
    """Post an update; status ``resolved`` closes the incident, any other reopens it."""
    message = (message or "").strip()
    if not message:
        raise Invalid(_("Write what changed."))
    status = status if status in UPDATE_STATUSES else "update"
    with c.transaction():
        _incident(c, pid, iid)
        c.execute(
            "INSERT INTO incident_updates (incident_id, status, message) VALUES (%s, %s, %s)", (iid, status, message)
        )
        c.execute(
            "UPDATE incidents SET resolved_at = CASE WHEN %s = 'resolved' THEN now() END WHERE id = %s", (status, iid)
        )
        _touch(c, pid)
        audit.record(c, actor, status, "incident", iid, message[:100])
        return _incident(c, pid, iid)
