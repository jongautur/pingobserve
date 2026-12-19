# SPDX-License-Identifier: AGPL-3.0-or-later
"""API for probes: they fetch the monitors to run and send back their rounds.

Every request carries ``Authorization: Bearer <token>``. The built-in probe's token is derived
from SECRET_KEY (security.local_probe_token); remote probes get their own token when they are
registered. The API is versioned in its path so probes and server can be upgraded separately.
"""

import logging
from datetime import UTC, datetime, timedelta
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request, Response
from pydantic import BaseModel, Field, field_validator

from . import __version__, alerts, db
from .config import settings
from .security import hash_token

log = logging.getLogger(__name__)

router = APIRouter(prefix="/api/probe/v1", tags=["probe"])

MAX_BATCH = 5000
MAX_ATTEMPTS = 1000
CLOCK_SKEW = timedelta(minutes=5)
LAST_SEEN_EVERY = timedelta(seconds=30)

# What a probe needs to know about a monitor, and nothing more.
CONFIG_COLUMNS = (
    "id, probe, host, port, url, http_method, expected_status, http_keyword, verify_tls, timeout_ms, "
    "interval_s, pings, mode, starts_at, ends_at"
)


def current_probe(
    authorization: Annotated[str | None, Header()] = None, user_agent: Annotated[str | None, Header()] = None
) -> dict:
    scheme, _, token = (authorization or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "missing probe token", headers={"WWW-Authenticate": "Bearer"})
    version = (user_agent or "")[:100] or None
    with db.conn() as c:
        probe = c.execute(
            "SELECT id, name, kind, last_seen, version FROM probes WHERE token_hash = %s AND enabled",
            (hash_token(token),),
        ).fetchone()
        # Probes call every second or two; only write when it tells us something new.
        if probe and (probe["version"] != version or _stale(probe["last_seen"])):
            c.execute("UPDATE probes SET last_seen = now(), version = %s WHERE id = %s", (version, probe["id"]))
    if probe is None:
        raise HTTPException(401, "unknown or disabled probe token", headers={"WWW-Authenticate": "Bearer"})
    return probe


def _stale(last_seen: datetime | None) -> bool:
    return last_seen is None or datetime.now(UTC) - last_seen > LAST_SEEN_EVERY


@router.get("/config")
def config(request: Request, response: Response, probe: dict = Depends(current_probe)):
    """Monitors this probe should run. Answers 304 if nothing changed since the ETag the probe sent."""
    with db.conn() as c:
        revision = c.execute("SELECT revision FROM config_state").fetchone()["revision"]
        etag = f'"{revision}"'
        if request.headers.get("if-none-match") == etag:
            return Response(status_code=304, headers={"ETag": etag})
        # Every monitor runs on the built-in probe for now; per-probe assignment comes with remote probes.
        monitors = c.execute(
            f"""SELECT {CONFIG_COLUMNS} FROM monitors
                WHERE enabled AND (mode = 'continuous' OR ends_at > now())
                ORDER BY id"""
        ).fetchall()
    response.headers["ETag"] = etag
    return {"revision": revision, "probe": probe["name"], "server_version": __version__, "monitors": monitors}


class Round(BaseModel):
    monitor_id: int
    time: datetime
    sent: int = Field(ge=1, le=MAX_ATTEMPTS)
    rtts: list[float | None] = Field(max_length=MAX_ATTEMPTS)  # one per attempt, null = failed, in ms
    error: str | None = Field(default=None, max_length=500)

    @field_validator("time")
    @classmethod
    def aware(cls, v: datetime) -> datetime:
        if v.tzinfo is None:
            raise ValueError("time needs a time zone")
        return v.astimezone(UTC)


class Batch(BaseModel):
    rounds: list[Round] = Field(max_length=MAX_BATCH)


@router.post("/results")
def results(batch: Batch, probe: dict = Depends(current_probe)):
    """Store a batch of rounds. Safe to repeat: rounds already stored are ignored."""
    now = datetime.now(UTC)
    oldest = now - timedelta(days=settings.raw_retention_days)
    accepted, rejected = [], 0
    for r in batch.rounds:
        if r.time > now + CLOCK_SKEW or r.time < oldest or len(r.rtts) > r.sent:
            rejected += 1
            continue
        accepted.append(r.model_dump())
    with db.conn() as c:
        with c.transaction():
            stored = alerts.ingest(c, probe["id"], accepted)
    if rejected:
        log.warning("Probe %s: rejected %d round(s) with a bad time or attempt count", probe["name"], rejected)
    # skipped = already stored, or for a monitor that no longer exists
    return {"stored": stored, "skipped": len(accepted) - stored, "rejected": rejected}
