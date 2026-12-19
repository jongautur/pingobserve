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

from . import __version__, channels, db, maintenance
from . import series as graph_data
from .auth import router as auth_router
from .config import INSECURE_DEFAULT_SECRET, settings
from .i18n import LANGUAGES, N_, _, pick_language, set_language
from .importer import router as import_router
from .mailer import parse_recipients, send_mail
from .monitor_form import DEFAULT_ATTEMPTS, DEFAULTS, FIELDS, parse_local_dt, parse_monitor_form, parse_tags
from .probe_api import router as probe_router
from .probes import display_target, parse_target
from .security import hash_password
from .web import (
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
app.include_router(probe_router)
app.include_router(import_router)  # before /monitors/{mid}
app.include_router(channels.router)
app.include_router(maintenance.router)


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
templates.env.globals.update(default_attempts=DEFAULT_ATTEMPTS, display_target=display_target)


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
        status_code=status_code,
    )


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
    now = datetime.now(UTC)
    with db.conn() as c:
        events = c.execute("SELECT * FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT 50", (mid,)).fetchall()
        last = c.execute(
            "SELECT * FROM measurements WHERE monitor_id = %s ORDER BY time DESC LIMIT 1", (mid,)
        ).fetchone()
        notified = [ch["name"] for ch in channels.for_monitor(c, m)]
        window = maintenance.covering(maintenance.load(c), m, now)
        acked_by = (
            c.execute("SELECT username FROM users WHERE id = %s", (m["acked_by"],)).fetchone()
            if m["acked_by"]
            else None
        )
    default_range = "window" if m["mode"] == "scheduled" and m["starts_at"] else "3h"
    return render(
        request,
        "monitor_detail.html",
        user,
        m=m,
        events=events,
        last=last,
        default_range=default_range,
        channel_names=notified,
        window=window,
        muted=bool(m["muted_until"] and m["muted_until"] > now),
        acked_by=acked_by["username"] if acked_by else None,
    )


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
    return _back(request)


@app.post("/monitors/{mid}/delete")
def monitor_delete(request: Request, mid: int, user: dict = Depends(current_user)):
    with db.conn() as c:
        with c.transaction():
            row = c.execute("DELETE FROM monitors WHERE id = %s RETURNING name", (mid,)).fetchone()
            # measurements has no foreign key (see migrations/0001_baseline.sql); rollups expire with retention.
            c.execute("DELETE FROM measurements WHERE monitor_id = %s", (mid,))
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
RANGES = {  # range -> (span, bucket to group by; None = every round)
    "1h": (timedelta(hours=1), None),
    "3h": (timedelta(hours=3), None),
    "12h": (timedelta(hours=12), None),
    "24h": (timedelta(hours=24), timedelta(minutes=2)),
    "7d": (timedelta(days=7), timedelta(minutes=15)),
    "30d": (timedelta(days=30), timedelta(hours=1)),
    "1y": (timedelta(days=365), timedelta(days=1)),
}


def _bucket_for(span: timedelta) -> timedelta | None:
    for delta, bucket in RANGES.values():
        if span <= delta:
            return bucket
    return timedelta(days=1)


@app.get("/api/monitors/{mid}/series")
def series(mid: int, range: str = "3h", probe: int = 1, user: dict = Depends(current_user)):  # noqa: A002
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
        src, bucket, rows, stats = graph_data.query(c, mid, probe, start, end, now, bucket)
        windows = maintenance.intervals_for(c, m, start, end)

    return {
        "start": start.timestamp(),
        "end": end.timestamp(),
        "bucket": int(bucket.total_seconds()) if bucket else None,
        "source": src.table,
        "data": {k: [r[k] for r in rows] for k in graph_data.COLS},
        "stats": stats,
        "maintenance": windows,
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
