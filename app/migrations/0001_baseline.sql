-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Baseline schema for Ping Observe 0.4. Databases from 0.3 and earlier are not upgraded.

CREATE EXTENSION IF NOT EXISTS timescaledb;

CREATE TABLE users (
    id                    SERIAL PRIMARY KEY,
    username              TEXT UNIQUE NOT NULL,
    email                 TEXT NOT NULL DEFAULT '',
    password_hash         TEXT,
    is_admin              BOOLEAN NOT NULL DEFAULT FALSE,
    must_change_password  BOOLEAN NOT NULL DEFAULT FALSE,
    disabled              BOOLEAN NOT NULL DEFAULT FALSE,
    auth_source           TEXT NOT NULL DEFAULT 'local',
    oidc_sub              TEXT UNIQUE,
    created_at            TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_login            TIMESTAMPTZ
);

-- Where measurements are taken from. Row 1 is the probe built into this server.
CREATE TABLE probes (
    id          SMALLSERIAL PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    kind        TEXT NOT NULL DEFAULT 'remote',     -- local | remote
    token_hash  TEXT,                               -- remote probes authenticate with a token
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    last_seen   TIMESTAMPTZ,
    version     TEXT,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
INSERT INTO probes (id, name, kind) VALUES (1, 'local', 'local');
SELECT setval(pg_get_serial_sequence('probes', 'id'), 1);

CREATE TABLE monitors (
    id                 SERIAL PRIMARY KEY,
    name               TEXT NOT NULL,
    host               TEXT NOT NULL,
    probe              TEXT NOT NULL DEFAULT 'ping',       -- ping | tcp | http
    port               INT,                                -- tcp
    url                TEXT,                               -- http
    http_method        TEXT NOT NULL DEFAULT 'GET',
    expected_status    TEXT NOT NULL DEFAULT '200-399',
    http_keyword       TEXT NOT NULL DEFAULT '',
    verify_tls         BOOLEAN NOT NULL DEFAULT TRUE,
    timeout_ms         INT NOT NULL DEFAULT 5000,          -- tcp + http
    interval_s         INT NOT NULL DEFAULT 60,
    pings              INT NOT NULL DEFAULT 20,
    enabled            BOOLEAN NOT NULL DEFAULT TRUE,
    mode               TEXT NOT NULL DEFAULT 'continuous', -- continuous | scheduled
    starts_at          TIMESTAMPTZ,
    ends_at            TIMESTAMPTZ,
    summary_sent       BOOLEAN NOT NULL DEFAULT FALSE,
    notify_emails      TEXT NOT NULL DEFAULT '',
    alerts_enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    loss_threshold     REAL,                               -- percent, NULL = off
    latency_threshold  REAL,                               -- ms (median), NULL = off
    consecutive        INT NOT NULL DEFAULT 3,
    notes              TEXT NOT NULL DEFAULT '',
    state              TEXT NOT NULL DEFAULT 'unknown',    -- unknown | ok | alert
    state_since        TIMESTAMPTZ,
    fail_count         INT NOT NULL DEFAULT 0,
    -- Latest round, kept here so the dashboard never has to scan measurements.
    last_check         TIMESTAMPTZ,
    last_median        REAL,
    last_loss          REAL,
    created_by         INT REFERENCES users(id) ON DELETE SET NULL,
    created_at         TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at         TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row per round of attempts. No foreign key to monitors: a cascading delete across
-- compressed hypertable chunks is slow, so deleting a monitor removes its rows explicitly.
CREATE TABLE measurements (
    time        TIMESTAMPTZ NOT NULL,
    monitor_id  INT NOT NULL,
    probe_id    SMALLINT NOT NULL DEFAULT 1,
    sent        SMALLINT NOT NULL,
    received    SMALLINT NOT NULL,
    loss        REAL NOT NULL,
    ok          BOOLEAN,              -- round passed the monitor's thresholds (used for uptime)
    min         REAL,
    p10         REAL,
    p25         REAL,
    median      REAL,
    p75         REAL,
    p90         REAL,
    max         REAL,
    avg         REAL,
    rtts        REAL[],
    detail      TEXT                  -- why attempts failed, e.g. "3× timeout", "HTTP 503"
);
SELECT create_hypertable('measurements', by_range('time', INTERVAL '1 day'));
CREATE INDEX measurements_monitor_time ON measurements (monitor_id, probe_id, time DESC);

CREATE TABLE events (
    id          BIGSERIAL PRIMARY KEY,
    time        TIMESTAMPTZ NOT NULL DEFAULT now(),
    monitor_id  INT REFERENCES monitors(id) ON DELETE CASCADE,
    kind        TEXT NOT NULL,        -- alert | recovery | summary | info
    message     TEXT NOT NULL,
    emailed     BOOLEAN NOT NULL DEFAULT FALSE
);
CREATE INDEX events_monitor_time ON events (monitor_id, time DESC);
