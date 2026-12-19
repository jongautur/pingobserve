# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance windows, status pages and incidents."""

from datetime import UTC, datetime
from typing import Any, Literal

from fastapi import APIRouter, Depends, Response
from pydantic import BaseModel, Field

from .. import db
from .. import maintenance as timing
from ..services import maintenance as maint
from ..services import status_pages as pages
from . import Page, admin, iso_or_none, token_auth, writer

router = APIRouter()


# --------------------------------------------------------------------------- maintenance
class MaintenanceIn(BaseModel):
    """Times are ISO 8601; without an offset they are local time (APP_TIMEZONE). A repeating window
    recurs at the same local time of day."""

    model_config = {"json_schema_extra": {"example": {
        "reason": "Router firmware", "starts_at": "2030-01-07T02:00:00+00:00",
        "ends_at": "2030-01-07T04:00:00+00:00", "repeat": "weekly", "scope": "tags", "tags": ["core"]}}}  # fmt: skip

    reason: str | None = None
    starts_at: datetime | None = None
    ends_at: datetime | None = None
    repeat: Literal["none", "daily", "weekly"] | None = None
    repeat_until: datetime | None = None
    scope: Literal["all", "tags", "monitors", "hosts"] | None = Field(None, description="Which monitors it covers")
    tags: list[str] | None = None
    monitor_ids: list[int] | None = None
    host_ids: list[int] | None = Field(None, description="With scope hosts: every check of these hosts")


def maint_out(w: dict, now: datetime | None = None) -> dict:
    now = now or datetime.now(UTC)
    nxt = timing.next_occurrence(w, now)
    keys = (
        "id",
        "reason",
        "starts_at",
        "ends_at",
        "repeat",
        "repeat_until",
        "tags",
        "monitor_ids",
        "host_ids",
        "created_at",
    )
    return {k: w.get(k) for k in keys} | {
        "scope": maint.scope_of(w),
        "active": timing.active(w, now),
        "next": {"start": nxt[0], "end": nxt[1]} if nxt else None,
    }


def _maint_form(values: dict) -> dict:
    out = {k: v for k, v in values.items() if v is not None}
    for k in ("starts_at", "ends_at", "repeat_until"):
        if isinstance(out.get(k), datetime):
            out[k] = iso_or_none(out[k])
    return out


@router.get("/maintenance", summary="List maintenance windows", tags=["maintenance"])
def list_maintenance(
    response: Response, when: Literal["", "active", "upcoming", "past"] = "", page: Page = Depends(),
    tok: dict = Depends(token_auth),
) -> list[dict[str, Any]]:  # fmt: skip
    """``when``: active (running now), upcoming (running or still to come) or past. Newest start first."""
    now = datetime.now(UTC)
    with db.conn() as c:
        rows = [maint_out(w, now) for w in c.execute("SELECT * FROM maintenance ORDER BY starts_at DESC").fetchall()]
    if when == "active":
        rows = [w for w in rows if w["active"]]
    elif when == "upcoming":
        rows = [w for w in rows if w["active"] or w["next"]]
    elif when == "past":
        rows = [w for w in rows if not (w["active"] or w["next"])]
    return page.apply(response, rows)


