# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probe agent against a fake server (no database or network needed)."""

import asyncio
import json
from datetime import UTC, datetime, timedelta

import httpx
import pytest

from app import probe_agent
from app.probes import ProbeResult

NOW = datetime.now(UTC)
MON = {"id": 1, "probe": "ping", "host": "192.0.2.1", "interval_s": 60, "pings": 5, "mode": "continuous"}


class FakeServer:
    def __init__(self):
        self.revision = 1
        self.monitors = [MON]
        self.received: list[dict] = []
        self.fail_results: int | None = None  # status code to answer /results with

    def __call__(self, request: httpx.Request) -> httpx.Response:
        assert request.headers["authorization"] == "Bearer tok"
        if request.url.path == "/api/probe/v1/config":
            etag = f'"{self.revision}"'
            if request.headers.get("if-none-match") == etag:
                return httpx.Response(304)
            body = {"revision": self.revision, "monitors": self.monitors}
            return httpx.Response(200, json=body, headers={"ETag": etag})
        if request.url.path == "/api/probe/v1/results":
            if self.fail_results:
                return httpx.Response(self.fail_results, text="nope")
            rounds = json.loads(request.content)["rounds"]
            self.received += rounds
            return httpx.Response(200, json={"stored": len(rounds), "skipped": 0, "rejected": 0})
        return httpx.Response(404)


@pytest.fixture
def server():
    return FakeServer()


@pytest.fixture
def agent(server):
    return probe_agent.Agent("http://server", "tok", transport=httpx.MockTransport(server))


def run(coro):
    return asyncio.run(coro)


def test_sync_uses_etag(agent, server):
    assert run(agent.sync()) is True
    assert list(agent.monitors) == [1]
    assert run(agent.sync()) is False  # 304
    server.revision, server.monitors = 2, []
    assert run(agent.sync()) is True
    assert agent.monitors == {}


def test_sync_parses_windows(agent, server):
    server.monitors = [
        {**MON, "mode": "scheduled", "starts_at": NOW.isoformat(), "ends_at": (NOW + timedelta(hours=1)).isoformat()}
    ]
    run(agent.sync())
    assert agent.monitors[1]["ends_at"] == NOW + timedelta(hours=1)


@pytest.mark.parametrize(
    ("start", "end", "active"),
    [(-1, 1, True), (1, 2, False), (-2, -1, False)],
)
def test_is_active_follows_window(start, end, active):
    m = {**MON, "mode": "scheduled", "starts_at": NOW + timedelta(hours=start), "ends_at": NOW + timedelta(hours=end)}
    assert probe_agent.is_active(m, NOW) is active


def test_due_respects_interval_and_running(agent):
    agent.monitors = {1: MON, 2: {**MON, "id": 2}}
    assert {m["id"] for m in agent.due(1000.0, NOW)} == {1, 2}
    agent.last_run = {1: 990.0}
    agent.running = {2}
    assert agent.due(1000.0, NOW) == []
    assert [m["id"] for m in agent.due(1050.0, NOW)] == [1]


def test_flush_sends_and_forgets(agent, server):
    for i in range(3):
        agent.record(MON, NOW + timedelta(minutes=i), ProbeResult(sent=5, rtts=[1.0] * 5))
    assert run(agent.flush()) == 3
    assert len(server.received) == 3 and not agent.buffer
    assert server.received[0] == {"monitor_id": 1, "time": NOW.isoformat(), "sent": 5, "rtts": [1.0] * 5, "error": None}


def test_flush_keeps_rounds_when_server_is_down(agent, server):
    agent.record(MON, NOW, ProbeResult(sent=5, rtts=[None] * 5, error="5× timeout"))
    server.fail_results = 503
    with pytest.raises(httpx.HTTPStatusError):
        run(agent.flush())
    assert len(agent.buffer) == 1
    server.fail_results = None
    assert run(agent.flush()) == 1 and not agent.buffer


def test_flush_drops_a_batch_the_server_will_never_take(agent, server):
    agent.record(MON, NOW, ProbeResult(sent=5, rtts=[1.0] * 5))
    server.fail_results = 422
    assert run(agent.flush()) == 0
    assert not agent.buffer


def test_full_buffer_drops_oldest(agent, monkeypatch):
    agent.buffer = probe_agent.deque(maxlen=2)
    for i in range(3):
        agent.record(MON, NOW + timedelta(minutes=i), ProbeResult(sent=1, rtts=[1.0]))
    assert agent.dropped == 1
    assert [r["time"] for _s, r in agent.buffer] == [(NOW + timedelta(minutes=i)).isoformat() for i in (1, 2)]


def test_rounds_added_during_a_send_are_kept(agent, server):
    """New rounds arrive while a batch is in flight; only the sent ones may be forgotten."""
    agent.record(MON, NOW, ProbeResult(sent=1, rtts=[1.0]))
    original = server.__call__
    calls = []

    def slow(request):
        if request.url.path.endswith("/results") and not calls:
            calls.append(1)
            agent.record(MON, NOW + timedelta(minutes=1), ProbeResult(sent=1, rtts=[2.0]))
        return original(request)

    agent.client._transport = httpx.MockTransport(slow)
    run(agent.flush())
    assert [r["rtts"] for r in server.received] == [[1.0], [2.0]]
    assert not agent.buffer
