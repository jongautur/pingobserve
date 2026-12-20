<h1>
  <picture>
    <source media="(prefers-color-scheme: dark)" srcset="docs/logo/lockup-dark.svg">
    <img alt="Ping Observe" src="docs/logo/lockup-light.svg" height="56">
  </picture>
</h1>

[![CI](https://github.com/jongautur/pingobserve/actions/workflows/ci.yml/badge.svg)](https://github.com/jongautur/pingobserve/actions/workflows/ci.yml)
[![License: AGPL v3](https://img.shields.io/badge/License-AGPL_v3-blue.svg)](LICENSE)

**Latency, packet-loss and availability monitoring with a web UI.** You set it up in the browser, not in config files.

Ping Observe measures your network the way [SmokePing](https://oss.oetiker.ch/smokeping/) does:
it sends several pings per round and graphs the median latency together with the spread of all replies, the "smoke".
Unlike SmokePing, monitors are managed in the browser and changes take effect immediately, with no config files and no restarts.

## Features

- **Monitor types:**
  - **ICMP ping** (fping): latency and packet loss.
  - **Ping + traceroute (MTR)**: the same, plus loss and latency per hop on the way, PingPlotter style. A route
    change shows up in the monitor's events, and a ping monitor records its path for 10 minutes after each alert.
  - **TCP connect**: how long it takes to open `host:port`, for services that block ping (SMTP, SSH, databases, …).
  - **HTTP(S)**: full response time on a fresh connection, with checks for the status code, a keyword or a JSON field in the body, and the TLS certificate.
  - **DNS**: query time for a name at a given server, optionally checking the answer.
  - **TLS certificate**: handshake time, and an alert well before the certificate expires.
  - **Push (heartbeat)**: a backup job or cron task calls a URL when it has run; silence means trouble.
- **Measure from several locations.** Run probes in other networks, pick per monitor where it is measured from,
  and alert only when two (or N) locations agree. Probes buffer results on disk and work from behind NAT; or the server calls them.
- **Hosts.** Group several checks of one machine (ping, TCP ports, HTTPS, certificate) under one host: one row
  in the list with the worst state, one page with every graph, and mute or maintenance for all of them at once.
- **Continuous monitors.** Always on, for core links, upstreams and important customers.
- **Quick watch (*Snögg vöktun*).** Watch a host for a few hours, overnight or for a week. It starts and stops on its own and emails a summary at the end.
  Handy when a customer reports "it drops in the evenings". Type `10.0.0.1`, `mail.example.com:25` or `https://example.com`
  and it picks the right probe.
- **Smoke graphs.** Median latency, RTT spread bands (min–max, 10–90%, 25–75%) and packet loss, from 1 hour to 1 year, with zoom.
- **Alerts** by email, Slack, Microsoft Teams or webhook. Loss or latency thresholds, with "N bad rounds in a row" to avoid noise,
  and a recovery message when it's OK again. Maintenance windows, mute and acknowledge, and **escalation**: an on-call
  channel hears about an alert only when nobody has acknowledged it within N minutes.
- **Tags, bulk actions and import** from CSV or an existing SmokePing `Targets` file.
- **Status pages** like Uptime Kuma's, with uptime, incidents and badges, and **share links** to a single graph for a customer.
- **JSON API** with tokens and OpenAPI docs, **Prometheus metrics**, and an **audit log**.
- **MCP server** (opt-in) so Claude and other AI assistants can answer "what is down?" or "how was the link last
  night?", and with write access acknowledge, mute or plan maintenance. Connect with an API token, or from
  claude.ai and the Claude apps through OAuth with just the URL.
- **Login.** Local users with optional two-factor login (authenticator app or passkeys) and rate limiting, and OIDC
  single sign-on: Entra ID, Keycloak, Authentik, Google and others. The first admin's password must be changed on first login.
  Access can be limited to IdP groups, admin rights can come from a group, and any user can be disabled with one click.
- **Scales.** fping probes targets in parallel batches; one web process stores about 700 rounds a second (40,000 monitors
  at a round a minute) and more can run side by side. TimescaleDB rollups keep year-long graphs fast.
- **Languages.** English and Icelandic, and it's easy to add more (see [CONTRIBUTING.md](CONTRIBUTING.md#translations)).

## Quick start

You need Docker with the Compose plugin.

```bash
git clone https://github.com/jongautur/pingobserve.git
cd pingobserve
cp .env.example .env        # at least set SECRET_KEY
docker compose up -d --build
```

- UI: http://localhost:8000. Log in with `admin` / `admin`; you'll be asked to set a new password.
- Test inbox: http://localhost:8025. Out of the box, every email is caught here by [mailpit](https://mailpit.axllent.org/).

## How it works

```
 browser ──► web ──────────────────────────────┐
            (UI, JSON API, probe API, alerting) ├──► PostgreSQL + TimescaleDB
 probe ───► web   (HTTPS: config + results)     │
 core ─────────────────────────────────────────┘
            (notifications, quick-watch summaries, heartbeats, pull-mode probes, housekeeping)
```

One image, three roles (`python -m app web|core|probe`):

- **web** serves the UI and the APIs, and evaluates alerts as results arrive. It keeps no state of its own,
  so you can run several copies behind a reverse proxy.
- **probe** takes the measurements and sends them to web over HTTP(S). It needs no database. It schedules
  rounds itself and buffers results while web is unreachable, so an outage or upgrade of the server loses no data.
  The built-in probe needs no setup; remote probes in other locations are added in Settings → Probes
  (see [docs/remote-probes.md](docs/remote-probes.md)).
- **core** delivers notifications from an outbox table, with retries, and writes quick-watch summaries.
  Run two for high availability: one leads (through a Postgres advisory lock) and the other takes over within seconds.

- **Probing:** every *interval* seconds, a round of *N* attempts starts, one per second: ICMP pings (`fping -C N`), TCP handshakes or HTTP requests.
  Each round stores the share of failed attempts ("loss"), min, max, average, median, the 10th/25th/75th/90th percentiles,
  every raw RTT, and why attempts failed (`3× timeout`, `HTTP 503`, …).
- **No restarts:** probes check for changed monitors every 2 seconds (an HTTP 304 when nothing changed), so anything changed in the UI applies on the next round.
- **Alerting:** a round counts as *bad* if there are no replies, loss ≥ the loss threshold, or median ≥ the latency threshold.
  After *N* bad rounds in a row the monitor goes to **alert** and an email is sent. The first good round sends a **recovery** email.
  Emails are queued in the same transaction as the alert and retried for about 8 hours if the mail server is down.
- **Storage:** raw rounds are kept for `RAW_RETENTION_DAYS` (default 30) and serve the short graph ranges.
  TimescaleDB rollups at 5 minutes, 1 hour and 1 day serve longer and older ranges and are kept for `ROLLUP_RETENTION_DAYS`
  (default 730). Everything is compressed after `COMPRESS_AFTER_DAYS` (default 7), usually to a tenth of the size.
- **Schema changes** are numbered SQL migrations in `app/migrations`, applied automatically at startup.

## Configuration

Everything is set through environment variables in `.env`. See [`.env.example`](.env.example) for the full list.

| Variable | Purpose |
|---|---|
| `SECRET_KEY` | Session signing key. **Required**: use a long random value. With an `https://` `BASE_URL`, web won't start without it. |
| `POSTGRES_PASSWORD` | Database password. |
| `BASE_URL` | Public URL, used for links in emails and the OIDC redirect. |
| `APP_TIMEZONE` | Time zone for display, schedules and emails (default `UTC`). |
| `DEFAULT_LANGUAGE` | `en` or `is`. Used for emails and when the browser doesn't ask for a supported language. |
| `SMTP_HOST`, `SMTP_PORT`, `SMTP_STARTTLS`, `SMTP_USER`, `SMTP_PASSWORD`, `SMTP_FROM` | Real mail server. If unset, mail goes to the bundled mailpit. |
| `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `OIDC_CLIENT_SECRET` | Enables SSO. Register `${BASE_URL}/auth/oidc/callback` as the redirect URI. |
| `OIDC_ALLOWED_GROUPS` | Comma-separated groups allowed to log in with SSO. **Recommended**: without it, anyone your identity provider lets through can log in (for Entra ID, that's the whole tenant). |
| `OIDC_ADMIN_GROUP` | Members of this group (from the `groups` claim) become admins, and are always allowed to log in. |
| `LOCAL_LOGIN_ENABLED` | Set to `false` once SSO works, to allow SSO logins only. |
| `DEFAULT_ADMIN_USER`, `DEFAULT_ADMIN_PASSWORD` | The first admin, made when there are no users. An empty password means a random one, printed once in the web log. |
| `SECURE_COOKIES` | Session cookie over HTTPS only. Defaults to on when `BASE_URL` is `https://`. |
| `REQUIRE_TWO_FACTOR` | Local users must add an authenticator app or a passkey before using the app (default off). |
| `SESSION_IDLE_MINUTES` | Log out after this many idle minutes (default 0: only the 12-hour session limit). |
| `BLOCK_PRIVATE_TARGETS` | Also refuse private and loopback addresses for HTTP/TCP/TLS/DNS checks and webhooks; link-local (cloud metadata) is always refused (default off). |
| `MAX_BODY_MB` | Largest request accepted (default 10). |
| `MCP_ENABLED` | Turns on the MCP server at `/mcp` for AI assistants, with API tokens (default off). See [docs/mcp.md](docs/mcp.md). |
| `MCP_OAUTH` | With MCP on, lets clients such as claude.ai connect through OAuth: a user logs in and approves them (default on; needs an https `BASE_URL`). |
| `RAW_RETENTION_DAYS` | How long raw rounds are kept (default 30). `RETENTION_DAYS` still works as the old name. |
| `ROLLUP_RETENTION_DAYS` | How long the hourly and daily rollups behind long graph ranges are kept (default 730). |
| `COMPRESS_AFTER_DAYS` | Compress raw rounds older than this (default 7). |
| `PROBE_SERVER_URL` | Where a probe reaches web (Compose sets `http://web:8000`). |
| `PROBE_BUFFER` | Rounds a probe keeps in memory while web is unreachable (default 250,000, about 1 KB each). |
| `PROBE_TOKEN`, `PROBE_BUFFER_FILE`, `PROBE_LISTEN`, `PROBE_PULL_SECRET` | For remote probes: see [docs/remote-probes.md](docs/remote-probes.md). |
| `AUDIT_RETENTION_DAYS` | How long the audit log is kept (default 365). |
| `FPING_CHUNK`, `FPING_CONCURRENCY`, `PROBE_CONCURRENCY` | Tuning for very large installs: ping batch size, parallel fping processes, and parallel TCP/HTTP attempts. |
| `SOURCE_URL` | Link to the source code in the footer. Point it at your fork if you run a modified version (see [License](#license)). |

To try SSO locally, there's a ready-made Keycloak in [`dev/keycloak/`](dev/keycloak/README.md).

OIDC issuer examples:
- Microsoft Entra ID: `https://login.microsoftonline.com/<tenant-id>/v2.0`. For `OIDC_ADMIN_GROUP`, add the groups claim in the app registration; the value is the group's object ID.
- Keycloak: `https://keycloak.example.com/realms/<realm>`
- Authentik: `https://authentik.example.com/application/o/<slug>/`

## Production checklist

- [ ] Set `SECRET_KEY` and `POSTGRES_PASSWORD` in `.env`.
- [ ] Serve over HTTPS behind a reverse proxy (nginx, Caddy, Traefik), and set `BASE_URL=https://…` (secure cookies follow).
- [ ] Leave `DEFAULT_ADMIN_PASSWORD` empty or strong, and consider `REQUIRE_TWO_FACTOR=true`.
- [ ] Configure real `SMTP_*` settings and remove the `mailpit` service from `docker-compose.yml`.
- [ ] Configure OIDC with `OIDC_ALLOWED_GROUPS`, then consider `LOCAL_LOGIN_ENABLED=false`.

See [SECURITY.md](SECURITY.md) for more.

## For AI agents

If you are an AI assistant helping someone install or configure Ping Observe, read
[AI-Setup.md](AI-Setup.md) first: it explains every `.env` setting, which values to choose for
common setups, the first login and the usual problems.

## Documentation

- [Remote probes](docs/remote-probes.md): measuring from several locations, pull mode
- [JSON API, Prometheus metrics, status page JSON and push monitors](docs/api.md)
- [MCP server for AI assistants](docs/mcp.md)
- [Backup and restore](docs/backup-restore.md)
- [Upgrading](docs/upgrading.md), including 0.3 → 0.4
- [Deploying with automatic updates](deploy/README.md)
- [Development](docs/development.md): running the tests, how the web interface is built, adding a monitor type

## Roadmap

See [ROADMAP.md](ROADMAP.md). Ideas and pull requests are welcome; see [CONTRIBUTING.md](CONTRIBUTING.md).

## License

Ping Observe is free software, licensed under the [GNU Affero General Public License v3.0 or later](LICENSE).

In short, you can use, modify and redistribute it, including commercially.
If you run a **modified** version as a service that other people use over a network, you must make your modified source code available to them (AGPL §13).
The footer links to the source code; set `SOURCE_URL` to your fork so that link stays correct.

Bundled third-party libraries keep their own licenses; see [THIRD_PARTY_NOTICES.md](THIRD_PARTY_NOTICES.md).
Ping Observe isn't affiliated with the SmokePing project.
