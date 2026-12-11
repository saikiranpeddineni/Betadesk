#!/usr/bin/env bash
# AlphaDesk launcher (macOS / Linux)
set -euo pipefail
cd "$(dirname "$0")"

if [ ! -x .venv/bin/python ]; then
  echo "Virtual env missing -- run ./install.sh first." >&2
  exit 1
fi

BIND=$(grep -E '^\s*ALPHADESK_HOST\s*=' .env 2>/dev/null | tail -1 | cut -d= -f2 | tr -d ' ' || true)
PORT=$(grep -E '^\s*ALPHADESK_PORT\s*=' .env 2>/dev/null | tail -1 | cut -d= -f2 | tr -d ' ' || true)
BIND=${BIND:-127.0.0.1}
PORT=${PORT:-8742}

echo ""
echo "=== AlphaDesk starting on http://${BIND}:${PORT} ==="
echo "Press Ctrl+C to stop."
echo ""
export AUTO_SYNC_SETTINGS_FROM_PRESET="${AUTO_SYNC_SETTINGS_FROM_PRESET:-true}"
exec .venv/bin/python -m uvicorn app.main:app --app-dir backend --host "$BIND" --port "$PORT"
