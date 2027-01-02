#!/usr/bin/env python3
"""Map OpenSpec tasks to repo owners and generate bus notifications.

Reads tasks.md from an OpenSpec active feature directory, parses task items,
maps them to repo owners using ownership.json, and creates bus messages for
each assigned agent.

Usage:
    python map-tasks.py <path-to-tasks.md>
    python map-tasks.py <openspec-feature-dir>

Output:
    - JSON report to stdout with task-to-owner mapping
    - Bus message files created in .agents/bus/

Exit codes:
    0 — success
    1 — no tasks found or mapping failed
    2 — error (file not found, parse error)
    3 — no usable program: no otaman root, or no readable platform.yaml in it
"""

from __future__ import annotations

import inspect
import json
import os
import re
import sys
from collections import defaultdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(2)


from otaman_core._resolve import find_maestro_root as find_project_root  # shared resolver
from otaman_core.bus_stem import build_stem, slugify  # the ONE stem writer

# spec-gate-hardening 1.3(c): same slug shape otaman-core's validate_message
# enforces on x-gate-waived, so an invalid/malformed env value is dropped
# here rather than shipped as a message that fails validation downstream.
_GATE_WAIVED_SLUG = re.compile(r"^[a-z][a-z0-9-]*[a-z0-9]$")

#: `_ANNOTATION_RE` was deleted with this change. It existed to tell a DROP
#: from a line that is legitimately nobody's, by re-searching the task text for
#: an annotation — and its own comment warned it "must not become a second
#: implementation" of resolution. It was worse than that: the parser stripped
#: the annotation out of the field it searched, so it matched only annotations
#: the parser had FAILED to parse, and reported zero drops for the very
#: haulops case it was written for. The resolver now records `drop_reason`
#: where the decision is made. Do not reintroduce a regex here.


def _owner_map(entries: Any) -> dict[str, str]:
    """``{repo_name: owner}`` from a ``repos`` list, skipping disabled repos
    (archived/suspended) so tasks are never assigned to them."""
    if not isinstance(entries, list):
        return {}
    return {
        repo["name"]: repo["owner"]
        for repo in entries
        if isinstance(repo, dict)
        and repo.get("name")
        and repo.get("owner")
        and not repo.get("disabled", False)
    }


def load_ownership(project_root: Path) -> dict[str, str]:
    """Owner map from ``.agents/ownership.json``, falling back to
    ``platform.yaml`` ``repos[]``.

    The fallback is not cosmetic. This module replaced a second
    implementation (``scripts/map-tasks.py``) that read owners from
    platform.yaml and never looked at ownership.json, so a tree carrying only
    platform.yaml used to dispatch fine through the hook. Requiring
    ownership.json here would have quietly narrowed that while fixing the
    root-resolution bug — trading one silent dispatch failure for another.

    ownership.json still WINS when present: `otaman init` generates it, and it
    is the file that records `disabled` repos.
    """
    path = project_root / ".agents" / "ownership.json"
    if path.is_file():
        try:
            with open(path, encoding="utf-8") as f:
                owners = _owner_map(json.load(f).get("repos", []))
            if owners:
                return owners
        except (OSError, json.JSONDecodeError):
            pass  # fall through — a broken file should not kill dispatch
    return _owner_map(load_platform_config(project_root).get("repos", []))


def load_platform_config(project_root: Path) -> dict[str, Any]:
    """Load platform.yaml."""
    for name in ("platform.yaml", "platform.yml"):
        path = project_root / name
        if path.exists():
            with open(path, encoding="utf-8") as f:
                return yaml.safe_load(f)
    return {}


def _platform_yaml_problem(project_root: Path) -> str | None:
    """Why the program's platform.yaml cannot be used, or ``None`` if it can."""
    for name in ("platform.yaml", "platform.yml"):
        path = project_root / name
        if not path.is_file():
            continue
        try:
            loaded = yaml.safe_load(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, yaml.YAMLError) as exc:
            return f"{path} could not be read ({type(exc).__name__})"
        if not isinstance(loaded, dict):
            return f"{path} is empty or is not a platform config"
        return None
    return f"platform.yaml not found in the otaman root {project_root}"


#: Routing provenance, recorded at resolution time rather than re-derived.
#: 2.5 needs counts separated by HOW a task was routed, and a count derived
#: after the fact from the same text the resolver already consumed is how the
#: drop detector went dead — a derived value recovered by re-parsing.
ROUTED_BY_ANNOTATION = "annotation"
ROUTED_BY_HEADER = "header"

#: Group headers that must never dispatch to a code-repo agent (2.4). These
#: are stages owned by the specs author or by a human: a task under them is
#: not implementation work, and sending it to an implementer is how a
#: verification gate gets "done" by the agent it was meant to check.
_NON_DISPATCH_GROUP_RE = re.compile(
    r"\b(verification|verify|human|hitl|questions? stage|sign-?off|approval)\b",
    re.IGNORECASE,
)


def _task_blocks(content: str) -> list[tuple[str, bool, str]]:
    """Split tasks.md into ``(block_text, done, group)`` triples.

    1.1: a task is a BLOCK — its first line plus every continuation line
    under it — not a single line. The previous parser read one line and
    discarded the rest, so an annotation, a STOP-AT, or anything else written
    on a continuation line was invisible to routing. tasks.md in this program
    routinely wraps: the sequenced-assignment tasks alone carry four
    continuation lines each.
    """
    blocks: list[tuple[str, bool, str]] = []
    group = ""
    cur: list[str] | None = None
    cur_done = False
    cur_group = ""

    def flush() -> None:
        nonlocal cur
        if cur is not None:
            blocks.append(("\n".join(cur).strip(), cur_done, cur_group))
            cur = None

    for line in content.splitlines():
        stripped = line.strip()

        header = re.match(r"^#{1,6}\s+(.+)", stripped)
        if header:
            flush()
            group = header.group(1).strip()
            continue

        item = re.match(r"^-\s+\[([ xX])\]\s+(.+)", stripped)
        if item:
            flush()
            cur, cur_done, cur_group = [item.group(2).strip()], item.group(1).lower() == "x", group
            continue

        if cur is None:
            continue
        if not stripped:
            # A blank line does NOT end a block: a wrapped task with a blank
            # line before its continuation is common, and treating it as a
            # terminator was how half of a task's text went missing.
            cur.append("")
            continue
        if re.match(r"^-\s+\[[ xX]\]", stripped) or stripped.startswith("#"):
            flush()
            continue
        cur.append(stripped)

    flush()
    return blocks


#: An @-token SHAPED like an annotation: the `@` must open a token — start of
#: the block, or after whitespace or one of ( ` [ .
#:
#: The old pattern was a bare `re.search(r"@([A-Za-z0-9][\w-]*)", block)`: no
#: boundary, first-wins. spec-agent measured the cost (20261227T122818) — their
#: prose carried `e2e01@51.158.148.200` and the systemd template unit
#: `otaman-runner@otaman-dev.service`, which parsed as `@51` and `@otaman-dev`,
#: resolved to no owner, and dropped ALL 32 tasks in the file, not just two.
#:
#: core-agent measured the boundary property across openspec (20261227T122733):
#: 2294 @-tokens follow whitespace or ( ` [ , 121 follow a word character, and
#: not one of the 121 is an annotation. Re-measured on tasks.md alone: 10
#: embedded tokens — h@51.158.148.200, c@1.10.0, b@local, r@host.example.com,
#: e@otaman-dev.service — again zero annotations. Both of spec-agent's cases
#: are in that set, so the boundary alone fixes the whole-file shape.
#:
#: `\w` keeps dots OUT of the token, so `otaman-dev.service` cannot contribute
#: `.service` to a repo name; the boundary is what stops it being read at all.
_AT_TOKEN_PATTERN = r"(?:(?<=\s)|(?<=[(`\[])|(?<=\A))@([A-Za-z0-9][\w-]*)"
_AT_TOKEN_RE = re.compile(_AT_TOKEN_PATTERN)


