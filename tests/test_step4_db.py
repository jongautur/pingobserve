# SPDX-License-Identifier: AGPL-3.0-or-later
"""Share links and status pages, against a real database."""

import re
import time
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from fastapi.testclient import TestClient

from app import alerts, db, status
from app.config import settings
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db


def add_monitor(**kw) -> int:
    cols = {"name": "m", "host": "192.0.2.1", "probe": "ping", "interval_s": 60, "pings": 3, "consecutive": 1} | kw
    with db.conn() as c:
        return c.execute(
            f"INSERT INTO monitors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            list(cols.values()),
        ).fetchone()["id"]


def ingest(mid, t, ok):
    with db.conn() as c:
        alerts.ingest(c, 1, [{"monitor_id": mid, "time": t, "sent": 3, "rtts": [5.0] * 3 if ok else [None] * 3}])


def refresh_rollups():
    """TimescaleDB's own refresh job starts as soon as the database exists; if it ran while the rounds
    above (dated 30 minutes back) were being added, the rollups show part of them until the next run.
    Refresh now, as the job would a few minutes later."""
    with psycopg.connect(settings.database_url, autocommit=True) as c:
        for view in ("measurements_5m", "measurements_1h", "measurements_1d"):
            for _ in range(100):
                try:
                    c.execute(f"CALL refresh_continuous_aggregate('{view}', NULL, NULL)")
                    break
                except psycopg.errors.LockNotAvailable:  # the job is refreshing right now: wait for it
                    time.sleep(0.1)


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


@pytest.fixture
def ui(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password("pw123456"),))
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "pw123456"})
        yield client


@pytest.fixture
def anon(app_db):
    with TestClient(app) as client:
        yield client


# --------------------------------------------------------------------------- share links
def _make_link(ui, mid, **form) -> str:
    page = ui.post(f"/monitors/{mid}/share", data={"period": "live", "days": "7", "show_target": "on"} | form).text
    return re.search(r'value="(http[^"]+/s/ps_[^"]+)"', page).group(1).split("/s/", 1)[1]


def test_share_link_works_without_login_until_revoked(ui, anon):
    mid = add_monitor(name="Customer link", host="198.51.100.7")
    ingest(mid, datetime.now(UTC) - timedelta(minutes=5), ok=True)
    token = _make_link(ui, mid, note="Ticket 42")
    assert "copy it now" not in ui.get(f"/monitors/{mid}").text  # shown once only

    page = anon.get(f"/s/{token}")
    assert page.status_code == 200 and "Customer link" in page.text and "198.51.100.7" in page.text
    assert "Ticket 42" in page.text and page.headers["x-robots-tag"] == "noindex"
    data = anon.get(f"/s/{token}/series?range=1y").json()  # beyond what a link may ask for
    assert data["end"] - data["start"] == pytest.approx(3 * 3600, abs=5)
    assert data["stats"]["rounds"] == 1
    assert q("SELECT views FROM share_links")[0]["views"] == 1  # graph refreshes don't count as views

    lid = q("SELECT id FROM share_links")[0]["id"]
    ui.post(f"/monitors/{mid}/share/{lid}/revoke")
    assert anon.get(f"/s/{token}").status_code == 404
    assert anon.get(f"/s/{token}/series").status_code == 404


def test_share_link_can_hide_target_and_expires(ui, anon):
    mid = add_monitor(name="Hidden", host="203.0.113.9")
    token = _make_link(ui, mid, show_target="")
    assert "203.0.113.9" not in anon.get(f"/s/{token}").text
    with db.conn() as c:
        c.execute("UPDATE share_links SET expires_at = now() - interval '1 second'")
    assert anon.get(f"/s/{token}").status_code == 404
    assert anon.get("/s/ps_made_up").status_code == 404


def test_quick_watch_window_link_and_summary(ui, anon):
    now = datetime.now(UTC)
    mid = add_monitor(mode="scheduled", starts_at=now - timedelta(hours=3), ends_at=now - timedelta(minutes=5),
                      notify_emails="a@b.is", share_in_summary=True)  # fmt: skip
    ingest(mid, now - timedelta(hours=2), ok=True)
    token = _make_link(ui, mid, period="window")
    data = anon.get(f"/s/{token}/series").json()
    assert data["start"] == pytest.approx((now - timedelta(hours=3)).timestamp(), abs=1)
    assert alerts.build_summaries() == 1
    body = q("SELECT body FROM outbox")[0]["body"]
    assert "Graph without logging in (valid 30 days): http" in body and "/s/ps_" in body
    assert q("SELECT count(*) AS n FROM share_links")[0]["n"] == 2


