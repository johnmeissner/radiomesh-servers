#!/bin/sh
# Let's Encrypt for this node via acme.sh + Cloudflare DNS-01.
# Runs as the entrypoint of the `acme` service (neilpang/acme.sh image).
#
# Issues one certificate per node for:  <fqdn>  and  <node>.<fqdn>
# (each node's name set is unique, so N nodes never hit Let's Encrypt's
# duplicate-certificate limit). Publishes it to /certs, where the mumble
# container picks it up and hot-reloads it.
#
#   acme-run.sh           main loop (issue, then renew-check every 12h)
#   acme-run.sh publish   called by acme.sh after every issue/renewal
set -eu

CERTS=${CERT_DIR:-/certs}
OUT=${ACME_OUT_DIR:-/acme.sh/mesh-out}
SELF=$(readlink -f "$0")
export CERT_DIR="$CERTS" ACME_OUT_DIR="$OUT"
MESH=${MESH_CONFIG:-/config/mesh.yaml}

log() { echo "$(date -u '+%Y-%m-%dT%H:%M:%SZ') acme: $*"; }

publish() {
  # key first, then cert, each via rename so readers never see half a file
  cp "$OUT/privkey.pem" "$CERTS/.privkey.pem.tmp"
  cp "$OUT/fullchain.pem" "$CERTS/.fullchain.pem.tmp"
  chmod 600 "$CERTS/.privkey.pem.tmp"
  mv -f "$CERTS/.privkey.pem.tmp" "$CERTS/privkey.pem"
  mv -f "$CERTS/.fullchain.pem.tmp" "$CERTS/fullchain.pem"
  rm -f "$CERTS/.placeholder"
  log "published certificate: $(openssl x509 -in "$CERTS/fullchain.pem" -noout -subject -enddate | tr '\n' ' ')"
}

if [ "${1:-}" = "publish" ]; then
  publish
  exit 0
fi

: "${NODE_NAME:?NODE_NAME must be set}"
: "${ACME_EMAIL:?ACME_EMAIL must be set in .env}"
while [ ! -s "$MESH" ]; do  # a new node fetches mesh.yaml from its seed first
  log "waiting for $MESH ..."; sleep 10
done
FQDN=$(yq '.mesh.fqdn // "mumble.radiomesh.me"' "$MESH")
ALIAS=$(yq '.acme.challenge_alias // ""' "$MESH")
SERVER=${ACME_SERVER:-letsencrypt}         # letsencrypt_test = staging
KEYLEN=${ACME_KEYLENGTH:-2048}
CHECK_EVERY=${ACME_CHECK_INTERVAL:-43200}  # seconds between renewal checks

# Cloudflare credentials for acme.sh's dns_cf: an API token (preferred) or
# the legacy Global API key + account email.
if [ -n "${CLOUDFLARE_API_TOKEN:-}" ]; then
  export CF_Token="$CLOUDFLARE_API_TOKEN"
  [ -n "${CLOUDFLARE_ZONE_ID:-}" ] && export CF_Zone_ID="$CLOUDFLARE_ZONE_ID"
  [ -n "${CLOUDFLARE_ACCOUNT_ID:-}" ] && export CF_Account_ID="$CLOUDFLARE_ACCOUNT_ID"
elif [ -n "${CLOUDFLARE_API_KEY:-}" ] && [ -n "${CLOUDFLARE_EMAIL:-}" ]; then
  export CF_Key="$CLOUDFLARE_API_KEY" CF_Email="$CLOUDFLARE_EMAIL"
else
  log "set CLOUDFLARE_API_TOKEN (or CLOUDFLARE_API_KEY + CLOUDFLARE_EMAIL) in .env"
  exit 1
fi

ECC=""
case "$KEYLEN" in ec-*) ECC="--ecc" ;; esac

mkdir -p "$CERTS" "$OUT"

# Let mumble start right away; the real certificate replaces this within minutes.
if [ ! -s "$CERTS/fullchain.pem" ] || [ ! -s "$CERTS/privkey.pem" ]; then
  log "no certificate yet; writing a temporary self-signed one so mumble can start"
  openssl req -x509 -newkey rsa:2048 -nodes -days 7 -subj "/CN=$FQDN" \
    -keyout "$CERTS/privkey.pem" -out "$CERTS/fullchain.pem" 2>/dev/null
  chmod 600 "$CERTS/privkey.pem"
  touch "$CERTS/.placeholder"
fi

set -- --server "$SERVER" --dns dns_cf --keylength "$KEYLEN" -d "$FQDN" -d "$NODE_NAME.$FQDN"
[ -n "$ALIAS" ] && set -- "$@" --challenge-alias "$ALIAS"

acme.sh --register-account -m "$ACME_EMAIL" --server "$SERVER" >/dev/null || true

# Switching CA (e.g. staging -> production) or the name set: acme.sh would
# otherwise keep the old, still-"valid" certificate. Force one re-issue.
WANT="$SERVER $FQDN $NODE_NAME.$FQDN $KEYLEN"
FORCE=""
if [ "$(cat "$OUT/.issued-for" 2>/dev/null)" != "$WANT" ] && [ -e "$OUT/.issued-for" ]; then
  log "CA, names or key type changed since last issue; forcing a new certificate"
  FORCE="--force"
fi

backoff=900
while true; do
  rc=0
  log "checking certificate for $FQDN, $NODE_NAME.$FQDN (server: $SERVER${ALIAS:+, alias: $ALIAS})"
  acme.sh --issue "$@" $FORCE || rc=$?
  if [ "$rc" -eq 0 ]; then
    echo "$WANT" > "$OUT/.issued-for"; FORCE=""
  fi
  if [ "$rc" -eq 0 ] || { [ "$rc" -eq 2 ] && [ -e "$CERTS/.placeholder" ]; }; then
    # 0 = new/renewed certificate; 2 = still valid but not published here yet
    acme.sh --install-cert -d "$FQDN" $ECC \
      --key-file "$OUT/privkey.pem" --fullchain-file "$OUT/fullchain.pem" \
      --reloadcmd "/bin/sh $SELF publish"
    backoff=900
    sleep "$CHECK_EVERY"
  elif [ "$rc" -eq 2 ]; then
    log "certificate still valid; next check in $((CHECK_EVERY / 3600))h"
    backoff=900
    sleep "$CHECK_EVERY"
  else
    # Failed validations count against Let's Encrypt's rate limits: back off.
    log "issuance failed (rc=$rc); retrying in $((backoff / 60)) min"
    sleep "$backoff"
    backoff=$((backoff * 2)); [ "$backoff" -gt 21600 ] && backoff=21600
  fi
done
