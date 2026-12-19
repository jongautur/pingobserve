#!/usr/bin/env python3
# SPDX-License-Identifier: AGPL-3.0-or-later
"""Load test: how fast the server stores and evaluates rounds, and answers graphs over long ranges.

Creates a throwaway database next to DATABASE_URL (it needs the right to create databases),
adds MONITORS monitors, sends ROUNDS rounds for each through the probe API in batches like a probe
does, then reads 30-day and 1-year graphs. Exits non-zero if ingest is slower than --min-rate.

    DATABASE_URL=postgresql://postgres:ci@localhost:5432/postgres python scripts/loadtest.py --monitors 2000
"""

import argparse
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta

import psycopg
from psycopg.conninfo import conninfo_to_dict, make_conninfo

sys.path.insert(0, os.path.join(os.path.dirname(__file__), ".."))


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--monitors", type=int, default=2000)
    ap.add_argument("--rounds", type=int, default=20, help="rounds per monitor")
    ap.add_argument("--pings", type=int, default=20)
    ap.add_argument("--batch", type=int, default=1000)
    ap.add_argument("--min-rate", type=float, default=0, help="fail below this many rounds/s")
    args = ap.parse_args()
    logging.basicConfig(level=logging.WARNING)
    logging.getLogger("httpx").setLevel(logging.WARNING)

    admin_url = os.environ["DATABASE_URL"]
    name = f"po_load_{uuid.uuid4().hex[:8]}"
    with psycopg.connect(admin_url, autocommit=True) as c:
        c.execute(f'CREATE DATABASE "{name}"')
    url = make_conninfo(**{**conninfo_to_dict(admin_url), "dbname": name})
    os.environ["DATABASE_URL"] = url
    try:
        return run(args, url)
    finally:
        with psycopg.connect(admin_url, autocommit=True) as c:
            c.execute(f'DROP DATABASE "{name}" WITH (FORCE)')


def run(args, url: str) -> int:
    from fastapi.testclient import TestClient

    from app import db
    from app.config import settings
    from app.main import app
    from app.security import local_probe_token

    settings.database_url = url
    db.init_pool()
    db.init_schema()
    with db.conn() as c:
        with c.cursor() as cur:
            cur.executemany(
                "INSERT INTO monitors (name, host, probe, interval_s, pings, loss_threshold, consecutive) "
                "VALUES (%s, %s, 'ping', 60, %s, 10, 3)",
                [
                    (f"m{i}", f"10.{i // 65536 % 256}.{i // 256 % 256}.{i % 256}", args.pings)
                    for i in range(args.monitors)
                ],  # fmt: skip
            )
        ids = [r["id"] for r in c.execute("SELECT id FROM monitors ORDER BY id")]

    start = datetime.now(UTC) - timedelta(minutes=args.rounds + 1)
    rounds = []
    for k in range(args.rounds):
        t = (start + timedelta(minutes=k)).isoformat()
        for i, mid in enumerate(ids):
            bad = (i + k) % 50 == 0  # a few failing rounds, so alerts are evaluated too
            rtts = [None] * args.pings if bad else [10.0 + (j % 7) for j in range(args.pings)]
            rounds.append({"monitor_id": mid, "time": t, "sent": args.pings, "rtts": rtts})

    headers = {"Authorization": f"Bearer {local_probe_token(settings.secret_key)}"}
    with TestClient(app) as client:
        t0 = time.perf_counter()
        for i in range(0, len(rounds), args.batch):
            r = client.post("/api/probe/v1/results", json={"rounds": rounds[i : i + args.batch]}, headers=headers)
            r.raise_for_status()
        elapsed = time.perf_counter() - t0
        rate = len(rounds) / elapsed
        print(f"ingest: {len(rounds)} rounds for {len(ids)} monitors in {elapsed:.1f}s = {rate:.0f} rounds/s")
        print(f"        = {rate * 60:.0f} monitors at one round a minute, per web process")

        from app import series

        for rng in ("3h", "30d", "1y"):
            t0 = time.perf_counter()
            with db.conn() as c:
                for mid in ids[:50]:
                    m = c.execute("SELECT * FROM monitors WHERE id = %s", (mid,)).fetchone()
                    series.payload(c, m, rng)
            print(f"graph {rng:>3}: {(time.perf_counter() - t0) / 50 * 1000:.1f} ms each")
    db.pool.close()
    if args.min_rate and rate < args.min_rate:
        print(f"FAIL: below {args.min_rate:.0f} rounds/s")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
