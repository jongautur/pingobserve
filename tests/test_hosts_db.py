# SPDX-License-Identifier: AGPL-3.0-or-later
"""Hosts: one machine with several checks, through the API (and so the service layer)."""

from datetime import UTC, datetime, timedelta

from app import db, maintenance, status

from .conftest import needs_db
from .test_api_db import q, ui  # noqa: F401  (ui is a fixture)
from .test_api_full_db import clients  # noqa: F401  (a fixture)

pytestmark = needs_db


def test_host_with_checks(clients):  # noqa: F811
    read, write, _admin = clients
    r = write.post("/api/v1/hosts", json={
        "name": "Edge router", "address": "192.0.2.10", "tags": ["edge"],
        "checks": [{"probe": "ping"}, {"probe": "tcp", "port": 22}, {"probe": "http"}, {"probe": "tls", "port": 443}],
    })  # fmt: skip
    assert r.status_code == 201, r.text
    h = r.json()
    assert h["phase"] == "unknown" and len(h["checks"]) == 4
    by_probe = {m["probe"]: m for m in h["checks"]}
    assert by_probe["ping"]["host"] == "192.0.2.10" and by_probe["ping"]["name"] == "Edge router ping"
    assert by_probe["tcp"]["target"] == "192.0.2.10:22"
    assert by_probe["http"]["url"] == "https://192.0.2.10/"
    assert all(m["host_id"] == h["id"] and m["tags"] == ["edge"] for m in h["checks"])
    assert read.post("/api/v1/hosts", json={"name": "x", "address": "192.0.2.1"}).status_code == 403

    # a new address moves every check that measures it; HTTP keeps its URL
    h2 = write.patch(f"/api/v1/hosts/{h['id']}", json={"address": "192.0.2.11"}).json()
    by_probe = {m["probe"]: m for m in h2["checks"]}
    assert by_probe["ping"]["host"] == "192.0.2.11" and by_probe["tcp"]["host"] == "192.0.2.11"
    assert by_probe["http"]["url"] == "https://192.0.2.10/"

    # a check added later, and a monitor moved onto the host and off it
    m = write.post(f"/api/v1/hosts/{h['id']}/checks", json={"probe": "tcp", "port": 179, "name": "BGP"}).json()
    assert m["host"] == "192.0.2.11" and m["host_id"] == h["id"]
    lone = write.post("/api/v1/monitors", json={"name": "Lone", "host": "198.51.100.1"}).json()
    moved = write.patch(f"/api/v1/monitors/{lone['id']}", json={"host_id": h["id"]}).json()
    assert moved["host"] == "192.0.2.11" and moved["host_id"] == h["id"]
    off = write.patch(f"/api/v1/monitors/{lone['id']}", json={"host_id": None}).json()
    assert off["host_id"] is None and off["host"] == "192.0.2.11"

    # muting a host mutes its checks
    muted = write.post(f"/api/v1/hosts/{h['id']}/mute", json={"minutes": 30}).json()
    assert all(c["muted_until"] for c in muted["checks"])

    # errors
    assert write.post("/api/v1/hosts", json={"name": "edge ROUTER", "address": "192.0.2.1"}).status_code == 422
    assert write.post("/api/v1/hosts", json={"name": "Bad", "address": "not an address!"}).status_code == 422
    assert write.post("/api/v1/monitors", json={"name": "X", "host_id": 999999, "host": "192.0.2.1"}).status_code == 422
    assert read.get("/api/v1/hosts/999999").status_code == 404

    # deleting the host keeps the checks, unless asked
    assert write.delete(f"/api/v1/hosts/{h['id']}").status_code == 204
    left = [x for x in read.get("/api/v1/monitors").json() if x["id"] == m["id"]]
    assert left and left[0]["host_id"] is None
    h3 = write.post(
        "/api/v1/hosts", json={"name": "Gone", "address": "192.0.2.20", "checks": [{"probe": "ping"}]}
    ).json()
    assert write.delete(f"/api/v1/hosts/{h3['id']}", params={"with_checks": "true"}).status_code == 204
    assert not [x for x in read.get("/api/v1/monitors").json() if x["host_id"] == h3["id"] or x["name"] == "Gone ping"]


