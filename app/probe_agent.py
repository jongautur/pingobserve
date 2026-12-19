# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probe: runs the measurements and sends them to the server. Needs no database.

Run with:  python -m app probe

- Every PROBE_SYNC_SECONDS it asks the server for its monitors. The server answers 304 unless
  something changed, so changes in the UI still apply within seconds, at almost no cost.
- It schedules rounds itself, so measuring keeps going while the server is unreachable.
- Results are buffered and sent in batches. A batch that fails is sent again later (the server
  ignores rounds it already has); if the buffer fills up during a long outage the oldest rounds
  are dropped first.

The built-in probe needs no setup: it derives its token from SECRET_KEY. A remote probe is given
PROBE_SERVER_URL and its own PROBE_TOKEN.
"""

import asyncio
import logging
import time
from collections import deque
from datetime import UTC, datetime

import httpx

from . import __version__
from .config import settings
from .probes import ProbeResult, ping_many, probe_monitor
from .security import local_probe_token

log = logging.getLogger("pingobserve.probe")

TICK_SECONDS = 1
SEND_BATCH = 1000
MAX_BACKOFF = 60


def is_active(m: dict, now: datetime) -> bool:
    if m["mode"] != "scheduled":
        return True
    return m["starts_at"] is not None and m["starts_at"] <= now < m["ends_at"]


def _parse(m: dict) -> dict:
    for k in ("starts_at", "ends_at"):
        if m.get(k):
            m[k] = datetime.fromisoformat(m[k])
    return m


class Agent:
    def __init__(self, server_url: str, token: str, transport: httpx.AsyncBaseTransport | None = None):
        self.client = httpx.AsyncClient(
            base_url=server_url.rstrip("/"),
            headers={"Authorization": f"Bearer {token}", "User-Agent": f"pingobserve-probe/{__version__}"},
            timeout=30,
            transport=transport,
        )
        self.etag: str | None = None
        self.monitors: dict[int, dict] = {}
        self.last_run: dict[int, float] = {}
        self.running: set[int] = set()
        self.buffer: deque[tuple[int, dict]] = deque(maxlen=settings.probe_buffer)  # (sequence, round)
        self.seq = 0
        self.dropped = 0
        self.send_failures = 0
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ config
    async def sync(self) -> bool:
        """Fetch the monitor list if it changed. Returns True if it was replaced."""
        headers = {"If-None-Match": self.etag} if self.etag else {}
        r = await self.client.get("/api/probe/v1/config", headers=headers)
        if r.status_code == 304:
            return False
        r.raise_for_status()
        data = r.json()
        self.monitors = {m["id"]: _parse(m) for m in data["monitors"]}
        self.etag = r.headers.get("etag")
        for mid in list(self.last_run):
            if mid not in self.monitors:
                del self.last_run[mid]
        log.info("Config revision %s: %d monitor(s)", data["revision"], len(self.monitors))
        return True

    # ------------------------------------------------------------- measuring
    def due(self, now_mono: float, now: datetime) -> list[dict]:
        return [
            m
            for m in self.monitors.values()
            if is_active(m, now)
            and m["id"] not in self.running
            and now_mono - self.last_run.get(m["id"], -1e9) >= m["interval_s"]
        ]

    def record(self, m: dict, ts: datetime, res: ProbeResult | None) -> None:
        if res is None:
            return
        if len(self.buffer) == self.buffer.maxlen:
            self.dropped += 1
            if self.dropped % 1000 == 1:
                log.error("Result buffer is full; dropping the oldest rounds (%d so far)", self.dropped)
        self.seq += 1
        self.buffer.append(
            (
                self.seq,
                {"monitor_id": m["id"], "time": ts.isoformat(), "sent": res.sent, "rtts": res.rtts, "error": res.error},
            )
        )

    def _spawn(self, coro) -> None:
        task = asyncio.create_task(coro)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)

    async def run_ping_batch(self, monitors: list[dict], count: int) -> None:
        """Ping monitors with the same count share fping invocations."""
        ts = datetime.now(UTC)
        try:
            by_host = await ping_many([m["host"] for m in monitors], count)
            for m in monitors:
                self.record(m, ts, by_host.get(m["host"]))
        except Exception:  # noqa: BLE001
            log.exception("Ping batch failed")
        finally:
            self.running.difference_update(m["id"] for m in monitors)

    async def run_single(self, m: dict) -> None:
        ts = datetime.now(UTC)
        try:
            self.record(m, ts, await probe_monitor(m))
        except Exception:  # noqa: BLE001
            log.exception("Probe failed for monitor %s", m["id"])
        finally:
            self.running.discard(m["id"])

    def start_due(self) -> None:
        now_mono = time.monotonic()
        groups: dict[int, list[dict]] = {}
        for m in self.due(now_mono, datetime.now(UTC)):
            self.running.add(m["id"])
            self.last_run[m["id"]] = now_mono
            if m["probe"] == "ping":
                groups.setdefault(m["pings"], []).append(m)
            else:
                self._spawn(self.run_single(m))
        for count, ms in groups.items():
            self._spawn(self.run_ping_batch(ms, count))

    # --------------------------------------------------------------- sending
    async def flush(self) -> int:
        """Send buffered rounds. Returns how many were delivered; raises if the server can't take them."""
        sent = 0
        while self.buffer:
            batch = [self.buffer[i] for i in range(min(SEND_BATCH, len(self.buffer)))]
            r = await self.client.post("/api/probe/v1/results", json={"rounds": [rnd for _seq, rnd in batch]})
            if r.status_code in (400, 413, 422):
                # The server will never accept this batch; holding on to it would block everything behind it.
                log.error("Server rejected %d round(s), dropping them: %s", len(batch), _short_response(r))
            else:
                r.raise_for_status()
                sent += len(batch)
            # Forget what was sent. New rounds may have been added meanwhile (and, with a full
            # buffer, the oldest dropped), so go by sequence number rather than by count.
            last = batch[-1][0]
            while self.buffer and self.buffer[0][0] <= last:
                self.buffer.popleft()
        return sent

    # ----------------------------------------------------------------- loops
    async def sync_loop(self) -> None:
        failing_since: float | None = None
        while True:
            try:
                await self.sync()
                if failing_since is not None:
                    log.info("Server reachable again after %ds", time.monotonic() - failing_since)
                    failing_since = None
            except Exception as e:  # noqa: BLE001 – keep running the monitors we have
                if failing_since is None:  # once per outage, not every couple of seconds
                    failing_since = time.monotonic()
                    log.warning("Can't reach the server, measuring on with the monitors we have: %s", _short(e))
            await asyncio.sleep(settings.probe_sync_seconds)

    async def send_loop(self) -> None:
        while True:
            try:
                await self.flush()
                self.send_failures = 0
                await asyncio.sleep(TICK_SECONDS)
            except Exception as e:  # noqa: BLE001
                self.send_failures += 1
                delay = min(2**self.send_failures, MAX_BACKOFF)
                log.warning("Couldn't send %d round(s), retrying in %ds: %s", len(self.buffer), delay, _short(e))
                await asyncio.sleep(delay)

    async def measure_loop(self) -> None:
        while True:
            self.start_due()
            await asyncio.sleep(TICK_SECONDS)

    async def run(self) -> None:
        log.info("Probe started, server %s", self.client.base_url)
        await asyncio.gather(self.sync_loop(), self.send_loop(), self.measure_loop())


def _short_response(r: httpx.Response) -> str:
    return f"HTTP {r.status_code} {r.text[:200]}"


def _short(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return _short_response(e.response)
    return f"{type(e).__name__}: {e}"


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    token = settings.probe_token or local_probe_token(settings.secret_key)
    asyncio.run(Agent(settings.probe_server_url, token).run())
