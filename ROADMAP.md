# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4, 0.5 and 0.6: built

See [CHANGELOG.md](CHANGELOG.md): 0.4 brought remote probes, new monitor types, status pages, the JSON
API and the audit log; 0.5 restructured the web interface (sidebar, themes, components, monitor tabs,
settings in one place, browser tests); 0.6 added hosts with several checks, login security (rate
limiting, two-factor login, passkeys, session controls), an API that covers everything the web interface
does, and an MCP server for AI assistants.

## 0.7: built, not yet released

Escalation, route changes and a traceroute after an alert (MTR history), and OAuth login for the MCP server
so claude.ai and the Claude apps can connect. See the Unreleased section of [CHANGELOG.md](CHANGELOG.md).

## Later

- **SMS and phone** notifications (through a provider's HTTP API, as a channel kind).
- **Import from NetBox** (devices and IPs by tag or site).
- **Custom domains** for status pages (today they live at `/status/<slug>`; a reverse proxy can map a domain to it).
- **Probe plugins from outside the codebase** (entry points), e.g. SNMP interface errors or SIP OPTIONS.
- **Per-customer access:** users who only see monitors with certain tags.
