#!/bin/sh
# This node's view of the mesh: members, health, votes, rooms, bridge links.
# Needs only Docker on the host.
cd "$(dirname "$0")/.."
docker compose exec -T dns-sync python -m meshagent status
echo "bridge links:"
docker compose exec -T bridge python -c '
import json; st = json.load(open("/tmp/bridge-status.json"))
for room, c in st["channels"].items():
    peers = ", ".join(f"{p}:{\"ok\" if ok else \"--\"}" for p, ok in sorted(c["tx"].items()))
    print(f"  {room:<16} local {\"ok\" if c[\"rx\"] else \"--\"}  peers {peers or \"none\"}  here: {\", \".join(c[\"local_users\"]) or \"-\"}")
'
