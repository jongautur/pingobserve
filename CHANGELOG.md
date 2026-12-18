# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## [0.3.0] – 2026-12-17

### Added
- `OIDC_ALLOWED_GROUPS`: only members of these groups (or of `OIDC_ADMIN_GROUP`) can log in with SSO.
  Anyone else is refused and no account is created for them.
- Users can be **disabled**. A disabled user is logged out immediately and can't log in, whether local or SSO.
  For SSO users this replaces deleting, which only had them recreated at their next login.
- Development Keycloak (`dev/keycloak/`) with a ready-made realm and test users, plus an end-to-end OIDC test that runs in CI.

## [0.2.0] – 2026-12-17

### Added
- **TCP probe:** measures how long a TCP handshake to `host:port` takes.
- **HTTP(S) probe:** measures full response time on a fresh connection, checks the status code (`200-399`, `200,204`, `2xx`),
  can require a keyword in the body, and can turn off TLS verification.
- Every round records why attempts failed (e.g. `3× timeout`, `HTTP 503`, `connection refused`), and this is shown in the UI and alert emails.
- Quick watch detects the probe from the target: `host` means ping, `host:port` means TCP, and an `http(s)://` URL means HTTP.
- `PROBE_CONCURRENCY` setting, which caps simultaneous TCP/HTTP attempts.

### Changed
- "Pings per round" is now "Attempts per round", and the default depends on the probe: ping 20, TCP 10, HTTP 5.
- Existing databases are upgraded automatically on startup.

## [0.1.0] – 2026-12-17

First public version.

### Added
- ICMP ping monitoring with fping: N pings per round, recording median, percentiles, min/max and packet loss.
- Continuous monitors, plus time-window monitors ("Quick watch" / *Snögg vöktun*) that start and stop on their own and email a summary.
- Smoke-style latency graphs (uPlot) with ranges from 1 hour to 1 year.
- Email alerts on loss or latency thresholds after N bad rounds in a row, plus recovery emails.
- Configuration lives in the database: changes in the UI apply without restarting anything.
- Local login with a default admin who must change the password on first login, plus OIDC single sign-on.
- User management, and a settings page with a test-email button.
- English and Icelandic UI.
- Docker Compose setup with TimescaleDB and a mailpit test inbox.
