#!/usr/bin/env bash
# Rotate or add one worker credential on the approved VPS.
# Password is read from stdin (never argv). Requires root/nginx permissions.
set -euo pipefail
WORKER_ID="${1:?usage: rotate-worker.sh <worker-id>}"
FILE="${COMEX_HTPASSWD_FILE:-/etc/comex-conductor/worker.htpasswd}"
COMPOSE="${COMEX_COMPOSE_FILE:-/opt/comex-infrastructure/stacks/conductor/compose.yaml}"
case "$WORKER_ID" in
  ''|*[!a-z0-9._-]*|con|prn|aux|nul) echo "invalid worker id" >&2; exit 2 ;;
esac
if [ ! -f "$FILE" ]; then
  echo "htpasswd file not found: $FILE" >&2
  exit 2
fi
# Use -i so the plaintext password is read from stdin, not argv.
htpasswd -B -C 10 -i "$FILE" "$WORKER_ID"
chown root:nginx "$FILE" 2>/dev/null || true
chmod 0640 "$FILE"
docker compose -f "$COMPOSE" exec -T worker-edge nginx -t
docker compose -f "$COMPOSE" exec -T worker-edge nginx -s reload
echo "rotated credential for $WORKER_ID; verified nginx configuration"
