-- SPDX-License-Identifier: AGPL-3.0-or-later
-- OAuth for the MCP server: clients that can't send an API token header (claude.ai, the Claude apps)
-- register themselves and a user approves them. What they get is an API token of that user, limited to
-- /mcp and short-lived, renewed with a refresh token; it shows, and can be revoked, with the other tokens.

ALTER TABLE api_tokens
    ADD COLUMN expires_at         TIMESTAMPTZ,   -- NULL: doesn't expire (tokens made by hand)
    ADD COLUMN resource           TEXT,          -- NULL: the API and /mcp; 'mcp': only /mcp
    ADD COLUMN oauth_client_id    TEXT,          -- set for tokens an OAuth client got
    ADD COLUMN refresh_hash       TEXT UNIQUE,
    ADD COLUMN refresh_expires_at TIMESTAMPTZ;

-- Clients registered through dynamic client registration (RFC 7591): their metadata as sent.
CREATE TABLE oauth_clients (
    client_id   TEXT PRIMARY KEY,
    info        JSONB NOT NULL,
    created_at  TIMESTAMPTZ NOT NULL DEFAULT now()
);

-- Authorization codes: single use, valid for a few minutes.
CREATE TABLE oauth_codes (
    code_hash      TEXT PRIMARY KEY,
    client_id      TEXT NOT NULL REFERENCES oauth_clients(client_id) ON DELETE CASCADE,
    user_id        INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    scope          TEXT NOT NULL,                 -- read | write
    code_challenge TEXT NOT NULL,
    redirect_uri   TEXT NOT NULL,
    redirect_uri_explicit BOOLEAN NOT NULL,
    resource       TEXT,
    expires_at     TIMESTAMPTZ NOT NULL
);
