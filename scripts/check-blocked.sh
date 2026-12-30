#!/usr/bin/env bash
# PreToolUse hook: blocks writes to CODE for a blocked task while its spec
# proposal is still pending approval.
#
# When an agent proposes a spec change and is waiting for approval, its
# tasks are recorded in .agents/blocked/{agent}.md. This hook prevents the
# agent from implementing against specs that don't exist yet.
#
# Scoping (issue #73): the deny is scoped two ways so a pending proposal
# never freezes *all* editing:
#   1. Self-heal — a blocked entry whose proposal already has an
#      approved/rejected human ack on the bus is treated as resolved and no
#      longer blocks, even if the entry hasn't been tombstoned in the file
#      yet. (Cheap: one ack-file stat per entry, never a bus scan.)
#   2. Path scope — only writes whose target is inside a repo THIS agent
#      owns are denied (that's where "implementing against specs" happens).
#      Coordination data (.agents/** bus/blocked/queue), scratchpad/tmp, and
#      other repos are always allowed. Editing your own blocked file to
#      clear it, or writing a scratch note, is never frozen.
#
# Input: JSON via stdin (PreToolUse protocol). Only Write|Edit reach this
#        hook (see hooks.json matcher), so tool_input.file_path is present.
# Output: JSON deny (exit 0) or silent allow (exit 0).
#
# Deny surfaces the reason via BOTH permissionDecisionReason (to the model)
# and systemMessage (to the operator), and exits 0 — NOT exit 2. Exit 2
# makes Claude Code ignore stdout JSON and use (empty) stderr, which is why
# the old "echo JSON; exit 2" form showed only a generic "denied" with no
# reason (issue #73).
#
# Exit codes:
#   0 — always (allow = no output; deny = JSON on stdout)

set -euo pipefail

# Read stdin (required by hook protocol)
INPUT="$(cat)"

# Find otaman root
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/_resolve.sh"

PROJECT_ROOT="$(find_maestro_root 2>/dev/null)" || exit 0

# Resolve agent identity for enforcement (F013): only the per-directory
# .otaman agent: marker is trusted — see resolve_enforcement_identity in
# _resolve.sh for why OTAMAN_AGENT env / current-agent are excluded here.
AGENT="$(resolve_enforcement_identity)" || exit 0
[[ -n "$AGENT" ]] || exit 0

# Check blocked tasks file
BLOCKED_FILE="$PROJECT_ROOT/.agents/blocked/$AGENT.md"
[[ -f "$BLOCKED_FILE" ]] || exit 0

BUS_ACKS="$PROJECT_ROOT/.agents/bus/active/acks"

# --- Collect ACTIVE blocked entries (self-heal resolved ones) --------------
# An entry starts at a line-leading `## Blocked:` header and owns the
# following `- **Proposal**:` line. Tombstoned entries begin with
# `<!-- ## Blocked:` so their header is not line-leading and never matches.
# An entry is "resolved" (skipped) when its proposal has an approved/rejected
# human ack on the bus — the same signal /otaman:approve writes.
ACTIVE_TITLES=""
ACTIVE_COUNT=0
UNVERIFIABLE_COUNT=0
PENDING_TITLES=()
PENDING_STEMS=()
_cur_title=""
_cur_proposal=""

_flush_entry() {
    if [[ -n "$_cur_title" ]]; then
        local resolved=0
        if [[ -n "$_cur_proposal" ]]; then
            local ackfile="$BUS_ACKS/${_cur_proposal}.human.ack"
            if [[ -f "$ackfile" ]]; then
                local ackc=""
                ackc="$(cat "$ackfile" 2>/dev/null || true)"
                if [[ "$ackc" == *approved* || "$ackc" == *rejected* ]]; then
                    resolved=1
                fi
            fi
        fi
        if [[ "$resolved" -eq 0 ]]; then
            # NOT yet active — only "the cheap ack stat did not clear it".
            # The terminal-stage derivation (2.4) decides, in one batched
            # call below, because a proposal stops pending in more ways than
            # a human ack: its change can be authored, spec-approved,
            # dispatched, implemented and ARCHIVED without an ack landing on
            # this stem. Entries like that stayed active forever and the
            # guard kept refusing writes for them — measured at 155 days
            # (core-agent 20261210T104424).
            PENDING_TITLES+=("$_cur_title")
            PENDING_STEMS+=("${_cur_proposal:-}")
        fi
    fi
    _cur_title=""
    _cur_proposal=""
    return 0
}

