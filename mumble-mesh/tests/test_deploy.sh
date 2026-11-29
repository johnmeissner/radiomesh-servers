#!/usr/bin/env bash
# Exercises scripts/deploy.sh and the setup container with local stand-ins for
# ssh and docker. The stand-in "nodes" have nothing but those two commands:
#   * rn1 is deployed with --first and its agent started,
#   * rn4 is deployed later with rn1 as seed: no mesh.yaml is copied to it;
#     its agent must fetch it from rn1 on first start,
#   * nothing on rn1 changes.                       bash tests/test_deploy.sh
set -uo pipefail
ROOT=$(cd "$(dirname "$0")/.." && pwd)
T=$(mktemp -d)
fail=0
check() { if eval "$2"; then echo "PASS $1"; else echo "FAIL $1"; fail=1; fi; }
mkdir -p "$T/bin" "$T/ws" "$T/hosts"

# workstation = a copy of the project, with your edited mesh.yaml
(cd "$ROOT" && tar --exclude=./.env --exclude=./config --exclude=./deploy.env -cf - .) | tar -xf - -C "$T/ws"
sed 's/- name: Radio/- name: Radio\n  - name: Test Room/' "$T/ws/mesh.example.yaml" > "$T/ws/mesh.yaml"
printf 'CLOUDFLARE_API_TOKEN=cf-tok\nACME_EMAIL=ops@example.com\nNB_SETUP_KEY=nb-key\nMESH_SECRET=\n' > "$T/ws/deploy.env"

