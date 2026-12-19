# SPDX-License-Identifier: AGPL-3.0-or-later
"""Probe plugins and new monitor types: pure functions, no network or database."""

import asyncio
import json
import os

import pytest
from starlette.datastructures import FormData

from app.monitor_form import parse_monitor_form
from app.probe_agent import Agent
from app.probes import REGISTRY, ProbeFailure, cert_days_left, check_json, json_lookup, parse_mtr


def form(**kw):
    base = {"interval_s": "60", "consecutive": "3", "enabled": "on"}
    items = []
    for k, v in (base | kw).items():
        items += [(k, x) for x in v] if isinstance(v, list) else [(k, v)]
    return FormData(items)


def test_registry_has_every_measured_type():
    assert set(REGISTRY) == {"tcp", "http", "dns", "tls", "mtr"}


def test_json_lookup_and_check():
    doc = {"status": "ok", "checks": {"db": {"ok": True}}, "items": [{"state": "up"}]}
    assert json_lookup(doc, "checks.db.ok") is True
    assert json_lookup(doc, "items.0.state") == "up"
    with pytest.raises(KeyError):
        json_lookup(doc, "checks.cache")
    body = json.dumps(doc).encode()
    check_json(body, "status", "ok")
    check_json(body, "checks.db.ok", "true")  # JSON spelling for booleans
    check_json(body, "items.0.state", "")  # empty value: the field only has to exist
    with pytest.raises(ProbeFailure, match="status = ok"):
        check_json(body, "status", "fine")
    with pytest.raises(ProbeFailure, match="no JSON field"):
        check_json(b"<html>", "status", "ok")


def test_parse_mtr():
    out = json.dumps({"report": {"hubs": [
        {"count": 1, "host": "10.0.0.1", "Loss%": 0.0, "Snt": 10, "Best": 0.4, "Avg": 0.6, "Wrst": 1.2},
        {"count": 2, "host": "???", "Loss%": 100.0, "Snt": 10, "Best": 0.0, "Avg": 0.0, "Wrst": 0.0},
        {"count": 3, "host": "192.0.2.1", "Loss%": 10.0, "Snt": 10, "Best": 9.1, "Avg": 10.2, "Wrst": 15.0},
    ]}})  # fmt: skip
    hops = parse_mtr(out)
    assert [h["hop"] for h in hops] == [1, 2, 3]
    assert hops[1] == {"hop": 2, "host": "???", "sent": 10, "loss": 100.0, "best": None, "avg": None, "worst": None}
    assert hops[2]["avg"] == 10.2 and hops[2]["loss"] == 10.0


def test_cert_days_left():
    assert cert_days_left({"notAfter": "Jan  1 00:00:00 2030 GMT"}, now=1893456000 - 86400 * 10) == pytest.approx(10)


def test_form_dns_tls_push_and_locations():
    d, errors = parse_monitor_form(form(probe="dns", dns_name="example.com.", dns_type="mx", pings="3",
                                        timeout_ms="2000", expect_value="mail"))  # fmt: skip
    assert not errors and d["host"] == "example.com" and d["dns_type"] == "MX" and d["port"] is None
    _d, errors = parse_monitor_form(form(probe="dns", dns_name="", pings="3"))
    assert errors

    d, errors = parse_monitor_form(form(probe="tls", host="example.com", pings="1", tls_warn_days="21"))
    assert not errors and d["port"] == 443 and d["tls_warn_days"] == 21

    d, errors = parse_monitor_form(form(probe="push", interval_s="86400", name="Nightly backup"))
    assert not errors and d["host"] == "push" and d["pings"] == 1
    _d, errors = parse_monitor_form(form(probe="ping", host="192.0.2.1", pings="5", interval_s="864000"))
    assert errors

    d, errors = parse_monitor_form(form(probe="mtr", host="192.0.2.1", pings="10", probe_ids=["1", "3", "x"],
                                        min_bad_probes="2"))  # fmt: skip
    assert not errors and d["probe_ids"] == [1, 3] and d["min_bad_probes"] == 2


def test_agent_hops_pull_exchange_and_disk_buffer(tmp_path):
    from app.probes import ProbeResult

    a = Agent("http://server", "t")
    m = {"id": 7}
    from datetime import UTC, datetime

    for i in range(3):
        a.record(m, datetime.now(UTC), ProbeResult(1, [1.0], hops=[{"hop": 1}] if i == 0 else None))
    assert a.buffer[0][1]["hops"] == [{"hop": 1}] and "hops" not in a.buffer[1][1]

    path = str(tmp_path / "buf.jsonl")
    a.save_buffer(path)
    b = Agent("http://server", "t")
    b.load_buffer(path)
    assert [s for s, _r in b.buffer] == [1, 2, 3] and b.seq == 3

    # Pull: new config is applied, and rounds up to the ack are forgotten.
    cfg = {"revision": 9, "monitors": [{"id": 7, "probe": "ping", "mode": "continuous", "interval_s": 60}]}
    out = b.exchange(0, cfg)
    assert out["revision"] == 9 and [s for s, _r in out["rounds"]] == [1, 2, 3] and 7 in b.monitors
    assert [s for s, _r in b.exchange(2, None, "old-run")["rounds"]] == [1, 2, 3]  # ack for another run
    assert [s for s, _r in b.exchange(2, None, out["session"])["rounds"]] == [3]
    assert b.exchange(3, None, out["session"])["rounds"] == []
    b.save_buffer(path)
    assert os.path.getsize(path) == 0
    asyncio.run(b.client.aclose())
    asyncio.run(a.client.aclose())


def test_agent_keeps_config_on_disk(tmp_path, monkeypatch):
    from app.config import settings

    path = str(tmp_path / "buf.jsonl")
    monkeypatch.setattr(settings, "probe_buffer_file", path)
    a = Agent("http://server", "t")
    a.apply_config({"revision": 4, "monitors": [{"id": 1, "probe": "ping", "mode": "continuous", "interval_s": 60}]})
    b = Agent("http://server", "t")
    b.load_buffer(path)  # no buffer file yet, but the config is there
    assert list(b.monitors) == [1] and b.revision == 4
    asyncio.run(a.client.aclose())
    asyncio.run(b.client.aclose())


def test_sender_wakes_when_server_is_back():
    import httpx

    calls = []

    def handler(request):
        calls.append(request.url.path)
        return httpx.Response(503) if len(calls) == 1 else httpx.Response(200, json={"stored": 1})

    async def go():
        a = Agent("http://server", "t", transport=httpx.MockTransport(handler))
        a.buffer.append((1, {"monitor_id": 1}))
        a.send_failures = 5  # the next retry would be in 60 s
        task = asyncio.create_task(a.send_loop())
        await asyncio.sleep(0.1)
        a.wake.set()
        await asyncio.sleep(0.2)
        task.cancel()
        await a.client.aclose()
        return len(a.buffer)

    assert asyncio.run(go()) == 0 and len(calls) == 2
