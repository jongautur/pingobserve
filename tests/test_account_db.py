# SPDX-License-Identifier: AGPL-3.0-or-later
"""The account page: preferences saved on the account, email, password."""

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db
PW = "pw123456"


def browser(username="admin", password=PW):
    client = TestClient(app)
    client.post("/login", data={"username": username, "password": password})
    return client


@pytest.fixture
def admin(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE, email = 'admin@example.com'",
                  (hash_password(PW),))  # fmt: skip
    return browser()


def user_row():
    with db.conn() as c:
        return c.execute("SELECT * FROM users WHERE username = 'admin'").fetchone()


def test_preferences_follow_the_account_to_another_browser(admin):
    page = admin.get("/account")
    assert page.status_code == 200 and "Profile and preferences" in page.text
    r = admin.post("/account", data={"language": "is", "theme": "light", "email": "noc@example.com"})
    assert r.status_code == 200 and 'data-theme="light"' in r.text and 'lang="is"' in r.text
    row = user_row()
    assert (row["language"], row["theme"], row["email"]) == ("is", "light", "noc@example.com")

    other = browser()  # a new browser: no cookies, English Accept-Language
    home = other.get("/", headers={"accept-language": "en"})
    assert 'data-theme="light"' in home.text and 'lang="is"' in home.text

    # Back to the browser's language: the account no longer decides
    admin.post("/account", data={"language": "", "theme": "dark"})
    assert user_row()["language"] is None
    assert 'lang="en"' in browser().get("/", headers={"accept-language": "en"}).text


def test_invalid_values_are_ignored_and_bad_email_refused(admin):
    admin.post("/account", data={"language": "xx", "theme": "neon", "email": "not-an-email"})
    row = user_row()
    assert row["language"] is None and row["theme"] is None and row["email"] == "admin@example.com"


def test_sso_users_cannot_change_their_email(admin):
    with db.conn() as c:
        c.execute("UPDATE users SET auth_source = 'oidc' WHERE username = 'admin'")
    page = admin.get("/account").text
    assert "Your email comes from single sign-on." in page and "Change password" not in page
    admin.post("/account", data={"language": "is", "email": "other@example.com"})
    assert user_row()["email"] == "admin@example.com" and user_row()["language"] == "is"


def test_password_change_from_the_account_page(admin):
    assert admin.get("/account/password", follow_redirects=False).headers["location"] == "/account"
    r = admin.post("/account/password", data={"current": "wrong", "new": "newpass123", "confirm": "newpass123"})
    assert r.url.path == "/account" and "Current password is wrong." in r.text
    r = admin.post("/account/password", data={"current": PW, "new": "newpass123", "confirm": "newpass123"})
    assert r.url.path == "/account" and "Password changed." in r.text
    assert user_row()["email"] == "admin@example.com"  # the form has no email field: kept
    assert browser(password="newpass123").get("/account").status_code == 200
