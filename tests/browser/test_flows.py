# SPDX-License-Identifier: AGPL-3.0-or-later
"""The main flows in a real browser: what unit tests can't see (htmx swaps, app.js, layout).

Needs Playwright and its Chromium (`pip install -r requirements-browser.txt && playwright install chromium`)
and TEST_DATABASE_URL. Skipped when either is missing.
"""

import re
import socket
import threading
import time

import pytest
import uvicorn

from app import db
from app.main import app
from app.security import hash_password

from ..conftest import needs_db

playwright = pytest.importorskip("playwright.sync_api")
expect = playwright.expect
pytestmark = needs_db

PASSWORD = "browser-test-pw"


@pytest.fixture
def server(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE, email = 'admin@example.com'",
                  (hash_password(PASSWORD),))  # fmt: skip
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    # The test already opened the pool; the app's own startup would do the same.
    srv = uvicorn.Server(uvicorn.Config(app, host="127.0.0.1", port=port, lifespan="off", log_level="warning"))
    thread = threading.Thread(target=srv.run, daemon=True)
    thread.start()
    while not srv.started:
        time.sleep(0.05)
    yield f"http://127.0.0.1:{port}"
    srv.should_exit = True
    thread.join(5)


@pytest.fixture
def page(server):
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(base_url=server, viewport={"width": 1280, "height": 900})
        pg = context.new_page()
        errors = []
        pg.on("pageerror", lambda e: errors.append(str(e)))
        pg.goto("/login")
        pg.fill("input[name=username]", "admin")
        pg.fill("input[name=password]", PASSWORD)
        pg.click("button[type=submit], form button")
        expect(pg).to_have_url(f"{server}/")
        yield pg
        browser.close()
        assert not errors, errors


def add_monitor(page, name, probe, **fields):
    page.goto("/monitors/new")
    page.select_option("#probe", probe)
    for key, value in fields.items():
        page.fill(f"[name={key}]", value)
    page.fill("[name=name]", name)
    page.click("form.form-grid button.primary")
    expect(page).to_have_url(re.compile(r"/monitors/\d+$"))
    return int(page.url.rsplit("/", 1)[1])


def test_monitor_form_shows_the_fields_of_the_chosen_type(page):
    page.goto("/monitors/new")
    url, host, timeout = page.locator("[name=url]"), page.locator("[name=host]"), page.locator("[name=timeout_ms]")
    expect(host).to_be_visible()
    expect(url).to_be_hidden()
    expect(timeout).to_be_hidden()  # ping has no timeout
    expect(page.locator("#pings")).to_have_value("20")

    page.select_option("#probe", "http")
    expect(url).to_be_visible()
    expect(host).to_be_hidden()
    expect(host).to_be_disabled()  # hidden fields are not submitted
    expect(timeout).to_be_visible()
    expect(page.locator("#pings")).to_have_value("5")  # the type's default attempts
    expect(page.get_by_text("JSON check (optional)")).to_be_visible()

    page.select_option("#probe", "push")
    expect(page.locator("#pings")).to_be_hidden()
    expect(page.get_by_text("A push monitor isn't measured")).to_be_visible()


def test_create_monitor_and_use_its_tabs(page):
    mid = add_monitor(page, "Example site", "http", url="https://example.com/health")
    expect(page.locator("h1")).to_contain_text("Example site")
    expect(page.locator("#chart .uplot")).to_be_visible()

    page.get_by_role("tab", name="Settings").click()
    expect(page).to_have_url(re.compile(rf"/monitors/{mid}\?tab=settings$"))
    expect(page.get_by_text("Expected status")).to_be_visible()
    expect(page.locator("#chart")).to_have_count(0)

    page.get_by_role("tab", name="Sharing").click()
    page.get_by_role("button", name="Create link").click()
    expect(page.locator(".secret input")).to_have_value(re.compile(r"/s/ps_"))
    expect(page.get_by_role("tab", name=re.compile("Sharing"))).to_contain_text("1")

    page.get_by_role("tab", name="Overview").click()
    expect(page.locator("#chart .uplot")).to_be_visible()  # the graph mounts again after the swap
    page.go_back()
    expect(page).to_have_url(re.compile(r"tab=sharing$"))
    # MTR-only tab is not offered for an HTTP monitor measured from one place
    expect(page.get_by_role("tab", name="Path & locations")).to_have_count(0)


def test_dashboard_filter_bulk_actions_and_delete(page):
    for name in ("core-router", "edge-router", "mail"):
        add_monitor(page, name, "ping", host="192.0.2.1")
    page.goto("/")
    rows = page.locator("#monitors tbody tr[data-search]")
    expect(rows).to_have_count(3)

    page.fill("#filter", "router")
    expect(rows.filter(visible=True)).to_have_count(2)
    page.fill("#filter", "")

    bar = page.locator(".bulk-bar")
    expect(bar).to_be_hidden()
    page.locator("[data-check-all]").check()
    expect(bar).to_be_visible()
    expect(page.locator("#bulk-count")).to_have_text("3 selected")
    page.select_option("#bulk-action", "add_tag")
    page.fill("#bulk-tag", "lab")
    page.click(".bulk-bar button")
    expect(page.locator(".tag-row")).to_contain_text("lab")

    page.locator("#monitors input[name=ids]").first.check()
    page.select_option("#bulk-action", "delete")
    page.once("dialog", lambda d: d.accept())  # "Delete the selected monitors…?"
    page.click(".bulk-bar button")
    expect(rows).to_have_count(2)

    page.locator("#monitors tbody tr[data-search] td.target").first.click()  # whole row is a link
    expect(page).to_have_url(re.compile(r"/monitors/\d+$"))


