# SPDX-License-Identifier: AGPL-3.0-or-later
"""Tags, channels, maintenance, mute, acknowledge, bulk actions and import, against a real database."""

from datetime import UTC, datetime, timedelta

import pytest
from fastapi.testclient import TestClient

from app import alerts, db, outbox
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db


def add_monitor(**kw) -> int:
    cols = {"name": "m", "host": "192.0.2.1", "probe": "ping", "interval_s": 60, "pings": 5,
            "consecutive": 1, "notify_emails": "noc@example.com"} | kw  # fmt: skip
    with db.conn() as c:
        return c.execute(
            f"INSERT INTO monitors ({', '.join(cols)}) VALUES ({', '.join(['%s'] * len(cols))}) RETURNING id",
            list(cols.values()),
        ).fetchone()["id"]


def q(sql, *args):
    with db.conn() as c:
        return c.execute(sql, args).fetchall()


def ingest(mid, t, ok):
    with db.conn() as c:
        alerts.ingest(c, 1, [{"monitor_id": mid, "time": t, "sent": 3, "rtts": [5.0] * 3 if ok else [None] * 3}])


T0 = datetime.now(UTC) - timedelta(hours=1)


# --------------------------------------------------------------------------- alerting rules
def test_maintenance_silences_and_is_left_out_of_uptime(app_db):
    mid = add_monitor(tags=["pop:rvk"])
    with db.conn() as c:
        c.execute(
            "INSERT INTO maintenance (reason, starts_at, ends_at, tags) VALUES ('upgrade', %s, %s, '{pop:rvk}')",
            (T0 - timedelta(minutes=1), T0 + timedelta(minutes=10)),
        )
    ingest(mid, T0, ok=False)
    assert q("SELECT state, alert_notified FROM monitors")[0] == {"state": "alert", "alert_notified": False}
    assert q("SELECT count(*) AS n FROM outbox")[0]["n"] == 0
    assert q("SELECT kind FROM events") == [{"kind": "alert"}]  # still on record
    assert q("SELECT ok FROM measurements")[0]["ok"] is None

    # Maintenance is over and it's still down: now the alert goes out.
    ingest(mid, T0 + timedelta(minutes=11), ok=False)
    assert q("SELECT alert_notified FROM monitors")[0]["alert_notified"] is True
    assert [r["subject"][:21] for r in q("SELECT subject FROM outbox")] == ["[Ping Observe] ALERT "]


def test_recovery_only_follows_an_announced_alert(app_db):
    mid = add_monitor(muted_until=T0 + timedelta(minutes=5))
    ingest(mid, T0, ok=False)
    ingest(mid, T0 + timedelta(minutes=1), ok=True)
    assert q("SELECT state FROM monitors")[0]["state"] == "ok"
    assert q("SELECT count(*) AS n FROM outbox")[0]["n"] == 0
    assert [e["kind"] for e in q("SELECT kind FROM events ORDER BY id")] == ["alert", "recovery"]


def test_acknowledgement_clears_on_recovery(app_db):
    mid = add_monitor()
    ingest(mid, T0, ok=False)
    with db.conn() as c:
        c.execute("UPDATE monitors SET acked_at = now(), acked_by = 1")
    ingest(mid, T0 + timedelta(minutes=1), ok=False)
    assert q("SELECT acked_at IS NOT NULL AS acked FROM monitors")[0]["acked"]
    ingest(mid, T0 + timedelta(minutes=2), ok=True)
    assert q("SELECT acked_at, acked_by FROM monitors")[0] == {"acked_at": None, "acked_by": None}


def test_channels_receive_by_all_tag_or_pick(app_db):
    core = add_monitor(name="core", tags=["core"], notify_emails="")
    other = add_monitor(name="other", tags=["edge"], notify_emails="")
    with db.conn() as c:
        ids = {}
        for name, kind, all_m, tags in [("all", "webhook", True, []), ("core", "slack", False, ["core"]),
                                        ("picked", "teams", False, []), ("off", "slack", True, [])]:  # fmt: skip
            ids[name] = c.execute(
                """INSERT INTO channels (name, kind, config, all_monitors, tags, enabled)
                   VALUES (%s, %s, '{"url": "https://x.example"}', %s, %s, %s) RETURNING id""",
                (name, kind, all_m, tags, name != "off"),
            ).fetchone()["id"]
        c.execute("INSERT INTO monitor_channels VALUES (%s, %s)", (other, ids["picked"]))
    ingest(core, T0, ok=False)
    ingest(other, T0, ok=False)
    got = {(r["monitor"], r["channel"]) for r in q(
        "SELECT (payload->'monitor'->>'name') AS monitor, channel FROM outbox"
    )}  # fmt: skip
    assert got == {("core", "webhook"), ("core", "slack"), ("other", "webhook"), ("other", "teams")}

    sent = []
    outbox.deliver_due(db.conn, {"webhook": sent.append, "slack": sent.append, "teams": sent.append})
    assert {r["config"]["url"] for r in sent} == {"https://x.example"}
    assert q("SELECT count(*) AS n FROM outbox WHERE status = 'sent'")[0]["n"] == 4


