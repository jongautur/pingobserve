# SPDX-License-Identifier: AGPL-3.0-or-later
"""Results and alerting: storing rounds, the alert state machine, notifications, summaries.

Probes only measure. Their rounds arrive through the ingest API (app/probe_api.py) and are
evaluated here, in the same transaction that stores them. Notifications go to the outbox
(app/outbox.py) and are delivered by the core process (app/core.py).
"""

from datetime import datetime, timedelta

from . import channels, db, maintenance, outbox, share
from .config import settings
from .i18n import _
from .mailer import parse_recipients
from .probes import ProbeResult, display_target, summarize

# A quick watch's last rounds can arrive a little after its end (probes send in batches);
# its summary waits this long so they are included.
SUMMARY_GRACE = timedelta(minutes=2)
# After a ping monitor alerts, its probes run it as mtr for this long, so the path at the time is kept.
TRACE_AFTER_ALERT = timedelta(minutes=10)
UNKNOWN_HOP = "???"


def fmt_ms(v) -> str:
    return "-" if v is None else f"{v:.1f} ms"


def monitor_url(mid: int) -> str:
    return f"{settings.base_url}/monitors/{mid}"


def local(dt: datetime) -> str:
    return dt.astimezone(settings.timezone).strftime("%Y-%m-%d %H:%M %Z")


# --------------------------------------------------------------------------- #
# Alert state machine
# --------------------------------------------------------------------------- #
def evaluate(m: dict, s: dict) -> list[str]:
    """Return a list of reasons this round is 'bad' (empty = good)."""
    reasons = []
    if m["probe"] == "push":
        # A heartbeat is one attempt: either it came (and said up) or not.
        return [] if s["received"] else [s.get("error") or _("reported down")]
    if s["received"] == 0:
        if m["probe"] in ("ping", "mtr"):
            reason = _("no replies (100% packet loss)")
        else:
            reason = _("all {n} attempts failed", n=s["sent"])
        if s.get("error"):
            reason += f" – {s['error']}"
        reasons.append(reason)
    else:
        if m["loss_threshold"] is not None and s["loss"] >= m["loss_threshold"]:
            template = (
                "packet loss {loss}% (threshold {threshold}%)"
                if m["probe"] in ("ping", "mtr")
                else "{loss}% of attempts failed (threshold {threshold}%)"
            )
            reason = _(template, loss=f"{s['loss']:.0f}", threshold=f"{m['loss_threshold']:.0f}")
            if s.get("error"):
                reason += f" – {s['error']}"
            reasons.append(reason)
        if m["latency_threshold"] is not None and s["median"] is not None and s["median"] >= m["latency_threshold"]:
            reasons.append(
                _(
                    "median latency {median} ms (threshold {threshold} ms)",
                    median=f"{s['median']:.1f}",
                    threshold=f"{m['latency_threshold']:.0f}",
                )
            )
    return reasons


