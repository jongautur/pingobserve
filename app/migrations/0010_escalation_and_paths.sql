-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Escalation: a channel can wait until an alert has gone unacknowledged for a while.
-- Paths: route changes are noticed, and a ping monitor records traceroutes for a while after it alerts.

-- NULL: the channel gets notifications at once (as before). A number: only alerts still open and
-- unacknowledged after that many minutes, and then their recovery.
ALTER TABLE channels ADD COLUMN escalate_after_min INT CHECK (escalate_after_min BETWEEN 1 AND 10080);

-- One row per alert and escalation channel, so an alert escalates once; the recovery goes to these channels.
CREATE TABLE escalations (
    monitor_id  INT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    channel_id  INT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    alert_since TIMESTAMPTZ NOT NULL,          -- the alert's monitors.state_since
    sent_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    PRIMARY KEY (monitor_id, channel_id, alert_since)
);

-- A ping monitor runs as mtr (ping + traceroute) until then, so its path at the time of an alert is kept.
ALTER TABLE monitors ADD COLUMN trace_until TIMESTAMPTZ;

-- The route a probe last saw for a monitor, and a different one seen since (reported once seen twice in a row,
-- so a load-balanced path that flips every round doesn't fill the events).
ALTER TABLE monitor_probe_state
    ADD COLUMN path         TEXT[],
    ADD COLUMN pending_path TEXT[];

DROP TRIGGER monitors_config_changed ON monitors;
CREATE TRIGGER monitors_config_changed
AFTER INSERT OR DELETE OR UPDATE OF
    host, probe, port, url, http_method, expected_status, http_keyword, verify_tls, timeout_ms,
    interval_s, pings, enabled, mode, starts_at, ends_at, probe_ids, dns_name, dns_type, dns_server,
    expect_value, tls_warn_days, http_json_path, http_json_value, trace_until
ON monitors FOR EACH STATEMENT EXECUTE FUNCTION bump_config_revision();
