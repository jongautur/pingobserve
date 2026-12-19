#!/usr/bin/env bash
# Pull-based deployment, run on the production host (see deploy/README.md).
#
#   deploy.sh             deploy the newest image from main, if it is new
#   deploy.sh <git-sha>   deploy that build and stay on it (rollback)
#   deploy.sh --unpin     follow main again
set -euo pipefail

cd "$(dirname "$(readlink -f "$0")")"
image=${PINGOBSERVE_IMAGE:-ghcr.io/jongautur/pingobserve}
export PINGOBSERVE_IMAGE=$image

exec 9>.lock
flock -n 9 || exit 0

read_state() { cat "$1" 2>/dev/null || true; }
log() { echo "deploy: $*"; }

target=${1:-}
if [[ $target == --unpin ]]; then
  rm -f .pinned .failed
  target=
fi

if [[ -n $target ]]; then
  [[ $target =~ ^[0-9a-f]{40}$ ]] || { log "expected a full 40-character commit SHA"; exit 2; }
else
  [[ -e .pinned ]] && exit 0
  docker pull --quiet "$image:latest" >/dev/null
  target=$(docker image inspect \
    --format '{{index .Config.Labels "org.opencontainers.image.revision"}}' "$image:latest")
  [[ $target =~ ^[0-9a-f]{40}$ ]] || { log "latest image carries no commit SHA"; exit 1; }
  [[ $target == "$(read_state .deployed)" ]] && exit 0
  # Do not retry a build that already failed here; a newer one will be tried.
  [[ $target == "$(read_state .failed)" ]] && exit 0
fi

previous=$(read_state .deployed)
export PINGOBSERVE_TAG=$target
log "deploying $target (current: ${previous:-none})"
docker compose pull --quiet web core probe

ready() {
  PINGOBSERVE_TAG=$1 docker compose up --detach --wait --wait-timeout 120 web core probe
}

fail() {
  log "FAILED: $1"
  echo "$target" >.failed
  if [[ -n $previous && $previous != "$target" ]]; then
    log "restoring $previous"
    ready "$previous" || log "ROLLBACK FAILED: manual action needed"
  fi
  exit 1
}

# The app updates its schema on startup, so dump the database first.
if [[ -n $(docker compose ps --quiet --status running db 2>/dev/null) ]]; then
  mkdir -p -m 700 backups
  (umask 077; docker compose exec -T db pg_dump -U pingobserve -Fc pingobserve \
    >"backups/before-$target.dump") || fail "database dump"
  # shellcheck disable=SC2012 # names are our own and contain no spaces
  ls -t backups/*.dump | tail -n +6 | xargs -r rm --
fi

ready "$target" || fail "health check"

echo "$target" >.deployed
rm -f .failed
if [[ -n ${1:-} && ${1:-} != --unpin ]]; then touch .pinned; fi
log "OK: $target is live"
