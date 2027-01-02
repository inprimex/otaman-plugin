#!/usr/bin/env bash
# PostToolUse, PostToolUseFailure, UserPromptSubmit: the session goes on, so a
# wait that hooks/waiting-set.sh recorded is over. (session-watchdog 3.3, 3.5)
#
# PostToolUse fires after every tool. Unless THIS session is waiting, only
# builtins run: no subshell and no external command. The one exception is an
# input over 4 KB, which is handed to `cat` (exec, so still one process) to be
# drained: bash reads a pipe byte by byte, 0.35 s per megabyte.
set -u
export LC_ALL=C

HEAD=""
IFS= read -r -d '' -n 4096 HEAD

SESSION=""
RE='"session_id"[[:space:]]*:[[:space:]]*"([A-Za-z0-9_][A-Za-z0-9_.-]*)"'
[[ "$HEAD" =~ $RE ]] && SESSION="${BASH_REMATCH[1]}"

MARK="${HOME:-}/.otaman/waiting/$SESSION"
if [[ -z "$SESSION" || ! -f "$MARK" ]]; then
    (( ${#HEAD} < 4096 )) && exit 0
    exec cat >/dev/null
fi

(( ${#HEAD} < 4096 )) || cat >/dev/null

# Not `${BASH_SOURCE%/*}`: a Windows path may have no `/` to cut at.
HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/_waiting.sh
source "$HOOK_DIR/../scripts/_waiting.sh" 2>/dev/null || exit 0

FILE=""
IFS= read -r FILE < "$MARK"
read_wait "$FILE"
# Anything else was set by the agent or another writer since, and stays.
if [[ "$WAIT_STATE" == "waiting" && "$WAIT_BY" == "human" ]]; then
    # A wait that began with no task leaves nothing to be working on.
    NEXT=working
    [[ -n "${WAIT_TASK//[[:space:]]/}" ]] || NEXT=idle
    write_wait "$FILE" "$NEXT" null || exit 0
fi
rm -f "$MARK" 2>/dev/null
exit 0
