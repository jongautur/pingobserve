# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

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
