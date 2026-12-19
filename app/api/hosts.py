# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hosts: one machine or device with several checks (ping, TCP ports, HTTPS, certificate, …)."""

from datetime import UTC, datetime, timedelta
from typing import Any

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from .. import db
from ..services import hosts as service
from ..services import monitors as monitor_service
from . import Page, token_auth, writer
from .monitors import MuteIn, _with_push_url
from .monitors import out as monitor_out

router = APIRouter(tags=["hosts"])


def out(h: dict, checks: list[dict] | None = None) -> dict:
    d = {k: h[k] for k in ("id", "name", "address", "tags", "notes", "created_at", "updated_at")}
    if checks is not None:
        d |= {
            "phase": service.worst(checks),
            "checks": [monitor_out(m) | {"phase": m["phase"], "maintenance": m["maintenance"]} for m in checks],
        }
    return d


class HostIn(BaseModel):
    model_config = {"json_schema_extra": {"example": {
        "name": "Core router", "address": "192.0.2.1", "tags": ["core"],
        "checks": [{"probe": "ping"}, {"probe": "tcp", "port": 22}, {"probe": "tls", "port": 443}]}}}  # fmt: skip

    name: str | None = None
    address: str | None = Field(None, description="Host name or IP address the checks measure")
    tags: list[str] | None = Field(None, description="Also given to the checks made with the host")
    notes: str | None = None
    checks: list[dict[str, Any]] = Field(
        default_factory=list,
        description="On create only: monitors to make on the host, each with any monitor fields. "
        "The address is the host's; an HTTP check without a url gets https://<address>/.",
    )


@router.get("/hosts", summary="List hosts")
def list_hosts(response: Response, page: Page = Depends(), tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    """Worst first. Each host has ``phase`` (its worst check's) and its ``checks``, as GET /monitors shows them."""
    with db.conn() as c:
        hosts = service.listing(c)
    return [out(h, h["checks"]) for h in page.apply(response, hosts)]


@router.post("/hosts", status_code=201, summary="Create a host, with its checks")
def create_host(body: HostIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        h, _made = service.create(c, tok, body.model_dump(exclude={"checks"}), body.checks)
        return out(h, service.checks_of(c, h["id"]))


@router.get("/hosts/{hid}", summary="Get a host and its checks")
def get_host(hid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return out(service.get(c, hid), service.checks_of(c, hid))


@router.patch("/hosts/{hid}", summary="Change a host")
def update_host(hid: int, body: HostIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Only the fields given change. A new address is used by every check that measures the host
    (not HTTP checks, which keep their URL)."""
    with db.conn() as c:
        h = service.update(c, tok, hid, body.model_dump(exclude={"checks"}, exclude_none=True))
        return out(h, service.checks_of(c, hid))


@router.delete("/hosts/{hid}", status_code=204, summary="Delete a host")
def delete_host(hid: int, with_checks: bool = False, tok: dict = Depends(writer)) -> None:
    """Its checks stay, as standalone monitors, unless ``with_checks=true`` (then they and their data go too)."""
    with db.conn() as c:
        service.delete(c, tok, hid, with_checks)


@router.post("/hosts/{hid}/checks", status_code=201, summary="Add a check to a host")
def add_check(hid: int, body: dict[str, Any], tok: dict = Depends(writer)) -> dict[str, Any]:
    """Any monitor fields; the host's address is used. Existing monitors move to a host with
    PATCH /monitors/{id} and ``host_id`` (``null`` takes one off)."""
    with db.conn() as c:
        service.get(c, hid)
        data = monitor_service.defaults(enabled=True, alerts_enabled=True) | body | {"host_id": hid}
        return _with_push_url(*monitor_service.create(c, tok, data, body.get("channel_ids") or []))


@router.post("/hosts/{hid}/mute", summary="Mute every check of a host (0 = unmute)")
def mute_host(hid: int, body: MuteIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes > 0 else None
    with db.conn() as c:
        service.mute(c, tok, hid, until)
        return out(service.get(c, hid), service.checks_of(c, hid))
