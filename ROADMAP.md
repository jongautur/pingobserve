# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4.0: built

Everything planned for 0.4 is in [CHANGELOG.md](CHANGELOG.md): tags and bulk import, notification
channels, maintenance windows, mute and acknowledge, share links, status pages, remote probes (push
and pull) with multi-location alerting, DNS, TLS, MTR and push monitors, the JSON API with tokens,
Prometheus metrics and the audit log. What is left before release is testing on real installs.

## Later

- **SMS and phone** notifications (through a provider's HTTP API, as a channel kind).
- **Import from NetBox** (devices and IPs by tag or site).
- **MTR history:** spot a route change, and record a traceroute automatically when a ping monitor alerts.
- **Custom domains** for status pages (today they live at `/status/<slug>`; a reverse proxy can map a domain to it).
- **Escalation:** notify a second channel when an alert stays unacknowledged for N minutes.
- **Security hardening:** CSRF tokens on forms, login rate limiting, two-factor login for local users.
- **Probe plugins from outside the codebase** (entry points), e.g. SNMP interface errors or SIP OPTIONS.
- **Per-customer access:** users who only see monitors with certain tags.
