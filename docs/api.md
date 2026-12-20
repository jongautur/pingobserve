# JSON API and metrics

## Tokens

Admins make API tokens in **Settings → API tokens**. A token is shown once. Scopes:

- **read**: list and read everything below except the admin areas, and scrape `/metrics`.
- **write**: also change monitors, maintenance, incidents and share links, and start quick watches.
- **admin**: also status pages, probes, channels, users and the audit log. An admin token acts as
  admin only while the person who made it is an admin; otherwise it can write.

Tokens named `MCP: <client>` belong to assistants a user connected through OAuth ([mcp.md](mcp.md)); they
work only on `/mcp`, not here, and can be revoked like the others.

Send it as `Authorization: Bearer pa_…`. Changes made with a token show in the audit log as
`<user> (token <name>)`.

## API

The API lives at `/api/v1`. Its OpenAPI description is at `/api/v1/openapi.json`, and you can try it
in the browser at `/api/v1/docs`. It is built on the same functions as the web interface, so it can
do what the pages can and checks input the same way.

- **Lists** take `limit` (default 200, at most 1000) and `offset`, and give the total number of
  matching items in the `X-Total-Count` header.
- **Changes** with `PATCH` change only the fields given.
- **Secrets** (push URLs, share links, probe tokens, temporary passwords) are in the response that
  makes them, once. Channel signing secrets are never returned.
- **Refusals** have the status that fits (`401` no token, `403` scope, `404` unknown, `422` invalid
  input) and the body `{"detail": "…", "errors": ["…", …]}`, one readable message per problem.

<!-- endpoints:start -->

### Monitors

Monitors, their measurements, events and MTR paths; quick watches.

| | | scope |
|---|---|---|
| `GET /monitors` | List monitors | read |
| `POST /monitors` | Create a monitor | write |
| `GET /monitors/{mid}` | Get a monitor | read |
| `PATCH /monitors/{mid}` | Change a monitor | write |
| `DELETE /monitors/{mid}` | Delete a monitor and its data | write |
| `POST /monitors/{mid}/pause` | Pause a monitor | write |
| `POST /monitors/{mid}/resume` | Resume a paused monitor | write |
| `POST /monitors/{mid}/mute` | Mute notifications for a while (0 = unmute) | write |
| `POST /monitors/{mid}/ack` | Acknowledge the current alert | write |
| `POST /monitors/{mid}/push-url` | Make a new push URL | write |
| `POST /monitors/bulk` | Apply one action to several monitors | write |
| `GET /monitors/{mid}/series` | Measurements for a graph | read |
| `GET /monitors/{mid}/events` | Alerts, recoveries and summaries of one monitor | read |
| `GET /monitors/{mid}/path` | MTR path (hops) of one round | read |
| `GET /events` | Recent events of all monitors | read |
| `POST /quick-watch` | Watch a target for a while and email a summary | write |

### Hosts

Machines or devices with several checks; each check is a monitor.

| | | scope |
|---|---|---|
| `GET /hosts` | List hosts | read |
| `POST /hosts` | Create a host, with its checks | write |
| `GET /hosts/{hid}` | Get a host and its checks | read |
| `PATCH /hosts/{hid}` | Change a host | write |
| `DELETE /hosts/{hid}` | Delete a host | write |
| `POST /hosts/{hid}/checks` | Add a check to a host | write |
| `POST /hosts/{hid}/mute` | Mute every check of a host (0 = unmute) | write |

### Maintenance

Planned work: no alerts, uptime not counted.

| | | scope |
|---|---|---|
| `GET /maintenance` | List maintenance windows | read |
| `POST /maintenance` | Plan maintenance | write |
| `GET /maintenance/{wid}` | Get a maintenance window | read |
| `PATCH /maintenance/{wid}` | Change a maintenance window | write |
| `POST /maintenance/{wid}/end` | End maintenance now | write |
| `DELETE /maintenance/{wid}` | Delete a maintenance window | write |

### Status pages

Public status pages and their incidents.

