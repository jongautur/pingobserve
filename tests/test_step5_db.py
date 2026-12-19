# SPDX-License-Identifier: AGPL-3.0-or-later
"""Remote probes, several locations, push monitors, hops and pull mode, against a real database."""

import re
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import alerts, db, probes_admin, pull, push
from app.config import settings
from app.main import app
from app.probe_agent import Agent
from app.security import hash_password, hash_token, local_probe_token

from .conftest import needs_db

pytestmark = needs_db


def add_monitor(**kw) -> int:
    cols = {"name": "m", "host": "192.0.2.1", "probe": "ping", "interval_s": 60, "pings": 3, "consecutive": 1} | kw
    with db.conn() as c:
        return c.execute(
            f"INSERT INTO monitors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            list(cols.values()),
        ).fetchone()["id"]


def add_probe(name, token=None, **kw) -> int:
    with db.conn() as c:
        return c.execute(
            "INSERT INTO probes (name, token_hash, last_seen, pull_url, pull_secret) VALUES (%s, %s, now(), %s, %s) "
            "RETURNING id",
            (name, hash_token(token or name), kw.get("pull_url", ""), kw.get("pull_secret")),
        ).fetchone()["id"]


def ingest(mid, probe_id, t, ok, **extra):
    with db.conn() as c:
        alerts.ingest(c, probe_id, [{"monitor_id": mid, "time": t, "sent": 3,
                                     "rtts": [5.0] * 3 if ok else [None] * 3} | extra])  # fmt: skip


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


@pytest.fixture
def ui(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE, email = 'admin@example.com'",
                  (hash_password("pw123456"),))  # fmt: skip
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "pw123456"})
        yield client


@pytest.fixture
def api(app_db):
    with TestClient(app) as client:
        yield client


# --------------------------------------------------------------------------- several locations
def test_alert_needs_enough_locations(app_db):
    rvk, aey = add_probe("rvk"), add_probe("aey")
    mid = add_monitor(probe_ids=[rvk, aey], min_bad_probes=2, notify_emails="noc@example.com")
    t = datetime.now(UTC) - timedelta(minutes=10)
    ingest(mid, rvk, t, ok=True)
    ingest(mid, aey, t, ok=True)
    ingest(mid, rvk, t + timedelta(minutes=1), ok=False)
    assert q("SELECT state FROM monitors")[0]["state"] == "ok"  # only one location sees it
    ingest(mid, aey, t + timedelta(minutes=1, seconds=5), ok=False)
    m = q("SELECT state FROM monitors")[0]
    assert m["state"] == "alert"
    assert "seen from aey, rvk" in q("SELECT body FROM outbox")[0]["body"]
    ingest(mid, rvk, t + timedelta(minutes=2), ok=True)  # back to one bad location
    assert q("SELECT state FROM monitors")[0]["state"] == "ok"
    assert q("SELECT count(*) AS n FROM outbox")[0]["n"] == 2  # alert + recovery

    # Rounds are stored per location, and a late round from one doesn't count as the other's.
    assert q("SELECT count(*) AS n FROM measurements WHERE probe_id = %s", aey)[0]["n"] == 2


def test_silent_location_does_not_hold_alert(app_db):
    rvk, aey = add_probe("rvk"), add_probe("aey")
    mid = add_monitor(probe_ids=[rvk, aey], min_bad_probes=1)
    t = datetime.now(UTC) - timedelta(hours=1)
    ingest(mid, aey, t, ok=False)  # aey goes bad, then silent
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"
    ingest(mid, rvk, t + timedelta(minutes=30), ok=True)
    assert q("SELECT state FROM monitors")[0]["state"] == "ok"
    assert mid


def test_config_api_per_probe_and_probe_page(ui, api):
    page = ui.post("/settings/probes", data={"name": "akureyri", "description": "POP"}, follow_redirects=True).text
    token = re.search(r"PROBE_TOKEN=(po_\S+)", page).group(1)
    pid = q("SELECT id FROM probes WHERE name = 'akureyri'")[0]["id"]
    both = add_monitor(name="both", probe_ids=[1, pid])
    add_monitor(name="local only")
    add_monitor(name="heartbeat", probe="push", host="push", probe_ids=[1, pid])
    cfg = api.get("/api/probe/v1/config", headers={"Authorization": f"Bearer {token}"}).json()
    assert [m["id"] for m in cfg["monitors"]] == [both] and cfg["probe"] == "akureyri"
    local = api.get(
        "/api/probe/v1/config", headers={"Authorization": f"Bearer {local_probe_token(settings.secret_key)}"}
    )
    assert len(local.json()["monitors"]) == 2  # push monitors are never sent to probes

    assert "akureyri" in ui.get("/settings/probes").text
    assert token not in ui.get("/settings/probes").text  # shown once
    ui.post(f"/settings/probes/{pid}/delete")
    assert q("SELECT probe_ids FROM monitors WHERE id = %s", both)[0]["probe_ids"] == [1]
    assert api.get("/api/probe/v1/config", headers={"Authorization": f"Bearer {token}"}).status_code == 401


def test_offline_probe_notifies_once_and_back(app_db):
    pid = add_probe("far")
    with db.conn() as c:
        c.execute("UPDATE users SET email = 'admin@example.com'")
        c.execute("UPDATE probes SET last_seen = now() - interval '10 minutes' WHERE id = %s", (pid,))
        assert probes_admin.check_offline(c) == 1
        assert probes_admin.check_offline(c) == 0
        c.execute("UPDATE probes SET last_seen = now() WHERE id = %s", (pid,))
        assert probes_admin.check_offline(c) == 1
    subjects = [r["subject"] for r in q("SELECT subject FROM outbox ORDER BY id")]
    assert subjects == ["[Ping Observe] Probe far is offline", "[Ping Observe] Probe far is back"]


