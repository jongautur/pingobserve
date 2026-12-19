# SPDX-License-Identifier: AGPL-3.0-or-later
"""Versioned schema migrations.

Migrations are numbered SQL files in app/migrations (``0001_baseline.sql``, ``0002_...``).
Each one runs once, in its own transaction, in order. Applied versions are recorded in
``schema_migrations`` together with a checksum of the file.

Rules for writing migrations:
- Never edit a migration that has been released; add a new one.
- One migration = one transaction, so a failed migration leaves nothing half-applied.

Run from the web and core processes at startup; a Postgres advisory lock makes sure only one
process migrates at a time. ``python -m app.migrate`` runs them on their own.
"""

import hashlib
import logging
import re
from dataclasses import dataclass
from pathlib import Path

import psycopg

log = logging.getLogger(__name__)

MIGRATIONS_DIR = Path(__file__).parent / "migrations"
LOCK_ID = 4242  # pg advisory lock shared by every process that changes the schema
_NAME = re.compile(r"^(\d{4})_([a-z0-9_]+)\.sql$")


class MigrationError(RuntimeError):
    pass


@dataclass(frozen=True)
class Migration:
    version: int
    name: str
    sql: str

    @property
    def checksum(self) -> str:
        return hashlib.sha256(self.sql.encode()).hexdigest()


def discover(directory: Path = MIGRATIONS_DIR) -> list[Migration]:
    found = []
    for path in sorted(directory.glob("*.sql")):
        m = _NAME.match(path.name)
        if not m:
            raise MigrationError(f"Badly named migration file: {path.name} (expected NNNN_name.sql)")
        found.append(Migration(int(m.group(1)), m.group(2), path.read_text()))
    versions = [m.version for m in found]
    if len(set(versions)) != len(versions):
        raise MigrationError("Two migration files share a version number")
    if versions != list(range(1, len(versions) + 1)):
        raise MigrationError(f"Migration versions must run 1, 2, 3… without gaps, found {versions}")
    return found


def _table_exists(c: psycopg.Connection, name: str) -> bool:
    return c.execute("SELECT to_regclass(%s) IS NOT NULL", (name,)).fetchone()[0]


def pending(c: psycopg.Connection, migrations: list[Migration]) -> list[Migration]:
    """Migrations not yet applied. Raises if the database can't be migrated by this code."""
    if not _table_exists(c, "schema_migrations"):
        if _table_exists(c, "monitors"):
            raise MigrationError(
                "This database was created by Ping Observe 0.3 or earlier, which 0.4 can't upgrade. "
                "Start 0.4 with an empty database (see CHANGELOG.md)."
            )
        c.execute(
            """CREATE TABLE schema_migrations (
                   version     INT PRIMARY KEY,
                   name        TEXT NOT NULL,
                   checksum    TEXT NOT NULL,
                   applied_at  TIMESTAMPTZ NOT NULL DEFAULT now()
               )"""
        )
    applied = {v: (n, cs) for v, n, cs in c.execute("SELECT version, name, checksum FROM schema_migrations")}
    known = {m.version: m for m in migrations}

    newer = sorted(v for v in applied if v not in known)
    if newer:
        raise MigrationError(
            f"The database has migration(s) {newer} that this version doesn't know about. "
            "It was used by a newer Ping Observe; downgrading isn't supported."
        )
    for v, (name, checksum) in applied.items():
        if known[v].checksum != checksum:
            log.warning("Migration %04d_%s was changed after it was applied; the change is ignored", v, name)
    return [m for m in migrations if m.version not in applied]


def migrate(database_url: str, migrations: list[Migration] | None = None) -> list[int]:
    """Apply pending migrations. Returns the versions applied (empty if up to date)."""
    migrations = discover() if migrations is None else migrations
    done = []
    with psycopg.connect(database_url, autocommit=True) as c:
        c.execute("SELECT pg_advisory_lock(%s)", (LOCK_ID,))
        try:
            for m in pending(c, migrations):
                log.info("Applying migration %04d_%s", m.version, m.name)
                try:
                    with c.transaction():
                        c.execute(m.sql)
                        c.execute(
                            "INSERT INTO schema_migrations (version, name, checksum) VALUES (%s, %s, %s)",
                            (m.version, m.name, m.checksum),
                        )
                except psycopg.Error as e:
                    raise MigrationError(f"Migration {m.version:04d}_{m.name} failed: {e}") from e
                done.append(m.version)
        finally:
            c.execute("SELECT pg_advisory_unlock(%s)", (LOCK_ID,))
    return done


def main() -> None:
    from .config import settings

    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    applied = migrate(settings.database_url)
    if applied:
        log.info("Applied %d migration(s)", len(applied))
    else:
        log.info("Database is up to date")


if __name__ == "__main__":
    main()
