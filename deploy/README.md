# Deploying from the published image

CI publishes `ghcr.io/jongautur/pingobserve` on every push to `main` that passes the tests,
tagged with the commit SHA and `latest`. The image carries the commit in the
`org.opencontainers.image.revision` label.

The production host pulls on its own: a systemd timer runs `deploy.sh` every 2 minutes.
No GitHub runner, no inbound SSH, no registry secret on GitHub's side.

## Install

```bash
sudo mkdir -p /opt/pingobserve && sudo chown "$USER" /opt/pingobserve
cd /opt/pingobserve
# from a checkout of this repo:
cp deploy/compose.yaml deploy/deploy.sh .
cp deploy/env.example .env && chmod 600 .env   # fill in the secrets and BASE_URL
./deploy.sh                                    # first deploy, by hand

sudo cp deploy/pingobserve-deploy.service deploy/pingobserve-deploy.timer /etc/systemd/system/
# set User= in the service to a user in the docker group, then:
sudo systemctl daemon-reload
sudo systemctl enable --now pingobserve-deploy.timer
```

Put a reverse proxy with TLS in front of `APP_BIND:APP_PORT`. The app trusts `X-Forwarded-*`
headers from anyone who can reach that port, so only the proxy should be able to. Pass every path to the app:
with MCP on, OAuth uses `/.well-known/…`, `/register`, `/authorize`, `/token` and `/revoke` at the root.

## Operations

| What | How |
|---|---|
| Deploy log | `journalctl -u pingobserve-deploy` |
| App logs | `docker compose logs -f web core probe` |
| Running build | `cat .deployed` |
| Roll back | `./deploy.sh <full commit sha>` (pins that build) |
| Follow `main` again | `./deploy.sh --unpin` |
| Stop | `sudo systemctl disable --now pingobserve-deploy.timer && PINGOBSERVE_TAG=$(cat .deployed) docker compose down` |

Before each deploy, `deploy.sh` dumps the database to `backups/before-<sha>.dump` and keeps the newest 5.
Those dumps sit on the same disk as the database, so they are not a backup by themselves.
If the new build fails its health check, the previous one is started again and that SHA is not retried.
