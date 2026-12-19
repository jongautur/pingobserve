# SPDX-License-Identifier: AGPL-3.0-or-later
"""Status pages: public (or login-only) pages showing whether services are up, Uptime Kuma style.

A page has rows ("entries") in named groups. An entry is one monitor, or every continuous monitor
with a tag shown as one row (down if all are down, degraded if some are). Targets are never
shown, and each entry has a public name of its own.

Uptime is the share of rounds that passed the monitor's thresholds, leaving out maintenance;
it comes from the hourly and daily rollups, so a page is cheap however long the history. Pages
are cached for CACHE_SECONDS so a busy public page doesn't load the database.
"""

import re
import time
from datetime import UTC, datetime, timedelta
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import audit, db, maintenance
from .config import settings
from .i18n import N_, _
from .web import admin_user, current_user, flash, render, templates

CACHE_SECONDS = 30
DAYS = 90
SEVERITIES = {"info": N_("Information"), "minor": N_("Minor"), "major": N_("Major")}
UPDATE_STATUSES = {
    "investigating": N_("Investigating"),
    "identified": N_("Identified"),
    "monitoring": N_("Monitoring"),
    "update": N_("Update"),
    "resolved": N_("Resolved"),
}
SLUG = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")

_cache: dict[int, tuple[float, dict]] = {}


# --------------------------------------------------------------------------- #
# Computing a page
# --------------------------------------------------------------------------- #
def combine(states: list[str]) -> str:
    """One state for a row made of several monitors."""
    live = [s for s in states if s != "paused"]
    if not live:
        return "unknown"
    down = live.count("down")
    if down == len(live):
        return "down"
    if down:
        return "degraded"
    if "maintenance" in live:
        return "maintenance"
    if all(s == "up" for s in live):
        return "up"
    return "unknown"


def monitor_state(m: dict, windows: list[dict], now: datetime) -> str:
    if not m["enabled"]:
        return "paused"
    if maintenance.covering(windows, m, now):
        return "maintenance"
    return {"ok": "up", "alert": "down"}.get(m["state"], "unknown")


def _pct(ok, rated):
    return None if not rated else round(100.0 * float(ok) / float(rated), 3)


