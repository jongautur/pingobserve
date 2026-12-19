-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Hosts: one machine or device with several checks (ping, TCP ports, HTTPS, certificate, …).
-- A check on a host measures the host's address (HTTP checks keep their own URL); its thresholds,
-- alerts and graphs stay its own. Maintenance windows and status page rows can cover a whole host.

CREATE TABLE hosts (
    id          SERIAL PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    address     TEXT NOT NULL,                       -- host name or IP the checks measure
    tags        TEXT[] NOT NULL DEFAULT '{}',
    notes       TEXT NOT NULL DEFAULT '',
    created_by  INT REFERENCES users(id) ON DELETE SET NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Deleting a host keeps its checks unless asked otherwise (they become standalone monitors).
ALTER TABLE monitors ADD COLUMN host_id INT REFERENCES hosts(id) ON DELETE SET NULL;
CREATE INDEX monitors_host ON monitors (host_id) WHERE host_id IS NOT NULL;

ALTER TABLE maintenance ADD COLUMN host_ids INT[] NOT NULL DEFAULT '{}';

-- A status page row shows one monitor, every monitor with a tag, or every check of a host.
ALTER TABLE status_entries ADD COLUMN host_id INT REFERENCES hosts(id) ON DELETE CASCADE;
ALTER TABLE status_entries DROP CONSTRAINT IF EXISTS status_entries_check;
ALTER TABLE status_entries ADD CONSTRAINT status_entries_one_target CHECK (num_nonnulls(monitor_id, tag, host_id) = 1);
