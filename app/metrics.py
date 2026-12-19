# SPDX-License-Identifier: AGPL-3.0-or-later
"""Prometheus metrics at /metrics, for scraping into an existing Prometheus/Grafana.

Needs an API token (any scope) as ``Authorization: Bearer <token>`` — in Prometheus,
``authorization: {credentials: <token>}`` in the scrape config.
"""

from fastapi import APIRouter, Depends
from fastapi.responses import PlainTextResponse

from . import __version__, db
from .api import token_auth

router = APIRouter()

STATE_VALUE = {"ok": 1, "alert": 0}


def _esc(v) -> str:
    return str(v).replace("\\", "\\\\").replace("\n", "\\n").replace('"', '\\"')


def _labels(**kw) -> str:
    return "{" + ",".join(f'{k}="{_esc(v)}"' for k, v in kw.items()) + "}"


def render_metrics(c) -> str:
    lines: list[str] = []

    def metric(name, kind, help_, samples):
        lines.append(f"# HELP {name} {help_}")
        lines.append(f"# TYPE {name} {kind}")
        for labels, value in samples:
            lines.append(f"{name}{labels} {value}")

    metric("pingobserve_info", "gauge", "Ping Observe version.", [(_labels(version=__version__), 1)])
    monitors = c.execute(
        "SELECT id, name, probe, state, enabled, last_check, last_median, last_loss, tags FROM monitors ORDER BY id"
    ).fetchall()
    lab = {m["id"]: _labels(id=m["id"], name=m["name"], probe=m["probe"]) for m in monitors}
    live = [m for m in monitors if m["enabled"]]
    metric("pingobserve_monitor_up", "gauge", "1 if the monitor is ok, 0 if it is alerting (absent while unknown).",
           [(lab[m["id"]], STATE_VALUE[m["state"]]) for m in live if m["state"] in STATE_VALUE])  # fmt: skip
    metric("pingobserve_monitor_latency_ms", "gauge", "Median latency of the last round, in ms.",
           [(lab[m["id"]], m["last_median"]) for m in live if m["last_median"] is not None])  # fmt: skip
    metric("pingobserve_monitor_loss_percent", "gauge", "Share of failed attempts in the last round.",
           [(lab[m["id"]], m["last_loss"]) for m in live if m["last_loss"] is not None])  # fmt: skip
    metric("pingobserve_monitor_last_check_timestamp_seconds", "gauge", "When the last round was taken.",
           [(lab[m["id"]], m["last_check"].timestamp()) for m in live if m["last_check"]])  # fmt: skip
    metric("pingobserve_monitors", "gauge", "Monitors by state.",
           [(_labels(state=s), n) for s, n in sorted(_count(monitors).items())])  # fmt: skip
    probes = c.execute("SELECT name, enabled, last_seen FROM probes ORDER BY id").fetchall()
    metric("pingobserve_probe_last_seen_timestamp_seconds", "gauge", "When each probe last reported.",
           [(_labels(probe=p["name"]), p["last_seen"].timestamp()) for p in probes if p["last_seen"]])  # fmt: skip
    pending = c.execute(
        "SELECT channel, count(*) AS n FROM outbox WHERE status = 'pending' GROUP BY channel"
    ).fetchall()
    metric("pingobserve_outbox_pending", "gauge", "Notifications waiting to be delivered.",
           [(_labels(channel=r["channel"]), r["n"]) for r in pending])  # fmt: skip
    return "\n".join(lines) + "\n"


def _count(monitors) -> dict[str, int]:
    out: dict[str, int] = {}
    for m in monitors:
        s = m["state"] if m["enabled"] else "paused"
        out[s] = out.get(s, 0) + 1
    return out


@router.get("/metrics", include_in_schema=False)
def metrics(_tok: dict = Depends(token_auth)):
    with db.conn() as c:
        return PlainTextResponse(render_metrics(c), media_type="text/plain; version=0.0.4")
