#!/usr/bin/env bash
# Notification and StopFailure: the session has stopped and waits for a human.
# (session-watchdog 3.1, 3.2)
#
#   1. Record the agent as `waiting`, `blocked_by: human`, keeping task and
#      change. An error also records its kind as `reason`.
#   2. Remember that this session did so, for hooks/waiting-clear.sh.
#   3. With AFK on, hand the event to otaman-bridge, which sends the message.
#
# Nothing from the screen is read or stored. Prints nothing on stdout and
# always exits 0: this hook must never disturb the session.
set -u

HOOK_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
# shellcheck source=../scripts/_resolve.sh
source "$HOOK_DIR/../scripts/_resolve.sh" 2>/dev/null || exit 0
# shellcheck source=../scripts/_waiting.sh
source "$HOOK_DIR/../scripts/_waiting.sh" 2>/dev/null || exit 0

INPUT="$(cat)"

field() {  # field <name> → the string value of a top-level key, or nothing
    local re="\"$1\"[[:space:]]*:[[:space:]]*\"([^\"]*)\""
    [[ "$INPUT" =~ $re ]] && printf '%s' "${BASH_REMATCH[1]}"
}

# What is awaited. Anything not listed (idle_prompt above all) is not a wait.
REASON=""
case "$(field hook_event_name)" in
    Notification)
        case "$(field notification_type)" in
            permission_prompt) WAITING_FOR="a permission or an answer" ;;
            elicitation_dialog|elicitation_url_dialog) WAITING_FOR="a form" ;;
            agent_needs_input) WAITING_FOR="an answer" ;;
            *) exit 0 ;;
        esac
        ;;
    StopFailure)
        case "$(field error)" in
            rate_limit) REASON="usage limit" ;;
            authentication_failed|oauth_org_not_allowed|cloud_credential_error)
                REASON="failed sign-in" ;;
            billing_error) REASON="billing problem" ;;
            account_on_hold) REASON="account on hold" ;;
            server_error) REASON="server error" ;;
            *) exit 0 ;;
        esac
        WAITING_FOR="$REASON"
        ;;
    *) exit 0 ;;
esac

# The human's own console session is not an agent.
[[ "${OTAMAN_AGENT:-}" != "human" ]] || exit 0

# Resolve from the folder the session started in: a session that has moved into
# another repo is still the same agent.
SESSION_DIR="${CLAUDE_PROJECT_DIR:-}"
if [[ -z "$SESSION_DIR" ]]; then
    SESSION_DIR="$(field cwd)"
    SESSION_DIR="${SESSION_DIR//\\\\//}"
fi
cd "${SESSION_DIR:-.}" 2>/dev/null || exit 0
ROOT="$(find_maestro_root "$PWD" 2>/dev/null)" || exit 0

export PYTHONSAFEPATH=1  # never import otaman_* from the session's folder

# Ownership, then OTAMAN_AGENT (the kernel resolver); the marker's `agent:` if
# that finds nothing or no python can run it.
AGENT="$(resolve_agent_identity "$ROOT" 2>/dev/null)" || AGENT=""
[[ -n "$AGENT" ]] || AGENT="$(read_marker_agent "$PWD" 2>/dev/null)" || AGENT=""
[[ -n "$AGENT" ]] || AGENT="${OTAMAN_AGENT:-}"
[[ "$AGENT" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || AGENT=""
[[ "$AGENT" != "human" ]] || exit 0

presence_off() {
    local line re='^[[:space:]]*agent_presence:[[:space:]]*(false|False|no|off)'
    [[ -f "$ROOT/platform.yaml" ]] || return 1
    while IFS= read -r line || [[ -n "$line" ]]; do
        [[ "$line" =~ $re ]] && return 0
    done < "$ROOT/platform.yaml"
    return 1
}

record_wait() {
    local file="$ROOT/.agents/status/$AGENT.yaml" now session marks
    [[ -n "$AGENT" && -d "$ROOT/.agents" ]] || return 0
    presence_off && return 0

    if [[ -f "$file" ]]; then
        read_wait "$file"
        # A `waiting` the agent set itself is left as it is.
        [[ "$WAIT_STATE" == "waiting" && "$WAIT_BY" != "human" ]] && return 0
        write_wait "$file" waiting human "$REASON" || return 0
    else
        now="$(utc_now)" || return 0
        mkdir -p "$ROOT/.agents/status" 2>/dev/null || return 0
        {
            printf 'agent: %s\nstate: waiting\ntask: null\nchange: null\noutcome: null\n' "$AGENT"
            printf "blocked_by: human\nsince: '%s'\nupdated_at: '%s'\n" "$now" "$now"
            [[ -z "$REASON" ]] || printf 'reason: %s\n' "$REASON"
        } > "$file" 2>/dev/null || return 0
    fi

    # After the record, so a tool finishing in between cannot drop the note
    # and leave the record waiting.
    session="$(field session_id)"
    [[ "$session" =~ ^[A-Za-z0-9_][A-Za-z0-9_.-]*$ ]] || return 0
    marks="${HOME:-}/.otaman/waiting"
    mkdir -p "$marks" 2>/dev/null || return 0
    printf '%s\n' "$file" > "$marks/$session" 2>/dev/null || true
}
record_wait

[[ -f "$ROOT/.otaman/afk" ]] || exit 0

if PY="$(resolve_otaman_python "$HOOK_DIR/.." otaman_bridge.wait_notify)"; then
    # The helper resolves from ownership and OTAMAN_AGENT only; pass on a name
    # found in the marker so the message does not say "an agent".
    [[ -z "$AGENT" ]] || export OTAMAN_AGENT="$AGENT"
    printf '%s' "$INPUT" | "$PY" -m otaman_bridge.wait_notify >/dev/null || true
    exit 0
fi

# Nothing can send. Record it where the helper records failed deliveries, so
# `otaman doctor` reports it.
echo "otaman wait-notify: not delivered: no python can import otaman_bridge.wait_notify" >&2
NOW="$(utc_now)" || exit 0
mkdir -p "$ROOT/.otaman" 2>/dev/null || exit 0
printf '{"failed_at": "%s+00:00", "reason": "%s", "agent": "%s", "waiting_for": "%s"}\n' \
    "${NOW%Z}" \
    "no python can import otaman_bridge.wait_notify (is otaman-bridge installed and up to date?)" \
    "$AGENT" "$WAITING_FOR" > "$ROOT/.otaman/wait-notify-failure.json" 2>/dev/null || true
exit 0
