#!/usr/bin/env bash
# Creates ONE self-signed certificate for the whole mesh. Run once, then copy
# certs/ to every node (scripts/push-certs.sh). Because every node presents the
# same certificate, a client accepts it once and is never asked again when DNS
# moves it to another node. For no prompt at all, use a publicly trusted cert
# instead: the acme profile (Lets Encrypt via Cloudflare) does that automatically.
set -euo pipefail
cd "$(dirname "$0")/.."
FQDN="${1:-mumble.radiomesh.me}"
DAYS="${DAYS:-3650}"
mkdir -p certs
if [[ -e certs/fullchain.pem ]]; then
  echo "certs/fullchain.pem already exists; remove it first to make a new one" >&2
  exit 1
fi
# openssl from a container, so the host needs only Docker
ossl() { docker run --rm -v "$PWD/certs:/certs" --entrypoint openssl neilpang/acme.sh "$@"; }
ossl req -x509 -newkey rsa:3072 -sha256 -nodes -days "$DAYS" \
  -keyout /certs/privkey.pem -out /certs/fullchain.pem \
  -subj "/CN=${FQDN}" \
  -addext "subjectAltName=DNS:${FQDN},DNS:*.${FQDN}"
# (mumble-entry.sh copies these to the mumble user's data dir with the right owner)
ossl x509 -in /certs/fullchain.pem -noout -subject -enddate -fingerprint -sha1
