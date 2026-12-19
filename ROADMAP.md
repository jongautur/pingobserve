# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4 and 0.5: built

See [CHANGELOG.md](CHANGELOG.md): 0.4 brought remote probes, new monitor types, status pages, the JSON
API and the audit log; 0.5 restructured the web interface (sidebar, themes, components, monitor tabs,
settings in one place, browser tests).

## 0.6.0: planned

- **Multiple probes per host** (done on the 0.6 branch): watch one host with several checks (e.g. ping,
  TCP 443 and HTTPS) as one entry, shown together on its page and in the list, with each check alerting on
  its own.
- **Security hardening** (done on the 0.6 branch): login rate limiting, two-factor login (authenticator app
  and passkeys) for local users, session controls, and limits on which internal addresses checks may reach.
- **API first** (done on the 0.6 branch): everything the web interface can do, the JSON API can do too, and new features start
  with their API. Today the API covers monitors only; it gains hosts, maintenance, acknowledge and mute,
  notification channels, status pages and incidents, share links, probes and events, with the OpenAPI
  description as the contract. The web interface moves towards using the same service layer, so the two
  can't drift apart.
- **MCP server** (done on the 0.6 branch): a Model Context Protocol endpoint on top of the API, so AI assistants can work with
  Ping Observe using an API token's permissions: "what is down right now", "why was the Reykjavík link
  slow last night" (graph data, events, MTR paths), acknowledge an alert, plan maintenance, start a
  quick watch. Read-only tokens give read-only tools.

## Later
## Later

- **SMS and phone** notifications (through a provider's HTTP API, as a channel kind).
- **Import from NetBox** (devices and IPs by tag or site).
- **MTR history:** spot a route change, and record a traceroute automatically when a ping monitor alerts.
- **Custom domains** for status pages (today they live at `/status/<slug>`; a reverse proxy can map a domain to it).
- **Escalation:** notify a second channel when an alert stays unacknowledged for N minutes.
- **Probe plugins from outside the codebase** (entry points), e.g. SNMP interface errors or SIP OPTIONS.
- **Per-customer access:** users who only see monitors with certain tags.
