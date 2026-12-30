#!/usr/bin/env bash
# PreToolUse hook: requires fresh, in-turn confirmation before a Bash call
# matching a curated destructive-command pattern executes — regardless of
# the session's permission-mode configuration, and uniformly for the
# top-level orchestrating session AND any forked/delegated subagent.
#
# Why "uniformly for forks": written instructions ("do not commit") do not
# bind a fork acting on self-discovered work — a fork inherits the parent's
# full context, including many legitimately-modeled autonomous merges
# earlier in the same session. PreToolUse hooks fire on every Bash
# invocation the same way regardless of caller, because hook config is
# repo/session-level, not conversational state (destructive-op-guard D1/D2,
# incident otaman-plugin#24, commit 9258903, 2026-09-01).
#
# Two curated classes (v1 — changes only by spec delta, D5):
#   publish/merge  — ALWAYS confirm (no working-tree check): `gh pr merge`;
#                    `git push` to main/master or with
#                    --force/--force-with-lease; `gh repo delete`;
#                    `git branch -D`/`git push --delete` targeting
#                    main/master, or any remote branch delete (inherently
#                    shared — it exists on origin).
#   working-tree   — confirm ONLY when `git status --porcelain` is
#                    non-empty in cwd (D4 — a clean tree passes silently to
#                    avoid confirmation fatigue): `git reset --hard`,
#                    `git checkout -f`, `git clean -f` (folds in the
#                    deferred 2026-07-02 otaman-runner incident: a
#                    stash-first instruction did not stop this command
#                    class from destroying uncommitted edits).
#
# Local widening (D3/D5): a repo may add extra patterns to
# .claude/destructive-op-patterns.local (one per line, "<class>:<literal
# substring>", class is "merge" or "worktree"; # comments and blank lines
# ignored) — `otaman init --update` never overwrites this file once it
# exists. The baseline list above ships in THIS script and changes only by
# a spec delta to destructive-op-guard, never ad-hoc.
#
# Input: JSON via stdin (PreToolUse protocol) — only Bash reaches this
#        hook (see hooks.json matcher), so tool_input.command is present.
# Output: a match emits
#   {"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask",
#    "permissionDecisionReason":"..."},"systemMessage":"..."}
#   naming the matched pattern — "ask" (not "deny") re-prompts for approval
#   in THIS turn regardless of permission mode, the same convention used by
#   hooks/bridge-approval.sh. No match: exit 0, no output (silent allow).
#
# Exit codes:
#   0 — always (allow = no output; ask = JSON on stdout)

set -euo pipefail

INPUT="$(cat)"

json_get() {
    local json="$1" key="$2"
    echo "$json" | sed -n "s/.*\"${key}\"[[:space:]]*:[[:space:]]*\"\([^\"]*\)\".*/\1/p" | head -1
}

TOOL_NAME="$(json_get "$INPUT" "tool_name")"
# PowerShell runs the same git and gh commands; on Windows it is the main shell.
[[ "$TOOL_NAME" == "Bash" || "$TOOL_NAME" == "PowerShell" ]] || exit 0

# shellcheck source=_resolve.sh
source "$(dirname "${BASH_SOURCE[0]}")/_resolve.sh"

COMMAND="$(command_text "$INPUT")"
[[ -n "$COMMAND" ]] || exit 0

# One entry per command the call runs, quoted text kept but never split.
SEGMENTS=()
while IFS= read -r _line; do
    _line="${_line%$'\r'}"
    [[ "$_line" == "S "* ]] && SEGMENTS+=("${_line#S }")
done < <(scan_command "$INPUT" "$TOOL_NAME")

# Emit a PreToolUse "ask" (fresh confirmation required this turn) with the
# reason in BOTH permissionDecisionReason (to the model) and systemMessage
# (to the operator), then exit 0 — matching check-blocked.sh/
# check-ownership.sh's exit-0-not-2 convention (exit 2 discards stdout
# JSON, issue #73).
_ask() {
    local reason="$1"
    local esc
    esc="$(printf '%s' "$reason" | sed 's/\\/\\\\/g; s/"/\\"/g')"
    printf '{"hookSpecificOutput":{"hookEventName":"PreToolUse","permissionDecision":"ask","permissionDecisionReason":"%s"},"systemMessage":"%s"}\n' "$esc" "$esc"
    exit 0
}

