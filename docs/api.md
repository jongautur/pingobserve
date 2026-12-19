# JSON API and metrics

## Tokens

Admins make API tokens in **Settings → API tokens**. A token is shown once. Scopes:

- **read**: list and read monitors, graphs, events and probes, and scrape `/metrics`.
- **write**: also create, change, mute and delete monitors.

Send it as `Authorization: Bearer pa_…`. Changes made with a token show in the audit log as
`<user> (token <name>)`.

## API

The API lives at `/api/v1`. Its OpenAPI description is at `/api/v1/openapi.json`, and you can try it
in the browser at `/api/v1/docs`.

| | |
|---|---|
| `GET /api/v1/monitors?tag=&state=` | list monitors |
| `POST /api/v1/monitors` | create a monitor (same fields and checks as the web form) |
| `GET /api/v1/monitors/{id}` | one monitor |
| `PATCH /api/v1/monitors/{id}` | change fields; omitted fields keep their value |
| `DELETE /api/v1/monitors/{id}` | delete it and its measurements |
| `POST /api/v1/monitors/{id}/mute` | `{"minutes": 60}`; 0 unmutes |
| `GET /api/v1/monitors/{id}/series?range=24h&probe=` | graph data: median, percentiles, loss |
| `GET /api/v1/monitors/{id}/events` | alerts, recoveries, summaries |
| `GET /api/v1/probes` | probes and when they were last seen |

```bash
TOKEN=pa_…
curl -s -H "Authorization: Bearer $TOKEN" https://pingobserve.example.com/api/v1/monitors?tag=core

curl -s -X POST -H "Authorization: Bearer $TOKEN" -H 'Content-Type: application/json' \
  https://pingobserve.example.com/api/v1/monitors \
  -d '{"name": "Core router", "probe": "ping", "host": "192.0.2.1", "pings": 20, "interval_s": 60,
       "loss_threshold": 10, "consecutive": 3, "tags": ["core"], "notify_emails": "noc@example.com"}'
```

Refusals have the status that fits (`404` unknown, `422` invalid input) and the body `{"detail": "…", "errors": ["…", …]}`, one readable message per problem.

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
