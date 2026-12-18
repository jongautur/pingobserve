# SPDX-License-Identifier: AGPL-3.0-or-later
"""Database pool + schema. Schema is created idempotently on startup."""

import logging

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings
from .security import hash_password

log = logging.getLogger(__name__)

pool: ConnectionPool | None = None

SCHEMA = """
CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE IF NOT EXISTS users (
    id                    SERIAL PRIMARY KEY,
    username              TEXT UNIQUE NOT NULL,
    email                 TEXT NOT NULL DEFAULT '',
    password_hash         TEXT,
    is_admin              BOOLEAN NOT NULL DEFAULT FALSE,
    must_change_password  BOOLEAN NOT NULL DEFAULT FALSE,
    auth_source           TEXT NOT NULL DEFAULT 'local',
    oidc_sub              TEXT UNIQUE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login            TIMESTAMPTZ
);

CREATE TABLE IF NOT EXISTS monitors (
    id                 SERIAL PRIMARY KEY,
    name               TEXT NOT NULL,
    host               TEXT NOT NULL,
    probe              TEXT NOT NULL DEFAULT 'ping',
    interval_s         INT NOT NULL DEFAULT 60,
    pings              INT NOT NULL DEFAULT 20,
    enabled            BOOLEAN NOT NULL DEFAULT TRUE,
    mode               TEXT NOT NULL DEFAULT 'continuous',   -- continuous | scheduled
    starts_at          TIMESTAMPTZ,
    ends_at            TIMESTAMPTZ,
    summary_sent       BOOLEAN NOT NULL DEFAULT FALSE,
    notify_emails      TEXT NOT NULL DEFAULT '',
    alerts_enabled     BOOLEAN NOT NULL DEFAULT TRUE,       -- email on alert/recovery
    loss_threshold     REAL,            -- percent, NULL = off
    latency_threshold  REAL,            -- ms (median), NULL = off
    consecutive        INT NOT NULL DEFAULT 3,
    notes              TEXT NOT NULL DEFAULT '',
    state              TEXT NOT NULL DEFAULT 'unknown',     -- unknown | ok | alert
    state_since        TIMESTAMPTZ,
    fail_count         INT NOT NULL DEFAULT 0,
    last_check         TIMESTAMPTZ,
    created_by         INT REFERENCES users(id) ON DELETE SET NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

CREATE TABLE IF NOT EXISTS measurements (
    time        TIMESTAMPTZ NOT NULL,
    monitor_id  INT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    sent        SMALLINT NOT NULL,
    received    SMALLINT NOT NULL,
    loss        REAL NOT NULL,
    min         REAL,
    p10         REAL,
    p25         REAL,
    median      REAL,
    p75         REAL,
    p90         REAL,
    max         REAL,
    avg         REAL,
    rtts        REAL[]
);
SELECT create_hypertable('measurements', 'time', if_not_exists => TRUE);
CREATE INDEX IF NOT EXISTS measurements_monitor_time ON measurements (monitor_id, time DESC);

CREATE TABLE IF NOT EXISTS events (
    id          BIGSERIAL PRIMARY KEY,
    time        TIMESTAMPTZ NOT NULL DEFAULT now(),
    monitor_id  INT REFERENCES monitors(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,      -- alert | recovery | summary | info
    message     TEXT NOT NULL,
    emailed     BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX IF NOT EXISTS events_monitor_time ON events (monitor_id, time DESC);

-- v0.2: TCP and HTTP probes. Added with ALTER so existing installs upgrade in place.
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS port            INT;                          -- tcp
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS url             TEXT;                         -- http
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS http_method     TEXT NOT NULL DEFAULT 'GET';
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS expected_status TEXT NOT NULL DEFAULT '200-399';
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS http_keyword    TEXT NOT NULL DEFAULT '';
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS verify_tls      BOOLEAN NOT NULL DEFAULT TRUE;
ALTER TABLE monitors ADD COLUMN IF NOT EXISTS timeout_ms      INT NOT NULL DEFAULT 5000;    -- tcp + http
ALTER TABLE measurements ADD COLUMN IF NOT EXISTS detail      TEXT;  -- why attempts failed, e.g. "HTTP 503"

-- v0.3: disabled users can't log in and are logged out immediately.
ALTER TABLE users ADD COLUMN IF NOT EXISTS disabled BOOLEAN NOT NULL DEFAULT FALSE;
"""


def init_pool() -> None:
    global pool
    if pool is None:
        pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=True,
        )
        pool.wait(timeout=60)


def conn():
    if pool is None:
        raise RuntimeError("init_pool() not called")
    return pool.connection()


def init_schema() -> None:
    """Create tables (safe to run from web and worker at the same time)."""
    with conn() as c:
        with c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(4242)")
            c.execute(SCHEMA)
            c.execute(
                "SELECT add_retention_policy('measurements', "
                f"INTERVAL '{int(settings.retention_days)} days', if_not_exists => TRUE)"
            )
            n = c.execute("SELECT count(*) AS n FROM users").fetchone()["n"]
            if n == 0:
                c.execute(
                    """INSERT INTO users (username, password_hash, is_admin, must_change_password)
                       VALUES (%s, %s, TRUE, TRUE)""",
                    (settings.default_admin_user, hash_password(settings.default_admin_password)),
                )
                log.warning(
                    "Created default admin user '%s' – you will be asked to change the password on first login",
                    settings.default_admin_user,
                )
