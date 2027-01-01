#!/usr/bin/env bash
# Stop event: surface Claude's end-of-turn question to Telegram when AFK.
# Fast-path: if no AFK flag file, exit 0 immediately (no Python startup
# cost on every Stop — and Stop fires at the end of every Claude turn).
#
# Input (stdin): JSON from Claude Code with session_id + transcript_path.
# Output: none on stdout (this is a notification, not a decision).
# Fail-safe: any error path exits 0. Never breaks the session.
set -u

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/_resolve.sh
source "$HOOK_DIR/../scripts/_resolve.sh"

INPUT="$(cat)"

PROJECT_ROOT="$(find_maestro_root 2>/dev/null)" || exit 0
AFK_FILE="$PROJECT_ROOT/.otaman/afk"
[[ -f "$AFK_FILE" ]] || exit 0

# The helper lives in otaman-bridge.
export PYTHONSAFEPATH=1
PY="$(resolve_otaman_python "$HOOK_DIR/.." otaman_bridge.stop_notify)" || exit 0

printf '%s' "$INPUT" | "$PY" -m otaman_bridge.stop_notify || true
exit 0