def parse_tasks_md(tasks_path: Path) -> list[dict[str, Any]]:
    """Parse a tasks.md file into structured task items.

    Supports:
    - [ ] Task description
    - [ ] Task description @repo-name            (annotation ANYWHERE in the block)
    - [ ] **repo-name**: Task description
    - Markdown headers as task groups, retained as a routing candidate (1.3)

    Each item carries:
      text        the first line, with the annotation and bold prefix removed
      block       the whole block, VERBATIM — annotation included
      annotation  the repo named by an annotation anywhere in the block, or None
      group       the section header it sits under
      done        whether it is ticked
    """
    content = tasks_path.read_text(encoding="utf-8")
    tasks: list[dict[str, Any]] = []

    for block, done, group in _task_blocks(content):
        first_line = block.splitlines()[0].strip() if block else ""
        text = first_line
        annotation = None

        # 1.2: the annotation is recognised ANYWHERE in the block, not only at
        # the end of the first line. The old anchor was `@([\w-]+)\s*$` on the
        # first line (was map_tasks.py:137), so `... @otaman-plugin and then
        # more words` parsed as unannotated — measured, and it then reached the
        # right owner only by accident through the keyword matcher D1 deletes.
        candidates = [m.group(1) for m in _AT_TOKEN_RE.finditer(block)]
        if candidates:
            # First-wins is PROVISIONAL here. `_resolve_task` has `ownership`
            # and picks the candidate that resolves; this keeps the previous
            # value for the single-candidate case, which is almost all of them.
            annotation = candidates[0]
            # Strip it from the DISPLAY text only when it trails the first
            # line, preserving the previous rendering for the common case.
            trailing = re.search(_AT_TOKEN_PATTERN + r"\s*$", first_line)
            if trailing:
                text = first_line[: trailing.start()].strip()

        bold_match = re.match(r"\*\*([\w-]+)\*\*:\s*(.+)", text)
        if bold_match:
            annotation = annotation or bold_match.group(1)
            text = bold_match.group(2).strip()

        tasks.append(
            {
                "text": text,
                "block": block,
                "done": done,
                "group": group,
                "annotation": annotation,
                # Every boundary-shaped @-token in the block, in order. The
                # resolver needs them all: one of them may be prose that
                # happens to name a real repo, and position cannot tell which.
                "annotation_candidates": candidates,
                # Kept for callers that read it; it is the annotation, never a
                # guess. `infer_repo_from_task` and its keyword sets are gone
                # (design D1) and there is deliberately no flag to revive them.
                "repo_hint": annotation,
            }
        )

    return tasks


def _candidates_in(haystack: str, names: list[str]) -> list[str]:
    """Known names mentioned in *haystack*, longest first.

    Longest-first matters: `otaman-core` must not be reported as a competitor
    of `otaman-core-extras` merely because one contains the other.
    """
    found: list[str] = []
    for name in sorted(names, key=len, reverse=True):
        if re.search(rf"(?<![\w-]){re.escape(name)}(?![\w-])", haystack, re.IGNORECASE):
            if not any(name in f for f in found):
                found.append(name)
    return found


def resolve_task_owner(
    task: dict[str, Any],
    ownership: dict[str, str],
    *,
    specs_repo: str | None = None,
) -> dict[str, Any]:
    """Resolve one task to ``(repo, owner, routed_by)`` and report a drop.

    Precedence, and nothing else (2.1): ANNOTATION, then the section HEADER,
    then unrouted. `infer_repo_from_task` is deleted — it matched a bare
    substring of the task text, so a docs task mentioning "component" routed to
    otaman-web and a plugin task mentioning otaman-core routed to core-agent.
    It had zero test coverage.
    """
    repo_names = list(ownership.keys())
    owners = {v for v in ownership.values() if v}

    task.setdefault("drop_reason", None)
    task["routed_by"] = None

    annotation = task.get("annotation")

    # Position never decides between two annotations. `parse_tasks_md` cannot
    # tell an annotation from prose naming a real repo — only `ownership` can —
    # so it hands over every boundary-shaped candidate and the choice is made
    # here (spec-agent 20261227T122818: "the resolver itself surface the
    # ambiguity it already sees").
    candidates = list(
        dict.fromkeys(task.get("annotation_candidates") or ([annotation] if annotation else []))
    )
    if candidates:
        resolvable = [c for c in candidates if c in ownership]
        if len(resolvable) > 1:
            # Two owners asked for by one task. First-wins answered this
            # silently by position: a task annotated @otaman-specs whose prose
            # named @otaman-core went to core-agent with no trace. A question
            # is not a routing decision.
            named = ", ".join(f"@{c}" for c in resolvable)
            task["repo"], task["owner"] = None, ""
            task["drop_reason"] = (
                f"carries {len(resolvable)} annotations that each resolve to an "
                f"owner ({named}) — routing by position would silently pick "
                f"@{resolvable[0]}; name exactly one"
            )
            return task
        if len(resolvable) == 1:
            # NOT necessarily candidates[0]: prose may precede the annotation.
            annotation = resolvable[0]
        else:
            # Nothing resolves. Keep the loud drop for a candidate SHAPED like
            # one of our repos — a misspelt `@otaman-mobile` is a typo someone
            # should hear about (20 in tasks.md today, all dropping). A
            # non-repo-shaped token at a boundary is prose: `@solution` and
            # `@local` appear in tasks.md and must not take dispatch down with
            # them, which is exactly case 1's blast radius.
            shaped = [c for c in candidates if c.startswith("otaman-")]
            annotation = shaped[0] if shaped else None
    if annotation:
        if annotation in ownership:
            task["repo"], task["owner"] = annotation, ownership[annotation]
            task["routed_by"] = ROUTED_BY_ANNOTATION
            return task
        # 2.3: an annotation naming a repo with no owner is a DROP — someone
        # asked and nobody got it — and resolution STOPS. Falling through to
        # the header would silently reassign work that named its destination.
        task["repo"], task["owner"] = annotation, ""
        task["drop_reason"] = f"annotated @{annotation}, which resolves to no owner"
        return task

    group = task.get("group") or ""
    if group:
        # 2.4: a stage owned by the specs author or a human never dispatches to
        # a code-repo agent, however many repo names its title happens to
        # contain.
        if _NON_DISPATCH_GROUP_RE.search(group) or (
            specs_repo and specs_repo.lower() in group.lower()
        ):
            task["repo"], task["owner"] = None, ""
            task["drop_reason"] = None
            return task

        hits = _candidates_in(group, repo_names)
        agent_hits = [a for a in sorted(owners) if _candidates_in(group, [a])]
        resolved = {ownership[h] for h in hits} | set(agent_hits)

        if len(resolved) > 1:
            # 2.2: iteration order never decides. Two owners at one precedence
            # level is ambiguity, and guessing one is how a dispatch becomes
            # undebuggable — the competitors are named instead.
            task["repo"], task["owner"] = None, ""
            task["drop_reason"] = (
                "group header names more than one owner ("
                + ", ".join(sorted(resolved))
                + "); refusing to pick one"
            )
            return task
        if len(resolved) == 1:
            owner = next(iter(resolved))
            task["repo"] = hits[0] if hits else None
            task["owner"] = owner
            task["routed_by"] = ROUTED_BY_HEADER
            return task

    task["repo"], task["owner"] = None, ""
    return task


