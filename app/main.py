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

from . import __version__, db
from .auth import router as auth_router
from .config import INSECURE_DEFAULT_SECRET, settings
from .i18n import LANGUAGES, N_, _, pick_language, set_language
from .mailer import parse_recipients, send_mail
from .probes import PROBES, display_target, parse_status_spec, parse_target, valid_host, validate_url
from .security import hash_password
from .web import (
    LoginRequired,
    MustChangePassword,
    admin_user,
    current_user,
    flash,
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
    set_language(pick_language(request.cookies.get("lang"), request.headers.get("accept-language")))
    return await call_next(request)


app.add_middleware(
    SessionMiddleware,
    secret_key=settings.secret_key,
    session_cookie="pingobserve_session",
    same_site="lax",
    https_only=settings.secure_cookies,
    max_age=60 * 60 * 12,
)
app.mount("/static", StaticFiles(directory=str(Path(__file__).parent / "static")), name="static")
app.include_router(auth_router)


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
def change_language(code: str, next_url: str | None = Query(None, alias="next")):
    resp = RedirectResponse(safe_next(next_url), status_code=303)
    if code in LANGUAGES:
        resp.set_cookie("lang", code, max_age=60 * 60 * 24 * 365, samesite="lax")
    return resp


# --------------------------------------------------------------------------- #
# Dashboard
# --------------------------------------------------------------------------- #
def _monitor_rows() -> list[dict]:
    with db.conn() as c:
        return c.execute(
            """SELECT m.*, l.time AS last_time, l.median AS last_median, l.loss AS last_loss
               FROM monitors m
               LEFT JOIN LATERAL (
                   SELECT time, median, loss FROM measurements
                   WHERE monitor_id = m.id ORDER BY time DESC LIMIT 1
               ) l ON TRUE
               ORDER BY m.name"""
        ).fetchall()


PHASE_ORDER = {"alert": 0, "unknown": 1, "ok": 2, "pending": 3, "paused": 4, "finished": 5}


@app.get("/")
def dashboard(request: Request, user: dict = Depends(current_user)):
    rows = _monitor_rows()
    for r in rows:
        r["phase"] = monitor_phase(r)
    rows.sort(key=lambda r: (PHASE_ORDER.get(r["phase"], 9), r["name"].lower()))
    counts: dict[str, int] = {}
    for r in rows:
        counts[r["phase"]] = counts.get(r["phase"], 0) + 1
    tpl = "_monitor_table.html" if request.headers.get("HX-Request") else "dashboard.html"
    return render(request, tpl, user, monitors=rows, counts=counts)


# --------------------------------------------------------------------------- #
# Monitor create / edit
# --------------------------------------------------------------------------- #
DEFAULTS = {
    "name": "",
    "host": "",
    "mode": "continuous",
    "interval_s": 60,
    "pings": 20,
    "loss_threshold": 10.0,
    "latency_threshold": None,
    "consecutive": 3,
    "notify_emails": "",
    "alerts_enabled": True,
    "notes": "",
    "enabled": True,
    "starts_at": None,
    "ends_at": None,
    "probe": "ping",
    "port": None,
    "url": "",
    "http_method": "GET",
    "expected_status": "200-399",
    "http_keyword": "",
    "verify_tls": True,
    "timeout_ms": 5000,
}

# Sensible attempts-per-round defaults (the form switches between them)
DEFAULT_ATTEMPTS = {"ping": 20, "tcp": 10, "http": 5}
templates.env.globals.update(default_attempts=DEFAULT_ATTEMPTS, display_target=display_target)


def _opt_float(v):
    v = (v or "").strip()
    return float(v) if v else None


def _parse_local_dt(v):
    v = (v or "").strip()
    if not v:
        return None
    return datetime.fromisoformat(v).replace(tzinfo=settings.timezone)


def parse_monitor_form(form) -> tuple[dict, list[str]]:
    errors: list[str] = []
    d = dict(DEFAULTS)
    d["probe"] = form.get("probe") or "ping"
    d["host"] = (form.get("host") or "").strip()
    d["url"] = (form.get("url") or "").strip()
    d["http_method"] = (form.get("http_method") or "GET").upper()
    d["expected_status"] = (form.get("expected_status") or "200-399").strip()
    d["http_keyword"] = (form.get("http_keyword") or "").strip()
    d["verify_tls"] = form.get("verify_tls") == "on"
    d["mode"] = form.get("mode") or "continuous"
    d["notify_emails"] = ", ".join(parse_recipients(form.get("notify_emails") or ""))
    d["notes"] = (form.get("notes") or "").strip()
    d["enabled"] = form.get("enabled") == "on"
    d["alerts_enabled"] = form.get("alerts_enabled") == "on"
    try:
        d["interval_s"] = int(form.get("interval_s") or 60)
        d["pings"] = int(form.get("pings") or 20)
        d["consecutive"] = int(form.get("consecutive") or 3)
        d["loss_threshold"] = _opt_float(form.get("loss_threshold"))
        d["latency_threshold"] = _opt_float(form.get("latency_threshold"))
        d["timeout_ms"] = int(form.get("timeout_ms") or 5000)
        port = (form.get("port") or "").strip()
        d["port"] = int(port) if port else None
    except ValueError:
        errors.append(_("Numbers must be numbers."))
    try:
        d["starts_at"] = _parse_local_dt(form.get("starts_at"))
        d["ends_at"] = _parse_local_dt(form.get("ends_at"))
    except ValueError:
        errors.append(_("Invalid date/time."))

    if d["probe"] not in PROBES:
        errors.append(_("Unknown probe type."))
    elif d["probe"] == "http":
        try:
            d["host"] = validate_url(d["url"])
        except ValueError:
            errors.append(_("URL must start with http:// or https:// and contain a host name."))
        if d["http_method"] not in ("GET", "HEAD"):
            errors.append(_("HTTP method must be GET or HEAD."))
        try:
            parse_status_spec(d["expected_status"])
        except ValueError:
            errors.append(_("Expected status must look like 200-399, 200,204 or 2xx."))
    elif not valid_host(d["host"]):
        errors.append(_("Target must be a hostname or IP address."))
    if d["probe"] == "tcp" and not (d["port"] and 1 <= d["port"] <= 65535):
        errors.append(_("TCP probes need a port between 1 and 65535."))
    if d["probe"] != "tcp":
        d["port"] = None
    if d["probe"] != "http":
        d["url"] = None
    if d["probe"] != "ping" and not 100 <= d["timeout_ms"] <= 30000:
        errors.append(_("Timeout must be between 100 and 30000 ms."))
    if d["mode"] not in ("continuous", "scheduled"):
        errors.append(_("Unknown mode."))
    if not 10 <= d["interval_s"] <= 3600:
        errors.append(_("Interval must be between 10 and 3600 seconds."))
    if not 1 <= d["pings"] <= 100:
        errors.append(_("Pings per round must be 1–100."))
    elif d["probe"] == "ping" and d["pings"] + 5 > d["interval_s"]:
        errors.append(_("Pings are sent 1 per second – interval must be at least pings + 5 seconds."))
    elif d["probe"] != "ping" and d["pings"] + d["timeout_ms"] / 1000 + 5 > d["interval_s"]:
        errors.append(_("Attempts start 1 per second – interval must be at least attempts + timeout + 5 seconds."))
    if not 1 <= d["consecutive"] <= 100:
        errors.append(_("Consecutive bad rounds must be 1–100."))
    if d["loss_threshold"] is not None and not 0 < d["loss_threshold"] <= 100:
        errors.append(_("Loss threshold must be 1–100 %."))
    for addr in parse_recipients(d["notify_emails"]):
        if "@" not in addr:
            errors.append(_("'{addr}' is not an email address.", addr=addr))
    if d["mode"] == "scheduled":
        if not d["starts_at"] or not d["ends_at"]:
            errors.append(_("Scheduled monitors need a start and end time."))
        elif d["ends_at"] <= d["starts_at"]:
            errors.append(_("End time must be after start time."))
    else:
        d["starts_at"] = d["ends_at"] = None
    d["name"] = (form.get("name") or "").strip() or (d["url"] if d["probe"] == "http" else d["host"])
    return d, errors


FIELDS = [
    "name",
    "host",
    "mode",
    "interval_s",
    "pings",
    "loss_threshold",
    "latency_threshold",
    "consecutive",
    "notify_emails",
    "alerts_enabled",
    "notes",
    "enabled",
    "starts_at",
    "ends_at",
    "probe",
    "port",
    "url",
    "http_method",
    "expected_status",
    "http_keyword",
    "verify_tls",
    "timeout_ms",
]


@app.get("/monitors/new")
def monitor_new(request: Request, user: dict = Depends(current_user)):
    m = dict(DEFAULTS, notify_emails=user["email"])
    return render(request, "monitor_form.html", user, m=m, is_new=True)


@app.post("/monitors/new")
async def monitor_create(request: Request, user: dict = Depends(current_user)):
    d, errors = parse_monitor_form(await request.form())
    if errors:
        for e in errors:
            flash(request, e, "error")
        return render(request, "monitor_form.html", user, m=d, is_new=True, status_code=400)
    cols = ", ".join(FIELDS)
    ph = ", ".join(["%s"] * len(FIELDS))
    with db.conn() as c:
        mid = c.execute(
            f"INSERT INTO monitors ({cols}, created_by) VALUES ({ph}, %s) RETURNING id",
            [d[f] for f in FIELDS] + [user["id"]],
        ).fetchone()["id"]
    flash(request, _("Monitor '{name}' created – first results within a minute.", name=d["name"]), "success")
    return RedirectResponse(f"/monitors/{mid}", status_code=303)


def _get_monitor(mid: int) -> dict:
    with db.conn() as c:
        m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
    if not m:
        raise HTTPException(404, "Monitor not found")
    return m


@app.get("/monitors/{mid}")
def monitor_detail(request: Request, mid: int, user: dict = Depends(current_user)):
    m = _get_monitor(mid)
    with db.conn() as c:
        events = c.execute("SELECT * FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT 50", (mid,)).fetchall()
        last = c.execute(
            "SELECT * FROM measurements WHERE monitor_id = %s ORDER BY time DESC LIMIT 1", (mid,)
        ).fetchone()
    default_range = "window" if m["mode"] == "scheduled" and m["starts_at"] else "3h"
    return render(request, "monitor_detail.html", user, m=m, events=events, last=last, default_range=default_range)


@app.get("/monitors/{mid}/edit")
def monitor_edit(request: Request, mid: int, user: dict = Depends(current_user)):
    return render(request, "monitor_form.html", user, m=_get_monitor(mid), is_new=False)


@app.post("/monitors/{mid}/edit")
async def monitor_update(request: Request, mid: int, user: dict = Depends(current_user)):
    old = _get_monitor(mid)
    d, errors = parse_monitor_form(await request.form())
    if errors:
        for e in errors:
            flash(request, e, "error")
        d["id"] = mid
        return render(request, "monitor_form.html", user, m=d, is_new=False, status_code=400)
    sets = ", ".join(f"{f} = %s" for f in FIELDS)
    params = [d[f] for f in FIELDS]
    extra = ""
    # Window moved into the future again -> a new summary should be sent.
    if d["mode"] == "scheduled" and d["ends_at"] and d["ends_at"] > datetime.now(UTC):
        extra += ", summary_sent = FALSE"
    if any(d[k] != old[k] for k in ("probe", "host", "port", "url")):
        extra += ", state = 'unknown', fail_count = 0, state_since = NULL"
    with db.conn() as c:
        c.execute(f"UPDATE monitors SET {sets}, updated_at = now(){extra} WHERE id = %s", params + [mid])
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
        if row["enabled"]:
            flash(request, _("'{name}' resumed.", name=row["name"]), "success")
        else:
            flash(request, _("'{name}' paused.", name=row["name"]), "success")
    # Go back to the page the button was on (path only, so this can't redirect off-site).
    return RedirectResponse(safe_next(urlparse(request.headers.get("referer", "")).path), status_code=303)


@app.post("/monitors/{mid}/delete")
def monitor_delete(request: Request, mid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        row = c.execute("DELETE FROM monitors WHERE id = %s RETURNING name", (mid,)).fetchone()
    if row:
        flash(request, _("Deleted '{name}'.", name=row["name"]), "success")
    return RedirectResponse("/", status_code=303)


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
        start = _parse_local_dt(form.get("starts_at")) if form.get("start_mode") == "later" else None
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
                                     notify_emails, alerts_enabled, loss_threshold, consecutive, notes, created_by)
               VALUES (%s, %s, %s, %s, %s, %s, 'scheduled', %s, %s, %s, %s, 10, 3, %s, %s) RETURNING id""",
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
RANGES = {
    "1h": (timedelta(hours=1), None),
    "3h": (timedelta(hours=3), None),
    "12h": (timedelta(hours=12), None),
    "24h": (timedelta(hours=24), "2 minutes"),
    "7d": (timedelta(days=7), "15 minutes"),
    "30d": (timedelta(days=30), "1 hour"),
    "1y": (timedelta(days=365), "1 day"),
}


def _bucket_for(span: timedelta) -> str | None:
    for delta, bucket in RANGES.values():
        if span <= delta:
            return bucket
    return "1 day"


@app.get("/api/monitors/{mid}/series")
def series(mid: int, range: str = "3h", user: dict = Depends(current_user)):  # noqa: A002
    m = _get_monitor(mid)
    now = datetime.now(UTC)
    if range == "window" and m["starts_at"]:
        start, end = m["starts_at"], min(m["ends_at"] or now, now)
        end = max(end, start + timedelta(minutes=5))
        bucket = _bucket_for(end - start)
    else:
        delta, bucket = RANGES.get(range, RANGES["3h"])
        start, end = now - delta, now

    with db.conn() as c:
        if bucket:
            rows = c.execute(
                """SELECT extract(epoch FROM time_bucket(%s::interval, time))::float AS t,
                          min(min) AS min, avg(p10) AS p10, avg(p25) AS p25, avg(median) AS median,
                          avg(p75) AS p75, avg(p90) AS p90, max(max) AS max, avg(loss) AS loss
                   FROM measurements
                   WHERE monitor_id = %s AND time >= %s AND time <= %s
                   GROUP BY 1 ORDER BY 1""",
                (bucket, mid, start, end),
            ).fetchall()
        else:
            rows = c.execute(
                """SELECT extract(epoch FROM time)::float AS t, min, p10, p25, median, p75, p90, max, loss
                   FROM measurements
                   WHERE monitor_id = %s AND time >= %s AND time <= %s ORDER BY time""",
                (mid, start, end),
            ).fetchall()
        stats = c.execute(
            """SELECT count(*) AS rounds, avg(median) AS avg_median, min(min) AS best,
                      max(max) AS worst, avg(loss) AS avg_loss,
                      count(*) FILTER (WHERE loss > 0) AS rounds_with_loss
               FROM measurements WHERE monitor_id = %s AND time >= %s AND time <= %s""",
            (mid, start, end),
        ).fetchone()

    cols = ["t", "min", "p10", "p25", "median", "p75", "p90", "max", "loss"]
    data = {k: [r[k] for r in rows] for k in cols}
    return {
        "start": start.timestamp(),
        "end": end.timestamp(),
        "bucket": bucket,
        "data": data,
        "stats": stats,
    }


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
            c.execute("UPDATE users SET is_admin = NOT is_admin WHERE id = %s", (uid,))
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
            c.execute("DELETE FROM users WHERE id = %s", (uid,))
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
