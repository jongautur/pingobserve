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

## 0.6 → 0.7

Migrations add escalation and route tracking (0010) and OAuth for the MCP server (0011); nothing to do by
hand. With `MCP_ENABLED=true` and an `https://` `BASE_URL`, OAuth is on by default: if your reverse proxy
forwards only some paths, add `/.well-known/oauth-protected-resource`, `/.well-known/oauth-authorization-server`,
`/register`, `/authorize`, `/token` and `/revoke`, or set `MCP_OAUTH=false`. API tokens keep working either way.

## 0.3 → 0.4

0.4 starts from an empty database: there is no in-place upgrade. 0.4 refuses a 0.3 database at
startup **without changing it**, so pointing 0.4 at it by mistake does no harm: with `deploy/` the
health check fails and the previous build is started again.

What carries over: your continuous monitors, through a CSV export and **Monitors → Import**.
What doesn't: history, users (log in as `admin`/`admin` again, or with SSO), quick watches, and the
HTTP method, expected status, keyword and TLS settings of HTTP monitors (0.4's defaults apply).

### With `deploy/` (the systemd timer)

The host's `compose.yaml` and `deploy.sh` are copies from when it was installed, and 0.4 changes
both (`worker` becomes `core` and `probe`). Do the switch by hand, **before** 0.4 reaches `main`:

```bash
cd /opt/pingobserve

# 1. Stay on the running 0.3 build, so the timer doesn't try 0.4 by itself.
./deploy.sh "$(cat .deployed)"

# 2. Keep a full dump, off this host too.
PINGOBSERVE_TAG=$(cat .deployed) docker compose exec -T db pg_dump -U pingobserve -Fc pingobserve > pingobserve-0.3.dump

# 3. Export the monitors (scripts/export-0.3-monitors.sql from the repo).
PINGOBSERVE_TAG=$(cat .deployed) docker compose exec -T db psql -U pingobserve -d pingobserve -f - \
  < export-0.3-monitors.sql > monitors.csv
```

Then merge 0.4 to `main` and wait for CI to publish the image. Then:

```bash
# 4. Stop 0.3 and remove its database (you have the dump from step 2).
PINGOBSERVE_TAG=$(cat .deployed) docker compose down
docker volume rm pingobserve_dbdata

# 5. Take the 0.4 deployment files from the repo; .env stays.
cp ~/pingobserve/deploy/compose.yaml ~/pingobserve/deploy/deploy.sh .

# 6. Follow main again: this deploys the newest 0.4 build.
./deploy.sh --unpin
```

Log in, set the admin password, open **Monitors → Import**, paste `monitors.csv` and give the
monitors a tag such as `from-0.3`. Check the preview, then create them.

If something goes wrong, `./deploy.sh <0.3 commit sha>` with the old `compose.yaml` and `deploy.sh`
from git, and restoring `pingobserve-0.3.dump` ([backup-restore.md](backup-restore.md)), brings
0.3 back.

### Other setups

Export the monitors as in step 3 and keep a dump. Then start 0.4 against a new, empty database
and import the CSV.

Changes to your configuration:

- The `worker` service is replaced by `core` and `probe` (see `docker-compose.yml` or
  `deploy/compose.yaml`).
- `RETENTION_DAYS` is now `RAW_RETENTION_DAYS`, default 30 days. Longer ranges come from rollups
  kept `ROLLUP_RETENTION_DAYS` (default 730).
- New, optional: `COMPRESS_AFTER_DAYS`, `PROBE_BUFFER`, `PROBE_BUFFER_FILE`, `AUDIT_RETENTION_DAYS`.