def test_disabled_channel_skips_queued_rows(app_db):
    mid = add_monitor(notify_emails="")
    with db.conn() as c:
        c.execute(
            """INSERT INTO channels (name, kind, config, all_monitors)
               VALUES ('c', 'slack', '{"url": "https://x"}', TRUE)"""
        )
    ingest(mid, T0, ok=False)
    with db.conn() as c:
        c.execute("UPDATE channels SET enabled = FALSE")
    outbox.deliver_due(db.conn, {"slack": pytest.fail})
    assert q("SELECT status, last_error FROM outbox")[0] == {"status": "skipped", "last_error": "channel is disabled"}


def test_graph_shows_maintenance(app_db):
    mid = add_monitor(tags=["core"])
    with db.conn() as c:
        c.execute(
            """INSERT INTO maintenance (reason, starts_at, ends_at, repeat, tags)
               VALUES ('nightly', %s, %s, 'daily', '{core}')""",
            (T0 - timedelta(days=3), T0 - timedelta(days=3) + timedelta(hours=1)),
        )
        m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
        from app import maintenance

        got = maintenance.intervals_for(c, m, T0 - timedelta(days=2), T0 + timedelta(hours=1))
    assert len(got) in (2, 3) and all(i["reason"] == "nightly" for i in got)


# --------------------------------------------------------------------------- UI
@pytest.fixture
def ui(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password("pw123456"),))
    with TestClient(app) as client:
        assert client.post("/login", data={"username": "admin", "password": "pw123456"}).status_code == 200
        yield client


def test_create_with_tags_and_filter(ui):
    with db.conn() as c:
        cid = c.execute(
            """INSERT INTO channels (name, kind, config) VALUES ('noc', 'slack', '{"url":"https://x"}') RETURNING id"""
        ).fetchone()["id"]
    r = ui.post("/monitors/new", data={"probe": "ping", "host": "10.0.0.1", "name": "Edge", "tags": "Edge, pop:rvk",
                                        "mode": "continuous", "interval_s": "60", "pings": "20", "consecutive": "3",
                                        "enabled": "on", "alerts_enabled": "on", "channel_ids": str(cid)})  # fmt: skip
    assert r.status_code == 200
    m = q("SELECT id, tags FROM monitors")[0]
    assert m["tags"] == ["edge", "pop:rvk"]
    assert q("SELECT channel_id FROM monitor_channels") == [{"channel_id": cid}]
    add_monitor(name="Other", tags=["core"])
    page = ui.get("/?tag=pop:rvk").text
    assert "Edge" in page and ">Other<" not in page
    assert "Other" in ui.get("/?q=other").text


def test_bulk_actions(ui):
    a, b = add_monitor(name="a", tags=["x"]), add_monitor(name="b")
    ui.post("/monitors/bulk", data={"ids": [str(a), str(b)], "action": "add_tag", "tag": "pop:rvk, y"})
    assert [r["tags"] for r in q("SELECT tags FROM monitors ORDER BY id")] == [["pop:rvk", "x", "y"], ["pop:rvk", "y"]]
    ui.post("/monitors/bulk", data={"ids": [str(a)], "action": "remove_tag", "tag": "x"})
    ui.post("/monitors/bulk", data={"ids": [str(a), str(b)], "action": "pause"})
    ui.post("/monitors/bulk", data={"ids": [str(b)], "action": "mute", "for": "60"})
    rows = q("SELECT tags, enabled, muted_until IS NOT NULL AS muted FROM monitors ORDER BY id")
    assert rows == [{"tags": ["pop:rvk", "y"], "enabled": False, "muted": False},
                    {"tags": ["pop:rvk", "y"], "enabled": False, "muted": True}]  # fmt: skip
    ui.post("/monitors/bulk", data={"ids": [str(a), str(b)], "action": "delete"})
    assert q("SELECT count(*) AS n FROM monitors")[0]["n"] == 0


