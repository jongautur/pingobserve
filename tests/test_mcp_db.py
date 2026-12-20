# SPDX-License-Identifier: AGPL-3.0-or-later
"""The MCP server at /mcp, driven by the official MCP client over real HTTP."""

import asyncio
import contextlib
import json
import socket
import threading
import time
from datetime import UTC, datetime, timedelta

import httpx
import httpx2
import pytest
import uvicorn
from mcp import Client
from mcp.client.streamable_http import streamable_http_client
from starlette.applications import Starlette
from starlette.routing import Mount

from app import db, mcp_server
from app.config import settings
from app.main import app

from .conftest import needs_db
from .test_api_db import make_token, q, ui  # noqa: F401  (ui is a fixture)

pytestmark = needs_db


@pytest.fixture
def mcp_url(ui, monkeypatch):  # noqa: F811
    """The app on a real port, with the MCP session manager running as in production."""
    monkeypatch.setattr(settings, "mcp_enabled", True)

    @contextlib.asynccontextmanager
    async def lifespan(_app):
        async with mcp_server.running():
            yield

    wrapper = Starlette(lifespan=lifespan, routes=[Mount("/", app)])
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    srv = uvicorn.Server(uvicorn.Config(wrapper, host="127.0.0.1", port=port, log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}/mcp"
    srv.should_exit = True
    thread.join(5)


def call(url: str, token: str, steps):
    """Connect with ``token`` and run ``steps(client)`` (an async function); returns its result."""

    async def main():
        async with httpx2.AsyncClient(headers={"Authorization": f"Bearer {token}"}) as http:
            async with Client(streamable_http_client(url, http_client=http)) as client:
                return await steps(client)

    return asyncio.run(main())


def result(r):
    """A tool result as Python: the JSON text, or the error message."""
    text = r.content[0].text if r.content else ""
    if r.is_error:
        return {"error": text}
    return json.loads(text) if text[:1] in "[{" else text


def test_tools_and_scopes(ui, mcp_url):  # noqa: F811
    read, write = make_token(ui, "read"), make_token(ui, "write")

    async def as_reader(c):
        names = {t.name: t for t in (await c.list_tools()).tools}
        created = result(await c.call_tool("create_monitor", {"target": "192.0.2.5"}))
        return names, created, result(await c.call_tool("status", {}))

    names, refused, status = call(mcp_url, read, as_reader)
    assert {"status", "list_monitors", "get_monitor", "graph_summary", "events", "mtr_path", "list_hosts",
            "get_host", "list_maintenance", "list_probes", "acknowledge", "mute", "plan_maintenance",
            "quick_watch", "create_monitor"} <= set(names)  # fmt: skip
    assert names["status"].annotations.read_only_hint and not names["mute"].annotations.read_only_hint
    assert "monitor" in names["graph_summary"].input_schema["required"]
    assert "write token" in refused["error"]
    assert status["counts"] == {} and status["alert"] == []

    now = datetime.now(UTC)

    async def as_writer(c):
        out = {}
        out["made"] = result(
            await c.call_tool("create_monitor", {"target": "192.0.2.5", "name": "Edge", "tags": ["e"]})
        )
        out["tcp"] = result(await c.call_tool("create_monitor", {"target": "192.0.2.6:443", "name": "Web"}))
        out["listed"] = result(await c.call_tool("list_monitors", {"query": "edge"}))
        out["one"] = result(await c.call_tool("get_monitor", {"monitor": "edge"}))  # names ignore case
        out["graph"] = result(await c.call_tool("graph_summary", {"monitor": "Edge", "range": "3h"}))
        out["ack"] = result(await c.call_tool("acknowledge", {"monitor": "Edge"}))  # not in alert
        out["mute"] = result(await c.call_tool("mute", {"monitor": str(out["made"]["id"]), "minutes": 30}))
        out["maint"] = result(await c.call_tool("plan_maintenance", {
            "reason": "Fibre swap", "start": (now + timedelta(hours=1)).isoformat(),
            "end": (now + timedelta(hours=2)).isoformat(), "tags": ["e"]}))  # fmt: skip
        out["upcoming"] = result(await c.call_tool("list_maintenance", {"when": "upcoming"}))
        out["watch"] = result(await c.call_tool("quick_watch", {"target": "https://example.com/", "hours": 2,
                                                                 "emails": "noc@example.com"}))  # fmt: skip
        out["missing"] = result(await c.call_tool("get_monitor", {"monitor": "nope"}))
        out["path"] = result(await c.call_tool("mtr_path", {"monitor": "Edge"}))
        out["probes"] = result(await c.call_tool("list_probes", {}))
        out["events"] = result(await c.call_tool("events", {}))
        out["bad_time"] = result(await c.call_tool("events", {"since": "yesterday"}))
        return out

    o = call(mcp_url, write, as_writer)
    assert (
        o["made"]["type"] == "ping"
        and o["made"]["target"] == "192.0.2.5"
        and o["made"]["url"].endswith(f"/monitors/{o['made']['id']}")
    )
    assert o["tcp"]["type"] == "tcp" and o["tcp"]["target"] == "192.0.2.6:443"
    assert o["listed"]["total"] == 1 and o["listed"]["monitors"][0]["name"] == "Edge"
    assert o["one"]["settings"]["interval_s"] == 60 and o["one"]["locations"][0]["id"] == 1
    assert o["graph"]["totals"]["rounds"] == 0 and o["graph"]["slices"] == []
    assert "error" in o["ack"]
    assert o["mute"]["monitor"] == "Edge" and o["mute"]["muted_until"]
    assert o["maint"]["scope"] == "tags" and o["maint"]["tags"] == ["e"]
    assert [w["reason"] for w in o["upcoming"]["maintenance"]] == ["Fibre swap"]
    assert o["watch"]["type"] == "http" and o["watch"]["ends_at"]
    assert "No monitor called 'nope'" in o["missing"]["error"]
    assert o["path"] == {"time": None, "hops": []}  # a ping monitor has a path only after an alert
    assert o["probes"]["probes"][0]["id"] == 1 and o["probes"]["probes"][0]["online"]
    assert isinstance(o["events"]["events"], list)
    assert "ISO 8601" in o["bad_time"]["error"]
    # changes are in the audit log under the token
    assert {r["action"] for r in q("SELECT action FROM audit_log WHERE username LIKE %s", "%token ci-write%")} >= {
        "create", "mute"}  # fmt: skip


def test_hosts_and_summary(ui, mcp_url):  # noqa: F811
    write = make_token(ui, "write")
    hid = ui.post("/hosts/new", data={"name": "Core", "address": "192.0.2.70", "check_ping": "on",
                                      "check_ports": "22"}).url.path.split("/")[-1]  # fmt: skip
    (ping,) = q("SELECT id FROM monitors WHERE host_id = %s AND probe = 'ping'", int(hid))
    now = datetime.now(UTC)
    with db.conn() as c:
        for i in range(30):  # half an hour of rounds, the last ten lossy
            c.execute(
                """INSERT INTO measurements (time, monitor_id, probe_id, sent, received, loss, ok, median, p90,
                                            min, max)
                   VALUES (%s, %s, 1, 20, %s, %s, TRUE, 10, 12, 9, 15)""",
                (now - timedelta(minutes=30 - i), ping["id"], 10 if i >= 20 else 20, 50 if i >= 20 else 0),
            )
        c.execute("UPDATE monitors SET state = 'alert', state_since = now() WHERE id = %s", (ping["id"],))

    async def steps(c):
        return (
            result(await c.call_tool("list_hosts", {})),
            result(await c.call_tool("get_host", {"host": "core"})),
            result(await c.call_tool("graph_summary", {"monitor": str(ping["id"]), "range": "1h"})),
            result(await c.call_tool("status", {})),
            result(await c.call_tool("mute", {"host": "Core", "minutes": 60})),
            result(await c.call_tool("mute", {"minutes": 5})),
            result(await c.call_tool("create_monitor", {"target": "192.0.2.70", "type": "tls", "host": "Core"})),
        )

    hosts, host, graph, status, muted, neither, tls = call(mcp_url, write, steps)
    (h,) = hosts["hosts"]
    assert h["name"] == "Core" and len(h["checks"]) == 2 and h["state"] == "alert"
    assert host["address"] == "192.0.2.70" and {m["type"] for m in host["checks"]} == {"ping", "tcp"}
    assert graph["totals"]["rounds"] == 30 and graph["worst_slices_by_loss"][0]["loss_max_pct"] == 50
    assert len(graph["slices"]) <= 24
    assert [m["id"] for m in status["alert"]] == [ping["id"]] and status["hosts_with_problems"][0]["name"] == "Core"
    assert muted == {"host": "Core", "checks": 2, "muted_until": muted["muted_until"]}
    assert "either monitor or host" in neither["error"]
    assert tls["type"] == "tls" and tls["target"] == "192.0.2.70:443" and tls["host_id"] == int(hid)


def test_endpoint_needs_a_token_and_the_setting(ui, mcp_url, monkeypatch):  # noqa: F811
    body = {"jsonrpc": "2.0", "id": 1, "method": "tools/list"}
    r = httpx.post(mcp_url, json=body)
    assert r.status_code == 401 and r.headers["www-authenticate"].startswith("Bearer")
    r = httpx.post(mcp_url, json=body, headers={"Authorization": "Bearer pa_wrong"})
    assert r.status_code == 401 and "unknown" in r.json()["detail"]
    token = make_token(ui, "read")
    ui.post("/settings/tokens/" + str(q("SELECT id FROM api_tokens WHERE name = 'ci-read'")[0]["id"]) + "/revoke")
    revoked = httpx.post(mcp_url, json=body, headers={"Authorization": f"Bearer {token}"})
    assert revoked.status_code == 401
    monkeypatch.setattr(settings, "mcp_enabled", False)
    r = httpx.post(mcp_url, json=body, headers={"Authorization": f"Bearer {make_token(ui, 'read')}"})
    assert r.status_code == 404 and "MCP_ENABLED" in r.json()["detail"]