def map_tasks_to_owners(
    tasks: list[dict[str, Any]],
    ownership: dict[str, str],
    *,
    specs_repo: str | None = None,
) -> list[dict[str, Any]]:
    """Map each task to a repo owner. Returns the enriched task list."""
    for task in tasks:
        resolve_task_owner(task, ownership, specs_repo=specs_repo)
    return tasks


# ---------------------------------------------------------------------------
# The tick-latency window (conformance, spec-agent 20260925T171639)
#
# `otaman complete` files a task-complete on the bus; spec-agent applies the
# tasks.md tick on their next session sweep. Between those two moments the file
# still reads `- [ ]`, so any specs push re-dispatches finished work.
#
# Measured: cli filed srf 1.3 complete at 11:52 and was re-assigned it twice by
# the 14:56/14:58 pushes. Three of my own completed tasks were re-dispatched the
# same way. cli had the context to recognise it; an agent with less would redo
# the work.
#
# Ruling: the bus filing is the authority DURING the window; tasks.md remains
# the durable record it syncs to. So dispatch consults the bus first.

# task-complete-reconciler 1.1 (core #85, 579e105): this reader used to live
# here. Core now owns it — task_id_of, filed_complete_at, filed_complete_ids,
# last_untick_at and is_effectively_complete, ported verbatim — so plugin's
# dispatch consult and cli's sweep/drift-count read ONE implementation. Two
# copies of a rule this subtle (a filing older than its task's most recent
# un-tick is stale evidence) drift apart exactly when it matters.
#
# Probed rather than imported hard: the installed bundle can lag the checkout,
# and a dispatcher must not become unimportable because core has not shipped
# yet. The degradation is loud and re-dispatches — see _consult_filed below.
try:
    from otaman_core.task_complete import (
        COMPLETED_ALL,
        filed_complete_at,
        is_effectively_complete,
        task_id_of,
    )

    _CORE_READER_ERROR: str | None = None
except ImportError as exc:  # pragma: no cover — laggard-bundle path
    COMPLETED_ALL = "*"
    filed_complete_at = None  # type: ignore[assignment]
    is_effectively_complete = None  # type: ignore[assignment]
    task_id_of = None  # type: ignore[assignment]
    _CORE_READER_ERROR = str(exc)


#: An assignment acked with this kind is one the recipient says is DONE.
#: Anything else — unacked, or acked `read` — is work in flight.
_ACK_TERMINAL = "resolved"


#: What the suppression consult does NOT catch (design D6).
#:
#: An executable register, not a comment, because a narrow guard that is silent
#: about its blind spots reads as CLEAN when it is merely narrow — cli's
#: blocked-parser guard (2026-09-23) is the reference shape. Each entry carries
#: the reason it is not caught and the evidence anchor for that decision, so a
#: reader can tell a deliberate limit from an oversight.
#:
#: This register's own existence was argued for by a blind spot that was NOT in
#: it: the writer truncated the feature slug to 30 characters while the reader
#: globbed the full name, so suppression never fired for a long change name and
#: said nothing about it (measured: 0 of 9 live assignments found). That one is
#: now CAUGHT and is therefore absent from the list below — a register is for
#: limits you keep, not defects you fixed.
SUPPRESSION_BLIND_SPOTS: tuple[dict[str, str], ...] = (
    {
        "shape": "assignment acked but not worked",
        "reason": (
            "an ack of `resolved` is taken at the recipient's word, so an assignment "
            "acked and then abandoned looks complete to this consult and is not "
            "re-dispatched. Papering over it here would hide the missing filing, "
            "which is the real defect (design D2)."
        ),
        "anchor": "design D2",
    },
    {
        "shape": "task text edited between commits",
        "reason": (
            "the tuple is (change, task-id, owner), so a task whose TEXT changed "
            "still matches, but one whose ID changed is a different task and goes "
            "out again. Text normalisation is deliberately not attempted: which "
            "edits preserve identity is a routing question, not a local one."
        ),
        "anchor": "20261209T212513",
    },
    {
        "shape": "assignment delivered off-bus",
        "reason": (
            "the consult reads bus files. An assignment delivered by any transport "
            "that writes no bus message is invisible to it, and no amount of "
            "scanning here can see one."
        ),
        "anchor": "design D6",
    },
)

#: The signals the consult actually consults. Frozen so that ADDING or REMOVING
#: a suppression signal fails the register test and forces the blind-spot list
#: to be re-stated rather than silently going stale.
#:
#: Honest about what this can and cannot do: it is a tripwire on the guard's
#: SHAPE, not an oracle for unknown unknowns. It cannot discover a blind spot
#: nobody has thought of — the truncation defect sat here for weeks and no test
#: could have named it. What it does catch is the next person widening or
#: narrowing the guard and leaving the register describing the old one.
SUPPRESSION_SIGNALS: tuple[str, ...] = (
    "filed-complete",
    "live-unacked-assignment",
    "retraction-by-untick",
)


#: How many characters of the feature name reach a dispatch filename. The
#: writer has always truncated here; the READER did not, and that mismatch is
#: the defect 2.1 closes.
_DISPATCH_SLUG_MAX = 30


def dispatch_slug(feature_name: str) -> str:
    """The feature slug exactly as it appears in a dispatch assignment's name.

    ONE derivation, called by both the writer and the live-assignment reader.
    They disagreed: the writer truncated to 30 characters
    (`feature_name.lower().replace(" ", "-")[:30]`) and the reader globbed the
    FULL name, so suppression could only ever match a change whose name was
    short enough not to be cut.

    Measured against the live bus before the fix:

        observers-schema-ratification (29)        reader found 6 of 6
        task-dispatch-routing-precedence (32)     reader found 0 of 2
        dispatch-idempotency-and-terminal-clear   reader found 0 of 9

    So the suppression shipped in #134 — written because re-dispatch was 52% of
    all traffic — never fired for any change with a name longer than 30
    characters, and reported NO problems while not firing. A consult that found
    nothing and a consult that could not match were indistinguishable, which is
    the exact failure the consult exists to end.

    It is one function rather than two matching constants because two constants
    is the same defect waiting for someone to edit one of them.
    """
    return slugify(feature_name, max_len=_DISPATCH_SLUG_MAX)


def declared_feature_of(body: str) -> str | None:
    """The feature a dispatch assignment says it is for, from its own body.

    The filename slug is LOSSY — truncated, and non-alphanumerics collapsed —
    so two different changes can share one. Matching on it alone would let a
    live assignment for `some-change-alpha` suppress a dispatch for
    `some-change-alphabet`, and a wrongly suppressed assignment is invisible:
    nobody looks for a message that never arrived. The body carries the full
    name, so the filename narrows the search and the body decides.
    """
    m = re.search(r'tasks from the feature "([^"]+)"', body)
    if m:
        return m.group(1)
    m = re.search(r'Tasks assigned from "([^"]+)"', body)
    return m.group(1) if m else None


