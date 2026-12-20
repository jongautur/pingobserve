# SPDX-License-Identifier: AGPL-3.0-or-later
"""Login security: rate limiting, two-factor login, sessions, the address guard."""

import re
import time

import pytest
from fastapi.testclient import TestClient

from app import db, login_security, netguard
from app.config import settings
from app.main import app
from app.security import hash_password

from .conftest import needs_db

PW = "pw123456"


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


@pytest.fixture
def admin(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password(PW),))


def client(username="admin", password=PW) -> TestClient:
    cl = TestClient(app)
    cl.__enter__()
    r = cl.post("/login", data={"username": username, "password": password}, follow_redirects=False)
    assert r.status_code == 303, r.text
    return cl


# --------------------------------------------------------------------------- pure functions
def test_totp_rfc6238_vector():
    secret = "GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ"  # "12345678901234567890"
    assert login_security.totp(secret, 1) == "287082"  # RFC 6238, T = 59 s
    assert login_security.check_totp(secret, "287 082", now=59) == 1
    assert login_security.check_totp(secret, "287082", last_step=1, now=59) is None  # used already
    assert login_security.check_totp(secret, "287082", now=59 + 30 * 3) is None  # too old


def test_netguard(monkeypatch):
    assert (
        netguard.refusal("169.254.169.254") and netguard.refusal("fe80::1") and netguard.refusal("::ffff:169.254.1.1")
    )
    assert netguard.refusal("10.0.0.1") is None and netguard.refusal("example.com") is None
    monkeypatch.setattr(settings, "block_private_targets", True)
    assert netguard.refusal("10.0.0.1") and netguard.refusal("127.0.0.1") and netguard.refusal("100.64.1.1")
    assert netguard.refusal("8.8.8.8") is None


# --------------------------------------------------------------------------- with the database


@needs_db
def test_rate_limit_and_lockout(admin):
    with TestClient(app) as cl:
        for _ in range(login_security.USER_LIMIT):
            assert cl.post("/login", data={"username": "admin", "password": "nope"}).status_code == 401
        # locked: even the right password is refused, before it is checked
        assert cl.post("/login", data={"username": "admin", "password": PW}).status_code == 429
        assert q("SELECT count(*) AS n FROM audit_log WHERE action = 'lockout'")[0]["n"] == 1
        # a minute later the lock is over; success clears the count
        with db.conn() as c:
            c.execute("UPDATE login_failures SET time = time - interval '2 minutes'")
        assert cl.post("/login", data={"username": "admin", "password": PW}, follow_redirects=False).status_code == 303
        assert q("SELECT count(*) AS n FROM login_failures WHERE username = 'admin'")[0]["n"] == 0


