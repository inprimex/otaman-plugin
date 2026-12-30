#!/usr/bin/env bash
# PreToolUse hook: blocks writes to repos not owned by the current agent.
# Also enforces spec write-protection and contract file protection.
#
# Pure bash — no Python, no grep -P. Portable across Linux, macOS, WSL,
# and Windows Git Bash.
#
# Input: JSON via stdin with fields:
#   tool_name    — the tool being called (Write, Edit, Bash)
#   tool_input   — object with the tool parameters (e.g. file_path)
#
# Output (JSON to stdout):
#   On block: {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"..."},"systemMessage":"..."}
#   On allow: exit 0 (no output needed)
#
# Claude Code validates hookSpecificOutput — `hookEventName` is required.
# The deny reason MUST ride in permissionDecisionReason (surfaced to the
# model) AND systemMessage (surfaced to the operator), with exit 0. Exit 2
# makes Claude Code ignore stdout JSON and read (empty) stderr instead, so
# the reason is lost and only a generic "denied" shows — the same opacity
# bug fixed in check-blocked.sh (issue #73).
#
# Exit codes:
#   0 — always (allow = no output; deny = JSON on stdout via _deny)

set -euo pipefail

# Read stdin
INPUT="$(cat)"

# --- Find project root (shared resolver) ---
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
source "$SCRIPT_DIR/_resolve.sh"

PROJECT_ROOT="$(find_maestro_root 2>/dev/null)" || exit 0

OWNERSHIP_FILE="$PROJECT_ROOT/.agents/ownership.json"

# Resolve agent identity for enforcement (F013): only the per-directory
# .otaman agent: marker is trusted — see resolve_enforcement_identity in
# _resolve.sh for why OTAMAN_AGENT env / current-agent are excluded here.
# `&& ... || ...` rather than a bare assignment: `set -e` is in force, so a
# non-zero return from the resolver would abort the hook before it could act
# on the code. The old line absorbed that with `|| exit 0`, which is exactly
# what discarded the 1-vs-3 distinction.
CURRENT_AGENT="$(resolve_enforcement_identity)" && _identity_rc=0 || _identity_rc=$?

# --- Portable JSON value extraction (no grep -P, no python) ---
# Extracts the value for a given key from a JSON string.
# Works for simple string values: "key": "value"
json_get() {
    local json="$1"
    local key="$2"
    echo "$json" | sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" | head -1
}

# --- Whole command, embedded quotes included ---
# json_get stops at the first quote character, escaped or not. PowerShell
# commands quote their paths, so they are read to the real end of the JSON
# string and unescaped (\n becomes a newline, \X becomes X).
json_get_command() {
    printf '%s' "$1" | tr -d '\r\n' \
        | sed -n 's/.*"command"[[:space:]]*:[[:space:]]*"\(\([^"\\]\|\\.\)*\)".*/\1/p' \
        | sed -e 's/\\\\/\x01/g' -e 's/\\r//g' -e 's/\\n/\n/g' -e 's/\\t/ /g' \
            -e 's/\\\(.\)/\1/g' -e 's/\x01/\\/g'
}

# --- Deny helper ---
# Emit a PreToolUse deny with the reason in BOTH permissionDecisionReason
# (to the model) and systemMessage (to the operator), then exit 0. Exit 0 —
# NOT 2 — is what makes Claude Code honour the stdout JSON; exit 2 discards
# it and surfaces only a generic "denied". Pass the RAW reason (with real
# double-quotes); this helper JSON-escapes it (backslashes first, then
# quotes; single-line).
_deny() {
    local reason="$1"
    local esc
    esc="$(printf '%s' "$reason" | sed 's/\\/\\\\/g; s/"/\\"/g')"
    printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"deny","permissionDecisionReason":"%s"},"systemMessage":"%s"}\n' "$esc" "$esc"
    exit 0
}