def _live_assignment_task_ids(
    project_root: Path, feature_name: str, config: dict[str, Any]
) -> tuple[dict[str, set[str]], list[str]]:
    """`{owner: {task-id, ...}}` already out on the bus and NOT yet resolved.

    THE SECOND SUPPRESSION SIGNAL (relayed from the pmeets tenant via deploy,
    20261008T091419). Until now a FILED COMPLETION was the only thing that
    stopped a re-dispatch, so a task that had been dispatched but not yet
    completed — the normal state of in-flight work — went out again on every
    subsequent tasks.md commit. Measured on otaman-dev: 357 dispatches across
    172 distinct (change, recipient) pairs, 185 re-emissions, 52% of all
    dispatch traffic, worst cases 7x.

    WHAT COUNTS AS LIVE. An assignment in the bus whose ack is absent or
    `read`. An ack of `read` means "seen, queued, in flight" — exactly the
    case that must not be duplicated. An assignment acked `resolved` is NOT
    live: the recipient says it is done, and if no completion was filed then
    the missing filing is the real defect and re-dispatch is how the fleet
    notices. Papering over that here would hide it.

    FAILS OPEN, loudly, like the filed-completion consult: an unreadable bus
    returns no suppressions and a problem string. Silently suppressing
    nothing is indistinguishable from a clean scan; silently suppressing
    everything would drop real assignments.
    """
    bus_rel = config.get("communication", {}).get("bus_path", ".agents/bus")
    active = project_root / bus_rel / "active"
    if not active.is_dir():
        # NOT a problem: an absent bus directory is a determinate answer —
        # nothing has ever been dispatched here, so nothing can be live. Only
        # an unreadable bus is indeterminate. Reporting this as a problem made
        # the could-not-consult warning fire on every first dispatch, which
        # test_available_reader_reports_no_problem correctly refused: "a
        # warning that is always on is a warning nobody reads."
        return {}, []

    live: dict[str, set[str]] = {}
    slug = dispatch_slug(feature_name)
    try:
        candidates = sorted(active.glob(f"*-otaman-to-*-tasks-{slug}.md"))
    except OSError as exc:
        return {}, [f"live-assignment consult SKIPPED — {type(exc).__name__}: {exc}"]

    for path in candidates:
        stem = path.name[: -len(".md")]
        # `...-otaman-to-<owner>-tasks-<slug>`
        try:
            owner = stem.split("-otaman-to-", 1)[1].rsplit(f"-tasks-{slug}", 1)[0]
        except IndexError:
            continue
        if not owner:
            continue
        ack = active / "acks" / f"{stem}.{owner}.ack"
        try:
            kind = ack.read_text(encoding="utf-8").strip().lower() if ack.is_file() else ""
        except OSError:
            kind = ""
        if _ACK_TERMINAL in kind:
            continue  # recipient says done — a missing filing is a different defect
        try:
            body = path.read_text(encoding="utf-8")
        except OSError:
            continue
        # The slug matched; now confirm the assignment is for THIS change.
        # A truncated slug is shared by any change with the same first 30
        # characters, and suppressing across two changes would silently drop a
        # real assignment. An assignment that declares nothing is accepted —
        # older messages predate the Subject wording and refusing them would
        # reintroduce the re-dispatch this consult exists to stop.
        declared = declared_feature_of(body)
        if declared is not None and declared != feature_name:
            continue
        for line in body.splitlines():
            stripped = line.lstrip()
            if not stripped.startswith("- ["):
                continue
            # core's task_id_of matches from the START of the text, so the
            # checkbox prefix has to go first — `_consult_filed` gets this for
            # free by passing the already-parsed task["text"]. Found by the
            # function returning {} against 20 live assignments.
            text = re.sub(r"^-\s*\[[^\]]*\]\s*", "", stripped)
            tid = task_id_of(text)
            if tid:
                live.setdefault(owner, set()).add(tid)
    return live, []


def _consult_filed(
    tasks: list[dict[str, Any]],
    tasks_path: Path,
    project_root: Path,
    feature_name: str,
    config: dict[str, Any],
) -> tuple[list[str], list[str], list[str], list[str]]:
    """Mark tasks already filed complete, or already live on the bus, as done.

    Returns ``(filed_complete, already_live, retracted, problems)`` — four
    OUTCOMES, never one summary. A task skipped because its filing stands, a
    task skipped because an unresolved assignment for it is already out, and a
    task re-dispatched because its filing was retracted are different events,
    and an operator reading only a count cannot tell them apart.

    `already_live` is the second suppression signal (pmeets via deploy,
    20261008T091419). A FILED completion used to be the only thing that
    suppressed a re-dispatch, so in-flight work — dispatched, not yet
    complete, which is the normal state — went out again on every tasks.md
    commit: 52% of all dispatch traffic on this tenant, worst cases 7x.

    When core's reader is unavailable the consult cannot run at all. It then
    re-dispatches everything and SAYS SO: silently skipping the consult looks
    identical to a clean run with nothing filed, which is the precise failure
    this whole mechanism exists to end.
    """
    if _CORE_READER_ERROR is not None:
        return [], [], [], [f"filed-completion consult SKIPPED — {_CORE_READER_ERROR}"]

    filed = filed_complete_at(project_root, feature_name, config)
    live, live_problems = _live_assignment_task_ids(project_root, feature_name, config)
    filed_complete: list[str] = []
    already_live: list[str] = []
    retracted: list[str] = []
    for task in tasks:
        if task["done"]:
            continue
        tid = task_id_of(task.get("text", ""))
        if not tid:
            continue
        if tid not in filed and COMPLETED_ALL not in filed:
            # Nothing filed. Before dispatching, is an unresolved assignment
            # for this exact (owner, task) already out? Re-sending it adds a
            # triage slot and no information.
            owner = task.get("owner")
            if owner and tid in live.get(owner, ()):
                task["done"] = True
                task["already_live"] = True
                already_live.append(task["text"])
            continue
        if not is_effectively_complete(tid, filed, tasks_path):
            # Filed, but the filing predates this task's most recent un-tick.
            # Un-ticking is how a retraction is expressed, so the evidence is
            # stale and the task goes back out rather than being cited forever.
            retracted.append(task["text"])
            continue
        task["done"] = True
        task["filed_complete"] = True
        filed_complete.append(task["text"])
    return filed_complete, already_live, retracted, live_problems


# ---------------------------------------------------------------------------
# The delivery authorization envelope, carried into the assignment (dae 2.3)