def ingest(c, probe_id: int, rounds: list[dict]) -> int:
    """Store rounds sent by a probe and run each monitor's alert state machine.

    ``rounds`` are dicts with monitor_id, time (aware datetime), sent, rtts and error.
    Runs inside the caller's transaction, so stored rounds, state changes, events and queued
    notifications are committed together. Returns how many rounds were new.

    - A round already stored (same monitor, probe and time) is ignored: probes re-send a batch
      when they didn't get an answer.
    - A round older than the latest from the same probe is stored but doesn't move the state
      machine: it arrived late, e.g. from a probe's buffer after an outage.
    - With several probes, each keeps its own count of bad rounds in a row, and the monitor alerts
      when ``min_bad_probes`` of them are bad at once.
    """
    stored = 0
    windows = maintenance.load(c)
    # Fixed lock order, so two batches for the same monitors can't deadlock.
    for r in sorted(rounds, key=lambda r: (r["monitor_id"], r["time"])):
        cur = c.execute("SELECT * FROM monitors WHERE id = %s FOR UPDATE", (r["monitor_id"],)).fetchone()
        if cur is None:  # deleted meanwhile
            continue
        ts = r["time"]
        s = summarize(ProbeResult(sent=r["sent"], rtts=r["rtts"], error=r.get("error")))
        reasons = evaluate(cur, s)
        in_maintenance = maintenance.covering(windows, cur, ts) is not None
        # Nothing is sent during maintenance or while muted; maintenance rounds also don't count for uptime.
        quiet = in_maintenance or bool(cur["muted_until"] and cur["muted_until"] > ts)
        new = c.execute(
            """INSERT INTO measurements
               (time, monitor_id, probe_id, sent, received, loss, ok,
                min, p10, p25, median, p75, p90, max, avg, rtts, detail)
               VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
               ON CONFLICT DO NOTHING
               RETURNING 1""",
            (
                ts,
                cur["id"],
                probe_id,
                s["sent"],
                s["received"],
                s["loss"],
                None if in_maintenance else not reasons,
                s["min"],
                s["p10"],
                s["p25"],
                s["median"],
                s["p75"],
                s["p90"],
                s["max"],
                s["avg"],
                s["rtts"],
                s["error"],
            ),
        ).fetchone()
        if new is None:
            continue
        stored += 1
        for h in r.get("hops") or []:
            c.execute(
                """INSERT INTO hops (time, monitor_id, probe_id, hop, host, sent, loss, best, avg, worst)
                   VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)""",
                (ts, cur["id"], probe_id, h["hop"], h["host"], h["sent"], h["loss"], h["best"], h["avg"], h["worst"]),
            )

        # Per-probe state first: a round older than this probe's latest is late and only stored.
        ps = c.execute(
            "SELECT * FROM monitor_probe_state WHERE monitor_id = %s AND probe_id = %s",
            (cur["id"], probe_id),
        ).fetchone()
        if ps and ps["last_check"] and ts <= ps["last_check"]:
            continue
        if r.get("hops"):
            _track_path(c, cur, probe_id, ps, r["hops"])
        probe_fails = (ps["fail_count"] if ps else 0) + 1 if reasons else 0
        c.execute(
            """INSERT INTO monitor_probe_state (monitor_id, probe_id, fail_count, last_check, last_error)
               VALUES (%s, %s, %s, %s, %s)
               ON CONFLICT (monitor_id, probe_id) DO UPDATE
               SET fail_count = EXCLUDED.fail_count, last_check = EXCLUDED.last_check,
                   last_error = EXCLUDED.last_error""",
            (cur["id"], probe_id, probe_fails, ts, "; ".join(reasons) or None),
        )
        # The monitor is bad when enough of its probes are (min_bad_probes, e.g. "2 of 3 locations"),
        # counting only probes that reported recently, so a dead probe can't hold an alert open.
        fresh = ts - max(timedelta(seconds=5 * cur["interval_s"]), timedelta(minutes=5))
        bad = c.execute(
            """SELECT s.probe_id, p.name FROM monitor_probe_state s JOIN probes p ON p.id = s.probe_id
               WHERE s.monitor_id = %s AND s.probe_id = ANY(%s) AND s.fail_count >= %s AND s.last_check >= %s
               ORDER BY p.name""",
            (cur["id"], list(cur["probe_ids"]), cur["consecutive"], fresh),
        ).fetchall()
        need = max(1, min(cur["min_bad_probes"], len(cur["probe_ids"])))
        is_bad = len(bad) >= need
        reason = "; ".join(reasons)
        if is_bad and len(cur["probe_ids"]) > 1:
            reason = _(
                "{reason} (seen from {probes})",
                reason=reason or bad[0]["name"],
                probes=", ".join(b["name"] for b in bad),
            )

        state, since = cur["state"], cur["state_since"]
        notified, acked_at, acked_by = cur["alert_notified"], cur["acked_at"], cur["acked_by"]
        if is_bad:
            if state != "alert":
                state, since = "alert", ts
                notified = _alert(c, cur, s, reason, ts, send=not quiet)
                if cur["probe"] == "ping":  # a separate statement: setting trace_until makes the probes reload
                    c.execute(
                        "UPDATE monitors SET trace_until = now() + %s WHERE id = %s", (TRACE_AFTER_ALERT, cur["id"])
                    )
            elif not notified and not quiet and reasons:
                # Held back by maintenance or mute, and still failing now that it's over.
                notified = _alert(c, cur, s, reason, ts, send=True)
        elif state == "alert":
            # Only announce a recovery if the alert itself was announced.
            _recovery(c, cur, s, ts - (since or ts), ts, send=notified and not quiet)
            state, since, notified, acked_at, acked_by = "ok", ts, False, None, None
        elif state == "unknown" and not reasons:
            state, since = "ok", ts

        c.execute(
            """UPDATE monitors SET state=%s, fail_count=%s, state_since=%s, alert_notified=%s,
                      acked_at=%s, acked_by=%s, last_check=greatest(last_check, %s), last_median=%s, last_loss=%s
               WHERE id=%s""",
            (state, probe_fails, since, notified, acked_at, acked_by, ts, s["median"], s["loss"], cur["id"]),
        )
    return stored


