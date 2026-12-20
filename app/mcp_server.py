# SPDX-License-Identifier: AGPL-3.0-or-later
"""MCP server at /mcp: lets AI assistants work with Ping Observe through an API token.

Off unless MCP_ENABLED=true. Streamable HTTP in stateless JSON mode: every request carries
``Authorization: Bearer <API token>`` and stands alone. Read tools need any token; write tools a
write (or admin) token. Tools call the same services as the web interface and the JSON API, so
they follow the same rules and land in the audit log under the token's name.
"""

import contextlib
import contextvars
import functools
import json
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Literal

from mcp.server.mcpserver import Context, MCPServer
from mcp.server.mcpserver.exceptions import ToolError
from mcp.server.streamable_http_manager import StreamableHTTPASGIApp
from mcp.server.transport_security import TransportSecuritySettings
from mcp.types import ToolAnnotations
from pydantic import Field

from . import __version__, db, oauth
from . import maintenance as timing
from . import series as graph_data
from .api import lookup_token
from .api.operations import maint_out
from .config import settings
from .probes import display_target
from .services import ServiceError
from .services import hosts as host_service
from .services import maintenance as maintenance_service
from .services import monitors as monitor_service

INSTRUCTIONS = """Ping Observe measures latency, packet loss and availability of network targets.
A monitor is one check (ping, MTR, TCP, HTTP, DNS, TLS certificate or push heartbeat); a host groups
several checks of one machine. Start with `status` for what is wrong now. Monitors and hosts can be
named by id or by name. Times are ISO 8601; without an offset they are UTC. Write tools need a write
token and are recorded in the audit log."""

server = MCPServer(
    "pingobserve", title="Ping Observe", version=__version__, instructions=INSTRUCTIONS, log_level=None,
    website_url="https://github.com/jongautur/pingobserve",
)  # fmt: skip

_actor: contextvars.ContextVar[dict] = contextvars.ContextVar("mcp_actor")

Monitor = Annotated[str, Field(description="Monitor id, or its exact name")]
Host = Annotated[str, Field(description="Host id, or its exact name")]


def tool(write: bool = False, destructive: bool = False) -> Callable:
    """Register a tool. It checks the request's API token (write tools need write scope) and turns
    service errors into messages the model can read. Every tool takes ``ctx: Context`` first."""

    def decorate(fn: Callable) -> Callable:
        @functools.wraps(fn)
        def run(*args, **kwargs):
            ctx = kwargs.get("ctx") or next(a for a in args if isinstance(a, Context))
            tok, why = lookup_token((ctx.headers or {}).get("authorization"), "mcp")
            if tok is None:
                raise ToolError(why)
            if write and tok["scope"] not in ("write", "admin"):
                raise ToolError("This API token may only read; making changes needs a write token.")
            _actor.set(tok)
            try:
                return fn(*args, **kwargs)
            except ServiceError as exc:
                raise ToolError("; ".join(exc.errors) or exc.message or "Not allowed") from None

        annotations = ToolAnnotations(read_only_hint=not write, destructive_hint=destructive, open_world_hint=False)
        server.tool(description=(fn.__doc__ or "").strip(), annotations=annotations)(run)
        return fn

    return decorate


def actor() -> dict:
    return _actor.get()


# --------------------------------------------------------------------------- lookups and shapes
def _monitor(c, ref: str | int) -> dict:
    ref = str(ref).strip()
    if ref.isdigit():
        return monitor_service.get(c, int(ref))
    rows = c.execute("SELECT * FROM monitors WHERE lower(name) = lower(%s)", (ref,)).fetchall()
    if len(rows) == 1:
        return rows[0]
    like = c.execute("SELECT id, name FROM monitors WHERE name ILIKE %s ORDER BY name LIMIT 10",
                     (f"%{ref}%",)).fetchall()  # fmt: skip
    if rows or like:
        names = ", ".join(f"{r['name']} (id {r['id']})" for r in (rows or like))
        raise ToolError(f"'{ref}' is not one monitor. Did you mean: {names}? Use the id.")
    raise ToolError(f"No monitor called '{ref}'. list_monitors shows them.")