# --------------------------------------------------------------------------- status pages
def test_combine_states():
    assert status.combine(["up", "up"]) == "up"
    assert status.combine(["up", "down"]) == "degraded"
    assert status.combine(["down", "down", "paused"]) == "down"
    assert status.combine(["up", "maintenance"]) == "maintenance"
    assert status.combine(["paused"]) == "unknown"
    assert status.combine(["up", "unknown"]) == "unknown"


def _page(ui, **extra):
    a = add_monitor(name="internal-a", host="10.9.9.1", tags=["web"])
    b = add_monitor(name="internal-b", host="10.9.9.2", tags=["web"])
    core = add_monitor(name="core-1", host="10.9.9.3")
    form = {
        "title": "Network status", "slug": "net", "public": "on", "show_latency": "on",
        "entry_group": ["Core", "Web"], "entry_kind": ["monitor", "tag"],
        "entry_monitor": [str(core), str(core)], "entry_tag": ["", "web"],
        "entry_name": ["Backbone", "Websites"],
    } | extra  # fmt: skip
    r = ui.post("/status-pages/new", data=form)
    return a, b, core, r


def test_status_page_shows_state_and_uptime_without_targets(ui, anon):
    a, b, core, r = _page(ui)
    assert r.status_code == 200
    t = datetime.now(UTC) - timedelta(minutes=30)
    if (t + timedelta(minutes=3)).astimezone(settings.timezone).date() != t.astimezone(settings.timezone).date():
        t -= timedelta(minutes=5)  # keep the four samples on one day's bar
    for i in range(4):
        ingest(core, t + timedelta(minutes=i), ok=i != 0)  # 3 of 4 good -> 75 %
        ingest(a, t + timedelta(minutes=i), ok=True)
        ingest(b, t + timedelta(minutes=i), ok=False)  # b is down -> "Websites" degraded
    refresh_rollups()
    status._cache.clear()

    page = anon.get("/status/net")
    assert page.status_code == 200
    assert "Backbone" in page.text and "Websites" in page.text and "Some systems are degraded" in page.text
    for secret in ("10.9.9.", "internal-a", "core-1"):
        assert secret not in page.text

    data = anon.get("/status/net.json").json()
    core_row, web_row = data["groups"][0]["entries"][0], data["groups"][1]["entries"][0]
    assert (core_row["state"], web_row["state"]) == ("up", "degraded")
    assert core_row["uptime"]["24h"] == 75.0 and web_row["uptime"]["24h"] == 50.0
    assert len(core_row["days"]) == status.DAYS
    # The samples are 30 minutes old: just after midnight they belong to yesterday's bar.
    day = t.astimezone(settings.timezone).date().isoformat()
    assert next(d for d in core_row["days"] if d["date"] == day)["uptime"] == 75.0

    badge = anon.get(f"/status/net/badge/{web_row['id']}.svg")
    assert badge.headers["content-type"].startswith("image/svg+xml") and "degraded" in badge.text
    assert "75.00%" in anon.get(f"/status/net/badge/{core_row['id']}.svg?kind=uptime").text


def test_incidents_show_and_resolve(ui, anon):
    _page(ui)
    pid = q("SELECT id FROM status_pages")[0]["id"]
    ui.post(f"/status-pages/{pid}/incidents", data={"title": "Fibre cut", "severity": "major", "message": "Looking"})
    assert "Some systems are down" in anon.get("/status/net").text  # a major incident marks the page down
    iid = q("SELECT id FROM incidents")[0]["id"]
    ui.post(f"/status-pages/{pid}/incidents/{iid}", data={"status": "resolved", "message": "Spliced"})
    page = anon.get("/status/net").text
    assert "Past incidents" in page and "Spliced" in page
    assert anon.get("/status/net.json").json()["incidents"][0]["resolved"] is not None


def test_private_page_needs_login_and_slugs_are_checked(ui, anon):
    _page(ui, public="")
    assert anon.get("/status/net", follow_redirects=False).status_code == 303
    assert ui.get("/status/net").status_code == 200
    bad = ui.post("/status-pages/new", data={"title": "x", "slug": "Not OK!"})
    assert bad.status_code == 400
    taken = ui.post("/status-pages/new", data={"title": "x", "slug": "net"})
    assert taken.status_code == 400 and "taken" in taken.text
    assert anon.get("/status/nope").status_code == 404


def test_status_admin_pages_render(ui):
    _page(ui)
    pid = q("SELECT id FROM status_pages")[0]["id"]
    for p in ("/status-pages", "/status-pages/new", f"/status-pages/{pid}"):
        assert ui.get(p).status_code == 200, p
