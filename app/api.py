# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON API (v1) for automation, with API tokens.

Mounted at /api/v1; the OpenAPI description is at /api/v1/openapi.json and browsable at
/api/v1/docs. Every request needs ``Authorization: Bearer <token>``; tokens are made by admins at
/settings/tokens, with the scope ``read`` (look only) or ``write`` (also change monitors).
Monitors are validated exactly as in the web form.
"""

import secrets
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any

from fastapi import APIRouter, Depends, FastAPI, Header, HTTPException, Request
from fastapi.responses import JSONResponse, RedirectResponse
from pydantic import BaseModel

from . import __version__, audit, db, push
from . import series as graph_data
from .i18n import N_, _
from .monitor_form import FIELDS
from .probes import display_target
from .security import hash_token
from .services import ServiceError
from .services import monitors as monitor_service
from .web import admin_user, flash, render

SCOPES = {"read": N_("Read only"), "write": N_("Read and write")}
LAST_USED_EVERY = timedelta(minutes=1)

api = FastAPI(
    title="Ping Observe API",
    version=__version__,
    description="Monitors, measurements and probes. Authenticate with `Authorization: Bearer <token>`.",
    docs_url="/docs",
    redoc_url=None,
    openapi_url="/openapi.json",
)


@api.exception_handler(ServiceError)
async def _service_error(request: Request, exc: ServiceError):
    """Every refusal from the service layer, as ``{"detail": "...", "errors": [...]}``."""
    return JSONResponse({"detail": exc.message or "; ".join(exc.errors), "errors": exc.errors}, status_code=exc.status)


def new_token() -> str:
    return "pa_" + secrets.token_urlsafe(32)


def token_auth(authorization: Annotated[str | None, Header()] = None) -> dict:
    scheme, _sep, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "missing API token", headers={"WWW-Authenticate": "Bearer"})
    with db.conn() as c:
        row = c.execute(
            """SELECT t.*, u.username, u.disabled FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id
               WHERE t.token_hash = %s AND t.revoked_at IS NULL""",
            (hash_token(token),),
        ).fetchone()
        if row is None or row["disabled"]:
            raise HTTPException(401, "unknown or revoked API token", headers={"WWW-Authenticate": "Bearer"})
        if row["last_used"] is None or datetime.now(UTC) - row["last_used"] > LAST_USED_EVERY:
            c.execute("UPDATE api_tokens SET last_used = now() WHERE id = %s", (row["id"],))
    return {"id": row["user_id"], "username": f"{row['username'] or '?'} (token {row['name']})", "scope": row["scope"]}


def writer(tok: dict = Depends(token_auth)) -> dict:
    if tok["scope"] != "write":
        raise HTTPException(403, "this token may only read")
    return tok


# --------------------------------------------------------------------------- #
# Monitors
# --------------------------------------------------------------------------- #
PUBLIC_FIELDS = [f for f in FIELDS if f not in ("notes",)] + ["notes"]


def out(m: dict) -> dict:
    d = {k: m.get(k) for k in ("id", *FIELDS)}
    d.update(
        target=display_target(m),
        state=m["state"],
        state_since=m["state_since"],
        last_check=m["last_check"],
        last_median=m["last_median"],
        last_loss=m["last_loss"],
        muted_until=m["muted_until"],
        acked=m["acked_at"] is not None,
    )
    return d


class MonitorIn(BaseModel):
    """Any monitor field (see GET /monitors for the names). Omitted fields keep their default, or on
    PATCH their current value."""

    model_config = {"extra": "allow", "json_schema_extra": {"example": {
        "name": "Core router", "probe": "ping", "host": "192.0.2.1", "interval_s": 60, "pings": 20,
        "loss_threshold": 10, "tags": ["core"], "notify_emails": "noc@example.com"}}}  # fmt: skip


def _get(c, mid: int) -> dict:
    return monitor_service.get(c, mid)


router = APIRouter()


@router.get("/monitors", summary="List monitors")
def list_monitors(tag: str = "", state: str = "", tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        rows = c.execute(
            """SELECT * FROM monitors WHERE (%s = '' OR %s = ANY(tags)) AND (%s = '' OR state = %s) ORDER BY name""",
            (tag, tag, state, state),
        ).fetchall()
    return [out(m) for m in rows]


@router.post("/monitors", status_code=201, summary="Create a monitor")
def create_monitor(body: MonitorIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """For a push monitor the response includes ``push_url``, shown this once."""
    data = {"enabled": True, "alerts_enabled": True} | body.model_dump()
    with db.conn() as c:
        m, token = monitor_service.create(c, tok, monitor_service.defaults() | data, data.get("channel_ids") or [])
        return out(m) | ({"push_url": push.push_url(token)} if token else {})


@router.get("/monitors/{mid}", summary="Get a monitor")
def get_monitor(mid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return out(_get(c, mid)) | {"channel_ids": monitor_service.channel_ids(c, mid)}


@router.patch("/monitors/{mid}", summary="Change a monitor")
def update_monitor(mid: int, body: MonitorIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Only the fields given change. ``channel_ids`` replaces the monitor's own channels when given."""
    with db.conn() as c:
        changes = body.model_dump()
        form = monitor_service.merged_form(c, mid, changes)
        m, token = monitor_service.update(c, tok, mid, form, changes.get("channel_ids"))
        return out(m) | ({"push_url": push.push_url(token)} if token else {})


