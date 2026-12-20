# SPDX-License-Identifier: AGPL-3.0-or-later
"""Database pool and startup setup: migrations, TimescaleDB policies, default admin."""

import logging
import secrets

from psycopg.rows import dict_row
from psycopg_pool import ConnectionPool

from .config import settings
from .migrate import LOCK_ID, migrate
from .security import hash_password, hash_token, local_probe_token

log = logging.getLogger(__name__)

pool: ConnectionPool | None = None

# Rollup levels: view, bucket size, how far back each refresh looks (late results from probes that
# were offline get picked up within this window), how often it refreshes.
ROLLUPS = [
    ("measurements_5m", "5 minutes", "3 days", "5 minutes"),
    ("measurements_1h", "1 hour", "4 days", "30 minutes"),
    ("measurements_1d", "1 day", "8 days", "6 hours"),
]
ROLLUP_5M_MIN_DAYS = 90  # 5-minute rollups are kept at least this long (and never shorter than raw data)


def init_pool() -> None:
    global pool
    if pool is None:
        pool = ConnectionPool(
            settings.database_url,
            min_size=1,
            max_size=10,
            kwargs={"row_factory": dict_row},
            open=True,
        )
        pool.wait(timeout=60)


def conn():
    if pool is None:
        raise RuntimeError("init_pool() not called")
    return pool.connection()


def sync_policies(c) -> None:
    """Apply refresh, compression and retention schedules from the current settings.

    Re-created on every start, so changing e.g. RAW_RETENTION_DAYS takes effect after a restart."""
    raw_days = settings.raw_retention_days
    keep = {
        "measurements": raw_days,
        "measurements_5m": max(ROLLUP_5M_MIN_DAYS, raw_days),
        "measurements_1h": max(ROLLUP_5M_MIN_DAYS, settings.rollup_retention_days),
        "measurements_1d": max(ROLLUP_5M_MIN_DAYS, settings.rollup_retention_days),
        "hops": raw_days,
    }
    compress = {
        "measurements": settings.compress_after_days,
        "measurements_5m": 7,
        "measurements_1h": 14,
        "measurements_1d": 30,
        "hops": settings.compress_after_days,
    }
    for rel in keep:
        c.execute("SELECT remove_retention_policy(%s, if_exists => TRUE)", (rel,))
        c.execute("SELECT remove_compression_policy(%s, if_exists => TRUE)", (rel,))
        c.execute(
            "SELECT add_retention_policy(%s, drop_after => make_interval(days => %s))",
            (rel, keep[rel]),
        )
        c.execute(
            "SELECT add_compression_policy(%s, compress_after => make_interval(days => %s))",
            (rel, compress[rel]),
        )
    for view, bucket, start_offset, every in ROLLUPS:
        c.execute("SELECT remove_continuous_aggregate_policy(%s, if_exists => TRUE)", (view,))
        c.execute(
            """SELECT add_continuous_aggregate_policy(%s, start_offset => %s::interval,
                      end_offset => %s::interval, schedule_interval => %s::interval)""",
            (view, start_offset, bucket, every),
        )


def seed_admin(c) -> None:
    n = c.execute("SELECT count(*) AS n FROM users").fetchone()["n"]
    if n == 0:
        password = settings.default_admin_password or secrets.token_urlsafe(12)
        c.execute(
            """INSERT INTO users (username, password_hash, is_admin, must_change_password)
               VALUES (%s, %s, TRUE, TRUE)""",
            (settings.default_admin_user, hash_password(password)),
        )
        if settings.default_admin_password:
            log.warning("Created the admin user '%s' with DEFAULT_ADMIN_PASSWORD – change it at first login",
                        settings.default_admin_user)  # fmt: skip
        else:
            log.warning("Created the admin user '%s' with the password %s – change it at first login",
                        settings.default_admin_user, password)  # fmt: skip


def init_schema() -> None:
    """Migrate the schema, apply storage policies and create the first admin.

    Safe to run from several processes at once: they take turns on an advisory lock."""
    migrate(settings.database_url)
    with conn() as c:
        with c.transaction():
            c.execute("SELECT pg_advisory_xact_lock(%s)", (LOCK_ID,))
            sync_policies(c)
            seed_admin(c)
            # The built-in probe's token follows SECRET_KEY (see security.local_probe_token).
            c.execute(
                "UPDATE probes SET token_hash = %s WHERE id = 1 AND token_hash IS DISTINCT FROM %s",
                (hash_token(local_probe_token(settings.secret_key)),) * 2,
            )