# --- command position, not substring (2026-09-25) --------------------------
#
# The triggers were `case "$COMMAND" in *"gh pr merge"*)` — a substring match
# anywhere in the command text. So a command that MENTIONS a dangerous
# operation was gated as if it PERFORMED one:
#
#     echo 'run gh pr merge when ready'      -> asked
#     grep -rn 'gh pr merge' scripts/        -> asked
#     git commit -F - <<'EOF' ... gh pr merge ... EOF ; git push   -> asked
#
# Reading about the guard tripped the guard. Measured by deploy-agent against
# the INSTALLED hook (20260925T144213); it accounted for most of the day's
# halts, including the one that blocked the commit fixing the guard. It is not
# specific to `gh pr merge` — `gh repo delete` and the push patterns had it
# too, for every caller.
#
# Fix: only match when the pattern begins a COMMAND. command_scan.awk splits
# the call into the commands it runs, aware of quotes and heredocs, and each is
# tested from its start. That keeps `echo '... gh pr merge ...'` and a commit
# message that names a dangerous command out, while `a && gh pr merge 5` and
# `echo $(gh pr merge 5)` stay in.
#
# The match is left in MATCHED, so flags and branch names are read from the
# command that runs, not from the rest of the call: `git push origin feat` next
# to `gh pr create --base main` is not a push to main.
MATCHED=()
_runs_command() {
    local pattern="$1" segment
    MATCHED=()
    for segment in ${SEGMENTS[@]+"${SEGMENTS[@]}"}; do
        case "$segment" in
            "$pattern"*) MATCHED+=("$segment") ;;
        esac
    done
    [[ "${#MATCHED[@]}" -gt 0 ]]
}

# --- caller discrimination (destructive-op-guard, 2026-09-25) --------------
#
# `agent_id` / `agent_type` appear in the PreToolUse payload ONLY when the
# call originates inside a subagent; a main-thread call carries neither.
# `session_id` is IDENTICAL for both and must never be used for this.
# https://code.claude.com/docs/en/agent-sdk/hooks
#
# This is the discriminator the `gh pr merge` trigger was always describing
# in its own message ("a forked/delegated session merging a PR it opened on
# its own initiative") but never actually inspected.
#
# Depends on a documented Claude Code contract. If that contract changes,
# this degrades toward asking MORE, not less: an unrecognised payload has no
# agent_id, which... would read as main-thread. So the safe direction is not
# automatic — `tests/test_hook_contract.py::TestPayloadContractIsPinned` and
# `TestAgentIdBothDirections` fail loudly if the field names this relies on
# stop appearing, or if the fork/main-thread answers stop differing (hvm 2.1).
# That suite is also run against a CANDIDATE harness before the fleet's pin
# moves, which is the only point at which this can be caught before it bites.
_is_subagent_call() {
    printf '%s' "$INPUT" | grep -q '"agent_id"[[:space:]]*:[[:space:]]*"[^"]' && return 0
    printf '%s' "$INPUT" | grep -q '"agent_type"[[:space:]]*:[[:space:]]*"[^"]' && return 0
    return 1
}

# --- publish/merge class: always confirm, no working-tree check -----------

if _runs_command "gh pr merge"; then
        # Scoped 2026-09-25 to the case this message always named. The
        # unscoped trigger cost ~11h of fleet delivery in one day across
        # three halts, all on already-approved work: `ask` is answerable
        # only by a human present in THAT turn, so for an agent delivering
        # accepted work autonomously it is not a prompt but a permanent
        # halt — it cannot time out, cannot self-resolve, and cannot be
        # reached by a bus message.
        #
        # A main-thread merge already has the confirmation this guard wants:
        # the human typed the instruction in the turn that produced it. That
        # is why the same command through the same guard succeeded for a
        # human-driven session and froze an autonomous one — a difference
        # the guard was not inspecting.
        #
        # The fork case keeps the floor, unchanged and unconditional.
        if _is_subagent_call; then
            _ask "destructive-op-guard: 'gh pr merge' from a delegated/forked agent requires fresh confirmation this turn, regardless of permission mode — a fork merging a PR it opened on its own initiative is exactly the incident this guard exists to catch (otaman-plugin#24, 2026-09-01). Confirm you intend THIS merge, right now."
        fi
