# SPDX-License-Identifier: AGPL-3.0-or-later
"""Background worker: schedules probes, stores results, raises alerts.

Monitors are re-read from the database every few seconds, so anything
changed in the UI takes effect immediately – no restarts.

Run with:  python -m app.worker
"""

import asyncio
import logging
import time
from datetime import UTC, datetime

from . import db
from .config import settings
from .i18n import _
from .mailer import parse_recipients, send_mail
from .probes import ping_many, summarize

log = logging.getLogger("pingobserve.worker")

TICK_SECONDS = 2


def fmt_ms(v) -> str:
    return "-" if v is None else f"{v:.1f} ms"


def monitor_url(mid: int) -> str:
    return f"{settings.base_url}/monitors/{mid}"


def local(dt: datetime) -> str:
    return dt.astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M %Z")


# --------------------------------------------------------------------------- #
# Loading monitors
# --------------------------------------------------------------------------- #
def load_active_monitors() -> list[dict]:
    with db.conn() as c:
        return c.execute(
            """SELECT * FROM monitors
               WHERE enabled
                 AND (mode = 'continuous'
                      OR (mode = 'scheduled' AND starts_at <= now() AND ends_at > now()))"""
        ).fetchall()


# --------------------------------------------------------------------------- #
# Storing results + alerting
# --------------------------------------------------------------------------- #
def evaluate(m: dict, s: dict) -> list[str]:
    """Return a list of reasons this round is 'bad' (empty = good)."""
    reasons = []
    if s["received"] == 0:
        reason = _("no replies (100% packet loss)")
        if s.get("error"):
            reason += f" – {s['error']}"
        reasons.append(reason)
    else:
        if m["loss_threshold"] is not None and s["loss"] >= m["loss_threshold"]:
            reasons.append(
                _(
                    "packet loss {loss}% (threshold {threshold}%)",
                    loss=f"{s['loss']:.0f}",
                    threshold=f"{m['loss_threshold']:.0f}",
                )
            )
        if m["latency_threshold"] is not None and s["median"] is not None and s["median"] >= m["latency_threshold"]:
            reasons.append(
                _(
                    "median latency {median} ms (threshold {threshold} ms)",
                    median=f"{s['median']:.1f}",
                    threshold=f"{m['latency_threshold']:.0f}",
                )
            )
    return reasons


def store_and_evaluate(monitors: list[dict], results: dict, ts: datetime) -> list[tuple]:
    """Insert measurements, update alert state. Returns emails to send."""
    outbox = []
    with db.conn() as c:
        with c.transaction():
            for m in monitors:
                res = results.get(m["host"])
                if res is None:
                    continue
                s = summarize(res)
                c.execute(
                    """INSERT INTO measurements
                       (time, monitor_id, sent, received, loss, min, p10, p25, median, p75, p90, max, avg, rtts)
                       VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)""",
                    (
                        ts,
                        m["id"],
                        s["sent"],
                        s["received"],
                        s["loss"],
                        s["min"],
                        s["p10"],
                        s["p25"],
                        s["median"],
                        s["p75"],
                        s["p90"],
                        s["max"],
                        s["avg"],
                        s["rtts"],
                    ),
                )

                # Lock the row so a concurrent UI edit can't race the state machine.
                cur = c.execute("SELECT * FROM monitors WHERE id = %s FOR UPDATE", (m["id"],)).fetchone()
                if cur is None:  # deleted meanwhile
                    continue
                reasons = evaluate(cur, s)
                state, fail_count, since = cur["state"], cur["fail_count"], cur["state_since"]

                if reasons:
                    fail_count += 1
                    if state != "alert" and fail_count >= cur["consecutive"]:
                        state, since = "alert", ts
                        msg = "; ".join(reasons)
                        outbox.append(_alert_mail(c, cur, s, msg, ts))
                else:
                    fail_count = 0
                    if state == "alert":
                        duration = ts - (since or ts)
                        outbox.append(_recovery_mail(c, cur, s, duration, ts))
                        state, since = "ok", ts
                    elif state == "unknown":
                        state, since = "ok", ts

                c.execute(
                    """UPDATE monitors SET state=%s, fail_count=%s, state_since=%s, last_check=%s
                       WHERE id=%s""",
                    (state, fail_count, since, ts, m["id"]),
                )
    return [o for o in outbox if o]