def path_of(hops: list[dict]) -> list[str]:
    """The route as the hosts in hop order; hops that didn't answer are left out, as they vary round to round."""
    return [h["host"] for h in sorted(hops, key=lambda h: h["hop"]) if h.get("host") and h["host"] != UNKNOWN_HOP]


def _track_path(c, m: dict, probe_id: int, ps: dict | None, hops: list[dict]) -> None:
    """Notice a route change. A new path is reported once it is seen twice in a row, so a path that
    flips between load-balanced routes every round doesn't fill the events."""
    path = path_of(hops)
    if not path:
        return
    known, pending = (ps or {}).get("path"), (ps or {}).get("pending_path")
    if known is None or path == known:
        new_known, new_pending = path, None
    elif path == pending:
        new_known, new_pending = path, None
        changed = _route_change(known, path)
        if len(m["probe_ids"]) > 1:
            name = c.execute("SELECT name FROM probes WHERE id = %s", (probe_id,)).fetchone()
            changed = _("{change} (seen from {probes})", change=changed, probes=name["name"] if name else probe_id)
        _event(c, m["id"], "route", changed)
    else:
        new_known, new_pending = known, path
    c.execute(
        """INSERT INTO monitor_probe_state (monitor_id, probe_id, path, pending_path) VALUES (%s, %s, %s, %s)
           ON CONFLICT (monitor_id, probe_id) DO UPDATE
           SET path = EXCLUDED.path, pending_path = EXCLUDED.pending_path""",
        (m["id"], probe_id, new_known, new_pending),
    )


def _route_change(old: list[str], new: list[str]) -> str:
    """'route changed at hop 3: 10.0.0.1 → 10.9.9.1 (5 hops, was 6)', from the first place the two differ."""
    i = next((i for i, (a, b) in enumerate(zip(old, new, strict=False)) if a != b), min(len(old), len(new)))
    was = old[i] if i < len(old) else "–"
    now = new[i] if i < len(new) else "–"
    msg = _("route changed at hop {n}: {old} → {new}", n=i + 1, old=was, new=now)
    if len(old) != len(new):
        msg += " " + _("({n} hops, was {was})", n=len(new), was=len(old))
    return msg


def end_traces(c) -> None:
    """Ping monitors whose traceroute time is over go back to plain ping. Checked first: the UPDATE would make
    every probe reload its config even when it changes no row."""
    if c.execute("SELECT 1 FROM monitors WHERE trace_until <= now() LIMIT 1").fetchone():
        c.execute("UPDATE monitors SET trace_until = NULL WHERE trace_until <= now()")