def envelope_block(tasks_path: Path) -> tuple[str, list[str]]:
    """The envelope section for an assignment, plus any loud problems.

    A delivering agent must know its action classes WITHOUT reading specs repo
    state — that is the whole point of carrying it. So dispatch resolves the
    change's `authorizes:` here and writes the answer into the message.

    Honesty over brevity: every registry class is `runtime-honored: limited`
    until cli 2.2 records a measured value, and a limited class AUTHORIZES
    NOTHING (design D6). Printing a declared class without that marker would
    tell an agent it may proceed unprompted when the runtime will still stop
    it — the envelope must never promise autonomy the runtime refuses.

    Returns `("", [problem, ...])` on a malformed envelope: nothing is carried,
    which authorizes nothing, and the problem is surfaced rather than swallowed.
    """
    problems: list[str] = []
    cfg_path = tasks_path.parent / ".openspec.yaml"
    if not cfg_path.is_file():
        return "", problems
    try:
        import yaml

        raw = (yaml.safe_load(cfg_path.read_text(encoding="utf-8")) or {}).get("authorizes")
    except Exception as exc:  # noqa: BLE001 - unreadable config is a problem, not a crash
        return "", [f"could not read {cfg_path.name} for authorizes: {exc}"]
    if raw is None:
        return "", problems

    try:
        from otaman_core.delivery_envelope import (
            LIMITED,
            proceeds_without_prompt,
            runtime_honored,
            validate_envelope,
        )
    except Exception:
        return "", ["installed otaman-core has no delivery_envelope — envelope NOT carried"]

    try:
        env = validate_envelope(raw)
    except Exception as exc:  # noqa: BLE001 - EnvelopeError and anything malformed
        return "", [f"envelope refused, NOT carried (nothing is authorized): {exc}"]
    if not env:
        return "", problems

    lines = ["", "## Delivery authorization envelope", ""]
    lines.append(
        "Declared on this change and carried here so you do not have to read "
        "specs repo state. It expires when the change archives."
    )
    lines.append("")
    lines.append("| action class | scope | runtime-honored | proceeds unprompted |")
    lines.append("|---|---|---|---|")
    any_honored = False
    for cls in sorted(env):
        scope = env[cls]
        scope_txt = ", ".join(scope) if scope else "(every target)"
        marker = runtime_honored(cls) or "not in registry"
        # A scoped class answers differently per target, so ask about each one
        # rather than a representative: "proceeds" here means "for the scope as
        # declared", and a class that proceeds for none of its targets must not
        # read as if it proceeds.
        targets = scope if scope else [None]
        ok = any(proceeds_without_prompt(env, cls, target) for target in targets)
        any_honored = any_honored or ok
        lines.append(f"| `{cls}` | {scope_txt} | {marker} | {'yes' if ok else '**no**'} |")
    lines.append("")
    if not any_honored:
        lines.append(
            "**Nothing here proceeds unprompted.** Every class above is "
            f"`runtime-honored: {LIMITED}` — which authorizes nothing by declaration "
            "(design D6). The runtime still prompts, so these route to "
            "`decision-required` exactly like an undeclared action. Emit before you "
            "block."
        )
    lines.append(
        "Anything NOT listed above is outside every envelope: escalate via "
        "`decision-required` rather than freezing."
    )
    return "\n".join(lines) + "\n", problems


def create_bus_messages(
    project_root: Path,
    tasks: list[dict[str, Any]],
    feature_name: str,
    config: dict[str, Any],
    envelope_section: str = "",
    *,
    gate_waived: str | None = None,
) -> list[str]:
    """Create bus messages for each agent with their assigned tasks.

    spec-gate-hardening 1.3(c): when the dispatching `otaman assign` ran
    under an active gate waiver, it sets OTAMAN_GATE_WAIVED=<violation-slug>
    before calling into this module (in-process, per the agreed seam —
    map_tasks is the actual frontmatter emitter for dispatch assignments,
    cli's own code never writes these files directly). Every assignment
    created in that call carries `x-gate-waived: <slug>` so recipients can
    see the dispatch proceeded despite an unresolved gate violation. The
    commit hook has no such caller: `main` passes *gate_waived* itself.
    Absent or malformed env value (doesn't match the slug shape otaman-core's
    validate_message enforces) is silently treated as no active waiver —
    the normal case.
    """
    bus_rel = config.get("communication", {}).get("bus_path", ".agents/bus")
    active_dir = project_root / bus_rel / "active"
    active_dir.mkdir(parents=True, exist_ok=True)
    (active_dir / "acks").mkdir(exist_ok=True)

    gate_waived = gate_waived or os.environ.get("OTAMAN_GATE_WAIVED", "").strip()
    if gate_waived and not _GATE_WAIVED_SLUG.match(gate_waived):
        gate_waived = ""
    gate_waived_line = f"x-gate-waived: {gate_waived}\n" if gate_waived else ""

    # Group tasks by owner
    by_owner: dict[str, list[dict[str, Any]]] = defaultdict(list)
    unassigned: list[dict[str, Any]] = []
    for task in tasks:
        if task.get("owner"):
            by_owner[task["owner"]].append(task)
        else:
            unassigned.append(task)

    created: list[str] = []
    orchestrator_id = "otaman"
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    now_ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%S")

    for i, (owner, owner_tasks) in enumerate(sorted(by_owner.items())):
        pending_tasks = [t for t in owner_tasks if not t["done"]]
        if not pending_tasks:
            continue

        # The SAME derivation the live-assignment reader globs with. Hand-
        # rolling it here is what let the two drift: this line said
        # `.lower().replace(" ", "-")[:30]` while the reader matched the full
        # untruncated name.
        slug = dispatch_slug(feature_name)
        # Index suffix de-duplicates within THIS run when several agents are
        # assigned in the same second. It is in-process only: it cannot see a
        # second dispatcher, let alone a second workspace, which is exactly the
        # collision class JTBD-149 raises. Left as-is deliberately — widening
        # it is an identity decision (cofounder 20261001T210702: reserve the
        # field, defer the routing), not a local patch.
        ts = f"{now_ts}{i:02d}" if i > 0 else now_ts

        # Minted through core's single home, NOT hand-built. This was the last
        # writer bypassing `otaman_core.bus_stem.build_stem` — nine cli sites
        # and core already go through it. A uniqueness scheme added there would
        # silently have skipped dispatch assignments, so the single-home fix
        # would ship while the one writer that ignored it kept minting
        # colliding ids. Output is byte-identical to the previous hand-built
        # string, so this changes no filename anyone has already acked.
        stem = build_stem(
            timestamp=ts, sender=orchestrator_id, recipient=owner, slug=f"tasks-{slug}"
        )
        msg_id = f"{ts}-tasks-{slug}"
        filename = f"{stem}.md"

        task_lines = []
        for t in pending_tasks:
            repo_tag = f" ({t['repo']})" if t.get("repo") else ""
            task_lines.append(f"- [ ] {t['text']}{repo_tag}")

        content = f"""---
id: {msg_id}
from: {orchestrator_id}
to: {owner}
priority: normal
type: task-assignment
timestamp: {now_iso}
status: pending
{gate_waived_line}---

## Subject: Tasks assigned from "{feature_name}"

The following tasks from the feature "{feature_name}" are assigned to you:

{chr(10).join(task_lines)}

Please implement these in your owned repos and send a completion message when done.
{envelope_section}"""
        msg_path = active_dir / filename
        msg_path.write_text(content, encoding="utf-8")
        created.append(msg_path.relative_to(project_root).as_posix())

    return created


#: Prefix of the line emitted when a DECLARED gate could not be evaluated.
#: Exported so callers test the fact rather than re-deriving a substring.
GATE_NOT_EVALUATED = "[map-tasks] GATE NOT EVALUATED"


def _violation_slug(violation: str) -> str:
    """The ``x-gate-waived`` value for *violation*: its phrase before any
    parenthetical, the same slug ``otaman assign`` stamps."""
    slug = slugify(violation.split("(", 1)[0], max_len=64, fallback="gate-waived")
    return slug if _GATE_WAIVED_SLUG.match(slug) else "gate-waived"