@needs_db
def test_totp_login_with_codes(admin):
    cl = client()
    cl.post("/account/totp/start")
    page = cl.get("/account/security").text
    secret = re.search(r'<code class="mono">([A-Z2-7]+)</code>', page).group(1)
    step = int(time.time() // 30)
    wrong = "000000" if login_security.totp(secret, step) != "000000" else "111111"
    cl.post("/account/totp", data={"code": wrong})
    assert q("SELECT totp_secret FROM users")[0]["totp_secret"] is None  # wrong code: not saved
    page = cl.post("/account/totp", data={"code": login_security.totp(secret, step)}).text
    codes = re.search(r'id="recovery-codes"[^>]*>([^<]+)</textarea>', page).group(1).split()
    assert len(codes) == 10 and q("SELECT totp_secret FROM users")[0]["totp_secret"] == secret

    with TestClient(app) as cl2:
        r = cl2.post("/login", data={"username": "admin", "password": PW}, follow_redirects=False)
        assert r.headers["location"] == "/login/verify"
        assert cl2.get("/", follow_redirects=False).status_code == 303  # not logged in yet
        # the code used to turn it on can't be used again
        assert cl2.post("/login/verify", data={"code": login_security.totp(secret, step)}).status_code == 401
        r = cl2.post("/login/verify", data={"code": codes[0].upper()}, follow_redirects=False)
        assert r.status_code == 303 and cl2.get("/", follow_redirects=False).status_code == 200
    assert len(q("SELECT recovery_codes FROM users")[0]["recovery_codes"]) == 9
    with TestClient(app) as cl3:  # a used recovery code is gone
        cl3.post("/login", data={"username": "admin", "password": PW})
        assert cl3.post("/login/verify", data={"code": codes[0]}).status_code == 401

    # an admin can turn it off for a user who lost everything
    with db.conn() as c:
        uid = c.execute("SELECT id FROM users").fetchone()["id"]
        from app.services import users

        users.reset_two_factor(c, {"id": None, "username": "test"}, uid)
    assert q("SELECT totp_secret, recovery_codes FROM users")[0] == {"totp_secret": None, "recovery_codes": []}


@needs_db
def test_sessions(admin, monkeypatch):
    a, b = client(), client()
    assert b.get("/", follow_redirects=False).status_code == 200
    a.post("/account/logout-everywhere")
    assert a.get("/", follow_redirects=False).status_code == 200  # this session stays
    assert b.get("/", follow_redirects=False).headers["location"].startswith("/login")
    # changing the password logs out the others too
    c = client()
    a.post("/account/password", data={"current": PW, "new": "newpass99", "confirm": "newpass99"})
    assert a.get("/", follow_redirects=False).status_code == 200
    assert c.get("/", follow_redirects=False).status_code == 303
    # idle timeout
    monkeypatch.setattr(settings, "session_idle_minutes", 1)
    now = time.time()
    monkeypatch.setattr(time, "time", lambda: now + 120)
    assert a.get("/", follow_redirects=False).status_code == 303


@needs_db
def test_require_two_factor(admin, monkeypatch):
    monkeypatch.setattr(settings, "require_two_factor", True)
    cl = client()
    assert cl.get("/", follow_redirects=False).headers["location"] == "/account/security"
    assert cl.get("/account/security").status_code == 200
    assert "required" in cl.get("/account/security").text


@needs_db
def test_internal_targets_refused(admin, monkeypatch):
    cl = client()
    r = cl.post("/monitors/new", data={"name": "meta", "probe": "http", "url": "http://169.254.169.254/latest/"})
    assert r.status_code == 400 and "link-local" in r.text
    monkeypatch.setattr(settings, "block_private_targets", True)
    r = cl.post("/watch", data={"host": "10.0.0.1:22", "hours": "1", "notify_emails": "a@example.com"})
    assert r.status_code == 400
    r = cl.post("/settings/channels/new", data={"name": "h", "kind": "webhook", "url": "http://127.0.0.1/x"})
    assert r.status_code == 400


@needs_db
def test_passkey_endpoints(admin):
    cl = client()
    o = cl.post("/account/passkeys/options").json()
    assert o["rp"]["id"] == "localhost" and o["challenge"] and o["authenticatorSelection"]["residentKey"] == "required"
    with TestClient(app) as anon:
        assert anon.post("/auth/passkey/options").json()["challenge"]
        r = anon.post("/auth/passkey", json={"credential": {"id": "AAAA", "rawId": "AAAA", "type": "public-key",
                                                            "response": {}}})  # fmt: skip
        assert r.status_code == 401
        assert anon.post("/auth/passkey", json={"credential": {}}).status_code == 400  # no challenge left


@needs_db
def test_first_admin_gets_random_password(app_db, monkeypatch, caplog):
    monkeypatch.setattr(settings, "default_admin_password", "")
    with db.conn() as c:
        c.execute("DELETE FROM users")
        db.seed_admin(c)
    assert "with the password" in caplog.text
    with TestClient(app) as cl:
        assert cl.post("/login", data={"username": "admin", "password": "admin"}).status_code == 401
