# SPDX-License-Identifier: AGPL-3.0-or-later
"""Web application: UI + small JSON API for graphs."""

import logging
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from urllib.parse import urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware

from . import (
    __version__,
    api,
    audit,
    channels,
    db,
    maintenance,
    metrics,
    monitor_types,
    probes_admin,
    push,
    share,
    status,
)
from . import series as graph_data
from .auth import router as auth_router
from .config import INSECURE_DEFAULT_SECRET, settings
from .csrf import CrossSiteProtection
from .i18n import LANGUAGES, N_, _, pick_language, set_language
from .importer import router as import_router
from .mailer import parse_recipients, send_mail
from .monitor_form import DEFAULTS, FIELDS, parse_local_dt, parse_monitor_form, parse_tags
from .monitor_types import DEFAULT_ATTEMPTS, TYPES
from .probe_api import router as probe_router
from .probes import DNS_TYPES, display_target, parse_target
from .security import hash_password, hash_token
from .web import (
    THEMES,
    LoginRequired,
    MustChangePassword,
    admin_user,
    current_user,
    flash,
    local_time,
    monitor_phase,
    render,
    safe_next,
    templates,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pingobserve.web")


@asynccontextmanager
async def lifespan(app: FastAPI):
    db.init_pool()
    db.init_schema()
    if settings.secret_key == INSECURE_DEFAULT_SECRET:
        log.warning("SECRET_KEY is not set – sessions are insecure. Set it in .env!")
    yield


app = FastAPI(title="Ping Observe", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)


@app.middleware("http")
async def language_middleware(request: Request, call_next):
    saved = request.scope.get("session", {}).get("lang")  # copied from the account at login
    set_language(pick_language(request.cookies.get("lang"), request.headers.get("accept-language"), saved))
    return await call_next(request)


app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="pingobserve_session",
    same_site="lax",
    https_only=settings.secure_cookies,
    max_age=60 * 60 * 12,
)
app.add_middleware(CrossSiteProtection)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(auth_router)
app.include_router(probe_router)
app.include_router(import_router)  # before /monitors/{mid}
app.include_router(channels.router)
app.include_router(maintenance.router)
app.include_router(share.router)
app.include_router(status.router)
app.include_router(probes_admin.router)
app.include_router(push.router)
app.include_router(api.ui)
app.include_router(metrics.router)
app.include_router(audit.router)
app.mount("/api/v1", api.api)


@app.exception_handler(LoginRequired)
async def _login_required(request: Request, exc):
    if request.url.path.startswith("/api/"):
        return JSONResponse({"error": "login required"}, status_code=401)
    return RedirectResponse(f"/login?next={request.url.path}", status_code=303)


@app.exception_handler(MustChangePassword)
async def _must_change(request: Request, exc):
    return RedirectResponse("/account/password", status_code=303)


@app.get("/healthz", include_in_schema=False)
def healthz():
    with db.conn() as c:
        c.execute("SELECT 1")
    return PlainTextResponse("ok")


@app.get("/lang/{code}")
def change_language(request: Request, code: str, next_url: str | None = Query(None, alias="next")):
    """For this browser only; the account page saves a choice on the account."""
    resp = RedirectResponse(safe_next(next_url), status_code=303)
    if code in LANGUAGES:
        resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365, samesite="lax")
        request.session.pop("lang", None)
    return resp


@app.get("/theme/{name}")
def change_theme(request: Request, name: str, next_url: str | None = Query(None, alias="next")):
    resp = RedirectResponse(safe_next(next_url), status_code=303)
    if name in THEMES:
        resp.set_cookie("theme", name, max_age=60 * 60 * 24 * 365, samesite="lax")
        request.session.pop("theme", None)
    return resp


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
def _monitor_rows() -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT * FROM monitors ORDER BY name").fetchall()


PHASE_ORDER = {"alert": 0, "unknown": 1, "ok": 2, "pending": 3, "paused": 4, "finished": 5}


STATE_FILTERS = {"alert", "ok", "unknown", "paused", "pending", "finished", "muted", "maintenance"}