def _record_waivers(
    project_root: Path, tasks_path: Path, change: str, violations: list[str]
) -> None:
    """One line per waived violation in ``.agents/audit/gate-waivers.jsonl``.

    cli owns the trail's writer and is used when it can be imported. The hook
    may run under an interpreter without it, so the same line is written here
    rather than leaving the waiver unrecorded.
    """
    from otaman_core.identity import resolve_agent_identity

    actor = resolve_agent_identity(tasks_path.parent, project_root=project_root)
    entry = {
        "change": change,
        "action": "dispatch",
        "actor": actor or "unknown-agent",
        "at": datetime.now(timezone.utc).isoformat(),
    }
    try:
        from otaman_cli.gate_audit import append_waivers
    except ImportError:
        path = project_root / ".agents" / "audit" / "gate-waivers.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with path.open("a", encoding="utf-8") as f:
            for violation in violations:
                f.write(json.dumps({**entry, "violation": violation}, sort_keys=True) + "\n")
        return
    append_waivers(project_root, violations=violations, **entry)


def check_dispatch_allowed(
    tasks_path: Path,
    config: dict[str, Any],
    waived: list[str] | None = None,
    *,
    program_root: Path | None = None,
) -> tuple[bool, list[str]]:
    """Consult the dispatch gate for the change owning *tasks_path*.

    Returns ``(may_dispatch, messages)``. When the dispatch proceeds despite a
    violation, the violations are also appended to *waived*.

    spec-lifecycle-enforcement D5: dispatch requires stage >= ``spec-approved``;
    absent it, the configured enforcement MODE decides. This path never
    consulted the gate at all, so an authored change fanned out
    task-assignments the moment its folder was touched — spec-agent caught
    exactly that (20260922T194019) when PR #470 dispatched two authored
    changes.

    Worth being precise about cause: the gate was always missing here, but the
    path was DEAD until the root-resolution fix (#57) made hook-driven
    dispatch work. Fixing the dispatcher is what turned a latent ungated path
    into a live one.

    Honouring the mode rather than hard-refusing is deliberate. Under
    ``warn`` the dispatch proceeds and says so; hard-refusing would override a
    policy someone chose. Making refusal unconditional is a POLICY change
    (``enforcement: block``), not a conformance fix.

    Degrades to allow-with-no-message ONLY when the gate genuinely does not
    apply: core lacks the module (laggard bundle), or the change carries no
    ``.openspec.yaml``. A dispatcher must not be disarmed by either, and the
    read surfaces refuse loudly instead.

    A gate that is DECLARED but could not be evaluated is a third case, and
    conflating it with the two above cost real dispatches. On 2026-09-30 an
    unquoted colon in ``requested_by`` made ``.openspec.yaml`` unparseable;
    ``yaml.safe_load`` raised, one bare ``except`` swallowed it, and five
    agents received task-assignments for a change at stage ``authored`` with
    nothing printed.

    An unverifiable stage is treated as a VIOLATING one, honouring the mode:
    refused under ``block``, warned-and-proceeded under ``warn``. spec-agent
    named the asymmetry that settles the direction (20260930T084339) — the
    gate refused a READABLE ``authored`` stage while waving through an
    UNREADABLE one, which makes malforming the file a way past the gate. This
    is not the policy change I first took it for: under ``block`` a known-bad
    stage is already refused, so refusing an unknowable one changes no
    decision anybody configured. It only stops an unperformed check rendering
    as a passed one (no-silent-success clause 2).

    "No gate file" still means no gate is declared, and stays silent.
    """
    try:
        import yaml as _yaml  # noqa: F401 - kept for the laggard-bundle fallback below
        from otaman_core.spec_lifecycle import resolve_spec_policy
    except Exception:
        return True, []

    meta = tasks_path.parent / ".openspec.yaml"
    if not meta.is_file():
        return True, []

    try:
        program = config.get("spec_policy") if isinstance(config, dict) else None
        policy = resolve_spec_policy(program_block=program)
    except Exception:  # noqa: BLE001 - policy unreadable: cannot verify anything
        return False, [
            f"{GATE_NOT_EVALUATED} for {tasks_path.parent.name!r}: "
            "the enforcement policy itself could not be resolved.",
            "[map-tasks]   DISPATCH REFUSED: nothing about the stage can be verified.",
        ]

    # Single-home the read+gate in core (core #90). Its entry is the only place
    # that can tell an ABSENT .openspec.yaml from an UNPARSEABLE one — both
    # arrive as {} through the parsed-mapping form — and it hard-refuses the
    # unparseable case in EVERY mode.
    #
    # Mode-independence is the part I got wrong first time. I conditioned the
    # refusal on `block`, reasoning that refusing under `warn` would override a
    # policy someone chose. core-agent's correction (20260930T161820) settles
    # it: `warn` is the L1 DEFAULT, so a warn-mode consult that only fails
    # closed under block still waves an unreadable file through in the common
    # configuration — which is the sghc incident intact. And `warn` means
    # "tell me about a bad stage but proceed", not "proceed when the stage
    # cannot be read at all"; an inability to verify is not a policy violation
    # that a mode may downgrade (nss clause 2).
    try:
        from otaman_core.spec_lifecycle import check_dispatch_gate_at
    except ImportError:
        check_dispatch_gate_at = None  # type: ignore[assignment]

    unreadable = False
    stage = "<unset>"
    if check_dispatch_gate_at is not None:
        # The outcome link is core's to decide, from the program
        # (outcome-id-key-and-enforcement 3.2). An older core takes no program.
        program_of: dict[str, Any] = {}
        if (
            program_root is not None
            and "program_root" in inspect.signature(check_dispatch_gate_at).parameters
        ):
            program_of["program_root"] = program_root
        decision = check_dispatch_gate_at(meta, policy, **program_of)
        try:
            from otaman_core.spec_lifecycle import openspec_is_unreadable, read_openspec

            unreadable = openspec_is_unreadable(meta)
            stage = (
                "<unreadable>" if unreadable else (read_openspec(meta).get("stage") or "<unset>")
            )
        except Exception:  # noqa: BLE001 - reporting detail only; the verdict stands
            stage = "<unknown>"
    else:
        # Laggard bundle: core predates #90. Reproduce its semantics locally
        # rather than degrading to the swallow this whole change removed.
        from otaman_core.spec_lifecycle import check_dispatch_gate

        try:
            change = _yaml.safe_load(meta.read_text(encoding="utf-8")) or {}
        except Exception as exc:  # noqa: BLE001 - unparseable: refuse, every mode
            return False, [
                f"{GATE_NOT_EVALUATED} for {tasks_path.parent.name!r}: {type(exc).__name__}: {exc}",
                "[map-tasks]   DISPATCH REFUSED: .openspec.yaml is present but could "
                "not be read, so the stage cannot be verified.",
                "[map-tasks]   Fix the file, or check the stage with "
                f"`otaman spec gate {tasks_path.parent.name} --at dispatch`.",
            ]
        decision = check_dispatch_gate(change, policy)
        stage = change.get("stage") or "<unset>"

    violations = list(getattr(decision, "violations", ()) or ())
    # What the gate reports without refusing: an outcome not ready, a register
    # not checked. A waiver's own notices repeat the violations listed below.
    notes = [
        f"[map-tasks] NOTE: change {tasks_path.parent.name!r}: {note}"
        for note in getattr(decision, "notices", ()) or ()
        if not any(note.endswith(v) for v in violations)
    ]
    if not violations:
        return True, notes

    # Loud either way: a gate that fires silently is the defect it exists to
    # prevent (no-silent-success clause 1 — say what was refused and why).
    verb = "DISPATCH REFUSED" if not decision.allowed else "DISPATCH WARNING"
    lines = [
        f"[map-tasks] {verb}: change {tasks_path.parent.name!r} is stage={stage}",
        *(f"[map-tasks]   - {v}" for v in violations),
    ]
    if unreadable:
        # An unverifiable stage is its own event, not just another violation:
        # say it could not be CHECKED, and name the command that answers it.
        lines.insert(
            0,
            f"{GATE_NOT_EVALUATED} for {tasks_path.parent.name!r}: "
            ".openspec.yaml is present but does not parse.",
        )
        lines.append(
            "[map-tasks]   Fix the file, or check the stage with "
            f"`otaman spec gate {tasks_path.parent.name} --at dispatch`."
        )
    lines += notes
    if decision.allowed and waived is not None:
        waived.extend(violations)
    if decision.allowed:
        lines.append(
            "[map-tasks]   dispatching anyway: spec_policy enforcement is "
            f"{getattr(decision, 'mode', 'warn')!r}. Set enforcement: block to refuse."
        )
    else:
        lines.append("[map-tasks]   no task-assignments were written.")
    return decision.allowed, lines


