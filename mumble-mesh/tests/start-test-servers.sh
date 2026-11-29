#!/usr/bin/env bash
# Starts three throwaway mumble-server instances on 127.0.0.1:64738-64740
# (nodes a, b, c) for tests/test_bridge.py. Requires the mumble-server package.
set -euo pipefail
dir="${1:-/tmp/mt}"
mkdir -p "$dir"
chmod 777 "$dir"   # mumble-server drops privileges when started as root
port=64738
for n in a b c; do
  cat > "$dir/$n.ini" <<EOF
database=$dir/$n.sqlite
port=$port
host=127.0.0.1
users=100
logfile=$dir/$n.log
pidfile=$dir/$n.pid
welcometext="node $n"
autobanAttempts=0
messagelimit=10
messageburst=40
EOF
  mumble-server -ini "$dir/$n.ini" -supw testpw >/dev/null 2>&1 || true
  mumble-server -ini "$dir/$n.ini"
  port=$((port + 1))
done
sleep 2
python3 - <<'PY'
import socket, sys
for p in (64738, 64739, 64740):
    try:
        socket.create_connection(("127.0.0.1", p), 2).close()
    except OSError:
        sys.exit(f"server on port {p} did not start")
print("3 test servers up")
PY