def compute(c, page: dict) -> dict:
    now = datetime.now(UTC)
    entries = c.execute(
        "SELECT * FROM status_entries WHERE page_id = %s ORDER BY position, id", (page["id"],)
    ).fetchall()
    tags = sorted({e["tag"] for e in entries if e["tag"]})
    ids = [e["monitor_id"] for e in entries if e["monitor_id"]]
    monitors = c.execute(
        """SELECT * FROM monitors
           WHERE id = ANY(%s) OR (mode = 'continuous' AND tags && %s::text[])""",
        (ids, tags),
    ).fetchall()
    by_id = {m["id"]: m for m in monitors}
    windows = maintenance.load(c)
    all_ids = list(by_id)

    since = (
        (now - timedelta(days=DAYS - 1))
        .astimezone(settings.timezone)
        .replace(hour=0, minute=0, second=0, microsecond=0)
    )
    daily = c.execute(
        """SELECT monitor_id, bucket, sum(ok_rounds) AS ok, sum(rated_rounds) AS rated
           FROM measurements_1d WHERE monitor_id = ANY(%s) AND bucket >= %s
           GROUP BY monitor_id, bucket""",
        (all_ids, since - timedelta(days=1)),
    ).fetchall()
    hourly = c.execute(
        """SELECT monitor_id, bucket, sum(ok_rounds) AS ok, sum(rated_rounds) AS rated,
                  sum(sum_median) / nullif(sum(n), 0) AS median
           FROM measurements_1h WHERE monitor_id = ANY(%s) AND bucket >= %s
           GROUP BY monitor_id, bucket""",
        (all_ids, now - timedelta(hours=24)),
    ).fetchall()
    days = [(since + timedelta(days=i)).date() for i in range(DAYS)]

    groups: dict[str, list[dict]] = {}
    overall = []
    for e in entries:
        members = (
            [by_id[e["monitor_id"]]] if e["monitor_id"] in by_id
            else [m for m in monitors if e["tag"] and e["tag"] in m["tags"] and m["mode"] == "continuous"]
        )  # fmt: skip
        mids = {m["id"] for m in members}
        state = combine([monitor_state(m, windows, now) for m in members])
        overall.append(state)

        per_day = {d: [0, 0] for d in days}
        for r in daily:
            if r["monitor_id"] in mids:
                d = r["bucket"].astimezone(settings.timezone).date()
                if d in per_day:
                    per_day[d][0] += r["ok"]
                    per_day[d][1] += r["rated"]
        bars = [{"date": d.isoformat(), "uptime": _pct(*per_day[d])} for d in days]

        def window_uptime(n_days, per_day=per_day):
            ok = sum(per_day[d][0] for d in days[-n_days:])
            rated = sum(per_day[d][1] for d in days[-n_days:])
            return _pct(ok, rated)

        h_ok = sum(r["ok"] for r in hourly if r["monitor_id"] in mids)
        h_rated = sum(r["rated"] for r in hourly if r["monitor_id"] in mids)
        latency = []
        if page["show_latency"]:
            by_hour: dict[datetime, list[float]] = {}
            for r in hourly:
                if r["monitor_id"] in mids and r["median"] is not None:
                    by_hour.setdefault(r["bucket"], []).append(r["median"])
            latency = [round(sum(v) / len(v), 2) for _k, v in sorted(by_hour.items())]

        groups.setdefault(e["group_name"], []).append(
            {
                "id": e["id"],
                "name": e["public_name"],
                "state": state,
                "uptime": {
                    "24h": _pct(h_ok, h_rated),
                    "7d": window_uptime(7),
                    "30d": window_uptime(30),
                    "90d": window_uptime(90),
                },  # fmt: skip
                "days": bars,
                "latency": latency,
                "monitors": sorted(mids),
            }
        )

    incidents = c.execute(
        """SELECT * FROM incidents
           WHERE page_id = %s AND (resolved_at IS NULL OR resolved_at > now() - interval '14 days')
           ORDER BY resolved_at IS NOT NULL, created_at DESC""",
        (page["id"],),
    ).fetchall()
    updates = c.execute(
        "SELECT * FROM incident_updates WHERE incident_id = ANY(%s) ORDER BY created_at DESC",
        ([i["id"] for i in incidents],),
    ).fetchall()
    for i in incidents:
        i["updates"] = [u for u in updates if u["incident_id"] == i["id"]]

    planned = []
    for w in windows:
        hit = [m for m in monitors if maintenance.applies(w, m)]
        if not hit:
            continue
        for s, end in maintenance.occurrences(w, now, now + timedelta(days=7))[:3]:
            planned.append({"reason": w["reason"], "start": s, "end": end, "active": s <= now})
    planned.sort(key=lambda p: p["start"])

    if "down" in overall or any(i["severity"] == "major" and not i["resolved_at"] for i in incidents):
        summary = "down"
    elif "degraded" in overall or any(not i["resolved_at"] and i["severity"] == "minor" for i in incidents):
        summary = "degraded"
    elif "maintenance" in overall:
        summary = "maintenance"
    elif overall and all(s == "up" for s in overall):
        summary = "up"
    else:
        summary = "unknown"

    return {
        "page": page,
        "generated": now,
        "summary": summary,
        "groups": list(groups.items()),
        "incidents": incidents,
        "planned": planned[:10],
    }


def cached(page: dict) -> dict:
    hit = _cache.get(page["id"])
    if hit and hit[0] > time.monotonic() and hit[1]["page"]["updated_at"] == page["updated_at"]:
        return hit[1]
    with db.conn() as c:
        data = compute(c, page)
    _cache[page["id"]] = (time.monotonic() + CACHE_SECONDS, data)
    return data


def _page_by_slug(request: Request, slug: str) -> dict:
    with db.conn() as c:
        page = c.execute("SELECT * FROM status_pages WHERE slug = %s", (slug,)).fetchone()
    if not page:
        raise HTTPException(404, "No such status page")
    if not page["public"]:
        current_user(request)  # raises LoginRequired -> login page
    return page


# --------------------------------------------------------------------------- #
# Public routes
# --------------------------------------------------------------------------- #
router = APIRouter()


@router.get("/status/{slug}.json")
def status_json(request: Request, slug: str):
    data = cached(_page_by_slug(request, slug))
    p = data["page"]
    body = {
        "title": p["title"],
        "status": data["summary"],
        "generated": data["generated"].isoformat(),
        "groups": [
            {"name": g, "entries": [{k: e[k] for k in ("id", "name", "state", "uptime", "days")} for e in entries]}
            for g, entries in data["groups"]
        ],
        "incidents": [
            {
                "title": i["title"],
                "severity": i["severity"],
                "created": i["created_at"].isoformat(),
                "resolved": i["resolved_at"].isoformat() if i["resolved_at"] else None,
                "updates": [
                    {"status": u["status"], "message": u["message"], "time": u["created_at"].isoformat()}
                    for u in i["updates"]
                ],  # fmt: skip
            }
            for i in data["incidents"]
        ],
        "maintenance": [
            {"reason": m["reason"], "start": m["start"].isoformat(), "end": m["end"].isoformat()}
            for m in data["planned"]
        ],
    }
    return JSONResponse(
        body, headers={"Cache-Control": f"public, max-age={CACHE_SECONDS}", "Access-Control-Allow-Origin": "*"}
    )


