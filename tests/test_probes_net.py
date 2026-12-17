# SPDX-License-Identifier: AGPL-3.0-or-later
"""TCP and HTTP probes against local servers (no internet needed)."""

import asyncio
import socket
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest

from app.probes import (
    display_target,
    parse_status_spec,
    parse_target,
    probe_http,
    probe_tcp,
    summarize_errors,
)

FAST = 0.01  # spacing between attempts in tests


# --------------------------------------------------------------------------- #
# Parsing helpers
# --------------------------------------------------------------------------- #
def test_status_spec():
    assert parse_status_spec("200-399") == [(200, 399)]
    assert parse_status_spec("200, 204") == [(200, 200), (204, 204)]
    assert parse_status_spec("2xx,301") == [(200, 299), (301, 301)]


@pytest.mark.parametrize("spec", ["", "abc", "99", "600", "399-200", "2xx-3xx"])
def test_bad_status_spec(spec):
    with pytest.raises(ValueError):
        parse_status_spec(spec)


@pytest.mark.parametrize(
    ("text", "probe", "host", "port"),
    [
        ("1.1.1.1", "ping", "1.1.1.1", None),
        ("2001:db8::1", "ping", "2001:db8::1", None),
        ("router.example.net", "ping", "router.example.net", None),
        ("mail.example.com:25", "tcp", "mail.example.com", 25),
        ("[2001:db8::1]:443", "tcp", "2001:db8::1", 443),
        ("https://example.com/health", "http", "example.com", None),
        ("HTTP://example.com:8080", "http", "example.com", None),
    ],
)
def test_parse_target(text, probe, host, port):
    t = parse_target(text)
    assert (t["probe"], t["host"], t["port"]) == (probe, host, port)


@pytest.mark.parametrize("text", ["", "host:0", "host:70000", "ftp://example.com", "https://", "-x:80", "a b"])
def test_parse_target_rejects(text):
    with pytest.raises(ValueError):
        parse_target(text)


def test_display_target():
    assert display_target({"probe": "tcp", "host": "2001:db8::1", "port": 443}) == "[2001:db8::1]:443"
    assert display_target({"probe": "http", "host": "x", "url": "https://x/"}) == "https://x/"
    assert display_target({"probe": "ping", "host": "1.1.1.1"}) == "1.1.1.1"


def test_summarize_errors():
    assert summarize_errors([]) is None
    assert summarize_errors(["timeout"]) == "timeout"
    assert summarize_errors(["timeout", "timeout", "HTTP 503"]) == "2× timeout, 1× HTTP 503"


# --------------------------------------------------------------------------- #
# TCP
# --------------------------------------------------------------------------- #
def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def test_tcp_open_port():
    async def run():
        server = await asyncio.start_server(lambda r, w: w.close(), "127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        async with server:
            return await probe_tcp("127.0.0.1", port, count=3, timeout_ms=1000, spacing=FAST)

    res = asyncio.run(run())
    assert res.sent == 3
    assert all(r is not None and r >= 0 for r in res.rtts)
    assert res.error is None


def test_tcp_closed_port():
    res = asyncio.run(probe_tcp("127.0.0.1", _free_port(), count=2, timeout_ms=1000, spacing=FAST))
    assert res.rtts == [None, None]
    assert res.error == "2× connection refused"


def test_tcp_dns_failure():
    res = asyncio.run(probe_tcp("does-not-exist.invalid", 80, count=2, timeout_ms=2000, spacing=FAST))
    assert res.rtts == [None, None]
    assert res.error


# --------------------------------------------------------------------------- #
# HTTP
# --------------------------------------------------------------------------- #
class _Handler(BaseHTTPRequestHandler):
    def do_GET(self):  # noqa: N802
        status = 503 if self.path == "/down" else 200
        body = b"<html>all systems operational</html>"
        self.send_response(status)
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, *args):  # keep test output quiet
        pass


@pytest.fixture(scope="module")
def http_url():
    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    yield f"http://127.0.0.1:{server.server_address[1]}"
    server.shutdown()


def test_http_ok(http_url):
    res = asyncio.run(probe_http(http_url + "/", count=3, timeout_ms=2000, spacing=FAST))
    assert all(r is not None for r in res.rtts)
    assert res.error is None


def test_http_keyword(http_url):
    ok = asyncio.run(probe_http(http_url + "/", 1, 2000, keyword="operational", spacing=FAST))
    missing = asyncio.run(probe_http(http_url + "/", 1, 2000, keyword="maintenance", spacing=FAST))
    assert ok.rtts[0] is not None
    assert missing.rtts == [None]
    assert missing.error == "keyword not found"


def test_http_bad_status(http_url):
    res = asyncio.run(probe_http(http_url + "/down", count=2, timeout_ms=2000, spacing=FAST))
    assert res.rtts == [None, None]
    assert res.error == "2× HTTP 503"
    accepted = asyncio.run(probe_http(http_url + "/down", 1, 2000, expected_status="5xx", spacing=FAST))
    assert accepted.rtts[0] is not None


def test_http_connection_refused():
    res = asyncio.run(probe_http(f"http://127.0.0.1:{_free_port()}/", 1, 1000, spacing=FAST))
    assert res.rtts == [None]
    assert res.error == "connection refused"