while IFS= read -r line || [[ -n "$line" ]]; do
    line="${line%$'\r'}"  # a file saved with Windows line endings
    if [[ "$line" == '## Blocked: '* ]]; then
        _flush_entry
        _cur_title="${line#'## Blocked: '}"
    elif [[ "$line" == *'**Proposal**:'* ]]; then
        p="${line#*'**Proposal**:'}"
        p="${p#"${p%%[![:space:]]*}"}"   # trim leading whitespace
        p="${p%%[[:space:]]*}"           # first whitespace-delimited token
        _cur_proposal="$p"
    fi
done < "$BLOCKED_FILE"
_flush_entry

# Nothing survived the ack stat → nothing to enforce, and no subprocess.
# This is the common case (an empty or fully-tombstoned blocked file), so the
# zero-subprocess fast path this hook is on is preserved: the resolver below
# runs ONLY when at least one entry would otherwise have blocked a write.
[[ "${#PENDING_TITLES[@]}" -eq 0 ]] && exit 0

# --- Terminal-stage derivation (2.4) --------------------------------------
# One batched call, never one per entry. The predicate is core's
# (otaman_core.tracker_resolution, core #138) and cli already consumes it, so
# this is a third consumer of one home rather than a third implementation.
#
# A PreToolUse hook can afford this spawn because it is gated behind the
# fast path above — unlike bus-status-hook.sh, which runs per prompt and
# documents why it stays subprocess-free.
BLOCKED_RESOLVER="$SCRIPT_DIR/blocked_resolve.py"
CHANGES_DIR=""
SPECS_REL="$(sed -n '/^specs:/,/^[^[:space:]]/s/^[[:space:]]*path:[[:space:]]*\(.*\)$/\1/p' \
    "$PROJECT_ROOT/platform.yaml" 2>/dev/null | head -1 | tr -d '\r')"
SPECS_REL="${SPECS_REL%\"}"; SPECS_REL="${SPECS_REL#\"}"
[[ -n "$SPECS_REL" ]] && CHANGES_DIR="$PROJECT_ROOT/$SPECS_REL/openspec/changes"

RESOLVED_LINES=""
if [[ -f "$BLOCKED_RESOLVER" && -n "$CHANGES_DIR" ]]; then
    BLOCKED_PY="$(resolve_otaman_python "$(dirname "$SCRIPT_DIR")" \
        otaman_core.tracker_resolution 2>/dev/null)" || BLOCKED_PY=""
    if [[ -n "$BLOCKED_PY" ]]; then
        set +e
        RESOLVED_LINES="$("$BLOCKED_PY" "$BLOCKED_RESOLVER" "$CHANGES_DIR" "$BUS_ACKS" \
            "${PENDING_STEMS[@]}" 2>/dev/null)"
        set -e
    fi
fi

# FAIL CLOSED, and this is deliberate rather than convenient: if the
# derivation could not run, every surviving entry keeps blocking exactly as
# it did before 2.4. A guard that stops guarding because core moved, or a
# path changed, is the failure this hook cannot have — but it is reported as
# a could-not-tell rather than counted as a live proposal.
for idx in "${!PENDING_TITLES[@]}"; do
    _t="${PENDING_TITLES[$idx]}"
    _s="${PENDING_STEMS[$idx]:-}"
    _state="unverifiable"
    if [[ -n "$_s" && -n "$RESOLVED_LINES" ]]; then
        _line="$(printf '%s\n' "$RESOLVED_LINES" | grep -F "$_s"$'\t' | head -1)"
        [[ -n "$_line" ]] && _state="$(printf '%s' "$_line" | cut -f2)"
    fi
    case "$_state" in
        resolved)
            continue
            ;;
        unverifiable)
            UNVERIFIABLE_COUNT=$((UNVERIFIABLE_COUNT + 1))
            ;;
    esac
    ACTIVE_COUNT=$((ACTIVE_COUNT + 1))
    if [[ -z "$ACTIVE_TITLES" ]]; then
        ACTIVE_TITLES="$_t"
    else
        ACTIVE_TITLES="$ACTIVE_TITLES, $_t"
    fi
done

# Every entry turned out to have stopped pending → do not block.
[[ "$ACTIVE_COUNT" -eq 0 ]] && exit 0

