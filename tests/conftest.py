# SPDX-License-Identifier: AGPL-3.0-or-later
"""Shared fixtures. Database fixtures need TEST_DATABASE_URL (see tests/test_storage_db.py)."""

import os
import uuid

import psycopg
import pytest
from psycopg.conninfo import conninfo_to_dict, make_conninfo
from psycopg.rows import dict_row

from app import db, migrate
from app.config import settings

ADMIN_URL = os.getenv("TEST_DATABASE_URL")
needs_db = pytest.mark.skipif(not ADMIN_URL, reason="TEST_DATABASE_URL not set")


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


@pytest.fixture
def app_db(empty_db, monkeypatch):
    """A migrated database that the app's own pool (db.conn) points at, set up as at startup."""
    monkeypatch.setattr(settings, "database_url", empty_db)
    db.pool = None
    db.init_pool()
    db.init_schema()
    yield empty_db
    db.pool.close()
    db.pool = None
