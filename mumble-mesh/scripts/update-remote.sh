#!/bin/sh
# Updates nodes from your workstation, one at a time: on each, pulls the latest
# code from git and restarts what changed (scripts/update.sh). Stops at the first
# node that fails, so a bad change never reaches the rest of the mesh.
#
#   scripts/update-remote.sh root@node1 root@node2 root@node3
#
# REMOTE_DIR: the node's project folder (default /opt/radiomesh-servers/mumble-mesh).
set -eu
[ $# -ge 1 ] || { sed -n '2,8p' "$0"; exit 1; }
REMOTE_DIR=${REMOTE_DIR:-/opt/radiomesh-servers/mumble-mesh}
for target in "$@"; do
  echo "==================== $target"
  if ! ssh "$target" "cd '$REMOTE_DIR' && sh scripts/update.sh"; then
    echo "update failed on $target; stopping here (later nodes untouched)" >&2
    exit 1
  fi
  sleep "${PAUSE:-20}"   # let the node rejoin gossip/bridges before the next one
done
echo "all nodes updated"
