#!/usr/bin/env bash
# PreToolUse: forward permission prompts to the bridge daemon when
# AFK mode is on. Fail-safe: any error path exits 0 so Claude Code's
# native terminal prompt handles the decision.
#
# SCOPE: Registered in hooks/hooks.json for the tools that actually
# perform side effects (Bash, Write, Edit, NotebookEdit). Read-only
# tools (Read, Grep, Glob, MCP tools that fetch state) bypass the
# bridge so routine agent orchestration doesn't spam the phone with
# approval prompts. Widen the matcher in hooks.json if you want
# finer-grained coverage.
#
# Input (stdin): JSON with tool_name, tool_input, session_id.
# Output (stdout, only when taking an opinion):
#   { "hookSpecificOutput": {
#       "hookEventName": "PreToolUse",
#       "permissionDecision": "allow|deny|ask"
#     },
#     "systemMessage": "..." }
# Exit codes:
#   0 — no opinion, or explicit allow/ask
#   2 — deny
#
# The hot path (AFK off) stays in bash so hook latency stays low — we
# only spawn Python when AFK is actually on.

set -u

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/_resolve.sh
source "$HOOK_DIR/../scripts/_resolve.sh"

# Pull the hook input off stdin now so we can pipe it through later.
INPUT="$(cat)"

PROJECT_ROOT="$(find_maestro_root 2>/dev/null)" || exit 0
AFK_FILE="$PROJECT_ROOT/.otaman/afk"

# Fast path: no AFK file → no opinion, native prompt.
[[ -f "$AFK_FILE" ]] || exit 0

# Slow path: AFK on. The helper lives in otaman-bridge, so ask for an
# interpreter that can import it. None → no opinion, native prompt.
export PYTHONSAFEPATH=1  # never import otaman_bridge from the session's folder
PY="$(resolve_otaman_python "$HOOK_DIR/.." otaman_bridge.bridge_approval)" || {
    echo "otaman bridge: AFK is on but no python can import otaman_bridge; native prompt" >&2
    exit 0
}

OUTPUT="$(printf '%s' "$INPUT" | "$PY" -m otaman_bridge.bridge_approval)"
STATUS=$?

# Exit 2 is DENY to Claude Code, and python also exits 2 or 1 when it breaks.
# Only a deny the helper actually wrote may deny.
DENY='"permissionDecision"[[:space:]]*:[[:space:]]*"deny"'
if [[ $STATUS -eq 2 && "$OUTPUT" =~ $DENY ]]; then
    printf '%s\n' "$OUTPUT"
    # On exit 2 Claude Code reads the reason from stderr.
    printf 'otaman bridge: denied: %s\n' "$OUTPUT" >&2
    exit 2
fi
if [[ $STATUS -eq 0 ]]; then
    [[ -z "$OUTPUT" ]] || printf '%s\n' "$OUTPUT"
    exit 0
fi
echo "otaman bridge: helper failed (exit $STATUS); native prompt" >&2
exit 0