# FAILS CLOSED only where the CLI ASKED and found nothing (exit 3). This used
# to `exit 0` on every unresolved identity, so an agent nobody could name
# wrote anywhere, silently — the ownership-hook member of the fail-open family
# (dispatch gate, this, core's ci-ok).
#
# Exit 3 is cli's UNRESOLVED_BUT_CAPABLE: a build old enough to lack
# --resolve-only prints a banner and exits 0, so it can NEVER emit 3. Seeing 3
# therefore proves the chain ran and found nothing — a genuinely
# unattributable write.
#
# Anything else means the environment could not answer (no CLI, pre-F013
# build), and that MUST still allow. A lagging bundle is this fleet's designed
# steady state, not an anomaly, and denying there would brick ordinary work on
# most tenants most of the time —
# test_stale_cli_banner_output_fails_open_not_garbage_deny is load-bearing.
#
# Denial is per-WRITE via _deny, not per-session: reads and reasoning continue.
if (( _identity_rc == 3 )); then
    _deny "BLOCKED: the acting agent could not be identified, so repo ownership cannot be checked — refusing an unattributable write. Set \`agent:\` in this repo's .otaman marker, or run \`otaman whoami --resolve-only\` to see why the identity chain resolves to nothing."
fi

# --- Structural-key commit guard (otaman-meta-ownership 1.1) ---
#
# The otaman folder has an owner now, and the owner MERGES structure rather
# than approving it: platform.yaml's structural keys re-point who owns what,
# who hears what, and which repos exist. A commit touching one is refused
# naming the key, even from the owner.
#
# WHY A COMMIT GUARD AND NOT A WRITE GUARD. A PreToolUse write hook sees only
# `file_path` through this script's flat JSON reader; the proposed content
# arrives as escaped multi-line text it cannot parse. A commit has
# `git diff --cached`, so the before/after are both real files and the
# comparison is exact rather than heuristic. Editing platform.yaml stays
# free — it is landing the change that needs the human.
#
# WHY NO AUTHORIZATION LOOKUP, AND WHY THE REFUSAL IS FINAL. The
# delivery-envelope registry classes this kind of action LIMITED: never
# pre-authorizable. So there is nothing to look up — and nothing an approval
# can flip either. THE HUMAN MAKES THE CHANGE; the agent hands it over.
#
# `permissionDecision: "ask"` would let an approval land it in-session, and is
# the wrong trade here: `ask` can only be answered by a human present in that
# turn, so for an agent working autonomously it is not a prompt but a halt
# that cannot time out and cannot be reached by a bus message. That shape cost
# ~11h of fleet delivery on 2026-09-25 and is why the destructive-op guard was
# scoped. `deny` is final on purpose.
#
# The first version of this refusal said "land it once they answer", which
# promised a path the code does not implement — an agent following it would
# emit, get an answer, retry, and be refused again. Corrected: the message now
# says who lands it.
#
# FAILS OPEN only where it genuinely cannot tell (no python, no git, no
# staged platform.yaml). It is a structural-change speed bump, not a security
# boundary — the human reviewing the PR is that — and a hook that refused
# every commit it could not analyse would be routed around within a day.
check_structural_commit() {
    local command="$1"
    case "$command" in
        *"git commit"*|*"git"*" "*"commit"*) ;;
        *) return 0 ;;
    esac

    local meta_root
    meta_root="$(git rev-parse --show-toplevel 2>/dev/null)" || return 0
    [[ -f "$meta_root/platform.yaml" ]] || return 0

    git -C "$meta_root" diff --cached --name-only 2>/dev/null \
        | grep -qx "platform.yaml" || return 0

    local py
    py="$(resolve_otaman_python "$(dirname "$SCRIPT_DIR")" 2>/dev/null)" || return 0
    [[ -n "$py" ]] || return 0

    local changed
    changed="$("$py" - "$meta_root" <<'PYEOF' 2>/dev/null
import subprocess
import sys

try:
    import yaml
except Exception:
    sys.exit(0)

from otaman_plugin.generate_agent_config import structural_keys_changed

root = sys.argv[1]


def _load(text):
    try:
        return yaml.safe_load(text) or {}
    except Exception:
        return None


