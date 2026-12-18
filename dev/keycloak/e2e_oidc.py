#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""End-to-end OIDC test against the dev Keycloak (dev/keycloak/compose.keycloak.yml).

Logs in through the real Keycloak login form, the same way a browser does, and checks:
  * alice (pingobserve-admins)  -> logged in, is admin
  * bob   (pingobserve-users)   -> logged in, not admin
  * mallory (other-team)        -> refused by OIDC_ALLOWED_GROUPS, no account created
  * disabling bob logs him out and blocks new logins; enabling lets him back in

Run it with the stack (plus Keycloak) up:

    docker run --rm --network host --add-host keycloak.localhost:127.0.0.1 \\
      -v "$PWD":/src -w /src python:3.13-slim \\
      sh -c "pip install -q httpx && python dev/keycloak/e2e_oidc.py"

Note: this creates the SSO users alice and bob in the Ping Observe database.
"""

import html
import os
import re
import sys

import httpx

BASE = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
failures = 0


def check(name: str, ok: bool, detail: str = "") -> None:
    global failures
    print(f"{'PASS' if ok else 'FAIL'}  {name}" + (f"  ({detail})" if detail and not ok else ""))
    if not ok:
        failures += 1


class Browser:
    """Minimal browser: follows redirects and, like real browsers, sends Keycloak's
    `Secure` cookies to http://*.localhost (Python's cookie jar refuses to)."""

    def __init__(self):
        self.client = httpx.Client(follow_redirects=False, timeout=30, headers={"Accept-Language": "en"})

    def _relax_cookies(self) -> None:
        for cookie in self.client.cookies.jar:
            cookie.secure = False

    def request(self, method: str, url: str, **kwargs) -> httpx.Response:
        resp = self.client.request(method, url, **kwargs)
        self._relax_cookies()
        for _ in range(10):
            if not resp.is_redirect:
                break
            resp = self.client.get(resp.url.join(resp.headers["location"]))
            self._relax_cookies()
        return resp

    def get(self, url: str) -> httpx.Response:
        return self.request("GET", url)

    def post(self, url: str, **kwargs) -> httpx.Response:
        return self.request("POST", url, **kwargs)


def sso_login(username: str, password: str) -> tuple[Browser, httpx.Response]:
    """Go through /auth/oidc/login -> Keycloak form -> callback, like a browser."""
    client = Browser()
    page = client.get(f"{BASE}/auth/oidc/login")
    form = re.search(r"<form[^>]*kc-form-login[^>]*>", page.text)
    action = re.search(r'action="([^"]+)"', form.group(0)) if form else None
    if not action:
        raise RuntimeError(f"Keycloak login form not found at {page.url}")
    resp = client.post(
        html.unescape(action.group(1)), data={"username": username, "password": password, "credentialId": ""}
    )
    return client, resp


def user_id(admin: Browser, username: str) -> str:
    page = admin.get(f"{BASE}/users").text
    m = re.search(rf"<td>{re.escape(username)}\b(?:(?!</tr>).)*?/users/(\d+)/disable", page, re.DOTALL)
    if not m:
        raise RuntimeError(f"user {username} not found on /users")
    return m.group(1)


def main() -> int:
    try:
        httpx.get(f"{BASE}/healthz", timeout=10).raise_for_status()
    except httpx.HTTPError as e:
        print(f"Ping Observe is not reachable at {BASE}: {e}")
        return 2

    alice, r = sso_login("alice", "alice-dev-pass")
    check("alice (admin group) is logged in", r.url.path == "/", str(r.url))
    r = alice.get(f"{BASE}/users")
    check("alice can open the admin-only Users page", r.status_code == 200 and r.url.path == "/users", str(r.url))

    bob, r = sso_login("bob", "bob-dev-pass")
    check("bob (users group) is logged in", r.url.path == "/", str(r.url))
    r = bob.get(f"{BASE}/users")
    check("bob is not an admin (Users page forbidden)", r.status_code == 403, f"{r.status_code} {r.url}")

    _, r = sso_login("mallory", "mallory-dev-pass")
    check("mallory (not in allowed groups) is refused", r.url.path == "/login" and "not allowed" in r.text, str(r.url))
    check("no account was created for mallory", "<td>mallory" not in alice.get(f"{BASE}/users").text)

    bob_id = user_id(alice, "bob")
    alice.post(f"{BASE}/users/{bob_id}/disable")
    r = bob.get(f"{BASE}/")
    check("disabling bob logs out his open session", r.url.path == "/login", str(r.url))
    _, r = sso_login("bob", "bob-dev-pass")
    check("disabled bob can't log in again", r.url.path == "/login" and "disabled" in r.text, str(r.url))

    alice.post(f"{BASE}/users/{bob_id}/disable")  # toggles back to enabled
    _, r = sso_login("bob", "bob-dev-pass")
    check("re-enabled bob can log in", r.url.path == "/", str(r.url))

    print(f"\n{'All checks passed' if not failures else f'{failures} check(s) failed'}")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
