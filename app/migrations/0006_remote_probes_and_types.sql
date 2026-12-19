-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Remote probes, more monitor types, API tokens and an audit log.

-- Which probes measure a monitor (1 = the built-in probe), and how many must see a problem.
ALTER TABLE monitors
    ADD COLUMN probe_ids       SMALLINT[] NOT NULL DEFAULT '{1}',
    ADD COLUMN min_bad_probes  INT NOT NULL DEFAULT 1,
    -- dns
    ADD COLUMN dns_name        TEXT,
    ADD COLUMN dns_type        TEXT NOT NULL DEFAULT 'A',
    ADD COLUMN dns_server      TEXT NOT NULL DEFAULT '',          -- '' = the probe's own resolver
    ADD COLUMN expect_value    TEXT NOT NULL DEFAULT '',          -- dns: an answer must contain this
    -- tls
    ADD COLUMN tls_warn_days   INT NOT NULL DEFAULT 14,
    -- http: a JSON field that must have a value, e.g. status = ok
    ADD COLUMN http_json_path  TEXT NOT NULL DEFAULT '',
    ADD COLUMN http_json_value TEXT NOT NULL DEFAULT '',
    -- push (heartbeat): another system calls us
    ADD COLUMN push_token_hash TEXT UNIQUE,
    ADD COLUMN last_push       TIMESTAMPTZ;
CREATE INDEX monitors_probe_ids ON monitors USING GIN (probe_ids);

DROP TRIGGER monitors_config_changed ON monitors;
CREATE TRIGGER monitors_config_changed
AFTER INSERT OR DELETE OR UPDATE OF
    host, probe, port, url, http_method, expected_status, http_keyword, verify_tls, timeout_ms,
    interval_s, pings, enabled, mode, starts_at, ends_at, probe_ids, dns_name, dns_type, dns_server,
    expect_value, tls_warn_days, http_json_path, http_json_value
ON monitors FOR EACH STATEMENT EXECUTE FUNCTION bump_config_revision();

-- The alert state machine per probe; the monitor alerts when min_bad_probes of them are bad.
CREATE TABLE monitor_probe_state (
    monitor_id  INT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    probe_id    SMALLINT NOT NULL REFERENCES probes(id) ON DELETE CASCADE,
    fail_count  INT NOT NULL DEFAULT 0,
    last_check  TIMESTAMPTZ,
    last_error  TEXT,
    PRIMARY KEY (monitor_id, probe_id)
);

ALTER TABLE probes
    ADD COLUMN description       TEXT NOT NULL DEFAULT '',
    ADD COLUMN pull_url          TEXT NOT NULL DEFAULT '',   -- set = the server fetches from the probe
    ADD COLUMN pull_secret       TEXT,                       -- what the server shows the probe in pull mode
    ADD COLUMN pull_revision     BIGINT NOT NULL DEFAULT 0,  -- config revision last pushed to it
    ADD COLUMN pull_error        TEXT,
    ADD COLUMN offline_notified  BOOLEAN NOT NULL DEFAULT FALSE;

-- Per-hop results of the MTR probe (traceroute with statistics).
CREATE TABLE hops (
    time        TIMESTAMPTZ NOT NULL,
    monitor_id  INT NOT NULL,
    probe_id    SMALLINT NOT NULL DEFAULT 1,
    hop         SMALLINT NOT NULL,
    host        TEXT NOT NULL,       -- '???' when the hop didn't answer
    sent        SMALLINT NOT NULL,
    loss        REAL NOT NULL,
    best        REAL,
    avg         REAL,
    worst       REAL
);
SELECT create_hypertable('hops', by_range('time', INTERVAL '1 day'));
CREATE INDEX hops_monitor_time ON hops (monitor_id, probe_id, time DESC);
ALTER TABLE hops SET (timescaledb.compress, timescaledb.compress_segmentby = 'monitor_id, probe_id',
                      timescaledb.compress_orderby = 'time DESC, hop');

CREATE TABLE api_tokens (
    id          SERIAL PRIMARY KEY,
    name        TEXT NOT NULL,
    token_hash  TEXT UNIQUE NOT NULL,
    scope       TEXT NOT NULL DEFAULT 'read',   -- read | write
    user_id     INT REFERENCES users(id) ON DELETE CASCADE,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used   TIMESTAMPTZ,
    revoked_at  TIMESTAMPTZ
);

CREATE TABLE audit_log (
    id           BIGSERIAL PRIMARY KEY,
    time         TIMESTAMPTZ NOT NULL DEFAULT now(),
    user_id      INT REFERENCES users(id) ON DELETE SET NULL,
    username     TEXT NOT NULL DEFAULT '',        -- kept when the user is deleted
    action       TEXT NOT NULL,                   -- create | update | delete | …
    object_type  TEXT NOT NULL,                   -- monitor | channel | maintenance | …
    object_id    TEXT,
    summary      TEXT NOT NULL DEFAULT '',
    details      JSONB
);
CREATE INDEX audit_log_time ON audit_log (time DESC);
CREATE INDEX audit_log_object ON audit_log (object_type, object_id, time DESC);
