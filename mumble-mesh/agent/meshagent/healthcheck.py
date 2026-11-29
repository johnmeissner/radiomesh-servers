"""Docker healthcheck: status file must be fresh, and the bridge must have its local RX bots."""
import json
import sys
import time


def main():
    what = sys.argv[2] if len(sys.argv) > 2 else "bridge"
    path = {"bridge": "/tmp/bridge-status.json", "dns-sync": "/tmp/dns-sync-status.json"}[what]
    try:
        with open(path) as f:
            st = json.load(f)
    except (OSError, ValueError):
        sys.exit(1)
    if time.time() - st["time"] > 60:
        sys.exit(1)
    if what == "bridge" and not all(c["rx"] for c in st["channels"].values()):
        sys.exit(1)
    sys.exit(0)
