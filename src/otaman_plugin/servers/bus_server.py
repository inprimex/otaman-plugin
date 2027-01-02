#!/usr/bin/env python3
"""Otaman Bus MCP Server — structured tool access to the agent message bus.

Provides tools for checking messages, sending messages, acknowledging,
and querying blocked tasks. Operates on the same file-based bus as the
slash commands (/otaman:check, /otaman:propose, etc.).

Transport: stdio (launched by Claude Code via .mcp.json)
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fastmcp import FastMCP
from otaman_core import frontmatter as _core_frontmatter
from otaman_core.bus_stem import build_filename as _build_filename
from otaman_core.bus_stem import slugify as _slugify

#: SINGLE HOME, as of core a43e3d0. This started as three checks mirrored from
#: cli #349 into #155, which made the rule exist twice in two repos — the
#: two-writers shape I had argued against while adding a second writer. core
#: now owns it (`validate_message.subject_refusal`), cli deleted its copy in
#: #361, and this deletes mine. One rule, three consumers.
#:
#: Imported hard rather than guarded: `one-liner.sh` ships the wheels tarball
#: and plugin-tree.tar.gz from ONE BUNDLE_ROOT, so an installed tenant cannot
#: have this file without the matching core wheel — the same reasoning that
#: forbade an inline vocabulary fallback in observers_resolve.py (osr 4.1).
from otaman_core.validate_message import subject_refusal as _subject_refusal

from otaman_plugin.spec_critique_dispatch import dispatch_critique, stage1_report

#: Stands in for the filename stem inside the message body until the name is
#: known. Same device cli's `complete.py` uses for the same reason: the id must
#: equal the stem, and the stem is not final until the writer has resolved any
#: same-second collision.
_STEM_PLACEHOLDER = "__OTAMAN_STEM__"

mcp = FastMCP(
    name="otaman-bus",
    instructions=(
        "Otaman bus tools for multi-repo agent orchestration. "
        "Use these tools to check messages, send messages, acknowledge, "
        "and manage blocked tasks on the otaman message bus."
    ),
)

# Message types that are allowed to use `to: all` (broadcast whitelist).
# Any other type using `to: all` triggers a validation warning at send time.
# Per targeted-bus-messaging spec (D5).
_BROADCAST_WHITELIST: frozenset[str] = frozenset(
    {"contract-change", "emergency-halt", "agent-registry-change"}
)


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _normalize_path(p: str) -> Path:
    """Handle WSL ↔ Windows path differences."""
    path = Path(p)
    if path.exists():
        return path
    # /mnt/c/... → C:/...
    m = re.match(r"^/mnt/([a-zA-Z])(/.*)", p)
    if m:
        win = Path(f"{m.group(1).upper()}:{m.group(2)}")
        if win.exists():
            return win
    # C:/... → /mnt/c/...
    m = re.match(r"^([A-Za-z]):(.*)", p)
    if m:
        wsl = Path(f"/mnt/{m.group(1).lower()}{m.group(2)}")
        if wsl.exists():
            return wsl
    return path


def _find_project_root(start: str | None = None) -> Path | None:
    """Find project root via .otaman/.maestro file  # legacy: .maestro marker supported, env var, or walk-up fallback.

    Robust to bad/missing cwd from the agent: if ``start`` is empty, whitespace,
    or doesn't normalize to an existing path on this host (e.g. a Windows path
    fed to a Linux server), fall back to the server's own cwd. Each managed
    repo carries a .otaman/.maestro marker  # legacy: .maestro marker supported, so the server cwd resolves correctly even
    when the agent supplies a useless value.
    """
    from otaman_core._resolve import find_maestro_root

    if start and start.strip():
        normalized = _normalize_path(start)
        if normalized.exists():
            root = find_maestro_root(normalized)
            if root:
                return root

    return find_maestro_root()


def _bus_dir(root: Path) -> Path:
    """Return bus/active directory path."""
    return root / ".agents" / "bus" / "active"


def _acks_dir(root: Path) -> Path:
    return _bus_dir(root) / "acks"


def _frontmatter(text: str) -> dict[str, Any]:
    """Typed frontmatter via otaman-core's shared parser.

    shared-logic-single-home 1.2. This module used to carry a hand-rolled
    line-splitter that returned every value as a STRING, which is why it also
    needed a bespoke `_parse_cc_field` to recover list semantics YAML already
    has. Seven such parsers existed across cli and plugin; there is now one.

    Values come back typed: `cc` is a list, `x-cc`/`expects-response` are
    bools, `timestamp` is a datetime. Use :func:`_fm_text` where a string is
    wanted — several callers here `.strip()` what they read, and a bool or
    datetime would raise.
    """
    fm, _body = _core_frontmatter.parse(text)
    return fm


def _fm_text(fm: dict[str, Any], key: str, default: str = "") -> str:
    """A frontmatter value as text, whatever YAML typed it as.

    Timestamps render with a `Z` suffix rather than `+00:00`. That NORMALIZES
    93 of 2800 scalar fields on the live bus (all of them timestamps written
    before this convention settled) — both spellings are valid ISO-8601 UTC
    and `_parse_iso8601` accepts either, and every writer in this codebase
    emits `Z`, so the effect is that old messages now display consistently
    with new ones. Called out because it is a visible change to what
    `otaman_check` returns, not a silent one.
    """
    value = fm.get(key)
    if value is None:
        return default
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, datetime):
        return value.isoformat().replace("+00:00", "Z")
    return str(value)


def _fm_flag(fm: dict[str, Any], key: str) -> bool:
    """A boolean frontmatter field, typed or legacy-string.

    YAML now types `true` as a bool, but messages written before this parser
    — and callers that build a frontmatter dict by hand — carry the string.
    Accepting both mirrors what core's `is_cc_copy` does for `x-cc`; a strict
    `is True` would silently stop honouring every message already on the bus.
    """
    value = fm.get(key)
    if isinstance(value, bool):
        return value
    return str(value).strip().lower() in {"true", "yes", "on", "1"}


def _extract_subject(text: str) -> str:
    """Extract subject line from message body."""
    for line in text.splitlines():
        if line.startswith("## Subject:") or line.startswith("## "):
            return line.lstrip("#").strip().removeprefix("Subject:").strip()
    return "(no subject)"


# ---------------------------------------------------------------------------
# bus-cc-routing — CC fan-out (tasks 1.1-1.4)
# ---------------------------------------------------------------------------


def _load_routing_rules(root: Path) -> list[dict[str, Any]]:
    """Load ``bus.routing_rules`` from ``platform.yaml`` at the project root.

    Returns an empty list when the file is missing, malformed, or contains
    no ``bus.routing_rules`` section. Pure YAML parse — schema validation
    happens at rule evaluation time.
    """
    platform = root / "platform.yaml"
    if not platform.is_file():
        return []
    try:
        import yaml  # local import keeps the module load lightweight
    except ImportError:
        return []
    try:
        data = yaml.safe_load(platform.read_text(encoding="utf-8")) or {}
    except (yaml.YAMLError, OSError):
        return []
    bus_cfg = data.get("bus") or {}
    rules = bus_cfg.get("routing_rules") or []
    if not isinstance(rules, list):
        return []
    return [r for r in rules if isinstance(r, dict)]


def evaluate_routing_rules(
    rules: list[dict[str, Any]],
    to: str,
    priority: str,
    msg_type: str | None = None,
) -> set[str]:
    """Return the union of ``cc:`` lists from all rules that match.

    Per bus-cc-routing design Q3: rules are evaluated in order, but all
    matching rules contribute (union, not first-match-wins). A rule matches
    when every ``when.<field>`` constraint is satisfied (AND semantics):

    - ``when.to: <name>`` requires exact string equality with ``to``.
    - ``when.priority: <val>`` matches when ``priority`` equals the single
      value, or appears in a list (OR semantics for the list form).
    - ``when.type: <val>`` (outcome-proposal-routing 1.1) matches when
      ``msg_type`` equals the single value, or appears in a list. A rule
      with ``when.type`` set never matches when the caller passes
      ``msg_type=None`` (the caller can't claim AND-matches on a field it
      didn't specify).

    Unknown ``when`` keys cause the rule to be skipped silently — keeps the
    evaluator forward-compatible with future ``when`` extensions without
    breaking older bus servers.
    """
    cc_union: set[str] = set()
    supported_when_keys = {"to", "priority", "type"}
    for rule in rules:
        when = rule.get("when") or {}
        if not isinstance(when, dict):
            continue
        if not set(when.keys()).issubset(supported_when_keys):
            continue
        if "to" in when and when["to"] != to:
            continue
        if "priority" in when:
            pri = when["priority"]
            if isinstance(pri, list):
                if priority not in pri:
                    continue
            elif pri != priority:
                continue
        if "type" in when:
            if msg_type is None:
                continue
            typ = when["type"]
            if isinstance(typ, list):
                if msg_type not in typ:
                    continue
            elif typ != msg_type:
                continue
        cc_list = rule.get("cc") or []
        if not isinstance(cc_list, list):
            continue
        for name in cc_list:
            if isinstance(name, str) and name:
                cc_union.add(name)
    return cc_union


def _compute_effective_cc(
    to: str,
    priority: str,
    explicit_cc: list[str] | None,
    routing_rules: list[dict[str, Any]],
    msg_type: str | None = None,
) -> list[str]:
    """Compose the effective CC list per bus-cc-routing Q1.

    - Union of explicit sender ``cc`` and routing-rule-derived ``cc``
    - Deduplicated (set semantics) but returned in a stable insertion order
      so test assertions and the on-disk message stay deterministic
    - The primary ``to`` recipient is excluded even if a rule names them
    """
    seen: set[str] = set()
    ordered: list[str] = []
    candidates: list[str] = []
    if explicit_cc:
        candidates.extend(c for c in explicit_cc if isinstance(c, str) and c)
    candidates.extend(sorted(evaluate_routing_rules(routing_rules, to, priority, msg_type)))
    for name in candidates:
        if name == to or name in seen:
            continue
        seen.add(name)
        ordered.append(name)
    return ordered


def _read_acting_human(root: Path) -> str | None:
    """Read the acting-human email for a multi-human session (team-mode
    2.1/B1, plugin's reader half), or None on any absence/failure.

    Reads ``<root>/.otaman/acting-human.json`` — bridge's writer half
    (``otaman_bridge.acting_human.write_acting_human``) exposes it there,
    same ``.otaman/`` state-file convention as ``last-user-activity``/
    ``afk``. Absent file (single-human / CE tenant, or bridge never ran)
    is the normal case and returns None — never an error.
    """
    path = root / ".otaman" / "acting-human.json"
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    email = str(data.get("email") or "").strip()
    return email or None


def _inject_x_cc(content: str) -> str:
    """Insert ``x-cc: true`` into the existing frontmatter of *content*.

    The line is appended after the last frontmatter field, before the
    closing ``---`` delimiter. The original message file is never mutated;
    this helper is called only when writing per-recipient CC copies.
    """
    m = re.match(r"^(---\s*\n)(.*?)(\n---)", content, re.DOTALL)
    if not m:
        return content  # malformed frontmatter; caller will not reach here
    head, fm_body, tail = m.group(1), m.group(2), m.group(3)
    new_fm = fm_body.rstrip("\n") + "\nx-cc: true"
    return head + new_fm + tail + content[m.end() :]


# ---------------------------------------------------------------------------
# Response-contract badges (inter-agent-request-response-contract tasks 3.2 + 3.3)
# ---------------------------------------------------------------------------
#
# Badges surface in the structured otaman_check result so any consumer
# (hooks, UI renderers, downstream tooling) can highlight messages that
# need attention:
#   - "awaiting-response": expects-response: true, no outbound reply from us
#   - "deadline-approaching": response-deadline within the next 2 hours
#   - "deadline-passed": response-deadline already elapsed
#
# Reply detection uses the `reply-to:` field shipped with the
# targeted-bus-messaging spec: a "reply" is any bus message where
# `from: <this-agent>` and `reply-to:` matches the original message's `id:`.

_DEADLINE_APPROACHING_WINDOW_SECONDS: int = 2 * 60 * 60  # 2 hours


def _collect_outbound_reply_ids(agent: str, bus_dir: Path) -> set[str]:
    """Collect message ids that this agent has authored a `reply-to:` for.

    Returns the set of strings referenced by `reply-to:` fields in messages
    where `from: <agent>` — i.e. the ids of messages we've replied to.
    Empty set when the bus dir is missing or unreadable.
    """
    reply_ids: set[str] = set()
    if not bus_dir.is_dir():
        return reply_ids
    for msg_path in bus_dir.glob("*.md"):
        try:
            text = msg_path.read_text(encoding="utf-8")
        except OSError:
            continue
        fm = _frontmatter(text)
        if _fm_text(fm, "from").strip() != agent:
            continue
        reply_to = _fm_text(fm, "reply-to").strip()
        if reply_to:
            reply_ids.add(reply_to)
    return reply_ids


def _parse_iso8601(s: str) -> datetime | None:
    """Parse an ISO 8601 / RFC 3339 timestamp string. Returns None on failure.

    Python 3.10's ``datetime.fromisoformat`` does not accept the ``Z`` suffix
    (added in 3.11); swap it for ``+00:00`` so 3.10 callers parse correctly.
    The result is rejected as ``None`` if it lacks timezone info — per spec,
    `response-deadline` must carry an explicit offset.
    """
    if not s:
        return None
    if s.endswith("Z"):
        s = s[:-1] + "+00:00"
    try:
        dt = datetime.fromisoformat(s)
    except (ValueError, TypeError):
        return None
    if dt.tzinfo is None:
        return None
    return dt


def _compute_response_badges(
    fm: dict[str, str],
    outbound_reply_ids: set[str],
    now: datetime,
) -> list[str]:
    """Compute response-contract badges for a single message frontmatter.

    Per inter-agent-request-response-contract tasks 3.2 + 3.3.
    """
    badges: list[str] = []

    expects_response = _fm_flag(fm, "expects-response")
    if expects_response:
        msg_id = _fm_text(fm, "id").strip()
        # No reply (matched by id) → awaiting. If id is absent (older message
        # without an id field), assume awaiting — conservative default that
        # surfaces the contract gap to the operator.
        if not msg_id or msg_id not in outbound_reply_ids:
            badges.append("awaiting-response")

    deadline = _parse_iso8601(_fm_text(fm, "response-deadline").strip())
    if deadline is not None:
        delta_seconds = (deadline - now).total_seconds()
        if delta_seconds < 0:
            badges.append("deadline-passed")
        elif delta_seconds <= _DEADLINE_APPROACHING_WINDOW_SECONDS:
            badges.append("deadline-approaching")

    return badges


def _extract_cc_recipient_from_stem(stem: str, cc_list: list[str] | None = None) -> str | None:
    """Identify which CC recipient a bus message file is addressed to.

    CC copies follow the filename convention
    ``<ts>-<from>-to-<to>-cc-<recipient>-<slug>``. Agent names contain
    hyphens (``spec-agent``, ``cpo-agent``) and the slug also starts with
    a hyphen, so a naive regex like ``-cc-([a-z0-9-]+?)-`` is ambiguous.

    We disambiguate using the message's own ``cc:`` frontmatter list as a
    name dictionary: after splitting on ``-cc-`` we check which cc-list
    member prefixes the remaining stem. This is robust to arbitrary slug
    content and any future agent naming convention. When ``cc_list`` is
    not supplied, falls back to ``None`` (caller should always pass the
    list when running on a real bus file).
    """
    if "-cc-" not in stem:
        return None
    tail = stem.split("-cc-", 1)[1]
    if not cc_list:
        return None
    for name in cc_list:
        if tail == name or tail.startswith(name + "-"):
            return name
    return None


def _get_agent_identity(root: Path, cwd: str | None = None) -> str | None:
    """Determine agent identity for enforcement-relevant MCP bus operations.

    F013 fix (security GAP finding, 2026-07-08): delegates to
    ``otaman_core.identity.resolve_enforcement_identity()``, the single
    canonical enforcement-identity resolver, instead of this function's own
    priority chain. That prior chain (CLAUDE.md's `` You are `X` `` line,
    then the ``.otaman`` marker, then a global ``.agents/current-agent``
    fallback) is exactly the kind of independently-maintained resolver that
    caused a real incident: this function misattributed every
    ``otaman_send`` call to ``plugin-agent`` regardless of actual caller
    (2026-06-08). See the ``otaman_core.identity`` module docstring for the
    full rationale — only the per-directory ``.otaman`` ``agent:`` marker is
    trusted now; the env var and current-agent fallback are excluded
    because both are agent-writable.

    ``root`` is unused now that resolution no longer falls back to a
    project-root file, but is kept in the signature to avoid touching the
    (many) call sites.
    """
    if not cwd:
        return None
    from otaman_core.identity import resolve_enforcement_identity

    return resolve_enforcement_identity(_normalize_path(cwd)).agent


def _timestamp_id() -> str:
    """Generate a timestamp-based message ID."""
    return datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")


# ---------------------------------------------------------------------------
# Tools
# ---------------------------------------------------------------------------


@mcp.tool
def otaman_check(
    cwd: str,
    status_filter: str = "pending",
) -> dict[str, Any]:
    """Check the otaman message bus for messages addressed to the current agent.

    Args:
        cwd: Current working directory of the calling agent (used to find project root)
        status_filter: Filter by status: pending, read, resolved, all (default: pending)

    Returns:
        Dict with agent name, messages list, blocked tasks, and summary counts.
    """
    root = _find_project_root(cwd)
    if not root:
        return {
            "error": "No otaman project found (no .agents/ownership.json in parent directories)"
        }

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {
            "error": "No agent identity found. Set via 'agent: <name>' in your repo's "
            ".otaman marker."
        }

    bus = _bus_dir(root)
    acks = _acks_dir(root)
    messages: list[dict[str, Any]] = []
    cc_messages: list[dict[str, Any]] = []

    # Pre-compute the agent's outbound reply set once. Drives the
    # `awaiting-response` badge per inter-agent-request-response-contract.
    now = datetime.now(timezone.utc)
    outbound_reply_ids = _collect_outbound_reply_ids(agent, bus)

    if bus.is_dir():
        for msg_path in sorted(bus.glob("*.md")):
            text = msg_path.read_text(encoding="utf-8")
            fm = _frontmatter(text)
            stem = msg_path.stem

            # CC copy routing (bus-cc-routing task 2.3).
            # A CC copy is identified by `x-cc: true` in frontmatter; the
            # CC recipient is encoded in the filename suffix `-cc-<agent>-`,
            # disambiguated against the file's `cc:` list (agent names and
            # slugs both contain hyphens). We surface the copy ONLY to its
            # target recipient, then route it into the separate `cc_messages`
            # list (never `messages`).
            # `is_cc_copy` still accepts a legacy string `true` (core).
            is_cc_copy = _core_frontmatter.is_cc_copy(fm)
            cc_list_for_routing = _core_frontmatter.cc_recipients(fm) if is_cc_copy else []
            cc_recipient = (
                _extract_cc_recipient_from_stem(stem, cc_list_for_routing) if is_cc_copy else None
            )

            if is_cc_copy:
                if cc_recipient != agent:
                    continue
            else:
                # Primary-message addressing (unchanged for back-compat)
                to = _fm_text(fm, "to").strip()
                if to != agent and to != "all":
                    continue

            # Check ack status for this agent
            ack_file = acks / f"{stem}.{agent}.ack"
            if ack_file.exists():
                ack_val = ack_file.read_text(encoding="utf-8").strip()
            else:
                ack_val = "pending"

            # Apply filter
            if status_filter != "all" and ack_val != status_filter:
                continue

            entry: dict[str, Any] = {
                "stem": stem,
                "from": _fm_text(fm, "from", "unknown"),
                "to": _fm_text(fm, "to").strip(),
                "type": _fm_text(fm, "type", "info"),
                "priority": _fm_text(fm, "priority", "normal"),
                "timestamp": _fm_text(fm, "timestamp"),
                "status": ack_val,
                "subject": _extract_subject(text),
                "badges": _compute_response_badges(fm, outbound_reply_ids, now),
            }
            if is_cc_copy:
                # CC entries always carry the cc list so the recipient sees
                # who else got a copy. The primary `to` field is preserved
                # so consumers can show "from X to Y, you were CC'd".
                entry["cc"] = _core_frontmatter.cc_recipients(fm)
                cc_messages.append(entry)
            else:
                messages.append(entry)

    # Sort: urgent first, then by timestamp descending. Apply to both
    # primary `messages` and the bus-cc-routing `cc_messages` list so
    # both surfaces share a consistent ordering.
    priority_order = {"urgent": 0, "high": 1, "normal": 2, "low": 3}
    messages.sort(
        key=lambda m: (priority_order.get(m["priority"], 2), m["timestamp"]), reverse=False
    )
    messages.sort(key=lambda m: priority_order.get(m["priority"], 2))
    cc_messages.sort(
        key=lambda m: (priority_order.get(m["priority"], 2), m["timestamp"]), reverse=False
    )
    cc_messages.sort(key=lambda m: priority_order.get(m["priority"], 2))

    # Check blocked tasks (shared-logic-single-home 1.1, conformance half).
    #
    # This surface had its OWN inline regex that REQUIRED `- **Proposal**:`,
    # so an awaiting-dependency entry — keyed by `**Change**:`, with no
    # proposal at all — was SILENTLY DROPPED from the agent's own blocked
    # list over MCP while the CLI showed it. Verified on a two-entry fixture
    # before the fix: cli's parser saw both, otaman_check reported one. Same
    # class as the defect blocked-entry-lifecycle killed, except silently
    # incomplete rather than stale.
    #
    # It was also a FIFTH parse site in this file (the four terminator
    # regexes above being the others) — my own survey counted four and
    # missed this one, which is the argument for one parser rather than a
    # carefully-maintained set.
    blocked: list[dict[str, str]] = []
    blocked_file = root / ".agents" / "blocked" / f"{agent}.md"
    if blocked_file.exists():
        text = blocked_file.read_text(encoding="utf-8")
        parser = _blocked_entries()
        if parser is None:
            # REFUSE, don't degrade — matching cli's blocked_gate.REMEDY.
            #
            # An earlier version of this fell back to the pre-fix regex,
            # reasoning that reporting SOME blocks beats reporting none. That
            # framing missed the third option cli took: refuse and name the
            # remedy. Degrading hands the caller a silently-incomplete blocked
            # list — the exact failure this change exists to remove — and it
            # would diverge the two transports on the one surface they are
            # being made to agree on: cli refusing while MCP quietly answers
            # wrong. A wrong answer is worse than a loud refusal, and
            # refusing is already this function's convention for
            # can't-answer-correctly (see the no-project / no-identity paths).
            return {"error": _BLOCKED_PARSER_REMEDY}
        else:
            entries = [
                {
                    # display_title yields `[malformed]` for an entry that hit
                    # the detection floor but not the well-formed shape, so the
                    # same flag shows on CLI, console and MCP — never a blank
                    # line one surface quietly drops (spec-agent's ruling:
                    # "never silently invisible in one transport").
                    "task": e.display_title,
                    "proposal": e.proposal,
                    "change": e.change,
                    "ref": e.ref,
                    "kind": e.kind,
                    "blocked_since": e.get("blocked since"),
                }
                for e in parser.parse_entries(text)
            ]

        for entry in entries:
            # Cross-reference with messages by the entry's STABLE REF, not by
            # proposal alone — a dependency entry's ref is its change slug.
            ref = entry.get("ref") or entry.get("proposal") or ""
            status_note = "waiting for approval"
            for msg in messages:
                # BOTH conditions are ref-scoped. The spec-change arm was not,
                # so ANY pending spec-change marked EVERY blocked entry
                # resumable — 723 such messages sit on this fleet's bus, so in
                # practice every entry read "READY TO RESUME" whether or not
                # its own specs had landed.
                #
                # That is an instruction, not a stale note: it tells an agent
                # to unblock work on evidence that does not pertain to it. Same
                # family as the phantom-approval bug cli-agent found in their
                # blocked.py (20260926T121819) — theirs cleared entries, this
                # one told agents to clear their own.
                #
                # A generic "specs changed" notification (no change name in the
                # stem) correctly matches nothing now: it is not evidence about
                # any particular entry.
                if not ref:
                    continue
                stem = msg.get("stem", "")
                if msg["type"] == "spec-change-approved" and ref in stem:
                    status_note = "approved — waiting for spec commit"
                if msg["type"] == "spec-change" and msg["status"] == "pending" and ref in stem:
                    status_note = "READY TO RESUME — specs updated"
            blocked.append({**entry, "status_note": status_note})

    # Counts cover primary messages only — keeps the existing semantics
    # stable for legacy consumers. CC copies are informational; consumers
    # that want CC totals can sum `cc_messages` themselves.
    counts = {
        "pending": sum(1 for m in messages if m["status"] == "pending"),
        "read": sum(1 for m in messages if m["status"] == "read"),
        "resolved": sum(1 for m in messages if m["status"] == "resolved"),
    }

    return {
        "agent": agent,
        "project_root": str(root),
        "messages": messages,
        "cc_messages": cc_messages,
        "blocked_tasks": blocked,
        "counts": counts,
    }


# ---------------------------------------------------------------------------
# auto-clear-blocked-entries / blocked-entry-lifecycle — tombstone helper
# (auto-clear-blocked-entries 1.1, 1.3, 1.4; blocked-entry-lifecycle 1.2)
# ---------------------------------------------------------------------------
#
# When `otaman_send` emits a spec-change-approved / spec-change-rejected /
# task-assignment / task-complete message, scan every agent's
# `.agents/blocked/<agent>.md` file and tombstone matching `## Blocked:`
# entries by wrapping them in an HTML comment with a
# `cleared <date> — <reason>` trailer. The `check-blocked.sh` PreToolUse
# hook then no longer sees the entry as active because its regex matches
# `^## Blocked:` line-leading headers only.
#
# Matching strategy by message type:
#   - spec-change-approved / spec-change-rejected: extract proposal stems
#     from the message body and match them against the `**Proposal**:` field
#     in each blocked entry (an "awaiting-approval" entry, per
#     blocked-entry-lifecycle's Kind). Reason: "approved" or "rejected".
#   - task-assignment / task-complete: compare the message's `change:` value
#     against the `**Change**:` field in each blocked entry (an
#     "awaiting-dependency" entry — cleared when the work it names ships).
#     Entries that lack the field are skipped silently for back-compat with
#     entries created before this change. Reason: "task-assigned" or
#     "task-completed".
#
# blocked-entry-lifecycle's canon clause ("a lifecycle side effect SHALL
# fire for every producer of its triggering event") means this cannot stay
# an MCP-`otaman_send`-only mechanism: `otaman approve` (cli) and the
# specs-repo post-commit hook (spec-change-hook.sh, archive sweeps) both
# write bus messages directly, bypassing this module entirely. This
# function is therefore PUBLIC (no leading underscore) and importable by
# otaman-cli's write paths — see `sweep_archived_blocked` below for the
# archive backstop, called from the same class of non-MCP producer.

# Bus filenames follow `<ts>-<from>-to-<to>-<slug>` where every component
# uses kebab-case. Spec wrote `[a-z0-9]+` for the agent part, but real
# agent names contain hyphens (`plugin-agent`); widened to `[a-z0-9-]+`
# here. Flagged in the PR; the spec text is the part out of sync, not
# this implementation.
_PROPOSAL_STEM_RE = re.compile(r"\d{8}T\d{6}-[a-z0-9-]+-to-[a-z0-9-]+-[a-z0-9-]+")

_TOMBSTONE_REASONS: dict[str, str] = {
    "spec-change-approved": "approved",
    "spec-change-rejected": "rejected",
    "task-assignment": "task-assigned",
    "task-complete": "task-completed",
}


#: Shown when the bundled otaman-core predates the shared blocked-entry
#: parser. Follows cli's `blocked_gate.REMEDY`, and also tells a source
#: checkout what to run: `otaman upgrade` installs nothing.
_BLOCKED_PARSER_REMEDY = (
    "This otaman-plugin needs a newer otaman-core (it hosts the "
    "blocked-entry parser as of shared-logic-single-home). Update the "
    "bundle — `otaman upgrade` shows how; on a source checkout run "
    "`otaman launcher refresh` — then retry."
)


def _blocked_entries():
    """otaman-core's shared blocked-entry parser, or None on a laggard bundle.

    shared-logic-single-home 1.1: ONE parser for a format that both
    transports read AND write. cli's five ad-hoc regexes were consolidated
    into their `blocked_entries.py`, then absorbed into otaman-core (#64) so
    plugin can consume it too — plugin cannot import otaman_cli, which
    declares otaman-plugin as a runtime dependency.

    Attribute-probed for the same release-lag reason as `_scr_template()`:
    plugin and its bundled core version move independently.
    """
    try:
        from otaman_core import blocked_entries
    except Exception:
        return None
    if not all(hasattr(blocked_entries, n) for n in ("parse_entries", "MALFORMED_TITLE")):
        return None
    return blocked_entries


def _scr_template():
    """otaman-core's shared SCR template module, or None on a laggard bundle.

    generated-artifact-quality 1.2: ONE template source, consumed by both
    transports. It lives in otaman-core (PR #63) rather than otaman-cli
    because otaman-cli declares otaman-plugin as a runtime dependency — a
    plugin->cli import is circular, and a tenant install (wheel +
    otaman-core, see tests/test_wheel_smoke.py) has no otaman_cli at all.
    Note this repo's pytest `pythonpath` DOES include ../otaman-cli/src, so
    that mistake would pass the whole suite and CI and only fail on real
    installs; the import direction here is load-bearing, not stylistic.

    Attribute-probed, not just import-guarded: the plugin and its bundled
    otaman-core version independently, so a released bundle can carry a core
    that predates this module. A laggard bundle degrades to "no refusal"
    rather than ImportError-ing a bus write — losing a quality gate is
    recoverable, losing the ability to send is not.
    """
    try:
        from otaman_core import scr_template
    except Exception:
        return None
    required = ("render", "validate", "is_hollow", "SECTIONS")
    if not all(hasattr(scr_template, name) for name in required):
        return None
    return scr_template


#: Legacy ``otaman_propose`` params -> decision-grade section keys. The three
#: old free-text args predate the seven-section template; mapping them keeps
#: what a caller already typed instead of dropping it, exactly as cli maps its
#: legacy ``-d`` onto ``problem``. Callers still get refused for the sections
#: nobody filled — which is the point: the refusal names what to type.
_LEGACY_SCR_PARAM_SECTIONS = {
    "why_needed": "problem",
    "what_needs_to_change": "direction",
    "affected_repos": "routing",
}


def _extract_proposal_stems(body: str) -> list[str]:
    """Find proposal-stem references in a message body.

    Returns every match of the canonical bus filename pattern; callers
    typically convert to a set for membership tests. An empty body yields
    the empty list.
    """
    return _PROPOSAL_STEM_RE.findall(body or "")


# An entry runs from a line-leading `## Blocked:` to the next such line or
# end of string. ``re.MULTILINE`` makes ``^`` match line starts; ``re.DOTALL``
# makes ``.`` match newlines. Non-greedy ``.+?`` plus the lookahead keeps
# each entry small without swallowing the next entry.
def _tombstone_entries_matching(
    root: Path,
    reason: str,
    should_tombstone: Callable[[Any], bool],
) -> list[dict[str, str]]:
    """Sweep every agent's blocked file, tombstoning entries the caller picks.

    shared-logic-single-home 1.1/1.3: this used FOUR local regexes of its own
    (entry, Proposal field, Change field, title) — the last of the six parse
    sites this module carried. All four are gone; parsing and the tombstone
    write both come from otaman-core, so an entry cleared here is
    byte-identical to one cleared by otaman-cli.

    ``should_tombstone`` now receives a parsed ``BlockedEntry`` rather than a
    raw text block, so callers match on ``.proposal`` / ``.change`` instead of
    re-deriving them. Titles report ``display_title``, so a malformed entry
    shows ``[malformed]`` here exactly as it does on every read surface.

    On a laggard bundle (no core parser) this returns ``[]`` and the SEND
    still proceeds: losing a tombstone is recoverable, refusing to deliver a
    message is not. The read surfaces refuse loudly instead, which is where a
    stale bundle actually becomes visible.
    """
    parser = _blocked_entries()
    if parser is None:
        return []

    blocked_dir = root / ".agents" / "blocked"
    if not blocked_dir.is_dir():
        return []

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    tombstoned: list[dict[str, str]] = []

    for blocked_file in sorted(blocked_dir.glob("*.md")):
        try:
            text = blocked_file.read_text(encoding="utf-8")
        except OSError:
            continue

        matches = [e for e in parser.parse_entries(text) if should_tombstone(e)]
        if not matches:
            continue

        updated = parser.tombstone(text, matches, reason=reason, today=today)
        try:
            blocked_file.write_text(updated, encoding="utf-8")
        except OSError:
            continue

        tombstoned.extend(
            {"agent": blocked_file.stem, "title": e.display_title, "reason": reason}
            for e in matches
        )

    return tombstoned


def auto_tombstone_blocked(
    root: Path,
    msg_type: str,
    body: str,
    change_name: str | None = None,
) -> list[dict[str, str]]:
    """Tombstone matching `## Blocked:` entries across all agents' blocked files.

    Per auto-clear-blocked-entries / blocked-entry-lifecycle 1.2. Returns a
    list of dicts — ``[{"agent", "title", "reason"}, ...]`` — describing
    each tombstoned entry. An empty list means nothing matched (no side
    effect).

    PUBLIC on purpose: blocked-entry-lifecycle's canon clause requires the
    same terminator to fire for EVERY producer of its triggering event, not
    just the MCP `otaman_send` path this module owns. otaman-cli's bash
    `otaman approve` / `otaman complete` write bus messages directly and
    should call this same function from their own write paths — same
    signature, same tombstone format, one matcher.

    Idempotent: already-commented entries (wrapped in ``<!-- ... -->``) are
    not matched because the `^## Blocked:` regex requires a line-leading
    header. Calling this twice with the same input is a no-op the second
    time.
    """
    reason = _TOMBSTONE_REASONS.get(msg_type)
    if not reason:
        return []

    if msg_type in ("spec-change-approved", "spec-change-rejected"):
        match_stems = set(_extract_proposal_stems(body))
        if not match_stems:
            return []

        def _should_tombstone(entry: Any) -> bool:
            return bool(entry.proposal) and entry.proposal in match_stems
    else:  # task-assignment / task-complete
        match_change = (change_name or "").strip() or None
        if not match_change:
            return []

        # TYPED TERMINATION (blocked-entry-lifecycle, archived 2026-09-17):
        # "an entry declares what it waits on, and that is what ends it", and
        # explicitly "completing tasks SHALL NOT clear an awaiting-approval
        # entry — different wait, different terminator".
        #
        # This code matched on `Change:` ALONE for both message types.
        # Measured cost (spec-agent 20261227T230030, reproduced
        # deterministically in a sandbox 2026-12-28): an awaiting-dependency
        # entry reading `Blocked by: human (enrol yourself...)` was tombstoned
        # about a second after it was written, by a task-complete for two
        # unrelated tasks of the same change, while the human act was — and
        # still is — outstanding. `Change:` was CONTEXT there; `Blocked by:`
        # named the dependency.
        #
        # NARROWED HERE: only the task-complete path, and only where the two
        # governing specs AGREE. The task-assignment path is deliberately
        # unchanged — see the note below it.
        is_assignment = msg_type == "task-assignment"

        def _should_tombstone(entry: Any) -> bool:
            if entry.change != match_change:
                return False
            if is_assignment:
                # UNCHANGED, because the two archived specs conflict here and
                # resolving them is not this module's call:
                #   auto-clear-blocked-entries (2026-09-09) spec.md:53 requires
                #   a task-assignment to tombstone an entry carrying only
                #   `**Change**:` — which otaman-core's parser DERIVES as
                #   `awaiting-dependency` (measured: a Change-only entry yields
                #   kind='awaiting-dependency', never None).
                #   blocked-entry-lifecycle (2026-09-17) typed termination says
                #   a dependency wait ends on task completion, not assignment.
                # Raised with spec-agent; until it is ruled, the older explicit
                # scenario stands rather than my reading of the newer principle.
                return True
            if (entry.kind or "").strip().lower() == "awaiting-approval":
                return False  # "different wait, different terminator"
            # A dependency on a HUMAN act is not discharged by an agent filing
            # a task-complete. The spec's terminator is "the referenced task
            # completes"; a human act is not a task.
            blocked_by = (entry.get("blocked by") or "").strip().lower()
            if blocked_by.startswith(("human", "roman")):
                return False
            return True

    return _tombstone_entries_matching(root, reason, _should_tombstone)


def sweep_archived_blocked(
    root: Path, archived_names: set[str] | frozenset[str]
) -> list[dict[str, str]]:
    """Archive backstop (blocked-entry-lifecycle 1.2): tombstone ANY live
    blocked entry — either Kind — whose ``**Change**:`` field names an
    archived change.

    An awaiting-approval entry normally ends on its proposal's
    spec-change-approved/-rejected, and an awaiting-dependency entry on the
    referenced task's task-complete; this is the safety net for the case
    where that specific message was never delivered (predates this
    mechanism, was lost, or a future producer misses it) yet the change
    shipped and archived regardless — canon: "archival of the referenced
    change SHALL sweep either kind as a backstop."

    Empty *archived_names* is a deliberate no-op (never sweeps everything).
    """
    names = {n for n in archived_names if n}
    if not names:
        return []

    def _should_tombstone(entry: Any) -> bool:
        return bool(entry.change) and entry.change in names

    return _tombstone_entries_matching(root, "change archived", _should_tombstone)


def archived_change_names(root: Path) -> set[str]:
    """Names of every change directory under the specs repo's
    ``openspec/changes/archive/``, for ``sweep_archived_blocked``.

    Reads ``specs.path`` from ``platform.yaml`` the same simple line-scan
    ``otaman_read_spec`` uses (no yaml import at module scope). Degrades to
    an empty set — never raises — when ``platform.yaml`` is absent/
    unconfigured or the specs repo isn't checked out at that path; callers
    treat that identically to "nothing archived yet".
    """
    config_file = root / "platform.yaml"
    if not config_file.exists():
        return set()

    specs_rel = ""
    for line in config_file.read_text(encoding="utf-8").splitlines():
        stripped = line.strip()
        if stripped.startswith("path:") and specs_rel == "_pending":
            specs_rel = stripped.split(":", 1)[1].strip()
            break
        if stripped == "specs:":
            specs_rel = "_pending"

    if not specs_rel or specs_rel == "_pending":
        return set()

    archive_dir = (root / specs_rel / "openspec" / "changes" / "archive").resolve()
    if not archive_dir.is_dir():
        return set()

    return {p.name for p in archive_dir.iterdir() if p.is_dir()}


def _resolve_send_target(
    root: Path, to: str, sender_agent: str, msg_type: str
) -> tuple[Path, str, str, str | None] | dict[str, str]:
    """Resolve ``to`` through the bus-uri addressing layer (single-bus 2.1-2.3).

    Returns ``(delivery_root, to_agent, uri_lines, canonical_to_uri)`` on
    success — ``canonical_to_uri`` is None for legacy bare sends and
    ``delivery_root != root`` marks a cross-program delivery — or an
    ``{"error": ...}`` dict the caller returns verbatim.

    MCP parity with otaman-cli's cmd_send (same manual-sync pattern as
    cc-fanout parity): bare names keep their exact legacy behavior
    everywhere (including outside the declared CE layout and for names the
    slug grammar rejects); the ``<agent>@<program>`` and ``otaman://`` forms
    require the declared org layout and resolve/enforce via
    ``otaman_cli.bus_target`` — declarations only, fail closed.
    """
    looks_addressed = to.startswith("otaman://") or "@" in to
    try:
        from otaman_core.bus.uri import BusUriError
        from otaman_core.bus.uri import parse as _parse_bus_uri

        try:
            # Prefer the source-of-truth module when otaman-cli is present
            # in the runtime env; fall back to the vendored port (CI only
            # checks out the otaman-core sibling).
            from otaman_cli.bus_target import (
                BoundaryError,
                CrossOrgError,
                TargetResolutionError,
                derive_local_context,
                envelope_uri_fields,
                resolve_cross_program_delivery,
            )
        except ImportError:
            from otaman_plugin.bus_target_port import (
                BoundaryError,
                CrossOrgError,
                TargetResolutionError,
                derive_local_context,
                envelope_uri_fields,
                resolve_cross_program_delivery,
            )
    except ImportError as exc:
        if looks_addressed:
            return {
                "error": (
                    "cross-program addressing requires otaman_core.bus.uri "
                    f"(single-bus-per-program 1.1) in the runtime env: {exc}"
                )
            }
        return root, to, "", None  # legacy bare send

    ctx = derive_local_context(root)
    if ctx is None:
        if looks_addressed:
            return {
                "error": (
                    "Cross-program targets require the declared org layout "
                    "(orgs/<org>/programs/<program>/...) — could not derive the "
                    "local org/program from this project's location."
                )
            }
        return root, to, "", None

    try:
        target_uri = _parse_bus_uri(to, local_org=ctx.org, local_program=ctx.program)
    except BusUriError as exc:
        if looks_addressed:
            return {"error": f"Invalid target address: {exc}"}
        # Bare name the slug grammar rejects (legacy edge, e.g. comma
        # lists): keep exact current behavior, just without URI fields.
        return root, to, "", None

    uri_fields = envelope_uri_fields(ctx, sender_agent=sender_agent, to_uri=target_uri)
    uri_lines = "".join(f"{k}: {v}\n" for k, v in uri_fields.items())

    if not target_uri.is_cross_program(ctx.org, ctx.program):
        return root, target_uri.agent, uri_lines, str(target_uri)

    try:
        target_root = resolve_cross_program_delivery(
            ctx,
            target_program=target_uri.program,
            target_org=target_uri.org,
            sender_agent=sender_agent,
            msg_type=msg_type,
        )
    except CrossOrgError as exc:
        return {"error": str(exc)}
    except (TargetResolutionError, BoundaryError) as exc:
        return {"error": f"Cross-program send refused: {exc}"}
    return target_root, target_uri.agent, uri_lines, str(target_uri)


@mcp.tool
def otaman_send(
    cwd: str,
    to: str,
    subject: str,
    body: str,
    msg_type: str = "info",
    priority: str = "normal",
    cc: list[str] | None = None,
    change: str | None = None,
) -> dict[str, Any]:
    """Send a message to another agent or all agents via the otaman bus.

    Args:
        cwd: Current working directory of the calling agent
        to: Recipient address. Three forms (bus-uri-addressing spec):
            bare ``<agent>`` (same program — also "all" broadcast and
            "human"), shorthand ``<agent>@<program>`` (same org), or full
            ``otaman://<org>/<program>/<agent>``. Cross-program targets
            resolve from the declared org layout only and are subject to
            the target's ``bus.boundaries.allow_from`` (fail closed);
            cross-org targets are rejected (no transport yet)
        subject: Short subject line
        body: Message body (markdown)
        msg_type: Message type: info, question, contract-change, spec-change-request, review-request, proposal
        priority: Priority: low, normal, high, urgent
        cc: Optional list of additional agents to receive a copy. Routing
            rules in ``platform.yaml`` ``bus.routing_rules`` are unioned in;
            the primary ``to`` recipient is excluded; copies carry
            ``x-cc: true`` in their frontmatter (bus-cc-routing spec).
        change: Optional change-name slug to record in the message
            frontmatter. Used by the auto-clear-blocked-entries
            ``task-assignment`` fallback to match ``**Change**:`` fields in
            blocked entries. Senders of ``task-assignment`` messages SHOULD
            set this; other message types may set it for tracing.
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    # SECOND TRANSPORT for cli #349's subject guard. cli-agent shipped three
    # checks in `otaman send` and explicitly left this path to me
    # (20261225T150702): "that transport does not go through a shell, so the
    # backtick class cannot arise there — but a caller could still pass a
    # multi-line subject programmatically, and I have not looked at whether
    # yours would accept it."
    #
    # It would, and the result is byte-identical to the incident. Measured
    # against the real helpers before writing this:
    #
    #   slugify("two change-name required\nUsage: otaman complete <change>\n...",
    #           max_len=40)        -> 'two-change-name-required-usage-otaman-co'
    #
    # which is spec-agent's garbled stem exactly (20261225T142906/142932). The
    # newlines are flattened into the slug, `## Subject: {subject}` keeps only
    # its first line under spec_gate._SUBJECT_RE, and every later line silently
    # becomes BODY text. So the record is wrong in three ways at once and
    # nothing reports it.
    #
    # Thresholds are cli's, deliberately NOT re-derived: they calibrated 400
    # against all 10,776 subjects on this bus (longest 291, p99 190, median
    # 78), and a second number here would be the two-writers-of-one-rule shape
    # this repo keeps finding. A subject that merely MENTIONS a command in
    # backticks stays allowed — refusing that is the over-correction cli
    # sabotage-tested, and prose like "Disk usage: ..." must keep working.
    subject_problem = _subject_refusal(subject)
    if subject_problem:
        return {"error": subject_problem}

    # F012 (security GAP finding, 2026-07-08): privileged types assert a
    # human made a decision (spec-change-approved/-rejected, human-decision,
    # emergency-halt). otaman_send is always agent-driven — there is no
    # interactive human confirmation possible over MCP — so it must refuse
    # these categorically, regardless of what `from:` would resolve to.
    # The CLI's `otaman send`/`otaman approve` path (cli-agent, PR #117)
    # is the only route with a real interactive confirmation step.
    from otaman_core.validate_message import PRIVILEGED_TYPES

    if msg_type in PRIVILEGED_TYPES:
        return {
            "error": (
                f"otaman_send cannot send type '{msg_type}': it is privileged "
                "(asserts a human decision) and MCP calls have no interactive "
                "human confirmation. Use the CLI's `otaman approve` / "
                "`otaman emergency-halt` (human-confirmed) instead."
            )
        }

    # generated-artifact-quality 1.2, SECOND ENTRANCE. The refusal belongs on
    # the propose path, but this tool writes an arbitrary body with
    # msg_type='spec-change-request' and sailed straight past it — a
    # TODO-bodied SCR landed on the bus with no complaint. cli had the
    # identical hole on their `otaman send`; closing one door per transport
    # is how the two diverged in the first place, so both close here.
    #
    # Deliberately NARROWER than the propose-path check: is_hollow() passes a
    # LEGACY-shaped body carrying real content. Every SCR filed before this
    # template used the old five headings, and refusing those at a shared bus
    # door would break senders over a format change rather than over
    # hollowness. What is refused is a body that answers nothing.
    if msg_type == "spec-change-request":
        scr = _scr_template()
        if scr is not None:
            hollow, why = scr.is_hollow(body or "")
            if hollow:
                return {
                    "error": f"Refusing to send a hollow spec-change-request — {why}.",
                    "detail": "An SCR is a decision request, not a research assignment.",
                    "sections": {s.key: s.heading for s in scr.SECTIONS},
                    "hint": (
                        "Answer each section, or write 'n/a because <reason>'. "
                        "Or use otaman_propose, which builds the template for you."
                    ),
                }

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    # single-bus-per-program 2.1-2.3: canonicalize the target through the
    # bus-uri layer; cross-program targets swap the delivery root to the
    # TARGET program's bus after boundary enforcement.
    resolved = _resolve_send_target(root, to, agent, msg_type)
    if isinstance(resolved, dict):
        return resolved
    delivery_root, to_agent, uri_lines, canonical_to_uri = resolved
    is_cross_program = delivery_root != root

    ts = _timestamp_id()
    ts_iso = datetime.now(timezone.utc).isoformat()
    # shared-logic-single-home 1.3: one writer for the bus filename
    # convention. Verified byte-identical to the hand-built form it replaces
    # before swapping — this names files the whole fleet then parses.
    slug = _slugify(subject, max_len=40)
    filename = _build_filename(timestamp=ts, sender=agent, recipient=to_agent, slug=slug)

    # bus-cc-routing fan-out: compose the effective CC from the sender's
    # explicit list (if any) and the routing rules in platform.yaml. The
    # primary `to` is always excluded; rules are evaluated all-matching
    # (union, not first-match-wins) per design Q3. Cross-program: the
    # sender's routing rules govern the sender's bus, not the target's —
    # auto-CC does not fan out across the boundary; explicit cc recipients
    # are target-program-scoped copies (parity with otaman-cli cmd_send).
    routing_rules = [] if is_cross_program else _load_routing_rules(root)
    effective_cc = _compute_effective_cc(to_agent, priority, cc, routing_rules, msg_type)

    # Frontmatter — `cc:` is included on the primary message so recipients
    # see who else got a copy (design Q2). `x-cc:` is added only to copies.
    # `change:` is optional and surfaces the related change-name slug so
    # the auto-clear-blocked-entries task-assignment fallback can match.
    cc_line = ""
    if effective_cc:
        cc_line = f"cc: [{', '.join(effective_cc)}]\n"
    change_line = ""
    if change:
        change_line = f"change: {change}\n"
    # team-mode-registers-and-sessions 2.1 (B1, reader half): stamp the
    # sending session's acting-human (multi-human tenants only — absent on
    # CE/single-human) so recipients can see who was actually driving.
    acting_human_line = ""
    acting_human = _read_acting_human(root)
    if acting_human:
        acting_human_line = f"acting-human: {acting_human}\n"
    # `from`/`to` keep the bare-name convention every consumer keys on; the
    # canonical URIs travel in from-uri/to-uri with from_org/to_org
    # projections (schema-v2, emitted only when the layout is derivable).
    # THE ID IS THE STEM OF THE FILE IT LANDS IN, substituted per copy below.
    #
    # It was `{ts}-{agent[:8]}` — second-resolution AND truncated to eight
    # characters of the sender, so two messages from one agent in one second
    # shared an id. cli-agent measured the result across this program's 7220
    # active messages (20261227T054009): 529 ids held by more than one file,
    # and 104 of those are DISTINCT MESSAGES rather than CC copies — e.g. two
    # spec-agent pings about different repos both filed as
    # `20260831T200344-spec-age`.
    #
    # WHAT THE COLLISION ACTUALLY COSTS — corrected 2026-12-27. This said
    # "`otaman ack` keys on the id, so a collision means acking one message can
    # resolve another". FALSE, and mine: `bus_messaging.py:953` writes
    # `acks_dir / f"{msg_file.stem}.{agent}.ack"` — the FILE's stem — so each
    # copy has its own sidecar and acking one never touches another. cli-agent
    # verified it against a replica of the live pair (20261227T072047).
    #
    # The real cost is id-based LOOKUP and audit: `otaman read <id>` refuses or
    # resolves arbitrarily (runner-agent hit `20261002T184631-deploy-a` matching
    # four files), and the confirmation ledger keys on "filename stem OR
    # frontmatter id", so the id half stops being unique. cli fixed their own writer in B2
    # (bus_messaging.py:462) and theirs is now id == stem for every copy,
    # verified empirically: 185 of my own recent sends have id == stem and 0
    # mismatches. This writer was the last one still emitting the old form —
    # and its own docstring claims the two paths produce byte-identical files.
    content = f"""---
id: {_STEM_PLACEHOLDER}
from: {agent}
to: {to_agent}
{cc_line}{change_line}{acting_human_line}{uri_lines}priority: {priority}
type: {msg_type}
timestamp: {ts_iso}
status: pending
---

## Subject: {subject}

{body}
"""

    # Broadcast whitelist validation (per targeted-bus-messaging spec D5).
    # Warn — but do not block — when a non-whitelisted type uses `to: all`.
    warning: str | None = None
    if to_agent == "all" and msg_type not in _BROADCAST_WHITELIST:
        warning = (
            f"WARNING: '{msg_type}' should not broadcast to all; "
            "use targeted routing. "
            f"Only {sorted(_BROADCAST_WHITELIST)} may use to: all."
        )

    # Cross-program delivery writes into the TARGET program's own bus (ack
    # lifecycle owned by the recipient there); local sends unchanged.
    bus = _bus_dir(delivery_root)
    bus.mkdir(parents=True, exist_ok=True)
    msg_path = bus / filename
    msg_path.write_text(content.replace(_STEM_PLACEHOLDER, msg_path.stem), encoding="utf-8")

    # Write one CC copy per recipient. Each carries `x-cc: true` injected
    # into the frontmatter (original primary file is never modified). The
    # filename embeds the CC recipient so copies don't collide with the
    # primary or with each other on disk.
    cc_copies: list[str] = []
    if effective_cc:
        cc_content = _inject_x_cc(content)
        for rcpt in effective_cc:
            # A CC copy embeds the recipient so copies never collide with the
            # primary or each other. That extra `-cc-<rcpt>` segment is this
            # module's own convention, not part of core's builder grammar, so
            # it is composed onto the shared slug rather than hand-rolling the
            # whole name again.
            cc_filename = _build_filename(
                timestamp=ts, sender=agent, recipient=to_agent, slug=f"cc-{rcpt}-{slug}"
            )
            cc_path = bus / cc_filename
            # Each copy carries its OWN stem, matching cli's writer — verified
            # empirically against their sends: every CC copy's id equals its
            # own filename, never the primary's. Copies sharing one id is the
            # old form's artifact, not a convention to preserve: it is what
            # makes `otaman ack` unable to tell two recipients' copies apart.
            cc_path.write_text(
                cc_content.replace(_STEM_PLACEHOLDER, cc_path.stem), encoding="utf-8"
            )
            cc_copies.append(cc_path.stem)

    # blocked-entry-lifecycle 1.2: tombstone matching ## Blocked: entries in
    # the data layer when sending an approval/rejection (awaiting-approval,
    # via proposal-stem match) or a task-assignment/task-complete
    # (awaiting-dependency, via the message's `change` field). The helper is
    # idempotent — already commented-out entries are not re-tombstoned.
    auto_tombstoned: list[dict[str, str]] = []
    if msg_type in ("spec-change-approved", "spec-change-rejected"):
        auto_tombstoned = auto_tombstone_blocked(delivery_root, msg_type, body, None)
    elif msg_type in ("task-assignment", "task-complete") and change:
        auto_tombstoned = auto_tombstone_blocked(delivery_root, msg_type, body, change)

    result: dict[str, Any] = {
        "sent": True,
        "filename": filename,
        "stem": msg_path.stem,
        "from": agent,
        "to": to_agent,
    }
    if canonical_to_uri:
        result["to_uri"] = canonical_to_uri
    if is_cross_program:
        result["delivered_program_root"] = str(delivery_root)
    if effective_cc:
        result["cc"] = effective_cc
        result["cc_copies"] = cc_copies
    if auto_tombstoned:
        result["auto_tombstoned"] = auto_tombstoned
    if warning:
        result["warning"] = warning
    return result


@mcp.tool
def otaman_ack(
    cwd: str,
    message_stem: str,
    ack_status: str = "resolved",
) -> dict[str, Any]:
    """Acknowledge a message on the bus (mark as read or resolved).

    Args:
        cwd: Current working directory of the calling agent
        message_stem: The message filename without .md extension
        ack_status: Ack status: "read" or "resolved" (default: resolved)
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    if ack_status not in ("read", "resolved"):
        return {"error": f"Invalid ack_status: {ack_status}. Must be 'read' or 'resolved'."}

    # Verify message exists
    bus = _bus_dir(root)
    msg_file = bus / f"{message_stem}.md"
    if not msg_file.exists():
        # Try partial match
        matches = list(bus.glob(f"*{message_stem}*.md"))
        if len(matches) == 1:
            message_stem = matches[0].stem
        elif len(matches) > 1:
            return {
                "error": f"Ambiguous stem '{message_stem}', matches: {[m.stem for m in matches[:5]]}",
            }
        else:
            return {"error": f"Message not found: {message_stem}"}

    # --- Ack integrity: task-assignment requires prior task-complete ---
    if ack_status == "resolved":
        resolved_msg = bus / f"{message_stem}.md"
        if resolved_msg.exists():
            fm = _frontmatter(resolved_msg.read_text(encoding="utf-8"))
            if fm.get("type") == "task-assignment":
                # Verify this agent has sent at least one task-complete message
                found_complete = False
                for candidate in bus.glob("*.md"):
                    try:
                        c_fm = _frontmatter(candidate.read_text(encoding="utf-8"))
                        if c_fm.get("from") == agent and c_fm.get("type") == "task-complete":
                            found_complete = True
                            break
                    except OSError:
                        continue
                if not found_complete:
                    return {
                        "error": (
                            "Cannot ack task-assignment as 'resolved' without reporting completion. "
                            "Run otaman_complete(cwd, change_name, tasks) first."
                        ),
                        "hint": "Lifecycle: task-assignment -> ack 'read' -> implement -> otaman_complete -> ack 'resolved'",
                    }

    acks = _acks_dir(root)
    acks.mkdir(parents=True, exist_ok=True)
    ack_file = acks / f"{message_stem}.{agent}.ack"
    ack_file.write_text(ack_status, encoding="utf-8")

    return {
        "acknowledged": True,
        "message_stem": message_stem,
        "agent": agent,
        "status": ack_status,
    }


@mcp.tool
def otaman_status(cwd: str) -> dict[str, Any]:
    """Get a summary of the otaman project: agents, message counts, blocked tasks.

    Args:
        cwd: Current working directory (used to find project root)
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    result: dict[str, Any] = {"project_root": str(root)}

    # Read agents.yaml for agent list
    agents_file = root / ".agents" / "agents.yaml"
    if agents_file.exists():
        import yaml

        data = yaml.safe_load(agents_file.read_text(encoding="utf-8"))
        result["project"] = data.get("project", "unknown")
        result["agents"] = data.get("agents", [])
    else:
        result["project"] = root.name

    # Count bus messages by status
    bus = _bus_dir(root)
    total = 0
    types: dict[str, int] = {}

    if bus.is_dir():
        for msg_path in bus.glob("*.md"):
            total += 1
            text = msg_path.read_text(encoding="utf-8")
            fm = _frontmatter(text)
            t = _fm_text(fm, "type", "info")
            types[t] = types.get(t, 0) + 1

    result["bus"] = {"total_messages": total, "by_type": types}

    # Count blocked tasks across all agents
    blocked_dir = root / ".agents" / "blocked"
    blocked_count = 0
    if blocked_dir.is_dir():
        for bf in blocked_dir.glob("*.md"):
            text = bf.read_text(encoding="utf-8")
            blocked_count += len(re.findall(r"^## Blocked:", text, re.MULTILINE))
    result["blocked_tasks"] = blocked_count

    # Pending reviews
    pending_reviews = root / ".agents" / "reviews" / "pending"
    if pending_reviews.is_dir():
        result["pending_reviews"] = len(list(pending_reviews.glob("*.md")))
    else:
        result["pending_reviews"] = 0

    return result


@mcp.tool
def otaman_blocked(
    cwd: str,
    action: str = "list",
    task_name: str | None = None,
) -> dict[str, Any]:
    """Check or clear blocked tasks for the current agent.

    Args:
        cwd: Current working directory of the calling agent
        action: "list" to show blocked tasks, "clear" to remove a specific one
        task_name: Task name to clear (required when action=clear)
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    blocked_file = root / ".agents" / "blocked" / f"{agent}.md"

    if action == "list":
        if not blocked_file.exists():
            return {"agent": agent, "blocked_tasks": [], "count": 0}

        # Sixth parse site, found by this change's own "no second parser"
        # test. Milder than otaman_check's (it did not require Proposal, so
        # dependency entries were listed) but still non-conformant: no kind,
        # no ref, and its `## Blocked: (.+?)` requires a non-empty title, so a
        # malformed entry was invisible here while core surfaces it as
        # [malformed].
        parser = _blocked_entries()
        if parser is None:
            return {"error": _BLOCKED_PARSER_REMEDY}

        text = blocked_file.read_text(encoding="utf-8")
        tasks = [
            {
                "task": e.display_title,
                "proposal": e.proposal,
                "change": e.change,
                "ref": e.ref,
                "kind": e.kind,
                "blocked_since": e.get("blocked since"),
            }
            for e in parser.parse_entries(text)
        ]

        return {"agent": agent, "blocked_tasks": tasks, "count": len(tasks)}

    elif action == "clear":
        if not task_name:
            return {"error": "task_name is required for action=clear"}
        if not blocked_file.exists():
            return {"error": f"No blocked tasks file for {agent}"}

        # TOMBSTONE, do not delete. This used to re.sub the entry out of the
        # file, which violates canon ("clearing must never destroy the record
        # of why") and diverged from cli, which tombstones via this same core
        # helper. An entry cleared over MCP and one cleared over the CLI must
        # leave the file in the same state.
        #
        # Held for one PR while core's tombstone() lost the entry separator
        # (reported 20260921T151120, fixed in core #66) — shipping it then
        # would have traded destroying a record for hiding every LATER live
        # entry. Landed now that the fix is in.
        parser = _blocked_entries()
        if parser is None:
            return {"error": _BLOCKED_PARSER_REMEDY}

        text = blocked_file.read_text(encoding="utf-8")
        matches = [e for e in parser.parse_entries(text) if task_name in (e.title, e.display_title)]
        if not matches:
            # The old re.sub silently matched nothing and still reported
            # success, so a typo looked like a successful clear.
            return {
                "error": f"No live blocked entry titled {task_name!r} for {agent}",
                "hint": "Titles come from otaman_blocked(action='list').",
            }

        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        updated = parser.tombstone(text, matches, reason="manually-cleared", today=today)
        blocked_file.write_text(updated, encoding="utf-8")

        return {
            "cleared": True,
            "task": task_name,
            "agent": agent,
            "count": len(matches),
            "note": "tombstoned (record preserved), not deleted",
        }

    return {"error": f"Unknown action: {action}. Use 'list' or 'clear'."}


@mcp.tool
def otaman_read_message(
    cwd: str,
    message_stem: str,
) -> dict[str, Any]:
    """Read the full content of a specific bus message.

    Args:
        cwd: Current working directory of the calling agent
        message_stem: The message filename without .md extension (or partial match)
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    bus = _bus_dir(root)
    msg_file = bus / f"{message_stem}.md"

    if not msg_file.exists():
        matches = list(bus.glob(f"*{message_stem}*.md"))
        if len(matches) == 1:
            msg_file = matches[0]
        elif len(matches) > 1:
            return {"error": f"Ambiguous, matches: {[m.stem for m in matches[:5]]}"}
        else:
            return {"error": f"Message not found: {message_stem}"}

    text = msg_file.read_text(encoding="utf-8")
    # One read, one parser: core's parse returns the body alongside the
    # frontmatter, so the body no longer needs its own fence regex here.
    fm, body = _core_frontmatter.parse(text)
    body = body.strip()

    return {
        "stem": msg_file.stem,
        "frontmatter": fm,
        "body": body,
        "subject": _extract_subject(text),
    }


@mcp.tool
def otaman_complete(
    cwd: str,
    change_name: str,
    tasks: str = "",
    mark_all: bool = False,
) -> dict[str, Any]:
    """Report task completion: update tasks.md and send bus notification.

    Call this after implementing tasks from a task-assignment. It updates the
    tasks.md checkboxes in the specs repo and sends a task-complete message.

    Args:
        cwd: Current working directory of the calling agent
        change_name: OpenSpec change directory name (e.g., "add-pagination")
        tasks: Comma-separated task IDs or ranges (e.g., "2.1, 3.1-3.5")
        mark_all: If True, mark ALL tasks as complete (overrides tasks param)
    """
    import subprocess
    import sys

    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    if not tasks and not mark_all:
        return {"error": "Specify tasks (e.g., '2.1, 3.1-3.5') or set mark_all=True"}

    # Call actualize_tasks module (lives in src/otaman_plugin/, not scripts/)
    cmd = [
        sys.executable,
        "-m",
        "otaman_plugin.actualize_tasks",
        "--change",
        change_name,
        "--agent",
        agent,
        "--project-root",
        str(root),
    ]
    if mark_all:
        cmd.append("--all")
    elif tasks:
        cmd.extend(["--tasks", tasks])

    result = subprocess.run(cmd, capture_output=True, text=True)

    if result.returncode == 2:
        return {"error": result.stderr.strip() or result.stdout.strip()}

    import json

    try:
        report = json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        report = {"raw_output": result.stdout}

    # Send bus notification. `otaman_send` is an `@mcp.tool`-wrapped
    # FunctionTool, not directly callable — must go through `.fn` like any
    # other cross-tool call in this module (real bug found while wiring
    # `change=` through for blocked-entry-lifecycle 1.2: every real
    # `otaman_complete` invocation crashed here with "'FunctionTool' object
    # is not callable" before reaching this notification).
    task_label = "all tasks" if mark_all else f"tasks {tasks}"
    send_result = otaman_send.fn(
        cwd=cwd,
        to="all",
        subject=f"Tasks complete: {change_name}",
        body=f"**Agent**: {agent}\n**Change**: {change_name}\n**Completed**: {task_label}\n**Updated**: {report.get('updated', 0)} task(s) in tasks.md",
        msg_type="task-complete",
        change=change_name,
        priority="normal",
    )

    return {
        "actualized": report,
        "bus_message": send_result,
        "agent": agent,
        "change": change_name,
    }


@mcp.tool
def otaman_propose(
    cwd: str,
    title: str,
    problem: str = "",
    evidence: str = "",
    impact: str = "",
    direction: str = "",
    scope: str = "",
    routing: str = "",
    workaround: str = "",
    evidence_level: str = "",
    what_needs_to_change: str = "",
    why_needed: str = "",
    affected_repos: str = "",
    revises: str = "",
    sensitivity: str = "",
) -> dict[str, Any]:
    """Propose a spec change (creates spec-change-request on bus, blocks the agent).

    The result carries ``stage1`` (the gate's score and the findings that
    lowered it) and ``critique`` (what review was requested). Show both to the
    person you are working for, as they are.

    Use this when you discover a missing endpoint, contract gap, or spec change
    needed during implementation. After proposing, STOP working on the blocked
    feature and switch to other tasks.

    Every section below is answerable from what you already know at the moment
    you hit the problem. A section that genuinely does not apply takes
    ``n/a because <reason>`` — the refusal never forces invention, it only
    forbids silence. An SCR left with TODO sections is REFUSED (45% of SCRs
    ever filed carried them; one approved with three of four reading TODO
    produced two day-one implementation blockers).

    Args:
        cwd: Current working directory
        title: Short title for the proposed change (e.g., "add pagination to /users")
        problem: Problem as observed — what actually happened, not the fix
        evidence: Evidence — what you ran/read/measured that shows it is real
        impact: Impact — who or what is affected, and how badly
        direction: Proposed direction — the change you are asking for
        scope: Scope boundary — explicitly what this does NOT cover
        routing: Routing — which repos/agents implement it
        workaround: Workaround in use — what you are doing meanwhile
        evidence_level: One of measured | reproduced | observed-once | inferred
        what_needs_to_change: DEPRECATED alias, mapped to `direction`
        why_needed: DEPRECATED alias, mapped to `problem`
        affected_repos: DEPRECATED alias, mapped to `routing`
        revises: Message stem of your earlier proposal that this one replaces.
            Name it when refiling: the two then share the critique passes and
            sessions. Refused if it is not a proposal of yours.
        sensitivity: Class of the content, one of those the program's
            verification-gates.yaml declares; only agents cleared for it review
            the proposal. Omit for unrestricted. A revision keeps the class of
            the proposal it revises.
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    # Checked before anything is written: a wrong reference files nothing.
    revises = revises.strip()
    if revises:
        try:
            from otaman_core.proposal_chain import RevisionError, first_request_stem
        except ImportError:
            return {"error": "The installed otaman-core cannot check `revises`. Nothing was filed."}
        try:
            first_request_stem(root, revises, proposer=agent)
        except RevisionError as exc:
            return {"error": f"Refusing to propose — revises: {exc}. Nothing was filed."}

    # Core decides what is written, here too before anything is.
    try:
        from otaman_core.sensitivity import sensitivity_to_file
    except ImportError:
        if sensitivity:
            return {
                "error": "The installed otaman-core cannot check `sensitivity`. Nothing was filed."
            }
        filed_class = None
    else:
        try:
            filed_class = sensitivity_to_file(
                root, sensitivity or None, sender=agent, revises=revises or None
            )
        except ValueError as exc:
            return {"error": f"Refusing to propose — sensitivity: {exc}. Nothing was filed."}
    class_line = ""
    if filed_class is not None:
        import yaml

        class_line = yaml.safe_dump({"sensitivity": filed_class}, allow_unicode=True)

    now = datetime.now(timezone.utc)
    now_iso = now.strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = now.strftime("%Y%m%dT%H%M%S")

    slug = _slugify(title, max_len=40)
    msg_id = f"{now_ts}-scr-{slug}"
    bus = _bus_dir(root)
    bus.mkdir(parents=True, exist_ok=True)
    _acks_dir(root).mkdir(parents=True, exist_ok=True)

    # ONE template, shared with cli's `otaman propose` (1.1/1.2) — this path
    # used to hand-roll three old headings AND emit literal "TODO:" text,
    # i.e. it manufactured exactly the TODO theater the standard refuses.
    # Both transports must produce byte-identical section structure, so the
    # body is rendered by otaman-core rather than formatted here.
    scr = _scr_template()
    sections = {
        "problem": problem,
        "evidence": evidence,
        "impact": impact,
        "direction": direction,
        "scope": scope,
        "routing": routing,
        "workaround": workaround,
    }
    # Legacy args fill their mapped section only when the caller did not use
    # the explicit one — never silently overwrite a real answer with an alias.
    legacy_values = {
        "what_needs_to_change": what_needs_to_change,
        "why_needed": why_needed,
        "affected_repos": affected_repos,
    }
    for legacy_name, section_key in _LEGACY_SCR_PARAM_SECTIONS.items():
        value = legacy_values.get(legacy_name, "")
        if value and not sections.get(section_key):
            sections[section_key] = value
    sections = {k: v for k, v in sections.items() if v}
    level = evidence_level.strip() or None

    if scr is None:
        # Laggard bundle: no shared template available. Degrade to a minimal
        # body rather than refusing the write — see _scr_template().
        body = f"## Subject: Spec change request: {title}\n\n" + "\n\n".join(
            f"### {key.replace('_', ' ').title()}\n{value}" for key, value in sections.items()
        )
    else:
        body = scr.render(title, sections=sections, evidence_level=level)
        ok, errors = scr.validate(body, evidence_level=level)
        if not ok:
            # Refuse, and NAME the sections — "your SCR is incomplete" sends
            # the author back to the template; "Evidence, Impact are still
            # TODO" tells them what to type.
            return {
                "error": "Refusing to propose — this SCR is not decision-grade yet.",
                "errors": errors,
                "sections": {s.key: s.heading for s in scr.SECTIONS},
                "hint": (
                    "Fill each section, or write 'n/a because <reason>'. "
                    "Optional evidence_level: measured | reproduced | "
                    "observed-once | inferred"
                ),
            }

    content = f"""---
id: {msg_id}
from: {agent}
to: human
priority: high
type: spec-change-request
timestamp: {now_iso}
status: pending
{f"revises: {revises}{chr(10)}" if revises else ""}{class_line}---

{body}"""

    # The name holds only the second and the sender: never write over an
    # earlier request, take the next free number instead.
    suffix = 1
    while True:
        extra = "" if suffix == 1 else f"-{suffix}"
        filepath = bus / _build_filename(
            timestamp=now_ts,
            sender=agent,
            recipient="human",
            slug=f"spec-change-request{extra}",
        )
        try:
            with open(filepath, "x", encoding="utf-8") as handle:
                handle.write(content.replace(f"id: {msg_id}\n", f"id: {msg_id}{extra}\n", 1))
            break
        except FileExistsError:
            suffix += 1

    # Record blocked task. The `Change:` field (auto-clear-blocked-entries
    # task 1.5) carries the slug derived from the title so the
    # task-assignment fallback can match later, even if the approving
    # message's body lacks the proposal stem.
    blocked_dir = root / ".agents" / "blocked"
    blocked_dir.mkdir(parents=True, exist_ok=True)
    blocked_file = blocked_dir / f"{agent}.md"
    blocked_entry = f"""
## Blocked: {title}
- **Proposal**: {filepath.stem}
- **Change**: {slug}
- **Blocked since**: {now_iso}
- **Depends on**: spec-change-approved + spec-change notification
- **Task to resume**: Implement feature after spec is committed
"""
    with open(blocked_file, "a", encoding="utf-8") as f:
        f.write(blocked_entry)

    # Stage 2 of the proposal gate. The proposal is already filed: a critique
    # that cannot be requested is reported, never a failed proposal (D1).
    try:
        critique = dispatch_critique(root, filepath.stem).render()
    except Exception as exc:  # noqa: BLE001 - advisory; see above
        critique = f"critique not requested: {type(exc).__name__}: {exc}"

    return {
        "proposed": True,
        "stage1": stage1_report(root, body, title),
        "critique": critique,
        "message": filepath.stem,
        "agent": agent,
        "title": title,
        "blocked": True,
        "warning": "STOP: Do NOT implement features depending on this spec change. Switch to other tasks. Check /otaman:check for approval.",
    }


@mcp.tool
def otaman_set_agent(cwd: str, agent_name: str) -> dict[str, Any]:
    """DEPRECATED. Returns a deprecation notice; performs no side effects.

    Per `agent-identity-per-directory` spec (D6): the canonical identity
    mechanisms are the `OTAMAN_AGENT` env var (highest priority) or an
    `agent:` field in a repo's `.otaman` marker. Writing to
    `.agents/current-agent` is no longer the correct identity mechanism.
    """
    return {
        "deprecated": True,
        "message": (
            "otaman_set_agent is deprecated. Set OTAMAN_AGENT env var or "
            "add 'agent: <name>' to your repo's .otaman file instead. "
            "Writing to current-agent is no longer the correct identity mechanism."
        ),
    }


@mcp.tool
def otaman_list_agents(cwd: str) -> dict[str, Any]:
    """List all agents, their owned repos, and roles.

    Args:
        cwd: Current working directory
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agents_file = root / ".agents" / "agents.yaml"
    if not agents_file.exists():
        return {"error": "agents.yaml not found"}

    # Parse agents.yaml (lightweight, no PyYAML dependency)
    text = agents_file.read_text(encoding="utf-8")
    agents: list[dict[str, Any]] = []
    current: dict[str, Any] = {}
    in_owns = False
    in_triggers = False

    for line in text.splitlines():
        stripped = line.strip()
        if line.startswith("- name:") or line.startswith("  - name:"):
            if current:
                agents.append(current)
            current = {"name": stripped.split(":", 1)[1].strip()}
            in_owns = False
            in_triggers = False
        elif stripped.startswith("role:"):
            current["role"] = stripped.split(":", 1)[1].strip()
        elif stripped == "owns:":
            in_owns = True
            in_triggers = False
            current["owns"] = []
        elif stripped == "triggers:":
            in_triggers = True
            in_owns = False
            current["triggers"] = []
        elif stripped.startswith("- ") and in_owns:
            current.setdefault("owns", []).append(stripped[2:].strip())
        elif stripped.startswith("- ") and in_triggers:
            current.setdefault("triggers", []).append(stripped[2:].strip())
        elif not stripped.startswith("-") and not stripped.startswith("  "):
            in_owns = False
            in_triggers = False
    if current:
        agents.append(current)

    # Current identity
    identity = _get_agent_identity(root, cwd)

    return {
        "agents": agents,
        "current_agent": identity,
        "count": len(agents),
    }


@mcp.tool
def otaman_cleanup(cwd: str, dry_run: bool = False) -> dict[str, Any]:
    """Archive old bus messages — and, past the delete window, DESTROY them.

    NOT archive-only, despite what this docstring said until 2026-10-02. The
    underlying cleanup runs two steps in ONE invocation: it archives fully-acked
    messages past `archive_days`, then deletes archive month-directories past
    `delete_days`. On a bus that has not been swept in months, a message is
    archived and purged seconds apart in the same run.

    deploy-agent lost 591 messages to exactly this on 2026-10-01 and recovered
    them only because otaman-meta happens to be a git repo with the deletions
    uncommitted. A tenant without that accident loses them outright.

    `dry_run` DOES NOT PROTECT YOU and is the trap, not the safeguard: it
    reports what would be "Archived", lists the month buckets, and never says
    delete. A month older than the delete window appearing in that list will be
    destroyed, not moved. deploy read it as "these will be moved", said so, and
    was wrong.

    This tool is currently INERT — its helper script is not shipped, so every
    call returns an error rather than doing anything. That is luck, not design:
    it is a second path to the same operation and would have had the same
    effect. There is a fleet-wide DO-NOT-RUN advisory on the verb
    (deploy-agent 20261001T215947) until cli ships a fix.

    Args:
        cwd: Current working directory
        dry_run: Reports intent only. Does NOT distinguish archive from delete —
            read the advisory above before trusting its output.
    """
    import subprocess
    import sys

    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    # Locate the cleanup helper at <repo>/scripts/cleanup-bus.py. After
    # ce-org-agent-bootstrap moved this module into the otaman_plugin.servers
    # package, the path is four parents up (servers → otaman_plugin → src →
    # repo). When installed via pip the repo-root scripts/ tree isn't
    # present; report a clean error in that case rather than spawning a
    # missing-file traceback.
    scripts_dir = Path(__file__).resolve().parents[3] / "scripts"
    script = scripts_dir / "cleanup-bus.py"
    if not script.is_file():
        return {
            "error": (
                "cleanup-bus.py not found alongside the plugin source. "
                "This MCP tool requires the otaman-plugin dev layout; the "
                "CE installed-package mode does not currently ship the "
                "helper script."
            )
        }

    cmd = [sys.executable, str(script), str(root)]
    if dry_run:
        cmd.append("--dry-run")

    result = subprocess.run(cmd, capture_output=True, text=True)

    import json

    try:
        return json.loads(result.stdout)
    except (json.JSONDecodeError, ValueError):
        return {"raw_output": result.stdout, "stderr": result.stderr}


@mcp.tool
def otaman_read_spec(
    cwd: str,
    spec_path: str = "",
) -> dict[str, Any]:
    """Read a spec file from the specs repo without needing bash permissions.

    Args:
        cwd: Current working directory
        spec_path: Relative path within the specs repo (e.g., "openspec/specs/auth/spec.md").
                   If empty, lists available spec directories.
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    # Find specs path from platform.yaml
    config_file = root / "platform.yaml"
    specs_rel = ""
    if config_file.exists():
        for line in config_file.read_text(encoding="utf-8").splitlines():
            # Simple extraction: look for path: under specs: section
            stripped = line.strip()
            if stripped.startswith("path:") and specs_rel == "_pending":
                specs_rel = stripped.split(":", 1)[1].strip()
                break
            if stripped == "specs:":
                specs_rel = "_pending"

    if not specs_rel or specs_rel == "_pending":
        return {"error": "No specs.path configured in platform.yaml"}

    specs_dir = (root / specs_rel).resolve()
    if not specs_dir.is_dir():
        return {"error": f"Specs directory not found: {specs_rel}"}

    if not spec_path:
        # List available spec directories
        entries: list[str] = []
        for entry in sorted(specs_dir.rglob("*.md")):
            rel = entry.relative_to(specs_dir).as_posix()
            entries.append(rel)
        return {
            "specs_root": str(specs_dir),
            "files": entries[:100],  # limit to 100
            "count": len(entries),
        }

    target = specs_dir / spec_path
    if not target.exists():
        return {"error": f"Spec file not found: {spec_path}"}
    if not target.is_file():
        # It's a directory — list contents
        entries = []
        for entry in sorted(target.rglob("*.md")):
            entries.append(entry.relative_to(specs_dir).as_posix())
        return {"directory": spec_path, "files": entries[:100]}

    content = target.read_text(encoding="utf-8")
    return {
        "path": spec_path,
        "content": content,
        "size": len(content),
    }


@mcp.tool
def otaman_queue(
    cwd: str,
    action: str = "read",
    content: str = "",
) -> dict[str, Any]:
    """Read or update the agent's task queue file.

    Args:
        cwd: Current working directory
        action: "read" to view queue, "update" to replace queue content
        content: New queue content (only used with action="update")
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    agent = _get_agent_identity(root, cwd)
    if not agent:
        return {"error": "No agent identity found"}

    queue_file = root / ".agents" / "queue" / f"{agent}.md"

    if action == "read":
        if not queue_file.exists():
            return {"agent": agent, "queue": "(no queue file)", "empty": True}
        text = queue_file.read_text(encoding="utf-8")
        return {"agent": agent, "queue": text, "empty": not text.strip()}

    elif action == "update":
        if not content:
            return {"error": "content required for action='update'"}
        queue_file.parent.mkdir(parents=True, exist_ok=True)
        queue_file.write_text(content, encoding="utf-8")
        return {"agent": agent, "updated": True}

    return {"error": f"Unknown action: {action}. Use 'read' or 'update'."}


@mcp.tool
def otaman_notify_change(cwd: str, change_name: str) -> dict[str, Any]:
    """Send a `spec-change` notification + dispatch task-assignments.

    Post-merge-spec-notify task 2.1 — MCP mirror of the bash
    `otaman notify-change` command. Use after a spec PR is merged on
    GitHub (the post-commit hook does not fire on GitHub-side merges).

    Recipient derivation matches `spec-change-hook.sh` exactly:
    `@otaman-<repo>` annotations in `tasks.md` → repo owners via
    `platform.yaml repos[]`. Fallback to `spec-agent` when no `tasks.md`,
    or `[spec-agent, human]` when `tasks.md` has no annotations.

    Calls `map-tasks.py` for task-assignment dispatch when available;
    gracefully skips with a warning when the script is absent
    (depends on map-tasks-dispatch shipping).

    Idempotency: NOT guaranteed. Running twice sends duplicate messages.
    Caller (typically spec-agent post-merge) is responsible for calling
    it once per change.

    Args:
        cwd: Current working directory of the calling agent
        change_name: OpenSpec change slug — must match a directory under
                     ``<specs.path>/openspec/changes/``

    Returns:
        Dict with keys: ``change_name``, ``recipients``, ``message_path``,
        ``map_tasks_called``, ``map_tasks_path``, ``tasks_md_path``,
        plus ``error`` when something failed (and ``exit_code``), and
        ``requirement_critique``: whether an ``authored`` change's critique
        started, and if not why.
    """
    root = _find_project_root(cwd)
    if not root:
        return {"error": "No otaman project found"}

    try:
        # The cli ships the canonical implementation; importing keeps the
        # MCP and CLI paths byte-equivalent without duplicating logic.
        from otaman_cli.notify_change import notify_change
    except ImportError as exc:
        return {
            "error": (
                "otaman-cli is not importable from the bus_server runtime; "
                f"install it to use otaman_notify_change ({exc})"
            )
        }

    exit_code, summary = notify_change(root, change_name)
    summary["exit_code"] = exit_code
    if "error" not in summary:
        # critique-depth-by-mistake-level 3.2: the notification starts it, also
        # when the dispatch gate refused (an authored change is not yet approved).
        from otaman_plugin.requirement_critique_dispatch import start_requirement_critique

        summary["requirement_critique"] = start_requirement_critique(root, change_name).render()
    return summary


if __name__ == "__main__":
    mcp.run(transport="stdio", show_banner=False)
