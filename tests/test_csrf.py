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


def test_body_limit():
    from fastapi import FastAPI, Request
    from fastapi.testclient import TestClient

    from app.csrf import BodyLimit

    small = FastAPI()

    @small.post("/")
    async def echo(request: Request):
        return {"n": len(await request.body())}

    small.add_middleware(BodyLimit, max_bytes=100)
    client = TestClient(small)
    assert client.post("/", content=b"x" * 100).json() == {"n": 100}
    assert client.post("/", content=b"x" * 101).status_code == 413

    def chunks():  # no Content-Length: counted while reading
        yield b"x" * 80
        yield b"x" * 80

    assert client.post("/", content=chunks()).status_code == 413
