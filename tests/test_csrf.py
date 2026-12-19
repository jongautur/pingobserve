# SPDX-License-Identifier: AGPL-3.0-or-later
from app.csrf import _allowed


def test_safe_methods_and_api_always_pass():
    evil = {"sec-fetch-site": "cross-site", "origin": "https://evil.example"}
    assert _allowed("GET", "/", evil)
    assert _allowed("POST", "/api/v1/monitors", evil)
    assert _allowed("POST", "/api/push/abc", evil)
    assert _allowed("POST", "/api/probe/v1/results", evil)


def test_fetch_metadata_decides_when_present():
    assert _allowed("POST", "/monitors/1/delete", {"sec-fetch-site": "same-origin"})
    assert _allowed("POST", "/login", {"sec-fetch-site": "none"})
    assert not _allowed("POST", "/monitors/1/delete", {"sec-fetch-site": "cross-site"})
    assert not _allowed("POST", "/monitors/1/delete", {"sec-fetch-site": "same-site"})


def test_origin_fallback():
    host = {"host": "ping.example.com"}
    assert _allowed("POST", "/users", host)  # no browser headers: scripts, tests
    assert _allowed("POST", "/users", host | {"origin": "https://ping.example.com"})
    assert not _allowed("POST", "/users", host | {"origin": "https://evil.example"})
    assert not _allowed("POST", "/users", host | {"origin": "null"})
