-- SPDX-License-Identifier: AGPL-3.0-or-later
-- Login security: failed attempts (for rate limiting), two-factor login and passkeys,
-- and a session generation per user so "log out everywhere" can end every session.

-- One row per failed password or code. Rows older than a day are deleted as new ones come in.
CREATE TABLE login_failures (
    id        BIGSERIAL PRIMARY KEY,
    time      TIMESTAMPTZ NOT NULL DEFAULT now(),
    username  TEXT NOT NULL DEFAULT '',
    ip        TEXT NOT NULL DEFAULT ''
);
CREATE INDEX login_failures_username ON login_failures (lower(username), time DESC);
CREATE INDEX login_failures_ip ON login_failures (ip, time DESC);

ALTER TABLE users
    -- A session remembers the generation it started in; raising it logs out every session.
    ADD COLUMN session_epoch   INT NOT NULL DEFAULT 0,
    -- Authenticator app (TOTP, RFC 6238): base32 secret, set once the first code was confirmed.
    ADD COLUMN totp_secret     TEXT,
    ADD COLUMN totp_last_step  BIGINT NOT NULL DEFAULT 0,      -- a code can be used once
    -- One-time recovery codes, stored hashed; a used code is removed.
    ADD COLUMN recovery_codes  TEXT[] NOT NULL DEFAULT '{}';

-- Passkeys (WebAuthn). A passkey verifies the user itself, so it is a whole login on its own.
CREATE TABLE passkeys (
    id             SERIAL PRIMARY KEY,
    user_id        INT NOT NULL REFERENCES users(id) ON DELETE CASCADE,
    credential_id  BYTEA UNIQUE NOT NULL,
    public_key     BYTEA NOT NULL,
    sign_count     BIGINT NOT NULL DEFAULT 0,
    transports     TEXT[] NOT NULL DEFAULT '{}',
    name           TEXT NOT NULL DEFAULT '',
    created_at     TIMESTAMPTZ NOT NULL DEFAULT now(),
    last_used      TIMESTAMPTZ
);
CREATE INDEX passkeys_user ON passkeys (user_id);
