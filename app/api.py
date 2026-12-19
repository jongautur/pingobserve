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
from fastapi.responses import RedirectResponse
from pydantic import BaseModel
from starlette.datastructures import FormData

from . import __version__, audit, db
from . import series as graph_data
from .i18n import N_, _
from .monitor_form import DEFAULTS, FIELDS, parse_monitor_form
from .probes import display_target
from .security import hash_token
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


def to_form(data: dict) -> FormData:
    """A JSON body, shaped like the web form so it is validated by the same code."""
    items = []
    for k, v in data.items():
        if v is None or v is False:
            continue
        if v is True:
            items.append((k, "on"))
        elif k == "tags" and isinstance(v, list):
            items.append((k, ",".join(map(str, v))))
        elif isinstance(v, list):
            items += [(k, str(x)) for x in v]
        elif isinstance(v, datetime):
            items.append((k, v.isoformat()))
        else:
            items.append((k, str(v)))
    return FormData(items)


class MonitorIn(BaseModel):
    """Any monitor field (see GET /monitors for the names). Omitted fields keep their default, or on
    PATCH their current value."""

    model_config = {"extra": "allow", "json_schema_extra": {"example": {
        "name": "Core router", "probe": "ping", "host": "192.0.2.1", "interval_s": 60, "pings": 20,
        "loss_threshold": 10, "tags": ["core"], "notify_emails": "noc@example.com"}}}  # fmt: skip


def _validate(body: dict) -> dict:
    d, errors = parse_monitor_form(to_form(body))
    if errors:
        raise HTTPException(422, {"errors": errors})
    return d


def _get(c, mid: int) -> dict:
    m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
    if m is None:
        raise HTTPException(404, "no such monitor")
    return m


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
    data = body.model_dump()
    if "enabled" not in data:
        data["enabled"] = True
    if "alerts_enabled" not in data:
        data["alerts_enabled"] = True
    d = _validate(dict(DEFAULTS) | data)
    with db.conn() as c:
        with c.transaction():
            mid = c.execute(
                f"INSERT INTO monitors ({', '.join(FIELDS)}, created_by) VALUES ({', '.join(['%s'] * len(FIELDS))}, %s)"
                " RETURNING id",
                [d[f] for f in FIELDS] + [tok["id"]],
            ).fetchone()["id"]
            audit.record(c, tok, "create", "monitor", mid, d["name"])
            return out(_get(c, mid))


@router.get("/monitors/{mid}", summary="Get a monitor")
def get_monitor(mid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return out(_get(c, mid))


@router.patch("/monitors/{mid}", summary="Change a monitor")
def update_monitor(mid: int, body: MonitorIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        with c.transaction():
            old = _get(c, mid)
            d = _validate({f: old[f] for f in FIELDS} | body.model_dump())
            c.execute(
                f"UPDATE monitors SET {', '.join(f'{f} = %s' for f in FIELDS)}, updated_at = now() WHERE id = %s",
                [d[f] for f in FIELDS] + [mid],
            )
            audit.record(c, tok, "update", "monitor", mid, d["name"], audit.diff(old, d, FIELDS))
            return out(_get(c, mid))


@router.delete("/monitors/{mid}", status_code=204, summary="Delete a monitor and its data")
def delete_monitor(mid: int, tok: dict = Depends(writer)) -> None:
    with db.conn() as c:
        with c.transaction():
            m = _get(c, mid)
            c.execute("DELETE FROM monitors WHERE id = %s", (mid,))
            c.execute("DELETE FROM measurements WHERE monitor_id = %s", (mid,))
            audit.record(c, tok, "delete", "monitor", mid, m["name"])


class MuteIn(BaseModel):
    minutes: int = 60


@router.post("/monitors/{mid}/mute", summary="Mute notifications for a while (0 = unmute)")
def mute_monitor(mid: int, body: MuteIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes > 0 else None
    with db.conn() as c:
        with c.transaction():
            _get(c, mid)
            c.execute("UPDATE monitors SET muted_until = %s WHERE id = %s", (until, mid))
            audit.record(c, tok, "mute" if until else "unmute", "monitor", mid)
            return out(_get(c, mid))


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
