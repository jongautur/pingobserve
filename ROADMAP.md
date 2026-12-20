# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4 to 0.7: built

See [CHANGELOG.md](CHANGELOG.md): 0.4 brought remote probes, new monitor types, status pages, the JSON
API and the audit log; 0.5 restructured the web interface (sidebar, themes, components, monitor tabs,
settings in one place, browser tests); 0.6 added hosts with several checks, login security (rate
limiting, two-factor login, passkeys, session controls), an API that covers everything the web interface
does, and an MCP server for AI assistants; 0.7 added escalation, route changes and a traceroute after an
alert, and OAuth so claude.ai and the Claude apps can connect to the MCP server.

## 0.8: planned

### More ways to be notified

Today a channel is an email list, a JSON webhook, Slack or Microsoft Teams. (Mattermost and Rocket.Chat
take Slack's format, and Discord does at its webhook URL plus `/slack`, so those may already work through
the Slack type.) 0.8 adds channel types for phone push, chat, SMS and on-call tools. Each new type plugs
into what channels already have: routing by tag, retries, escalation, mute and maintenance.

Groundwork that the new types need:

- **Secret fields.** Tokens and keys in a channel's settings are stored, but never shown again in the web
  interface or the API (today only the webhook signing secret is handled like this).
- **A short message format** for SMS and push ("DOWN core-router: 100% loss"), next to the full text used
  by email and chat.
- **Priority per event.** An alert, an escalation and a recovery can be sent at different priorities, e.g.
  Pushover's emergency priority only for an escalation.
- **Alert keys.** Each alert gets a stable key, so a recovery closes the matching incident in an on-call
  tool.

New channel types:

| Type | Settings | Why |
|---|---|---|
| **ntfy** | Server URL (self-hosted or ntfy.sh), topic, optional token | Phone push in one HTTP request, self-hostable |
| **Pushover** | User key, app token | Emergency priority repeats until acknowledged on the phone: a good escalation target |
| **Telegram** | Bot token, chat ID | Widely used, free |
| **SMS (Twilio)** | Account SID, auth token, from and to numbers | Text messages; the same account can make voice calls later |
| **PagerDuty** | Events v2 routing key | Opens an incident on alert and resolves it on recovery; PagerDuty's own schedules take over |

Later, as people ask for them: native Discord, Google Chat, Matrix, Gotify, Opsgenie (Jira Service
Management), voice calls, and SMS through any provider with an HTTP API (a URL template), for local
carriers. A generic Apprise URL type was considered and left out: plainer messages, secrets inside the URL,
and a large dependency.

Self-hosted ntfy or Gotify on an internal address is refused when `BLOCK_PRIVATE_TARGETS` is on, like
webhooks are; that will be documented.

### Smarter alerts

- **Alert dependencies.** A monitor or host can sit behind another one, e.g. customer links behind an
  upstream router. While the parent is in alert, its children's alerts are held back and shown as
  "unreachable because of <parent>", so one outage sends one alert instead of fifty. Children that are
  still down when the parent recovers alert then. Set on the monitor and host forms, in the API and in the
  CSV import.
- **Flap detection.** A monitor that changes between OK and alert too often within a window (e.g. 5 times
  in an hour) sends one "flapping" alert and then holds its alerts and recoveries until it has been steady
  for a while. Shown as a "flapping" state and event.
- **Latency compared with normal.** Besides a fixed millisecond threshold, a monitor can alert when its
  median is well above its own usual level for that hour of the week (learned from the hourly rollups,
  e.g. "more than 3× the usual and at least 20 ms more"). Catches a 4 ms link going to 40 ms without a
  hand-tuned threshold per monitor. Needs a couple of weeks of history before it is used.
- **Scheduled reports.** A weekly or monthly email per tag, host or status page: uptime, loss and latency
  per monitor against the previous period, the worst monitors and the incidents, with a CSV attached.
  For SLA reporting to customers or management.

### Integrations and extending

- **Import from NetBox.** Create and update monitors from NetBox devices and IP addresses, chosen by tag,
  site or role. It runs on demand or on a schedule; monitors keep a link to their NetBox object, so later
  runs update them instead of duplicating them, and objects removed from NetBox are reported, not deleted.
- **Custom domains for status pages.** A status page can have its own domain (e.g. `status.example.com`)
  answered on that host name instead of `/status/<slug>`. TLS stays with the reverse proxy; the docs show
  the proxy setup.
- **A slim probe that is easy to install.** Today a remote probe runs the full server image. The probe
  side moves into its own subpackage with its own short list of dependencies (a test keeps it from
  importing server code), and is shipped as a small `pingobserve-probe` image and as a package for
  machines without Docker. It is released with the server under the same version number; the probe API is
  versioned, so a probe one minor version behind keeps working.
  - **One command to install.** Settings → Probes → Add probe shows a command to paste on the new
    machine: `curl -fsSL https://<server>/probe/install.sh | sudo sh -s -- --join <code>`. The script and
    the probe come from your own server, so they match its version and also work on a network without
    internet access. It installs fping and mtr from the distribution (Debian, Ubuntu, RHEL family), puts
    the probe in `/opt/pingobserve-probe` with its own Python (so older distributions with Python below
    3.12 work), and sets up a system user, the ping capabilities and a systemd service.
  - **Joining without passwords.** The code is valid once, for an hour, and is exchanged for the probe's
    own token, so no admin password or long-lived token is typed on the probe. The other way round works
    too: `pingobserve-probe join https://<server>` prints a short code, and an admin approves it in the
    web interface.
  - `.deb` and `.rpm` files attached to each GitHub release; an apt repository later, if people ask for
    one (it needs a signing key and hosting).
  - Done before probe plugins, which have to be installed on every probe.
- **Probe plugins from outside the codebase.** Monitor types installed as separate Python packages and
  found through entry points, with the same interface as the built-in types: settings for the monitor
  form, a measurement for the probe, and results on the normal graphs. Examples: SNMP interface errors,
  SIP OPTIONS. A plugin must be installed on each probe that measures with it.

## Later

- **Per-customer access:** users who only see monitors with certain tags.
