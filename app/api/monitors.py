# SPDX-License-Identifier: AGPL-3.0-or-later
"""Monitors, their graphs, events and MTR paths, share links, and quick watches."""

from datetime import UTC, datetime, timedelta
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from .. import db, push
from .. import series as graph_data
from ..monitor_form import FIELDS
from ..probes import display_target
from ..services import monitors as service
from ..services import share_links
from . import Page, token_auth, writer

router = APIRouter(tags=["monitors"])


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
    """Any monitor field (see GET /monitors for the names), and ``channel_ids``: the notification
    channels picked for this monitor itself. Omitted fields keep their default, or on PATCH their
    current value."""

    model_config = {"extra": "allow", "json_schema_extra": {"example": {
        "name": "Core router", "probe": "ping", "host": "192.0.2.1", "interval_s": 60, "pings": 20,
        "loss_threshold": 10, "tags": ["core"], "notify_emails": "noc@example.com"}}}  # fmt: skip


def _with_push_url(m: dict, token: str | None) -> dict:
    return out(m) | ({"push_url": push.push_url(token)} if token else {})


@router.get("/monitors", summary="List monitors")
def list_monitors(
    response: Response,
    tag: str = "",
    state: Literal["", *service.STATE_FILTERS] = "",
    q: str = "",
    page: Page = Depends(),
    tok: dict = Depends(token_auth),
) -> list[dict[str, Any]]:
    """Worst first, as the monitor list shows them. Filters: ``tag``, ``state`` (alert, ok, unknown,
    paused, pending, finished, muted, maintenance) and ``q`` (every word in the name, target, notes or
    tags). Each monitor has ``phase`` (its state, or paused/pending/finished) and ``maintenance``."""
    with db.conn() as c:
        rows = service.listing(c)
    rows = [m for m in rows if service.matches(m, q.strip(), tag.strip().lower(), state)]
    return [out(m) | {"phase": m["phase"], "maintenance": m["maintenance"]} for m in page.apply(response, rows)]


