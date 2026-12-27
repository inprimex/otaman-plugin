#!/usr/bin/env bash
# Git post-commit hook for otaman-managed repos.
#
# Install by adding to .git/hooks/post-commit or via core.hooksPath.
# Triggers observer reviews based on what changed in the commit.
#
# This hook:
# 1. Detects what files changed in the latest commit
# 2. Checks observer triggers from platform.yaml
# 3. Creates review-request bus messages in bus/active/
#
# Set OTAMAN_PROJECT_ROOT to override project root detection.

set -euo pipefail

# Find project root (shared resolver)
# When installed via otaman init, SCRIPT_DIR points to the plugin scripts/ dir.
# The hook shim in .git/hooks/post-commit sources the plugin's _resolve.sh.
SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
if [[ -f "$SCRIPT_DIR/_resolve.sh" ]]; then
    source "$SCRIPT_DIR/_resolve.sh"
else
    # Fallback: look for _resolve.sh relative to the plugin
    for candidate in \
        "$(dirname "$SCRIPT_DIR")/scripts/_resolve.sh" \
        "$(dirname "$(dirname "$SCRIPT_DIR")")/scripts/_resolve.sh"; do
        if [[ -f "$candidate" ]]; then
            source "$candidate"
            break
        fi
    done
fi

# Allow legacy OTAMAN_PROJECT_ROOT env var
[[ -n "${OTAMAN_PROJECT_ROOT:-}" ]] && export OTAMAN_ROOT="${OTAMAN_PROJECT_ROOT}"

PROJECT_ROOT="$(find_maestro_root 2>/dev/null)" || exit 0

PLATFORM_YAML="$PROJECT_ROOT/platform.yaml"
BUS_ACTIVE="$PROJECT_ROOT/.agents/bus/active"

if [[ ! -f "$PLATFORM_YAML" ]]; then
    exit 0
fi

# Get changed files in the latest commit
CHANGED_FILES="$(git diff-tree --no-commit-id --name-only -r HEAD 2>/dev/null)" || exit 0

if [[ -z "$CHANGED_FILES" ]]; then
    exit 0
fi

# Detect trigger categories from changed files
TRIGGERS=""

# Check for spec changes
if echo "$CHANGED_FILES" | grep -qiE '(openapi|swagger|\.proto|schema|spec)'; then
    TRIGGERS="$TRIGGERS spec-change"
fi

# Check for architecture changes (new services, major config)
if echo "$CHANGED_FILES" | grep -qiE '(docker-compose|\.env\.example|package\.json|go\.mod|Cargo\.toml)'; then
    TRIGGERS="$TRIGGERS architecture-change"
fi

# Check for dependency updates
if echo "$CHANGED_FILES" | grep -qiE '(package-lock|yarn\.lock|pnpm-lock|requirements\.txt|Pipfile\.lock|Cargo\.lock|go\.sum)'; then
    TRIGGERS="$TRIGGERS dependency-update"
fi

# Check for auth changes
if echo "$CHANGED_FILES" | grep -qiE '(auth|login|token|session|password|jwt|oauth|permission|rbac|acl)'; then
    TRIGGERS="$TRIGGERS auth-change"
fi

# Check for infra changes
if echo "$CHANGED_FILES" | grep -qiE '(terraform|\.tf$|pulumi|helm|k8s|kubernetes)'; then
    TRIGGERS="$TRIGGERS infra-change"
fi

# Check for dockerfile changes
if echo "$CHANGED_FILES" | grep -qiE '(Dockerfile|docker-compose|\.dockerignore)'; then
    TRIGGERS="$TRIGGERS dockerfile-change"
fi

# Check for CI changes
if echo "$CHANGED_FILES" | grep -qiE '(\.github/workflows|\.gitlab-ci|Jenkinsfile|\.circleci|bitbucket-pipelines)'; then
    TRIGGERS="$TRIGGERS ci-change"
fi

# General code changes (source files that didn't match specific categories above)
if [[ -z "$TRIGGERS" ]]; then
    if echo "$CHANGED_FILES" | grep -qiE '\.(py|js|ts|jsx|tsx|go|rs|java|cs|cpp|c|h|rb|php|swift|kt|scala|sh|sql)$'; then
        TRIGGERS="code-change"
    fi
fi

if [[ -z "$TRIGGERS" ]]; then
    exit 0
fi

# Every branch above appends " $kind" to an accumulator that starts empty, so
# the FIRST kind carries the separator and every message read `[ spec-change]`.
# Cosmetic, but it reached operators: core-agent spotted it on a real commit
# (20261210T104317). Normalised once here rather than at each interpolation.
TRIGGERS="${TRIGGERS#"${TRIGGERS%%[![:space:]]*}"}"

# Get current repo name
REPO_NAME="$(basename "$PWD")"
COMMIT_HASH="$(git rev-parse --short HEAD)"
COMMIT_MSG="$(git log -1 --format='%s')"
TIMESTAMP="$(date -u +%Y-%m-%dT%H:%M:%SZ 2>/dev/null || date +%Y-%m-%dT%H:%M:%SZ)"
MSG_TIMESTAMP="$(date -u +%Y%m%dT%H%M%S 2>/dev/null || date +%Y%m%dT%H%M%S)"