BADGE_COLORS = {
    "up": "#22c55e",
    "degraded": "#eab308",
    "down": "#ef4444",
    "maintenance": "#60a5fa",
    "unknown": "#6b7280",
}


def badge_svg(label: str, value: str, color: str) -> str:
    """A small flat badge, shields.io style; text widths are estimated (no font metrics needed)."""
    lw, vw = 6 * len(label) + 12, 6 * len(value) + 12
    label, value = escape(label), escape(value)
    return f"""<svg xmlns="http://www.w3.org/2000/svg" width="{lw + vw}" height="20" role="img"
 aria-label="{label}: {value}">
<rect width="{lw}" height="20" fill="#444"/><rect x="{lw}" width="{vw}" height="20" fill="{color}"/>
<g fill="#fff" font-family="Verdana,DejaVu Sans,sans-serif" font-size="11" text-anchor="middle">
<text x="{lw / 2}" y="14">{label}</text><text x="{lw + vw / 2}" y="14">{value}</text></g></svg>"""


@router.get("/status/{slug}/badge/{entry_id}.svg")
def status_badge(request: Request, slug: str, entry_id: int, kind: str = "status"):
    data = cached(_page_by_slug(request, slug))
    entry = next((e for _g, es in data["groups"] for e in es if e["id"] == entry_id), None)
    if entry is None:
        raise HTTPException(404, "No such entry")
    if kind == "uptime":
        up = entry["uptime"]["30d"]
        value = "–" if up is None else f"{up:.2f}%"
        color = (
            BADGE_COLORS["unknown"]
            if up is None
            else BADGE_COLORS["up" if up >= 99.9 else "degraded" if up >= 99 else "down"]
        )
        label = "uptime 30d"
    else:
        value, color, label = entry["state"], BADGE_COLORS[entry["state"]], entry["name"]
    return Response(
        badge_svg(label, value, color),
        media_type="image/svg+xml",
        headers={"Cache-Control": f"public, max-age={CACHE_SECONDS}"},
    )


def sparkline(values: list[float], width=120, height=24) -> str:
    if len(values) < 2:
        return ""
    lo, hi = min(values), max(values)
    span = (hi - lo) or 1
    step = width / (len(values) - 1)
    pts = " ".join(f"{i * step:.1f},{height - 2 - (v - lo) / span * (height - 4):.1f}" for i, v in enumerate(values))
    return (
        f'<svg class="spark" width="{width}" height="{height}" viewBox="0 0 {width} {height}" aria-hidden="true">'
        f'<polyline fill="none" stroke="currentColor" stroke-width="1.5" points="{pts}"/></svg>'
    )


templates.env.globals["sparkline"] = sparkline


@router.get("/status/{slug}")
def status_page(request: Request, slug: str):
    page = _page_by_slug(request, slug)
    data = cached(page)
    return templates.TemplateResponse(
        request,
        "status_page.html",
        {
            "request": request,
            "settings": settings,
            "user": None,
            "flashes": [],
            "d": data,
            "severities": SEVERITIES,
            "update_statuses": UPDATE_STATUSES,
        },  # fmt: skip
        headers={"Cache-Control": f"public, max-age={CACHE_SECONDS}"},
    )


# --------------------------------------------------------------------------- #
# Managing pages (admins) and incidents (any logged-in user)
# --------------------------------------------------------------------------- #
def _get(pid: int) -> dict:
    with db.conn() as c:
        page = c.execute("SELECT * FROM status_pages WHERE id = %s", (pid,)).fetchone()
    if not page:
        raise HTTPException(404, "No such status page")
    return page


def _touch(c, pid: int) -> None:
    """Changes show at once: the cache is keyed on updated_at."""
    c.execute("UPDATE status_pages SET updated_at = now() WHERE id = %s", (pid,))


@router.get("/status-pages")
def pages_list(request: Request, user: dict = Depends(current_user)):
    with db.conn() as c:
        pages = c.execute(
            """SELECT p.*,
                      (SELECT count(*) FROM status_entries e WHERE e.page_id = p.id) AS entries,
                      (SELECT count(*) FROM incidents i
                       WHERE i.page_id = p.id AND i.resolved_at IS NULL) AS open_incidents
               FROM status_pages p ORDER BY title"""
        ).fetchall()
    return render(request, "status_pages.html", user, pages=pages)