| | | scope |
|---|---|---|
| `GET /status-pages` | List status pages | read |
| `POST /status-pages` | Create a status page (admin) | admin |
| `GET /status-pages/{pid}` | Get a status page and its rows | read |
| `PATCH /status-pages/{pid}` | Change a status page (admin) | admin |
| `DELETE /status-pages/{pid}` | Delete a status page (admin) | admin |
| `GET /status-pages/{pid}/incidents` | Incidents, newest first | read |
| `POST /status-pages/{pid}/incidents` | Post an incident | write |
| `POST /status-pages/{pid}/incidents/{iid}/updates` | Post an incident update | write |

### Share links

Read-only links to one monitor's graph.

| | | scope |
|---|---|---|
| `GET /monitors/{mid}/share-links` | Share links that still work | read |
| `POST /monitors/{mid}/share-links` | Make a share link | write |
| `DELETE /monitors/{mid}/share-links/{lid}` | Revoke a share link | write |

### Probes

Measuring locations. Changes need an admin token.

| | | scope |
|---|---|---|
| `GET /probes` | List probes | read |
| `POST /probes` | Add a remote probe (admin) | admin |
| `PATCH /probes/{pid}` | Change a probe (admin) | admin |
| `POST /probes/{pid}/token` | Make a new probe token (admin) | admin |
| `DELETE /probes/{pid}` | Delete a probe (admin) | admin |

### Channels

Notification channels (admin).

| | | scope |
|---|---|---|
| `GET /channels` | List channels (admin) | admin |
| `POST /channels` | Create a channel (admin) | admin |
| `GET /channels/{cid}` | Get a channel (admin) | admin |
| `PATCH /channels/{cid}` | Change a channel (admin) | admin |
| `DELETE /channels/{cid}` | Delete a channel (admin) | admin |
| `POST /channels/{cid}/test` | Send a test message now (admin) | admin |

### Users

User accounts (admin).

| | | scope |
|---|---|---|
| `GET /users` | List users (admin) | admin |
| `POST /users` | Create a local user (admin) | admin |
| `PATCH /users/{uid}` | Grant or revoke admin, disable or enable (admin) | admin |
| `POST /users/{uid}/reset-password` | New temporary password (admin) | admin |
| `POST /users/{uid}/two-factor/reset` | Turn off a user's two-factor login (admin) | admin |
| `DELETE /users/{uid}` | Delete a user (admin) | admin |

### Audit

Who changed what (admin).

| | | scope |
|---|---|---|
| `GET /audit` | The audit log (admin) | admin |

<!-- endpoints:end -->

```bash
TOKEN=pa_…
curl -s -H "Authorization: Bearer $TOKEN" https://pingobserve.example.com/api/v1/monitors?tag=core

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  https://pingobserve.example.com/api/v1/monitors \
  -d '{"name": "Core router", "probe": "ping", "host": "192.0.2.1", "pings": 20, "interval_s": 60,
       "loss_threshold": 10, "consecutive": 3, "tags": ["core"], "notify_emails": "noc@example.com"}'
```

## Prometheus

`/metrics` is in the Prometheus text format and needs a token of either scope:

```yaml
scrape_configs:
  - job_name: pingobserve
    scheme: https
    authorization:
      credentials: pa_…
    static_configs:
      - targets: ["pingobserve.example.com"]
```

Metrics: `pingobserve_monitor_up` (1 ok, 0 alert), `pingobserve_monitor_latency_ms`,
`pingobserve_monitor_loss_percent`, `pingobserve_monitor_last_check_timestamp_seconds`,
`pingobserve_monitors{state}`, `pingobserve_probe_last_seen_timestamp_seconds`,
`pingobserve_outbox_pending` and `pingobserve_info`.

## Status pages

Each status page is also available as JSON at `/status/<slug>.json` (CORS open, cached 30 s), with
SVG badges per row at `/status/<slug>/badge/<row>.svg`, or `?kind=uptime` for 30-day uptime.

## Push monitors

A push monitor gets a URL like `/api/push/pp_…`; see the monitor's page. Call it with GET or POST:
`?status=down` reports a failure, `&msg=` a short message, `&ping=` a time in ms to graph.