def test_host_in_maintenance_and_status_page(clients):  # noqa: F811
    read, write, admin = clients
    checks = [{"probe": "ping"}, {"probe": "tcp", "port": 443}]
    h = write.post("/api/v1/hosts", json={"name": "Web", "address": "192.0.2.30", "checks": checks}).json()
    now = datetime.now(UTC)
    w = write.post("/api/v1/maintenance", json={
        "reason": "Swap", "starts_at": (now - timedelta(minutes=5)).isoformat(),
        "ends_at": (now + timedelta(hours=1)).isoformat(), "scope": "hosts", "host_ids": [h["id"]],
    })  # fmt: skip
    assert w.status_code == 201, w.text
    assert w.json()["scope"] == "hosts"
    assert w.json()["host_ids"] == [h["id"]] and w.json()["active"]
    listed = read.get(f"/api/v1/hosts/{h['id']}").json()
    assert {c["maintenance"] for c in listed["checks"]} == {"Swap"} and listed["phase"] == "unknown"
    assert write.post("/api/v1/maintenance", json={
        "reason": "x", "starts_at": now.isoformat(), "ends_at": (now + timedelta(hours=1)).isoformat(),
        "scope": "hosts"}).status_code == 422  # fmt: skip

    entries = [{"public_name": "Website", "host_id": h["id"]}]
    p = admin.post("/api/v1/status-pages", json={"slug": "web", "title": "Web", "public": True, "entries": entries})
    assert p.status_code == 201, p.text
    assert p.json()["entries"][0]["host_id"] == h["id"]
    with db.conn() as c:
        page = c.execute("SELECT * FROM status_pages WHERE slug = 'web'").fetchone()
        data = status.compute(c, page)
        windows = maintenance.load(c)
    ((_group, rows),) = data["groups"]
    assert rows[0]["name"] == "Website" and rows[0]["state"] == "maintenance"
    assert windows and maintenance.applies(windows[0], {"id": 0, "host_id": h["id"], "tags": []})


def test_host_pages(ui):  # noqa: F811
    new = {"name": "Switch 1", "address": "192.0.2.40", "tags": "lan", "check_ping": "on", "check_ports": "22, 443",
           "check_certificate": "on"}  # fmt: skip
    r = ui.post("/hosts/new", data=new)
    assert r.status_code == 200 and "Switch 1" in r.text  # followed to the host page
    (h,) = q("SELECT * FROM hosts WHERE name = 'Switch 1'")
    checks = q("SELECT name, probe, host, port, tags FROM monitors WHERE host_id = %s ORDER BY name", h["id"])
    assert [m["name"] for m in checks] == [
        "Switch 1 TCP 22",
        "Switch 1 TCP 443",
        "Switch 1 certificate",
        "Switch 1 ping",
    ]
    assert {m["host"] for m in checks} == {"192.0.2.40"} and all(m["tags"] == ["lan"] for m in checks)
    assert "data-chart data-monitor=" in r.text

    # bad ports keep what was typed
    r = ui.post("/hosts/new", data={"name": "Bad", "address": "192.0.2.41", "check_ports": "22, http"})
    assert r.status_code == 400 and 'value="22, http"' in r.text

    # the list groups the checks under the host
    page = ui.get("/").text
    assert 'class="host-row' in page and page.count("in-host") == 4

    # "Add check" from the host page: the form picks the host, and the address comes from it
    form = ui.get(f"/monitors/new?host={h['id']}").text
    assert f'<option value="{h["id"]}" selected>' in form
    check = {"probe": "tcp", "port": "8080", "host_id": str(h["id"]), "interval_s": "60", "pings": "5",
             "timeout_ms": "2000", "consecutive": "2", "enabled": "on"}  # fmt: skip
    r = ui.post("/monitors/new", data=check)
    assert r.status_code == 200, r.text[:300]
    (m,) = q("SELECT * FROM monitors WHERE host_id = %s AND port = 8080", h["id"])
    assert m["host"] == "192.0.2.40" and m["name"] == "Switch 1 TCP 8080"
    assert "Switch 1" in ui.get(f"/monitors/{m['id']}").text

    # edit the address; mute; maintenance form from the host
    ui.post(f"/hosts/{h['id']}/edit", data={"name": "Switch 1", "address": "192.0.2.42", "tags": "lan"})
    assert {r["host"] for r in q("SELECT host FROM monitors WHERE host_id = %s", h["id"])} == {"192.0.2.42"}
    ui.post(f"/hosts/{h['id']}/mute", data={"for": "60"})
    assert all(r["muted_until"] for r in q("SELECT muted_until FROM monitors WHERE host_id = %s", h["id"]))
    assert 'value="hosts" checked' in ui.get(f"/maintenance/new?host={h['id']}").text

    # bulk: take a check off the host, put it back
    ui.post("/monitors/bulk", data={"ids": [str(m["id"])], "action": "host", "host_id": ""})
    (off,) = q("SELECT host_id, host FROM monitors WHERE id = %s", m["id"])
    assert off == {"host_id": None, "host": "192.0.2.42"}
    ui.post("/monitors/bulk", data={"ids": [str(m["id"])], "action": "host", "host_id": str(h["id"])})
    assert q("SELECT host_id FROM monitors WHERE id = %s", m["id"])[0]["host_id"] == h["id"]

    # delete with the checks
    ui.post(f"/hosts/{h['id']}/delete", data={"with_checks": "on"})
    assert not q("SELECT 1 FROM hosts") and not q("SELECT 1 FROM monitors WHERE name LIKE 'Switch 1%%'")