# Attribute the commit to the owner of the REPO it happened in.
#
# This used to read "$PROJECT_ROOT/.agents/current-agent", which is a single
# tenant-wide file — so every repo's commits were labelled with whatever agent
# last wrote it. Measured 2026-10-03: 43 review-requests in one day, about four
# different repos, every one of them claiming `from: fswatch-agent`, who had
# committed nothing. It is also step 5 of cli's 6-step identity chain and
# DEPRECATED; cwd-ownership was made authoritative by team-mode B1 precisely so
# a stale shared value cannot claim someone else's repo.
#
# `otaman whoami --resolve-only` is that chain, and is documented as cheap
# enough for a hook. Exit 3 means "asked, found nothing"; anything else nonzero
# means "could not ask". Both fall back to the repo name, which is still a
# better answer than another repo's agent.
AGENT_NAME=""
if command -v otaman >/dev/null 2>&1; then
    AGENT_NAME="$(otaman whoami --resolve-only 2>/dev/null)" || AGENT_NAME=""
fi
AGENT_NAME="$(printf '%s' "$AGENT_NAME" | tr -d '[:space:]')"
AGENT_NAME="${AGENT_NAME:-$REPO_NAME}"

# Resolve observers. THE DEFAULT IS TO SEND NOTHING.
#
# This hook's header has always claimed it "checks observer triggers from
# platform.yaml". It never did: it hardcoded `to: human` and told the human
# that "observers matching these triggers should review this commit". With no
# observer concept declared anywhere in the platform schema, that produced 953
# messages into one queue over four months — a notifier with no recipients
# notifying a bystander.
#
# So: send to the agents declared under a top-level `observers:` list, and when
# none are declared send NOTHING. An unresolved recipient is not a reason to
# pick one. The note goes to stderr, which git shows to whoever ran the commit,
# rather than to a queue nobody asked.
#
# The `observers:` shape is RATIFIED canon as of observers-schema-ratification
# (approved 20261209T224440, spec-approved 20261210): an item is a bare agent
# name OR a `{role, triggers}` mapping, the string being exact sugar for the
# mapping with `triggers` absent, and absent `triggers` meaning every kind.
# Honouring both is required of a consumer by design D3 — a consumer may
# refuse what the shape excludes, but may not honour a narrower shape
# silently, which is exactly what this hook used to do.
#
# THE PARSE MOVED OUT OF AWK, deliberately. The nested form broke the
# hand-rolled indent tracking: measured on a map-shaped block from the pmeets
# tenant (relayed 20261008T090540), two observers produced FIVE names, three
# of them trigger values. A real YAML parse removes that failure class rather
# than patching another indent rule on top of it. See scripts/observers_resolve.py.
#
# A git post-commit hook can afford the one python3 spawn this costs, the same
# trade check-branch.sh documents for pre-commit — unlike a per-prompt hook.
# When no interpreter can import the shape, this says so and sends nothing:
# degrading to the old flat-only parse would be honouring a narrower shape,
# which D3 forbids.
#
# THE PROBE NAMES THE SUBMODULE, not the package, and that distinction is
# load-bearing. `otaman_core.observers` arrived in core #137; the interpreter in
# an installed venv can import `otaman_core` from a bundle that PREDATES it and
# still raise on the submodule — reproduced on this tenant (cli component
# 0.5.22 against core 0.3.0), reported by core-agent in 20261210T104743. A
# package-level probe therefore returns an interpreter that cannot run the
# resolver, which is the exact defect resolve_otaman_python's module parameter
# was added for (deploy-agent 20261002T141745).
#
# No inline-vocabulary fallback for the pre-cut case, deliberately: ce/scripts/
# one-liner.sh unpacks the wheels tarball and plugin-tree.tar.gz from one
# BUNDLE_ROOT, so an installed tenant cannot carry this hook without the core
# wheel from the same release. The skew exists only in a dev tree, where
# pytest's pythonpath resolves it — and seam 4.1 forbids the local copy anyway.
PLUGIN_ROOT="$(dirname "$SCRIPT_DIR")"
RESOLVER="$SCRIPT_DIR/observers_resolve.py"
OBSERVER_PY="$(resolve_otaman_python "$PLUGIN_ROOT" otaman_core.observers 2>/dev/null)" || OBSERVER_PY=""

if [[ -z "$OBSERVER_PY" || ! -f "$RESOLVER" ]]; then
    echo "otaman: commit matched [$TRIGGERS] but the observers resolver is unavailable (no python able to import otaman_core.observers, or $RESOLVER missing) — no review-request sent" >&2
    exit 0
fi

# shellcheck disable=SC2086  # $TRIGGERS is a space-separated kind list, split on purpose
set +e
OBSERVERS="$("$OBSERVER_PY" "$RESOLVER" "$PLATFORM_YAML" $TRIGGERS)"
RESOLVE_RC=$?
set -e

