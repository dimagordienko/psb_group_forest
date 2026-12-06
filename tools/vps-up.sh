#!/bin/sh
# Linux VPS. Run from any directory as a user with access to Docker.
set -eu
cd "$(dirname "$0")/.."
docker compose version >/dev/null || { echo 'Install Docker Compose v2 plugin first.' >&2; exit 1; }
docker info >/dev/null || { echo 'Docker daemon unavailable to this user.' >&2; exit 1; }
if [ ! -e .env ]; then
    (umask 077
     tmp=$(mktemp .env.XXXXXX)
     trap 'rm -f "$tmp"' EXIT
     password=$(od -An -N32 -tx1 /dev/urandom | tr -d ' \n')
     [ "${#password}" = 64 ]
     printf 'POSTGRES_PASSWORD=%s\n' "$password" >"$tmp"
     ln "$tmp" .env)
fi
dc() { docker compose -f compose.yaml -f compose.vps.yaml "$@"; }
dc config --quiet
mkdir -p runtime/docker/registry
dc build migrations contacts
# Only prepare the two mount roots. Keep existing exports, DB and snapshots.
dc run --no-deps --rm -T --user 0:0 migrations sh -ec '
  for d in /app/runtime /app/runtime/registry; do
    chown "$VPS_UID:$VPS_GID" "$d"
    chmod u+rwx "$d"
  done
'
echo 'Applying migrations, publishing archive and checking full FNS registry. To follow: docker compose -f compose.yaml -f compose.vps.yaml logs -f migrations registry'
if ! dc up -d; then
    dc ps -a
    dc logs --tail=20 migrations registry
    exit 1
fi
# Public and registry start independently after migrations. Allow the HTTP
# listener time to bind even when a small existing registry finishes instantly.
dc up -d --wait --no-deps public
dc ps -a
echo "Public HTTP listener: $(dc port public 8080)"
