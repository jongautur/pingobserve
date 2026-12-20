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

In pull mode (PROBE_LISTEN set) the probe doesn't call the server: it listens, and the server's
core process brings config and takes results (app/pull.py). With PROBE_BUFFER_FILE the unsent
rounds are also kept on disk, so a restart of the probe loses nothing either.
"""

import asyncio
import contextlib
import hmac
import json
import logging
import os
import secrets
import signal
import time
from collections import deque
from datetime import UTC, datetime

import httpx

from . import __version__
from .config import settings
from .probes import ProbeResult, ping_many, probe_monitor
from .security import local_probe_token

log = logging.getLogger("pingobserve.probe")


def _private(path: str):
    """Open for writing, readable by this user only (the buffer holds monitor targets)."""
    return os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600), "w")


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
        self.revision = 0
        self.saved_seq = 0  # last sequence number written to the buffer file
        self.wake = asyncio.Event()
        # Sequence numbers start again when the probe restarts; acks name the run they belong to.
        self.session = secrets.token_hex(8)  # set when the server is reachable again, to send the backlog at once
        self._tasks: set[asyncio.Task] = set()

    # ------------------------------------------------------------------ config
    async def sync(self) -> bool:
        """Fetch the monitor list if it changed. Returns True if it was replaced."""
        headers = {"If-None-Match": self.etag} if self.etag else {}
        r = await self.client.get("/api/probe/v1/config", headers=headers)
        if r.status_code == 304:
            return False
        r.raise_for_status()
        self.apply_config(r.json())
        self.etag = r.headers.get("etag")
        return True

    def apply_config(self, data: dict) -> None:
        if settings.probe_buffer_file:
            # Also kept on disk: a probe restarted while the server is down keeps measuring.
            with contextlib.suppress(OSError):
                tmp = f"{settings.probe_buffer_file}.config.tmp"
                with _private(tmp) as f:
                    json.dump(data, f, default=str)
                os.replace(tmp, f"{settings.probe_buffer_file}.config")
        self.monitors = {m["id"]: _parse(m) for m in data["monitors"]}
        self.revision = data["revision"]
        for mid in list(self.last_run):
            if mid not in self.monitors:
                del self.last_run[mid]
        log.info("Config revision %s: %d monitor(s)", data["revision"], len(self.monitors))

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
        rnd = {"monitor_id": m["id"], "time": ts.isoformat(), "sent": res.sent, "rtts": res.rtts, "error": res.error}
        if res.hops is not None:
            rnd["hops"] = res.hops
        self.buffer.append((self.seq, rnd))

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

    # ------------------------------------------------------------- pull mode
    def exchange(self, ack: int, config: dict | None, session: str | None = None) -> dict:
        """The server stored everything up to ``ack`` of ``session``; maybe new config. Returns the next rounds.

        An ack for another session (from before this probe restarted) is ignored: its numbers mean
        other rounds now. The server then gets some rounds twice, which it ignores."""
        if config:
            self.apply_config(config)
        if session == self.session:
            while self.buffer and self.buffer[0][0] <= ack:
                self.buffer.popleft()
        batch = [list(self.buffer[i]) for i in range(min(SEND_BATCH, len(self.buffer)))]
        return {"revision": self.revision, "rounds": batch, "version": __version__, "session": self.session}

    def pull_app(self, secret: str):
        from fastapi import FastAPI, Header, HTTPException

        app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

        @app.post("/exchange")
        def exchange(body: dict, authorization: str = Header("")):
            if not secret or not hmac.compare_digest(authorization, f"Bearer {secret}"):
                raise HTTPException(401, "bad secret")
            return self.exchange(int(body.get("ack") or 0), body.get("config"), body.get("session"))

        @app.get("/healthz")
        def healthz():
            return {"ok": True, "buffered": len(self.buffer), "monitors": len(self.monitors)}

        return app

    # ----------------------------------------------------------- disk buffer
    def load_buffer(self, path: str) -> None:
        if not self.monitors and os.path.exists(f"{path}.config"):
            with contextlib.suppress(OSError, ValueError, KeyError):
                with open(f"{path}.config") as f:
                    data = json.load(f)
                self.monitors = {m["id"]: _parse(m) for m in data["monitors"]}
                self.revision = data["revision"]
                log.info("Loaded the last config (%d monitor(s)) from disk", len(self.monitors))
        if not os.path.exists(path):
            return
        with open(path) as f:
            for line in f:
                with contextlib.suppress(ValueError):
                    seq, rnd = json.loads(line)
                    self.buffer.append((seq, rnd))
        if self.buffer:
            self.seq = self.saved_seq = self.buffer[-1][0]
            log.info("Loaded %d unsent round(s) from %s", len(self.buffer), path)

    def save_buffer(self, path: str) -> None:
        """Write the buffer atomically, if it changed."""
        last = self.buffer[-1][0] if self.buffer else 0
        if last == self.saved_seq and (self.buffer or not os.path.exists(path)):
            return
        tmp = f"{path}.tmp"
        with _private(tmp) as f:
            for item in self.buffer:
                f.write(json.dumps(item) + "\n")
        os.replace(tmp, path)
        self.saved_seq = last

    async def persist_loop(self, path: str) -> None:
        while True:
            await asyncio.sleep(5)
            try:
                await asyncio.to_thread(self.save_buffer, path)
            except OSError:
                log.exception("Couldn't write the buffer file %s", path)

    # ----------------------------------------------------------------- loops
    async def sync_loop(self) -> None:
        failing_since: float | None = None
        while True:
            try:
                await self.sync()
                if failing_since is not None:
                    log.info("Server reachable again after %ds", time.monotonic() - failing_since)
                    failing_since = None
                    self.wake.set()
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
                self.wake.clear()
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self.wake.wait(), delay)

    async def measure_loop(self) -> None:
        while True:
            self.start_due()
            await asyncio.sleep(TICK_SECONDS)

    async def run(self) -> None:
        loops = [self.measure_loop()]
        if settings.probe_buffer_file:
            self.load_buffer(settings.probe_buffer_file)
            loops.append(self.persist_loop(settings.probe_buffer_file))
        if settings.probe_listen:
            import uvicorn

            if not settings.probe_pull_secret:
                raise SystemExit("PROBE_LISTEN needs PROBE_PULL_SECRET (shown when the probe was added)")
            host, _, port = settings.probe_listen.rpartition(":")
            app = self.pull_app(settings.probe_pull_secret)
            # Listening on every interface is the point of PROBE_LISTEN=:8100; the secret guards it.
            server = uvicorn.Server(uvicorn.Config(app, host=host or "0.0.0.0", port=int(port), log_level="warning"))  # noqa: S104
            log.info("Probe started in pull mode, listening on %s", settings.probe_listen)
            loops.append(server.serve())
        else:
            log.info("Probe started, server %s", self.client.base_url)
            loops += [self.sync_loop(), self.send_loop()]
        try:
            await asyncio.gather(*loops)
        finally:
            if settings.probe_buffer_file:
                self.save_buffer(settings.probe_buffer_file)


def _short_response(r: httpx.Response) -> str:
    return f"HTTP {r.status_code} {r.text[:200]}"


def _short(e: Exception) -> str:
    if isinstance(e, httpx.HTTPStatusError):
        return _short_response(e.response)
    return f"{type(e).__name__}: {e}"


async def _serve(agent: Agent) -> None:
    # On SIGTERM (docker stop) cancel cleanly, so run() writes the buffer file one last time.
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    for sig in (signal.SIGTERM, signal.SIGINT):
        loop.add_signal_handler(sig, task.cancel)
    try:
        await agent.run()
    except asyncio.CancelledError:
        log.info("Stopped, %d unsent round(s)%s", len(agent.buffer),
                 " saved" if settings.probe_buffer_file else " lost")  # fmt: skip


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)  # one line per request every 2 s is noise
    token = settings.probe_token or local_probe_token(settings.secret_key)
    asyncio.run(_serve(Agent(settings.probe_server_url, token)))
