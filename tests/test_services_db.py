# SPDX-License-Identifier: AGPL-3.0-or-later
"""The web interface and the JSON API share the service layer, so they behave the same way.
Each test here pins a rule that once differed between the two."""

from datetime import UTC, datetime

import pytest
from fastapi.testclient import TestClient

from app import alerts, db
from app.main import app
from app.services import Invalid, NotFound
from app.services import monitors as svc

from .conftest import needs_db
from .test_api_db import make_token, q, ui  # noqa: F401  (ui is a fixture)

pytestmark = needs_db
ADMIN = {"id": 1, "username": "admin"}


@pytest.fixture
def api(ui):  # noqa: F811
    headers = {"Authorization": f"Bearer {make_token(ui, 'write')}"}
    with TestClient(app, headers=headers) as client:
        yield client


def test_api_create_saves_channels_and_gives_push_url(api):
    with db.conn() as c:
        cid = c.execute("INSERT INTO channels (name, kind) VALUES ('NOC', 'email') RETURNING id").fetchone()["id"]
    r = api.post("/api/v1/monitors", json={"name": "Backup job", "probe": "push", "interval_s": 3600,
                                           "channel_ids": [cid]})  # fmt: skip
    assert r.status_code == 201, r.text
    body = r.json()
    assert "/api/push/" in body["push_url"]
    assert api.get(f"/api/v1/monitors/{body['id']}").json()["channel_ids"] == [cid]
    # PATCH without channel_ids keeps them; with an empty list clears them
    api.patch(f"/api/v1/monitors/{body['id']}", json={"name": "Nightly backup"})
    assert api.get(f"/api/v1/monitors/{body['id']}").json()["channel_ids"] == [cid]
    api.patch(f"/api/v1/monitors/{body['id']}", json={"channel_ids": []})
    assert api.get(f"/api/v1/monitors/{body['id']}").json()["channel_ids"] == []


def test_api_target_change_resets_state_and_delete_removes_hops(api):
    mid = api.post("/api/v1/monitors", json={"name": "r", "probe": "mtr", "host": "192.0.2.1", "pings": 5,
                                             "interval_s": 60, "consecutive": 1}).json()["id"]  # fmt: skip
    hop = {"hop": 1, "host": "10.0.0.1", "sent": 3, "loss": 100, "best": None, "avg": None, "worst": None}
    with db.conn() as c:
        alerts.ingest(
            c, 1, [{"monitor_id": mid, "time": datetime.now(UTC), "sent": 3, "rtts": [None] * 3, "hops": [hop]}]
        )
    assert q("SELECT state FROM monitors")[0]["state"] == "alert"
    api.patch(f"/api/v1/monitors/{mid}", json={"host": "192.0.2.99"})
    assert q("SELECT state, fail_count FROM monitors")[0] == {"state": "unknown", "fail_count": 0}
    assert q("SELECT count(*) AS n FROM hops")[0]["n"] == 1
    assert api.delete(f"/api/v1/monitors/{mid}").status_code == 204
    assert q("SELECT count(*) AS n FROM hops")[0]["n"] == 0


def test_errors_have_one_shape(api):
    r = api.post("/api/v1/monitors", json={"probe": "ping", "host": "not a host!"})
    assert r.status_code == 422 and r.json()["errors"] and isinstance(r.json()["detail"], str)
    r = api.get("/api/v1/monitors/999")
    assert r.status_code == 404 and r.json()["errors"] == ["No such monitor."]


def test_service_rules(app_db):
    with db.conn() as c:
        m, token = svc.create(c, ADMIN, svc.defaults(name="p", probe="push", interval_s="600"))
        assert token
        with pytest.raises(Invalid):
            svc.acknowledge(c, ADMIN, m["id"])  # not in alert
        url = svc.new_push_url(c, ADMIN, m["id"])
        assert token not in url
        with pytest.raises(NotFound):
            svc.delete(c, ADMIN, 999)
        w = svc.quick_watch(c, ADMIN, "example.com:443", hours=2, emails="noc@example.com")
        assert (w["probe"], w["port"], w["mode"]) == ("tcp", 443, "scheduled")
        with pytest.raises(Invalid) as exc:
            svc.quick_watch(c, ADMIN, "", hours=0)
        assert len(exc.value.errors) == 3
    actions = [r["action"] for r in q("SELECT action FROM audit_log ORDER BY id")]
    assert actions == ["create", "new_push_url", "create"]  # quick watch and push URLs are audited too


def test_other_services(app_db):
    from app.services import Forbidden, channels, maintenance, probes, share_links, status_pages, users

    with db.conn() as c:
        # channels: the webhook secret is kept when left empty, and never shown
        ch = channels.create(c, ADMIN, {"name": "Hook", "kind": "webhook", "url": "https://h.example/x",
                                        "secret": "s3cret", "enabled": True})  # fmt: skip
        ch = channels.update(c, ADMIN, ch["id"], {"name": "Hook", "kind": "webhook", "url": "https://h.example/y"})
        assert ch["config"]["secret"] == "s3cret"
        assert channels.public(ch)["config"] == {"url": "https://h.example/y", "has_secret": True}
        with pytest.raises(Invalid):
            channels.create(c, ADMIN, {"name": "Hook", "kind": "slack", "url": "https://h.example/z"})

        # maintenance from plain values, with an ISO time
        w = maintenance.create(c, ADMIN, {"reason": "Upgrade", "scope": "all", "starts_at": "2030-01-01T02:00:00Z",
                                          "ends_at": "2030-01-01T04:00:00Z"})  # fmt: skip
        assert maintenance.end(c, ADMIN, w["id"])["ends_at"] < w["ends_at"]

        # status pages and incidents
        entries = status_pages.clean_entries([{"tag": "Core", "public_name": "Core"}])
        page = status_pages.create_page(
            c, ADMIN, status_pages.clean_page({"slug": "svc", "title": "Services"}), entries
        )
        assert status_pages.entries_of(c, page["id"])[0]["tag"] == "core"
        with pytest.raises(Invalid):  # slug taken
            status_pages.create_page(c, ADMIN, status_pages.clean_page({"slug": "svc", "title": "x"}), [])
        i = status_pages.open_incident(c, ADMIN, page["id"], "Slow", "Looking into it")
        assert status_pages.update_incident(c, ADMIN, page["id"], i["id"], "resolved", "Fixed")["resolved_at"]

        # probes: the built-in one is protected; secrets come back once
        p, secret = probes.create(c, ADMIN, {"name": "akureyri"})
        assert secret["token"].startswith("po_") and "token_hash" not in probes.public(p)
        with pytest.raises(Invalid):
            probes.delete(c, ADMIN, 1)

        # share links
        m, _ = svc.create(c, ADMIN, svc.defaults(name="r", host="192.0.2.1"))
        url = share_links.create(c, ADMIN, m["id"], "24h", 7)
        assert "/s/ps_" in url and len(share_links.list_for(c, m["id"])) == 1
        share_links.revoke(c, ADMIN, m["id"], share_links.list_for(c, m["id"])[0]["id"])
        assert share_links.list_for(c, m["id"]) == []

        # users: an admin can't lock themselves out
        u, temp = users.create(c, ADMIN, "ops", "ops@example.com")
        assert temp and users.set_admin(c, ADMIN, u["id"], True)["is_admin"]
        for f in (users.set_admin, users.set_disabled, users.delete):
            with pytest.raises(Forbidden):
                f(c, ADMIN, 1)