staged = subprocess.run(
    ["git", "-C", root, "show", ":platform.yaml"],
    capture_output=True, text=True,
)
head = subprocess.run(
    ["git", "-C", root, "show", "HEAD:platform.yaml"],
    capture_output=True, text=True,
)
if staged.returncode != 0 or head.returncode != 0:
    sys.exit(0)

after, before = _load(staged.stdout), _load(head.stdout)
# Unparseable on either side: say nothing rather than guess which keys moved.
if after is None or before is None:
    sys.exit(0)

# The comparison is NOT done here: omg 1.1 requires the server-side gate
# to re-check it with the SAME function, and two copies of "what counts as
# structural" would defend two different answers.
print(" ".join(structural_keys_changed(before, after)))
PYEOF
)" || return 0

    [[ -n "$changed" ]] || return 0
    _deny "BLOCKED: this commit changes structural platform.yaml key(s): ${changed}. Structural keys re-point who owns what, who hears what, and which repos exist — the owner MERGES them, the human AUTHORIZES them, so this refuses even for the owner. THE HUMAN LANDS THIS, NOT YOU: there is no approval that lets this commit through, by design. Emit a decision-required naming the key and what it changes, and hand the edit over — do not retry after they answer, you will be refused again. Non-structural keys commit normally; unstage platform.yaml to proceed with the rest."
}

# Runs BEFORE the identity gate, deliberately. Ownership checks are about WHO
# is writing and fail open when nobody can be named; this one is about WHAT
# the commit touches, and the requirement is explicit that it applies "even
# when committed by the owner". An unidentifiable committer is if anything
# more reason to ask about structure, not less.
case "$(json_get "$INPUT" "tool_name")" in
    Bash) check_structural_commit "$(json_get "$INPUT" "command")" ;;
    PowerShell) check_structural_commit "$(json_get_command "$INPUT")" ;;
esac

[[ -n "$CURRENT_AGENT" ]] || exit 0

# --- knowledge-v2 3.1: partition write guard -------------------------------
#
# `.agents/` is otherwise open to every agent (coordination files are shared).
# Knowledge entries are the exception: any agent READS any partition, but only
# the partition owner WRITES to it and authors its index line. Contributions to
# someone else's partition travel the bus.
#
# Scope, stated plainly rather than implied: this guards EDITS to entries that
# already exist, which is the out-of-band-edit vector. A brand-new entry has no
# `function:` on disk to check, so creating one by hand is not caught here —
# that is doctor's ownership-violation flag (knowledge-v2 2.2, cli). The
# sanctioned writer is `otaman knowledge add`, which sets the partition itself.
#
# Deliberately only reached for paths under .agents/knowledge/: resolving an
# owner costs a python spawn, and this hook runs on every Write and Edit.
check_knowledge_partition() {
    local target="$1"
    local kdir
    kdir="$(path_key "$PROJECT_ROOT/.agents/knowledge")"
    [[ "$target" == "$kdir/"* ]] || return 0
    [[ -f "$target" ]] || return 0

    local function_name
    function_name="$(sed -n 's/^function:[[:space:]]*\(.*\)$/\1/p' "$target" | head -1)"
    function_name="${function_name//\'/}"
    function_name="${function_name//\"/}"
    function_name="${function_name%"${function_name##*[![:space:]]}"}"
    [[ -n "$function_name" ]] || return 0

    local py owner
    py="$(resolve_otaman_python "$(dirname "$SCRIPT_DIR")" 2>/dev/null)" || return 0
    owner="$("$py" - "$PROJECT_ROOT/platform.yaml" "$function_name" <<'PYEOF' 2>/dev/null
import sys
try:
    import yaml
except Exception:
    raise SystemExit(0)
try:
    with open(sys.argv[1], encoding="utf-8") as fh:
        cfg = yaml.safe_load(fh) or {}
except Exception:
    raise SystemExit(0)
parts = (((cfg.get("program") or {}).get("processes") or {}).get("knowledge") or {}).get(
    "partitions"
) or {}
print(parts.get(sys.argv[2], "") if isinstance(parts, dict) else "")
PYEOF
)"
    owner="$(printf '%s' "$owner" | tr -d '\r\n')"

    # No declared owner (the `support` case, or a program that has not adopted
    # partitions): nobody owns it, so nobody is trespassing.
    [[ -n "$owner" ]] || return 0
    [[ "$owner" == "$CURRENT_AGENT" ]] && return 0

    _deny "Knowledge partition '$function_name' is owned by $owner, not $CURRENT_AGENT. Any agent may READ any partition, but only its owner writes to it and authors its index line. Send your entry to $owner on the bus instead of editing $(basename "$target")."
}

