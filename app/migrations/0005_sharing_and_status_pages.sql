-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Read-only share links and public status pages.

-- A link to one monitor's graph that works without logging in, until it expires or is revoked.
CREATE TABLE share_links (
    id            SERIAL PRIMARY KEY,
    monitor_id    INT NOT NULL REFERENCES monitors(id) ON DELETE CASCADE,
    token_hash    TEXT UNIQUE NOT NULL,
    period_start  TIMESTAMPTZ,          -- a fixed period, e.g. a quick watch's window;
    period_end    TIMESTAMPTZ,          -- both NULL = live graph with range buttons
    show_target   BOOLEAN NOT NULL DEFAULT TRUE,
    note          TEXT NOT NULL DEFAULT '',
    expires_at    TIMESTAMPTZ NOT NULL,
    revoked_at    TIMESTAMPTZ,
    last_viewed   TIMESTAMPTZ,
    views         INT NOT NULL DEFAULT 0,
    created_by    INT REFERENCES users(id) ON DELETE SET NULL,
    created_at    TIMESTAMPTZ NOT NULL DEFAULT now()
);
CREATE INDEX share_links_monitor ON share_links (monitor_id);

-- Quick watch: put a share link in the summary email.
ALTER TABLE monitors ADD COLUMN share_in_summary BOOLEAN NOT NULL DEFAULT FALSE;

CREATE TABLE status_pages (
    id           SERIAL PRIMARY KEY,
    slug         TEXT UNIQUE NOT NULL CHECK (slug ~ '^[a-z0-9][a-z0-9-]{0,62}$'),
    title        TEXT NOT NULL,
    description  TEXT NOT NULL DEFAULT '',
    logo_url     TEXT NOT NULL DEFAULT '',
    public       BOOLEAN NOT NULL DEFAULT TRUE,     -- FALSE = only for logged-in users
    show_latency BOOLEAN NOT NULL DEFAULT FALSE,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    updated_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- One row on a page: a single monitor, or all monitors with a tag shown as one.
CREATE TABLE status_entries (
    id           SERIAL PRIMARY KEY,
    page_id      INT NOT NULL REFERENCES status_pages(id) ON DELETE CASCADE,
    group_name   TEXT NOT NULL DEFAULT '',
    position     INT NOT NULL DEFAULT 0,
    monitor_id   INT REFERENCES monitors(id) ON DELETE CASCADE,
    tag          TEXT,
    public_name  TEXT NOT NULL,
    CHECK ((monitor_id IS NULL) <> (tag IS NULL))
);
CREATE INDEX status_entries_page ON status_entries (page_id, position);

CREATE TABLE incidents (
    id           SERIAL PRIMARY KEY,
    page_id      INT NOT NULL REFERENCES status_pages(id) ON DELETE CASCADE,
    title        TEXT NOT NULL,
    severity     TEXT NOT NULL DEFAULT 'minor',     -- info | minor | major
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now(),
    resolved_at  TIMESTAMPTZ,
    created_by   INT REFERENCES users(id) ON DELETE SET NULL
);
CREATE INDEX incidents_page ON incidents (page_id, created_at DESC);

CREATE TABLE incident_updates (
    id           SERIAL PRIMARY KEY,
    incident_id  INT NOT NULL REFERENCES incidents(id) ON DELETE CASCADE,
    status       TEXT NOT NULL DEFAULT 'investigating',  -- investigating | identified | monitoring | resolved | update
    message      TEXT NOT NULL,
    created_at   TIMESTAMPTZ NOT NULL DEFAULT now()
);