def _host(c, ref: str | int) -> dict:
    ref = str(ref).strip()
    if ref.isdigit():
        return host_service.get(c, int(ref))
    h = c.execute("SELECT * FROM hosts WHERE lower(name) = lower(%s)", (ref,)).fetchone()
    if h is None:
        raise ToolError(f"No host called '{ref}'. list_hosts shows them.")
    return h


def brief(m: dict) -> dict:
    """A monitor in a few fields: enough to talk about it."""
    return {
        "id": m["id"],
        "name": m["name"],
        "type": m["probe"],
        "target": display_target(m),
        "state": m.get("phase") or m["state"],
        "since": m["state_since"],
        "last_check": m["last_check"],
        "median_ms": m["last_median"],
        "loss_pct": m["last_loss"],
        "acknowledged": m["acked_at"] is not None,
        "muted_until": m["muted_until"] if m.get("muted", True) else None,
        "maintenance": m.get("maintenance"),
        "host_id": m["host_id"],
        "tags": m["tags"],
    }


def _when(text: str | None, field: str) -> datetime | None:
    if not text:
        return None
    try:
        t = datetime.fromisoformat(text.strip().replace("Z", "+00:00"))
    except ValueError:
        raise ToolError(f"{field}: '{text}' is not an ISO 8601 time, e.g. 2026-12-20T02:00:00+00:00") from None
    return t if t.tzinfo else t.replace(tzinfo=UTC)


# --------------------------------------------------------------------------- read tools
@tool()
def status(ctx: Context) -> dict:
    """What is wrong right now: monitors in alert (with whether someone acknowledged them), monitors
    with no result yet, muted ones, maintenance running now, and a count of monitors per state."""
    with db.conn() as c:
        rows = monitor_service.listing(c)
        hosts = host_service.listing(c, rows)
        windows = [maint_out(w) for w in timing.load(c)]
    counts: dict[str, int] = {}
    for m in rows:
        counts[m["phase"]] = counts.get(m["phase"], 0) + 1
    return {
        "counts": counts,
        "alert": [brief(m) for m in rows if m["phase"] == "alert"],
        "unknown": [brief(m) for m in rows if m["phase"] == "unknown"][:50],
        "muted": [brief(m) for m in rows if m["muted"]][:50],
        "hosts_with_problems": [
            {"id": h["id"], "name": h["name"], "state": h["phase"]} for h in hosts if h["phase"] in ("alert", "unknown")
        ],  # fmt: skip
        "maintenance_now": [
            {"id": w["id"], "reason": w["reason"], "scope": w["scope"]} for w in windows if w["active"]
        ],
    }