def test_api_token_is_shown_once_with_copy_button(page):
    page.goto("/settings/tokens")
    page.fill("input[name=name]", "Prometheus")
    page.get_by_role("button", name="Create token").click()
    secret = page.locator(".secret input")
    expect(secret).to_have_value(re.compile(r"^pa_"))
    expect(page.get_by_role("button", name="Copy")).to_be_visible()
    page.reload()
    expect(page.locator(".secret")).to_have_count(0)


def test_status_page_editor_rows(page):
    add_monitor(page, "Core", "ping", host="192.0.2.1")
    page.goto("/status-pages/new")
    rows = page.locator("#entries tr")
    page.get_by_role("button", name=re.compile("Add row")).click()
    page.get_by_role("button", name=re.compile("Add row")).click()
    expect(rows).to_have_count(2)
    second = rows.nth(1)
    second.locator("[name=entry_kind]").select_option("tag")
    expect(second.locator("[name=entry_tag]")).to_be_visible()
    expect(second.locator("[name=entry_monitor]")).to_be_hidden()
    first = rows.nth(0)
    first.locator("[name=entry_monitor]").select_option(label="Core")
    expect(first.locator("[name=entry_name]")).to_have_value("Core")  # suggested from the monitor
    second.locator("[data-remove]").click()
    expect(rows).to_have_count(1)


def test_theme_and_small_screen_menu(page):
    expect(page.locator("html")).to_have_attribute("data-theme", "dark")
    page.locator(".side-foot").get_by_role("link", name="admin").click()  # the account page
    expect(page).to_have_url(re.compile("/account$"))
    page.get_by_label("Light").check()
    page.get_by_role("button", name="Save").click()
    expect(page.locator("html")).to_have_attribute("data-theme", "light")
    expect(page.get_by_text("Saved.")).to_be_visible()

    page.set_viewport_size({"width": 400, "height": 800})
    nav = page.locator("nav.nav")
    expect(nav).to_be_hidden()
    page.locator("[data-menu]").click()
    expect(nav).to_be_visible()
    nav.get_by_role("link", name="Maintenance").click()
    expect(page).to_have_url(re.compile("/maintenance$"))


def test_cross_site_form_posts_are_refused(page, server):
    r = page.request.post(f"{server}/monitors/new", form={"name": "x"}, headers={"Origin": "https://evil.example"})
    assert r.status == 403
    r = page.request.post(f"{server}/monitors/bulk", form={"action": "pause"}, headers={"Origin": server})
    assert r.status != 403


def test_settings_tabs(page):
    nav = page.locator("nav.nav")
    expect(nav.get_by_role("link", name="Probes")).to_have_count(0)  # admin pages live under Settings now
    nav.get_by_role("link", name="Settings").click()
    expect(page.get_by_role("tab", name="General")).to_have_attribute("aria-selected", "true")
    page.get_by_role("tab", name="Notification channels").click()
    page.get_by_role("link", name=re.compile("New channel")).first.click()
    expect(page.get_by_role("tab", name="Notification channels")).to_have_attribute("aria-selected", "true")
    page.get_by_role("tab", name="Users").click()
    expect(page).to_have_url(re.compile("/users$"))
    expect(nav.get_by_role("link", name="Settings")).to_have_attribute("aria-current", "page")


def test_passkey_register_and_log_in(server, monkeypatch):
    """A passkey made on the Security page logs in without a password, and as the second step after one.
    Chromium's virtual authenticator stands in for a fingerprint reader. WebAuthn needs a host name,
    so the browser uses localhost and BASE_URL says so."""
    from app.config import settings

    base = server.replace("127.0.0.1", "localhost")
    monkeypatch.setattr(settings, "base_url", base)
    with playwright.sync_playwright() as p:
        browser = p.chromium.launch()
        context = browser.new_context(base_url=base)
        pg = context.new_page()
        cdp = context.new_cdp_session(pg)
        cdp.send("WebAuthn.enable")
        cdp.send("WebAuthn.addVirtualAuthenticator", {"options": {
            "protocol": "ctap2", "transport": "internal", "hasResidentKey": True, "hasUserVerification": True,
            "isUserVerified": True, "automaticPresenceSimulation": True}})  # fmt: skip

        def password_login():
            pg.goto("/login")
            pg.fill("input[name=username]", "admin")
            pg.fill("input[name=password]", PASSWORD)
            pg.click("form[action='/login'] button")

        password_login()
        expect(pg).to_have_url(f"{base}/")
        pg.goto("/account/security")
        pg.fill("form[data-passkey-register] [name=name]", "Virtual key")
        pg.click("form[data-passkey-register] button")
        expect(pg.locator(".table")).to_contain_text("Virtual key")
        expect(pg.locator("#recovery-codes")).to_be_visible()  # the first factor comes with recovery codes

        context.clear_cookies()
        pg.goto("/login")
        pg.click("[data-passkey-login]")  # no username or password
        expect(pg).to_have_url(f"{base}/")

        context.clear_cookies()
        password_login()
        expect(pg).to_have_url(f"{base}/login/verify")
        pg.click("[data-passkey-login]")
        expect(pg).to_have_url(f"{base}/")
        browser.close()


def test_add_host_shows_checks_together(page):
    page.goto("/hosts/new")
    page.fill("[name=name]", "Edge")
    page.fill("[name=address]", "192.0.2.50")
    page.fill("[name=check_ports]", "22")
    page.click("form button.primary")
    expect(page.locator("h1")).to_contain_text("Edge")
    expect(page.locator(".host-check")).to_have_count(2)
    expect(page.locator("[data-chart] canvas")).to_have_count(2)  # one small graph per check
    page.goto("/")
    expect(page.locator("tr.host-row")).to_contain_text("Edge")
    expect(page.locator("tr.in-host")).to_have_count(2)
