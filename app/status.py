# SPDX-License-Identifier: AGPL-3.0-or-later
"""Status pages: public (or login-only) pages showing whether services are up, Uptime Kuma style.

A page has rows ("entries") in named groups. An entry is one monitor, or every continuous monitor
with a tag shown as one row (down if all are down, degraded if some are). Targets are never
shown, and each entry has a public name of its own.

Uptime is the share of rounds that passed the monitor's thresholds, leaving out maintenance;
it comes from the hourly and daily rollups, so a page is cheap however long the history. Pages
are cached for CACHE_SECONDS so a busy public page doesn't load the database.
"""

import time
from datetime import UTC, datetime, timedelta
from html import escape

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse, Response

from . import db, maintenance
from .config import settings
from .i18n import _
from .services import Invalid, NotFound, ServiceError
from .services import status_pages as service
from .web import admin_user, current_user, flash, render, templates

CACHE_SECONDS = 30
DAYS = 90
SEVERITIES, UPDATE_STATUSES, SLUG = service.SEVERITIES, service.UPDATE_STATUSES, service.SLUG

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
    host_ids = [e["host_id"] for e in entries if e["host_id"]]
    monitors = c.execute(
        """SELECT * FROM monitors
           WHERE id = ANY(%s) OR (mode = 'continuous' AND (tags && %s::text[] OR host_id = ANY(%s)))""",
        (ids, tags, host_ids),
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
            else [m for m in monitors if e["host_id"] and m["host_id"] == e["host_id"] and m["mode"] == "continuous"]
            if e["host_id"]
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
    try:
        with db.conn() as c:
            return service.get(c, pid)
    except NotFound:
        raise HTTPException(404, "No such status page") from None


def _flash(request: Request, exc: ServiceError) -> None:
    for e in exc.errors:
        flash(request, e, "error")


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


def _form(request, user, page, entries, is_new, status_code=200, incidents=()):
    with db.conn() as c:
        monitors = c.execute("SELECT id, name, tags FROM monitors WHERE mode = 'continuous' ORDER BY name").fetchall()
        hosts = c.execute("SELECT id, name FROM hosts ORDER BY name").fetchall()
    tags = sorted({t for m in monitors for t in m["tags"]})
    return render(request, "status_page_form.html", user, page=page, entries=entries, monitors=monitors, hosts=hosts,
                  tags=tags, is_new=is_new, status_code=status_code, incidents=incidents,
                  severities=SEVERITIES, update_statuses=UPDATE_STATUSES)  # fmt: skip


@router.get("/status-pages/new")
def page_new(request: Request, user: dict = Depends(admin_user)):
    page = {"slug": "", "title": "", "description": "", "logo_url": "", "public": True, "show_latency": False}
    return _form(request, user, page, [], True)


@router.post("/status-pages/new")
async def page_create(request: Request, user: dict = Depends(admin_user)):
    d, entries, _errors = service.parse_page_form(await request.form())
    try:
        with db.conn() as c:
            page = service.create_page(c, user, d, entries)
    except Invalid as exc:
        _flash(request, exc)
        return _form(request, user, d, entries, True, status_code=400)
    flash(request, _("Status page created: {url}", url=f"{settings.base_url}/status/{page['slug']}"), "success")
    return RedirectResponse(f"/status-pages/{page['id']}", status_code=303)


@router.get("/status-pages/{pid}")
def page_edit(request: Request, pid: int, user: dict = Depends(current_user)):
    page = _get(pid)
    with db.conn() as c:
        entries = service.entries_of(c, pid)
        incidents = service.incidents_of(c, pid)
    if not user["is_admin"]:  # non-admins manage incidents only
        return render(request, "status_page_incidents.html", user, page=page, incidents=incidents,
                      severities=SEVERITIES, update_statuses=UPDATE_STATUSES)  # fmt: skip
    return _form(request, user, page, entries, False, incidents=incidents)


@router.post("/status-pages/{pid}")
async def page_update(request: Request, pid: int, user: dict = Depends(admin_user)):
    _get(pid)
    d, entries, _errors = service.parse_page_form(await request.form())
    try:
        with db.conn() as c:
            service.update_page(c, user, pid, d, entries)
    except Invalid as exc:
        _flash(request, exc)
        return _form(request, user, d | {"id": pid}, entries, False, status_code=400)
    flash(request, _("Status page saved."), "success")
    return RedirectResponse(f"/status-pages/{pid}", status_code=303)


@router.post("/status-pages/{pid}/delete")
def page_delete(request: Request, pid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            page = service.delete_page(c, user, pid)
        flash(request, _("Deleted '{name}'.", name=page["title"]), "success")
    except NotFound:
        pass
    return RedirectResponse("/status-pages", status_code=303)


@router.post("/status-pages/{pid}/incidents")
async def incident_create(request: Request, pid: int, user: dict = Depends(current_user)):
    _get(pid)
    form = await request.form()
    try:
        with db.conn() as c:
            service.open_incident(c, user, pid, form.get("title"), form.get("message"), form.get("severity") or "")
        flash(request, _("Incident posted."), "success")
    except Invalid as exc:
        _flash(request, exc)
    return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)


@router.post("/status-pages/{pid}/incidents/{iid}")
async def incident_update(request: Request, pid: int, iid: int, user: dict = Depends(current_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            service.update_incident(c, user, pid, iid, form.get("status") or "", form.get("message"))
        flash(request, _("Incident updated."), "success")
    except NotFound:
        raise HTTPException(404, "No such incident") from None
    except Invalid as exc:
        _flash(request, exc)
    return RedirectResponse(f"/status-pages/{pid}#incidents", status_code=303)