def _event(c, monitor_id: int, kind: str, message: str) -> int:
    return c.execute(
        "INSERT INTO events (monitor_id, kind, message) VALUES (%s,%s,%s) RETURNING id",
        (monitor_id, kind, message),
    ).fetchone()["id"]


def _recipients(m) -> list[str]:
    return parse_recipients(m["notify_emails"]) if m["alerts_enabled"] else []


def _lines(rows: list[tuple[str, object]]) -> str:
    """Aligned 'Label:  value' lines for plain-text emails."""
    labels = [f"{label}:" for label, _v in rows]
    width = max(len(x) for x in labels) + 2
    return "".join(f"{label.ljust(width)}{value}\n" for label, (_l, value) in zip(labels, rows, strict=False))


def _alert_mail(c, m, s, reason, ts):
    eid = _event(c, m["id"], "alert", reason)
    subject = _("[Ping Observe] ALERT {name} ({host}): {reason}", name=m["name"], host=m["host"], reason=reason)
    last = _(
        "{received}/{sent} replies, loss {loss}%, median {median}, min {min}, max {max}",
        received=s["received"],
        sent=s["sent"],
        loss=f"{s['loss']:.0f}",
        median=fmt_ms(s["median"]),
        min=fmt_ms(s["min"]),
        max=fmt_ms(s["max"]),
    )
    body = (
        _lines(
            [
                (_("Monitor"), m["name"]),
                (_("Target"), m["host"]),
                (_("Time"), local(ts)),
                (_("Problem"), reason),
                (_("Last round"), last),
            ]
        )
        + f"\n{monitor_url(m['id'])}\n"
    )
    return (eid, _recipients(m), subject, body)


