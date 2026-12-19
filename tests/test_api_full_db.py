# SPDX-License-Identifier: AGPL-3.0-or-later
"""The JSON API covers what the web interface does: every area, with read, write and admin tokens."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import db
from app.api import api as api_app
from app.main import app

from .conftest import needs_db
from .test_api_db import make_token, q, ui  # noqa: F401  (ui is a fixture)

pytestmark = needs_db


@pytest.fixture
def clients(ui):  # noqa: F811
    """read, write and admin clients."""
    out = []
    for scope in ("read", "write", "admin"):
        out.append(TestClient(app, headers={"Authorization": f"Bearer {make_token(ui, scope)}"}))
    for cl in out:
        cl.__enter__()
    yield out
    for cl in out:
        cl.__exit__(None, None, None)


def test_every_operation_is_documented():
    spec = api_app.openapi()
    for path, ops in spec["paths"].items():
        for method, op in ops.items():
            assert op.get("summary"), f"{method.upper()} {path} has no summary"
            assert op.get("tags"), f"{method.upper()} {path} has no tag"


def test_monitor_actions(clients):
    read, write, admin = clients
    mid = write.post("/api/v1/monitors", json={"name": "Edge", "host": "192.0.2.7", "tags": ["edge"]}).json()["id"]
    other = write.post("/api/v1/monitors", json={"name": "Core", "host": "192.0.2.8"}).json()["id"]
    assert write.post(f"/api/v1/monitors/{mid}/pause").json()["enabled"] is False
    r = read.get("/api/v1/monitors", params={"state": "paused"})
    assert [m["id"] for m in r.json()] == [mid] and r.headers["x-total-count"] == "1"
    assert write.post(f"/api/v1/monitors/{mid}/resume").json()["enabled"] is True
    assert write.post(f"/api/v1/monitors/{mid}/ack").status_code == 422  # not in alert
    assert read.post(f"/api/v1/monitors/{mid}/ack").status_code == 403
    r = write.post("/api/v1/monitors/bulk", json={"ids": [mid, other], "action": "add_tag", "tags": ["x"]})
    assert r.json() == {"changed": 2}
    assert [m["name"] for m in read.get("/api/v1/monitors", params={"q": "edg"}).json()] == ["Edge"]
    page = read.get("/api/v1/monitors", params={"limit": 1, "offset": 1})
    assert len(page.json()) == 1 and page.headers["x-total-count"] == "2"
    assert write.post(f"/api/v1/monitors/{mid}/push-url").status_code == 422  # not a push monitor
    assert read.get(f"/api/v1/monitors/{mid}/path").json() == {"time": None, "hops": []}
    assert isinstance(read.get("/api/v1/events").json(), list)
    # malformed bodies get the same error shape
    r = write.post("/api/v1/monitors/bulk", json={"ids": "x", "action": "explode"})
    assert r.status_code == 422 and len(r.json()["errors"]) == 2


def test_share_links_and_quick_watch(clients):
    read, write, _admin = clients
    w = write.post("/api/v1/quick-watch", json={"target": "https://example.com", "hours": 2,
                                                "emails": "noc@example.com"})  # fmt: skip
    assert w.status_code == 201 and w.json()["probe"] == "http" and w.json()["mode"] == "scheduled"
    mid = w.json()["id"]
    assert write.post("/api/v1/quick-watch", json={"target": "", "emails": ""}).status_code == 422
    url = write.post(f"/api/v1/monitors/{mid}/share-links", json={"period": "window", "days": 30}).json()["url"]
    assert "/s/ps_" in url
    links = read.get(f"/api/v1/monitors/{mid}/share-links").json()
    assert len(links) == 1 and "token_hash" not in links[0]
    assert write.delete(f"/api/v1/monitors/{mid}/share-links/{links[0]['id']}").status_code == 204
    assert read.get(f"/api/v1/monitors/{mid}/share-links").json() == []


def test_maintenance(clients):
    read, write, _admin = clients
    start = (datetime.now(UTC) + timedelta(days=30)).replace(hour=2, minute=0, second=0, microsecond=0)
    body = {"reason": "Firmware", "starts_at": start.isoformat(), "ends_at": (start + timedelta(hours=2)).isoformat(),
            "repeat": "weekly", "scope": "tags", "tags": ["core"]}  # fmt: skip
    assert read.post("/api/v1/maintenance", json=body).status_code == 403
    w = write.post("/api/v1/maintenance", json=body).json()
    assert w["scope"] == "tags" and datetime.fromisoformat(w["next"]["start"]) == start
    w = write.patch(f"/api/v1/maintenance/{w['id']}", json={"reason": "Firmware v2"}).json()
    assert (w["reason"], w["tags"], w["repeat"]) == ("Firmware v2", ["core"], "weekly")
    assert [x["id"] for x in read.get("/api/v1/maintenance", params={"when": "upcoming"}).json()] == [w["id"]]
    bad = write.patch(f"/api/v1/maintenance/{w['id']}", json={"ends_at": (start - timedelta(hours=1)).isoformat()})
    assert bad.status_code == 422
    write.post(f"/api/v1/maintenance/{w['id']}/end")
    assert read.get("/api/v1/maintenance", params={"when": "upcoming"}).json() == []
    assert write.delete(f"/api/v1/maintenance/{w['id']}").status_code == 204
    assert read.get(f"/api/v1/maintenance/{w['id']}").status_code == 404


def test_status_pages_and_incidents(clients):
    read, write, admin = clients
    mid = write.post("/api/v1/monitors", json={"name": "Web", "host": "192.0.2.9"}).json()["id"]
    body = {"slug": "svc", "title": "Services", "entries": [{"public_name": "Website", "monitor_id": mid}]}
    assert write.post("/api/v1/status-pages", json=body).status_code == 403  # pages need admin
    p = admin.post("/api/v1/status-pages", json=body).json()
    assert p["public"] is True and p["entries"][0]["monitor_id"] == mid
    p = admin.patch(f"/api/v1/status-pages/{p['id']}", json={"title": "Our services"}).json()
    assert p["title"] == "Our services" and len(p["entries"]) == 1  # rows kept
    assert admin.post("/api/v1/status-pages", json=body | {"title": "x"}).status_code == 422  # slug taken
    i = write.post(f"/api/v1/status-pages/{p['id']}/incidents", json={"title": "Slow", "message": "Looking"}).json()
    r = write.post(f"/api/v1/status-pages/{p['id']}/incidents/{i['id']}/updates",
                   json={"status": "resolved", "message": "Fixed"})  # fmt: skip
    assert r.json()["resolved_at"]
    assert len(read.get(f"/api/v1/status-pages/{p['id']}/incidents").json()[0]["updates"]) == 2
    assert read.get("/api/v1/status-pages").json()[0]["open_incidents"] == 0
    assert admin.delete(f"/api/v1/status-pages/{p['id']}").status_code == 204


def test_admin_areas(clients):
    read, write, admin = clients
    for path in ("/api/v1/channels", "/api/v1/users", "/api/v1/audit"):
        assert write.get(path).status_code == 403, path
    # probes
    p = admin.post("/api/v1/probes", json={"name": "akureyri"}).json()
    assert p["token"].startswith("po_") and "token_hash" not in p
    assert admin.patch(f"/api/v1/probes/{p['id']}", json={"description": "North"}).json()["name"] == "akureyri"
    assert admin.post(f"/api/v1/probes/{p['id']}/token").json()["token"] != p["token"]
    assert admin.delete("/api/v1/probes/1").status_code == 422
    assert {x["name"] for x in read.get("/api/v1/probes").json()} >= {"akureyri"}
    # channels: the secret is kept and never shown
    ch = admin.post("/api/v1/channels", json={"name": "Hook", "kind": "webhook", "url": "https://h.example/a",
                                              "secret": "s3cret"}).json()  # fmt: skip
    assert ch["config"] == {"url": "https://h.example/a", "has_secret": True}
    ch = admin.patch(f"/api/v1/channels/{ch['id']}", json={"tags": ["core"]}).json()
    assert ch["tags"] == ["core"] and ch["config"]["has_secret"]
    with db.conn() as c:
        assert c.execute("SELECT config FROM channels").fetchone()["config"]["secret"] == "s3cret"
    # users
    u = admin.post("/api/v1/users", json={"username": "ops", "email": "ops@example.com"}).json()
    assert u["temporary_password"] and "password_hash" not in u
    assert admin.patch(f"/api/v1/users/{u['id']}", json={"disabled": True}).json()["disabled"] is True
    me = q("SELECT id FROM users WHERE username = 'admin'")[0]["id"]
    assert admin.patch(f"/api/v1/users/{me}", json={"is_admin": False}).status_code == 403
    assert admin.delete(f"/api/v1/users/{u['id']}").status_code == 204
    # audit log, filtered
    r = admin.get("/api/v1/audit", params={"object_type": "user", "limit": 1})
    assert len(r.json()) == 1 and int(r.headers["x-total-count"]) >= 3 and "(token" in r.json()[0]["username"]


def test_admin_token_loses_admin_with_its_user(ui, clients):  # noqa: F811
    _read, _write, admin = clients
    with db.conn() as c:
        c.execute("UPDATE users SET is_admin = FALSE WHERE username = 'admin'")
    assert admin.get("/api/v1/users").status_code == 403
    assert admin.post("/api/v1/monitors", json={"name": "x", "host": "192.0.2.1"}).status_code == 201


def test_api_docs_in_sync():
    import importlib.util
    from pathlib import Path

    path = Path(__file__).resolve().parent.parent / "scripts" / "api_docs.py"
    spec = importlib.util.spec_from_file_location("api_docs", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    assert mod.main("check") == 0, "docs/api.md is out of date: run python scripts/api_docs.py update"