def parse_page_form(form) -> tuple[dict, list[dict], list[str]]:
    errors = []
    d = {
        "slug": (form.get("slug") or "").strip().lower(),
        "title": (form.get("title") or "").strip(),
        "description": (form.get("description") or "").strip(),
        "logo_url": (form.get("logo_url") or "").strip(),
        "public": form.get("public") == "on",
        "show_latency": form.get("show_latency") == "on",
    }
    if not SLUG.match(d["slug"]):
        errors.append(_("The address may use a–z, 0–9 and dashes, and must start with a letter or digit."))
    if not d["title"]:
        errors.append(_("Give the page a title."))
    if d["logo_url"] and not d["logo_url"].startswith(("https://", "http://", "/")):
        errors.append(_("The logo must be an http(s) URL."))
    entries = []
    kinds, groups = form.getlist("entry_kind"), form.getlist("entry_group")
    monitors, tags, names = form.getlist("entry_monitor"), form.getlist("entry_tag"), form.getlist("entry_name")
    for i, kind in enumerate(kinds):
        group = groups[i].strip() if i < len(groups) else ""
        name = names[i].strip() if i < len(names) else ""
        if kind == "monitor" and i < len(monitors) and monitors[i].isdigit():
            entries.append({"group_name": group, "monitor_id": int(monitors[i]), "tag": None, "public_name": name})
        elif kind == "tag" and i < len(tags) and tags[i].strip():
            entries.append(
                {"group_name": group, "monitor_id": None, "tag": tags[i].strip().lower(), "public_name": name}
            )
    for e in entries:
        if not e["public_name"]:
            errors.append(_("Every row needs a public name: targets are never shown on a status page."))
            break
    return d, entries, errors


def _form(request, user, page, entries, is_new, status_code=200, incidents=()):
    with db.conn() as c:
        monitors = c.execute("SELECT id, name, tags FROM monitors WHERE mode = 'continuous' ORDER BY name").fetchall()
    tags = sorted({t for m in monitors for t in m["tags"]})
    return render(request, "status_page_form.html", user, page=page, entries=entries, monitors=monitors,
                  tags=tags, is_new=is_new, status_code=status_code, incidents=incidents,
                  severities=SEVERITIES, update_statuses=UPDATE_STATUSES)  # fmt: skip


def _save_entries(c, pid: int, entries: list[dict]) -> None:
    c.execute("DELETE FROM status_entries WHERE page_id = %s", (pid,))
    for pos, e in enumerate(entries):
        c.execute(
            """INSERT INTO status_entries (page_id, group_name, position, monitor_id, tag, public_name)
               SELECT %s, %s, %s, %s, %s, %s WHERE %s::int IS NULL OR EXISTS (SELECT 1 FROM monitors WHERE id = %s)""",
            (pid, e["group_name"], pos, e["monitor_id"], e["tag"], e["public_name"], e["monitor_id"], e["monitor_id"]),
        )


@router.get("/status-pages/new")
def page_new(request: Request, user: dict = Depends(admin_user)):
    page = {"slug": "", "title": "", "description": "", "logo_url": "", "public": True, "show_latency": False}
    return _form(request, user, page, [], True)


@router.post("/status-pages/new")
async def page_create(request: Request, user: dict = Depends(admin_user)):
    d, entries, errors = parse_page_form(await request.form())
    with db.conn() as c:
        if not errors and c.execute("SELECT 1 FROM status_pages WHERE slug = %s", (d["slug"],)).fetchone():
            errors.append(_("That address is taken."))
        if errors:
            for e in errors:
                flash(request, e, "error")
            return _form(request, user, d, entries, True, status_code=400)
        with c.transaction():
            pid = c.execute(
                """INSERT INTO status_pages (slug, title, description, logo_url, public, show_latency)
                   VALUES (%(slug)s, %(title)s, %(description)s, %(logo_url)s, %(public)s, %(show_latency)s)
                   RETURNING id""",
                d,
            ).fetchone()["id"]
            _save_entries(c, pid, entries)
    audit.log(user, "create", "status_page", pid, d["title"])
    flash(request, _("Status page created: {url}", url=f"{settings.base_url}/status/{d['slug']}"), "success")
    return RedirectResponse(f"/status-pages/{pid}", status_code=303)


