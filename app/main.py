# SPDX-License-Identifier: AGPL-3.0-or-later
"""Web application: UI + small JSON API for graphs."""

import logging
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import quote, urlparse

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import JSONResponse, PlainTextResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from starlette.middleware.sessions import SessionMiddleware
from starlette.routing import Route

from . import (
    __version__,
    account_security,
    api,
    audit,
    channels,
    db,
    hosts,
    maintenance,
    mcp_server,
    metrics,
    monitor_types,
    oauth,
    passkeys,
    probes_admin,
    push,
    share,
    status,
)
from . import series as graph_data
from .auth import router as auth_router
from .config import INSECURE_DEFAULT_SECRET, settings
from .csrf import BodyLimit, CrossSiteProtection
from .i18n import LANGUAGES, N_, _, pick_language, set_language
from .importer import router as import_router
from .mailer import parse_recipients, send_mail
from .monitor_form import DEFAULTS, parse_local_dt, parse_monitor_form
from .monitor_types import DEFAULT_ATTEMPTS, TYPES
from .probe_api import router as probe_router
from .probes import DNS_TYPES, display_target
from .services import Invalid, NotFound, ServiceError
from .services import hosts as host_service
from .services import monitors as monitor_service
from .services import users as user_service
from .web import (
    THEMES,
    LoginRequired,
    MustChangePassword,
    MustSetUpTwoFactor,
    admin_user,
    current_user,
    flash,
    local_time,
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
        if settings.base_url.startswith("https://"):
            raise SystemExit(
                "SECRET_KEY is not set: anyone could forge a login. Set it in .env (openssl rand -hex 32)."
            )
        log.warning("SECRET_KEY is not set – sessions are insecure. Set it in .env!")
    async with mcp_server.running():
        yield


app = FastAPI(title="Ping Observe", version=__version__, lifespan=lifespan, docs_url=None, redoc_url=None)
# MCP for AI assistants (off unless MCP_ENABLED); see docs/mcp.md
app.router.routes.append(Route("/mcp", mcp_server.endpoint, methods=["GET", "POST", "DELETE"]))
# OAuth for MCP clients (404 while off), and the page where a user approves one.
for _path in oauth.Endpoints.PATHS:
    app.router.routes.append(Route(_path, oauth.endpoints, methods=["GET", "POST", "OPTIONS"]))
app.include_router(oauth.router)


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
app.add_middleware(BodyLimit, max_bytes=settings.max_body_mb * 1024 * 1024)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(auth_router)
app.include_router(account_security.router)
app.include_router(passkeys.router)
app.include_router(probe_router)
app.include_router(import_router)  # before /monitors/{mid}
app.include_router(channels.router)
app.include_router(maintenance.router)
app.include_router(hosts.router)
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
    target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
    return RedirectResponse(f"/login?next={quote(target, safe='')}", status_code=303)


@app.exception_handler(MustChangePassword)
async def _must_change(request: Request, exc):
    return RedirectResponse("/account/password", status_code=303)


@app.exception_handler(MustSetUpTwoFactor)
async def _must_set_up_two_factor(request: Request, exc):
    return RedirectResponse("/account/security", status_code=303)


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
STATE_FILTERS = monitor_service.STATE_FILTERS
matches = monitor_service.matches


@app.get("/")
def dashboard(request: Request, q: str = "", tag: str = "", state: str = "", user: dict = Depends(current_user)):
    state = state if state in STATE_FILTERS else ""
    tag = tag.strip().lower()
    with db.conn() as c:
        everything = monitor_service.listing(c)
        hosts = host_service.listing(c, everything)
    all_tags: dict[str, int] = {}
    for r in everything:
        for t in r["tags"]:
            all_tags[t] = all_tags.get(t, 0) + 1
    rows = [r for r in everything if matches(r, q.strip(), tag, state)]
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["phase"]] = counts.get(r["phase"], 0) + 1
    tpl = "_monitor_table.html" if request.headers.get("HX-Request") else "dashboard.html"
    filters = {"q": q.strip(), "tag": tag, "state": state}
    return render(request, tpl, user, monitors=rows, items=_grouped(rows, hosts), hosts=hosts, counts=counts,
                  all_tags=sorted(all_tags.items()), filters=filters)  # fmt: skip


