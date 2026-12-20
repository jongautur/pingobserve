# SPDX-License-Identifier: AGPL-3.0-or-later
"""OAuth for the MCP server: discovery, registration, consent, code with PKCE, refresh, revoke, and limits."""

import base64
import hashlib
import secrets
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient

from app import db, oauth
from app.config import settings
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db

BASE = "http://localhost"
REDIRECT = "https://claude.example/api/mcp/auth_callback"
CLIENT_INFO = {"name": "t", "version": "1"}
INIT = {"jsonrpc": "2.0", "id": 1, "method": "initialize",
        "params": {"protocolVersion": "2025-06-18", "capabilities": {}, "clientInfo": CLIENT_INFO}}  # fmt: skip
MCP_HEADERS = {"Accept": "application/json, text/event-stream", "Content-Type": "application/json"}


@pytest.fixture
def ui(app_db, monkeypatch):
    monkeypatch.setattr(settings, "base_url", BASE)
    monkeypatch.setattr(settings, "mcp_enabled", True)
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password("pw123456"),))
    with TestClient(app, base_url=BASE) as client:
        yield client


def login(client):
    assert client.post("/login", data={"username": "admin", "password": "pw123456"}).status_code == 200


def rows(sql):
    with db.conn() as c:
        return c.execute(sql).fetchall()


def pkce():
    verifier = secrets.token_urlsafe(40)
    challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode()).digest()).rstrip(b"=").decode()
    return verifier, challenge


def register(client) -> str:
    r = client.post("/register", json={"client_name": "Claude", "redirect_uris": [REDIRECT],
                                       "token_endpoint_auth_method": "none"})  # fmt: skip
    assert r.status_code == 201, r.text
    return r.json()["client_id"]


def authorize(client, client_id, challenge, scope="read write") -> str:
    """Follow /authorize to the consent page; returns the signed request in it."""
    r = client.get("/authorize", params={"response_type": "code", "client_id": client_id, "redirect_uri": REDIRECT,
                                         "code_challenge": challenge, "code_challenge_method": "S256",
                                         "state": "xyz", "scope": scope, "resource": f"{BASE}/mcp"},
                   follow_redirects=False)  # fmt: skip
    assert r.status_code == 302, r.text
    consent = urlparse(r.headers["location"])
    assert consent.path == "/oauth/consent"
    return parse_qs(consent.query)["req"][0]


def approve(client, req, scope="read", decision="allow") -> dict:
    r = client.post("/oauth/consent", data={"req": req, "scope": scope, "decision": decision}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith(REDIRECT), r.text
    return {k: v[0] for k, v in parse_qs(urlparse(r.headers["location"]).query).items()}


def token(client, **data):
    return client.post("/token", data=data)


def mcp(client, access):
    return client.post("/mcp", json=INIT, headers=MCP_HEADERS | {"Authorization": f"Bearer {access}"})


def test_discovery_points_clients_to_oauth(ui):
    r = ui.post("/mcp", json=INIT, headers=MCP_HEADERS)
    assert r.status_code == 401
    assert f'resource_metadata="{BASE}/.well-known/oauth-protected-resource/mcp"' in r.headers["www-authenticate"]
    meta = ui.get("/.well-known/oauth-protected-resource/mcp").json()
    assert meta["resource"] == f"{BASE}/mcp" and meta["scopes_supported"] == ["read", "write"]
    server = ui.get("/.well-known/oauth-authorization-server").json()
    assert server["registration_endpoint"] == f"{BASE}/register"
    assert server["code_challenge_methods_supported"] == ["S256"]


def test_full_flow_read_token_refresh_and_revoke(ui):
    client_id = register(ui)
    verifier, challenge = pkce()
    req = authorize(ui, client_id, challenge)

    # Not logged in: the consent page sends you to log in, and back (with the request) afterwards.
    r = ui.get("/oauth/consent", params={"req": req}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/login?next=%2Foauth%2Fconsent%3Freq%3D")
    login(ui)
    page = ui.get("/oauth/consent", params={"req": req})
    assert page.status_code == 200 and "Claude" in page.text and "claude.example" in page.text
    assert page.headers["x-frame-options"] == "DENY"

    got = approve(ui, req, scope="read")
    assert got["state"] == "xyz"
    assert token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
                 code_verifier="wrong" * 10).status_code == 400  # fmt: skip
    t = token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
              code_verifier=verifier).json()  # fmt: skip
    assert t["scope"] == "read" and t["expires_in"] == 3600 and t["refresh_token"]
    # The code works once.
    assert token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
                 code_verifier=verifier).status_code == 400  # fmt: skip

    # It is an API token of this user, for /mcp only.
    assert rows("SELECT name, scope, resource FROM api_tokens") == [
        {"name": "MCP: Claude", "scope": "read", "resource": "mcp"}
    ]
    assert mcp(ui, t["access_token"]).status_code == 200
    api = ui.get("/api/v1/monitors", headers={"Authorization": f"Bearer {t['access_token']}"})
    assert api.status_code == 401 and "only for the MCP server" in api.text

    # Refresh: new tokens, the old ones stop working, still one API token.
    t2 = token(ui, grant_type="refresh_token", refresh_token=t["refresh_token"], client_id=client_id).json()
    assert t2["access_token"] != t["access_token"] and mcp(ui, t2["access_token"]).status_code == 200
    assert mcp(ui, t["access_token"]).status_code == 401
    assert (
        token(ui, grant_type="refresh_token", refresh_token=t["refresh_token"], client_id=client_id).status_code == 400
    )
    assert len(rows("SELECT 1 FROM api_tokens")) == 1

    # Revoke (what the client does on disconnect).
    assert ui.post("/revoke", data={"token": t2["refresh_token"], "client_id": client_id}).status_code == 200
    assert mcp(ui, t2["access_token"]).status_code == 401


