# SPDX-License-Identifier: AGPL-3.0-or-later
"""Maintenance windows, import parsing, channel senders, mute times (no database needed)."""

import hashlib
import hmac
import json
from datetime import UTC, datetime, timedelta
from zoneinfo import ZoneInfo

import pytest

from app import channels, importer, maintenance
from app.config import settings
from app.main import mute_until

OSLO = ZoneInfo("Europe/Oslo")


def window(start, end, repeat="none", until=None, **kw):
    return {"starts_at": start, "ends_at": end, "repeat": repeat, "repeat_until": until,
            "all_monitors": True, "tags": [], "monitor_ids": []} | kw  # fmt: skip


# --------------------------------------------------------------------------- maintenance
def test_one_off_window():
    s = datetime(2026, 3, 1, 2, tzinfo=UTC)
    w = window(s, s + timedelta(hours=2))
    assert maintenance.active(w, s)
    assert maintenance.active(w, s + timedelta(minutes=119))
    assert not maintenance.active(w, s + timedelta(hours=2))
    assert not maintenance.active(w, s - timedelta(seconds=1))


def test_weekly_window_keeps_local_time_across_dst(monkeypatch):
    monkeypatch.setattr(settings, "timezone", OSLO)
    # Tuesday 02:00–04:00 Oslo time, starting in winter (UTC+1)
    first = datetime(2026, 3, 17, 2, tzinfo=OSLO)
    w = window(first, first + timedelta(hours=2), "weekly")
    summer = datetime(2026, 4, 7, 2, 30, tzinfo=OSLO)  # after the switch to UTC+2
    assert maintenance.active(w, summer)
    assert not maintenance.active(w, datetime(2026, 4, 7, 1, 30, tzinfo=OSLO))
    assert not maintenance.active(w, datetime(2026, 4, 8, 2, 30, tzinfo=OSLO))  # Wednesday
    occ = maintenance.occurrences(w, datetime(2026, 3, 16, tzinfo=UTC), datetime(2026, 4, 10, tzinfo=UTC))
    assert [s.astimezone(OSLO).hour for s, _e in occ] == [2, 2, 2, 2]
    assert [s.astimezone(OSLO).day for s, _e in occ] == [17, 24, 31, 7]


def test_repeat_until_and_scope():
    s = datetime(2026, 1, 1, 0, tzinfo=UTC)
    w = window(s, s + timedelta(hours=1), "daily", until=s + timedelta(days=2, minutes=1),
               all_monitors=False, tags=["pop:rvk"])  # fmt: skip
    assert maintenance.active(w, s + timedelta(days=2, minutes=30))
    assert not maintenance.active(w, s + timedelta(days=3, minutes=30))
    assert maintenance.applies(w, {"id": 1, "tags": ["pop:rvk", "core"]})
    assert not maintenance.applies(w, {"id": 1, "tags": ["core"]})
    assert maintenance.applies(w | {"tags": [], "monitor_ids": [7]}, {"id": 7, "tags": []})


def test_window_running_over_midnight():
    s = datetime(2026, 1, 1, 23, tzinfo=settings.timezone)
    w = window(s, s + timedelta(hours=3), "daily")
    assert maintenance.active(w, s + timedelta(days=5, hours=2))


# --------------------------------------------------------------------------- import
SMOKEPING = """
*** Targets ***
probe = FPing
menu = Top
title = Network

+ Core
menu = Core
++ rvk1
title = Reykjavik core 1
host = 10.0.0.1
++ mail
probe = TCPPing
port = 25
host = mail.example.com
+ Customers
++ acme
menu = Acme
host = acme.example.com
+++ web
probe = EchoPingHttps
host = www.acme.example.com
++ multi
host = /Core/rvk1 /Customers/acme
"""


def test_parse_smokeping():
    rows = importer.parse_smokeping(SMOKEPING)
    assert [(r["target"], r["name"], r["tags"]) for r in rows] == [
        ("10.0.0.1", "Reykjavik core 1", "Core"),
        ("mail.example.com:25", "mail", "Core"),
        ("acme.example.com", "Acme", "Customers"),
        ("https://www.acme.example.com/", "web", "Customers, acme"),
    ]