@tool()
def list_monitors(
    ctx: Context,
    query: Annotated[str, Field(description="Words that must all appear in the name, target, notes or tags")] = "",
    tag: str = "",
    state: Annotated[
        Literal["", "alert", "ok", "unknown", "paused", "pending", "finished", "muted", "maintenance"],
        Field(description="Only monitors in this state"),
    ] = "",
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict:
    """Monitors, worst first, with their last result."""
    with db.conn() as c:
        rows = [m for m in monitor_service.listing(c) if monitor_service.matches(m, query.strip(), tag.lower(), state)]
    return {"total": len(rows), "monitors": [brief(m) for m in rows[:limit]]}


@tool()
def get_monitor(ctx: Context, monitor: Monitor) -> dict:
    """One monitor: its settings (thresholds, interval, locations), state, last round and latest events."""
    with db.conn() as c:
        m = _monitor(c, monitor)
        row = next(r for r in monitor_service.listing(c) if r["id"] == m["id"])
        last = c.execute(
            """SELECT time, probe_id, sent, received, loss, median, min, max, detail FROM measurements
               WHERE monitor_id = %s ORDER BY time DESC LIMIT 1""",
            (m["id"],),
        ).fetchone()
        events = c.execute("SELECT time, kind, message FROM events WHERE monitor_id = %s ORDER BY time DESC LIMIT 5",
                           (m["id"],)).fetchall()  # fmt: skip
        probes = c.execute("SELECT id, name FROM probes WHERE id = ANY(%s) ORDER BY id", (m["probe_ids"],)).fetchall()
    settings_ = {
        k: m[k]
        for k in (
            "mode",
            "interval_s",
            "pings",
            "loss_threshold",
            "latency_threshold",
            "consecutive",
            "alerts_enabled",
            "enabled",
            "starts_at",
            "ends_at",
            "notes",
        )
    }
    return brief(row) | {"settings": settings_, "locations": probes, "last_round": last, "recent_events": events}


@tool()
def list_hosts(ctx: Context) -> dict:
    """Hosts (machines with several checks), worst first, each with its checks' states."""
    with db.conn() as c:
        hosts = host_service.listing(c)
    return {"hosts": [{"id": h["id"], "name": h["name"], "address": h["address"], "state": h["phase"],
                       "tags": h["tags"], "checks": [brief(m) for m in h["checks"]]} for h in hosts]}  # fmt: skip


@tool()
def get_host(ctx: Context, host: Host) -> dict:
    """One host with all its checks and their recent events."""
    with db.conn() as c:
        h = _host(c, host)
        checks = host_service.checks_of(c, h["id"])
        events = c.execute(
            """SELECT e.time, e.kind, e.message, m.name AS monitor FROM events e JOIN monitors m ON m.id = e.monitor_id
               WHERE m.host_id = %s ORDER BY e.time DESC LIMIT 20""",
            (h["id"],),
        ).fetchall()
    return {
        "id": h["id"],
        "name": h["name"],
        "address": h["address"],
        "tags": h["tags"],
        "notes": h["notes"],
        "state": host_service.worst(checks),
        "checks": [brief(m) for m in checks],
        "recent_events": events,
    }


SEGMENTS = 24


def _summarize(data: dict, segments: int) -> list[dict]:
    """The graph's points in ``segments`` equal slices: average median, worst p90, average and worst loss."""
    n = len(data["t"])
    if not n:
        return []
    size = max(1, -(-n // segments))
    out = []
    for i in range(0, n, size):
        sl = slice(i, i + size)
        med = [v for v in data["median"][sl] if v is not None]
        p90 = [v for v in data["p90"][sl] if v is not None]
        loss = [v for v in data["loss"][sl] if v is not None]
        out.append({
            "from": datetime.fromtimestamp(data["t"][i], UTC),
            "median_ms": round(sum(med) / len(med), 2) if med else None,
            "p90_max_ms": round(max(p90), 2) if p90 else None,
            "loss_avg_pct": round(sum(loss) / len(loss), 2) if loss else None,
            "loss_max_pct": round(max(loss), 2) if loss else None,
        })  # fmt: skip
    return out


@tool()
def graph_summary(
    ctx: Context,
    monitor: Monitor,
    range: Annotated[  # noqa: A002
        Literal["1h", "3h", "12h", "24h", "7d", "30d", "1y"], Field(description="Ending now; ignored with start")
    ] = "24h",
    start: Annotated[str, Field(description="Start of a past period (ISO 8601), instead of range")] = "",
    end: Annotated[str, Field(description="End of that period; now if empty")] = "",
    location: Annotated[int, Field(description="Probe id to read; the monitor's first location if 0")] = 0,
) -> dict:
    """Latency and loss of one monitor over a time range, summarized: totals (rounds, average median,
    best, worst, loss, uptime), the graph in 24 slices, the worst slices by loss and maintenance periods."""
    with db.conn() as c:
        m = _monitor(c, monitor)
        period = None
        if start:
            s, e = _when(start, "start"), _when(end, "end") or datetime.now(UTC)
            if e <= s:
                raise ToolError("end must be after start")
            period = (s, e)
        g = graph_data.payload(c, m, range, location or m["probe_ids"][0], period=period)
    slices = _summarize(g["data"], SEGMENTS)
    worst = sorted((s for s in slices if s["loss_max_pct"]), key=lambda s: -s["loss_max_pct"])[:3]
    return {
        "monitor": {"id": m["id"], "name": m["name"], "target": display_target(m)},
        "from": datetime.fromtimestamp(g["start"], UTC),
        "to": datetime.fromtimestamp(g["end"], UTC),
        "totals": g["stats"],
        "slices": slices,
        "worst_slices_by_loss": worst,
        "maintenance": [
            {"from": datetime.fromtimestamp(a, UTC), "to": datetime.fromtimestamp(b, UTC)} for a, b in g["maintenance"]
        ],  # fmt: skip
    }


@tool()
def events(
    ctx: Context,
    monitor: Annotated[str, Field(description="Only this monitor (id or exact name); all if empty")] = "",
    since: Annotated[str, Field(description="ISO 8601; 24 hours ago if empty")] = "",
    kind: Annotated[
        Literal["", "alert", "recovery", "summary", "info", "escalation", "route"], Field(description="Only this kind")
    ] = "",
    limit: Annotated[int, Field(ge=1, le=500)] = 100,
) -> dict:
    """Alerts, recoveries, escalations, route changes and summaries, newest first."""
    after = _when(since, "since") or datetime.now(UTC) - timedelta(hours=24)
    with db.conn() as c:
        mid = _monitor(c, monitor)["id"] if monitor else None
        rows = c.execute(
            """SELECT e.time, e.kind, e.message, e.monitor_id, m.name AS monitor FROM events e
               LEFT JOIN monitors m ON m.id = e.monitor_id
               WHERE e.time >= %s AND (%s::int IS NULL OR e.monitor_id = %s) AND (%s = '' OR e.kind = %s)
               ORDER BY e.time DESC LIMIT %s""",
            (after, mid, mid, kind, kind, limit),
        ).fetchall()
    return {"since": after, "events": rows}


@tool()
def mtr_path(
    ctx: Context,
    monitor: Monitor,
    at: Annotated[str, Field(description="The round at or before this time (ISO 8601); the latest if empty")] = "",
    location: int = 0,
) -> dict:
    """The traceroute of one round of an MTR monitor, or of a ping monitor around an alert (ping monitors record
    their path for 10 minutes after each alert): each hop with its address, loss and latency."""
    with db.conn() as c:
        m = _monitor(c, monitor)
        if m["probe"] not in ("mtr", "ping"):
            raise ToolError(f"{m['name']} is a {m['probe']} monitor; only MTR and ping monitors record the path.")
        when, hops = monitor_service.path(c, m["id"], location or m["probe_ids"][0], _when(at, "at"))
    keys = ("hop", "host", "sent", "loss", "best", "avg", "worst")
    return {"time": when, "hops": [{k: h.get(k) for k in keys} for h in hops]}


@tool()
def list_maintenance(ctx: Context, when: Literal["upcoming", "active", "past", "all"] = "upcoming") -> dict:
    """Maintenance windows (no alerts, uptime not counted): running now, still to come, or past."""
    now = datetime.now(UTC)
    with db.conn() as c:
        rows = [maint_out(w, now) for w in c.execute("SELECT * FROM maintenance ORDER BY starts_at DESC").fetchall()]
    if when == "active":
        rows = [w for w in rows if w["active"]]
    elif when == "upcoming":
        rows = [w for w in rows if w["active"] or w["next"]]
    elif when == "past":
        rows = [w for w in rows if not (w["active"] or w["next"])][:50]
    return {"maintenance": rows[:200]}


@tool()
def list_probes(ctx: Context) -> dict:
    """Measuring locations: whether each is online and how many monitors it measures."""
    from .probes_admin import list_probes as probes_of
    from .services.probes import public

    with db.conn() as c:
        rows = probes_of(c)
    keys = ("id", "name", "enabled", "online", "last_seen")
    return {"probes": [{k: public(p)[k] for k in keys} | {"monitors": p["monitors"]} for p in rows]}


# --------------------------------------------------------------------------- write tools
@tool(write=True)
def acknowledge(ctx: Context, monitor: Monitor) -> dict:
    """Mark a monitor's current alert as being handled. Only a monitor in alert can be acknowledged;
    the acknowledgement ends when it recovers."""
    with db.conn() as c:
        return brief(monitor_service.acknowledge(c, actor(), _monitor(c, monitor)["id"]))


@tool(write=True)
def mute(
    ctx: Context,
    minutes: Annotated[int, Field(ge=0, le=60 * 24 * 30, description="How long; 0 unmutes")],
    monitor: Annotated[str, Field(description="A monitor (id or exact name)")] = "",
    host: Annotated[str, Field(description="Or every check of a host (id or exact name)")] = "",
) -> dict:
    """Stop notifications for a monitor, or every check of a host, for a while. Measuring goes on."""
    if bool(monitor) == bool(host):
        raise ToolError("Give either monitor or host.")
    until = datetime.now(UTC) + timedelta(minutes=minutes) if minutes else None
    with db.conn() as c:
        if host:
            h = _host(c, host)
            n = host_service.mute(c, actor(), h["id"], until)
            return {"host": h["name"], "checks": n, "muted_until": until}
        m = monitor_service.mute(c, actor(), _monitor(c, monitor)["id"], until)
        return {"monitor": m["name"], "muted_until": m["muted_until"]}


@tool(write=True)
def plan_maintenance(
    ctx: Context,
    reason: str,
    start: Annotated[str, Field(description="ISO 8601")],
    end: Annotated[str, Field(description="ISO 8601, after start")],
    monitors: Annotated[list[str], Field(description="Monitors it covers (ids or exact names)")] = [],  # noqa: B006
    hosts: Annotated[list[str], Field(description="Or hosts: every check of each")] = [],  # noqa: B006
    tags: Annotated[list[str], Field(description="Or every monitor with one of these tags")] = [],  # noqa: B006
    everything: Annotated[bool, Field(description="Or all monitors")] = False,
    repeat: Literal["none", "daily", "weekly"] = "none",
) -> dict:
    """Plan a maintenance window: during it there are no alerts and uptime isn't counted.
    Cover exactly one of: monitors, hosts, tags or everything."""
    if sum(map(bool, (monitors, hosts, tags, everything))) != 1:
        raise ToolError("Cover exactly one of: monitors, hosts, tags or everything.")
    s, e = _when(start, "start"), _when(end, "end")
    with db.conn() as c:
        form: dict[str, Any] = {"reason": reason, "starts_at": s.isoformat(), "ends_at": e.isoformat(),
                                "repeat": repeat}  # fmt: skip
        if everything:
            form["scope"] = "all"
        elif tags:
            form |= {"scope": "tags", "tags": ",".join(tags)}
        elif hosts:
            form |= {"scope": "hosts", "host_ids": [_host(c, h)["id"] for h in hosts]}
        else:
            form |= {"scope": "monitors", "monitor_ids": [_monitor(c, m)["id"] for m in monitors]}
        return maint_out(maintenance_service.create(c, actor(), form))


@tool(write=True)
def quick_watch(
    ctx: Context,
    target: Annotated[str, Field(description="Host or IP (ping), host:port (TCP) or an http(s):// URL")],
    emails: Annotated[str, Field(description="Who gets the summary when it ends, comma separated")],
    hours: Annotated[float, Field(gt=0, le=24 * 31)] = 8,
    start: Annotated[str, Field(description="Later start (ISO 8601); now if empty")] = "",
    name: str = "",
    alerts: Annotated[bool, Field(description="Also alert while it runs")] = False,
) -> dict:
    """Watch a target for a while (e.g. overnight, when a customer says it drops in the evenings);
    it stops by itself and emails a summary with the graph's numbers at the end."""
    with db.conn() as c:
        m = monitor_service.quick_watch(c, actor(), target, hours, _when(start, "start"), emails, name, "", alerts)
    return brief(m | {"phase": "pending" if m["starts_at"] and m["starts_at"] > datetime.now(UTC) else "unknown"}) | {
        "starts_at": m["starts_at"],
        "ends_at": m["ends_at"],
        "url": f"{settings.base_url}/monitors/{m['id']}",
    }


@tool(write=True)
def create_monitor(
    ctx: Context,
    target: Annotated[str, Field(description="Host or IP (ping), host:port (TCP) or an http(s):// URL")],
    name: str = "",
    type: Annotated[  # noqa: A002
        Literal["", "ping", "mtr", "tcp", "http", "tls"],
        Field(description="Overrides the type guessed from the target (mtr: ping + traceroute, tls: certificate)"),
    ] = "",
    interval_s: Annotated[int, Field(description="Seconds between rounds")] = 60,
    loss_threshold: Annotated[float, Field(description="Alert at this loss %")] = 10,
    latency_threshold: Annotated[float | None, Field(description="Alert at this median ms; none if empty")] = None,
    tags: list[str] = [],  # noqa: B006
    notify_emails: str = "",
    host: Annotated[str, Field(description="Put it on this host (id or exact name); it then measures the host")] = "",
) -> dict:
    """Add a continuous monitor. Thresholds alert after 3 bad rounds in a row; change more settings in the web page."""
    from .probes import parse_target

    try:
        t = parse_target(target)
    except ValueError:
        raise ToolError("The target must be a host name, an IP, host:port or an http(s):// URL.") from None
    probe = type or t["probe"]
    form = monitor_service.defaults(
        name=name, probe=probe, host=t["host"], port=t["port"], url=t["url"], interval_s=interval_s,
        loss_threshold=loss_threshold, latency_threshold=latency_threshold, tags=tags, notify_emails=notify_emails,
        enabled=True, alerts_enabled=True,
    )  # fmt: skip
    if probe == "tls" and not form["port"]:
        form["port"] = 443
    with db.conn() as c:
        if host:
            form["host_id"] = _host(c, host)["id"]
        m, _token = monitor_service.create(c, actor(), form)
        row = next(r for r in monitor_service.listing(c) if r["id"] == m["id"])
    return brief(row) | {"url": f"{settings.base_url}/monitors/{m['id']}"}


# --------------------------------------------------------------------------- HTTP endpoint
class Endpoint:
    """/mcp: 404 unless MCP_ENABLED; 401 without a valid API token; otherwise the SDK's handler,
    which exists while the app runs (see ``running``)."""

    handler = None

    async def __call__(self, scope, receive, send):
        if not settings.mcp_enabled:
            return await _json(send, 404, {"detail": "The MCP server is off. Set MCP_ENABLED=true to turn it on."})
        if self.handler is None:
            return await _json(send, 503, {"detail": "Starting up"})
        auth = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        tok, why = await _lookup(auth)
        if tok is None:
            challenge = "Bearer"
            if oauth.enabled():  # tells an OAuth client where to start (RFC 9728)
                challenge += f' resource_metadata="{oauth.metadata_url()}"'
            return await _json(send, 401, {"detail": why}, [(b"www-authenticate", challenge.encode())])
        await self.handler(scope, receive, send)


async def _lookup(auth: str):
    import anyio.to_thread

    return await anyio.to_thread.run_sync(lookup_token, auth, "mcp")


async def _json(send, status: int, body: dict, headers=()) -> None:
    await send({"type": "http.response.start", "status": status,
                "headers": [(b"content-type", b"application/json"), *headers]})  # fmt: skip
    await send({"type": "http.response.body", "body": json.dumps(body).encode()})


endpoint = Endpoint()


@contextlib.asynccontextmanager
async def running():
    """Run the SDK's session manager for the app's lifetime (the app's lifespan enters this).
    A session manager runs only once, so each start makes a new one."""
    server.streamable_http_app(
        streamable_http_path="/mcp",
        stateless_http=True,
        json_response=True,
        # Every request needs a bearer token, which a DNS-rebinding page can't have.
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )
    async with server.session_manager.run():
        endpoint.handler = StreamableHTTPASGIApp(server.session_manager)
        try:
            yield
        finally:
            endpoint.handler = None