def test_write_only_if_granted_and_asked(ui):
    login(ui)
    client_id = register(ui)
    verifier, challenge = pkce()
    got = approve(ui, authorize(ui, client_id, challenge, scope="read"), scope="write")  # asked for read only
    t = token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
              code_verifier=verifier).json()  # fmt: skip
    assert t["scope"] == "read"

    verifier, challenge = pkce()
    got = approve(ui, authorize(ui, client_id, challenge), scope="write")
    t = token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
              code_verifier=verifier).json()  # fmt: skip
    assert t["scope"] == "read write"
    # Connecting the same app again replaces its earlier token.
    with db.conn() as c:
        assert [r["scope"] for r in c.execute("SELECT scope FROM api_tokens WHERE revoked_at IS NULL")] == ["write"]


def test_denied_expired_and_off(ui, monkeypatch):
    login(ui)
    client_id = register(ui)
    _verifier, challenge = pkce()
    assert approve(ui, authorize(ui, client_id, challenge), decision="deny")["error"] == "access_denied"
    assert ui.get("/oauth/consent", params={"req": "tampered"}).status_code == 400

    # An expired access token is refused even though the row is there.
    verifier, challenge = pkce()
    got = approve(ui, authorize(ui, client_id, challenge))
    t = token(ui, grant_type="authorization_code", code=got["code"], redirect_uri=REDIRECT, client_id=client_id,
              code_verifier=verifier).json()  # fmt: skip
    with db.conn() as c:
        c.execute("UPDATE api_tokens SET expires_at = now() - interval '1 second'")
    assert mcp(ui, t["access_token"]).status_code == 401

    monkeypatch.setattr(oauth, "MAX_PENDING_CLIENTS", 1)
    register(ui)  # the first one was approved, so this is the only one waiting
    r = ui.post(
        "/register", json={"client_name": "x", "redirect_uris": [REDIRECT], "token_endpoint_auth_method": "none"}
    )
    assert r.status_code == 400 and "too many" in r.text

    monkeypatch.setattr(settings, "mcp_oauth", False)
    assert ui.get("/.well-known/oauth-authorization-server").status_code == 404
    assert "resource_metadata" not in ui.post("/mcp", json=INIT, headers=MCP_HEADERS).headers["www-authenticate"]
    monkeypatch.setattr(settings, "mcp_oauth", True)
    monkeypatch.setattr(settings, "base_url", "http://monitor.example.com")  # OAuth needs https
    assert ui.get("/.well-known/oauth-authorization-server").status_code == 404
