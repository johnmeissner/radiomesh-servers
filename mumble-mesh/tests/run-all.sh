#!/usr/bin/env bash
# Runs every test suite. Needs: python3 with agent/requirements.txt installed,
# the mumble-server package, openssl, and root (tests bind 127.x addresses on
# port 53 and start mumble-server). Usage: sudo -E bash tests/run-all.sh
set -uo pipefail
cd "$(dirname "$0")/.."
fail=0
run() {
  local name=$1; shift
  local out; out=$("$@" 2>&1); local rc=$?
  local p f; p=$(grep -c '^PASS' <<<"$out"); f=$(grep -c '^FAIL' <<<"$out")
  if [[ $rc -eq 0 && $f -eq 0 ]]; then printf '  ok    %-20s %3d checks\n' "$name" "$p"
  else printf '  FAIL  %-20s %3d passed, %d failed\n' "$name" "$p" "$f"; grep '^FAIL' <<<"$out" | sed 's/^/        /'; fail=1; fi
}
echo "unit"
run membership        python3 tests/test_membership.py
run dns               python3 tests/test_dns.py
run technitium        python3 tests/test_technitium_client.py
run local-routes      python3 tests/test_local_routes.py
run cert-flow         bash tests/test_cert_flow.sh
run deploy            bash tests/test_deploy.sh
echo "live agents"
run public-dns        python3 tests/test_public_dns.py
run netbird-dns       python3 tests/test_netbird_dns.py
echo "live mumble servers"
bash tests/start-test-servers.sh /tmp/mt >/dev/null 2>&1 || { echo "  could not start test servers"; exit 1; }
run audio-bridge      python3 -W ignore tests/test_bridge.py
run text-bridge       python3 -W ignore tests/test_text_bridge.py
run slow-server       python3 -W ignore tests/test_slow_server.py
run last-heard        python3 -W ignore tests/test_last_heard.py
for n in a b c; do kill "$(cat /tmp/mt/$n.pid)" 2>/dev/null; done
run grow-mesh         python3 -W ignore tests/test_grow_mesh.py
run shared-rooms      python3 -W ignore tests/test_shared_rooms.py
exit $fail
