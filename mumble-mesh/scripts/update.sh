#!/bin/sh
# Updates THIS node to the latest version in git and restarts what changed.
# Keeps .env, config/, certs/ and all Docker volumes (NetBird identity,
# Mumble database, certificates, members, rooms). Needs only Docker: uses the
# host's git if there is one, otherwise git in a throwaway container.
#
#   scripts/update.sh            # pull + rebuild + restart changed services
#   scripts/update.sh --no-pull  # just rebuild/restart from what's checked out
set -eu
cd "$(dirname "$0")/.."
repo=$(git rev-parse --show-toplevel 2>/dev/null || (cd .. && pwd))
if [ "${1:-}" != "--no-pull" ]; then
  echo "==> pulling latest code into $repo"
  if command -v git >/dev/null 2>&1; then
    git -C "$repo" pull --ff-only
  else
    docker run --rm -v "$repo:/git" -w /git alpine/git -c safe.directory=/git pull --ff-only
  fi
fi
echo "==> rebuilding and restarting changed services"
docker compose up -d --build --remove-orphans
sleep 5
docker compose exec -T dns-sync python -m meshagent status || true