# The resolver explains refusals, unmatched observers and unreadable config on
# stderr itself, which git shows to whoever ran the commit. Only the
# no-observers case gets its wording here, because only here does the hook
# know the trigger list is worth naming.
case "$RESOLVE_RC" in
    0)
        : # recipients on stdout
        ;;
    3)
        echo "otaman: commit matched [$TRIGGERS] but no observers are declared in platform.yaml — no review-request sent" >&2
        exit 0
        ;;
    1|2|4)
        exit 0
        ;;
    5)
        # Vocabulary drift is OUR bug, not the operator's: a kind this hook can
        # emit that canon does not declare would silently match nothing for
        # every tenant. The resolver names it; this branch exists so it is not
        # swallowed by the catch-all as "unexpected".
        exit 0
        ;;
    *)
        echo "otaman: observers resolution failed unexpectedly (exit $RESOLVE_RC) — no review-request sent" >&2
        exit 0
        ;;
esac

if [[ -z "$OBSERVERS" ]]; then
    echo "otaman: observers resolution returned no recipients despite reporting success — no review-request sent" >&2
    exit 0
fi

# Create message with timestamp-based ID
mkdir -p "$BUS_ACTIVE/acks"

PRIMARY="$(printf '%s\n' "$OBSERVERS" | head -1)"
# Belt and braces: even after the refusal above, a value that could break
# frontmatter must never reach the heredoc. The filename gets the same
# treatment (slugified) because a `: ` in a path is the symptom the pmeets
# tenant actually reported.
case "$PRIMARY" in
    *:*|*" "*|"")
        echo "otaman: refusing to write a bus message addressed to '${PRIMARY}' — not a usable agent name." >&2
        exit 0
        ;;
esac
PRIMARY_SLUG="$(printf '%s' "$PRIMARY" | tr -c '[:alnum:]._-' '-' | sed 's/--*/-/g; s/^-//; s/-$//')"
CC_LIST="$(printf '%s\n' "$OBSERVERS" | tail -n +2 | paste -sd, -)"
# THE ID IS THE STEM, AND A COLLISION GETS A SUFFIX RATHER THAN OVERWRITING.
#
# This was `${MSG_TIMESTAMP}-${COMMIT_HASH}`. A short commit hash is a COMMIT
# identity, not a message identity, so every tool that emits more than one
# message per commit collides with itself and with every other such tool.
# cli-agent measured it across 7220 active messages (20261227T055252): of 104
# genuine id collisions — same id, DIFFERENT bodies — 91 are this form, against
# 11 for the sender-truncation form plugin #166 fixed. Worked example, id
# `20261004T100633-454248d`: a spec-change notification and a post-commit
# review, two different messages from one commit.
#
# WHAT THE COLLISION ACTUALLY COSTS — corrected 2026-12-27. This said "`otaman
# ack` keys on the id, so a collision means acking one message can resolve
# another". That is FALSE and it was mine: `bus_messaging.py:953` writes
# `acks_dir / f"{msg_file.stem}.{agent}.ack"` — the FILE's stem, not the
# frontmatter id — so each copy gets its own sidecar and acking one never
# touches another. cli-agent verified it with a replica of the live pair
# (20261227T072047); acknowledgement was never broken.
#
# The real cost is id-based LOOKUP and audit: two distinct messages claiming one
# identity. `otaman read <id>` then refuses or resolves arbitrarily —
# runner-agent hit exactly that, `otaman read 20261002T184631-deploy-a` matching
# four files — and the confirmation ledger keys on "filename stem OR frontmatter
# id", so the id half of that lookup stops being unique.
#
# The second half is worse and nobody reported it: `cat > "$MSG_FILE"`
# TRUNCATES. Two commits in the same second in one repo silently lost the first
# message — no error, no second file. Resolving the path before deriving the id
# fixes both at once, and `<stem>-2` matches the suffix convention core's
# `write_message_exclusive` already uses.
_MSG_BASE="$BUS_ACTIVE/${MSG_TIMESTAMP}-${AGENT_NAME}-to-${PRIMARY_SLUG}-post-commit-review"
MSG_FILE="${_MSG_BASE}.md"
_n=2
while [ -e "$MSG_FILE" ]; do
    MSG_FILE="${_MSG_BASE}-${_n}.md"
    _n=$((_n + 1))
done
MSG_ID="$(basename "$MSG_FILE" .md)"

TRIGGER_LIST=""
for t in $TRIGGERS; do
    TRIGGER_LIST="$TRIGGER_LIST- $t"$'\n'
done

cat > "$MSG_FILE" << EOF
---
id: ${MSG_ID}
from: ${AGENT_NAME}
to: ${PRIMARY}${CC_LIST:+
cc: [${CC_LIST}]}
priority: normal
type: review-request
timestamp: ${TIMESTAMP}
status: pending
---

## Subject: Post-commit review triggered for ${REPO_NAME}

Commit \`${COMMIT_HASH}\`: ${COMMIT_MSG}

**Triggered categories**:
${TRIGGER_LIST}
**Changed files**:
$(echo "$CHANGED_FILES" | sed 's/^/- /')

You are a declared observer for these trigger categories.
EOF

exit 0
