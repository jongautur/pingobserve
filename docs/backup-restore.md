# Backup and restore

All state lives in PostgreSQL: monitors, users, measurements, rollups, status pages, the outbox and
the audit log. The web, core and probe containers keep nothing, apart from a probe's optional buffer
file. Back up the database and your `.env` (it holds `SECRET_KEY`; without the same key, sessions,
the built-in probe's token and share links made before stop working).

## Backup

TimescaleDB needs `pg_dump` from the same major PostgreSQL version as the server, which the database
container has:

```bash
docker compose exec -T db pg_dump -U pingobserve -Fc pingobserve > pingobserve-$(date +%F).dump
```

`pg_dump` warns about "circular foreign-key constraints" on `continuous_agg`: that is TimescaleDB's
own catalog, the warning is harmless and the dump restores fine as shown below.

Run it daily from cron or a systemd timer, and keep copies off the host. A dump of a large install
is mostly measurements. Raw rounds expire after `RAW_RETENTION_DAYS`, and the compressed rollups
stay small.

## Restore

Restore into a fresh database with the same TimescaleDB version:

```bash
docker compose up -d db
docker compose exec -T db psql -U pingobserve -d postgres -c 'DROP DATABASE IF EXISTS pingobserve'
docker compose exec -T db psql -U pingobserve -d postgres -c 'CREATE DATABASE pingobserve'
docker compose exec -T db psql -U pingobserve -d pingobserve -c 'SELECT timescaledb_pre_restore()'
docker compose exec -T db pg_restore -U pingobserve -d pingobserve --no-owner < pingobserve-2026-12-19.dump
docker compose exec -T db psql -U pingobserve -d pingobserve -c 'SELECT timescaledb_post_restore()'
docker compose up -d
```

At startup the app checks the schema version, applies any newer migrations and re-applies the
retention, compression and rollup policies from `.env`.

## Point-in-time recovery

For continuous backups use a WAL archiving tool such as pgBackRest or WAL-G against the database
container's volume, as for any PostgreSQL. Nothing about Ping Observe needs special handling.