def matches(r: dict, q: str, tag: str, state: str) -> bool:
    if tag and tag not in r["tags"]:
        return False
    if state == "muted":
        if not r["muted"]:
            return False
    elif state == "maintenance":
        if not r["maintenance"]:
            return False
    elif state and r["phase"] != state:
        return False
    if q:
        hay = " ".join([r["name"], display_target(r), r["notes"], *r["tags"]]).lower()
        return all(word in hay for word in q.lower().split())
    return True


@app.get("/")
def dashboard(request: Request, q: str = "", tag: str = "", state: str = "", user: dict = Depends(current_user)):
    rows = _monitor_rows()
    now = datetime.now(UTC)
    with db.conn() as c:
        windows = maintenance.load(c)
    all_tags: dict[str, int] = {}
    for r in rows:
        r["phase"] = monitor_phase(r)
        r["muted"] = bool(r["muted_until"] and r["muted_until"] > now)
        w = maintenance.covering(windows, r, now)
        r["maintenance"] = w["reason"] if w else None
        for t in r["tags"]:
            all_tags[t] = all_tags.get(t, 0) + 1
    state = state if state in STATE_FILTERS else ""
    tag = tag.strip().lower()
    rows = [r for r in rows if matches(r, q.strip(), tag, state)]
    rows.sort(key=lambda r: (PHASE_ORDER.get(r["phase"], 9), r["name"].lower()))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["phase"]] = counts.get(r["phase"], 0) + 1
    tpl = "_monitor_table.html" if request.headers.get("HX-Request") else "dashboard.html"
    filters = {"q": q.strip(), "tag": tag, "state": state}
    return render(request, tpl, user, monitors=rows, counts=counts, all_tags=sorted(all_tags.items()), filters=filters)


# --------------------------------------------------------------------------- #
# Monitor create / edit
# --------------------------------------------------------------------------- #
templates.env.globals.update(
    default_attempts=DEFAULT_ATTEMPTS, display_target=display_target, types=TYPES, type_names=monitor_types.names
)


def _channel_choices() -> list[dict]:
    with db.conn() as c:
        return c.execute(
            "SELECT id, name, kind, all_monitors, tags FROM channels WHERE enabled ORDER BY name"
        ).fetchall()


def _picked_channels(mid: int) -> list[int]:
    with db.conn() as c:
        return [
            r["channel_id"] for r in c.execute("SELECT channel_id FROM monitor_channels WHERE monitor_id = %s", (mid,))
        ]


def _save_channels(c, mid: int, form) -> None:
    ids = {int(v) for v in form.getlist("channel_ids") if v.isdigit()}
    c.execute("DELETE FROM monitor_channels WHERE monitor_id = %s", (mid,))
    for cid in sorted(ids):
        c.execute(
            "INSERT INTO monitor_channels (monitor_id, channel_id) SELECT %s, id FROM channels WHERE id = %s",
            (mid, cid),
        )


def _form_page(request, user, m, is_new, picked, status_code=200):
    return render(
        request,
        "monitor_form.html",
        user,
        m=m,
        is_new=is_new,
        channels=_channel_choices(),
        picked=picked,
        probes=_probe_choices(),
        dns_types=DNS_TYPES,
        status_code=status_code,
    )


def _probe_choices() -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT id, name, enabled FROM probes ORDER BY id").fetchall()


@app.get("/monitors/new")
def monitor_new(request: Request, user: dict = Depends(current_user)):
    m = dict(DEFAULTS, notify_emails=user["email"])
    return _form_page(request, user, m, True, [])


