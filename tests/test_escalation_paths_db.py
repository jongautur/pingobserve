# SPDX-License-Identifier: AGPL-3.0-or-later
"""0.7: escalation of unacknowledged alerts, route changes, and traceroutes after a ping monitor alerts."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient
from psycopg.types.json import Jsonb

from app import alerts, db
from app.config import settings
from app.main import app
from app.security import local_probe_token

from .conftest import needs_db
from .test_pipeline_db import add_monitor, q, rnd

pytestmark = needs_db


@pytest.fixture
def client(app_db):
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {local_probe_token(settings.secret_key)}"
        yield c


def post(client, *rounds):
    return client.post("/api/probe/v1/results", json={"rounds": list(rounds)}).json()


def add_channel(name: str, escalate: int | None = None, **kw) -> int:
    cols = {"name": name, "kind": "webhook", "config": Jsonb({"url": "https://hooks.example.com/x"}),
            "all_monitors": True, "escalate_after_min": escalate} | kw  # fmt: skip
    with db.conn() as c:
        return c.execute(
            f"INSERT INTO channels ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            list(cols.values()),
        ).fetchone()["id"]


def escalate() -> int:
    with db.conn() as c:
        with c.transaction():
            return alerts.escalate(c)


def outbox_to(cid: int) -> list[str]:
    return [r["subject"].split(" ")[2] for r in q("SELECT subject FROM outbox WHERE channel_id = %s ORDER BY id", cid)]


# --------------------------------------------------------------------------- escalation
def test_unacknowledged_alert_escalates_once_then_recovers(client):
    noc = add_channel("noc")
    oncall = add_channel("on-call", escalate=15)
    mid = add_monitor(consecutive=1)
    t0 = datetime.now(UTC) - timedelta(minutes=20)
    post(client, rnd(mid, t0, ok=False))
    # The alert goes to the ordinary channel at once, not to the escalation channel.
    assert outbox_to(noc) == ["ALERT"] and outbox_to(oncall) == []

    assert escalate() == 1  # open for 20 minutes, unacknowledged: escalates
    assert escalate() == 0  # … once
    assert outbox_to(oncall) == ["ESCALATED"]
    assert q("SELECT kind FROM events WHERE monitor_id = %s ORDER BY id", mid)[-1]["kind"] == "escalation"
    payload = q("SELECT payload FROM outbox WHERE channel_id = %s", oncall)[0]["payload"]
    assert payload["event"] == "escalation" and payload["monitor"]["id"] == mid

    # The recovery goes to both: the escalation channel was told about the alert.
    post(client, rnd(mid, t0 + timedelta(minutes=1)))
    assert outbox_to(noc) == ["ALERT", "RECOVERED"] and outbox_to(oncall) == ["ESCALATED", "RECOVERED"]


def test_no_escalation_when_acknowledged_muted_too_early_or_not_routed(client):
    oncall = add_channel("on-call", escalate=15, all_monitors=False, tags=["core"])
    t0 = datetime.now(UTC) - timedelta(minutes=20)
    acked = add_monitor(name="acked", consecutive=1, tags=["core"])
    muted = add_monitor(name="muted", consecutive=1, tags=["core"])
    fresh = add_monitor(name="fresh", consecutive=1, tags=["core"])
    other = add_monitor(name="other", consecutive=1, tags=["edge"])
    for mid in (acked, muted, other):
        post(client, rnd(mid, t0, ok=False))
    post(client, rnd(fresh, datetime.now(UTC) - timedelta(minutes=5), ok=False))
    with db.conn() as c:
        c.execute("UPDATE monitors SET acked_at = now() WHERE id = %s", (acked,))
        c.execute("UPDATE monitors SET muted_until = now() + interval '1 hour' WHERE id = %s", (muted,))
    assert escalate() == 0 and outbox_to(oncall) == []
    # The recovery of an alert that never escalated doesn't go to the escalation channel either.
    post(client, rnd(acked, t0 + timedelta(minutes=1)))
    assert outbox_to(oncall) == []


def test_an_alert_announced_late_still_escalates(client):
    """An alert held back by maintenance or mute isn't announced, so it can't escalate until it is."""
    oncall = add_channel("on-call", escalate=15)
    mid = add_monitor(consecutive=1, muted_until=datetime.now(UTC) + timedelta(hours=1))
    post(client, rnd(mid, datetime.now(UTC) - timedelta(minutes=20), ok=False))
    assert q("SELECT alert_notified FROM monitors WHERE id = %s", mid)[0]["alert_notified"] is False
    assert escalate() == 0 and outbox_to(oncall) == []


def test_escalation_setting_through_the_api(app_db):
    from app.services import channels as service

    actor = {"id": None, "username": "test", "role": "admin"}
    with db.conn() as c:
        ch = service.create(c, actor, {"name": "x", "kind": "slack", "url": "https://hooks.slack.com/a",
                                       "enabled": True, "escalate_after_min": 30})  # fmt: skip
        assert ch["escalate_after_min"] == 30 and service.public(ch)["escalate_after_min"] == 30
        ch = service.update(c, actor, ch["id"], {"name": "x", "kind": "slack", "url": "https://hooks.slack.com/a",
                                                 "enabled": True, "escalate_after_min": 0})  # fmt: skip
        assert ch["escalate_after_min"] is None  # 0 = at once
        with pytest.raises(service.Invalid):
            service.update(c, actor, ch["id"], {"name": "x", "kind": "slack", "url": "https://hooks.slack.com/a",
                                                "escalate_after_min": "soon"})  # fmt: skip


# --------------------------------------------------------------------------- paths
def hops(*hosts):
    return [{"hop": i, "host": h, "sent": 5, "loss": 0, "best": 1.0, "avg": 2.0, "worst": 3.0}
            for i, h in enumerate(hosts, 1)]  # fmt: skip


def route_events(mid):
    return [r["message"] for r in q("SELECT message FROM events WHERE monitor_id = %s AND kind = 'route'", mid)]


def test_route_change_is_reported_once_seen_twice(client):
    mid = add_monitor(probe="mtr", host="192.0.2.9")
    t0 = datetime.now(UTC) - timedelta(minutes=30)
    send = lambda i, *path: post(client, rnd(mid, t0 + timedelta(minutes=i)) | {"hops": hops(*path)})  # noqa: E731
    send(0, "10.0.0.1", "10.1.1.1", "192.0.2.9")
    send(1, "10.0.0.1", "???", "10.1.1.1", "192.0.2.9")  # a silent hop isn't a new route
    send(2, "10.0.0.1", "10.2.2.2", "192.0.2.9")  # seen once: could be load balancing
    send(3, "10.0.0.1", "10.1.1.1", "192.0.2.9")  # back
    assert route_events(mid) == []
    send(4, "10.0.0.1", "10.2.2.2", "10.3.3.3", "192.0.2.9")
    send(5, "10.0.0.1", "10.2.2.2", "10.3.3.3", "192.0.2.9")  # seen twice in a row: a route change
    assert route_events(mid) == ["route changed at hop 2: 10.1.1.1 → 10.2.2.2 (4 hops, was 3)"]
    send(6, "10.0.0.1", "10.2.2.2", "10.3.3.3", "192.0.2.9")
    assert len(route_events(mid)) == 1


def test_ping_monitor_traces_after_an_alert(client):
    mid = add_monitor(consecutive=1)
    config = lambda: {m["id"]: m["probe"] for m in client.get("/api/probe/v1/config").json()["monitors"]}  # noqa: E731
    assert config() == {mid: "ping"}
    etag = client.get("/api/probe/v1/config").headers["etag"]

    post(client, rnd(mid, datetime.now(UTC) - timedelta(minutes=1), ok=False))
    until = q("SELECT trace_until FROM monitors WHERE id = %s", mid)[0]["trace_until"]
    assert until > datetime.now(UTC) + timedelta(minutes=9)
    # The probes reload and run it as mtr (ping + traceroute) for now.
    assert client.get("/api/probe/v1/config", headers={"If-None-Match": etag}).status_code == 200
    assert config() == {mid: "mtr"}

    # A traced round's hops are stored, and the monitor page gets its path tab.
    post(client, rnd(mid, datetime.now(UTC), ok=False) | {"hops": hops("10.0.0.1", "192.0.2.1")})
    assert len(q("SELECT 1 FROM hops WHERE monitor_id = %s", mid)) == 2

    # Nothing to end yet: end_traces must not make the probes reload.
    etag = client.get("/api/probe/v1/config").headers["etag"]
    with db.conn() as c:
        alerts.end_traces(c)
    assert client.get("/api/probe/v1/config", headers={"If-None-Match": etag}).status_code == 304
    with db.conn() as c:
        c.execute("UPDATE monitors SET trace_until = now() - interval '1 second' WHERE id = %s", (mid,))
        alerts.end_traces(c)
    assert q("SELECT trace_until FROM monitors WHERE id = %s", mid)[0]["trace_until"] is None
    assert config() == {mid: "ping"}