# --- Extract tool_name ---
TOOL_NAME="$(json_get "$INPUT" "tool_name")"
[[ -n "$TOOL_NAME" ]] || exit 0

# --- Parse ownership map (needed for all tool types) ---
REPO_PATHS="$(sed -n 's/.*"path"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$OWNERSHIP_FILE")"
REPO_OWNERS="$(sed -n 's/.*"owner"[[:space:]]*:[[:space:]]*"\([^"]*\)".*/\1/p' "$OWNERSHIP_FILE")"

# Read into arrays using while loop (bash 3+ compatible)
i=0
while IFS= read -r line; do
    PATHS_ARR[i]="$line"
    i=$((i + 1))
done <<< "$REPO_PATHS"

i=0
while IFS= read -r line; do
    OWNERS_ARR[i]="$line"
    i=$((i + 1))
done <<< "$REPO_OWNERS"

# --- Spec write-protection ---
# Read specs.path from platform.yaml (if exists)
SPECS_ABS=""
SPECS_OWNER=""
PLATFORM_YAML="$PROJECT_ROOT/platform.yaml"
if [[ -f "$PLATFORM_YAML" ]]; then
    SPECS_REL="$(sed -n '/^specs:/,/^[a-z]/{s/^  path:[[:space:]]*//p;}' "$PLATFORM_YAML" | head -1 | tr -d '[:space:]')"
    if [[ -n "$SPECS_REL" ]]; then
        SPECS_ABS="$(cd "$PROJECT_ROOT/$SPECS_REL" 2>/dev/null && path_key "$(pwd)")" || SPECS_ABS=""
    fi
fi

# Find specs owner from ownership map
if [[ -n "$SPECS_ABS" ]]; then
    for idx in "${!PATHS_ARR[@]}"; do
        local_rel="${PATHS_ARR[$idx]}"
        local_abs="$(cd "$PROJECT_ROOT/$local_rel" 2>/dev/null && path_key "$(pwd)")" || continue
        if [[ "$local_abs" == "$SPECS_ABS" ]]; then
            SPECS_OWNER="${OWNERS_ARR[$idx]:-}"
            break
        fi
    done
fi

# --- Helper: check spec and contract write-protection ---
# Returns 0 if allowed, exits 2 if blocked
check_spec_protection() {
    local CHECK_PATH="$1"
    local CONTEXT="${2:-}"

    # Spec repo protection: only specs owner can write to spec files
    if [[ -n "$SPECS_ABS" && -n "$SPECS_OWNER" ]]; then
        if [[ "$CHECK_PATH" == "$SPECS_ABS"/* || "$CHECK_PATH" == "$SPECS_ABS" ]]; then
            if [[ "$CURRENT_AGENT" != "$SPECS_OWNER" ]]; then
                _deny "BLOCKED: Agent \"${CURRENT_AGENT}\" cannot write to specs (owned by ${SPECS_OWNER}). Use /otaman:propose to request spec changes${CONTEXT}"
            fi
        fi
    fi

    # Contract file protection: *.openapi.yaml, *.proto, */contracts/*, */schemas/*
    local BASENAME
    BASENAME="$(basename "$CHECK_PATH")"
    case "$BASENAME" in
        *.openapi.yaml|*.openapi.yml|*.swagger.yaml|*.swagger.yml|*.proto)
            # Contract file — only specs owner or repo owner can modify
            if [[ -n "$SPECS_OWNER" && "$CURRENT_AGENT" == "$SPECS_OWNER" ]]; then
                return 0  # Specs owner can modify contracts anywhere
            fi
            # Check if this is in the agent's own repo — repo owner can update their own contracts
            for idx in "${!PATHS_ARR[@]}"; do
                local repo_rel="${PATHS_ARR[$idx]}"
                local repo_abs
                repo_abs="$(cd "$PROJECT_ROOT/$repo_rel" 2>/dev/null && path_key "$(pwd)")" || continue
                if [[ "$CHECK_PATH" == "$repo_abs"/* && "${OWNERS_ARR[$idx]:-}" == "$CURRENT_AGENT" ]]; then
                    return 0  # Repo owner can modify contracts in their own repo
                fi
            done
            _deny "BLOCKED: Agent \"${CURRENT_AGENT}\" cannot modify contract files directly. Use /otaman:propose to request contract changes${CONTEXT}"
            ;;
    esac

    # Check path components for contracts/ or schemas/ directories
    case "$CHECK_PATH" in
        */contracts/*|*/schemas/*)
            if [[ -n "$SPECS_OWNER" && "$CURRENT_AGENT" == "$SPECS_OWNER" ]]; then
                return 0
            fi
            for idx in "${!PATHS_ARR[@]}"; do
                local repo_rel="${PATHS_ARR[$idx]}"
                local repo_abs
                repo_abs="$(cd "$PROJECT_ROOT/$repo_rel" 2>/dev/null && path_key "$(pwd)")" || continue
                if [[ "$CHECK_PATH" == "$repo_abs"/* && "${OWNERS_ARR[$idx]:-}" == "$CURRENT_AGENT" ]]; then
                    return 0  # Repo owner can modify contracts in their own repo
                fi
            done
            _deny "BLOCKED: Agent \"${CURRENT_AGENT}\" cannot modify contract/schema files directly. Use /otaman:propose${CONTEXT}"
            ;;
    esac

    return 0
}

# --- Helper: check a single absolute path against the ownership map ---
# Returns 0 if allowed, exits 2 if blocked
check_path_ownership() {
    local CHECK_PATH="$1"
    local CONTEXT="${2:-}"

    for idx in "${!PATHS_ARR[@]}"; do
        local REPO_REL="${PATHS_ARR[$idx]}"
        local REPO_OWNER="${OWNERS_ARR[$idx]:-}"
        [[ -n "$REPO_REL" && -n "$REPO_OWNER" ]] || continue

        local REPO_ABS
        REPO_ABS="$(cd "$PROJECT_ROOT/$REPO_REL" 2>/dev/null && path_key "$(pwd)")" || continue

        if [[ "$CHECK_PATH" == "$REPO_ABS"/* || "$CHECK_PATH" == "$REPO_ABS" ]]; then
            if [[ "$REPO_OWNER" == "$CURRENT_AGENT" ]]; then
                return 0  # Allowed
            else
                local REPO_NAME="$(basename "$REPO_ABS")"
                _deny "BLOCKED: Agent \"${CURRENT_AGENT}\" cannot write to ${REPO_NAME} (owned by ${REPO_OWNER})${CONTEXT}"
            fi
        fi
    done
    return 0  # Path is outside any repo — allow
}


# --- For Bash tool, scan for file-writing patterns targeting other repos ---
if [[ "$TOOL_NAME" == "Bash" ]]; then
    COMMAND="$(json_get "$INPUT" "command")"
    [[ -n "$COMMAND" ]] || exit 0


    # Extract potential target paths from redirect operators and common write commands
    # This is best-effort — not all Bash writes can be detected statically
    WRITE_TARGETS=""

    # Redirects: > or >> followed by a path
    for target in $(echo "$COMMAND" | sed -n 's/.*>[>]*[[:space:]]*\([^;|&[:space:]]*\).*/\1/gp'); do
        [[ -n "$target" && "$target" != "/dev/null" ]] && WRITE_TARGETS="$WRITE_TARGETS $target"
    done

    # tee command targets
    for target in $(echo "$COMMAND" | sed -n 's/.*tee[[:space:]]\+\(-a[[:space:]]\+\)\?\([^;|&[:space:]]*\).*/\2/gp'); do
        [[ -n "$target" ]] && WRITE_TARGETS="$WRITE_TARGETS $target"
    done

    if [[ -z "$WRITE_TARGETS" ]]; then
        exit 0  # No detectable file writes — allow
    fi

    # Check each detected write target against ownership
    for raw_target in $WRITE_TARGETS; do
        if [[ "$raw_target" == /* ]] || { _on_windows && [[ "$raw_target" == [A-Za-z]:* ]]; }; then
            CHECK_PATH="$raw_target"
        elif [[ -d "$(dirname "$raw_target" 2>/dev/null)" ]]; then
            CHECK_PATH="$(cd "$(dirname "$raw_target")" 2>/dev/null && pwd)/$(basename "$raw_target")" || continue
        else
            continue  # Can't resolve — skip
        fi

        CHECK_PATH="$(path_key "$CHECK_PATH")"
        check_spec_protection "$CHECK_PATH" " via Bash redirect"
        check_path_ownership "$CHECK_PATH" " via Bash redirect"
    done
    exit 0  # All targets allowed or unresolvable
fi

# --- PowerShell tool (Windows): redirects and the cmdlets that write a file ---
# Best-effort like the Bash scan above. A path built from a variable, a .NET
# call and a copy or move are not seen.
if [[ "$TOOL_NAME" == "PowerShell" ]]; then
    COMMAND="$(json_get_command "$INPUT")"
    [[ -n "$COMMAND" ]] || exit 0

    _arg="(\"[^\"]+\"|'[^']+'|[^[:space:]\"'|;&)}]+)"
    _writers='(set-content|add-content|clear-content|out-file|tee-object|new-item|remove-item|sc|ac|clc|tee|ni|ri|rm|del)'
    _redirect_re=">[[:space:]]*${_arg}(.*)"
    _named_re="[[:space:]]-(path|literalpath|filepath|lp|pspath)[[:space:]:]+${_arg}"
    _first_re="^${_writers}[[:space:]]+(-(force|append|recurse|nonewline)[[:space:]]+)*${_arg}"

    _check_ps_target() {
        local t="$1"
        t="${t#[\"\']}"
        t="${t%[\"\']}"
        case "$t" in
            ''|-*|'$'*|'&'*) return 0 ;;
        esac
        t="$(path_key "$t")"
        check_spec_protection "$t" " via PowerShell"
        check_path_ownership "$t" " via PowerShell"
    }

    shopt -s nocasematch
    while IFS= read -r segment; do
        segment="${segment#"${segment%%[![:space:]({]*}"}"
        if [[ "$segment" =~ ^${_writers}([[:space:]]|$) ]]; then
            if [[ "$segment" =~ $_named_re ]]; then
                _check_ps_target "${BASH_REMATCH[2]}"
            elif [[ "$segment" =~ $_first_re ]]; then
                _check_ps_target "${BASH_REMATCH[4]}"
            fi
        fi
        _tail="$segment"
        while [[ "$_tail" =~ $_redirect_re ]]; do
            _next="${BASH_REMATCH[2]}"
            _check_ps_target "${BASH_REMATCH[1]}"
            _tail="$_next"
        done
    done < <(printf '%s\n' "$COMMAND" | tr ';|' '\n\n' | sed 's/&&/\n/g')
    exit 0
fi

# --- For Write/Edit tools: check file_path ---
TARGET_PATH="$(json_get "$INPUT" "file_path")"
[[ -n "$TARGET_PATH" ]] || exit 0

# Resolve to absolute path
if [[ -d "$(dirname "$TARGET_PATH" 2>/dev/null)" ]]; then
    TARGET_PATH="$(cd "$(dirname "$TARGET_PATH")" 2>/dev/null && pwd)/$(basename "$TARGET_PATH")" || true
fi

# Normalize: remove trailing slash
TARGET_PATH="${TARGET_PATH%/}"
TARGET_PATH="$(path_key "$TARGET_PATH")"

check_spec_protection "$TARGET_PATH"
check_knowledge_partition "$TARGET_PATH"
check_path_ownership "$TARGET_PATH"

# Target is outside any repo (e.g., .agents/ directory) — allow
exit 0
