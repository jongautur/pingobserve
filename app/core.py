# SPDX-License-Identifier: AGPL-3.0-or-later
"""Core process: delivers notifications, writes quick-watch summaries, cleans up.

Run with:  python -m app core

Several copies can run; one is the leader and does the work, the others wait as hot standbys.
Leadership is a Postgres advisory lock held on a dedicated connection: if the leader dies or
loses its database connection, the lock is released and a standby takes over within seconds.
"""

import logging
import time

import psycopg

from . import alerts, db, outbox
from .config import settings

log = logging.getLogger("pingobserve.core")

LEADER_LOCK = 4243
TICK_SECONDS = 2
STANDBY_RETRY_SECONDS = 5
HOUSEKEEPING_SECONDS = 3600


class Core:
    def __init__(self):
        self.last_housekeeping = 0.0

    def tick(self) -> None:
        """One round of duties. Each duty is safe to run concurrently, the lock just avoids double work."""
        alerts.build_summaries()
        while outbox.deliver_due(db.conn) == outbox.BATCH:
            pass  # a full batch means there may be more waiting
        if time.monotonic() - self.last_housekeeping >= HOUSEKEEPING_SECONDS:
            self.last_housekeeping = time.monotonic()
            removed = outbox.cleanup(db.conn)
            if removed:
                log.info("Removed %d old notification(s) from the outbox", removed)

    def lead(self, lock_conn: psycopg.Connection) -> None:
        """Do the work for as long as the leader lock's connection is alive."""
        log.info("This core process is now the leader")
        while True:
            lock_conn.execute("SELECT 1")  # raises if the connection, and with it the lock, is gone
            try:
                self.tick()
            except Exception:  # noqa: BLE001 – one bad tick must not stop the leader
                log.exception("Core tick failed")
            time.sleep(TICK_SECONDS)

    def run(self) -> None:
        log.info("Core started")
        while True:
            try:
                with psycopg.connect(settings.database_url, autocommit=True) as lock_conn:
                    got = lock_conn.execute("SELECT pg_try_advisory_lock(%s)", (LEADER_LOCK,)).fetchone()[0]
                    if got:
                        self.lead(lock_conn)
                    else:
                        log.debug("Another core process is the leader; standing by")
            except psycopg.OperationalError:
                log.exception("Lost the database connection; trying again")
            time.sleep(STANDBY_RETRY_SECONDS)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    db.init_pool()
    db.init_schema()
    Core().run()
