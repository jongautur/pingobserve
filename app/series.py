# SPDX-License-Identifier: AGPL-3.0-or-later
"""Graph data: picks raw rounds or a rollup, depending on the range and how old it is.

Short recent ranges read raw rounds. Longer ranges, and anything older than the raw retention,
read the 5-minute, 1-hour or 1-day rollups (migrations/0002_rollups.sql), so a year-long graph
reads a few hundred rows instead of half a million.
"""

from dataclasses import dataclass
from datetime import UTC, datetime, timedelta

from . import maintenance
from .config import settings
from .db import ROLLUP_5M_MIN_DAYS

COLS = ["t", "min", "p10", "p25", "median", "p75", "p90", "max", "loss"]


@dataclass(frozen=True)
class Source:
    table: str
    granularity: timedelta  # zero for raw rounds
    keep_days: int


def sources() -> list[Source]:
    """Data sources from finest to coarsest, with how long each is kept (see db.sync_policies)."""
    raw = settings.raw_retention_days
    rollups = max(ROLLUP_5M_MIN_DAYS, settings.rollup_retention_days)
    return [
        Source("measurements", timedelta(0), raw),
        Source("measurements_5m", timedelta(minutes=5), max(ROLLUP_5M_MIN_DAYS, raw)),
        Source("measurements_1h", timedelta(hours=1), rollups),
        Source("measurements_1d", timedelta(days=1), rollups),
    ]


def choose(start: datetime, now: datetime, bucket: timedelta | None) -> tuple[Source, timedelta | None]:
    """Pick the cheapest source that still has data back to ``start`` at the wanted bucket size.

    Returns the source and the bucket to group by (None = every raw round)."""
    wanted = bucket or timedelta(0)
    covering = [s for s in sources() if start >= now - timedelta(days=s.keep_days)]
    if not covering:  # older than everything we keep: the coarsest rollup is the best there is
        covering = sources()[-1:]
    fine_enough = [s for s in covering if s.granularity <= wanted]
    if fine_enough:
        src = fine_enough[-1]
        return src, bucket
    src = covering[0]  # the wanted detail has expired: use the finest data still kept
    return src, src.granularity


def query(c, monitor_id: int, probe_id: int, start: datetime, end: datetime, now: datetime, bucket):
    """Return (source, bucket, rows, stats) for one monitor and probe between start and end."""
    src, bucket = choose(start, now, bucket)
    args = {"m": monitor_id, "p": probe_id, "s": start, "e": end, "b": bucket}

    if src.granularity == timedelta(0):
        where = "monitor_id = %(m)s AND probe_id = %(p)s AND time >= %(s)s AND time <= %(e)s"
        if bucket:
            rows = c.execute(
                f"""SELECT extract(epoch FROM time_bucket(%(b)s, time))::float AS t,
                           min(min) AS min, avg(p10) AS p10, avg(p25) AS p25, avg(median) AS median,
                           avg(p75) AS p75, avg(p90) AS p90, max(max) AS max, avg(loss) AS loss
                    FROM measurements WHERE {where} GROUP BY 1 ORDER BY 1""",
                args,
            ).fetchall()
        else:
            rows = c.execute(
                f"""SELECT extract(epoch FROM time)::float AS t, min, p10, p25, median, p75, p90, max, loss
                    FROM measurements WHERE {where} ORDER BY time""",
                args,
            ).fetchall()
        stats = c.execute(
            f"""SELECT count(*) AS rounds, avg(median) AS avg_median, min(min) AS best, max(max) AS worst,
                       avg(loss) AS avg_loss, count(*) FILTER (WHERE loss > 0) AS rounds_with_loss,
                       100.0 * count(*) FILTER (WHERE ok) / nullif(count(ok), 0) AS uptime
                FROM measurements WHERE {where}""",
            args,
        ).fetchone()
    else:
        # A rollup bucket is included if it starts inside the range (rounded down to its own size).
        args["g"] = src.granularity
        where = (
            "monitor_id = %(m)s AND probe_id = %(p)s AND bucket >= time_bucket(%(g)s, %(s)s::timestamptz)"
            " AND bucket <= %(e)s"
        )
        rows = c.execute(
            f"""SELECT extract(epoch FROM time_bucket(%(b)s, bucket))::float AS t,
                       min(min) AS min,
                       sum(sum_p10) / nullif(sum(n), 0) AS p10,
                       sum(sum_p25) / nullif(sum(n), 0) AS p25,
                       sum(sum_median) / nullif(sum(n), 0) AS median,
                       sum(sum_p75) / nullif(sum(n), 0) AS p75,
                       sum(sum_p90) / nullif(sum(n), 0) AS p90,
                       max(max) AS max,
                       sum(sum_loss) / nullif(sum(rounds), 0) AS loss
                FROM {src.table} WHERE {where} GROUP BY 1 ORDER BY 1""",
            args,
        ).fetchall()
        stats = c.execute(
            f"""SELECT coalesce(sum(rounds), 0)::bigint AS rounds,
                       sum(sum_median) / nullif(sum(n), 0) AS avg_median,
                       min(min) AS best, max(max) AS worst,
                       sum(sum_loss) / nullif(sum(rounds), 0) AS avg_loss,
                       coalesce(sum(loss_rounds), 0)::bigint AS rounds_with_loss,
                       100.0 * sum(ok_rounds) / nullif(sum(rated_rounds), 0) AS uptime
                FROM {src.table} WHERE {where}""",
            args,
        ).fetchone()
    return src, bucket, rows, stats


RANGES = {  # range -> (span, bucket to group by; None = every round)
    "1h": (timedelta(hours=1), None),
    "3h": (timedelta(hours=3), None),
    "12h": (timedelta(hours=12), None),
    "24h": (timedelta(hours=24), timedelta(minutes=2)),
    "7d": (timedelta(days=7), timedelta(minutes=15)),
    "30d": (timedelta(days=30), timedelta(hours=1)),
    "1y": (timedelta(days=365), timedelta(days=1)),
}


def bucket_for(span: timedelta) -> timedelta | None:
    for delta, bucket in RANGES.values():
        if span <= delta:
            return bucket
    return timedelta(days=1)


def payload(c, m: dict, range_: str, probe_id: int = 1, period: tuple | None = None, allowed=None) -> dict:
    """Graph JSON for one monitor.

    ``range_`` is one of RANGES or "window" (a quick watch's window). ``period`` forces a fixed
    (start, end), as for a share link of a past window; ``allowed`` limits which ranges may be asked for."""
    now = datetime.now(UTC)
    if period:
        start, end = period[0], min(period[1], now)
        end = max(end, start + timedelta(minutes=5))
        bucket = bucket_for(end - start)
    elif range_ == "window" and m["starts_at"]:
        start, end = m["starts_at"], min(m["ends_at"] or now, now)
        end = max(end, start + timedelta(minutes=5))
        bucket = bucket_for(end - start)
    else:
        if range_ not in RANGES or (allowed is not None and range_ not in allowed):
            range_ = "3h"
        delta, bucket = RANGES[range_]
        start, end = now - delta, now

    src, bucket, rows, stats = query(c, m["id"], probe_id, start, end, now, bucket)
    return {
        "start": start.timestamp(),
        "end": end.timestamp(),
        "bucket": int(bucket.total_seconds()) if bucket else None,
        "source": src.table,
        "data": {k: [r[k] for r in rows] for k in COLS},
        "stats": stats,
        "maintenance": maintenance.intervals_for(c, m, start, end),
    }
