#!/usr/bin/env bash
# AlphaDesk launcher (macOS / Linux)
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "Virtual env missing -- run ./install.sh first." >&2
  exit 1
fi

# Robust .env loader: quoted values keep '#' characters; unquoted values
# strip only whitespace-preceded inline comments. Caller env wins, so an
# explicit AUTO_SYNC_SETTINGS_FROM_PRESET=false in .env (or the shell) is
# respected and never overridden by the defaults below.
load_env_file() {
  [ -f .env ] || return 0
  local line key val
  while IFS= read -r line || [ -n "$line" ]; do
    line="${line%$'\r'}"
    line="${line#"${line%%[![:space:]]*}"}"
    case "$line" in ''|'#'*) continue ;; esac
    line="${line#export }"
    case "$line" in *=*) ;; *) continue ;; esac
    key="${line%%=*}"; val="${line#*=}"
    key="$(printf '%s' "$key" | tr -d '[:space:]')"
    case "$key" in ''|*[!A-Za-z0-9_]*) continue ;; esac
    val="${val#"${val%%[![:space:]]*}"}"
    case "$val" in
      \"*) val="${val#\"}"; val="${val%%\"*}" ;;
      \'*) val="${val#\'}"; val="${val%%\'*}" ;;
      *) val="${val%%[[:space:]]#*}"; val="${val%"${val##*[![:space:]]}"}" ;;
    esac
    if [ -z "${!key+x}" ]; then export "$key=$val"; fi
  done < .env
}
load_env_file

# Shared BOT_* defaults -- keep in sync across start.sh/dev.sh/start.ps1/dev.ps1.
export BOT_RUNNER_LADDER="${BOT_RUNNER_LADDER:-1}"
export BOT_ALL_OR_NOTHING_EXIT="${BOT_ALL_OR_NOTHING_EXIT:-0}"
export BOT_BANK_1R="${BOT_BANK_1R:-1}"
# =============================================================================
# [MODIFIED 2026-12-17]: Harmonize Launcher Trail Defaults With .env and start.ps1
# ORIGINAL INTENT: BOT_LADDER_ARM_R=1.20, BOT_LADDER_BUFFER_R=0.40, BOT_BE_ARM_R=0.60.
# REASON FOR CHANGE: Eliminate drift vs .env / start.ps1 (2.00 / 1.00 / 1.20 / 0.20).
# SAFE ROLLBACK: Uncomment the 3 preserved lines below.
# [PREVIOUS CODE - PRESERVED]:
# export BOT_LADDER_ARM_R="${BOT_LADDER_ARM_R:-1.20}"
# export BOT_LADDER_BUFFER_R="${BOT_LADDER_BUFFER_R:-0.40}"
# export BOT_BE_ARM_R="${BOT_BE_ARM_R:-0.60}"
# [NEW CODE]:
export BOT_LADDER_ARM_R="${BOT_LADDER_ARM_R:-2.00}"
export BOT_LADDER_BUFFER_R="${BOT_LADDER_BUFFER_R:-1.00}"
export BOT_BE_ARM_R="${BOT_BE_ARM_R:-1.20}"
# =============================================================================
export BOT_EXTRA_POOL="${BOT_EXTRA_POOL:-1}"
export BOT_RELOCK_MIN="${BOT_RELOCK_MIN:-5}"
export BOT_RELOCK_LOSS_MIN="${BOT_RELOCK_LOSS_MIN:-20}"
export BOT_FULL_DISCOVERY="${BOT_FULL_DISCOVERY:-1}"
export BOT_INCUBATION_MINUTES="${BOT_INCUBATION_MINUTES:-15.0}"
export BOT_TIME_STOP_MIN="${BOT_TIME_STOP_MIN:-30.0}"
export BOT_PROOF_R="${BOT_PROOF_R:-0.50}"
# [MODIFIED 2026-12-17]: Harmonize BOT_GREEN_FLOOR_R=0.20 and BOT_MIN_BANK_PROFIT_USD=0.0
# [PREVIOUS CODE - PRESERVED]:
# export BOT_GREEN_FLOOR_R="${BOT_GREEN_FLOOR_R:-0.35}"
# [NEW CODE]:
export BOT_GREEN_FLOOR_R="${BOT_GREEN_FLOOR_R:-0.20}"
export BOT_MIN_BANK_PROFIT_USD="${BOT_MIN_BANK_PROFIT_USD:-0.0}"
export BOT_ADAPTIVE_REENTRY="${BOT_ADAPTIVE_REENTRY:-1}"
export BOT_TRAIL_AFTER_PROOF="${BOT_TRAIL_AFTER_PROOF:-1}"
export AUTO_SYNC_SETTINGS_FROM_PRESET="${AUTO_SYNC_SETTINGS_FROM_PRESET:-true}"

BIND="${ALPHADESK_HOST:-127.0.0.1}"
PORT="${ALPHADESK_PORT:-8742}"

if [ ! -f frontend/dist/index.html ]; then
  echo "WARNING: UI not built (frontend/dist/index.html missing) -- run ./install.sh or 'npm run build' in frontend/." >&2
fi

# Port conflict check (connect probe; 0.0.0.0 is probed via loopback).
probe_host="$BIND"; [ "$probe_host" = "0.0.0.0" ] && probe_host="127.0.0.1"
if .venv/bin/python -c "import socket,sys; s=socket.socket(); s.settimeout(0.3); sys.exit(0 if s.connect_ex((sys.argv[1], int(sys.argv[2]))) == 0 else 1)" "$probe_host" "$PORT" 2>/dev/null; then
  echo "WARNING: Port $PORT on $probe_host is already in use -- a previous AlphaDesk instance may be running." >&2
fi

echo ""
echo "=== AlphaDesk starting on http://${BIND}:${PORT} ==="
echo "Press Ctrl+C to stop."
echo ""
exec .venv/bin/python -m uvicorn app.main:app --app-dir backend --host "$BIND" --port "$PORT" "$@"