fi

if _runs_command "gh repo delete"; then
    _ask "destructive-op-guard: 'gh repo delete' is irreversible and requires fresh confirmation this turn."
fi

if _runs_command "git push"; then
    PUSHES="$(printf '%s\n' "${MATCHED[@]}")"
    # `--force-with-lease=<ref>:<sha>` is left alone: it can only replace the
    # exact commit it names, and agents use it to rebase their own branches.
    if echo "$PUSHES" | grep -qE '(^|[[:space:]])(--force|--force-with-lease|-[a-zA-Z]*f[a-zA-Z]*)([[:space:]]|$)'; then
        _ask "destructive-op-guard: force-push requires fresh confirmation this turn — a history rewrite on a shared branch cannot be undone by the pusher alone."
    fi

    if [[ "$PUSHES" == *"--delete"* ]]; then
        _ask "destructive-op-guard: deleting a remote branch is a shared, hard-to-reverse operation — requires fresh confirmation this turn."
    fi

    # Matches an EXPLICIT main/master mention only (boundary chars exclude
    # /.- so a branch merely containing "main" as a fragment, e.g.
    # feature/main-fix, does not false-positive). v1 deliberately does NOT
    # try to resolve a bare `git push`/`git push origin` (no branch named)
    # against the current checkout — reliably distinguishing "no branch
    # argument at all" from "a real non-main branch argument" from the
    # command string alone is not robust; start narrow (D5), widen via a
    # spec delta if a bare-push-to-main incident is ever observed.
    if echo "$PUSHES" | grep -qE '(^|[^A-Za-z0-9_/.-])(main|master)([^A-Za-z0-9_/.-]|$)'; then
        _ask "destructive-op-guard: pushing to 'main'/'master' requires fresh confirmation this turn."
    fi
fi

if _runs_command "git branch -D" || _runs_command "git branch --delete --force"; then
    if printf '%s\n' "${MATCHED[@]}" | grep -qE '(^|[[:space:]])(main|master)([[:space:]]|$)'; then
        _ask "destructive-op-guard: force-deleting 'main'/'master' requires fresh confirmation this turn."
    fi
fi

# --- working-tree-destructive class: confirm only on a dirty tree (D4) ----

if _runs_command "git reset --hard" || _runs_command "git checkout -f" \
    || _runs_command "git checkout --force" || _runs_command "git clean -f" \
    || _runs_command "git clean --force"; then
    if [[ -n "$(git status --porcelain 2>/dev/null || true)" ]]; then
        _ask "destructive-op-guard: the working tree has uncommitted modifications — this command would destroy them irrecoverably. Requires fresh confirmation this turn (the 2026-07-02 otaman-runner incident: a standing stash-first instruction did not stop this same command class from destroying uncommitted edits)."
    fi
fi

# --- local widening (D3/D5): extra repo-specific patterns -----------------

LOCAL_PATTERNS=".claude/destructive-op-patterns.local"
if [[ -f "$LOCAL_PATTERNS" ]]; then
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"  # a file saved with Windows line endings
        [[ -z "$line" || "$line" == \#* ]] && continue
        local_class="${line%%:*}"
        local_pattern="${line#*:}"
        [[ -n "$local_pattern" ]] || continue
        case "$COMMAND" in
            *"$local_pattern"*)
                if [[ "$local_class" == "worktree" ]]; then
                    if [[ -n "$(git status --porcelain 2>/dev/null || true)" ]]; then
                        _ask "destructive-op-guard (locally widened, .claude/destructive-op-patterns.local): '${local_pattern}' matched with uncommitted modifications in the working tree — requires fresh confirmation this turn."
                    fi
                else
                    _ask "destructive-op-guard (locally widened, .claude/destructive-op-patterns.local): '${local_pattern}' requires fresh confirmation this turn."
                fi
                ;;
        esac
    done < "$LOCAL_PATTERNS"
fi

exit 0
