#!/usr/bin/env bash
# Offline development: mock Kuro + the web chat on http://localhost:7861.
# Type a line in this terminal to send it to the web chat as a message from the robot.
set -eu
cd -- "$(dirname -- "${BASH_SOURCE[0]}")"
PY=$( [ -x .venv/bin/python ] && echo .venv/bin/python || echo python3 )
export MCP_SERVERS=http://127.0.0.1:8100/mcp,http://127.0.0.1:8101/mcp,http://127.0.0.1:8102/mcp
export KURO_MAP_DIR=mock_map
export KURO_DATA=${KURO_DATA:-data-dev}
# The fake head proves itself with this token, so the robot link stays closed when the server is public.
mkdir -p "$KURO_DATA"; [ -s "$KURO_DATA/face-token" ] || "${PY:-python3}" -c 'import secrets; print(secrets.token_urlsafe(24))' > "$KURO_DATA/face-token"
export KURO_FACE_TOKEN=${KURO_FACE_TOKEN:-$(cat "$KURO_DATA/face-token")}
export KURO_LOG=${KURO_LOG:-logs/dev-tasks.jsonl}
"$PY" -m uvicorn app:app --host 127.0.0.1 --port "${PORT:-7861}" --log-level warning --timeout-graceful-shutdown 2 &
WEB=$!
trap 'kill $WEB 2>/dev/null' EXIT
echo "Kuro Command Chat (mock robot): http://localhost:${PORT:-7861}"
"$PY" mock_robot.py --web "http://127.0.0.1:${PORT:-7861}"
