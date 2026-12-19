# Upgrading

Ping Observe applies database migrations by itself at startup, under a lock, one transaction each. To
upgrade, pull the new image and restart. With `deploy/` the timer does this and rolls back when the
new version fails its health check.

- Take a backup first ([backup-restore.md](backup-restore.md)). A migration can't be undone by
  starting the old image again: an older version refuses a database from a newer version.
- Upgrade web and core together. Probes can be upgraded later: the probe API is versioned
  (`/api/probe/v1`), and older probes keep working against a newer server.
- Run several web processes behind a load balancer to upgrade without a gap. Probes buffer results
  while the server restarts, so no rounds are lost either way.

## 0.3 → 0.4

0.4 starts from an empty database. There is no upgrade path from 0.3: start 0.4 against a new
database (or drop the old one) and add monitors again. **Monitors → Import** helps there: it reads a
CSV or a SmokePing `Targets` file.

Changes to your setup:

- The `worker` service is replaced by `core` and `probe` (see `docker-compose.yml` or
  `deploy/compose.yaml`).
- `RETENTION_DAYS` is now `RAW_RETENTION_DAYS`, default 30 days. Longer ranges come from rollups
  kept `ROLLUP_RETENTION_DAYS` (default 730).
- New, optional: `COMPRESS_AFTER_DAYS`, `PROBE_BUFFER`, `PROBE_BUFFER_FILE`, `AUDIT_RETENTION_DAYS`.