# --- Resolve the write target ----------------------------------------------
json_get() {
    local json="$1" key="$2"
    echo "$json" | sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" | head -1
}

TARGET_PATH="$(json_get "$INPUT" "file_path")"
# No file_path (unexpected for Write/Edit) → can't scope, don't block.
[[ -n "$TARGET_PATH" ]] || exit 0

# Resolve to absolute (dir may exist even if the file is new).
if [[ -d "$(dirname "$TARGET_PATH" 2>/dev/null)" ]]; then
    TARGET_PATH="$(cd "$(dirname "$TARGET_PATH")" 2>/dev/null && pwd)/$(basename "$TARGET_PATH")" || true
fi
TARGET_PATH="${TARGET_PATH%/}"
TARGET_PATH="$(path_key "$TARGET_PATH")"

# --- Is the target inside a repo THIS agent owns? --------------------------
OWNERSHIP_FILE="$PROJECT_ROOT/.agents/ownership.json"
# No ownership map → can't scope. Match check-ownership.sh's degraded
# behaviour (it also can't proceed) and ALLOW rather than blanket-deny.
[[ -f "$OWNERSHIP_FILE" ]] || exit 0

# Parse path/owner pairs (same order, 1:1) — mirrors check-ownership.sh.
REPO_PATHS="$(sed -n 's/.*"path"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$OWNERSHIP_FILE")"
REPO_OWNERS="$(sed -n 's/.*"owner"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$OWNERSHIP_FILE")"

i=0
while IFS= read -r line; do PATHS_ARR[i]="$line"; i=$((i + 1)); done <<< "$REPO_PATHS"
i=0
while IFS= read -r line; do OWNERS_ARR[i]="$line"; i=$((i + 1)); done <<< "$REPO_OWNERS"

IN_OWNED_REPO=0
for idx in "${!PATHS_ARR[@]}"; do
    REPO_REL="${PATHS_ARR[$idx]}"
    REPO_OWNER="${OWNERS_ARR[$idx]:-}"
    [[ -n "$REPO_REL" && "$REPO_OWNER" == "$AGENT" ]] || continue
    REPO_ABS="$(cd "$PROJECT_ROOT/$REPO_REL" 2>/dev/null && path_key "$(pwd)")" || continue
    if [[ "$TARGET_PATH" == "$REPO_ABS"/* || "$TARGET_PATH" == "$REPO_ABS" ]]; then
        IN_OWNED_REPO=1
        break
    fi
done

# Target is coordination data, scratchpad, or another agent's repo → allow.
# (Another agent's repo is denied separately by check-ownership.sh.)
[[ "$IN_OWNED_REPO" -eq 1 ]] || exit 0

# --- Deny: target is code in the agent's own repo, with an active block ----
REASON="BLOCKED: ${ACTIVE_COUNT} pending spec proposal(s) awaiting approval: ${ACTIVE_TITLES}. "
# Report the split by CAUSE, not just the count. "N pending" hides the
# difference between a proposal genuinely awaiting a human and one whose
# status could not be established at all — and the second is a did-not-check
# that the reader would otherwise read as a did-check. Measured on this bus:
# of 23 unacked trackers only 8 can be linked to a change at all
# (core-agent 20261210T110128), so the unverifiable share is the normal case
# rather than an edge one.
if [[ "$UNVERIFIABLE_COUNT" -gt 0 ]]; then
    REASON="${REASON}Of those, ${UNVERIFIABLE_COUNT} could NOT be checked against a change — no change cites the tracker, or its change is unparseable — so their status is unknown rather than known-pending. "
fi
REASON="${REASON}Editing code in your own repo while a proposal is pending is treated as implementing against an unapproved spec. "
REASON="${REASON}Coordination files (.agents/ bus, blocked, queue), scratchpad, and other repos remain editable. "
REASON="${REASON}To proceed: wait for the spec-change-approved + spec-change messages (run /otaman:check), "
REASON="${REASON}or if a proposal is already approved/withdrawn, clear it with: otaman blocked --clear \"<title>\"."

# JSON-escape (backslashes first, then quotes; reason is single-line).
esc() { printf '%s' "$1" | sed 's/\\/\\\\/g; s/"/\\"/g'; }
R_ESC="$(esc "$REASON")"

printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"%s"},"systemMessage":"%s"}\n' "$R_ESC" "$R_ESC"
exit 0
