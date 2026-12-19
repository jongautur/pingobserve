# Roadmap

Plans that aren't built yet. Shipped changes go in [CHANGELOG.md](CHANGELOG.md).

## 0.4.0: built

Everything planned for 0.4 is in [CHANGELOG.md](CHANGELOG.md): tags and bulk import, notification
channels, maintenance windows, mute and acknowledge, share links, status pages, remote probes (push
and pull) with multi-location alerting, DNS, TLS, MTR and push monitors, the JSON API with tokens,
Prometheus metrics and the audit log. What is left before release is testing on real installs.

## 0.5.0: planned

- **A UI that scales:** sidebar navigation grouped by task, a Jinja component library (page header,
  card, secret box, tabs, form fields), CSS in layers with light and dark themes, one static `app.js`
  driven by `data-` attributes instead of inline scripts, and protection against cross-site form posts.
- **Monitor page in tabs:** Overview, Events, Path & locations, Sharing and Settings, each loaded on demand.
- **Monitor types defined in one place:** a new type is one probe plugin plus one form partial.
- **Multiple probes per host:** watch one host with several checks (e.g. ping, TCP 443 and HTTPS) as
  one entry, shown together on its page and in the list, with each check alerting on its own.
- **Browser tests** of the main flows in CI.

## Later

- **SMS and phone** notifications (through a provider's HTTP API, as a channel kind).
- **Import from NetBox** (devices and IPs by tag or site).
- **MTR history:** spot a route change, and record a traceroute automatically when a ping monitor alerts.
- **Custom domains** for status pages (today they live at `/status/<slug>`; a reverse proxy can map a domain to it).
- **Escalation:** notify a second channel when an alert stays unacknowledged for N minutes.
- **Security hardening:** login rate limiting, two-factor login for local users.
- **Probe plugins from outside the codebase** (entry points), e.g. SNMP interface errors or SIP OPTIONS.
- **Per-customer access:** users who only see monitors with certain tags.