@router.post("/maintenance", status_code=201, summary="Plan maintenance", tags=["maintenance"])
def create_maintenance(body: MaintenanceIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        return maint_out(maint.create(c, tok, _maint_form({"repeat": "none", "scope": "all"} | body.model_dump())))


@router.get("/maintenance/{wid}", summary="Get a maintenance window", tags=["maintenance"])
def get_maintenance(wid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return maint_out(maint.get(c, wid))


@router.patch("/maintenance/{wid}", summary="Change a maintenance window", tags=["maintenance"])
def update_maintenance(wid: int, body: MaintenanceIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Only the fields given change."""
    with db.conn() as c:
        old = maint.get(c, wid)
        current = {k: old[k] for k in maint.COLUMNS if k != "all_monitors"} | {"scope": old["scope"]}
        return maint_out(maint.update(c, tok, wid, _maint_form(current | body.model_dump(exclude_none=True))))


@router.post("/maintenance/{wid}/end", summary="End maintenance now", tags=["maintenance"])
def end_maintenance(wid: int, tok: dict = Depends(writer)) -> dict[str, Any]:
    """A one-off window ends; a repeating one stops repeating."""
    with db.conn() as c:
        return maint_out(maint.end(c, tok, wid))


@router.delete("/maintenance/{wid}", status_code=204, summary="Delete a maintenance window", tags=["maintenance"])
def delete_maintenance(wid: int, tok: dict = Depends(writer)) -> None:
    with db.conn() as c:
        maint.delete(c, tok, wid)


# --------------------------------------------------------------------------- status pages
class EntryIn(BaseModel):
    public_name: str = Field(description="Shown on the page instead of the target")
    monitor_id: int | None = None
    tag: str | None = Field(None, description="Every monitor with this tag, as one row")
    host_id: int | None = Field(None, description="Every check of this host, as one row")
    group_name: str = ""


class StatusPageIn(BaseModel):
    model_config = {"json_schema_extra": {"example": {
        "slug": "services", "title": "Our services", "public": True,
        "entries": [{"public_name": "Website", "monitor_id": 3, "group_name": "Web"},
                    {"public_name": "Core network", "tag": "core"}]}}}  # fmt: skip

    slug: str | None = None
    title: str | None = None
    description: str | None = None
    logo_url: str | None = None
    public: bool | None = None
    show_latency: bool | None = None
    entries: list[EntryIn] | None = Field(None, description="Replaces the page's rows when given")


def page_out(c, p: dict) -> dict:
    keys = ("id", *pages.PAGE_FIELDS, "created_at", "updated_at")
    entries = [{k: e[k] for k in ("id", "group_name", "monitor_id", "tag", "host_id", "public_name")}
               for e in pages.entries_of(c, p["id"])]  # fmt: skip
    return {k: p.get(k) for k in keys} | {"entries": entries}


def _page_values(body: StatusPageIn, current: dict | None = None) -> tuple[dict, list[dict] | None]:
    given = body.model_dump(exclude_none=True, exclude={"entries"})
    d = pages.clean_page((current or {"public": True}) | given)
    entries = pages.clean_entries([e.model_dump() for e in body.entries]) if body.entries is not None else None
    return d, entries


@router.get("/status-pages", summary="List status pages", tags=["status pages"])
def list_status_pages(tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        return c.execute(
            """SELECT p.id, p.slug, p.title, p.public, p.updated_at,
                      (SELECT count(*) FROM incidents i WHERE i.page_id = p.id AND i.resolved_at IS NULL)
                      AS open_incidents
               FROM status_pages p ORDER BY title"""
        ).fetchall()


@router.post("/status-pages", status_code=201, summary="Create a status page (admin)", tags=["status pages"])
def create_status_page(body: StatusPageIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    d, entries = _page_values(body)
    with db.conn() as c:
        return page_out(c, pages.create_page(c, tok, d, entries or []))


@router.get("/status-pages/{pid}", summary="Get a status page and its rows", tags=["status pages"])
def get_status_page(pid: int, tok: dict = Depends(token_auth)) -> dict[str, Any]:
    with db.conn() as c:
        return page_out(c, pages.get(c, pid))


@router.patch("/status-pages/{pid}", summary="Change a status page (admin)", tags=["status pages"])
def update_status_page(pid: int, body: StatusPageIn, tok: dict = Depends(admin)) -> dict[str, Any]:
    """Only the fields given change; ``entries``, when given, replaces all rows."""
    with db.conn() as c:
        d, entries = _page_values(body, dict(pages.get(c, pid)))
        return page_out(c, pages.update_page(c, tok, pid, d, entries))


@router.delete("/status-pages/{pid}", status_code=204, summary="Delete a status page (admin)",
               tags=["status pages"])  # fmt: skip
def delete_status_page(pid: int, tok: dict = Depends(admin)) -> None:
    with db.conn() as c:
        pages.delete_page(c, tok, pid)


class IncidentIn(BaseModel):
    title: str
    message: str = Field(description="The first update")
    severity: Literal["info", "minor", "major"] = "minor"


class IncidentUpdateIn(BaseModel):
    status: Literal["investigating", "identified", "monitoring", "update", "resolved"] = "update"
    message: str


@router.get("/status-pages/{pid}/incidents", summary="Incidents, newest first", tags=["status pages"])
def list_incidents(pid: int, limit: int = 30, tok: dict = Depends(token_auth)) -> list[dict[str, Any]]:
    with db.conn() as c:
        pages.get(c, pid)
        return pages.incidents_of(c, pid, max(1, min(limit, 500)))


@router.post("/status-pages/{pid}/incidents", status_code=201, summary="Post an incident", tags=["status pages"])
def create_incident(pid: int, body: IncidentIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    with db.conn() as c:
        return pages.open_incident(c, tok, pid, body.title, body.message, body.severity)


@router.post("/status-pages/{pid}/incidents/{iid}/updates", status_code=201, summary="Post an incident update",
             tags=["status pages"])  # fmt: skip
def update_incident(pid: int, iid: int, body: IncidentUpdateIn, tok: dict = Depends(writer)) -> dict[str, Any]:
    """Status ``resolved`` closes the incident; any other status reopens it."""
    with db.conn() as c:
        return pages.update_incident(c, tok, pid, iid, body.status, body.message)
