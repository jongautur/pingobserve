# SPDX-License-Identifier: AGPL-3.0-or-later
"""Migrations, policies and graph queries against a real TimescaleDB.

Skipped unless TEST_DATABASE_URL points at a server where the user may create databases, e.g.
    docker run -d -p 55432:5432 -e POSTGRES_PASSWORD=po timescale/timescaledb:latest-pg17
    TEST_DATABASE_URL=postgresql://postgres:po@127.0.0.1:55432/postgres pytest
"""

import os
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app import db, migrate, series

ADMIN_URL = os.getenv("TEST_DATABASE_URL")
pytestmark = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_URL not set")


@pytest.fixture
def empty_db():
    name = f"po_test_{uuid.uuid4().hex[:10]}"
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(**{**conninfo_to_dict(ADMIN_URL), "dbname": name})
    yield url
    with psycopg.connect(ADMIN_URL, autocommit=True) as c:
        c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


@pytest.fixture
def ready_db(empty_db):
    migrate.migrate(empty_db)
    with psycopg.connect(empty_db, row_factory=dict_row) as c:
        db.sync_policies(c)
    return empty_db


def test_migrate_fresh_then_noop(empty_db):
    assert migrate.migrate(empty_db) == [1, 2]
    assert migrate.migrate(empty_db) == []


def test_refuses_pre_04_database(empty_db):
    with psycopg.connect(empty_db, autocommit=True) as c:
        c.execute("CREATE TABLE monitors (id INT)")
    with pytest.raises(migrate.MigrationError, match="0.3 or earlier"):
        migrate.migrate(empty_db)


def test_refuses_database_from_newer_version(empty_db):
    migrate.migrate(empty_db)
    with psycopg.connect(empty_db, autocommit=True) as c:
        c.execute("INSERT INTO schema_migrations VALUES (99, 'future', 'x')")
    with pytest.raises(migrate.MigrationError, match="newer"):
        migrate.migrate(empty_db)


def test_failed_migration_leaves_nothing_behind(empty_db, tmp_path):
    (tmp_path / "0001_ok.sql").write_text("CREATE TABLE a (id INT);")
    (tmp_path / "0002_bad.sql").write_text("CREATE TABLE b (id INT); SELECT no_such_function();")
    with pytest.raises(migrate.MigrationError, match="0002_bad"):
        migrate.migrate(empty_db, migrate.discover(tmp_path))
    with psycopg.connect(empty_db) as c:
        assert c.execute("SELECT to_regclass('a') IS NOT NULL, to_regclass('b') IS NULL").fetchone() == (True, True)
        assert c.execute("SELECT array_agg(version) FROM schema_migrations").fetchone()[0] == [1]


def test_policies_follow_settings(ready_db, monkeypatch):
    monkeypatch.setattr(db.settings, "raw_retention_days", 12)
    with psycopg.connect(ready_db, row_factory=dict_row) as c:
        db.sync_policies(c)  # second run replaces the first
        jobs = c.execute(
            """SELECT hypertable_name AS rel, proc_name, config FROM timescaledb_information.jobs
               WHERE proc_name LIKE 'policy_%' AND hypertable_name LIKE 'measurements%'"""
        ).fetchall()
    retention = {j["rel"]: j["config"]["drop_after"] for j in jobs if j["proc_name"] == "policy_retention"}
    assert retention["measurements"] == "12 days"
    assert len(jobs) == 4 + 4 + 3  # retention + compression on 4 relations, refresh on 3 rollups


def test_rollups_match_raw(ready_db, monkeypatch):
    """The same window read from raw rounds and from each rollup gives the same averages."""
    start = datetime.now(UTC).replace(minute=0, second=0, microsecond=0) - timedelta(days=2)
    rows = []
    for i in range(48 * 60):  # one round a minute for 48 hours
        t = start + timedelta(minutes=i)
        lost = i % 7 == 0
        median = 10.0 + (i % 60) / 10
        rows.append(
            (
                t,
                1,
                1,
                20,
                18 if lost else 20,
                10.0 if lost else 0.0,
                not lost,
                median - 2,
                median - 1,
                median - 0.5,
                median,
                median + 0.5,
                median + 1,
                median + 2,
            )
        )
    with psycopg.connect(ready_db, autocommit=True, row_factory=dict_row) as c:
        with c.cursor() as cur:
            cur.executemany(
                """INSERT INTO measurements (time, monitor_id, probe_id, sent, received, loss, ok,
                          min, p10, p25, median, p75, p90, max) VALUES
                          (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                rows,
            )
        for view in ("measurements_5m", "measurements_1h", "measurements_1d"):
            c.execute("CALL refresh_continuous_aggregate(%s, NULL, NULL)", (view,))

        end = start + timedelta(days=2) - timedelta(seconds=1)
        results = {}
        for table in ("measurements", "measurements_5m", "measurements_1h"):
            src = next(s for s in series.sources() if s.table == table)
            monkeypatch.setattr(series, "choose", lambda *_a, src=src: (src, timedelta(hours=1)))
            results[table] = series.query(c, 1, 1, start, end, datetime.now(UTC), timedelta(hours=1))
        base_rows, base_stats = results["measurements"][2:]
        assert base_stats["rounds"] == 48 * 60
        assert float(base_stats["uptime"]) == pytest.approx(100 * (1 - 412 / 2880), abs=0.01)
        for table in ("measurements_5m", "measurements_1h"):
            got_rows, got_stats = results[table][2:]
            assert len(got_rows) == len(base_rows) == 48
            for a, b in zip(base_rows, got_rows, strict=True):
                assert a["t"] == b["t"]
                for k in ("min", "median", "p10", "p90", "max", "loss"):
                    assert b[k] == pytest.approx(a[k], rel=1e-5), (table, k)
            for k in ("rounds", "rounds_with_loss"):
                assert got_stats[k] == base_stats[k], (table, k)
            for k in ("avg_median", "avg_loss", "uptime"):
                assert float(got_stats[k]) == pytest.approx(float(base_stats[k]), rel=1e-5), (table, k)
