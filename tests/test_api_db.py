# SPDX-License-Identifier: AGPL-3.0-or-later
"""JSON API, API tokens, Prometheus metrics and the audit log, against a real database."""

import re
from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import alerts, db
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


@pytest.fixture
def ui(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password("pw123456"),))
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "pw123456"})
        yield client


def make_token(ui, scope) -> str:
    page = ui.post("/settings/tokens", data={"name": f"ci-{scope}", "scope": scope}, follow_redirects=True).text
    return re.search(r'value="(pa_[^"]+)"', page).group(1)


@pytest.fixture
def tokens(ui):
    return make_token(ui, "read"), make_token(ui, "write")


def test_api_crud_and_scopes(ui, tokens):
    read, write = ({"Authorization": f"Bearer {t}"} for t in tokens)
    with TestClient(app) as api:
        assert api.get("/api/v1/monitors").status_code == 401
        assert api.get("/api/v1/monitors", headers={"Authorization": "Bearer pa_nope"}).status_code == 401
        body = {"name": "Router", "probe": "ping", "host": "192.0.2.1", "pings": 5, "interval_s": 60, "tags": ["core"]}
        assert api.post("/api/v1/monitors", json=body, headers=read).status_code == 403
        r = api.post("/api/v1/monitors", json=body, headers=write)
        assert r.status_code == 201, r.text
        m = r.json()
        assert m["enabled"] and m["tags"] == ["core"] and m["target"] == "192.0.2.1" and m["state"] == "unknown"

        bad = api.post("/api/v1/monitors", json=body | {"host": "-bad"}, headers=write)
        assert bad.status_code == 422 and "hostname" in str(bad.json())

        r = api.patch(f"/api/v1/monitors/{m['id']}", json={"latency_threshold": 50, "enabled": False}, headers=write)
        assert r.status_code == 200 and r.json()["latency_threshold"] == 50 and r.json()["name"] == "Router"
        assert [x["id"] for x in api.get("/api/v1/monitors?tag=core", headers=read).json()] == [m["id"]]
        assert api.get("/api/v1/monitors?tag=edge", headers=read).json() == []

        with db.conn() as c:
            alerts.ingest(c, 1, [{"monitor_id": m["id"], "time": datetime.now(UTC), "sent": 5, "rtts": [3.0] * 5}])
        series = api.get(f"/api/v1/monitors/{m['id']}/series?range=1h", headers=read).json()
        assert series["data"]["median"] == [3.0]
        assert api.post(f"/api/v1/monitors/{m['id']}/mute", json={"minutes": 30}, headers=write).json()["muted_until"]
        assert api.get("/api/v1/probes", headers=read).json()[0]["name"] == "local"
        assert "Ping Observe API" in api.get("/api/v1/openapi.json").text
        assert api.delete(f"/api/v1/monitors/{m['id']}", headers=write).status_code == 204
        assert api.get(f"/api/v1/monitors/{m['id']}", headers=read).status_code == 404

    actions = [(r["action"], r["object_type"]) for r in q("SELECT action, object_type FROM audit_log ORDER BY id")]
    assert actions == [("create", "token"), ("create", "token"), ("create", "monitor"), ("update", "monitor"),
                       ("mute", "monitor"), ("delete", "monitor")]  # fmt: skip
    upd = q("SELECT details, username FROM audit_log WHERE action = 'update'")[0]
    assert upd["details"]["latency_threshold"] == [None, 50.0] and "token ci-write" in upd["username"]


def test_revoked_token_stops_working(ui, tokens):
    tid = q("SELECT id FROM api_tokens WHERE scope = 'read'")[0]["id"]
    ui.post(f"/settings/tokens/{tid}/revoke")
    with TestClient(app) as api:
        assert api.get("/api/v1/monitors", headers={"Authorization": f"Bearer {tokens[0]}"}).status_code == 401
    assert tokens[0] not in ui.get("/settings/tokens").text


def test_metrics(ui, tokens):
    with db.conn() as c:
        mid = c.execute(
            "INSERT INTO monitors (name, host, probe, interval_s, pings) "
            "VALUES ('R \"1\"', '192.0.2.1', 'ping', 60, 3) RETURNING id"
        ).fetchone()["id"]
        alerts.ingest(c, 1, [{"monitor_id": mid, "time": datetime.now(UTC), "sent": 3, "rtts": [2.0, 4.0, None]}])
    with TestClient(app) as api:
        assert api.get("/metrics").status_code == 401
        text = api.get("/metrics", headers={"Authorization": f"Bearer {tokens[0]}"}).text
    assert f'pingobserve_monitor_up{{id="{mid}",name="R \\"1\\"",probe="ping"}} 1' in text
    assert "pingobserve_monitor_loss_percent" in text and "33.33" in text
    assert 'pingobserve_monitors{state="ok"} 1' in text
    assert "# TYPE pingobserve_probe_last_seen_timestamp_seconds gauge" in text


def test_ui_changes_are_audited(ui):
    ui.post("/monitors/new", data={"probe": "ping", "host": "192.0.2.9", "name": "Edge", "interval_s": "60",
                                   "pings": "5", "consecutive": "3", "enabled": "on"})  # fmt: skip
    mid = q("SELECT id FROM monitors")[0]["id"]
    ui.post(f"/monitors/{mid}/toggle")
    ui.post("/monitors/bulk", data={"ids": [str(mid)], "action": "add_tag", "tag": "edge"})
    ui.post("/settings/channels/new", data={"name": "Ops", "kind": "webhook", "url": "https://example.com/h"})
    page = ui.get("/settings/audit").text
    for word in ("Edge", "pause", "add_tag", "channel"):
        assert word in page, word
    assert "Edge" not in ui.get("/settings/audit?type=channel").text
