#!/usr/bin/env bash
# Manual-certificate mode only (the acme profile doesn't need this).
# Copies certs/ to every other node over NetBird. Needs ssh + rsync here.
#   scripts/push-certs.sh [ssh-user] [remote-project-dir]
# Reads node names and NetBird IPs from the live member list.
set -euo pipefail
cd "$(dirname "$0")/.."
USER_AT="${1:-root}"
REMOTE_DIR="${2:-/opt/radiomesh-servers/mumble-mesh}"
SELF="$(grep -E '^NODE_NAME=' .env | cut -d= -f2)"
docker compose exec -T dns-sync python -m meshagent members | awk -v self="$SELF" \
  'NR > 1 && $2 == "member" && $1 != self {print $1, $3}' | while read -r name ip; do
  echo "==> $name ($ip)"
  rsync -a certs/ "${USER_AT}@${ip}:${REMOTE_DIR}/certs/"
  ssh "${USER_AT}@${ip}" "cd ${REMOTE_DIR} && docker compose restart mumble"
done