def _event(c, monitor_id: int, kind: str, message: str) -> int:
    return c.execute(
        "INSERT INTO events (monitor_id, kind, message) VALUES (%s,%s,%s) RETURNING id",
        (monitor_id, kind, message),
    ).fetchone()["id"]


def _recipients(m) -> list[str]:
    return parse_recipients(m["notify_emails"]) if m["alerts_enabled"] else []


def notify(
    c,
    m: dict,
    event: str,
    subject: str,
    body: str,
    eid: int,
    ts: datetime,
    message: str,
    emails: list[str],
    to: list[dict] | None = None,
):
    """Queue a notification for the monitor's own email list and for every channel that wants it.
    With ``to``, it goes to those channels only (an escalation)."""
    payload = {
        "event": event,
        "time": ts.isoformat(),
        "message": message,
        "subject": subject,
        "monitor": {
            "id": m["id"],
            "name": m["name"],
            "target": display_target(m),
            "tags": list(m.get("tags") or []),
            "url": monitor_url(m["id"]),
        },
    }
    outbox.enqueue(c, emails, subject, body, eid, payload=payload)
    for ch in channels.for_monitor(c, m) if to is None else to:
        outbox.enqueue(c, [], subject, body, eid, channel=ch, payload=payload)


def _lines(rows: list[tuple[str, object]]) -> str:
    """Aligned 'Label:  value' lines for plain-text emails."""
    labels = [f"{label}:" for label, _v in rows]
    width = max(len(x) for x in labels) + 2
    return "".join(f"{label.ljust(width)}{value}\n" for label, (_l, value) in zip(labels, rows, strict=False))


def _alert(c, m, s, reason, ts, send: bool) -> bool:
    """Record an alert, and notify unless ``send`` is false. Returns whether anything was queued."""
    eid = _event(c, m["id"], "alert", reason)
    if not (send and m["alerts_enabled"]):
        return False
    subject = _("[Ping Observe] ALERT {name} ({host}): {reason}", name=m["name"], host=display_target(m), reason=reason)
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
                (_("Target"), display_target(m)),
                (_("Time"), local(ts)),
                (_("Problem"), reason),
                (_("Last round"), last),
            ]
        )
        + f"\n{monitor_url(m['id'])}\n"
    )
    notify(c, m, "alert", subject, body, eid, ts, reason, _recipients(m))
    return True


