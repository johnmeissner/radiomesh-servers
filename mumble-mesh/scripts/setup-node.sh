#!/bin/sh
# Sets up THIS host as a mesh node. Needs only Docker (with compose).
#
#   first node:  scripts/setup-node.sh --name rn1 --first [options] [--up]
#   later nodes: MESH_SECRET=... scripts/setup-node.sh --name rn4 --seed 100.92.10.1 [options] [--up]
#
# Options are passed to the setup container (scripts/setup-node.sh --help).
# Secrets come from the environment: MESH_SECRET, NB_SETUP_KEY,
# CLOUDFLARE_API_TOKEN, CLOUDFLARE_ZONE_ID, ACME_EMAIL, ACME_SERVER,
# MUMBLE_SERVER_PASSWORD, NB_MANAGEMENT_URL.
set -eu
cd "$(dirname "$0")/.."
up=0
for a in "$@"; do [ "$a" = "--up" ] && up=1; done
# drop --up before handing the arguments to the container
n=$#
while [ "$n" -gt 0 ]; do
  a=$1; shift; n=$((n - 1))
  [ "$a" = "--up" ] || set -- "$@" "$a"
done
HOST_UID=$(id -u) HOST_GID=$(id -g) docker compose -f setup.compose.yml run --rm --build setup "$@"
if [ "$up" -eq 1 ]; then
  docker compose up -d --build
  echo "started. check with: docker compose exec dns-sync python -m meshagent status"
fi
