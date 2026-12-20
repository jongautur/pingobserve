# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4, 0.5 and 0.6: built

See [CHANGELOG.md](CHANGELOG.md): 0.4 brought remote probes, new monitor types, status pages, the JSON
API and the audit log; 0.5 restructured the web interface (sidebar, themes, components, monitor tabs,
settings in one place, browser tests); 0.6 added hosts with several checks, login security (rate
limiting, two-factor login, passkeys, session controls), an API that covers everything the web interface
does, and an MCP server for AI assistants.

## Later

- **OAuth login for the MCP server**, so claude.ai, the Claude apps and other clients that only support
  OAuth can connect directly (today they need an API token in a header, or the `mcp-remote` bridge).
  Ping Observe acts as an OAuth authorization server for its own users: protected-resource and
  authorization-server metadata, dynamic client registration, authorization code with PKCE, and a consent
  page that lets the user grant read or write. Tokens are scoped and can be revoked like API tokens, and
  login still goes through local accounts or OIDC (so Sleik ID-style single sign-on keeps working).
- **SMS and phone** notifications (through a provider's HTTP API, as a channel kind).
- **Import from NetBox** (devices and IPs by tag or site).
- **MTR history:** spot a route change, and record a traceroute automatically when a ping monitor alerts.
- **Custom domains** for status pages (today they live at `/status/<slug>`; a reverse proxy can map a domain to it).
- **Escalation:** notify a second channel when an alert stays unacknowledged for N minutes.
- **Probe plugins from outside the codebase** (entry points), e.g. SNMP interface errors or SIP OPTIONS.
- **Per-customer access:** users who only see monitors with certain tags.
