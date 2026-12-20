# MCP server for AI assistants

Ping Observe can act as an [MCP](https://modelcontextprotocol.io) server, so an AI assistant (Claude and
other MCP clients) can answer questions like "what is down right now?", "how did the Reykjavík link do
last night?" or "mute the core router for an hour while I reboot it", using your monitoring data.

It is **off by default**.

## Turning it on

1. Set `MCP_ENABLED=true` in `.env` and restart: `docker compose up -d`.
2. Make an API token: **Settings → API tokens**.
   - **read**: the assistant can look but not change anything. Start with this.
   - **write**: it can also acknowledge, mute, plan maintenance, start quick watches and add monitors.
   There is no admin tool, so an admin token acts like a write token here.
3. Point your client at `https://<your BASE_URL>/mcp` and send the token as `Authorization: Bearer <token>`.

The endpoint speaks Streamable HTTP (stateless, JSON responses). Every request needs the token; without one
it answers 401, and with `MCP_ENABLED` unset it answers 404.

Clients that connect through OAuth (claude.ai and the Claude apps) need no token made by hand: see below.

## Connecting with OAuth (claude.ai, the Claude apps)

With MCP on, Ping Observe is also an OAuth authorization server for its own users, so a client that only
supports OAuth connects with just the URL:

1. In the client, add a custom connector with the URL `https://<your BASE_URL>/mcp`.
2. The client opens a Ping Observe page in your browser. Log in as usual (local account, passkey or OIDC
   single sign-on) and choose what it may do: **read**, or **read and change**.
3. You are sent back to the client, which is now connected as you.

What the client gets is an API token of yours named `MCP: <client name>`, limited to `/mcp` (the JSON API
refuses it). Its access token lasts an hour and the client renews it with a refresh token, which lasts 30
days from its last use, so a client used at least monthly stays connected. An admin can revoke it under
**Settings → API tokens** like any other token; disconnecting in the client revokes it too, and connecting
the same client again replaces it.

Details:

- OAuth needs `BASE_URL` to be `https://` (it is refused on plain HTTP, except for `localhost`). Turn it off
  with `MCP_OAUTH=false`; API tokens keep working.
- The 401 from `/mcp` names the metadata (`WWW-Authenticate: Bearer resource_metadata="…"`, RFC 9728), at
  `/.well-known/oauth-protected-resource/mcp` and `/.well-known/oauth-authorization-server`.
- Clients register themselves (dynamic client registration, RFC 7591, at `/register`) and get tokens with the
  authorization code flow and PKCE (`/authorize`, `/token`); `/revoke` revokes. These paths are at the root of
  `BASE_URL`, so a reverse proxy must pass them through.
- Registering needs no login, so registrations nobody approved are removed after a day, and at most 1000 can
  wait at once.
- The consent page shows where it will send you back. Only approve a request you started yourself.

## Connecting a client with an API token

**Claude Code**

```bash
claude mcp add --transport http pingobserve https://pingobserve.example.com/mcp \
  --header "Authorization: Bearer pa_…"
```

**Clients that take a JSON configuration** (Claude Desktop and others) can use the
[`mcp-remote`](https://www.npmjs.com/package/mcp-remote) bridge, which needs Node.js:

```json
{
  "mcpServers": {
    "pingobserve": {
      "command": "npx",
      "args": ["-y", "mcp-remote", "https://pingobserve.example.com/mcp",
               "--header", "Authorization: Bearer ${PINGOBSERVE_TOKEN}"],
      "env": { "PINGOBSERVE_TOKEN": "pa_…" }
    }
  }
}
```

**Any other client**: URL `https://pingobserve.example.com/mcp`, transport Streamable HTTP, and the header
`Authorization: Bearer pa_…`.

## Tools

Monitors and hosts can be named by id or by exact name (case doesn't matter). Times are ISO 8601; without an
offset they are UTC.

| Tool | What it does | Token |
|---|---|---|
| `status` | What is wrong now: monitors in alert (and whether acknowledged), without results, muted; hosts with problems; maintenance running now; counts per state | read |
| `list_monitors` | Monitors, worst first, filtered by words, tag or state | read |
| `get_monitor` | One monitor: settings, locations, last round, latest events | read |
| `list_hosts`, `get_host` | Hosts with their checks and recent events | read |
| `graph_summary` | Latency and loss over a range (`1h` … `1y`) or a past period: totals, the graph in 24 slices, the worst slices by loss, maintenance | read |
| `events` | Alerts, recoveries, escalations, route changes and summaries since a time, for one monitor or all | read |
| `mtr_path` | The hops of an MTR monitor's latest round, or the one at a given time (also a ping monitor's, from the traceroute after an alert) | read |
| `list_maintenance` | Maintenance windows running, upcoming or past | read |
| `list_probes` | Measuring locations, online or not | read |
| `acknowledge` | Mark a monitor's alert as being handled | write |
| `mute` | Mute a monitor, or every check of a host, for some minutes (0 unmutes) | write |
| `plan_maintenance` | A window for monitors, hosts, tags or everything, optionally daily or weekly | write |
| `quick_watch` | Watch a target for some hours and email a summary at the end | write |
| `create_monitor` | Add a continuous ping, MTR, TCP, HTTP or certificate monitor, optionally on a host | write |

The tools use the same rules as the web interface and the JSON API. Changes are in the audit log under the
token's name, for example `admin (token claude)`, or `admin (token MCP: Claude)` for a client connected through
OAuth.

## Security notes

- Give an assistant a **read** token unless you want it to make changes, and give each assistant its own token
  so you can revoke it alone (**Settings → API tokens → Revoke**).
- A token acts for the user who made it, or who approved the OAuth client. Disabling that user stops the token
  at once.
- With OAuth, any logged-in user can connect a client as themselves, with no more rights than they have. Only
  approve a consent page you opened from your own client: it shows the address it will send you back to.
- What the tools return (monitor names, targets, notes, event messages) goes to the assistant and, through it,
  to whichever AI service runs it. Leave MCP off if that data must stay in your network.
- Monitor names and notes are written by your users. An assistant should treat them as data, not instructions;
  keep write tokens for assistants you watch.
