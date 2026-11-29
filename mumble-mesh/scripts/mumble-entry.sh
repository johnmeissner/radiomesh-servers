#!/bin/bash
# Entrypoint wrapper for the official mumble-server image.
#  * waits for a certificate in /certs (from the acme service, or put there by hand)
#  * copies it to /data/tls owned by the mumble user (uid 10000 by default)
#  * starts the image's normal entrypoint
#  * watches /certs; when the certificate changes, installs it and sends
#    SIGUSR1, which makes mumble-server reload TLS without dropping anyone
set -euo pipefail

SRC=${CERT_SRC_DIR:-/certs}
DST=${CERT_DST_DIR:-/data/tls}
ENTRY=${MUMBLE_ENTRYPOINT:-/entrypoint.sh}
PUID=${PUID:-10000}
PGID=${PGID:-10000}
POLL=${CERT_POLL_INTERVAL:-30}

log() { echo "[mumble-entry] $*"; }

digest() { cat "$SRC/fullchain.pem" "$SRC/privkey.pem" 2>/dev/null | sha256sum | cut -d' ' -f1; }

settled() {  # both files present and untouched for 5s (no half-finished update)
  local now f
  now=$(date +%s)
  for f in "$SRC/fullchain.pem" "$SRC/privkey.pem"; do
    [[ -s $f ]] || return 1
    (( now - $(stat -c %Y "$f") >= 5 )) || return 1
  done
}

install_cert() {
  settled || return 1
  mkdir -p "$DST"
  cp "$SRC/privkey.pem" "$DST/.privkey.pem"
  cp "$SRC/fullchain.pem" "$DST/.fullchain.pem"
  chown "$PUID:$PGID" "$DST" "$DST/.privkey.pem" "$DST/.fullchain.pem"
  chmod 600 "$DST/.privkey.pem"
  mv -f "$DST/.privkey.pem" "$DST/privkey.pem"
  mv -f "$DST/.fullchain.pem" "$DST/fullchain.pem"
}

until install_cert; do
  log "waiting for a certificate in $SRC (acme service, or scripts/make-shared-cert.sh) ..."
  sleep 5
done
current=$(digest)
log "certificate installed"

"$ENTRY" "$@" &
pid=$!   # the image entrypoint execs into mumble-server, so this is its pid
trap 'kill -TERM "$pid" 2>/dev/null' TERM INT

while kill -0 "$pid" 2>/dev/null; do
  sleep "$POLL" & wait $! || true
  kill -0 "$pid" 2>/dev/null || break
  new=$(digest)
  if [[ $new != "$current" ]] && install_cert; then
    current=$new
    kill -USR1 "$pid"
    log "certificate changed; sent SIGUSR1 to mumble-server to reload TLS"
  fi
done
wait "$pid"
