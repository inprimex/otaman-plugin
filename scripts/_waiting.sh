#!/usr/bin/env bash
# The status record of a session that waits for a human, shared by
# hooks/waiting-set.sh and hooks/waiting-clear.sh.
#
# `waiting` with `blocked_by: human` is what marks a wait as the plugin's:
# `otaman set-status waiting` records no blocked_by. That is also why the
# record is edited here line by line — set-status cannot write the pair. Only
# the lines below are replaced; everything else is kept byte for byte.

# read_wait <status-file>  sets WAIT_STATE and WAIT_BY (empty when absent), and
# WAIT_TASK (empty when the record has no task).
read_wait() {
    local line
    WAIT_STATE=""
    WAIT_BY=""
    WAIT_TASK=""
    [[ -f "$1" ]] || return 0
    while IFS= read -r line || [[ -n "$line" ]]; do
        line="${line%$'\r'}"
        case "$line" in
            state:*) WAIT_STATE="${line#state:}" ;;
            blocked_by:*) WAIT_BY="${line#blocked_by:}" ;;
            task:*) WAIT_TASK="${line#task:}" ;;
        esac
    done < "$1"
    WAIT_STATE="${WAIT_STATE//[[:space:]\'\"]/}"
    WAIT_BY="${WAIT_BY//[[:space:]\'\"]/}"
    # YAML's ways of writing no value. A quoted 'null' is a task of that name.
    case "${WAIT_TASK//[[:space:]]/}" in
        null | Null | NULL | '~' | "''" | '""') WAIT_TASK="" ;;
    esac
}

# utc_now  prints e.g. 2027-01-01T10:00:00Z. bash 3.2 has no printf %()T.
utc_now() {
    TZ=UTC0 printf '%(%Y-%m-%dT%H:%M:%SZ)T' -1 2>/dev/null \
        || date -u +%Y-%m-%dT%H:%M:%SZ
}

# write_wait <status-file> <state> <blocked_by> [reason]
write_wait() {
    local file="$1" state="$2" by="$3" reason="${4:-}" now line tmp
    now="$(utc_now)" || return 1
    tmp="$file.wait.$$"
    {
        local has_by=""
        while IFS= read -r line || [[ -n "$line" ]]; do
            case "$line" in
                state:*) printf 'state: %s\n' "$state" ;;
                blocked_by:*) printf 'blocked_by: %s\n' "$by"; has_by=1 ;;
                since:*) printf "since: '%s'\n" "$now" ;;
                updated_at:*) printf "updated_at: '%s'\n" "$now" ;;
                reason:*) ;;
                *) printf '%s\n' "$line" ;;
            esac
        done < "$file"
        [[ -n "$has_by" ]] || printf 'blocked_by: %s\n' "$by"
        [[ -z "$reason" ]] || printf 'reason: %s\n' "$reason"
    } > "$tmp" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
    mv -f "$tmp" "$file" 2>/dev/null || { rm -f "$tmp" 2>/dev/null; return 1; }
}
