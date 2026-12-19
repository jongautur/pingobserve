# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4.0

The goal is to make Ping Observe usable for an ISP with hundreds of targets:
organize them, alert the people who need to know (and stay quiet during planned work),
share results with people who have no account, and measure from more than one place.

### 1. Tags and bulk import

- Monitors get free-form **tags** (`core`, `upstream`, `customer:acme`, `pop:rvk`).
- Dashboard: filter by tag, by state (OK / alert / paused) and by text; the filter is kept in the URL so it can be bookmarked.
- **Bulk import:** paste or upload CSV (`name,target,tags,interval,...`) with a preview that shows
  what will be created, which rows have errors, and which targets already exist.
  The target column uses the same auto-detection as Quick watch (`host`, `host:port`, `http(s)://`).
- Import from an existing SmokePing `Targets` file, so existing targets can be moved over.
- Bulk actions on a selection or a tag: pause/resume, change alert settings, delete.

### 2. More alert channels

- A `notifier` layer next to `mailer.py`; alert, recovery and summary messages are built once and sent to every channel.
- Channels: **email** (as now), **generic webhook** (JSON POST, optional HMAC signature header),
  **Slack** and **Microsoft Teams** (incoming webhooks).
- Channels are defined once on the settings page and picked per monitor or per tag.
- A "Send test" button for each channel.

### 3. Maintenance windows and silencing

- A **maintenance window** (start, end, reason) applies to chosen monitors or tags:
  measurements still run and are graphed, but no alerts go out.
- Windows can be one-off or recurring (e.g. "every Tuesday 02:00–04:00").
- Quick **mute** from the monitor page (1h / 4h / until tomorrow / until unmuted).
- **Acknowledge** an alert: it stays visible but stops counting as an unhandled alert on the dashboard.
- Maintenance periods are shaded on the graphs and shown in the event list.

### 4. Read-only share links

- A signed link with an expiry (`itsdangerous`, which is already a dependency) that shows one monitor's graph without logging in.
- For a Quick watch it shows exactly the watch window, so it can be sent to a customer after "it drops in the evenings".
- The summary email can include the share link as well as the normal (login) link, if enabled for that watch.
- Links can be revoked; the monitor page lists the active ones.

### 5. Status pages

A public status page in the style of Uptime Kuma, built on the data we already collect.

- One or more status pages, each with its own URL slug (`/status/<slug>`), title, optional logo and description.
- A page holds **groups** (e.g. "Core network", "Email", "Web") made of monitors, or of whole tags.
- For each entry: current state, **uptime** for 24h / 7d / 30d / 90d, a bar of daily states,
  and optionally a small latency sparkline.
- Public names can differ from internal ones, and targets/IPs are never shown.
- **Incidents / announcements:** a message with severity, shown at the top of the page, with updates and a resolved time.
  Planned maintenance windows (item 3) can be shown as scheduled maintenance.
- Pages are public, or private behind the normal login.
- Uptime definition: the share of rounds that weren't *bad* (same rule as alerting), with maintenance excluded.
- Pages are cached for a short time so a public page can't overload the database.
- Also available as JSON (`/status/<slug>.json`) and as a small badge image per entry.

### 6. Remote probes (multi-site)

Measure the same target from several locations, like SmokePing's master/slave setup.

- A lightweight **probe agent** (same image, `MODE=probe`) runs in another POP and connects to the central server over HTTPS.
- Agents are registered in the UI and authenticate with a per-agent token; they fetch their monitor list
  and send results back in batches, with a local buffer when the connection drops.
- Monitors choose which probe locations run them (default: the local worker).
- Measurements get a `probe` column; graphs can show one location or overlay several,
  and alerts can require "bad from N locations" to rule out a problem near one probe.
- The UI shows each agent's state (last seen, version, monitor count) and alerts if an agent goes silent.

### Smaller items

- **Prometheus** `/metrics` endpoint (latest loss, median, state per monitor) for existing Grafana setups.
- **API tokens** and a documented JSON API for scripting (create/pause monitors, read series).
- Audit log of who changed which monitor and setting.

### Suggested order

1. Tags and bulk import. Most of the other items build on tags.
2. Alert channels, then maintenance windows and acknowledge.
3. Share links, then status pages, which reuse the public-access and uptime code.
4. Remote probes, the biggest change (a data model change and a new protocol), last so the rest can be released for testing first.
5. The smaller items wherever they fit.

If 0.4 is taking too long, items 1–5 can be released as 0.4.0 and remote probes as 0.5.0.

### Open questions

- Status pages: is a custom domain per page needed (via the reverse proxy), or is `/status/<slug>` enough?
- Uptime: should one round with partial loss count as down, or only rounds that pass the alert threshold?
- Remote probes: does an agent ever need to work without a direct HTTPS connection to the server?
