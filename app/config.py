# SPDX-License-Identifier: AGPL-3.0-or-later
"""All configuration comes from environment variables (see .env.example)."""

import os
from zoneinfo import ZoneInfo


def _bool(name: str, default: bool = False) -> bool:
    val = os.getenv(name)
    if val is None or val == "":
        return default
    return val.strip().lower() in ("1", "true", "yes", "on")


INSECURE_DEFAULT_SECRET = "dev-insecure-change-me"  # noqa: S105 – only used to warn when unset


class Settings:
    database_url = os.getenv("DATABASE_URL", "postgresql://pingobserve:pingobserve@db:5432/pingobserve")
    secret_key = os.getenv("SECRET_KEY", INSECURE_DEFAULT_SECRET)
    base_url = os.getenv("BASE_URL", "http://localhost:8000").rstrip("/")
    # Default: on when BASE_URL is https, so the session cookie is never sent over plain HTTP.
    secure_cookies = _bool("SECURE_COOKIES", base_url.startswith("https://"))
    timezone = ZoneInfo(os.getenv("APP_TIMEZONE", "UTC"))
    # Storage. Raw rounds serve short graph ranges; pre-computed rollups (5 min, 1 h, 1 day) serve the rest.
    # RETENTION_DAYS is the pre-0.4 name for RAW_RETENTION_DAYS and still works.
    raw_retention_days = int(os.getenv("RAW_RETENTION_DAYS") or os.getenv("RETENTION_DAYS") or "30")
    rollup_retention_days = int(os.getenv("ROLLUP_RETENTION_DAYS", "730"))
    compress_after_days = int(os.getenv("COMPRESS_AFTER_DAYS", "7"))
    # UI language when the browser doesn't ask for a supported one; also used for emails
    default_language = os.getenv("DEFAULT_LANGUAGE", "en")
    # AGPL §13: users interacting over the network must be offered the source code.
    # Point this at your fork if you run a modified version.
    source_url = os.getenv("SOURCE_URL", "https://github.com/jongautur/pingobserve")

    # Default local admin (created only when the users table is empty)
    default_admin_user = os.getenv("DEFAULT_ADMIN_USER", "admin")
    # Empty: a random password, written to the log once when the admin is created.
    default_admin_password = os.getenv("DEFAULT_ADMIN_PASSWORD", "")

    # OIDC
    oidc_issuer = os.getenv("OIDC_ISSUER", "").rstrip("/")
    oidc_client_id = os.getenv("OIDC_CLIENT_ID", "")
    oidc_client_secret = os.getenv("OIDC_CLIENT_SECRET", "")
    oidc_scopes = os.getenv("OIDC_SCOPES", "openid email profile")
    oidc_display_name = os.getenv("OIDC_DISPLAY_NAME", "SSO")
    oidc_groups_claim = os.getenv("OIDC_GROUPS_CLAIM", "groups")
    oidc_admin_group = os.getenv("OIDC_ADMIN_GROUP", "")
    # Comma-separated groups allowed to log in with SSO (members of OIDC_ADMIN_GROUP always are).
    # Empty = anyone the identity provider lets through.
    oidc_allowed_groups = [g.strip().strip("/") for g in os.getenv("OIDC_ALLOWED_GROUPS", "").split(",") if g.strip()]
    # Allow local password login when OIDC is configured (keep on until SSO works)
    local_login_enabled = _bool("LOCAL_LOGIN_ENABLED", True)

    # SMTP
    smtp_host = os.getenv("SMTP_HOST", "")
    smtp_port = int(os.getenv("SMTP_PORT", "25"))
    smtp_user = os.getenv("SMTP_USER", "")
    smtp_password = os.getenv("SMTP_PASSWORD", "")
    smtp_starttls = _bool("SMTP_STARTTLS", False)
    smtp_ssl = _bool("SMTP_SSL", False)
    smtp_from = os.getenv("SMTP_FROM", "pingobserve@localhost")

    # Prober tuning
    fping_chunk = int(os.getenv("FPING_CHUNK", "50"))
    fping_concurrency = int(os.getenv("FPING_CONCURRENCY", "32"))
    # Max simultaneous TCP/HTTP attempts across all monitors
    probe_concurrency = int(os.getenv("PROBE_CONCURRENCY", "200"))

    # Probe process (python -m app probe). The built-in probe only needs PROBE_SERVER_URL;
    # a remote probe also needs the PROBE_TOKEN it was given when it was registered.
    probe_server_url = os.getenv("PROBE_SERVER_URL", "http://web:8000")
    probe_token = os.getenv("PROBE_TOKEN", "")
    probe_sync_seconds = float(os.getenv("PROBE_SYNC_SECONDS", "2"))
    # Rounds kept in memory while the server can't be reached: 250,000 is about 4 hours of
    # 1,000 monitors at one round a minute, or 2 days of 100. Roughly 1 KB of memory per round.
    probe_buffer = int(os.getenv("PROBE_BUFFER", "250000"))
    audit_retention_days = int(os.getenv("AUDIT_RETENTION_DAYS", "365"))
    # Keep unsent rounds in this file too, so they survive a restart of the probe.
    probe_buffer_file = os.getenv("PROBE_BUFFER_FILE", "")
    # Pull mode: the server calls the probe on this address (host:port), with this secret.
    probe_listen = os.getenv("PROBE_LISTEN", "")
    probe_pull_secret = os.getenv("PROBE_PULL_SECRET", "")

    # Log out after this many minutes without a request (0 = only the 12-hour session limit).
    session_idle_minutes = int(os.getenv("SESSION_IDLE_MINUTES", "0"))
    # Local users must set up two-factor login (authenticator app or passkey) before using the app.
    require_two_factor = _bool("REQUIRE_TWO_FACTOR", False)
    # The MCP endpoint at /mcp for AI assistants (docs/mcp.md).
    mcp_enabled = _bool("MCP_ENABLED", False)
    # With MCP on, clients can also connect through OAuth (claude.ai, the Claude apps): a user approves them.
    mcp_oauth = _bool("MCP_OAUTH", True)
    # Refuse monitor targets and webhook URLs on private and loopback addresses too (link-local,
    # e.g. cloud metadata at 169.254.169.254, is always refused). For shared or public installs.
    block_private_targets = _bool("BLOCK_PRIVATE_TARGETS", False)
    # Largest request body accepted (MB). The CSV import has its own, smaller limit.
    max_body_mb = int(os.getenv("MAX_BODY_MB", "10"))

    @property
    def oidc_enabled(self) -> bool:
        return bool(self.oidc_issuer and self.oidc_client_id)

    @property
    def smtp_enabled(self) -> bool:
        return bool(self.smtp_host)


settings = Settings()