def _recovery(c, m, s, duration, ts, send: bool) -> None:
    mins = int(duration.total_seconds() // 60)
    message = _("recovered after {mins} min", mins=mins)
    eid = _event(c, m["id"], "recovery", message)
    if not (send and m["alerts_enabled"]):
        return
    subject = _(
        "[Ping Observe] RECOVERED {name} ({host}) after {mins} min", name=m["name"], host=display_target(m), mins=mins
    )
    status = _("OK again – loss {loss}%, median {median}", loss=f"{s['loss']:.0f}", median=fmt_ms(s["median"]))
    body = (
        _lines(
            [
                (_("Monitor"), m["name"]),
                (_("Target"), display_target(m)),
                (_("Time"), local(ts)),
                (_("Status"), status),
            ]
        )
        + f"\n{monitor_url(m['id'])}\n"
    )
    notify(c, m, "recovery", subject, body, eid, ts, message, _recipients(m))
    if escalated := channels.escalated_for(c, m["id"], m["state_since"]):
        notify(c, m, "recovery", subject, body, eid, ts, message, [], to=escalated)


# --------------------------------------------------------------------------- #
# Escalation: alerts nobody acknowledged
# --------------------------------------------------------------------------- #
def escalate(c) -> int:
    """Send alerts still open and unacknowledged after a channel's ``escalate_after_min`` to that channel,
    once per alert. Alerts that weren't announced (muted, maintenance, alerts off) don't escalate, and
    neither do monitors muted or in maintenance now. Returns how many escalations were sent."""
    sent = 0
    windows = None
    for ch in c.execute(
        "SELECT * FROM channels WHERE enabled AND escalate_after_min IS NOT NULL ORDER BY id"
    ).fetchall():
        due = c.execute(
            f"""SELECT m.* FROM monitors m, channels ch
                WHERE ch.id = %s AND m.state = 'alert' AND m.alert_notified AND m.alerts_enabled
                  AND m.acked_at IS NULL AND (m.muted_until IS NULL OR m.muted_until <= now())
                  AND m.state_since <= now() - make_interval(mins => ch.escalate_after_min)
                  AND {channels.ROUTED}
                  AND NOT EXISTS (SELECT 1 FROM escalations e
                                  WHERE e.monitor_id = m.id AND e.channel_id = ch.id AND e.alert_since = m.state_since)
                ORDER BY m.id
                FOR UPDATE OF m SKIP LOCKED""",
            (ch["id"],),
        ).fetchall()
        for m in due:
            windows = maintenance.load(c) if windows is None else windows
            now = c.execute("SELECT now()").fetchone()["now"]
            if maintenance.covering(windows, m, now) is not None:
                continue
            c.execute(
                "INSERT INTO escalations (monitor_id, channel_id, alert_since) VALUES (%s, %s, %s)",
                (m["id"], ch["id"], m["state_since"]),
            )
            last = c.execute(
                "SELECT message FROM events WHERE monitor_id = %s AND kind = 'alert' ORDER BY time DESC LIMIT 1",
                (m["id"],),
            ).fetchone()
            reason = last["message"] if last else ""
            mins = ch["escalate_after_min"]
            message = _("not acknowledged after {mins} min, escalated to {channel}", mins=mins, channel=ch["name"])
            eid = _event(c, m["id"], "escalation", message)
            subject = _(
                "[Ping Observe] ESCALATED {name} ({host}): {reason} – not acknowledged for {mins} min",
                name=m["name"],
                host=display_target(m),
                reason=reason,
                mins=mins,
            )
            body = (
                _lines(
                    [
                        (_("Monitor"), m["name"]),
                        (_("Target"), display_target(m)),
                        (_("Alert since"), local(m["state_since"])),
                        (_("Problem"), reason),
                    ]
                )
                + "\n"
                + _("Nobody has acknowledged this alert yet.")
                + f"\n{monitor_url(m['id'])}\n"
            )
            notify(c, m, "escalation", subject, body, eid, now, message, [], to=[ch])
            sent += 1
    return sent


# --------------------------------------------------------------------------- #
# Quick watch: summary when the window ends
# --------------------------------------------------------------------------- #
def build_summaries() -> int:
    """Write the summary of every quick watch that has ended. Returns how many were written."""
    n = 0
    with db.conn() as c:
        with c.transaction():
            done = c.execute(
                """SELECT * FROM monitors
                   WHERE mode = 'scheduled' AND enabled AND NOT summary_sent
                     AND ends_at <= now() - %s
                   FOR UPDATE SKIP LOCKED""",
                (SUMMARY_GRACE,),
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
                    "[Ping Observe] Summary {name} ({host}): {verdict}",
                    name=m["name"],
                    host=display_target(m),
                    verdict=verdict,
                )
                body = (
                    _("Monitoring window finished.")
                    + "\n\n"
                    + _lines(
                        [
                            (_("Monitor"), m["name"]),
                            (_("Target"), display_target(m)),
                            (_("Window"), f"{local(m['starts_at'])} → {local(m['ends_at'])}"),
                        ]
                    )
                    + f"\n{verdict}\n\n{stats}\n"
                    + _("Graph")
                    + f": {monitor_url(m['id'])}\n"
                )
                if m["share_in_summary"]:
                    link = share.create(c, m, "window", 30, True, "", m["created_by"])
                    body += _("Graph without logging in (valid 30 days)") + f": {link}\n"
                notify(c, m, "summary", subject, body, eid, m["ends_at"], verdict, parse_recipients(m["notify_emails"]))
                n += 1
    return n
