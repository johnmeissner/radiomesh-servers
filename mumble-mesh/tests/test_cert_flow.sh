#!/usr/bin/env bash
# Exercises scripts/acme-run.sh and scripts/mumble-entry.sh end to end with
# stand-ins for acme.sh, yq and the mumble image entrypoint (no network, no
# Cloudflare, no Let's Encrypt).   bash tests/test_cert_flow.sh
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d)
mkdir -p "$T/bin" "$T/certs" "$T/out" "$T/store"
fail=0
check() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }

cat > "$T/mesh.yaml" <<'EOF'
mesh: {fqdn: mumble.radiomesh.me}
acme: {challenge_alias: acme-mumble.radiomesh.me}
channels: [Radio]
nodes: [{name: rn1, netbird_ip: 100.92.0.1}]
EOF

# yq stand-in: handles the '.a.b // "default"' expressions acme-run.sh uses
cat > "$T/bin/yq" <<'EOF'
#!/usr/bin/env python3
import sys, yaml
expr, path = sys.argv[1], sys.argv[2]
keys, _, default = expr.partition("//")
v = yaml.safe_load(open(path))
for k in keys.strip().strip(".").split("."):
    v = v.get(k) if isinstance(v, dict) else None
print(v if v not in (None, "") else default.strip().strip('"'))
EOF

# acme.sh stand-in: first --issue "succeeds", later ones report "not due" (2)
cat > "$T/bin/acme.sh" <<EOF
#!/usr/bin/env bash
echo "\$* | CF_Token=\${CF_Token:-}" >> "$T/acme-calls.log"
case "\$1" in
  --register-account) exit 0 ;;
  --issue)
    if [[ ! -e "$T/store/issued" || " \$* " == *" --force "* ]]; then
      openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj "/CN=LE-issued-1" \
        -keyout "$T/store/key.pem" -out "$T/store/cert.pem" 2>/dev/null
      touch "$T/store/issued"; exit 0
    fi
    exit 2 ;;
  --install-cert)
    shift; while [[ \$# -gt 0 ]]; do
      case "\$1" in
        --key-file) cp "$T/store/key.pem" "\$2"; shift ;;
        --fullchain-file) cp "$T/store/cert.pem" "\$2"; shift ;;
        --reloadcmd) reload="\$2"; shift ;;
      esac; shift; done
    sh -c "\$reload" ;;
esac
EOF

# mumble image entrypoint stand-in: logs SIGUSR1, exits on TERM
cat > "$T/fake-entry.sh" <<EOF
#!/usr/bin/env bash
trap 'echo usr1 >> "$T/mumble-signals.log"' USR1
trap 'echo term >> "$T/mumble-signals.log"; exit 0' TERM
echo "started \$*" >> "$T/mumble-signals.log"
while true; do sleep 0.2; done
EOF
chmod +x "$T/bin/"* "$T/fake-entry.sh"

export PATH="$T/bin:$PATH" CERT_DIR="$T/certs" ACME_OUT_DIR="$T/out" MESH_CONFIG="$T/mesh.yaml" \
  NODE_NAME=rn1 ACME_EMAIL=ops@example.com CLOUDFLARE_API_TOKEN=cf-test-token ACME_CHECK_INTERVAL=2

echo "--- acme-run.sh"
sh "$ROOT/scripts/acme-run.sh" > "$T/acme.log" 2>&1 &
acme_pid=$!
sleep 4
subj=$(openssl x509 -in "$T/certs/fullchain.pem" -noout -subject 2>/dev/null)
check "issues for mumble.radiomesh.me and rn1.mumble.radiomesh.me" \
  'grep -q -- "--issue .*-d mumble.radiomesh.me -d rn1.mumble.radiomesh.me" "$T/acme-calls.log"'
check "uses Cloudflare DNS-01 with the challenge alias" \
  'grep -q -- "--dns dns_cf .*--challenge-alias acme-mumble.radiomesh.me" "$T/acme-calls.log"'
check "passes the Cloudflare token to acme.sh" 'grep -q "CF_Token=cf-test-token" "$T/acme-calls.log"'
check "publishes the issued certificate to certs/" '[[ $subj == *LE-issued-1* ]]'
check "placeholder marker removed after publish" '[[ ! -e $T/certs/.placeholder ]]'
check "key published with mode 600" '[[ $(stat -c %a "$T/certs/privkey.pem") == 600 ]]'
check "later checks report not-due and do not republish" \
  '[[ $(grep -c "published certificate" "$T/acme.log") -eq 1 ]]'
kill $acme_pid 2>/dev/null; wait $acme_pid 2>/dev/null

ACME_SERVER=letsencrypt_test sh "$ROOT/scripts/acme-run.sh" >> "$T/acme.log" 2>&1 &
acme_pid=$!
sleep 3
check "switching CA forces a re-issue" 'grep -q -- "--server letsencrypt_test .*--force" "$T/acme-calls.log"'
check "...and only once" '[[ $(grep -c -- "--force" "$T/acme-calls.log") -eq 1 ]]'
kill $acme_pid 2>/dev/null; wait $acme_pid 2>/dev/null

echo "--- mumble-entry.sh"
CERT_SRC_DIR="$T/certs" CERT_DST_DIR="$T/tls" MUMBLE_ENTRYPOINT="$T/fake-entry.sh" \
  PUID=$(id -u) PGID=$(id -g) CERT_POLL_INTERVAL=1 \
  bash "$ROOT/scripts/mumble-entry.sh" /usr/bin/mumble-server > "$T/entry.log" 2>&1 &
entry_pid=$!
sleep 7   # certs must be 5s old before they are installed
check "installs cert for mumble and starts the server" \
  '[[ -s $T/tls/fullchain.pem ]] && grep -q "started /usr/bin/mumble-server" "$T/mumble-signals.log"'

# simulate a renewal: new cert in the acme store, published through acme-run.sh
openssl req -x509 -newkey rsa:2048 -nodes -days 90 -subj "/CN=LE-renewed-2" \
  -keyout "$T/out/privkey.pem" -out "$T/out/fullchain.pem" 2>/dev/null
sh "$ROOT/scripts/acme-run.sh" publish >/dev/null
sleep 8
check "renewed cert copied into mumble's data dir" \
  '[[ $(openssl x509 -in "$T/tls/fullchain.pem" -noout -subject) == *LE-renewed-2* ]]'
check "mumble-server told to reload TLS (SIGUSR1) exactly once" \
  '[[ $(grep -c usr1 "$T/mumble-signals.log") -eq 1 ]]'
kill -TERM $entry_pid; wait $entry_pid; rc=$?
check "docker stop (SIGTERM) is passed to mumble-server" 'grep -q term "$T/mumble-signals.log" && [[ $rc -eq 0 ]]'

echo "logs: $T"
exit $fail
