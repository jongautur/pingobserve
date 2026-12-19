-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Probes as separate processes: config revisions, idempotent ingest, notification outbox.

-- Probes fetch their monitor list only when this number has changed (HTTP ETag).
-- It moves on any change to the columns a probe uses, not on state updates after every round.
CREATE TABLE config_state (
    id        BOOLEAN PRIMARY KEY DEFAULT TRUE CHECK (id),
    revision  BIGINT NOT NULL DEFAULT 1
);
INSERT INTO config_state DEFAULT VALUES;

CREATE FUNCTION bump_config_revision() RETURNS trigger LANGUAGE plpgsql AS $$
BEGIN
    UPDATE config_state SET revision = revision + 1;
    RETURN NULL;
END $$;

CREATE TRIGGER monitors_config_changed
AFTER INSERT OR DELETE OR UPDATE OF
    host, probe, port, url, http_method, expected_status, http_keyword, verify_tls, timeout_ms,
    interval_s, pings, enabled, mode, starts_at, ends_at
ON monitors FOR EACH STATEMENT EXECUTE FUNCTION bump_config_revision();

CREATE TRIGGER probes_config_changed
AFTER INSERT OR DELETE OR UPDATE OF enabled ON probes
FOR EACH STATEMENT EXECUTE FUNCTION bump_config_revision();

CREATE UNIQUE INDEX probes_token_hash ON probes (token_hash);

-- A probe re-sends a batch when it didn't get an answer; the duplicate rounds are ignored.
DROP INDEX measurements_monitor_time;
CREATE UNIQUE INDEX measurements_monitor_probe_time ON measurements (monitor_id, probe_id, time DESC);

-- Notifications are written here in the same transaction as the event that caused them,
-- and delivered by the core process with retries, so none are lost on a restart or mail outage.
CREATE TABLE outbox (
    id               BIGSERIAL PRIMARY KEY,
    created_at       TIMESTAMPTZ NOT NULL DEFAULT now(),
    channel          TEXT NOT NULL DEFAULT 'email',
    recipients       TEXT[] NOT NULL,
    subject          TEXT NOT NULL,
    body             TEXT NOT NULL,
    event_id         BIGINT REFERENCES events(id) ON DELETE SET NULL,
    status           TEXT NOT NULL DEFAULT 'pending',   -- pending | sent | failed | skipped
    attempts         INT NOT NULL DEFAULT 0,
    next_attempt_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    sent_at          TIMESTAMPTZ,
    last_error       TEXT
);
CREATE INDEX outbox_due ON outbox (next_attempt_at) WHERE status = 'pending';
