-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Tags, notification channels, maintenance windows, mute and acknowledge.

ALTER TABLE monitors
    ADD COLUMN tags            TEXT[] NOT NULL DEFAULT '{}',
    ADD COLUMN muted_until     TIMESTAMPTZ,          -- no notifications until then
    ADD COLUMN acked_at        TIMESTAMPTZ,          -- someone is on the current alert
    ADD COLUMN acked_by        INT REFERENCES users(id) ON DELETE SET NULL,
    ADD COLUMN alert_notified  BOOLEAN NOT NULL DEFAULT FALSE;  -- the current alert was sent out
CREATE INDEX monitors_tags ON monitors USING GIN (tags);

-- Where notifications go, besides each monitor's own email list.
CREATE TABLE channels (
    id          SERIAL PRIMARY KEY,
    name        TEXT UNIQUE NOT NULL,
    kind        TEXT NOT NULL,                     -- email | webhook | slack | teams
    config      JSONB NOT NULL DEFAULT '{}',       -- url, secret, recipients … depending on kind
    enabled     BOOLEAN NOT NULL DEFAULT TRUE,
    all_monitors BOOLEAN NOT NULL DEFAULT FALSE,   -- gets every monitor's notifications
    tags        TEXT[] NOT NULL DEFAULT '{}',      -- … or those of monitors with one of these tags
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);
-- … or those of monitors picked one by one.
CREATE TABLE monitor_channels (
    monitor_id  INT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    channel_id  INT NOT NULL REFERENCES channels(id) ON DELETE CASCADE,
    PRIMARY KEY (monitor_id, channel_id)
);

ALTER TABLE outbox
    ADD COLUMN channel_id  INT REFERENCES channels(id) ON DELETE CASCADE,
    ADD COLUMN payload     JSONB;                  -- structured version of the message, for webhooks

-- Planned work: rounds are still measured and graphed, but nothing is sent and uptime ignores them.
CREATE TABLE maintenance (
    id            SERIAL PRIMARY KEY,
    reason        TEXT NOT NULL,
    starts_at     TIMESTAMPTZ NOT NULL,
    ends_at       TIMESTAMPTZ NOT NULL CHECK (ends_at > starts_at),
    repeat        TEXT NOT NULL DEFAULT 'none',    -- none | daily | weekly (same local time)
    repeat_until  TIMESTAMPTZ,
    all_monitors  BOOLEAN NOT NULL DEFAULT FALSE,
    tags          TEXT[] NOT NULL DEFAULT '{}',
    monitor_ids   INT[] NOT NULL DEFAULT '{}',
    created_by    INT REFERENCES users(id) ON DELETE SET NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