def _grouped(rows: list[dict], hosts: list[dict]) -> list[dict]:
    """The list's rows: each host (with the checks that pass the filter, worst first) and each
    standalone monitor, ordered by state and name. A host's state is its worst shown check's."""
    by_host: dict[int, list[dict]] = {}
    items = []
    for r in rows:
        if r["host_id"]:
            by_host.setdefault(r["host_id"], []).append(r)
        else:
            items.append({"monitor": r, "phase": r["phase"], "name": r["name"]})
    for h in hosts:
        if checks := by_host.get(h["id"]):
            items.append({"host": h, "checks": checks, "phase": host_service.worst(checks), "name": h["name"]})
    items.sort(key=lambda i: (monitor_service.PHASE_ORDER.get(i["phase"], 9), i["name"].lower()))
    return items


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
        return monitor_service.channel_ids(c, mid)


def _flash_errors(request: Request, exc: ServiceError) -> None:
    for e in exc.errors:
        flash(request, e, "error")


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
        hosts=_host_choices(),
        dns_types=DNS_TYPES,
        status_code=status_code,
    )


def _host_choices() -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT id, name, address FROM hosts ORDER BY name").fetchall()


def _probe_choices() -> list[dict]:
    with db.conn() as c:
        return c.execute("SELECT id, name, enabled FROM probes ORDER BY id").fetchall()


@app.get("/monitors/new")
def monitor_new(request: Request, user: dict = Depends(current_user)):
    m = dict(DEFAULTS, notify_emails=user["email"])
    hid = request.query_params.get("host", "")
    if hid.isdigit():  # "Add check" on a host page
        with db.conn() as c:
            host = c.execute("SELECT * FROM hosts WHERE id = %s", (int(hid),)).fetchone()
        if host:
            m |= {"host_id": host["id"], "tags": host["tags"], "url": f"https://{host['address']}/"}
    return _form_page(request, user, m, True, [])