def test_mute_and_ack_buttons(ui):
    mid = add_monitor(state="alert")
    ui.post(f"/monitors/{mid}/mute", data={"for": "240"})
    ui.post(f"/monitors/{mid}/ack")
    page = ui.get(f"/monitors/{mid}").text
    assert "Muted until" in page and "Acknowledged by admin" in page
    ui.post(f"/monitors/{mid}/mute", data={"for": ""})
    assert q("SELECT muted_until FROM monitors")[0]["muted_until"] is None


def test_import_preview_then_create(ui):
    add_monitor(host="10.0.0.9")
    text = "target,name,tags\n10.0.0.1,A,core\n10.0.0.9,dup,\nbad host!,B,\n"
    r = ui.post("/monitors/import", data={"text": text, "tags": "imported", "action": "preview", "interval_s": "60"})
    assert "1 to create, 1 already exist, 1 with errors." in r.text
    assert q("SELECT count(*) AS n FROM monitors")[0]["n"] == 1  # preview creates nothing
    ui.post("/monitors/import", data={"text": text, "tags": "imported", "action": "create", "interval_s": "60"})
    assert q("SELECT name, tags FROM monitors WHERE name = 'A'") == [{"name": "A", "tags": ["core", "imported"]}]


def test_channel_and_maintenance_pages(ui):
    r = ui.post("/settings/channels/new", data={"name": "hook", "kind": "webhook", "url": "https://h.example/x",
                                                 "secret": "abc", "tags": "core", "enabled": "on"})  # fmt: skip
    assert r.status_code == 200
    ch = q("SELECT id, config, tags FROM channels")[0]
    assert ch["config"] == {"url": "https://h.example/x", "secret": "abc"} and ch["tags"] == ["core"]
    # Editing without retyping the secret keeps it.
    ui.post(
        f"/settings/channels/{ch['id']}",
        data={"name": "hook", "kind": "webhook", "url": "https://h.example/y", "enabled": "on"},
    )
    assert q("SELECT config FROM channels")[0]["config"] == {"url": "https://h.example/y", "secret": "abc"}
    assert ui.post("/settings/channels/new", data={"name": "x", "kind": "slack", "url": "ftp://no"}).status_code == 400

    r = ui.post("/maintenance/new", data={"reason": "Upgrade", "starts_at": "2030-01-01T02:00",
                                          "ends_at": "2030-01-01T04:00", "repeat": "weekly", "scope": "tags",
                                          "tags": "core"})  # fmt: skip
    assert "Upgrade" in r.text
    assert q("SELECT repeat, tags FROM maintenance") == [{"repeat": "weekly", "tags": ["core"]}]
    too_long = {"reason": "x", "starts_at": "2030-01-01T02:00", "ends_at": "2030-01-09T04:00",
                "repeat": "weekly", "scope": "all"}  # fmt: skip
    bad = ui.post("/maintenance/new", data=too_long)
    assert bad.status_code == 400


def test_every_page_renders(ui):
    mid = add_monitor(tags=["core"], state="alert", muted_until=datetime.now(UTC) + timedelta(hours=1))
    with db.conn() as c:
        cid = c.execute(
            """INSERT INTO channels (name, kind, config, tags) VALUES ('n', 'webhook', '{"url":"https://x"}', '{core}')
               RETURNING id"""
        ).fetchone()["id"]
        wid = c.execute(
            """INSERT INTO maintenance (reason, starts_at, ends_at, repeat, all_monitors)
               VALUES ('now', now() - interval '1 hour', now() + interval '1 hour', 'daily', TRUE) RETURNING id"""
        ).fetchone()["id"]
    pages = ["/", "/?state=maintenance", "/?state=muted", f"/monitors/{mid}", f"/monitors/{mid}/edit",
             "/monitors/new", "/monitors/import", "/settings", "/settings/channels", "/settings/channels/new",
             f"/settings/channels/{cid}", "/maintenance", "/maintenance/new", f"/maintenance/{wid}",
             f"/maintenance/new?monitor={mid}", "/settings/probes", "/settings/tokens", "/settings/audit",
             "/status-pages", "/api/v1/docs", "/users", "/watch"]  # fmt: skip
    for p in pages:
        r = ui.get(p)
        assert r.status_code == 200, p
    assert "🛠" in ui.get("/").text  # maintenance shown on the dashboard
    series = ui.get(f"/api/monitors/{mid}/series?range=3h").json()
    assert series["maintenance"] and series["maintenance"][0]["reason"] == "now"