def test_parse_csv_with_and_without_header():
    with_header = importer.parse_csv("name;target;tags\nRouter;10.0.0.1;core\n")
    assert with_header == [{"line": 2, "name": "Router", "target": "10.0.0.1", "tags": "core"}]
    plain = importer.parse_csv("# comment\n10.0.0.2,Edge,edge pop:rvk\n\nexample.com\n")
    assert [(r["target"], r["name"], r["tags"]) for r in plain] == [
        ("10.0.0.2", "Edge", "edge pop:rvk"),
        ("example.com", "", ""),
    ]


def test_build_rows_validates_and_finds_duplicates():
    defaults = {"tags": "imported", "notify_emails": "noc@example.com", "interval_s": 60, "alerts_enabled": True}
    text = (
        "target,name,tags,interval\n10.0.0.1,A,core,30\nnot a host!,B,,\n"
        "10.0.0.1,again,,\n10.0.0.9,,,\nmail.example.com:25,M,,\n"
    )
    rows = importer.build_rows(text, defaults, existing={("ping", "10.0.0.9", None, None)})
    assert [r.ok for r in rows] == [True, False, False, False, True]
    first = rows[0].data
    assert (first["name"], first["tags"], first["interval_s"], first["notify_emails"]) == (
        "A",
        ["core", "imported"],
        30,
        "noc@example.com",
    )
    assert rows[1].errors and rows[2].duplicate and rows[3].duplicate
    assert (rows[4].data["probe"], rows[4].data["port"], rows[4].data["pings"]) == ("tcp", 25, 10)


# --------------------------------------------------------------------------- channels
@pytest.fixture
def posted(monkeypatch):
    calls = []
    monkeypatch.setattr(channels.netguard, "resolve_sync", lambda host, port=0: ["192.0.2.10"])  # no real DNS

    class Resp:
        def raise_for_status(self):
            pass

    def fake_post(url, content, headers, timeout):
        calls.append({"url": url, "body": json.loads(content), "raw": content, "headers": headers})
        return Resp()

    monkeypatch.setattr(channels.httpx, "post", fake_post)
    return calls


ROW = {"subject": "[Ping Observe] ALERT x", "body": "Problem: loss", "recipients": [],
       "payload": {"event": "alert", "monitor": {"id": 1}}}  # fmt: skip


def test_webhook_is_signed(posted):
    channels.send_webhook(ROW | {"config": {"url": "https://hook.example/x", "secret": "s3cret"}})
    (call,) = posted
    assert call["body"] == ROW["payload"]
    expected = hmac.new(b"s3cret", call["raw"], hashlib.sha256).hexdigest()
    assert call["headers"]["X-PingObserve-Signature"] == f"sha256={expected}"
    assert call["headers"]["X-PingObserve-Event"] == "alert"


def test_slack_and_teams_formats(posted):
    channels.send_slack(ROW | {"config": {"url": "https://hooks.slack.com/x"}})
    channels.send_teams(ROW | {"config": {"url": "https://teams.example/x"}})
    assert "ALERT x" in posted[0]["body"]["text"]
    card = posted[1]["body"]["attachments"][0]
    assert card["contentType"] == "application/vnd.microsoft.card.adaptive"
    assert card["content"]["body"][0]["text"] == ROW["subject"]


# --------------------------------------------------------------------------- mute
def test_mute_until(monkeypatch):
    monkeypatch.setattr(settings, "timezone", OSLO)
    now = datetime(2026, 6, 1, 10, tzinfo=OSLO)
    assert mute_until("60", now) == now + timedelta(hours=1)
    assert mute_until("morning", now) == datetime(2026, 6, 2, 8, tzinfo=OSLO)
    assert mute_until("morning", datetime(2026, 6, 1, 6, tzinfo=OSLO)) == datetime(2026, 6, 1, 8, tzinfo=OSLO)
    assert mute_until("", now) is None
    assert mute_until("99999999", now) is None


def test_webhook_to_link_local_is_refused():
    import pytest as _pytest

    from app import netguard

    with _pytest.raises(netguard.Refused):
        channels._post("http://169.254.169.254/latest", b"{}", {})