@app.post("/monitors/new")
async def monitor_create(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    d, errors = parse_monitor_form(form)
    if errors:
        for e in errors:
            flash(request, e, "error")
        picked = [int(v) for v in form.getlist("channel_ids") if v.isdigit()]
        return _form_page(request, user, d, True, picked, status_code=400)
    cols = ", ".join(FIELDS)
    ph = ", ".join(["%s"] * len(FIELDS))
    with db.conn() as c:
        with c.transaction():
            mid = c.execute(
                f"INSERT INTO monitors ({cols}, created_by) VALUES ({ph}, %s) RETURNING id",
                [d[f] for f in FIELDS] + [user["id"]],
            ).fetchone()["id"]
            _save_channels(c, mid, form)
            _ensure_push_token(request, c, mid, d)
            audit.record(c, user, "create", "monitor", mid, d["name"])
    flash(request, _("Monitor '{name}' created – first results within a minute.", name=d["name"]), "success")
    return RedirectResponse(f"/monitors/{mid}", status_code=303)


def _ensure_push_token(request: Request, c, mid: int, d: dict) -> None:
    """A push monitor gets its URL when it is saved; it is shown once."""
    if d["probe"] != "push":
        return
    token = push.new_token()
    c.execute("UPDATE monitors SET push_token_hash = %s WHERE id = %s", (hash_token(token), mid))
    request.session["new_push_url"] = push.push_url(token)


def _get_monitor(mid: int) -> dict:
    with db.conn() as c:
        m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
    if not m:
        raise HTTPException(404, "Monitor not found")
    return m


MONITOR_TABS = {
    "overview": N_("Overview"),
    "events": N_("Events"),
    "path": N_("Path & locations"),
    "sharing": N_("Sharing"),
    "settings": N_("Settings"),
}
EVENT_LIMIT = 200


@app.get("/monitors/{mid}")
def monitor_detail(request: Request, mid: int, tab: str = "overview", user: dict = Depends(current_user)):
    m = _get_monitor(mid)
    now = datetime.now(UTC)
    shown = [k for k in MONITOR_TABS if k != "path" or m["probe"] == "mtr" or len(m["probe_ids"]) > 1]
    if tab not in shown:
        tab = "overview"
    ctx: dict = {"m": m, "tab": tab}
    with db.conn() as c:
        # Always needed: the header (maintenance, mute, acknowledge) and the tab bar.
        ctx["window"] = maintenance.covering(maintenance.load(c), m, now)
        acked = None
        if m["acked_by"]:
            acked = c.execute("SELECT username FROM users WHERE id = %s", (m["acked_by"],)).fetchone()
        ctx["acked_by"] = acked["username"] if acked else None
        links = share.links_for(c, mid)
        ctx["locations"] = c.execute(
            """SELECT p.id, p.name, p.last_seen, s.fail_count, s.last_check, s.last_error
               FROM probes p LEFT JOIN monitor_probe_state s ON s.probe_id = p.id AND s.monitor_id = %s
               WHERE p.id = ANY(%s) ORDER BY p.id""",
            (mid, list(m["probe_ids"])),
        ).fetchall()
        if tab in ("overview", "events"):
            limit = EVENT_LIMIT if tab == "events" else 5
            ctx["events"] = c.execute(
                "SELECT * FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT %s", (mid, limit)
            ).fetchall()
            ctx["event_limit"] = limit
        if tab == "overview":
            ctx["last"] = c.execute(
                "SELECT * FROM measurements WHERE monitor_id = %s ORDER BY time DESC LIMIT 1", (mid,)
            ).fetchone()
            ctx["default_range"] = "window" if m["mode"] == "scheduled" and m["starts_at"] else "3h"
            ctx["new_push_url"] = request.session.pop("new_push_url", None)
        if tab == "path" and m["probe"] == "mtr":
            ctx["hop_times"] = [r["time"] for r in c.execute(
                "SELECT DISTINCT time FROM hops WHERE monitor_id = %s AND time > now() - interval '1 day' "
                "ORDER BY time DESC LIMIT 60", (mid,))]  # fmt: skip
        if tab == "sharing":
            ctx["share_links"] = links
            ctx["new_share_link"] = request.session.pop("new_share_link", None)
        if tab == "settings":
            ctx["channel_names"] = [ch["name"] for ch in channels.for_monitor(c, m)]
    counts = {"sharing": len(links)}
    ctx["tab_items"] = [(k, _(MONITOR_TABS[k]), f"/monitors/{mid}?tab={k}", counts.get(k)) for k in shown]
    ctx["muted"] = bool(m["muted_until"] and m["muted_until"] > now)
    if request.headers.get("HX-Target") == "monitor-tabs":
        return render(request, "monitor/_tabs.html", user, **ctx)
    return render(request, "monitor_detail.html", user, **ctx)


@app.get("/monitors/{mid}/hops")
def monitor_hops(request: Request, mid: int, t: str = "", probe: int = 1, user: dict = Depends(current_user)):
    """The traceroute of one round (the latest, or the one at or before ``t``), as an HTML fragment."""
    _get_monitor(mid)
    at = datetime.fromisoformat(t) if t else datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    with db.conn() as c:
        when = c.execute(
            "SELECT max(time) AS t FROM hops WHERE monitor_id = %s AND probe_id = %s AND time <= %s",
            (mid, probe, at),
        ).fetchone()["t"]
        hops = (
            c.execute(
                "SELECT * FROM hops WHERE monitor_id = %s AND probe_id = %s AND time = %s ORDER BY hop",
                (mid, probe, when),
            ).fetchall()
            if when
            else []
        )
    return templates.TemplateResponse(request, "_hops.html", {"request": request, "hops": hops, "when": when})


@app.get("/monitors/{mid}/edit")
def monitor_edit(request: Request, mid: int, user: dict = Depends(current_user)):
    return _form_page(request, user, _get_monitor(mid), False, _picked_channels(mid))


@app.post("/monitors/{mid}/edit")
async def monitor_update(request: Request, mid: int, user: dict = Depends(current_user)):
    old = _get_monitor(mid)
    form = await request.form()
    d, errors = parse_monitor_form(form)
    if errors:
        for e in errors:
            flash(request, e, "error")
        d["id"] = mid
        picked = [int(v) for v in form.getlist("channel_ids") if v.isdigit()]
        return _form_page(request, user, d, False, picked, status_code=400)
    sets = ", ".join(f"{f} = %s" for f in FIELDS)
    params = [d[f] for f in FIELDS]
    extra = ""
    # Window moved into the future again -> a new summary should be sent.
    if d["mode"] == "scheduled" and d["ends_at"] and d["ends_at"] > datetime.now(UTC):
        extra += ", summary_sent = FALSE"
    if any(d[k] != old[k] for k in ("probe", "host", "port", "url")):
        extra += ", state = 'unknown', fail_count = 0, state_since = NULL"
    with db.conn() as c:
        with c.transaction():
            c.execute(f"UPDATE monitors SET {sets}, updated_at = now(){extra} WHERE id = %s", params + [mid])
            _save_channels(c, mid, form)
            if old["push_token_hash"] is None:
                _ensure_push_token(request, c, mid, d)
            audit.record(c, user, "update", "monitor", mid, d["name"], audit.diff(old, d, FIELDS))
    flash(request, _("Saved. Changes apply on the next round."), "success")
    return RedirectResponse(f"/monitors/{mid}", status_code=303)


@app.post("/monitors/{mid}/toggle")
def monitor_toggle(request: Request, mid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        row = c.execute(
            "UPDATE monitors SET enabled = NOT enabled, updated_at = now() WHERE id = %s RETURNING enabled, name",
            (mid,),
        ).fetchone()
    if row:
        audit.log(user, "resume" if row["enabled"] else "pause", "monitor", mid, row["name"])
        if row["enabled"]:
            flash(request, _("'{name}' resumed.", name=row["name"]), "success")
        else:
            flash(request, _("'{name}' paused.", name=row["name"]), "success")
    return _back(request)


@app.post("/monitors/{mid}/delete")
def monitor_delete(request: Request, mid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        with c.transaction():
            row = c.execute("DELETE FROM monitors WHERE id = %s RETURNING name", (mid,)).fetchone()
            # measurements has no foreign key (see migrations/0001_baseline.sql); rollups expire with retention.
            c.execute("DELETE FROM measurements WHERE monitor_id = %s", (mid,))
            c.execute("DELETE FROM hops WHERE monitor_id = %s", (mid,))
            if row:
                audit.record(c, user, "delete", "monitor", mid, row["name"])
    if row:
        flash(request, _("Deleted '{name}'.", name=row["name"]), "success")
    return RedirectResponse("/", status_code=303)


def _back(request: Request, default: str = "/") -> RedirectResponse:
    """Back to the page the button was on (path and query only, so this can't redirect off-site)."""
    ref = urlparse(request.headers.get("referer", ""))
    target = safe_next(ref.path) if ref.path else default
    return RedirectResponse(target + (f"?{ref.query}" if ref.query and ref.path else ""), status_code=303)


def mute_until(choice: str, now: datetime) -> datetime | None:
    """'60' / '240' minutes, 'morning' (next 08:00 local time), anything else = unmute."""
    if choice.isdigit() and 0 < int(choice) <= 60 * 24 * 30:
        return now + timedelta(minutes=int(choice))
    if choice == "morning":
        local_now = now.astimezone(settings.timezone)
        morning = local_now.replace(hour=8, minute=0, second=0, microsecond=0)
        if morning <= local_now:
            morning += timedelta(days=1)
        return morning
    return None


@app.post("/monitors/{mid}/mute")
async def monitor_mute(request: Request, mid: int, user: dict = Depends(current_user)):
    until = mute_until((await request.form()).get("for") or "", datetime.now(UTC))
    with db.conn() as c:
        row = c.execute("UPDATE monitors SET muted_until = %s WHERE id = %s RETURNING name", (until, mid)).fetchone()
        if row:
            audit.record(c, user, "mute" if until else "unmute", "monitor", mid, row["name"],
                         {"until": until.isoformat() if until else None})  # fmt: skip
    if row and until:
        flash(request, _("'{name}' is muted until {time}.", name=row["name"], time=local_time(until)), "success")
    elif row:
        flash(request, _("'{name}' is no longer muted.", name=row["name"]), "success")
    return _back(request, f"/monitors/{mid}")


@app.post("/monitors/{mid}/ack")
def monitor_ack(request: Request, mid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        row = c.execute(
            """UPDATE monitors SET acked_at = now(), acked_by = %s
               WHERE id = %s AND state = 'alert' RETURNING name""",
            (user["id"], mid),
        ).fetchone()
    if row:
        audit.log(user, "acknowledge", "monitor", mid, row["name"])
        flash(request, _("Alert on '{name}' acknowledged.", name=row["name"]), "success")
    return _back(request, f"/monitors/{mid}")


BULK_ACTIONS = {"pause", "resume", "delete", "add_tag", "remove_tag", "mute", "unmute"}


@app.post("/monitors/bulk")
async def monitor_bulk(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    ids = sorted({int(v) for v in form.getlist("ids") if v.isdigit()})
    action = form.get("action") or ""
    tags = parse_tags(form.get("tag") or "")
    if not ids or action not in BULK_ACTIONS:
        flash(request, _("Pick one or more monitors and an action."), "error")
        return _back(request)
    if action in ("add_tag", "remove_tag") and not tags:
        flash(request, _("Type the tag to add or remove."), "error")
        return _back(request)
    now = datetime.now(UTC)
    with db.conn() as c:
        with c.transaction():
            if action == "pause":
                n = c.execute("UPDATE monitors SET enabled = FALSE, updated_at = now() WHERE id = ANY(%s)", (ids,))
            elif action == "resume":
                n = c.execute("UPDATE monitors SET enabled = TRUE, updated_at = now() WHERE id = ANY(%s)", (ids,))
            elif action == "delete":
                n = c.execute("DELETE FROM monitors WHERE id = ANY(%s)", (ids,))
                c.execute("DELETE FROM measurements WHERE monitor_id = ANY(%s)", (ids,))
                c.execute("DELETE FROM hops WHERE monitor_id = ANY(%s)", (ids,))
            elif action == "add_tag":
                n = c.execute(
                    """UPDATE monitors
                       SET tags = (SELECT array_agg(DISTINCT t ORDER BY t) FROM unnest(tags || %s::text[]) t)
                       WHERE id = ANY(%s)""",
                    (tags, ids),
                )
            elif action == "remove_tag":
                n = c.execute(
                    """UPDATE monitors SET tags = coalesce((SELECT array_agg(t ORDER BY t) FROM unnest(tags) t
                                                             WHERE NOT t = ANY(%s::text[])), '{}')
                       WHERE id = ANY(%s)""",
                    (tags, ids),
                )
            elif action == "mute":
                until = mute_until(form.get("for") or "60", now)
                n = c.execute("UPDATE monitors SET muted_until = %s WHERE id = ANY(%s)", (until, ids))
            else:
                n = c.execute("UPDATE monitors SET muted_until = NULL WHERE id = ANY(%s)", (ids,))
            audit.record(c, user, action, "monitor", ",".join(map(str, ids)), _("{n} monitor(s)", n=n.rowcount),
                         {"ids": ids, "tags": tags} if tags else {"ids": ids})  # fmt: skip
    flash(request, _("Done: {n} monitor(s) changed.", n=n.rowcount), "success")
    return _back(request)


# --------------------------------------------------------------------------- #
# Quick watch ("Snögg vöktun")
# --------------------------------------------------------------------------- #
DURATIONS = [
    ("1", N_("1 hour")),
    ("2", N_("2 hours")),
    ("4", N_("4 hours")),
    ("8", N_("8 hours")),
    ("12", N_("12 hours")),
    ("24", N_("24 hours")),
    ("48", N_("2 days")),
    ("168", N_("1 week")),
]


@app.get("/watch")
def watch_page(request: Request, user: dict = Depends(current_user)):
    return render(
        request,
        "watch.html",
        user,
        durations=DURATIONS,
        form={"notify_emails": user["email"], "hours": "8", "alerts_enabled": True},
    )


@app.post("/watch")
async def watch_create(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    errors = []
    try:
        target = parse_target(form.get("host") or "")
    except ValueError:
        target = None
        errors.append(_("Enter a host or IP (ping), host:port (TCP) or an http(s):// URL."))
    try:
        hours = float(form.get("hours") or 8)
        if not 0 < hours <= 24 * 31:
            raise ValueError
    except ValueError:
        errors.append(_("Pick a valid duration."))
        hours = 8
    try:
        start = parse_local_dt(form.get("starts_at")) if form.get("start_mode") == "later" else None
    except ValueError:
        start = None
        errors.append(_("Invalid start time."))
    if form.get("start_mode") == "later" and not start and not errors:
        errors.append(_("Choose a start time."))
    emails = parse_recipients(form.get("notify_emails") or "")
    if not emails:
        errors.append(_("Add at least one email address for the report."))
    if errors:
        for e in errors:
            flash(request, e, "error")
        return render(request, "watch.html", user, durations=DURATIONS, form=dict(form), status_code=400)

    start = start or datetime.now(UTC)
    end = start + timedelta(hours=hours)
    shown = display_target(target)
    name = (form.get("name") or "").strip() or shown
    with db.conn() as c:
        mid = c.execute(
            """INSERT INTO monitors (name, host, probe, port, url, pings, mode, starts_at, ends_at,
                                     notify_emails, alerts_enabled, loss_threshold, consecutive, notes, created_by,
                                     share_in_summary)
               VALUES (%s, %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, %s, 10, 3, %s, %s, %s) RETURNING id""",
            (
                name,
                target["host"],
                target["probe"],
                target["port"],
                target["url"],
                DEFAULT_ATTEMPTS[target["probe"]],
                start,
                end,
                ", ".join(emails),
                form.get("alerts_enabled") == "on",
                (form.get("notes") or "").strip(),
                user["id"],
                form.get("share_in_summary") == "on",
            ),
        ).fetchone()["id"]
    until = end.astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M")
    flash(
        request,
        _("Watching {host} until {until}. A summary will be emailed when it ends.", host=shown, until=until),
        "success",
    )
    return RedirectResponse(f"/monitors/{mid}", status_code=303)


# --------------------------------------------------------------------------- #
# Graph data
# --------------------------------------------------------------------------- #
@app.get("/api/monitors/{mid}/series")
def series(mid: int, range: str = "3h", probe: int = 0, user: dict = Depends(current_user)):  # noqa: A002
    m = _get_monitor(mid)
    with db.conn() as c:
        return graph_data.payload(c, m, range, probe or m["probe_ids"][0])


# --------------------------------------------------------------------------- #
# Users (admin)
# --------------------------------------------------------------------------- #
@app.get("/users")
def users_page(request: Request, user: dict = Depends(admin_user)):
    with db.conn() as c:
        users = c.execute("SELECT * FROM users ORDER BY username").fetchall()
    return render(request, "users.html", user, users=users)


@app.post("/users")
async def users_create(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    username = (form.get("username") or "").strip()
    email = (form.get("email") or "").strip()
    if not username:
        flash(request, _("Username is required."), "error")
        return RedirectResponse("/users", status_code=303)
    temp = secrets.token_urlsafe(9)
    with db.conn() as c:
        if c.execute("SELECT 1 FROM users WHERE username = %s", (username,)).fetchone():
            flash(request, _("User '{username}' already exists.", username=username), "error")
            return RedirectResponse("/users", status_code=303)
        c.execute(
            """INSERT INTO users (username, email, password_hash, is_admin, must_change_password)
               VALUES (%s, %s, %s, %s, TRUE)""",
            (username, email, hash_password(temp), form.get("is_admin") == "on"),
        )
        audit.record(c, user, "create", "user", None, username, {"admin": form.get("is_admin") == "on"})
    flash(
        request,
        _(
            "Created '{username}'. Temporary password: {password} (must be changed at first login).",
            username=username,
            password=temp,
        ),
        "success",
    )
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/admin")
def users_toggle_admin(request: Request, uid: int, user: dict = Depends(admin_user)):
    if uid == user["id"]:
        flash(request, _("You can't remove your own admin rights."), "error")
    else:
        with db.conn() as c:
            row = c.execute("UPDATE users SET is_admin = NOT is_admin WHERE id = %s RETURNING username, is_admin",
                            (uid,)).fetchone()  # fmt: skip
            if row:
                audit.record(c, user, "grant_admin" if row["is_admin"] else "revoke_admin", "user", uid,
                             row["username"])  # fmt: skip
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/disable")
def users_toggle_disabled(request: Request, uid: int, user: dict = Depends(admin_user)):
    if uid == user["id"]:
        flash(request, _("You can't disable yourself."), "error")
        return RedirectResponse("/users", status_code=303)
    with db.conn() as c:
        row = c.execute(
            "UPDATE users SET disabled = NOT disabled WHERE id = %s RETURNING username, disabled", (uid,)
        ).fetchone()
        if row:
            audit.record(c, user, "disable" if row["disabled"] else "enable", "user", uid, row["username"])
    if row and row["disabled"]:
        flash(request, _("'{username}' is disabled and has been logged out.", username=row["username"]), "success")
    elif row:
        flash(request, _("'{username}' is enabled again.", username=row["username"]), "success")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/reset")
def users_reset(request: Request, uid: int, user: dict = Depends(admin_user)):
    temp = secrets.token_urlsafe(9)
    with db.conn() as c:
        row = c.execute(
            """UPDATE users SET password_hash = %s, must_change_password = TRUE
               WHERE id = %s AND auth_source = 'local' RETURNING username""",
            (hash_password(temp), uid),
        ).fetchone()
        if row:
            audit.record(c, user, "reset_password", "user", uid, row["username"])
    if row:
        flash(
            request,
            _("New temporary password for '{username}': {password}", username=row["username"], password=temp),
            "success",
        )
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/delete")
def users_delete(request: Request, uid: int, user: dict = Depends(admin_user)):
    if uid == user["id"]:
        flash(request, _("You can't delete yourself."), "error")
    else:
        with db.conn() as c:
            row = c.execute("DELETE FROM users WHERE id = %s RETURNING username", (uid,)).fetchone()
            if row:
                audit.record(c, user, "delete", "user", uid, row["username"])
        flash(request, _("User deleted."), "success")
    return RedirectResponse("/users", status_code=303)


# --------------------------------------------------------------------------- #
# Settings (admin)
# --------------------------------------------------------------------------- #
@app.get("/settings")
def settings_page(request: Request, user: dict = Depends(admin_user)):
    return render(request, "settings.html", user)


@app.post("/settings/test-email")
async def settings_test_email(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    to = parse_recipients(form.get("to") or "")
    if not to:
        flash(request, _("Enter an address."), "error")
    elif send_mail(to, _("[Ping Observe] Test email"), _("If you can read this, email alerts work.")):
        flash(request, _("Test email sent to {to}.", to=", ".join(to)), "success")
    else:
        flash(request, _("Sending failed – check SMTP settings and the web container logs."), "error")
    return RedirectResponse("/settings", status_code=303)