def main() -> int:
    if len(sys.argv) < 2:
        print("Usage: map-tasks.py <path-to-tasks.md or openspec-feature-dir>", file=sys.stderr)
        return 2

    target = Path(sys.argv[1]).resolve()

    # Determine tasks.md path
    if target.is_dir():
        tasks_path = target / "tasks.md"
        feature_name = target.name
    else:
        tasks_path = target
        feature_name = target.parent.name

    if not tasks_path.exists():
        print(f"ERROR: Tasks file not found: {tasks_path}", file=sys.stderr)
        return 2

    # An archived change is finished work. The commit that archives it adds this
    # file at a new path, which is not a new change. Decided before the gate, so
    # no waiver is recorded for a dispatch that never happens, and in every mode.
    archive = tasks_path.parent.parent
    if archive.name == "archive" and archive.parent.name == "changes":
        print(f"0 dispatched: change {feature_name!r} is archived", file=sys.stderr)
        print(
            json.dumps(
                {
                    "feature": feature_name,
                    "outcome": "archived",
                    "total_tasks": 0,
                    "dispatched": 0,
                    "bus_messages_created": [],
                },
                indent=2,
            )
        )
        return 0

    # Find project root
    project_root = find_project_root(tasks_path)
    if not project_root:
        # no-silent-success 1.2: "not found" and "found nothing to do" are
        # DISTINCT outcomes, with distinct exit codes. This also named the
        # wrong file — the resolver looks for the otaman root (platform.yaml
        # via the repo's .otaman marker), not ownership.json, and that
        # misdirection cost real debugging time on haulops.
        print(
            f"ERROR: no otaman root found from {tasks_path} — "
            "the repo needs an .otaman marker pointing at the otaman folder "
            "(the one holding platform.yaml). Nothing was dispatched.",
            file=sys.stderr,
        )
        return 3

    # The marker resolves the folder whether or not the config is still in it.
    # Without platform.yaml the dispatch gate's policy, the bus path and the
    # specs repo are all unknown, so nothing is dispatched (no-silent-success).
    problem = _platform_yaml_problem(project_root)
    if problem:
        print(f"ERROR: {problem}. Nothing was dispatched.", file=sys.stderr)
        return 3

    # Load data
    ownership = load_ownership(project_root)
    config = load_platform_config(project_root)

    # Dispatch gate (spec-lifecycle-enforcement D5) — BEFORE any bus write.
    waived: list[str] = []
    may_dispatch, gate_lines = check_dispatch_allowed(
        tasks_path, config, waived, program_root=project_root
    )
    for line in gate_lines:
        print(line, file=sys.stderr)
    if not may_dispatch:
        return 1
    # A dispatch that proceeded WITHOUT a stage check must be recoverable from
    # the report, not only from whoever was watching stderr at the time.
    gate_unevaluated = [ln for ln in gate_lines if ln.startswith(GATE_NOT_EVALUATED)]

    # Parse and map tasks
    tasks = parse_tasks_md(tasks_path)
    if not tasks:
        # Legitimate zero work — STATED, not disguised, and not an error:
        # a tasks.md with no checklist items is a valid thing to commit.
        print(f"0 dispatched: no checklist tasks in {tasks_path.name}", file=sys.stderr)
        print(
            json.dumps(
                {
                    "feature": feature_name,
                    "outcome": "no-tasks-in-file",
                    "total_tasks": 0,
                    "dispatched": 0,
                    "bus_messages_created": [],
                },
                indent=2,
            )
        )
        return 0

    # 2.4 needs to know which repo is the specs repo, so a group header naming
    # it never dispatches to a code-repo agent. Derived from config rather than
    # hardcoded: the specs repo is `specs.path`'s basename.
    _specs_path = (config.get("specs") or {}).get("path") or ""
    specs_repo = Path(_specs_path).name or None
    tasks = map_tasks_to_owners(tasks, ownership, specs_repo=specs_repo)

    # The FILE's tick state, captured before the consult mutates it.
    #
    # `_consult_filed` sets `task["done"] = True` for anything it suppresses
    # (map_tasks.py:629 and :639) — deliberately, so the dispatch loop skips
    # it. But that makes `t["done"]` mean two different things either side of
    # this call: "ticked in tasks.md" before, "ticked OR suppressed" after. Any
    # later reader of `done` that means the former gets the latter.
    pending_in_file = [t for t in tasks if not t["done"]]
    filed_complete, already_live, retracted, consult_problems = _consult_filed(
        tasks, tasks_path, project_root, feature_name, config
    )

    # A task ANNOTATED for a repo that did not resolve to an owner is a DROP,
    # not an absence: someone asked for it and nobody got it. An unannotated
    # line is legitimately nobody's and is not counted here. This is exactly
    # the haulops silence — @otaman-haulops-firmware resolved to nothing and
    # was skipped without a word.
    #
    # READ FROM THE RESOLVER, not re-derived. This list used to be built by
    # re-searching `t["text"]` for an annotation — and the parser had already
    # STRIPPED the annotation out of that field, so the search could only ever
    # match an annotation the parser had failed to parse. Measured on the exact
    # fixture the comment above describes: `@otaman-haulops-firmware` resolved
    # to nobody and was reported as zero drops. The fix for the haulops silence
    # had never once fired for the haulops case. `drop_reason` is recorded at
    # resolution time by whoever decided it, which is the only place that knows.
    dropped = [t_["text"] for t_ in tasks if t_.get("drop_reason")]
    drop_reasons = [f"{t_['text']} — {t_['drop_reason']}" for t_ in tasks if t_.get("drop_reason")]

    # Create bus messages
    envelope_section, envelope_problems = envelope_block(tasks_path)
    # `otaman assign` and `notify-change` run the gate themselves, record the
    # waiver and pass its slug in OTAMAN_GATE_WAIVED. The commit hook does
    # neither, so both happen here.
    waiver_slug = None
    if waived and not os.environ.get("OTAMAN_GATE_WAIVED", "").strip():
        waiver_slug = _violation_slug(waived[0])
    created = create_bus_messages(
        project_root, tasks, feature_name, config, envelope_section, gate_waived=waiver_slug
    )
    if waiver_slug and created:
        try:
            _record_waivers(project_root, tasks_path, feature_name, waived)
        except Exception as exc:  # noqa: BLE001 - assignments are out; say what is missing
            print(
                f"[map-tasks] WARNING: {len(created)} assignment(s) sent under a gate waiver "
                f"that was NOT recorded in .agents/audit/gate-waivers.jsonl "
                f"({type(exc).__name__}: {exc})",
                file=sys.stderr,
            )

    # Build report
    report = {
        "feature": feature_name,
        "total_tasks": len(tasks),
        "assigned": sum(1 for t in tasks if t.get("owner")),
        "unassigned": sum(1 for t in tasks if not t.get("owner")),
        "done": sum(1 for t in tasks if t["done"]),
        "pending": sum(1 for t in tasks if not t["done"]),
        "by_owner": {},
        "unassigned_tasks": [t["text"] for t in tasks if not t.get("owner")],
        "bus_messages_created": created,
        # 2.5: counts separated by HOW a task was routed. "N assigned" cannot
        # distinguish a task that named its destination from one inferred off a
        # section header, and those carry very different confidence.
        "routed_annotated": sum(1 for t in tasks if t.get("routed_by") == ROUTED_BY_ANNOTATION),
        "routed_header": sum(1 for t in tasks if t.get("routed_by") == ROUTED_BY_HEADER),
        "unrouted": sum(1 for t in tasks if not t.get("routed_by")),
    }

    by_owner: dict[str, list[str]] = defaultdict(list)
    for t in tasks:
        if t.get("owner"):
            by_owner[t["owner"]].append(t["text"])
    report["by_owner"] = dict(by_owner)
    report["dispatched"] = len(created)
    report["dropped"] = len(dropped)
    report["dropped_tasks"] = dropped
    report["drop_reasons"] = drop_reasons
    report["filed_complete"] = len(filed_complete)
    report["already_live"] = len(already_live)
    report["already_live_tasks"] = already_live
    report["filed_complete_tasks"] = filed_complete
    report["retracted"] = len(retracted)
    report["retracted_tasks"] = retracted
    report["envelope_carried"] = bool(envelope_section)
    report["envelope_problems"] = envelope_problems
    report["consult_problems"] = consult_problems
    report["gate_evaluated"] = not gate_unevaluated
    report["gate_problems"] = gate_unevaluated

    # Counts on every run, on stderr so they are visible even when stdout is
    # consumed as JSON. A verb that did work says what it did.
    print(
        f"[{feature_name}] {len(created)} dispatched to {len(report['by_owner'])} agent(s); "
        f"{report['routed_annotated']} annotated, {report['routed_header']} header-routed, "
        f"{report['unrouted']} unrouted, {report['dropped']} dropped, "
        f"{len(filed_complete)} filed-complete, skipped, "
        f"{len(already_live)} already live, skipped, "
        f"{len(retracted)} re-dispatched after retraction",
        file=sys.stderr,
    )
    # Named, not just counted: "3 skipped" leaves the reader unable to tell a
    # correct skip from a bug in the bus consult.
    for text in filed_complete:
        print(f"  filed-complete, not re-dispatched: {text[:90]}", file=sys.stderr)
    for text in already_live:
        print(
            f"  unresolved assignment already out, not re-dispatched: {text[:90]}",
            file=sys.stderr,
        )
    for text in retracted:
        print(f"  retracted since filing, re-dispatched: {text[:90]}", file=sys.stderr)
    # A refused envelope must never be silent: the assignment then carries no
    # authorization at all, and the delivering agent needs to know that is why.
    for problem in envelope_problems:
        print(f"  envelope: {problem}", file=sys.stderr)
    # A consult that could not run is NOT a run that found nothing filed. Both
    # dispatch every task; only one of them is correct, so the line has to say
    # which happened.
    for problem in consult_problems:
        print(f"  WARNING: {problem}", file=sys.stderr)
        print(
            "  Every task was re-dispatched without checking the bus — "
            "already-filed work may be assigned again.",
            file=sys.stderr,
        )

    if dropped:
        # A drop is an error, not a silent omission (delta, scenario 1).
        report["outcome"] = "drops"
        print(
            f"ERROR: {len(dropped)} task(s) carry an @otaman-<repo> annotation that "
            "resolved to no owner — they were NOT dispatched:",
            file=sys.stderr,
        )
        for line in drop_reasons:
            print(f"  - {line}", file=sys.stderr)
        print(
            "Check that each annotated repo appears in platform.yaml repos[] with an owner.",
            file=sys.stderr,
        )
        print(json.dumps(report, indent=2))
        return 5

    if not created:
        # 2.5, obligation 2: say WHY nothing was dispatched. The old line
        # claimed "none of the N task(s) are annotated for a known repo" for
        # every zero, which is false whenever the tasks WERE annotated and
        # resolved — and spec-agent observed exactly that co-occurring with
        # "N task(s) assigned" in one run (D7, corrected in specs #580). A
        # change whose tasks are all complete yields assigned>0 and created==0,
        # so the two lines contradicted each other and the second one lied.
        #
        # These are DIFFERENT EVENTS with different fixes and must not share a
        # sentence: nothing left to do, versus work nobody owns.
        # READ THE FILE, NOT THE MUTATION. This line said
        # `[t for t in tasks if not t["done"]]`, which runs AFTER the consult
        # has set done=True on everything it suppressed — so a change whose
        # only unticked tasks were already live reported "all N task(s) are
        # already complete" while the same run, two lines earlier, named those
        # exact tasks as live and unresolved.
        #
        # Reproduced from spec-agent's E2E (20261223T130318): 17 ticked, 2
        # unticked-and-already-live, and the run printed both
        # "2 already live, skipped" and "all 19 task(s) are already complete".
        # They filed the observation WITHOUT claiming a cause, noting the guard
        # looked correct — it was; the input had changed under it.
        #
        # This is the D7 class recurring in the branch written to end it, which
        # is the part worth keeping in mind: the first fix made the SENTENCE
        # honest and left the VALUE it was computed from ambiguous.
        pending = pending_in_file
        skipped = len(filed_complete) + len(already_live)
        if not pending:
            cause = f"all {len(tasks)} task(s) are already complete"
            report["outcome"] = "all-complete"
        elif skipped and skipped >= len(pending):
            cause = (
                f"all {len(pending)} pending task(s) were skipped as already filed "
                f"or already live on the bus"
            )
            report["outcome"] = "all-skipped"
        elif report["unrouted"]:
            cause = (
                f"{report['unrouted']} of {len(tasks)} task(s) resolved to no owner "
                "— no annotation, and no group header naming one"
            )
            report["outcome"] = "nothing-to-dispatch"
        else:
            cause = "no bus message was produced for any resolved task"
            report["outcome"] = "nothing-to-dispatch"
        print(f"[{feature_name}] 0 dispatched: {cause}", file=sys.stderr)
        print(json.dumps(report, indent=2))
        return 0

    report["outcome"] = "dispatched"
    print(json.dumps(report, indent=2))
    return 0


if __name__ == "__main__":
    sys.exit(main())