# ssh: run the command "on" $T/hosts/<host>, mapping /opt/mumble-mesh there
cat > "$T/bin/ssh" <<EOF
#!/usr/bin/env bash
host=\${1#*@}; shift
root="$T/hosts/\$host"; mkdir -p "\$root"
cmd="\$*"; cmd=\${cmd//\/opt\/mumble-mesh/\$root\/opt\/mumble-mesh}
PATH="$T/bin:/usr/bin:/bin" exec bash -c "\$cmd"
EOF
# docker: 'run -v DIR:/w busybox ...' runs the command against DIR;
# 'compose ... run setup ARGS' runs the real setup code; 'compose up' is logged
cat > "$T/bin/docker" <<EOF
#!/usr/bin/env bash
if [[ \$1 == run ]]; then
  shift; vol=""
  while [[ \$1 == -* ]]; do [[ \$1 == -v ]] && { vol=\$2; shift; }; shift; done
  shift  # image
  src=\${vol%:/w}; src=\${src//\\'/}; mkdir -p "\$src"
  args=("\${@//\/w/\$src}")
  exec "\${args[@]}"
fi
if [[ \$1 == compose ]]; then
  if [[ " \$* " == *" run "* ]]; then
    while [[ \$1 != setup ]]; do shift; done; shift
    echo "setup \$*" >> "$T/docker.log"
    WORK=\$PWD PYTHONPATH=\$PWD/agent exec python3 -m meshagent setup "\$@"
  fi
  echo "compose \$* (in \$PWD)" >> "$T/docker.log"
  exit 0
fi
echo "unexpected docker \$*" >&2; exit 1
EOF
chmod +x "$T/bin/"*
# the stand-in nodes get only ssh/docker + basic shell tools; no rsync, curl, openssl
export PATH="$T/bin:$PATH"

echo "--- deploy rn1 (first node)"
(cd "$T/ws" && sh scripts/deploy.sh root@host1 --name rn1 --first --netbird-ip 127.0.1.1 \
   --public-ip 203.0.113.10 --priority 10) > "$T/rn1.out" 2>&1
H1="$T/hosts/host1/opt/mumble-mesh"
secret=$(grep '^MESH_SECRET=' "$T/ws/deploy.env" | cut -d= -f2)
check "mesh secret generated and saved on the workstation" '[[ ${#secret} -ge 32 ]]'
check "project unpacked on rn1 by a container" '[[ -e $H1/docker-compose.yml && -e $H1/agent/meshagent/bridge.py ]]'
check "rn1 .env has its identity" 'grep -q "^NODE_NAME=rn1$" $H1/.env && grep -q "^NODE_PUBLIC_IP=203.0.113.10$" $H1/.env'
check "rn1 .env: secret, Cloudflare token, NetBird setup key" \
  'grep -q "^MESH_SECRET=$secret$" $H1/.env && grep -q "^CLOUDFLARE_API_TOKEN=cf-tok$" $H1/.env && grep -q "^NB_SETUP_KEY=nb-key$" $H1/.env'
check "rn1 runs NetBird, Technitium and acme in Docker" 'grep -q "^COMPOSE_PROFILES=netbird,dns,acme$" $H1/.env'
check "rn1 passwords generated" '! grep -q change-me $H1/.env'
check "rn1 .env is private (600)" '[[ $(stat -c %a $H1/.env) == 600 ]]'
check "rn1 got your edited config/mesh.yaml" 'grep -q "Test Room" $H1/config/mesh.yaml'
check "rn1 started with compose" 'grep -q "compose up -d --build (in $H1)" $T/docker.log'

echo "--- run rn1's agent"
( set -a; . "$H1/.env"; set +a
  cd "$ROOT/agent" && MESH_CONFIG="$H1/config/mesh.yaml" MESH_STATE="$T/rn1-members.json" AGENT_LOCAL_BIND="" \
  TECHNITIUM_URL=http://127.0.0.1:9 STATUS_FILE="$T/rn1-status.json" PROBE_INTERVAL=2 \
  exec python3 -m meshagent dns-sync ) > "$T/rn1-agent.log" 2>&1 &
agents=$!
sleep 4
before=$(cd "$H1" && sha256sum .env config/mesh.yaml)

echo "--- later: deploy rn4 with rn1 as seed"
(cd "$T/ws" && rm -f mesh.yaml && sh scripts/deploy.sh root@host4 --name rn4 --seed 127.0.1.1 \
   --netbird-ip 127.0.1.4 --public-ip auto) > "$T/rn4.out" 2>&1
H4="$T/hosts/host4/opt/mumble-mesh"
check "rn4 .env: same secret, its own identity, seed recorded" \
  'grep -q "^MESH_SECRET=$secret$" $H4/.env && grep -q "^NODE_NAME=rn4$" $H4/.env && grep -q "^NODE_PUBLIC_IP=auto$" $H4/.env && grep -q "^MESH_SEEDS=127.0.1.1$" $H4/.env'
check "rn4 got different generated passwords than rn1" \
  '[[ $(grep ^MUMBLE_SUPERUSER_PASSWORD= $H4/.env) != $(grep ^MUMBLE_SUPERUSER_PASSWORD= $H1/.env) ]]'
check "no mesh.yaml was copied to rn4" '[[ ! -e $H4/config/mesh.yaml ]]'

( set -a; . "$H4/.env"; set +a
  cd "$ROOT/agent" && MESH_CONFIG="$H4/config/mesh.yaml" MESH_STATE="$T/rn4-members.json" AGENT_LOCAL_BIND="" \
  TECHNITIUM_URL=http://127.0.0.1:9 STATUS_FILE="$T/rn4-status.json" PROBE_INTERVAL=2 \
  exec python3 -m meshagent dns-sync ) > "$T/rn4-agent.log" 2>&1 &
agents="$agents $!"
for _ in $(seq 20); do [[ -s $H4/config/mesh.yaml ]] && break; sleep 1; done
check "rn4's agent fetched mesh.yaml from rn1 on first start" 'cmp -s $H4/config/mesh.yaml $H1/config/mesh.yaml'
for _ in $(seq 20); do grep -q '"rn4"' "$T/rn1-status.json" 2>/dev/null && break; sleep 1; done
check "rn1 learned about rn4 by itself" 'grep -q "\"rn4\"" $T/rn1-status.json'
check "nothing on rn1 changed" '[[ "$(cd $H1 && sha256sum .env config/mesh.yaml)" == "$before" ]]'

echo "--- refusals"
(cd "$H4" && WORK=$H4 PYTHONPATH=$H4/agent python3 -m meshagent setup --name rn4 --seed 127.0.1.1) > "$T/dup.out" 2>&1
check "setup won't overwrite an existing .env without --force" 'grep -q "already exists" $T/dup.out'
(cd "$T/ws" && WORK=$T/ws MESH_SECRET= PYTHONPATH=$T/ws/agent python3 -m meshagent setup --name rn9 --seed 127.0.1.1) > "$T/nosecret.out" 2>&1
check "a joining node needs the mesh secret" 'grep -q "MESH_SECRET must be set" $T/nosecret.out'

kill $agents 2>/dev/null
echo "logs: $T"
exit $fail
