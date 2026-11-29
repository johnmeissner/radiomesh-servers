#!/bin/sh
# Deploys one node from your workstation over SSH. Existing nodes are not touched.
# The node needs only Docker with compose (and SSH access to run it).
#
#   scripts/deploy.sh root@node1.example --name rn1 --first --public-ip 203.0.113.10 --priority 10
#   scripts/deploy.sh root@node2.example --name rn2 --seed 100.92.10.1 --public-ip auto
#   scripts/deploy.sh root@10.30.0.5     --name rn3 --seed 100.92.10.1 --lan-ip 10.30.0.5 --lan-cidrs 10.30.0.0/24
#   ...later...
#   scripts/deploy.sh root@node4.example --name rn4 --seed 100.92.10.2 --public-ip auto
#
# Everything after the host goes to the setup container (scripts/setup-node.sh --help).
# Secrets come from ./deploy.env here (see deploy.env.example); --first generates
# MESH_SECRET and saves it there. Needs ssh (and tar) on this machine.
#
# If this folder is a git checkout with a remote, the node gets its own git
# clone of that remote (made by a throwaway container, so the node still needs
# only Docker), and later updates are `scripts/update.sh` on the node or
# `scripts/update-remote.sh <host>...` from here. Push your commits first.
# DEPLOY_METHOD=copy streams the files instead (no git on the node).
set -eu
cd "$(dirname "$0")/.."
[ $# -ge 2 ] || { sed -n '2,20p' "$0"; exit 1; }
target=$1; shift

# --- where the code comes from ------------------------------------------------
GIT_URL=${GIT_URL:-$(git remote get-url origin 2>/dev/null || true)}
case "$GIT_URL" in  # nodes clone over https (works for public repos without keys)
  git@*:*) host_path=${GIT_URL#git@}; GIT_URL="https://${host_path%%:*}/${host_path#*:}" ;;
esac
METHOD=${DEPLOY_METHOD:-$( [ -n "$GIT_URL" ] && echo git || echo copy )}
if [ "$METHOD" = git ]; then
  CHECKOUT=${CHECKOUT_DIR:-/opt/$(basename "$(git rev-parse --show-toplevel)")}
  sub=$(git rev-parse --show-prefix); sub=${sub%/}
  REMOTE_DIR=${REMOTE_DIR:-$CHECKOUT${sub:+/$sub}}
  BRANCH=$(git rev-parse --abbrev-ref HEAD)
  if [ -n "$(git status --porcelain -- . ':!mesh.yaml' 2>/dev/null)" ] || \
     [ "$(git rev-list --count "@{u}..HEAD" 2>/dev/null || echo 0)" != 0 ]; then
    echo "note: uncommitted or unpushed changes here are NOT deployed (the node clones $GIT_URL $BRANCH)" >&2
  fi
else
  REMOTE_DIR=${REMOTE_DIR:-/opt/mumble-mesh}
fi

[ -e deploy.env ] || { cp deploy.env.example deploy.env; chmod 600 deploy.env; }
set -a; . ./deploy.env; set +a

first=0
for a in "$@"; do [ "$a" = "--first" ] && first=1; done
if [ "$first" -eq 1 ] && [ -z "${MESH_SECRET:-}" ]; then
  MESH_SECRET=$(od -An -N24 -tx1 /dev/urandom | tr -d ' \n')
  if grep -q '^MESH_SECRET=' deploy.env; then
    sed "s/^MESH_SECRET=.*/MESH_SECRET=$MESH_SECRET/" deploy.env > deploy.env.tmp && mv deploy.env.tmp deploy.env
  else
    echo "MESH_SECRET=$MESH_SECRET" >> deploy.env
  fi
  chmod 600 deploy.env
  echo "generated MESH_SECRET and saved it in deploy.env"
fi
[ -n "${MESH_SECRET:-}" ] || { echo "deploy.env has no MESH_SECRET; deploy the first node with --first" >&2; exit 1; }

q() { printf "'%s'" "$(printf '%s' "$1" | sed "s/'/'\\\\''/g")"; }   # POSIX single-quote

# Files are unpacked on the node by a throwaway container, so the node
# needs no tar/rsync of its own.
unpack="docker run --rm -i -v $(q "$REMOTE_DIR"):/w busybox"

if [ "$METHOD" = git ]; then
  echo "==> cloning $GIT_URL ($BRANCH) to $target:$CHECKOUT"
  parent=$(dirname "$CHECKOUT"); leaf=$(basename "$CHECKOUT")
  ssh "$target" "if [ -d $(q "$CHECKOUT/.git") ]; then echo '    (already cloned there; leaving it as it is)'; else \
docker run --rm -v $(q "$parent"):/o alpine/git clone -q -b $(q "$BRANCH") $(q "$GIT_URL") $(q "/o/$leaf"); fi"
else
  echo "==> copying project to $target:$REMOTE_DIR"
  tar -cf - --exclude=./.git --exclude=./.env --exclude='./deploy.env*' --exclude='./certs/*.pem' \
      --exclude=./config --exclude=./mesh.yaml --exclude='*/__pycache__' . \
    | ssh "$target" "$unpack tar -xf - -C /w"
fi
if [ "$first" -eq 1 ]; then
  src=""
  [ -e config/mesh.yaml ] && src=config/mesh.yaml
  [ -e mesh.yaml ] && src=mesh.yaml
  if [ -n "$src" ]; then   # your edited rooms/settings become the mesh's shared config
    ssh "$target" "$unpack sh -c 'mkdir -p /w/config && cat > /w/config/mesh.yaml'" < "$src"
  fi
fi

echo "==> setting up and starting the node on $target"
args=""
for a in "$@"; do args="$args $(q "$a")"; done
{
  for v in MESH_SECRET CLOUDFLARE_API_TOKEN CLOUDFLARE_ZONE_ID CLOUDFLARE_API_KEY CLOUDFLARE_EMAIL \
           ACME_EMAIL ACME_SERVER MUMBLE_SERVER_PASSWORD NB_SETUP_KEY NB_MANAGEMENT_URL \
           NETBIRD_API_TOKEN NETBIRD_API_URL TZ; do
    eval "val=\${$v:-}"
    [ -n "$val" ] && printf 'export %s=%s\n' "$v" "$(q "$val")"
  done
} | ssh "$target" "cd $(q "$REMOTE_DIR") && . /dev/stdin && export HOST_UID=\$(id -u) HOST_GID=\$(id -g) && \
docker compose -f setup.compose.yml run --rm -T --build setup $args && docker compose up -d --build && \
echo 'started; check: docker compose exec dns-sync python -m meshagent status'"