@router.post("/monitors", status_code=201, summary="Create a monitor")
def create_monitor(body: MonitorIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """For a push monitor the response includes ``push_url``, shown this once."""
    data = {"enabled": True, "alerts_enabled": True} | body.model_dump()
    with db.conn() as c:
        return _with_push_url(*service.create(c, tok, service.defaults() | data, data.get("channel_ids") or []))


@router.get("/monitors/{mid}", summary="Get a monitor")
def get_monitor(mid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return out(service.get(c, mid)) | {"channel_ids": service.channel_ids(c, mid)}


@router.patch("/monitors/{mid}", summary="Change a monitor")
def update_monitor(mid: int, body: MonitorIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Only the fields given change. ``channel_ids`` replaces the monitor's own channels when given."""
    changes = body.model_dump()
    with db.conn() as c:
        form = service.merged_form(c, mid, changes)
        return _with_push_url(*service.update(c, tok, mid, form, changes.get("channel_ids")))


@router.delete("/monitors/{mid}", status_code=204, summary="Delete a monitor and its data")
def delete_monitor(mid: int, tok: dict = Depends(writer)) -> None:
    with db.conn() as c:
        service.delete(c, tok, mid)


@router.post("/monitors/{mid}/pause", summary="Pause a monitor")
def pause_monitor(mid: int, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        return out(service.set_enabled(c, tok, mid, False))


@router.post("/monitors/{mid}/resume", summary="Resume a paused monitor")
def resume_monitor(mid: int, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        return out(service.set_enabled(c, tok, mid, True))


class MuteIn(BaseModel):
    minutes: int = Field(60, ge=0, le=60 * 24 * 30, description="0 unmutes")


@router.post("/monitors/{mid}/mute", summary="Mute notifications for a while (0 = unmute)")
def mute_monitor(mid: int, body: MuteIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    until = datetime.now(UTC) + timedelta(minutes=body.minutes) if body.minutes > 0 else None
    with db.conn() as c:
        return out(service.mute(c, tok, mid, until))


@router.post("/monitors/{mid}/ack", summary="Acknowledge the current alert")
def ack_monitor(mid: int, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Only a monitor in alert can be acknowledged; the acknowledgement ends when it recovers."""
    with db.conn() as c:
        return out(service.acknowledge(c, tok, mid))


@router.post("/monitors/{mid}/push-url", summary="Make a new push URL")
def new_push_url(mid: int, tok: dict = Depends(writer)) -> dict[str, str]:
    """Push monitors only. The old URL stops working; the new one is shown this once."""
    with db.conn() as c:
        return {"push_url": service.new_push_url(c, tok, mid)}


class BulkIn(BaseModel):
    ids: list[int]
    action: Literal["pause", "resume", "delete", "add_tag", "remove_tag", "mute", "unmute"]
    tags: list[str] = Field(default_factory=list, description="For add_tag and remove_tag")
    minutes: int = Field(60, ge=1, le=60 * 24 * 30, description="For mute")


@router.post("/monitors/bulk", summary="Apply one action to several monitors")
def bulk(body: BulkIn, tok: dict = Depends(writer)) -> dict[str, int]:
    until = datetime.now(UTC) + timedelta(minutes=body.minutes)
    with db.conn() as c:
        return {"changed": service.bulk(c, tok, body.ids, body.action, body.tags, until)}


@router.get("/monitors/{mid}/series", summary="Measurements for a graph")
def monitor_series(mid: int, range: str = "3h", probe: int = 0, tok: dict = Depends(token_auth)):  # noqa: A002
    """``range``: 1h, 3h, 12h, 24h, 7d, 30d, 1y, or window (a quick watch's time window). ``data`` holds
    columns: ``t`` (unix seconds), ``median``, ``min``/``max``, ``p10``…``p90`` (ms), ``loss`` (%);
    ``stats`` the totals for the range, ``maintenance`` the maintenance intervals."""
    with db.conn() as c:
        m = service.get(c, mid)
        return graph_data.payload(c, m, range, probe or m["probe_ids"][0])


@router.get("/monitors/{mid}/events", summary="Alerts, recoveries and summaries of one monitor")
def monitor_events(mid: int, limit: int = 50, tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        service.get(c, mid)
        return c.execute(
            "SELECT id, time, kind, message FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT %s",
            (mid, max(1, min(limit, 1000))),
        ).fetchall()


@router.get("/monitors/{mid}/path", summary="MTR path (hops) of one round")
def monitor_path(mid: int, probe: int = 0, at: datetime | None = None, tok: dict = Depends(token_auth)) -> dict:
    """The latest round, or the one at or before ``at`` (ISO 8601). MTR monitors only have hops."""
    with db.conn() as c:
        m = service.get(c, mid)
        when, hops = service.path(c, mid, probe or m["probe_ids"][0], at)
    keys = ("hop", "host", "sent", "loss", "best", "avg", "worst")
    return {"time": when, "hops": [{k: h.get(k) for k in keys} for h in hops]}


@router.get("/events", summary="Recent events of all monitors")
def all_events(
    response: Response,
    since: datetime | None = None,
    kind: str = "",
    page: Page = Depends(),
    tok: dict = Depends(token_auth),
) -> list[dict[str, Any]]:
    """Newest first; ``since`` (ISO 8601) defaults to 24 hours ago, ``kind`` filters (alert, recovery, …)."""
    since = since or datetime.now(UTC) - timedelta(hours=24)
    with db.conn() as c:
        rows = c.execute(
            """SELECT e.id, e.time, e.kind, e.message, e.monitor_id, m.name AS monitor_name
               FROM events e LEFT JOIN monitors m ON m.id = e.monitor_id
               WHERE e.time >= %s AND (%s = '' OR e.kind = %s) ORDER BY e.time DESC LIMIT 10000""",
            (since, kind, kind),
        ).fetchall()
    return page.apply(response, rows)


# --------------------------------------------------------------------------- share links
class ShareIn(BaseModel):
    period: Literal["window", "24h", "7d", "live"] = "live"
    days: Literal[1, 7, 30, 90] = 7
    show_target: bool = False
    note: str = ""


@router.get("/monitors/{mid}/share-links", summary="Share links that still work", tags=["share links"])
def list_share_links(mid: int, tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        return share_links.list_for(c, mid)


@router.post("/monitors/{mid}/share-links", status_code=201, summary="Make a share link", tags=["share links"])
def create_share_link(mid: int, body: ShareIn, tok: dict = Depends(writer)) -> dict[str, str]:
    """``window`` shows a quick watch's time window; the URL is shown this once."""
    with db.conn() as c:
        return {"url": share_links.create(c, tok, mid, body.period, body.days, body.show_target, body.note)}


@router.delete("/monitors/{mid}/share-links/{lid}", status_code=204, summary="Revoke a share link",
               tags=["share links"])  # fmt: skip
def revoke_share_link(mid: int, lid: int, tok: dict = Depends(writer)) -> None:
    with db.conn() as c:
        share_links.revoke(c, tok, mid, lid)


# --------------------------------------------------------------------------- quick watch
class QuickWatchIn(BaseModel):
    model_config = {"json_schema_extra": {"example": {
        "target": "customer-router.example.net", "hours": 8, "emails": "noc@example.com"}}}  # fmt: skip

    target: str = Field(description="Host or IP (ping), host:port (TCP) or an http(s):// URL")
    hours: float = Field(8, gt=0, le=24 * 31)
    starts_at: datetime | None = Field(None, description="Later start (ISO 8601); now if omitted")
    emails: str = Field(description="Who gets the summary when it ends, comma separated")
    name: str = ""
    notes: str = ""
    alerts: bool = Field(False, description="Also alert while it runs")
    share_in_summary: bool = Field(False, description="Put a 30-day share link in the summary")


@router.post("/quick-watch", status_code=201, summary="Watch a target for a while and email a summary")
def quick_watch(body: QuickWatchIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        m = service.quick_watch(c, tok, body.target, body.hours, body.starts_at, body.emails, body.name,
                                body.notes, body.alerts, body.share_in_summary)  # fmt: skip
    return out(m)