@router.delete("/monitors/{mid}", status_code=204, summary="Delete a monitor and its data")
def delete_monitor(mid: int, tok: dict = Depends(writer)) -> None:
    with db.conn() as c:
        monitor_service.delete(c, tok, mid)


class MuteIn(BaseModel):
    minutes: int = 60


@router.post("/monitors/{mid}/mute", summary="Mute notifications for a while (0 = unmute)")
def mute_monitor(mid: int, body: MuteIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes > 0 else None
    with db.conn() as c:
        return out(monitor_service.mute(c, tok, mid, until))


@router.get("/monitors/{mid}/series", summary="Measurements for a graph")
def monitor_series(mid: int, range: str = "3h", probe: int = 0, tok: dict = Depends(token_auth)):  # noqa: A002
    """``range``: 1h, 3h, 12h, 24h, 7d, 30d, 1y, or window (a quick watch's time window). ``data`` holds
    columns: ``t`` (unix seconds), ``median``, ``min``/``max``, ``p10``…``p90`` (ms), ``loss`` (%);
    ``stats`` the totals for the range, ``maintenance`` the maintenance intervals."""
    with db.conn() as c:
        m = _get(c, mid)
        return graph_data.payload(c, m, range, probe or m["probe_ids"][0])


@router.get("/monitors/{mid}/events", summary="Alerts, recoveries and summaries")
def monitor_events(mid: int, limit: int = 50, tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        _get(c, mid)
        return c.execute(
            "SELECT id, time, kind, message FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT %s",
            (mid, max(1, min(limit, 1000))),
        ).fetchall()


@router.get("/probes", summary="List probes")
def list_probes(tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        return c.execute(
            "SELECT id, name, kind, description, enabled, last_seen, version, pull_url <> '' AS pull FROM probes "
            "ORDER BY id"
        ).fetchall()


api.include_router(router)


# --------------------------------------------------------------------------- #
# Managing tokens (admins)
# --------------------------------------------------------------------------- #
ui = APIRouter()


@ui.get("/settings/tokens")
def tokens_page(request: Request, user: dict = Depends(admin_user)):
    with db.conn() as c:
        tokens = c.execute(
            """SELECT t.*, u.username FROM api_tokens t LEFT JOIN users u ON u.id = t.user_id
               WHERE t.revoked_at IS NULL ORDER BY t.created_at DESC"""
        ).fetchall()
    return render(request, "tokens.html", user, tokens=tokens, scopes=SCOPES,
                  new_token=request.session.pop("new_api_token", None))  # fmt: skip


@ui.post("/settings/tokens")
async def token_create(request: Request, user: dict = Depends(admin_user)):
    form = await request.form()
    name = (form.get("name") or "").strip()[:80]
    scope = form.get("scope") if form.get("scope") in SCOPES else "read"
    if not name:
        flash(request, _("Give the token a name, e.g. what will use it."), "error")
        return RedirectResponse("/settings/tokens", status_code=303)
    token = new_token()
    with db.conn() as c:
        with c.transaction():
            tid = c.execute(
                "INSERT INTO api_tokens (name, token_hash, scope, user_id) VALUES (%s, %s, %s, %s) RETURNING id",
                (name, hash_token(token), scope, user["id"]),
            ).fetchone()["id"]
            audit.record(c, user, "create", "token", tid, f"{name} ({scope})")
    request.session["new_api_token"] = token
    return RedirectResponse("/settings/tokens", status_code=303)


@ui.post("/settings/tokens/{tid}/revoke")
def token_revoke(request: Request, tid: int, user: dict = Depends(admin_user)):
    with db.conn() as c:
        with c.transaction():
            row = c.execute(
                "UPDATE api_tokens SET revoked_at = now() WHERE id = %s AND revoked_at IS NULL RETURNING name", (tid,)
            ).fetchone()
            if row:
                audit.record(c, user, "revoke", "token", tid, row["name"])
    if row:
        flash(request, _("Token '{name}' revoked.", name=row["name"]), "success")
    return RedirectResponse("/settings/tokens", status_code=303)