@router.get("/status-pages/{pid}")
def page_edit(request: Request, pid: int, user: dict = Depends(current_user)):
    page = _get(pid)
    with db.conn() as c:
        entries = c.execute("SELECT * FROM status_entries WHERE page_id = %s ORDER BY position, id", (pid,)).fetchall()
        incidents = c.execute(
            "SELECT * FROM incidents WHERE page_id = %s ORDER BY created_at DESC LIMIT 30", (pid,)
        ).fetchall()
        updates = c.execute(
            "SELECT * FROM incident_updates WHERE incident_id = ANY(%s) ORDER BY created_at DESC",
            ([i["id"] for i in incidents],),
        ).fetchall()
    for i in incidents:
        i["updates"] = [u for u in updates if u["incident_id"] == i["id"]]
    if not user["is_admin"]:  # non-admins manage incidents only
        return render(request, "status_page_incidents.html", user, page=page, incidents=incidents,
                      severities=SEVERITIES, update_statuses=UPDATE_STATUSES)  # fmt: skip
    return _form(request, user, page, entries, False, incidents=incidents)


@router.post("/status-pages/{pid}")
async def page_update(request: Request, pid: int, user: dict = Depends(admin_user)):
    _get(pid)
    d, entries, errors = parse_page_form(await request.form())
    with db.conn() as c:
        if (
            not errors
            and c.execute("SELECT 1 FROM status_pages WHERE slug = %s AND id <> %s", (d["slug"], pid)).fetchone()
        ):
            errors.append(_("That address is taken."))
        if errors:
            for e in errors:
                flash(request, e, "error")
            return _form(request, user, d | {"id": pid}, entries, False, status_code=400)
        with c.transaction():
            c.execute(
                """UPDATE status_pages SET slug=%(slug)s, title=%(title)s, description=%(description)s,
                          logo_url=%(logo_url)s, public=%(public)s, show_latency=%(show_latency)s, updated_at=now()
                   WHERE id=%(id)s""",
                d | {"id": pid},
            )
            _save_entries(c, pid, entries)
    audit.log(user, "update", "status_page", pid, d["title"])
    flash(request, _("Status page saved."), "success")
    return RedirectResponse(f"/status-pages/{pid}", status_code=303)


@router.post("/status-pages/{pid}/delete")
def page_delete(request: Request, pid: int, user: dict = Depends(admin_user)):
    with db.conn() as c:
        row = c.execute("DELETE FROM status_pages WHERE id = %s RETURNING title", (pid,)).fetchone()
    _cache.pop(pid, None)
    if row:
        audit.log(user, "delete", "status_page", pid, row["title"])
        flash(request, _("Deleted '{name}'.", name=row["title"]), "success")
    return RedirectResponse("/status-pages", status_code=303)


@router.post("/status-pages/{pid}/incidents")
async def incident_create(request: Request, pid: int, user: dict = Depends(current_user)):
    _get(pid)
    form = await request.form()
    title, message = (form.get("title") or "").strip(), (form.get("message") or "").strip()
    severity = form.get("severity") if form.get("severity") in SEVERITIES else "minor"
    if not title or not message:
        flash(request, _("An incident needs a title and a first message."), "error")
        return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)
    with db.conn() as c:
        with c.transaction():
            iid = c.execute(
                "INSERT INTO incidents (page_id, title, severity, created_by) VALUES (%s, %s, %s, %s) RETURNING id",
                (pid, title, severity, user["id"]),
            ).fetchone()["id"]
            c.execute(
                "INSERT INTO incident_updates (incident_id, status, message) VALUES (%s, 'investigating', %s)",
                (iid, message),
            )
            _touch(c, pid)
    audit.log(user, "create", "incident", iid, title)
    flash(request, _("Incident posted."), "success")
    return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)


@router.post("/status-pages/{pid}/incidents/{iid}")
async def incident_update(request: Request, pid: int, iid: int, user: dict = Depends(current_user)):
    form = await request.form()
    status = form.get("status") if form.get("status") in UPDATE_STATUSES else "update"
    message = (form.get("message") or "").strip()
    if not message:
        flash(request, _("Write what changed."), "error")
        return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)
    with db.conn() as c:
        with c.transaction():
            if not c.execute("SELECT 1 FROM incidents WHERE id = %s AND page_id = %s", (iid, pid)).fetchone():
                raise HTTPException(404, "No such incident")
            c.execute(
                "INSERT INTO incident_updates (incident_id, status, message) VALUES (%s, %s, %s)",
                (iid, status, message),
            )
            c.execute(
                "UPDATE incidents SET resolved_at = CASE WHEN %s = 'resolved' THEN now() END WHERE id = %s",
                (status, iid),
            )
            _touch(c, pid)
    audit.log(user, status, "incident", iid, message[:100])
    flash(request, _("Incident updated."), "success")
    return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)