# --------------------------------------------------------------------------- hops
def test_hops_are_stored_and_shown(ui, api):
    mid = add_monitor(probe="mtr", host="192.0.2.1")
    hops = [{"hop": 1, "host": "10.0.0.1", "sent": 3, "loss": 0, "best": 1, "avg": 2, "worst": 3},
            {"hop": 2, "host": "???", "sent": 3, "loss": 100, "best": None, "avg": None, "worst": None}]  # fmt: skip
    r = api.post("/api/probe/v1/results",
                 headers={"Authorization": f"Bearer {local_probe_token(settings.secret_key)}"},
                 json={"rounds": [{"monitor_id": mid, "time": datetime.now(UTC).isoformat(), "sent": 3,
                                   "rtts": [5, 6, 7], "hops": hops}]})  # fmt: skip
    assert r.json()["stored"] == 1
    assert q("SELECT count(*) AS n FROM hops")[0]["n"] == 2
    frag = ui.get(f"/monitors/{mid}/hops").text
    assert "10.0.0.1" in frag and "100%" in frag
    assert "Path to the target" in ui.get(f"/monitors/{mid}?tab=path").text


# --------------------------------------------------------------------------- push
def test_push_monitor_lifecycle(ui, api):
    page = ui.post("/monitors/new", data={"probe": "push", "name": "Backup", "interval_s": "60",
                                          "consecutive": "1", "enabled": "on", "alerts_enabled": "on"},
                   follow_redirects=True).text  # fmt: skip
    url = re.search(r'value="(http[^"]+/api/push/pp_[^"]+)"', page).group(1)
    token = url.rsplit("/", 1)[1]
    mid = q("SELECT id FROM monitors")[0]["id"]

    assert api.get(f"/api/push/{token}?ping=12.5").json() == {"ok": True}
    m = q("SELECT state, last_push, last_median FROM monitors")[0]
    assert m["state"] == "ok" and m["last_push"] and m["last_median"] == 12.5
    api.post(f"/api/push/{token}?status=down&msg=disk%20full")
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"
    assert q("SELECT detail FROM measurements ORDER BY time DESC LIMIT 1")[0]["detail"] == "disk full"
    assert api.get("/api/push/pp_nope").status_code == 404

    # A late heartbeat counts as a failed round.
    with db.conn() as c:
        c.execute("UPDATE monitors SET last_push = now() - interval '10 minutes', "
                  "last_check = now() - interval '10 minutes', state = 'ok'")  # fmt: skip
        assert push.check_missed(c) == 1
        assert push.check_missed(c) == 0  # not again until another interval has passed
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"
    assert "no heartbeat" in q("SELECT detail FROM measurements ORDER BY time DESC LIMIT 1")[0]["detail"]

    ui.post(f"/monitors/{mid}/push-token")
    assert api.get(f"/api/push/{token}").status_code == 404  # the old URL stopped working


# --------------------------------------------------------------------------- pull mode
def test_pull_exchange_with_agent(app_db):
    pid = add_probe("behind-nat", pull_url="http://probe.test:8100", pull_secret="s3cret")
    mid = add_monitor(probe_ids=[pid])
    agent = Agent("http://unused", "x")
    probe = {"client": TestClient(agent.pull_app("s3cret"))}

    def handler(request: httpx.Request) -> httpx.Response:
        r = probe["client"].post("/exchange", content=request.content, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.content, headers={"content-type": "application/json"})

    transport = httpx.MockTransport(handler)
    pull.exchange_all(transport)  # first call brings config
    assert mid in agent.monitors
    rev = q("SELECT pull_revision, pull_error FROM probes WHERE id = %s", pid)[0]
    assert rev["pull_revision"] > 0 and rev["pull_error"] is None

    from app.probes import ProbeResult

    agent.record(agent.monitors[mid], datetime.now(UTC), ProbeResult(3, [1.0, 2.0, 3.0]))
    pull.exchange_all(transport)
    assert q("SELECT count(*) AS n FROM measurements WHERE probe_id = %s", pid)[0]["n"] == 1
    pull.exchange_all(transport)  # acks what was stored
    assert len(agent.buffer) == 0

    # The probe restarts: its numbers start over, and the old ack must not drop its new rounds.
    agent2 = Agent("http://unused", "x")
    probe["client"] = TestClient(agent2.pull_app("s3cret"))
    pull.exchange_all(transport)  # config again (the new run reports revision 0)
    assert mid in agent2.monitors
    agent2.record(agent2.monitors[mid], datetime.now(UTC), ProbeResult(3, [4.0, 5.0, 6.0]))
    pull.exchange_all(transport)
    assert q("SELECT count(*) AS n FROM measurements WHERE probe_id = %s", pid)[0]["n"] == 2

    pull_app_bad = TestClient(agent.pull_app("other"))

    def bad(request):
        r = pull_app_bad.post("/exchange", content=request.content, headers=dict(request.headers))
        return httpx.Response(r.status_code, content=r.content)

    pull.exchange_all(httpx.MockTransport(bad))
    assert "401" in q("SELECT pull_error FROM probes WHERE id = %s", pid)[0]["pull_error"]
