# SPDX-License-Identifier: AGPL-3.0-or-later
"""0.3 → 0.4: the CSV from scripts/export-0.3-monitors.sql imports cleanly."""

import pytest
from fastapi.testclient import TestClient

from app import db
from app.main import app
from app.security import hash_password

from .conftest import needs_db

pytestmark = needs_db

# Exactly what the export script printed for a real 0.3 database (ping, IPv6 TCP and HTTP monitors).
EXPORT = """target,name,tags,interval,attempts,loss_threshold,latency_threshold,consecutive,notify_emails,notes
192.0.2.1,"Core, ""main"" router","",60,20,10,,3,"noc@example.com, a@b.is",line1
[2001:db8::25]:25,mail v6,"",60,10,,,3,"",""
https://example.com/health,site,"",120,5,,500,3,"",""
"""


@pytest.fixture
def ui(app_db):
    with db.conn() as c:
        c.execute("UPDATE users SET password_hash = %s, must_change_password = FALSE", (hash_password("pw123456"),))
    with TestClient(app) as client:
        client.post("/login", data={"username": "admin", "password": "pw123456"})
        yield client


def test_export_from_03_imports(ui):
    form = {"text": EXPORT, "tags": "from-0.3", "interval_s": "60"}
    preview = ui.post("/monitors/import", data=form | {"action": "preview"}).text
    assert "3 to create, 0 already exist, 0 with errors." in preview
    ui.post("/monitors/import", data=form | {"action": "create"})
    with db.conn() as c:
        rows = {r["name"]: r for r in c.execute("SELECT * FROM monitors")}
    core = rows['Core, "main" router']
    assert (core["probe"], core["host"], core["pings"], core["loss_threshold"], core["consecutive"]) == (
        "ping", "192.0.2.1", 20, 10, 3)  # fmt: skip
    assert core["notify_emails"] == "noc@example.com, a@b.is" and core["notes"] == "line1"
    assert core["tags"] == ["from-0.3"]
    assert (rows["mail v6"]["probe"], rows["mail v6"]["host"], rows["mail v6"]["port"]) == ("tcp", "2001:db8::25", 25)
    site = rows["site"]
    assert (site["probe"], site["url"], site["interval_s"], site["latency_threshold"]) == (
        "http", "https://example.com/health", 120, 500)  # fmt: skip
