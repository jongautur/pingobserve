# AI-Setup.md — setting up Ping Observe

This file helps an AI assistant guide a user through setting up **Ping Observe** (SmokePing-style latency / packet-loss / availability monitoring with a web UI).

Ping Observe is configured entirely through environment variables in `.env` — there are no config files to edit and no restarts when you change monitors in the UI. The recommended setup is Docker Compose, which bundles PostgreSQL + TimescaleDB, the app (web / core / probe roles), and a mailpit test inbox.

---

## 0. Before you start

You need:

- **Docker** with the **Compose plugin** (`docker compose` available).
- About **2–4 GB of RAM** and a few GB of disk for the database volume (TimescaleDB keeps raw data and rollups).
- A machine that can run `fping`/`mtr` — the built-in probe needs `CAP_NET_RAW` (Docker Compose adds this automatically via `cap_add`).

The quickest path is:

```bash
git clone https://github.com/jongautur/pingobserve.git
cd pingobserve
cp .env.example .env
# edit .env (see section 1)
docker compose up -d --build
```

UI: http://localhost:8000  
Log in: `admin` / `admin` (you'll be forced to set a new password on first login).  
Test inbox: http://localhost:8025 (catches all outgoing email while you're testing).

---

## 1. Configuring `.env` — choose values for your needs

Copy `.env.example` to `.env` and set at minimum:

| Variable | What it is | What to set |
|---|---|---|
| `SECRET_KEY` | Session signing key. **Required.** With an `https://` `BASE_URL` the web role refuses to start without it. | `python3 -c "import secrets; print(secrets.token_urlsafe(48))"` |
| `POSTGRES_PASSWORD` | Database password. | Any strong password; the compose file uses it for the `db` service. |
| `BASE_URL` | Public URL users reach (used for OIDC redirect + email links). | `http://localhost:8000` for local testing; `https://monitoring.example.com` for production. |
| `SECURE_COOKIES` | Session cookie sent over HTTPS only. Defaults to on when `BASE_URL` is `https://`. | Leave unset; set `false` only to test an `https` `BASE_URL` over plain HTTP. |
| `APP_TIMEZONE` | Time zone for display, schedules, emails. | e.g. `Atlantic/Reykjavik`, `Europe/Oslo`, `America/New_York`, or `UTC`. |
| `DEFAULT_LANGUAGE` | `en` or `is`. | Your preferred UI language. |
| `DEFAULT_ADMIN_PASSWORD` | Password of the first admin, created when there are no users. Must be changed at first login. | Leave **empty** in production: a random password is printed once in the web log (`docker compose logs web \| grep "with the password"`). The local example uses `admin`. |

Optional security settings (all off by default):

| Variable | What it is | When to set it |
|---|---|---|
| `REQUIRE_TWO_FACTOR` | Every local user must add an authenticator app or a passkey (Account → Security) before using the app. SSO users are not affected; their provider handles it. | `true` on any instance reachable from the internet with local accounts. |
| `SESSION_IDLE_MINUTES` | Log out after this many minutes without activity. `0` keeps only the 12-hour session limit. | e.g. `30` on shared or wall-mounted screens' admin machines. |
| `BLOCK_PRIVATE_TARGETS` | Also refuse private and loopback addresses for HTTP, TCP, TLS and DNS checks and webhooks. Link-local (`169.254.0.0/16`, cloud metadata) is always refused. Ping and MTR are never limited. | `true` only on shared or public installs where users shouldn't reach the internal network. **Leave off** to monitor internal routers and servers over TCP/HTTP. |
| `MAX_BODY_MB` | Largest request accepted (default 10). | Rarely; the CSV import has its own 2 MB limit. |
| `MCP_ENABLED` | Turns on the MCP server at `${BASE_URL}/mcp`, so AI assistants can query (and with write access change) monitoring. Clients such as Claude Code connect with an API token; claude.ai and the Claude apps connect through OAuth (below). See [docs/mcp.md](docs/mcp.md). | `true` only if the user wants to connect Claude or another MCP client. Suggest **read** access first. |
| `MCP_OAUTH` | With MCP on, lets clients that only support OAuth (claude.ai, the Claude apps) connect with just the URL: the user logs in and approves read or read-and-change. Default on; needs an `https://` `BASE_URL`. | Leave on. Set `false` to allow API tokens only. |

Logins are always rate limited: after 5 failed attempts for a username (or 20 from one address) within an hour, logins are refused for 1 minute, then 2, 4, 8 … up to an hour.

### Choosing a setup profile

Pick the profile that matches the user's situation and adjust `.env` accordingly.

#### A. Local / home lab (trying it out)
Minimal config — everything on one machine, mailpit catches email.

```bash
SECRET_KEY=<random>
POSTGRES_PASSWORD=pingobserve
BASE_URL=http://localhost:8000
SECURE_COOKIES=false
APP_TIMEZONE=UTC
DEFAULT_LANGUAGE=en
# Leave SMTP_* commented → mailpit on http://localhost:8025
```

#### B. Small production instance (self-hosted, single location)
Real email, HTTPS behind a reverse proxy, longer retention.

```bash
SECRET_KEY=<long random>
POSTGRES_PASSWORD=<strong password>
BASE_URL=https://monitoring.example.com
SECURE_COOKIES=true
APP_TIMEZONE=Europe/Oslo
DEFAULT_LANGUAGE=en
RAW_RETENTION_DAYS=30
ROLLUP_RETENTION_DAYS=730
COMPRESS_AFTER_DAYS=7
SMTP_HOST=smtp.example.com
SMTP_PORT=587
SMTP_STARTTLS=true
SMTP_USER=...
SMTP_PASSWORD=...
SMTP_FROM=monitoring@example.com
# Remove the mailpit service from docker-compose.yml when using real SMTP.
```

#### C. Multi-location monitoring (remote probes)
Measure from several networks and alert only when two or more locations agree. Use this when the thing you monitor is reachable differently from different places (e.g. "is the site down for everyone or just us?").

1. Keep the main server as in profile B.
2. On each remote probe host, run the same image but only the probe role:
   ```bash
   docker compose run --rm probe   # or a separate compose with just the probe service
   ```
   Set on the probe host:
   ```bash
   PROBE_SERVER_URL=https://monitoring.example.com
   PROBE_TOKEN=<token shown when you add the probe in Settings → Probes>
   PROBE_BUFFER_FILE=/data/buffer.jsonl   # keeps unsent rounds across probe restarts
   ```
3. In the UI, add each remote probe under **Settings → Probes**, then pick per-monitor which probes measure it.

> If a remote probe is behind NAT and can't make outbound HTTPS to your server, use **pull mode**: set `PROBE_LISTEN=0.0.0.0:8100` and `PROBE_PULL_SECRET=<secret>` on the probe, and the server's `core` process will call the probe instead. See `docs/remote-probes.md`.

#### D. Single sign-on (OIDC) — Keycloak, Entra ID, Authentik, Google
Skip this for a first local test; add it when you want SSO.

Register `${BASE_URL}/auth/oidc/callback` as the redirect URI at your identity provider, then:

```bash
OIDC_ISSUER=https://login.microsoftonline.com/<tenant-id>/v2.0   # example: Entra ID
OIDC_CLIENT_ID=<client id>
OIDC_CLIENT_SECRET=<client secret>
OIDC_DISPLAY_NAME=Microsoft
OIDC_ALLOWED_GROUPS=<comma-separated group IDs>   # strongly recommended for Entra ID
OIDC_ADMIN_GROUP=<group object ID that should be admins>
# LOCAL_LOGIN_ENABLED=false   # uncomment only after you've verified SSO works
```

**Important:** Without `OIDC_ALLOWED_GROUPS`, anyone your IdP lets through can log in. For Entra ID that can mean the whole tenant. Set `LOCAL_LOGIN_ENABLED=false` once SSO is confirmed working.

---

## 2. First login

1. Open http://localhost:8000 (or your `BASE_URL`).
2. Log in as `admin` with `DEFAULT_ADMIN_PASSWORD` (`admin` in the local example), or, if it was left empty, the random password printed in the web log: `docker compose logs web | grep "with the password"`.
3. You will be asked to set a new password immediately. Do this before anything else.
4. Optional but recommended: **Account → Security** to add an authenticator app or a passkey, and save the recovery codes.
5. Add your first monitor: **Monitors → New** → enter a host, IP, `host:port` (TCP), or `https://` URL.
6. Results appear within about a minute; the graph page shows median latency, RTT spread bands, and packet loss.

---

## 3. Access points

| Service | URL | Purpose |
|---|---|---|
| Web UI / API | `http://localhost:8000` | Dashboards, monitors, alerts, settings. |
| Test inbox (mailpit) | `http://localhost:8025` | Catches all email while `SMTP_*` is unset. Remove the `mailpit` service from `docker-compose.yml` when you configure real SMTP. |
| Probe API | `/api/probe/v1/...` | Used by probes, not by browsers. |
| JSON API | `/api/v1/...` | Tokens, OpenAPI docs, metrics. |

---

## 4. Production hardening checklist

From `SECURITY.md` and `README.md`:

- [ ] Set a long random `SECRET_KEY` and a strong `POSTGRES_PASSWORD`.
- [ ] Leave `DEFAULT_ADMIN_PASSWORD` empty (a random one is logged once) or set a strong one; it must be changed at first login.
- [ ] Set `REQUIRE_TWO_FACTOR=true` if local accounts can log in from the internet.
- [ ] Serve over HTTPS behind a reverse proxy (nginx, Caddy, Traefik) and set `SECURE_COOKIES=true` + `BASE_URL=https://…`.
- [ ] Configure real `SMTP_*` settings and remove the `mailpit` service from `docker-compose.yml`.
- [ ] With OIDC, set `OIDC_ALLOWED_GROUPS`, then consider `LOCAL_LOGIN_ENABLED=false`.
- [ ] Don't publish the database port (`5432`); the default compose file doesn't.
- [ ] With `MCP_ENABLED`, make sure the reverse proxy passes `/.well-known/oauth-*`, `/register`, `/authorize`, `/token` and `/revoke` to the app (or set `MCP_OAUTH=false`).
- [ ] Only give accounts to people you trust — a logged-in user can make the server open TCP/HTTP connections to internal addresses. On shared or public installs set `BLOCK_PRIVATE_TARGETS=true`.

---

## 5. Running without Docker

Docker is the intended path, but the app is a plain Python FastAPI service (`python -m app web|core|probe`). You can run it bare-metal if you:

- Provide PostgreSQL **with the TimescaleDB extension** (required by `web` and `core`).
- Install `fping` and `mtr-tiny`/`mtr-packet` and set `cap_net_raw` on them (`setcap cap_net_raw+ep /usr/bin/fping`).
- Install Python deps: `pip install -r requirements.txt`.
- Set `DATABASE_URL`, `SECRET_KEY`, etc. in `.env` and start the roles you need:
  ```bash
  python -m app web      # UI + API
  python -m app core     # notifications, housekeeping
  python -m app probe    # measurements (no database needed)
  ```
- Handle process supervision/restarting yourself (systemd, supervisor, etc.).

See `docs/development.md` for more on running tests and the web interface.

---

## 6. Upgrading

Ping Observe is pre-1.0, so read the upgrade notes before pulling a new version:

```bash
git pull
docker compose up -d --build
```

Schema migrations run automatically at startup behind an advisory lock, so multiple web processes can start safely. Full notes: `docs/upgrading.md` (including the 0.3 → 0.4 cut-over).

---

## 7. Troubleshooting / common questions

| Problem | Likely cause / fix |
|---|---|
| `SECRET_KEY` warning in logs, or "SECRET_KEY is not set" and web exits | `SECRET_KEY` is unset or still the default; with an `https://` `BASE_URL` the web role won't start. Generate a real one and restart. |
| Don't know the admin password | `DEFAULT_ADMIN_PASSWORD` was empty: `docker compose logs web \| grep "with the password"`. |
| "Too many failed attempts" | Login rate limiting; wait the minutes shown. An admin can't lift it early, by design. |
| Lost phone / passkey | Log in with a recovery code, or ask an admin: **Settings → Users → Turn off 2FA**. |
| MCP client gets 404 / 401 | 404: `MCP_ENABLED` isn't `true` (restart after changing it). 401: the `Authorization: Bearer <token>` header is missing, or the token was revoked or has expired. |
| claude.ai: "Dynamic Client Registration rejected (HTTP 404)" | OAuth is off: `MCP_OAUTH=false`, `BASE_URL` isn't `https://`, or the reverse proxy doesn't pass `/register` and the other OAuth paths. Claude Code and other clients can still use an API token in the `Authorization` header. |
| claude.ai: "This approval link has expired" | More than 10 minutes passed on the consent page. Connect again from the client. |
| Passkeys don't work | `BASE_URL` must be the exact address in the browser (host name, not an IP address), over HTTPS (or `localhost`). |
| Monitor refused with "link-local" or "internal address" | The target is cloud metadata/link-local (always refused) or private with `BLOCK_PRIVATE_TARGETS=true`. |
| Probe shows "Can't reach the server" | `PROBE_SERVER_URL` wrong, or the probe can't resolve/reach the web container. Check `docker compose logs probe`. |
| No email arriving | SMTP not configured → mailpit catches it at http://localhost:8025. For real SMTP, set `SMTP_*` and restart `web`/`core`. |
| Graphs empty after adding a monitor | Wait ~60 seconds for the first round. Check `docker compose logs probe` for fping errors (needs `CAP_NET_RAW`). |
| OIDC login lets everyone in | Set `OIDC_ALLOWED_GROUPS` to restrict by group. |
| "You can't remove your own admin rights" | You're trying to demote/disable/delete your own account; use another admin account. |

Logs are the best first place to look:

```bash
docker compose logs -f web core probe
```

---

## 8. Where to get help

- Bugs and ideas: https://github.com/jongautur/pingobserve/issues
- Security issues: use GitHub's private vulnerability reporting (see `SECURITY.md`) — do **not** open a public issue.
- Docs in this repo: `docs/remote-probes.md`, `docs/api.md`, `docs/backup-restore.md`, `docs/upgrading.md`, `docs/development.md`.
- Roadmap: `ROADMAP.md`.

Ping Observe is licensed under AGPL-3.0-or-later. If you run a **modified** version as a service for others, you must make your modified source available — see `LICENSE` and the `SOURCE_URL` setting.
