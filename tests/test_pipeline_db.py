# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probe API → alerting → outbox → delivery, and core leadership, against a real TimescaleDB."""

import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import alerts, core, db, mailer, outbox
from app.config import settings
from app.main import app
from app.security import local_probe_token

from .conftest import needs_db

pytestmark = needs_db


@pytest.fixture
def client(app_db):
    with TestClient(app) as c:
        c.headers["Authorization"] = f"Bearer {local_probe_token(settings.secret_key)}"
        yield c


def add_monitor(**kw) -> int:
    cols = {"name": "m", "host": "192.0.2.1", "probe": "ping", "interval_s": 60, "pings": 5} | kw
    with db.conn() as c:
        return c.execute(
            f"INSERT INTO monitors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            list(cols.values()),
        ).fetchone()["id"]


def rnd(mid, t, ok=True, sent=5):
    return {"monitor_id": mid, "time": t.isoformat(), "sent": sent, "rtts": [10.0] * sent if ok else [None] * sent}


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


# --------------------------------------------------------------------------- probe API
def test_probe_auth(client):
    assert client.get("/api/probe/v1/config", headers={"Authorization": ""}).status_code == 401
    assert client.get("/api/probe/v1/config", headers={"Authorization": "Bearer nope"}).status_code == 401
    r = client.get("/api/probe/v1/config")
    assert r.status_code == 200 and r.json()["probe"] == "local"
    assert q("SELECT last_seen IS NOT NULL AS seen FROM probes WHERE id = 1")[0]["seen"]


def test_config_etag_moves_only_on_config_changes(client):
    mid = add_monitor()
    r = client.get("/api/probe/v1/config")
    etag = r.headers["etag"]
    assert [m["id"] for m in r.json()["monitors"]] == [mid]
    assert client.get("/api/probe/v1/config", headers={"If-None-Match": etag}).status_code == 304

    with db.conn() as c:  # what every round does: must not make probes reload
        c.execute("UPDATE monitors SET state = 'ok', last_check = now(), fail_count = 0 WHERE id = %s", (mid,))
    assert client.get("/api/probe/v1/config", headers={"If-None-Match": etag}).status_code == 304

    with db.conn() as c:
        c.execute("UPDATE monitors SET interval_s = 30 WHERE id = %s", (mid,))
    r = client.get("/api/probe/v1/config", headers={"If-None-Match": etag})
    assert r.status_code == 200 and r.headers["etag"] != etag
    assert r.json()["monitors"][0]["interval_s"] == 30


def test_config_leaves_out_paused_and_finished(client):
    keep = add_monitor(name="on")
    add_monitor(name="paused", enabled=False)
    now = datetime.now(UTC)
    add_monitor(name="done", mode="scheduled", starts_at=now - timedelta(hours=2), ends_at=now - timedelta(hours=1))
    soon = add_monitor(
        name="soon", mode="scheduled", starts_at=now + timedelta(hours=1), ends_at=now + timedelta(hours=2)
    )
    assert [m["id"] for m in client.get("/api/probe/v1/config").json()["monitors"]] == [keep, soon]


def test_results_drive_alerts_and_outbox(client):
    mid = add_monitor(consecutive=2, notify_emails="noc@example.com")
    t0 = datetime.now(UTC) - timedelta(minutes=10)
    post = lambda *rounds: client.post("/api/probe/v1/results", json={"rounds": list(rounds)}).json()  # noqa: E731

    assert post(rnd(mid, t0, ok=False)) == {"stored": 1, "skipped": 0, "rejected": 0}
    assert q("SELECT state, fail_count FROM monitors")[0] == {"state": "unknown", "fail_count": 1}

    second = rnd(mid, t0 + timedelta(minutes=1), ok=False)
    post(second)
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"
    assert [r["subject"][:21] for r in q("SELECT subject FROM outbox")] == ["[Ping Observe] ALERT "]

    # The probe didn't get our answer and sends the same round again: nothing changes.
    assert post(second) == {"stored": 0, "skipped": 1, "rejected": 0}
    assert len(q("SELECT 1 FROM outbox")) == 1

    # A good round that arrives late (older than the latest) is stored but doesn't recover the monitor.
    assert post(rnd(mid, t0 - timedelta(minutes=5)))["stored"] == 1
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"

    post(rnd(mid, t0 + timedelta(minutes=2)))
    m = q("SELECT state, fail_count, last_median, last_loss FROM monitors")[0]
    assert m == {"state": "ok", "fail_count": 0, "last_median": 10.0, "last_loss": 0.0}
    assert [r["subject"][:25] for r in q("SELECT subject FROM outbox ORDER BY id")][1] == "[Ping Observe] RECOVERED "
    assert [r["ok"] for r in q("SELECT ok FROM measurements ORDER BY time")] == [True, False, False, True]