def _recovery_mail(c, m, s, duration, ts):
    mins = int(duration.total_seconds() // 60)
    eid = _event(c, m["id"], "recovery", _("recovered after {mins} min", mins=mins))
    subject = _("[Ping Observe] RECOVERED {name} ({host}) after {mins} min", name=m["name"], host=m["host"], mins=mins)
    status = _("OK again – loss {loss}%, median {median}", loss=f"{s['loss']:.0f}", median=fmt_ms(s["median"]))
    body = (
        _lines(
            [
                (_("Monitor"), m["name"]),
                (_("Target"), m["host"]),
                (_("Time"), local(ts)),
                (_("Status"), status),
            ]
        )
        + f"\n{monitor_url(m['id'])}\n"
    )
    return (eid, _recipients(m), subject, body)


async def deliver(outbox: list[tuple]) -> None:
    for eid, to, subject, body in outbox:
        if not to:
            continue
        ok = await asyncio.to_thread(send_mail, to, subject, body)
        if ok:
            with db.conn() as c:
                c.execute("UPDATE events SET emailed = TRUE WHERE id = %s", (eid,))


# --------------------------------------------------------------------------- #
# Scheduled monitors: summary when the window ends
# --------------------------------------------------------------------------- #
def build_summaries() -> list[tuple]:
    outbox = []
    with db.conn() as c:
        with c.transaction():
            done = c.execute(
                """SELECT * FROM monitors
                   WHERE mode = 'scheduled' AND enabled AND NOT summary_sent AND ends_at <= now()
                   FOR UPDATE SKIP LOCKED"""
            ).fetchall()
            for m in done:
                st = c.execute(
                    """SELECT count(*) AS rounds,
                              avg(loss) AS avg_loss,
                              max(loss) AS max_loss,
                              count(*) FILTER (WHERE loss > 0) AS rounds_with_loss,
                              avg(median) AS avg_median,
                              min(min) AS best,
                              max(max) AS worst,
                              percentile_cont(0.95) WITHIN GROUP (ORDER BY median) AS p95_median
                       FROM measurements
                       WHERE monitor_id = %s AND time >= %s AND time <= %s""",
                    (m["id"], m["starts_at"], m["ends_at"]),
                ).fetchone()
                alerts = c.execute(
                    """SELECT count(*) AS n FROM events
                       WHERE monitor_id = %s AND kind = 'alert' AND time >= %s AND time <= %s""",
                    (m["id"], m["starts_at"], m["ends_at"]),
                ).fetchone()["n"]

                if st["rounds"]:
                    if alerts == 0 and (st["max_loss"] or 0) == 0:
                        verdict = _("No problems detected.")
                    else:
                        verdict = _(
                            "{alerts} alert(s); {with_loss} of {rounds} rounds had packet loss.",
                            alerts=alerts,
                            with_loss=st["rounds_with_loss"],
                            rounds=st["rounds"],
                        )
                    stats = _lines(
                        [
                            (_("Rounds"), st["rounds"]),
                            (_("Average loss"), f"{st['avg_loss']:.2f}%"),
                            (_("Worst round loss"), f"{st['max_loss']:.0f}%"),
                            (_("Rounds with loss"), st["rounds_with_loss"]),
                            (_("Average median"), fmt_ms(st["avg_median"])),
                            (_("95th pct median"), fmt_ms(st["p95_median"])),
                            (_("Best / worst RTT"), f"{fmt_ms(st['best'])} / {fmt_ms(st['worst'])}"),
                            (_("Alerts"), alerts),
                        ]
                    )
                else:
                    verdict = _("No measurements were collected in this window.")
                    stats = ""

                eid = _event(c, m["id"], "summary", verdict)
                c.execute("UPDATE monitors SET summary_sent = TRUE WHERE id = %s", (m["id"],))
                subject = _(
                    "[Ping Observe] Summary {name} ({host}): {verdict}", name=m["name"], host=m["host"], verdict=verdict
                )
                body = (
                    _("Monitoring window finished.")
                    + "\n\n"
                    + _lines(
                        [
                            (_("Monitor"), m["name"]),
                            (_("Target"), m["host"]),
                            (_("Window"), f"{local(m['starts_at'])} → {local(m['ends_at'])}"),
                        ]
                    )
                    + f"\n{verdict}\n\n{stats}\n"
                    + _("Graph")
                    + f": {monitor_url(m['id'])}\n"
                )
                outbox.append((eid, parse_recipients(m["notify_emails"]), subject, body))
    return outbox


# --------------------------------------------------------------------------- #
# Main loop
# --------------------------------------------------------------------------- #
class Scheduler:
    def __init__(self):
        self.last_run: dict[int, float] = {}
        self.running: set[int] = set()

    async def run_batch(self, monitors: list[dict], count: int) -> None:
        ids = [m["id"] for m in monitors]
        ts = datetime.now(UTC)
        try:
            results = await ping_many([m["host"] for m in monitors], count)
            outbox = await asyncio.to_thread(store_and_evaluate, monitors, results, ts)
            await deliver(outbox)
        except Exception:  # noqa: BLE001
            log.exception("Batch failed")
        finally:
            self.running.difference_update(ids)

    async def tick(self) -> None:
        monitors = await asyncio.to_thread(load_active_monitors)
        now = time.monotonic()
        active_ids = {m["id"] for m in monitors}
        # forget monitors that were deleted / disabled
        for mid in list(self.last_run):
            if mid not in active_ids:
                del self.last_run[mid]

        due = [
            m
            for m in monitors
            if m["id"] not in self.running and now - self.last_run.get(m["id"], -1e9) >= m["interval_s"]
        ]
        # group by ping count -> one fping invocation set per group
        groups: dict[int, list[dict]] = {}
        for m in due:
            groups.setdefault(m["pings"], []).append(m)
            self.running.add(m["id"])
            self.last_run[m["id"]] = now
        for count, ms in groups.items():
            log.info("Probing %d monitor(s) with %d pings", len(ms), count)
            asyncio.create_task(self.run_batch(ms, count))

        outbox = await asyncio.to_thread(build_summaries)
        await deliver(outbox)

    async def run(self) -> None:
        log.info("Worker started")
        while True:
            try:
                await self.tick()
            except Exception:  # noqa: BLE001
                log.exception("Tick failed")
            await asyncio.sleep(TICK_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init_pool()
    db.init_schema()
    asyncio.run(Scheduler().run())


if __name__ == "__main__":
    main()
