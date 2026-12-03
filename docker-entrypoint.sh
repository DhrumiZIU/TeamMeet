#!/usr/bin/env bash
# ============================================================================
# docker-entrypoint.sh — prepare the persistent disk, then drop privileges.
# ----------------------------------------------------------------------------
# A mounted persistent disk (Render/Railway/Fly) arrives owned by root, so a
# container that already dropped to a non-root USER cannot write its database
# into it. We therefore start as root, fix ownership of the mount only, and
# exec the app as the unprivileged 'taskmeet' user.
# ============================================================================
set -euo pipefail

APP_USER=taskmeet
DATA_DIR=${VM_DATA_DIR:-/app/data}

if [ "$(id -u)" = "0" ]; then
  mkdir -p "$DATA_DIR/temp" "$DATA_DIR/backups" "$DATA_DIR/hf" "$DATA_DIR/torch" /app/logs
  # -R is required: the disk mount hides the image's pre-chowned directories.
  chown -R "$APP_USER":"$APP_USER" "$DATA_DIR" /app/logs
  chmod 700 "$DATA_DIR/temp" "$DATA_DIR/backups"

  echo "entrypoint: data dir '$DATA_DIR' ready, dropping to '$APP_USER'"
  exec setpriv --reuid="$APP_USER" --regid="$APP_USER" --init-groups "$0" "$@"
fi

# ---- running as taskmeet from here on ----

echo "entrypoint: starting TaskMeet as $(id -un) (uid $(id -u))"
exec uvicorn app.main:app \
  --host 0.0.0.0 \
  --port "${PORT:-8000}" \
  --workers 1 \
  --proxy-headers \
  --forwarded-allow-ips='*'