def test_results_rejects_bad_rounds(client):
    mid = add_monitor()
    now = datetime.now(UTC)
    body = {
        "rounds": [
            rnd(mid, now + timedelta(hours=1)),  # from the future
            rnd(mid, now - timedelta(days=settings.raw_retention_days + 1)),  # older than we keep
            {**rnd(mid, now), "rtts": [1.0] * 6},  # more replies than attempts
            rnd(mid, now),
        ]
    }
    assert client.post("/api/probe/v1/results", json=body).json() == {"stored": 1, "skipped": 0, "rejected": 3}
    naive = {"rounds": [{**rnd(mid, now), "time": "2026-01-01T00:00:00"}]}
    assert client.post("/api/probe/v1/results", json=naive).status_code == 422


def test_results_for_deleted_monitor_are_skipped(client):
    assert client.post("/api/probe/v1/results", json={"rounds": [rnd(999, datetime.now(UTC))]}).json()["skipped"] == 1


# --------------------------------------------------------------------------- outbox
def _queue(n=1, event=True):
    with db.conn() as c:
        for i in range(n):
            eid = alerts._event(c, None, "info", "x") if event else None
            outbox.enqueue(c, ["a@example.com"], f"s{i}", "b", eid)


def test_outbox_delivers_and_marks_event(app_db):
    _queue()
    got = []
    assert outbox.deliver_due(db.conn, {"email": got.append}) == 1
    assert [r["subject"] for r in got] == ["s0"]
    row = q(
        """SELECT o.status, o.attempts, o.sent_at IS NOT NULL AS sent, e.emailed
           FROM outbox o JOIN events e ON e.id = o.event_id"""
    )
    assert row == [{"status": "sent", "attempts": 1, "sent": True, "emailed": True}]
    assert outbox.deliver_due(db.conn, {"email": got.append}) == 0


def test_outbox_retries_with_backoff_then_gives_up(app_db):
    _queue()

    def broken(_row):
        raise OSError("connection refused")

    outbox.deliver_due(db.conn, {"email": broken})
    row = q(
        "SELECT status, attempts, last_error, next_attempt_at > now() + interval '50 seconds' AS later FROM outbox"
    )[0]
    assert row == {"status": "pending", "attempts": 1, "last_error": "OSError: connection refused", "later": True}
    assert outbox.deliver_due(db.conn, {"email": broken}) == 0  # not due yet

    with db.conn() as c:
        c.execute("UPDATE outbox SET attempts = %s, next_attempt_at = now()", (outbox.MAX_ATTEMPTS - 1,))
    outbox.deliver_due(db.conn, {"email": broken})
    assert q("SELECT status FROM outbox")[0]["status"] == "failed"


def test_outbox_skips_when_smtp_is_off(app_db):
    _queue()

    def off(_row):
        raise mailer.MailNotConfigured("SMTP is not configured")

    outbox.deliver_due(db.conn, {"email": off})
    assert q("SELECT status FROM outbox")[0]["status"] == "skipped"


def test_outbox_lease_keeps_rows_from_being_sent_twice(app_db):
    _queue(3)
    with db.conn() as c:  # another core process leased them a moment ago
        c.execute("UPDATE outbox SET next_attempt_at = now() + interval '5 minutes'")
    assert outbox.deliver_due(db.conn, {"email": lambda r: None}) == 0


# --------------------------------------------------------------------------- summaries and core
def test_quick_watch_summary_is_queued_once(app_db):
    now = datetime.now(UTC)
    mid = add_monitor(
        mode="scheduled", starts_at=now - timedelta(hours=1), ends_at=now - timedelta(minutes=5), notify_emails="a@b.is"
    )
    with db.conn() as c:
        alerts.ingest(c, 1, [{**rnd(mid, now - timedelta(minutes=30)), "time": now - timedelta(minutes=30)}])
    assert alerts.build_summaries() == 1
    assert alerts.build_summaries() == 0
    (row,) = q("SELECT subject, body FROM outbox")
    assert "No problems detected." in row["subject"]
    assert "/monitors/" in row["body"]


def test_quick_watch_summary_waits_for_late_rounds(app_db):
    now = datetime.now(UTC)
    add_monitor(mode="scheduled", starts_at=now - timedelta(hours=1), ends_at=now - timedelta(seconds=30))
    assert alerts.build_summaries() == 0


def test_only_one_core_leads(app_db):
    with psycopg.connect(app_db, autocommit=True) as a, psycopg.connect(app_db, autocommit=True) as b:
        lock = "SELECT pg_try_advisory_lock(%s)"
        assert a.execute(lock, (core.LEADER_LOCK,)).fetchone()[0] is True
        assert b.execute(lock, (core.LEADER_LOCK,)).fetchone()[0] is False
        a.close()  # the leader dies
        # Postgres frees the lock when the closed session's backend ends, a moment after close().
        deadline = time.monotonic() + 5
        while not (got := b.execute(lock, (core.LEADER_LOCK,)).fetchone()[0]) and time.monotonic() < deadline:
            time.sleep(0.05)
        assert got is True
