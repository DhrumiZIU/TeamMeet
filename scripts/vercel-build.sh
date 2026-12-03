#!/usr/bin/env bash
# ============================================================================
# scripts/vercel-build.sh — Vercel build step for the TaskMeet frontend
# ----------------------------------------------------------------------------
# Bakes the backend origin into frontend/js/config.js so the static site knows
# where to send API calls and open the /live WebSocket.
#
# Set TM_API_BASE in the Vercel dashboard:
#   Project -> Settings -> Environment Variables
#   TM_API_BASE = https://taskmeet-api.onrender.com     (no trailing slash)
# ============================================================================
set -euo pipefail

CONFIG="frontend/js/config.js"

if [ ! -f "$CONFIG" ]; then
  echo "ERROR: $CONFIG not found. Is the Root Directory set to the repo root?" >&2
  exit 1
fi

if [ -n "${TM_SAME_ORIGIN:-}" ]; then
  # The API is served by api/index.py on this same deployment, so config.js
  # must keep its empty base and use relative paths. Nothing to inject.
  echo "TaskMeet: same-origin API (api/index.py) - config.js left at relative paths."
elif [ -z "${TM_API_BASE:-}" ]; then
  echo ""
  echo "  ============================================================"
  echo "   WARNING: TM_API_BASE is not set."
  echo ""
  echo "   The frontend will deploy, but every API call will hit the"
  echo "   Vercel domain itself, where no backend exists -> login will"
  echo "   fail with a network error."
  echo ""
  echo "   Fix: Vercel -> Settings -> Environment Variables"
  echo "        TM_API_BASE = https://your-backend-host"
  echo "        then redeploy."
  echo "  ============================================================"
  echo ""
else
  # Strip any trailing slash to avoid "//auth/login" in request URLs.
  CLEAN="${TM_API_BASE%/}"

  case "$CLEAN" in
    https://*|http://*) ;;
    *)
      echo "ERROR: TM_API_BASE must start with https:// or http:// (got '$CLEAN')" >&2
      exit 1
      ;;
  esac

  # Rewrite only the injected constant, leaving the rest of config.js intact.
  # '|' as the sed delimiter because the value contains '/'.
  sed -i.bak "s|var TM_API_BASE = \"\";|var TM_API_BASE = \"${CLEAN}\";|" "$CONFIG"
  rm -f "${CONFIG}.bak"

  if ! grep -q "var TM_API_BASE = \"${CLEAN}\";" "$CONFIG"; then
    echo "ERROR: failed to inject TM_API_BASE into $CONFIG" >&2
    exit 1
  fi

  echo "TaskMeet: API base baked in -> ${CLEAN}"
fi

echo "TaskMeet: frontend build complete."
