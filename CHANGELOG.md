# Changelog

All notable changes to this project are documented here.
The format follows [Keep a Changelog](https://keepachangelog.com/en/1.1.0/), and versions follow [Semantic Versioning](https://semver.org/).

## 0.7.0 – 2026-12-20

### Added
- **Escalation.** A channel can be set to get only alerts still unacknowledged after N minutes (an on-call
  phone, a manager's channel), once per alert, and then its recovery. Alerts that are muted, in maintenance or
  acknowledged in time don't escalate. Shown as an "escalation" event; set on the channel's form or with
  `escalate_after_min` in the API.
- **Route changes.** When the path an MTR monitor (or a traced ping monitor) takes changes and stays changed for
  two rounds, a "route" event says at which hop and to what, e.g. `route changed at hop 3: 10.1.1.1 → 10.2.2.2`.
- **Traceroute after an alert.** A ping monitor that alerts runs as MTR (the same ping round plus a traceroute)
  for 10 minutes, so its path at the time is on its path tab. This works with probes already deployed: they
  get the change through their config.
- **OAuth for the MCP server**, so claude.ai, the Claude apps and other clients that only connect through OAuth
  can use it with just the URL: they register themselves, you log in (local account, passkey or OIDC) and choose
  read or read-and-change on a consent page, and the client gets a token of yours that works only on `/mcp`,
  renews itself, and can be revoked under Settings → API tokens. On with MCP when `BASE_URL` is https;
  `MCP_OAUTH=false` turns it off. See [docs/mcp.md](docs/mcp.md).
- **Logo:** the eye of the graph, with smoke bands around the median line and the dot as the pupil. It is the
  favicon (also on status pages) and the sidebar mark, coloured by the theme, and heads the README. Files
  and colours in [docs/logo](docs/logo/README.md).

## 0.6.1 – 2026-12-20

### Changed
- The image and CI run on **Python 3.15** (was 3.13). Running from source still works on 3.12 and later.
- Dependencies: FastAPI 0.168 (with Starlette 1.x), uvicorn 0.58, psycopg 3.3, httpx 0.29, Authlib 1.9.12,
  python-multipart 0.0.34; Ruff 0.17 and pytest 9.2 for development. The sse-starlette pin is gone: it only
  held it back for the old FastAPI. FastAPI's new OpenTelemetry support stays inactive unless
  `OTEL_EXPORTER_OTLP_ENDPOINT` is set and the OpenTelemetry SDK is installed.

## 0.6.0 – 2026-12-20

### Added
- **MCP server** at `/mcp` (off unless `MCP_ENABLED=true`) for Claude and other AI assistants, authenticated
  with API tokens. Read tools: status, monitors, hosts, graph summaries over any range, events, MTR paths,
  maintenance and probes; write tools (write tokens): acknowledge, mute, plan maintenance, quick watch and
  create monitor. They use the same services as the web interface and API, and changes are audited. See
  docs/mcp.md. New dependency: `mcp` (the official SDK).
- **Hosts: several checks on one machine.** "Add host" makes a host with ping, TCP ports, an HTTPS check and
  the certificate in one go. Its checks measure the host's address (HTTP checks keep their own URL), and a new
  address moves them all. The monitor list shows each host's checks under it, with the worst state on the host
  row; the host page shows every check's graph and the recent events together. Each check keeps its own
  thresholds and alerts. Hosts can be muted at once, maintenance windows and status page rows can cover a
  whole host, existing monitors can be put on a host (bulk action or the monitor form), and deleting a host
  keeps its checks unless asked. In the API: `/api/v1/hosts`, `host_id` on monitors, maintenance `host_ids`
  and status page rows with `host_id`. Database migration 0009.
- **The JSON API covers what the web interface does**: acknowledge, pause and resume, bulk actions, new push
  URLs, MTR paths, recent events of all monitors, quick watches, share links, maintenance windows, status pages
  and incidents, and for admin tokens probes, channels, users and the audit log. Lists take `limit` and
  `offset` and return the total in `X-Total-Count`; the monitor list has the same filters as the web page
  (`tag`, `state`, `q`). See docs/api.md, whose endpoint list is now generated from the OpenAPI description.
- **Two-factor login** for local users, on the new **Account → Security** page: an authenticator app (with a QR
  code) and passkeys, which can also log in without a password. Ten one-time recovery codes come with the first
  one. `REQUIRE_TWO_FACTOR=true` makes it mandatory; admins can turn it off for a user who lost their phone.
- **Login rate limiting**: 5 failures per username or 20 per address within an hour lock logins for 1 minute,
  then 2, 4 … up to an hour. Lockouts are in the audit log.
- **Sessions**: "Log out everywhere else"; a password change or reset ends the other sessions; optional
  `SESSION_IDLE_MINUTES`.
- **Internal addresses**: link-local addresses (cloud metadata) are never reached by HTTP, TCP, TLS or DNS checks
  or webhooks; `BLOCK_PRIVATE_TARGETS=true` also refuses private and loopback addresses.
- README section for AI agents, pointing to AI-Setup.md; AI-Setup.md explains every new setting.
- **Admin scope for API tokens**, for channels, probes, users, status pages and the audit log. An admin token
  acts as admin only while the person who made it is an admin.

### Changed
- **Safer defaults** (from an outside security review): no more admin/admin, since an empty
  `DEFAULT_ADMIN_PASSWORD` means a random password printed once in the log; with an `https://` `BASE_URL` the
  web role refuses to start without `SECRET_KEY`, and `SECURE_COOKIES` defaults to on; requests over
  `MAX_BODY_MB` (10) get 413; the probe's buffer files are readable by its user only.
- TimescaleDB is pinned to `2.32.3-pg17` (what `latest-pg17` is today); Dependabot watches pip, Docker images and
  GitHub Actions.
- New dependencies: `webauthn` (passkeys) and `segno` (QR codes). Database migration 0008.
- **One set of rules for web and API** (`app/services/`). Through the API, creating and changing a monitor now
  saves its channels and returns a push monitor's URL, changing its target resets its state, and deleting it
  also removes its MTR hops, as the web form always did.
- API errors have one shape: `{"detail": "…", "errors": ["…"]}`, also for malformed requests and scope errors.
- The audit log records quick watches, new push URLs, and what changed in maintenance windows, channels and
  probes (never a channel's webhook secret).
- Renaming a probe to a name another probe has is refused; resetting the password of a single sign-on user
  says why it can't be done; a new user's email must contain @.

## 0.5.2 – 2026-12-19

### Added
- **Account page** (click your name in the sidebar): language, theme, email (local users) and password in one
  place. Language and theme are saved on the account, so they follow you to every browser; "The browser's
  language" leaves it to the browser as before. Database migration 0007 adds the two columns.

### Changed
- The sidebar footer is down to your name, Log out and the version; the theme and language links moved to the
  account page. The login page keeps its language links.

### Fixed
- An empty monitor list said "Nothing here yet." above the empty-state card, which said the same.

## 0.5.1 – 2026-12-19

### Changed
- **Settings in one place:** the sidebar's six admin links are replaced by one Settings link. Settings has a tab
  for each area: General (formerly System), Notification channels, Probes, Users, API tokens and Audit log.
  Page addresses are unchanged.

## 0.5.0 – 2026-12-19

### Fixed
- The version shown in the footer and reported by probes was still 0.3.0.

### Changed
- **New layout:** a sidebar with the pages grouped into Monitoring, Operations and Administration, which folds
  into a menu on narrow screens. Admin pages no longer hide behind Settings, which is now called System.
  Every page uses the same header, empty states point to the next step, and buttons the sidebar makes
  redundant are gone.
- **Light theme**, and a "System" choice that follows the device; pick it at the bottom of the sidebar.
  Public status pages follow the visitor's device.
- **The monitor page has tabs:** Overview (graph, last round, recent events), Events, Path & locations
  (MTR monitors and monitors measured from several places), Sharing and Settings. Tabs load without a full
  page reload, each has its own address (`?tab=events`), and each only queries what it shows.
  Delete and Plan maintenance moved to the Settings tab.
- Show-once secrets (API tokens, probe settings, push URLs, share links) get a Copy button.
- Wide tables scroll sideways on small screens instead of breaking the layout.

### Security
- Dependencies updated to fix all open advisories: **Authlib 1.9.1** (two critical JWS signature-verification
  bypasses, among others, affecting single sign-on), python-multipart 0.0.31 (denial of service and parameter
  smuggling in form parsing), dnspython 2.9.2 (excessive CPU and memory use), Jinja2 3.1.6 and pytest 9.0.3.
- Forms refuse cross-site submissions (checked with the browser's Sec-Fetch-Site and Origin headers),
  so another site can't make a logged-in user's browser change anything.

### Internal
- CSS is split into layers (tokens, base, layout, components, pages) with every colour a variable.
- One `static/app.js` drives page behaviour through `data-` attributes; templates have no inline scripts.
- Jinja component macros in `templates/_ui.html`. Static files are cache-busted by content hash.
- Monitor types are described once in `app/monitor_types.py`; the form, defaults and validation read from it,
  and each type's own settings live in `templates/monitor/types/<name>.html`.
- New [development guide](docs/development.md).
- Browser tests (Playwright, `tests/browser`) of the main flows run in CI; images are only published when they pass.

## 0.4.0

### Breaking
- **The `worker` service is replaced by `core` and `probe`** (`python -m app core` / `python -m app probe`).
  Both Compose files and `deploy/deploy.sh` are updated; a custom setup needs the same change.
- **0.4 starts from an empty database.** A database created by 0.3 or earlier is refused at startup with a clear message;
  there is no in-place upgrade. Monitors carry over with `scripts/export-0.3-monitors.sql` and Monitors → Import;
  see [docs/upgrading.md](docs/upgrading.md) for the switch with `deploy/`.
- Raw rounds are now kept for 30 days by default (`RAW_RETENTION_DAYS`, was `RETENTION_DAYS` = 180).
  Longer and older graph ranges come from rollups that are kept for 2 years. `RETENTION_DAYS` still works as the old name.

### Added
- **Tags.** Monitors get free-form tags (`core`, `customer:acme`, `pop:rvk`). The dashboard filters by tag, status
  (including muted and in maintenance) and text, and the filter lives in the URL so it can be bookmarked.
- **Bulk actions** on selected monitors: pause, resume, mute, add or remove a tag, delete.
- **Bulk import** from CSV (with or without a header) or a SmokePing `Targets` file, with a preview that shows what
  will be created, what already exists and which rows have errors. SmokePing sections become tags.
- **Notification channels:** email lists, generic webhooks (JSON, optionally signed with HMAC-SHA256), Slack and
  Microsoft Teams. A channel gets all monitors, monitors with certain tags, or monitors picked one by one, and has a
  test button.
- **Maintenance windows,** one-off or repeating daily or weekly at the same local time, for all monitors, tags or
  picked monitors. Rounds are still measured, but nothing is sent and uptime ignores them; graphs shade the periods.
  An alert that is still on when maintenance ends is sent then.
- **Mute** a monitor for 1 hour, 4 hours, until 08:00 or a week, and **acknowledge** an alert. A recovery is only
  announced if the alert was.
- Graphs show uptime for the range.
- **Share links:** a read-only link to one monitor's graph that works without logging in, for a fixed period
  (a quick watch's window, the last 24 hours or 7 days) or live, valid 1–90 days, with an optional note and the
  target hidden if wanted. Links can be revoked and show how often they were opened. A quick watch can put such a
  link in its summary email, to forward to the customer.
- **Status pages** in the style of Uptime Kuma: groups of rows, each a monitor or all monitors with a tag shown as
  one, with current state, uptime over 24 hours to 90 days, a bar per day, an optional latency line, incidents with
  updates and upcoming maintenance. Targets are never shown. Public or login-only, cached for 30 seconds,
  also as JSON, with status and uptime badges (SVG) for each row.
- **Remote probes:** add measuring locations in Settings → Probes (token shown once, status, version and monitor
  count), run the image there as `probe`, and pick per monitor where it is measured from. Each location keeps its own
  alert count; a monitor alerts when a set number of locations see a problem at once, and the alert names them.
  The graph switches between locations. Admins hear when a probe goes silent and when it is back.
- **Pull mode** for probes the server can reach but that can't reach the server (`PROBE_LISTEN`, `PROBE_PULL_SECRET`):
  the core process brings config and takes results, and rounds are only dropped once stored.
- Probes can keep unsent rounds on disk (`PROBE_BUFFER_FILE`), so a restart loses nothing.
- **New monitor types:** DNS (query time, record type, server, expected answer), TLS certificate (handshake time,
  alert N days before expiry), ping + traceroute (MTR, with loss and latency per hop shown under the graph), and push
  (heartbeat URL for jobs and devices, with optional status, message and time). HTTP checks can require a JSON field
  to have a value. Probe types are plugins (`probes.register`).
- **JSON API** at `/api/v1` (monitors, graphs, events, probes) with OpenAPI docs at `/api/v1/docs`, and **API tokens**
  (read or write) in Settings → API tokens.
- **Prometheus metrics** at `/metrics`.
- **Audit log** of changes made in the UI and through the API, in Settings → Audit log (`AUDIT_RETENTION_DAYS`).
- A load test (`scripts/loadtest.py`) runs in CI.
- Docs: remote probes, the API, backup and restore, upgrading.
- **Separate roles: web, core and probe**, all from one image.
  - Probes need no database: they fetch their monitors from web (ETag, so unchanged config costs a 304) and send
    results back in batches with a token. They keep measuring and buffer results while web is unreachable.
  - Alerts are evaluated as results arrive, in the same transaction that stores them. Rounds a probe sends twice
    are ignored, and late rounds are stored without moving the alert state.
  - Notifications go through an outbox table and are retried with backoff for about 8 hours.
  - Several core processes can run; one leads through a Postgres advisory lock and a standby takes over within seconds.
- Versioned schema migrations (`app/migrations/NNNN_name.sql`), applied at startup under a lock, one transaction each.
  A database from a newer version is refused instead of being silently used.
- TimescaleDB rollups at 5 minutes, 1 hour and 1 day. Graphs over 7 days, 30 days and a year read these instead of
  averaging raw rounds on every request, and a quick watch older than the raw retention still has its graph.
- Compression of raw rounds and rollups (`COMPRESS_AFTER_DAYS`, default 7), with `ROLLUP_RETENTION_DAYS` for the rollups.
- Every round records which probe took it and whether it passed the monitor's thresholds.
- The graph API reports uptime for the range.
- Database tests against a real TimescaleDB in CI.

### Changed
- The dashboard reads each monitor's latest result from the monitor itself instead of scanning measurements.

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
