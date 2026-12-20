# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probes, channels, users and the audit log. Reading probes needs any token; the rest an admin token."""

from datetime import datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from .. import db
from ..probes_admin import list_probes
from ..services import Invalid
from ..services import channels as channel_service
from ..services import probes as probe_service
from ..services import users as user_service
from . import Page, admin, token_auth

router = APIRouter()


# --------------------------------------------------------------------------- probes
class ProbeIn(BaseModel):
    name: str | None = Field(None, description="Short, e.g. rvk-1 or akureyri")
    description: str | None = None
    pull_url: str | None = Field(None, description="Set when the server must call the probe (pull mode)")
    enabled: bool | None = None


@router.get("/probes", summary="List probes", tags=["probes"])
def get_probes(tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    """``online``: heard from in the last two minutes; ``monitors``: enabled monitors measured from it."""
    with db.conn() as c:
        return [probe_service.public(p) | {"monitors": p["monitors"], "pull": bool(p["pull_url"])}
                for p in list_probes(c)]  # fmt: skip


@router.post("/probes", status_code=201, summary="Add a remote probe (admin)", tags=["probes"])
def create_probe(body: ProbeIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    """The response has ``token`` (and ``pull_secret`` in pull mode), shown this once: start the probe
    with them (see docs/probes.md)."""
    with db.conn() as c:
        p, secret = probe_service.create(c, tok, body.model_dump(exclude_none=True) | {"enabled": True})
    return probe_service.public(p) | secret


@router.patch("/probes/{pid}", summary="Change a probe (admin)", tags=["probes"])
def update_probe(pid: int, body: ProbeIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    """Only the fields given change. Setting a pull URL for the first time returns ``pull_secret`` once."""
    with db.conn() as c:
        p = probe_service.get(c, pid)
        current = {"name": p["name"], "description": p["description"], "pull_url": p["pull_url"],
                   "enabled": p["enabled"]}  # fmt: skip
        p, pull_secret = probe_service.update(c, tok, pid, current | body.model_dump(exclude_none=True))
    return probe_service.public(p) | ({"pull_secret": pull_secret} if pull_secret else {})


@router.post("/probes/{pid}/token", summary="Make a new probe token (admin)", tags=["probes"])
def new_probe_token(pid: int, tok: dict = Depends(admin)) -> dict[str, Any]:
    """The old token stops working; the new one is shown this once."""
    with db.conn() as c:
        p, secret = probe_service.new_token(c, tok, pid)
    return probe_service.public(p) | secret


@router.delete("/probes/{pid}", status_code=204, summary="Delete a probe (admin)", tags=["probes"])
def delete_probe(pid: int, tok: dict = Depends(admin)) -> None:
    """Monitors measured only from it fall back to the built-in probe; measurements are kept."""
    with db.conn() as c:
        probe_service.delete(c, tok, pid)


# --------------------------------------------------------------------------- channels
class ChannelIn(BaseModel):
    model_config = {"json_schema_extra": {"example": {
        "name": "NOC Slack", "kind": "slack", "url": "https://hooks.slack.com/services/T0/B0/x", "tags": ["core"],
    }}}  # fmt: skip

    name: str | None = None
    kind: Literal["email", "webhook", "slack", "teams"] | None = None
    recipients: str | None = Field(None, description="email: addresses, comma separated")
    url: str | None = Field(None, description="webhook, slack, teams: where to post")
    secret: str | None = Field(None, description="webhook: HMAC signing secret; omit to keep the current one")
    enabled: bool | None = None
    all_monitors: bool | None = Field(None, description="Gets every monitor's notifications")
    tags: list[str] | None = Field(None, description="Gets notifications of monitors with these tags")
    escalate_after_min: int | None = Field(
        None, ge=0, le=10080,
        description="Only alerts still unacknowledged after this many minutes (and their recovery); 0 = at once",
    )  # fmt: skip


def _channel_values(ch: dict) -> dict:
    cfg = ch["config"]
    return {"name": ch["name"], "kind": ch["kind"], "enabled": ch["enabled"], "all_monitors": ch["all_monitors"],
            "tags": ch["tags"], "recipients": cfg.get("recipients"), "url": cfg.get("url"),
            "escalate_after_min": ch.get("escalate_after_min")}  # fmt: skip


@router.get("/channels", summary="List channels (admin)", tags=["channels"])
def list_channels(tok: dict = Depends(admin)) -> list[dict[str, Any]]:
    with db.conn() as c:
        return [channel_service.public(ch) for ch in c.execute("SELECT * FROM channels ORDER BY name").fetchall()]


@router.post("/channels", status_code=201, summary="Create a channel (admin)", tags=["channels"])
def create_channel(body: ChannelIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    with db.conn() as c:
        return channel_service.public(
            channel_service.create(c, tok, {"enabled": True} | body.model_dump(exclude_none=True))
        )


@router.get("/channels/{cid}", summary="Get a channel (admin)", tags=["channels"])
def get_channel(cid: int, tok: dict = Depends(admin)) -> dict[str, Any]:
    with db.conn() as c:
        return channel_service.public(channel_service.get(c, cid))


@router.patch("/channels/{cid}", summary="Change a channel (admin)", tags=["channels"])
def update_channel(cid: int, body: ChannelIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    """Only the fields given change; the webhook secret is kept unless a new one is given."""
    with db.conn() as c:
        values = _channel_values(channel_service.get(c, cid)) | body.model_dump(exclude_none=True)
        return channel_service.public(channel_service.update(c, tok, cid, values))


@router.delete("/channels/{cid}", status_code=204, summary="Delete a channel (admin)", tags=["channels"])
def delete_channel(cid: int, tok: dict = Depends(admin)) -> None:
    with db.conn() as c:
        channel_service.delete(c, tok, cid)


@router.post("/channels/{cid}/test", summary="Send a test message now (admin)", tags=["channels"])
def test_channel(cid: int, tok: dict = Depends(admin)) -> dict[str, bool]:
    """Sent at once, not through the queue, so a failure is the response (400 with the error)."""
    with db.conn() as c:
        channel_service.send_test(c, tok, cid)
    return {"sent": True}


# --------------------------------------------------------------------------- users
class UserIn(BaseModel):
    username: str
    email: str = ""
    is_admin: bool = False


class UserChange(BaseModel):
    is_admin: bool | None = None
    disabled: bool | None = Field(None, description="A disabled user is logged out and their tokens stop working")


@router.get("/users", summary="List users (admin)", tags=["users"])
def list_users(tok: dict = Depends(admin)) -> list[dict[str, Any]]:
    with db.conn() as c:
        rows = c.execute(
            """SELECT u.*, (SELECT count(*) FROM passkeys p WHERE p.user_id = u.id) AS passkeys
               FROM users u ORDER BY username"""
        ).fetchall()
        return [user_service.public(u) for u in rows]


@router.post("/users", status_code=201, summary="Create a local user (admin)", tags=["users"])
def create_user(body: UserIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    """The response has ``temporary_password``, shown this once; it must be changed at first login."""
    with db.conn() as c:
        u, temp = user_service.create(c, tok, body.username, body.email, body.is_admin)
    return user_service.public(u) | {"temporary_password": temp}


@router.patch("/users/{uid}", summary="Grant or revoke admin, disable or enable (admin)", tags=["users"])
def update_user(uid: int, body: UserChange, tok: dict = Depends(admin)) -> dict[str, Any]:
    if body.is_admin is None and body.disabled is None:
        raise Invalid("Give is_admin and/or disabled.")
    with db.conn() as c:
        u = user_service.get(c, uid)
        if body.is_admin is not None and body.is_admin != u["is_admin"]:
            u = user_service.set_admin(c, tok, uid, body.is_admin)
        if body.disabled is not None and body.disabled != u["disabled"]:
            u = user_service.set_disabled(c, tok, uid, body.disabled)
        return user_service.public(u)


@router.post("/users/{uid}/reset-password", summary="New temporary password (admin)", tags=["users"])
def reset_password(uid: int, tok: dict = Depends(admin)) -> dict[str, Any]:
    with db.conn() as c:
        u, temp = user_service.reset_password(c, tok, uid)
    return user_service.public(u) | {"temporary_password": temp}


@router.post("/users/{uid}/two-factor/reset", summary="Turn off a user's two-factor login (admin)", tags=["users"])
def reset_two_factor(uid: int, tok: dict = Depends(admin)) -> dict[str, Any]:
    """For a user who lost their phone and recovery codes; the password alone logs in again."""
    with db.conn() as c:
        return user_service.public(user_service.reset_two_factor(c, tok, uid))


@router.delete("/users/{uid}", status_code=204, summary="Delete a user (admin)", tags=["users"])
def delete_user(uid: int, tok: dict = Depends(admin)) -> None:
    with db.conn() as c:
        user_service.delete(c, tok, uid)


# --------------------------------------------------------------------------- audit log
@router.get("/audit", summary="The audit log (admin)", tags=["audit"])
def audit_log(
    response: Response,
    object_type: str = "",
    object_id: str = "",
    username: str = "",
    since: datetime | None = None,
    page: Page = Depends(),
    tok: dict = Depends(admin),
) -> list[dict[str, Any]]:
    """Newest first. Filter by ``object_type`` (monitor, channel, maintenance, …), ``object_id``,
    ``username`` (as recorded; tokens show as "user (token name)") and ``since`` (ISO 8601)."""
    where = """(%(t)s = '' OR object_type = %(t)s) AND (%(i)s = '' OR object_id = %(i)s)
               AND (%(u)s = '' OR username ILIKE %(u)s || '%%') AND (%(s)s::timestamptz IS NULL OR time >= %(s)s)"""
    params = {"t": object_type, "i": object_id, "u": username, "s": since}
    with db.conn() as c:
        total = c.execute(f"SELECT count(*) AS n FROM audit_log WHERE {where}", params).fetchone()["n"]
        rows = c.execute(
            f"""SELECT id, time, username, action, object_type, object_id, summary, details FROM audit_log
                WHERE {where} ORDER BY time DESC, id DESC LIMIT %(l)s OFFSET %(o)s""",
            params | {"l": page.limit, "o": page.offset},
        ).fetchall()
    response.headers["X-Total-Count"] = str(total)
    return rows