@app.post("/monitors/new")
async def monitor_create(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            m, token = monitor_service.create(c, user, form, monitor_service.picked_channels(form))
    except Invalid as exc:
        _flash_errors(request, exc)
        d, _errors = parse_monitor_form(form)
        picked = [int(v) for v in form.getlist("channel_ids") if v.isdigit()]
        return _form_page(request, user, d, True, picked, status_code=400)
    if token:
        request.session["new_push_url"] = push.push_url(token)
    flash(request, _("Monitor '{name}' created – first results within a minute.", name=m["name"]), "success")
    return RedirectResponse(f"/monitors/{m['id']}", status_code=303)


def _get_monitor(mid: int) -> dict:
    try:
        with db.conn() as c:
            return monitor_service.get(c, mid)
    except NotFound:
        raise HTTPException(404, "Monitor not found") from None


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
    # A ping monitor records traceroutes for a while after each alert (app/alerts.py), so it may have a path too.
    traced = False
    if m["probe"] == "ping":
        with db.conn() as c:
            traced = bool(c.execute("SELECT 1 FROM hops WHERE monitor_id = %s LIMIT 1", (mid,)).fetchone())
    has_path = m["probe"] == "mtr" or traced
    shown = [k for k in MONITOR_TABS if k != "path" or has_path or len(m["probe_ids"]) > 1]
    if tab not in shown:
        tab = "overview"
    ctx: dict = {"m": m, "tab": tab, "traced": traced}
    with db.conn() as c:
        # Always needed: the header (maintenance, mute, acknowledge) and the tab bar.
        ctx["window"] = maintenance.covering(maintenance.load(c), m, now)
        ctx["host"] = (
            c.execute("SELECT id, name FROM hosts WHERE id = %s", (m["host_id"],)).fetchone() if m["host_id"] else None
        )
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
        if tab == "path" and has_path:
            since = "1 day" if m["probe"] == "mtr" else "30 days"  # a ping monitor's traces are few and far between
            ctx["hop_times"] = [r["time"] for r in c.execute(
                "SELECT DISTINCT time FROM hops WHERE monitor_id = %s AND time > now() - %s::interval "
                "ORDER BY time DESC LIMIT 60", (mid, since))]  # fmt: skip
        if tab == "sharing":
            ctx["share_links"] = links
            ctx["new_share_link"] = request.session.pop("new_share_link", None)
        if tab == "settings":
            ctx["channel_names"] = [ch["name"] for ch in channels.for_monitor(c, m)] + [
                _("{channel} (after {mins} min unacknowledged)", channel=ch["name"], mins=ch["escalate_after_min"])
                for ch in channels.escalation_for(c, m)
            ]
    counts = {"sharing": len(links)}
    ctx["tab_items"] = [(k, _(MONITOR_TABS[k]), f"/monitors/{mid}?tab={k}", counts.get(k)) for k in shown]
    ctx["muted"] = bool(m["muted_until"] and m["muted_until"] > now)
    if request.headers.get("HX-Target") == "monitor-tabs":
        return render(request, "monitor/_tabs.html", user, **ctx)
    return render(request, "monitor_detail.html", user, **ctx)


@app.get("/monitors/{mid}/hops")
def monitor_hops(request: Request, mid: int, t: str = "", probe: int = 1, user: dict = Depends(current_user)):
    """The traceroute of one round (the latest, or the one at or before ``t``), as an HTML fragment."""
    at = datetime.fromisoformat(t) if t else datetime.now(UTC)
    if at.tzinfo is None:
        at = at.replace(tzinfo=UTC)
    try:
        with db.conn() as c:
            when, hops = monitor_service.path(c, mid, probe, at)
    except NotFound:
        raise HTTPException(404, "Monitor not found") from None
    return templates.TemplateResponse(request, "_hops.html", {"request": request, "hops": hops, "when": when})


@app.get("/monitors/{mid}/edit")
def monitor_edit(request: Request, mid: int, user: dict = Depends(current_user)):
    return _form_page(request, user, _get_monitor(mid), False, _picked_channels(mid))


@app.post("/monitors/{mid}/edit")
async def monitor_update(request: Request, mid: int, user: dict = Depends(current_user)):
    _get_monitor(mid)
    form = await request.form()
    try:
        with db.conn() as c:
            _m, token = monitor_service.update(c, user, mid, form, monitor_service.picked_channels(form))
    except Invalid as exc:
        _flash_errors(request, exc)
        d, _errors = parse_monitor_form(form)
        d["id"] = mid
        picked = [int(v) for v in form.getlist("channel_ids") if v.isdigit()]
        return _form_page(request, user, d, False, picked, status_code=400)
    if token:
        request.session["new_push_url"] = push.push_url(token)
    flash(request, _("Saved. Changes apply on the next round."), "success")
    return RedirectResponse(f"/monitors/{mid}", status_code=303)


@app.post("/monitors/{mid}/toggle")
def monitor_toggle(request: Request, mid: int, user: dict = Depends(current_user)):
    try:
        with db.conn() as c:
            m = monitor_service.set_enabled(c, user, mid)
    except NotFound:
        return _back(request)
    if m["enabled"]:
        flash(request, _("'{name}' resumed.", name=m["name"]), "success")
    else:
        flash(request, _("'{name}' paused.", name=m["name"]), "success")
    return _back(request)


@app.post("/monitors/{mid}/delete")
def monitor_delete(request: Request, mid: int, user: dict = Depends(current_user)):
    try:
        with db.conn() as c:
            m = monitor_service.delete(c, user, mid)
        flash(request, _("Deleted '{name}'.", name=m["name"]), "success")
    except NotFound:
        pass
    return RedirectResponse("/", status_code=303)


def _back(request: Request, default: str = "/") -> RedirectResponse:
    """Back to the page the button was on (path and query only, so this can't redirect off-site)."""
    ref = urlparse(request.headers.get("referer", ""))
    target = safe_next(ref.path) if ref.path else default
    return RedirectResponse(target + (f"?{ref.query}" if ref.query and ref.path else ""), status_code=303)


mute_until = monitor_service.mute_until


@app.post("/monitors/{mid}/mute")
async def monitor_mute(request: Request, mid: int, user: dict = Depends(current_user)):
    until = mute_until((await request.form()).get("for") or "", datetime.now(UTC))
    try:
        with db.conn() as c:
            m = monitor_service.mute(c, user, mid, until)
    except NotFound:
        return _back(request, "/")
    if until:
        flash(request, _("'{name}' is muted until {time}.", name=m["name"], time=local_time(until)), "success")
    else:
        flash(request, _("'{name}' is no longer muted.", name=m["name"]), "success")
    return _back(request, f"/monitors/{mid}")


@app.post("/monitors/{mid}/ack")
def monitor_ack(request: Request, mid: int, user: dict = Depends(current_user)):
    try:
        with db.conn() as c:
            m = monitor_service.acknowledge(c, user, mid)
        flash(request, _("Alert on '{name}' acknowledged.", name=m["name"]), "success")
    except ServiceError as exc:
        _flash_errors(request, exc)
    return _back(request, f"/monitors/{mid}")


@app.post("/monitors/bulk")
async def monitor_bulk(request: Request, user: dict = Depends(current_user)):
    form = await request.form()
    ids = [int(v) for v in form.getlist("ids") if v.isdigit()]
    until = mute_until(form.get("for") or "60", datetime.now(UTC))
    try:
        with db.conn() as c:
            if form.get("action") == "host":
                hid = form.get("host_id") or ""
                n = host_service.assign(c, user, ids, int(hid) if hid.isdigit() else None)
            else:
                n = monitor_service.bulk(c, user, ids, form.get("action") or "", form.get("tag") or "", until)
    except ServiceError as exc:
        _flash_errors(request, exc)
        return _back(request)
    flash(request, _("Done: {n} monitor(s) changed.", n=n), "success")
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
        start = parse_local_dt(form.get("starts_at")) if form.get("start_mode") == "later" else None
        if form.get("start_mode") == "later" and not start:
            errors.append(_("Choose a start time."))
    except ValueError:
        start = None
        errors.append(_("Invalid start time."))
    try:
        if errors:
            raise Invalid(errors=errors)
        with db.conn() as c:
            m = monitor_service.quick_watch(
                c, user, form.get("host") or "", form.get("hours") or 8, start, form.get("notify_emails") or "",
                form.get("name") or "", form.get("notes") or "", form.get("alerts_enabled") == "on",
                form.get("share_in_summary") == "on",
            )  # fmt: skip
    except Invalid as exc:
        _flash_errors(request, exc)
        return render(request, "watch.html", user, durations=DURATIONS, form=dict(form), status_code=400)
    until = m["ends_at"].astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M")
    flash(
        request,
        _(
            "Watching {host} until {until}. A summary will be emailed when it ends.",
            host=display_target(m),
            until=until,
        ),  # fmt: skip
        "success",
    )
    return RedirectResponse(f"/monitors/{m['id']}", status_code=303)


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
        users = c.execute(
            """SELECT u.*, (SELECT count(*) FROM passkeys p WHERE p.user_id = u.id) AS passkeys
               FROM users u ORDER BY username"""
        ).fetchall()
    return render(request, "users.html", user, users=users)


@app.post("/users")
async def users_create(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    try:
        with db.conn() as c:
            u, temp = user_service.create(
                c, user, form.get("username"), form.get("email"), form.get("is_admin") == "on"
            )
    except ServiceError as exc:
        _flash_errors(request, exc)
        return RedirectResponse("/users", status_code=303)
    flash(
        request,
        _(
            "Created '{username}'. Temporary password: {password} (must be changed at first login).",
            username=u["username"],
            password=temp,
        ),
        "success",
    )
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/admin")
def users_toggle_admin(request: Request, uid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            user_service.set_admin(c, user, uid)
    except ServiceError as exc:
        if not isinstance(exc, NotFound):
            _flash_errors(request, exc)
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/disable")
def users_toggle_disabled(request: Request, uid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            u = user_service.set_disabled(c, user, uid)
    except ServiceError as exc:
        if not isinstance(exc, NotFound):
            _flash_errors(request, exc)
        return RedirectResponse("/users", status_code=303)
    if u["disabled"]:
        flash(request, _("'{username}' is disabled and has been logged out.", username=u["username"]), "success")
    else:
        flash(request, _("'{username}' is enabled again.", username=u["username"]), "success")
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/reset")
def users_reset(request: Request, uid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            u, temp = user_service.reset_password(c, user, uid)
    except ServiceError as exc:
        if not isinstance(exc, NotFound):
            _flash_errors(request, exc)
        return RedirectResponse("/users", status_code=303)
    flash(
        request,
        _("New temporary password for '{username}': {password}", username=u["username"], password=temp),
        "success",
    )
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/two-factor/reset")
def users_reset_two_factor(request: Request, uid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            u = user_service.reset_two_factor(c, user, uid)
        flash(request, _("Two-factor login of '{username}' was turned off; the password alone logs in.",
                         username=u["username"]), "success")  # fmt: skip
    except NotFound:
        pass
    return RedirectResponse("/users", status_code=303)


@app.post("/users/{uid}/delete")
def users_delete(request: Request, uid: int, user: dict = Depends(admin_user)):
    try:
        with db.conn() as c:
            user_service.delete(c, user, uid)
        flash(request, _("User deleted."), "success")
    except ServiceError as exc:
        if not isinstance(exc, NotFound):
            _flash_errors(request, exc)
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
