#!/usr/bin/env python3
"""Generate .agents/ infrastructure from platform.yaml.

Usage:
    python generate-agent-config.py <path-to-platform.yaml>

Creates:
    .agents/
    ├── bus/
    ├── reviews/pending/
    ├── reviews/done/
    ├── blocked/
    ├── queue/
    ├── ownership.json
    └── agents.yaml

`proposals/` and `decisions/` are deliberately absent — retired by
shared-agent-memory D2 as advertised-but-unwritten surfaces.

Also writes per-repo orchestration rules to a gitignored CLAUDE.local.md
(never the committed CLAUDE.md; Claude Code auto-loads it after CLAUDE.md).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import sys
from collections.abc import Mapping
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from otaman_plugin import __version__, spec_gate_git_config

try:
    import yaml
except ImportError:
    print("ERROR: PyYAML is required. Install with: pip install pyyaml", file=sys.stderr)
    sys.exit(2)


def _find_plugin_script(rel_path: str) -> Path | None:
    """Locate a helper script that ships with otaman-plugin.

    Hook + MCP-server shell scripts live at the plugin-tree top level in
    source (`<plugin>/scripts/`, `<plugin>/servers/`). For wheel installs,
    pyproject.toml force-includes them at the package-internal location
    (`<package>/scripts/`, `<package>/servers/`) so they survive `pip install`.

    This helper tries the package-internal path first (matches wheel/pipx
    installs) and falls back to walking two levels up from this module
    (matches the editable / dev-tree install where scripts are at the
    plugin root).

    Args:
        rel_path: path relative to the plugin root, e.g. "scripts/post-commit-hook.sh"
                  or "servers/run-server.sh"

    Returns:
        Path to the script, or None if neither location has it.
    """
    here = Path(__file__).resolve().parent
    # Wheel/pipx install: scripts copied into the package via force-include
    pkg_path = here / rel_path
    if pkg_path.is_file():
        return pkg_path
    # Editable / dev-tree install: scripts at the plugin root
    # (src/otaman_plugin/<this>.py → ../../<rel_path>)
    dev_path = here.parent.parent / rel_path
    if dev_path.is_file():
        return dev_path
    return None


def _inert_hook_error(hook_source: Path) -> tuple[str | None, str | None]:
    """``(error, warning)`` for a hook about to be installed.

    no-silent-success: verify the hook RUNS, not that the file exists. haulops
    had three hooks installed, readable and executable, and totally inert — the
    wheel shipped the entry points without ``_resolve.sh``, which every one of
    them sources. A hook that cannot work must not be reported as installed.

    A probe that could not be performed (no bash) is a warning, not an error:
    "did not check" is its own state.
    """
    from otaman_plugin.hook_liveness import probe_hook_liveness

    liveness = probe_hook_liveness(hook_source)
    if not liveness.performed:
        return None, f"WARNING: hook liveness NOT CHECKED — {liveness.reason}"
    if not liveness.ok:
        return f"ERROR: {liveness.reason}", None
    return None, None


def _dead_hook_error(hook_target: Path, repo_name: str) -> str | None:
    """ERROR when the hook file otaman would add to cannot start at all.

    The file is left as it is: its first line is the user's.
    """
    from otaman_plugin.hook_liveness import dead_interpreter

    why = dead_interpreter(hook_target)
    if why is None:
        return None
    return (
        f"ERROR: {repo_name}/.git/hooks/{hook_target.name}: {why}. "
        "Nothing was added to it; fix its first line and re-run."
    )


def _backup_existing(path: Path) -> Path | None:
    """Snapshot an existing file to <path>.bak before overwrite. Returns the
    .bak path if a backup was made, else None.

    Pattern: only one .bak per file (latest pre-overwrite snapshot wins).
    Cheap insurance for .mcp.json / settings.local.json merge logic + the
    malformed-JSON silent-recovery path in the readers above this.
    """
    if not path.exists() or not path.is_file():
        return None
    bak = path.with_suffix(path.suffix + ".bak")
    shutil.copy2(path, bak)
    return bak


def _phase(label: str, count: int | None = None) -> None:
    """Print a phase header. 2B.2-C: temporal feedback during long inits."""
    if count is not None:
        print(f"\n[*] {label} ({count} repos)...")
    else:
        print(f"\n[*] {label}...")


def load_config(path: Path) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f)


def create_directories(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Create .agents/ directory structure. Returns list of created dirs."""
    bus_path = config.get("communication", {}).get("bus_path", ".agents/bus")
    dirs = [
        project_root / ".agents",
        project_root / bus_path,
        project_root / bus_path / "active",
        project_root / bus_path / "active" / "acks",
        project_root / bus_path / "archive",
        # `.agents/proposals/` and `.agents/decisions/` are NOT created:
        # shared-agent-memory D2 retires them. Both were advertised surfaces
        # with no writer anywhere and held 0 files after months of operation.
        # A ruling is durable knowledge — a `type: decision` knowledge entry
        # anchored to its approval stem — and proposals already live on the bus
        # plus the SLE ledger, so neither needed a writer so much as deleting.
        # Creating them again would re-commit the exact defect this change
        # fixes: per no-silent-success, a surface that exists implies a process
        # that does not.
        project_root / ".agents" / "reviews" / "pending",
        project_root / ".agents" / "reviews" / "done",
        project_root / ".agents" / "blocked",
        project_root / ".agents" / "queue",
    ]
    created = []
    for d in dirs:
        if not d.exists():
            d.mkdir(parents=True, exist_ok=True)
            created.append(str(d.relative_to(project_root)))
    return created


#: platform.yaml top-level keys that define the fleet's STRUCTURE. Changing
#: one re-points who owns what, who hears what, or which repos exist — so the
#: owner merges it but the human authorizes it (otaman-meta-ownership). Every
#: other key follows the normal owner flow.
#:
#: Enumerated in ONE place and rendered into the generated instructions from
#: here, so the hook that enforces the list and the text that teaches it
#: cannot drift. A guard enforcing a list the instructions do not name is a
#: rule agents discover by tripping it.
STRUCTURAL_PLATFORM_KEYS: tuple[str, ...] = (
    "repos",
    "ownership",
    "bus",
    "communication",
    "program",
)

#: The otaman folder is the fleet's coordination home, not an entry in
#: `repos:` — it is the root those paths are relative to. Its owner is read
#: from a top-level `ownership:` mapping rather than derived, because guessing
#: an owner for the most central repo is the kind of default nobody audits.
OTAMAN_FOLDER_KEY = "otaman-folder"


def structural_keys_changed(
    before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
) -> tuple[str, ...]:
    """Structural keys whose value differs between two parsed platform.yaml docs.

    THE SINGLE HOME for that comparison (otaman-meta-merge-gate 1.1). Two
    callers need it and must never disagree:

      - the PreToolUse commit guard (`scripts/check-ownership.sh`), which
        compares the staged file against HEAD on the agent's machine;
      - the server-side meta-gate workflow, which re-checks the same thing on
        a PR where no client hook ran at all.

    The guard is a speed bump an agent could in principle route around — a PR
    merge never reaches it, which is the hole omg exists to close. The server
    check is the backstop. A backstop that computes "structural" differently
    from the thing it backs up is worse than none: it would pass changes the
    hook refuses, or refuse changes the hook allows, and either way the two
    answers would be defended by different code.

    Returns keys in STRUCTURAL_PLATFORM_KEYS order so output is stable and
    diffable. An unparseable side yields () — "I could not compare" is the
    CALLER's to render, because the hook fails open (a speed bump that blocks
    on unreadable YAML blocks the commit that fixes it) while the gate must
    fail closed (a server check that passes what it could not read certifies
    nothing). Same comparison, opposite defaults, one implementation.
    """
    if before is None or after is None:
        return ()
    return tuple(k for k in STRUCTURAL_PLATFORM_KEYS if before.get(k) != after.get(k))


def generate_ownership_json(project_root: Path, config: dict[str, Any]) -> Path:
    """Generate .agents/ownership.json from config."""
    ownership = {
        "project": config["project"],
        "generated_at": datetime.now(timezone.utc).isoformat(),
        "repos": [],
    }
    for repo in config["repos"]:
        entry = {
            "name": repo["name"],
            "path": repo["path"],
            "owner": repo["owner"],
        }
        if repo.get("disabled", False):
            entry["disabled"] = True
        ownership["repos"].append(entry)

    # The otaman folder itself. Absent from `repos:` by construction — it is
    # the root, not a sibling — which is exactly why it had no declared owner
    # and why a prepared commit for it waited a day with nobody authorized to
    # land it (sam 1.5 step 2, plugin 20261001T200217).
    meta_owner = (config.get("ownership") or {}).get(OTAMAN_FOLDER_KEY)
    if meta_owner:
        ownership["otaman_folder"] = {
            "path": ".",
            "owner": str(meta_owner),
            "authority": "merge",
            "structural_keys": list(STRUCTURAL_PLATFORM_KEYS),
        }

    out_path = project_root / ".agents" / "ownership.json"
    with open(out_path, "w", encoding="utf-8") as f:
        json.dump(ownership, f, indent=2)
    return out_path


def generate_agents_yaml(project_root: Path, config: dict[str, Any]) -> Path:
    """Generate .agents/agents.yaml — registry of all agents."""
    # Collect unique agents from repos
    agents_map: dict[str, dict[str, Any]] = {}
    for repo in config["repos"]:
        owner = repo["owner"]
        if owner not in agents_map:
            agents_map[owner] = {
                "name": owner,
                "role": "developer",
                "owns": [],
            }
        agents_map[owner]["owns"].append(repo["name"])

    # Add observer agents
    for obs in config.get("observers", []):
        role = obs["role"]
        if role not in agents_map:
            agents_map[role] = {
                "name": role,
                "role": "observer",
                "owns": [],
                "triggers": obs.get("triggers", []),
            }

    agents_data = {
        "project": config["project"],
        "agents": list(agents_map.values()),
    }

    out_path = project_root / ".agents" / "agents.yaml"
    with open(out_path, "w", encoding="utf-8") as f:
        yaml.dump(agents_data, f, default_flow_style=False, sort_keys=False)
    return out_path


def generate_queue_files(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Generate starter queue files for each agent. Idempotent — won't overwrite existing."""
    created: list[str] = []
    queue_dir = project_root / ".agents" / "queue"
    queue_dir.mkdir(parents=True, exist_ok=True)

    agents = set()
    for repo in config.get("repos", []):
        agents.add(repo["owner"])

    for agent in sorted(agents):
        queue_file = queue_dir / f"{agent}.md"
        if queue_file.exists():
            continue  # Don't overwrite existing queue
        queue_file.write_text(
            f"# Task Queue — {agent}\n\n"
            f"## Active\n\n"
            f"_(no active task)_\n\n"
            f"## Queued\n\n"
            f"_(empty)_\n\n"
            f"## Blocked\n\n"
            f"_(none)_\n\n"
            f"## Completed (recent)\n\n"
            f"_(none)_\n",
            encoding="utf-8",
        )
        created.append(f".agents/queue/{agent}.md")

    return created


# Matches an otaman/maestro-managed block plus surrounding blank lines (legacy: maestro markers),
# so stripping it doesn't leave a run of empty lines behind.
_MANAGED_BLOCK_RE = re.compile(
    r"\n*<!-- (?:otaman|maestro):begin -->.*?<!-- (?:otaman|maestro):end -->\n*",  # legacy: maestro markers
    re.DOTALL,
)


def generate_repo_claude_md(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Write each repo's private orchestration rules to a gitignored CLAUDE.local.md.

    Mechanism change (external-audit remediation, spec-agent 20260818T143518;
    Roman-caught ordering trap): the private orchestration block is NEVER
    written into the committed ``CLAUDE.md`` any more. It goes to
    ``CLAUDE.local.md`` — a gitignored, per-project file Claude Code
    auto-loads *after* ``CLAUDE.md`` (verified: memory.md; loads without an
    ``@import`` line). Chosen over the proposed ``@import`` of a gitignored
    file because Claude Code's behavior for a *missing* ``@import`` target is
    unspecified (external-contributor risk), whereas a missing
    ``CLAUDE.local.md`` degrades gracefully by construction — it is simply
    absent and the public ``CLAUDE.md`` still loads. This permanently kills
    the inline-injection pull-conflict / rule-leak class.

    UPSTREAM-DEPENDENCY WATCH (spec-agent 20260818T150407): CLAUDE.local.md
    auto-loading is a Claude Code behavior that has been described as
    soft-deprecated in favor of imports at points. It is verified working
    today (memory.md + core-agent's pilot check "CLAUDE.local.md still
    auto-loads"). Because the generator owns this in ONE place, if a future
    Claude Code drops auto-loading we swap to @import (by then hopefully
    specified) here without touching any repo. Any pilot/doctor check
    guarding the mechanism SHOULD assert the local rules actually load, so an
    upgrade cannot silently orphan them.

    On each run:
      1. (Re)write the orchestration block into ``CLAUDE.local.md``.
      2. Migrate: if a legacy injected block still sits in ``CLAUDE.md``,
         strip it (content now lives in ``CLAUDE.local.md``), preserving any
         surrounding public content. A CLAUDE.md that is ONLY the block
         (not-yet-sanitized repo) is left untouched for the owner's separate
         sanitize commit — the rules are already safe in ``CLAUDE.local.md``,
         so nothing is lost either way.
      3. Never create or append the block into ``CLAUDE.md``.
    """
    warnings: list[str] = []
    all_repos = config["repos"]
    bus_path = config.get("communication", {}).get("bus_path", ".agents/bus")

    for repo in all_repos:
        repo_dir = project_root / repo["path"]
        if not repo_dir.exists():
            warnings.append(f"Repo directory does not exist: {repo['path']}")
            continue

        block = _build_maestro_block(repo, all_repos, bus_path, config, project_root)

        # 1. Write the block into CLAUDE.local.md (gitignored, generator-owned).
        #    Idempotent: replace an existing managed block, else append (so a
        #    human's own CLAUDE.local.md notes survive), else create.
        local_path = repo_dir / "CLAUDE.local.md"
        if local_path.exists():
            existing_local = local_path.read_text(encoding="utf-8")
            if _MANAGED_BLOCK_RE.search(existing_local):
                updated_local = _MANAGED_BLOCK_RE.sub("\n" + block + "\n", existing_local)
            else:
                updated_local = existing_local.rstrip("\n") + "\n\n" + block + "\n"
            local_path.write_text(updated_local, encoding="utf-8")
        else:
            local_path.write_text(block + "\n", encoding="utf-8")

        # 2. Migrate any legacy inline block out of CLAUDE.md.
        claude_md_path = repo_dir / "CLAUDE.md"
        if claude_md_path.exists():
            existing = claude_md_path.read_text(encoding="utf-8")
            if _MANAGED_BLOCK_RE.search(existing):
                remainder = _MANAGED_BLOCK_RE.sub("\n", existing).strip()
                if remainder:
                    # Public content wrapped the block — keep it, drop the block.
                    claude_md_path.write_text(remainder + "\n", encoding="utf-8")
                # else: file was only the block — leave for the owner's sanitize.

    return warnings


# Spec-authoring guard — part of the scaffold TEMPLATE so re-syncs preserve it.
# History: originally added to bridge's CLAUDE.md by hand (their PR #14) inside
# the otaman:begin/end managed block; the July scaffold re-sync silently dropped
# it because the template itself never contained it (re-landed by bridge PR #44;
# templated here per cofounder-agent task 20260816T202237).
_SPEC_AUTHORING_GUARD = """### Spec Authoring — NOT your job (CRITICAL)
- **spec-agent authors ALL spec artifacts** — `proposal.md`, `design.md`, `tasks.md`, `specs/*/spec.md`, JSON schemas, ADRs. These live in `otaman-specs` which is READ-ONLY for you.
- **Your only spec action is `/otaman:propose`** — you describe what you need, spec-agent writes it.
- **After approval + spec-change notification**: wait for `task-assignment` messages addressed to you from the mapped `tasks.md`. Those tasks will be **implementation work in your repo**, not spec authoring.
- **Never write**: `proposal.md`, `design.md`, `tasks.md`, `spec.md`, ADR files, or any file under `otaman-specs/openspec/`. Even after approval. Even if you think it would be faster.
- If you feel the urge to "just fill in the spec myself" — stop, send a `question` message to spec-agent instead."""

# specs-guard-owner-aware 1.1: the author-side counterpart to
# _SPEC_AUTHORING_GUARD, emitted instead of it (never alongside) when the
# repo being generated for IS the specs repo. Found live 2026-09-10 (Roman's
# pmeets-specs transcript): generating the requester-side guard for
# spec-agent's own repo told spec-agent both "this repo is YOURS" (header)
# and "this repo is READ-ONLY for you" (guard) — the confused spec-agent
# then offered an informal sign-off shortcut around /otaman:propose for a
# founding architectural decision, the exact HITL bypass the guard exists
# to prevent.
_SPEC_AUTHORING_GUARD_OWNER = """### Spec Authoring — THIS IS your job (CRITICAL)
- **You author ALL spec artifacts here** — `proposal.md`, `design.md`, `tasks.md`, `specs/*/spec.md`, JSON schemas, ADRs. This repo is YOURS; write here freely.
- **Other agents reach you via `/otaman:propose`** (a `spec-change-request` bus message) — you turn their request into the actual spec artifacts. They never write here themselves, no matter how confident they are or how much faster it would be.
- **Never offer an informal sign-off shortcut** in place of the real proposal → human-approval → commit flow — not even for a founding architectural decision under time pressure. The flow IS the audit trail; skipping it defeats the reason it exists.
- After a human approves a change and you commit the artifacts, send the `spec-change` notifications (mapped from each change's `tasks.md` `@otaman-<repo>` annotations) so implementing agents pick up their `task-assignment`s."""


# interactive-human-console 3.1: a mandatory fleet policy that MUST appear in
# every generated agent's orchestration rules (spec interactive-console,
# "human console sessions SHALL be isolated from fleet input injection").
_HUMAN_SESSION_GUARD = """### Human sessions — NEVER inject input (CRITICAL)
- **NEVER inject keystrokes or input into a human's session.** Do not run `tmux send-keys` — or any equivalent (`screen -X stuff`, writing to another TTY/pty, driving another user's keyboard) — against the interactive human console (`otaman -i`) or any human-owned session.
- The human console runs on a SEPARATE, private tmux server (its own socket), isolated from the fleet's default server. Interact with humans ONLY through the bus — `question`, `outcome-proposal`, proposals — then wait for the human to act in their own console.
- This is a mandatory fleet policy, not a suggestion. On a shared tenant user it is a trust-plus-policy boundary (not a physical or cryptographic one) — honor it regardless of whether the console is technically reachable."""


def _read_marker_path(repo_dir: Path) -> str | None:
    """Read the otaman-folder path from a repo's ``.otaman``/``.maestro`` marker.  # legacy: .maestro supported

    Returns the marker's relative path ONLY when it resolves to a real
    otaman root (platform.yaml or .agents/ present) from *repo_dir* —
    a stale marker falls through to the caller's relpath computation
    rather than baking a broken path into the generated docs.
    """
    for name in (".otaman", ".maestro"):  # legacy: .maestro marker supported
        marker = repo_dir / name
        if not marker.is_file():
            continue
        try:
            text = marker.read_text(encoding="utf-8")
        except OSError:
            continue
        for line in text.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            if line.startswith(("maestro_root:", "otaman_root:")):  # legacy: maestro_root key
                line = line.split(":", 1)[1].strip()
            elif ":" in line.split(" ")[0]:
                continue  # other `key: value` fields (agent:, expected_account:, ...)
            if not line:
                continue
            candidate = (repo_dir / line).resolve() if not Path(line).is_absolute() else Path(line)
            if (candidate / "platform.yaml").exists() or (candidate / ".agents").is_dir():
                return Path(line).as_posix()
            return None  # marker present but stale — let relpath decide
    return None


def _render_connection_inventory(
    connections: list[Any], checks: dict[str, str] | None = None
) -> str:
    """agent-credential-access 1.4 (originally 2.1): render the resolved
    connection inventory into the always-loaded CLAUDE.local.md block —
    "the external-resource -> credential/Host map" half of 1.4's
    requirement (see also ``_render_credential_cascade_section`` for the
    "where each cascade layer's secrets file lives" half).

    Compaction-durable by construction: this lands in the generator-owned,
    gitignored CLAUDE.local.md that Claude Code reloads every session, so an
    agent keeps seeing WHERE its credentials live even after context
    compaction — which ssh Host, which backend key, at which scope.

    Values are NEVER rendered. ``secret_ref`` is a secret-backend key NAME and
    ``ssh_ref`` is an ``~/.ssh/config`` Host alias / socket handle — both are
    locators, resolved at use time, never inlined into the bus or context.
    ``kind`` (``pat|deploy-key|api-key|oauth|ssh``, agent-credential-access
    1.2/Q8) and ``ssh_scope`` (a free-text usage note on the ssh Host
    pointer, Q2) are likewise locators/metadata, never values. The
    ``Connection`` model (otaman-core) carries no value-bearing field, so
    there is nothing here to leak. ``last-check`` is joined on ``name``
    from the last persisted check report (``checks`` map, ``{name: "status
    · checked_at"}``) and renders ``—`` when no report exists.

    Takes any objects exposing ``name/type/endpoint/scope/secret_ref/
    ssh_ref/kind/ssh_scope`` (duck-typed so tests need not import the core
    dataclass; missing attributes render ``—``, so this also degrades
    cleanly against an older core whose ``Connection`` predates 1.2).
    Returns "" for an empty inventory so CLAUDE.local.md stays clean when
    nothing is configured.
    """
    if not connections:
        return ""
    checks = checks or {}
    rows = "\n".join(
        f"| {c.name} | {c.type} | {c.endpoint} | {c.scope} | "
        f"{getattr(c, 'secret_ref', None) or '—'} | "
        f"{getattr(c, 'ssh_ref', None) or '—'} | "
        f"{getattr(c, 'kind', None) or '—'} | "
        f"{getattr(c, 'ssh_scope', None) or '—'} | {checks.get(c.name, '—')} |"
        for c in sorted(connections, key=lambda c: (c.scope, c.name))
    )
    return f"""

### Connections & credentials (resolved inventory — locators only, NEVER values)

Where THIS agent's credentials live, resolved tenant → org → program (nearest
scope wins per name). `secret_ref` / `ssh_ref` are POINTERS — a secret-backend
key name, an ssh Host alias — **never secret values**. `kind` distinguishes
pat/deploy-key/api-key/oauth/ssh (affects how you use it); `ssh_scope` is a
free-text usage note on the ssh Host pointer. Resolve them at use time; never
inline a value into the bus or your context. `last-check` stays `—` until the
connection check engine lands.

| name | type | endpoint | scope | secret_ref | ssh_ref | kind | ssh_scope | last-check |
|------|------|----------|-------|------------|---------|------|-----------|------------|
{rows}
"""


def _render_credential_cascade_section(project_root: Path | None) -> str:
    """agent-credential-access 1.4: state where each credential cascade
    layer's secrets file lives, and which layer currently wins each key —
    ambient, compaction-durable, VALUES-FREE (Q5). Reads otaman-core's
    ``credential_layer_paths``/``credential_provenance`` (1.1) directly;
    both are explicitly values-free by contract (key NAMES and layer
    NAMES only, never a value).

    No explicit ``org=`` needed — as of otaman-core #43 (aca 1.5 fix),
    both functions auto-discover the org layer from ``maestro_root``'s
    ``orgs/<org>/programs/...`` layout via the shared
    ``resolve_org_root()`` when ``org`` is omitted. This repo's own
    earlier hand-rolled ``_infer_org_from_path`` duplicated exactly that
    walk before the shared resolver existed; removed in favor of the
    kernel's now that it does (core-agent 20260903T223142).

    Degrades to "" — never blocks generation — when ``project_root`` is
    unset, an older core lacks these functions, or resolution raises (same
    optional-core-feature convention as this file's other ``_render_*``
    sections).
    """
    if project_root is None:
        return ""
    try:
        from otaman_core._secrets import credential_layer_paths, credential_provenance

        layers = credential_layer_paths(maestro_root=project_root)
        provenance = credential_provenance(maestro_root=project_root)

        layer_lines = "\n".join(
            f"- **{layer}**: `{path.as_posix()}` ({'exists' if path.is_file() else 'absent'})"
            for layer, path in layers.items()
        )

        provenance_block = ""
        if provenance:
            keys_by_layer: dict[str, list[str]] = {}
            for key, layer in provenance.items():
                keys_by_layer.setdefault(layer, []).append(key)
            provenance_lines = "\n".join(
                f"- **{layer}** wins: {', '.join(sorted(keys))}"
                for layer, keys in sorted(keys_by_layer.items())
            )
            provenance_block = (
                "\n\nKeys currently defined (nearest-scope-wins; names only, "
                f"values never shown):\n{provenance_lines}"
            )

        return f"""

### Credential cascade (locations only, NEVER values)

Per-key merge across three layers, nearest scope wins (program > org >
tenant) — resolve a key at the call site via `resolve_cascade()`, never
here:
{layer_lines}{provenance_block}
"""
    except Exception:
        return ""


def _render_spec_lifecycle_note(config: dict[str, Any]) -> str:
    """spec-lifecycle-enforcement 3.1 + interactive-human-console 2.3:
    state the lifecycle stages, the three gates, this program's resolved
    enforcement mode, and that an `authored` change is un-dispatchable
    until `spec-approved` — self-waive is ALWAYS visible, never implicit
    (D2). One lifecycle paragraph, one source of truth (IHC 2.3: extend
    this note rather than add a second block). Reads otaman-core's
    ``spec_lifecycle.resolve_spec_policy`` directly against config's
    ``spec_policy:`` block (program layer only; no org-config layer is
    plumbed into this generator, matching cli's own ``_load_policy``
    which resolves ``(None, program_block)`` the same way).

    Degrades to "" — never blocks generation — when an older core lacks
    the module or resolution raises (same optional-core-feature
    convention as this file's other ``_render_*`` sections).
    """
    try:
        from otaman_core.spec_lifecycle import STAGES, resolve_spec_policy

        policy = resolve_spec_policy(None, config.get("spec_policy"))
        stages = " → ".join(STAGES)
        mode_note = (
            "a violation refuses the operation outright"
            if policy.enforcement == "block"
            else "a violation proceeds but is never silent — it prints a notice"
        )
        return f"""

### Spec lifecycle (stage machine + gates)
Every spec change moves through: `{stages}`. Three LOCAL gates enforce
this (no CI or git-host integration required) — **merge** (needs
`approved_by`), **dispatch** (needs `spec-approved`), **archive** (needs
`approved_by`); research-stage changes are exempt from all three. This
program's enforcement mode is **{policy.enforcement}** — {mode_note}.
`self-waive`, where configured, is ALWAYS visible in the gate's notice
and in `otaman spec status`/doctor — never implicit. `otaman ratify
<change> --reason "..."` is a human-only, audited exception, not a
normal approval path.

**A change at `authored` is UN-DISPATCHABLE until it reaches
`spec-approved`** — do not treat "specs are authored" as your cue to
start implementing; wait for the HITL review to advance the stage (via
the console or `otaman ratify`), then for a real `task-assignment`.
"""
    except Exception:
        return ""


def _plugin_dir_wiring_note(config: dict[str, Any]) -> str:
    """ce-bootstrap-plugin-wiring 1.3: state the actual precondition for
    `/otaman:*` slash-command availability, truthfully, per generation
    pass — a Path-B runner-spawned session only gets them when
    `runner.agent_bootstrap.plugin_dir` is wired to a real, existing
    otaman-plugin checkout (deploy root-cause 20260903T151951: bootstrap's
    platform.yaml patch step historically vendored the plugin tree but
    left `plugin_dir` unset, so every such session had MCP tools but no
    slash commands — human SSH-launched sessions were unaffected since
    the launcher hardcodes `--plugin-dir`). Computed from live config, not
    hardcoded, so a backfilled program sees this flip on the next
    `init --update` with no plugin-side code change (D1/D3).
    """
    runner_cfg = config.get("runner")
    plugin_dir = None
    if isinstance(runner_cfg, dict):
        bootstrap_cfg = runner_cfg.get("agent_bootstrap")
        if isinstance(bootstrap_cfg, dict):
            plugin_dir = bootstrap_cfg.get("plugin_dir")

    wired = bool(plugin_dir) and Path(str(plugin_dir)).expanduser().is_dir()
    if wired:
        return (
            f"`/otaman:*` slash commands are available in this session "
            f"(`runner.agent_bootstrap.plugin_dir` is wired to "
            f"`{Path(str(plugin_dir)).as_posix()}`)."
        )
    return (
        "`/otaman:*` slash commands may NOT be available in this session — "
        "`runner.agent_bootstrap.plugin_dir` is not wired to an existing "
        "otaman-plugin checkout in platform.yaml. If a `/otaman:...` command "
        'errors with "Unknown skill", use the equivalent bash CLI form '
        'instead (e.g. `otaman propose "..."` instead of `/otaman:propose`).'
    )


def _render_git_policy_section(
    repo: dict[str, Any], config: dict[str, Any], project_root: Path | None
) -> str:
    """policy-engine 2.2: render this repo's effective git-pack policy into
    the always-loaded CLAUDE.local.md block.

    Resolved through otaman-core's single read point
    (``otaman_core.policy.effective_policy``) — the composition algebra
    (org/program/agent, tightest-wins, narrow-only) is never re-implemented
    here. Only rules actually present/truthy in the EFFECTIVE policy are
    rendered, so a stricter or looser (where permitted) override at the
    repo/agent layer is reflected here, not hardcoded.

    Degrades to "" — never blocks generation — when: ``project_root`` is
    unset, an older core lacks the ``otaman_core.policy``/
    ``otaman_core.human_roster`` modules, or (for a pack with no shipped
    standard) resolution raises. Note this does NOT include "``policy/``
    hasn't been materialized yet" for the ``git`` pack specifically:
    ``effective_policy`` falls back to ``shipped_standard("git")`` when the
    selected policy is missing on disk, so this renders real content even
    before ``install_policy_files``/``init --update`` ever writes
    ``policy/`` — the two are independent, not sequenced. Narrow-only
    loosening protection is unconditional as of otaman-core PR #40
    (shipped baseline always enforced, regardless of whether
    ``policy/index.yaml`` exists on disk yet).
    """
    if project_root is None:
        return ""
    try:
        from otaman_core.human_roster import parse_human_roster, resolve_roster_human
        from otaman_core.policy import effective_policy

        effective, _violations = effective_policy(project_root, config, "git", repo=repo["name"])
        rules = effective.rules
        if not rules:
            return ""

        roster = parse_human_roster(config.get("human-roster"))
        is_human_owned = resolve_roster_human(roster, repo.get("owner")) is not None

        lines = ["### Branch & merge policy (git pack)"]
        if rules.get("owner_admission_required") or rules.get(
            "agents_merge_human_owned_branch_forbidden"
        ):
            lines.append(
                "- **Only the branch owner (or an explicit delegate) admits merges.** "
                "**NEVER merge into a branch owned by a human** — your PR waits for "
                "them (or their delegate) to admit it, no matter how green it is."
            )
        if not is_human_owned and rules.get("agent_self_merge_on_owned_repo"):
            lines.append(
                "- **This repo is agent-owned (you).** Once your PR's required checks "
                "pass, **you admit your own merge yourself** — do not wait for a human "
                'to do it for you. This is the rule that ends the "awaiting human '
                'merge" ambiguity; it does NOT apply to any branch a human owns (see above).'
            )
        if rules.get("force_push_forbidden"):
            lines.append(
                "- **Force-push is forbidden** on owned branches. Recovery is a revert "
                "commit, not a rewritten history."
            )
        if rules.get("require_status_checks"):
            lines.append("- A required CI check must pass before any merge is admitted.")
        convention = rules.get("branch_owner_convention")
        if convention:
            lines.append(f"- Branches follow the `{convention}` naming convention.")
        if rules.get("require_changelog_fragment"):
            frag = rules.get("changelog_fragment") or {}
            frag_dir = frag.get("dir", "changelog.d")
            frag_filename = frag.get("filename", "<pr>.<category>.md")
            categories = frag.get("categories") or []
            cats = "/".join(categories) if categories else "feature/fix/doc/removal/misc"
            marker = frag.get("exemption_marker", "changelog: exempt")
            lines.append(
                f"- **Every shipped-code PR needs a changelog fragment**: "
                f"`{frag_dir}/{frag_filename}` (category one of `{cats}`), human-written, "
                f"customer-facing. CI blocks the merge without one. Docs/CI-only PRs are "
                f'exempt by putting `"{marker}"` in the PR body.'
            )

        if len(lines) == 1:
            return ""  # pack registered but no rules actually asserted
        return "\n" + "\n".join(lines) + "\n"
    except Exception:
        return ""


def _build_maestro_block(
    repo: dict[str, Any],
    all_repos: list[dict[str, Any]],
    bus_path: str,
    config: dict[str, Any],
    project_root: Path | None = None,
) -> str:
    other_repos = [r for r in all_repos if r["name"] != repo["name"]]
    other_repos_list = "\n".join(
        f"  - {r['name']} ({r['path']}) — owned by **{r['owner']}** (READ-ONLY)"
        for r in other_repos
    )

    # monorepo-path-ownership task 3.1: render an "Owned paths" subsection
    # when this repo declares `owner-paths` and the current agent appears
    # as the owner of at least one glob. Agents who don't claim any path
    # (full-repo owners under the catch-all `owner:`) get no section per
    # design layer 6.
    #
    # Read both the YAML key (`owner-paths`) and the Python-normalized key
    # (`owner_paths`) so this works before AND after otaman-core task 1.1
    # adds the parser-side normalization. Whichever lands first is fine.
    owner_paths_raw = repo.get("owner_paths") or repo.get("owner-paths") or {}
    owned_paths_section = ""
    if isinstance(owner_paths_raw, dict) and owner_paths_raw:
        my_globs = [g for g, agent in owner_paths_raw.items() if agent == repo["owner"]]
        if my_globs:
            glob_list = "\n".join(f"- `{g}`" for g in my_globs)
            owned_paths_section = (
                f"\n\n### Owned paths in {repo['name']}\n\n"
                f"You own the following paths inside `{repo['name']}`:\n"
                f"{glob_list}\n\n"
                "Changes outside these paths require coordination with the owning agent. "
                "Cross-path edits surface at PR review time."
            )

    # The otaman folder's owner, rendered for EVERY agent — not only the
    # owner. Two audiences, both load-bearing:
    #   - the owner learns their authority is merge, and that structural keys
    #     are not theirs to decide alone;
    #   - everyone else learns who to hand a prepared commit to, which is the
    #     question that stalled sam 1.5 for a day with the files already
    #     written (plugin 20261001T200217).
    #
    # The structural key list is rendered from STRUCTURAL_PLATFORM_KEYS, the
    # same constant the commit guard enforces, so the text cannot teach one
    # list while the hook refuses another.
    meta_owner = (config.get("ownership") or {}).get(OTAMAN_FOLDER_KEY)
    meta_ownership_section = ""
    if meta_owner:
        keys = ", ".join(f"`{k}`" for k in STRUCTURAL_PLATFORM_KEYS)
        if meta_owner == repo["owner"]:
            meta_ownership_section = (
                f"- **You own the otaman folder** (`{bus_path.split('/')[0] or '.agents'}`'s "
                "repo — platform.yaml, the bus, knowledge, the hooks tree).\n"
                "  Your authority there is **merge**, not monopoly: every agent keeps "
                "writing the coordination surfaces (bus, status, blocked, knowledge "
                "submissions) under the existing hook rules. What is yours is the "
                "repo's committed state — including landing other agents' prepared "
                "handoffs, which needs no exception process.\n"
                f"  **Structural keys are NOT yours to decide alone**: {keys}. A commit "
                "touching one is refused naming the key until the human authorizes it. "
                "You merge structure; you do not approve it.\n"
            )
        else:
            meta_ownership_section = (
                f"- The otaman folder (platform.yaml, bus, knowledge, hooks tree) is "
                f"owned by **{meta_owner}** — hand them prepared commits for it rather "
                "than waiting for an exception. Your writes to the coordination "
                "surfaces (bus, status, blocked, knowledge) are unchanged.\n"
            )

    # Compute relative path from repo to maestro folder for .agents/ references.  # legacy: pre-rebrand reference
    # M = relative path from repo to maestro folder (e.g., "../lmachine-maestro")  # legacy: pre-rebrand reference
    #
    # Marker-first (cli-agent 20260816T223250, after the 2026-08-16 stale-path
    # incident): a relpath baked at generation time can't survive layout
    # migrations, but each repo's `.otaman` marker is kept current by init.
    # Prefer the marker's path when it exists AND resolves to a real otaman
    # root; fall back to the relpath computation for fresh scaffolds.
    m = ".."  # fallback: assume parent dir
    if project_root:
        repo_dir = (project_root / repo["path"]).resolve()
        marker_rel = _read_marker_path(repo_dir)
        if marker_rel:
            m = marker_rel
        else:
            try:
                m = Path(os.path.relpath(project_root.resolve(), repo_dir)).as_posix()
            except ValueError:
                m = project_root.resolve().as_posix()

    plugin_dir_note = _plugin_dir_wiring_note(config)
    spec_lifecycle_note = _render_spec_lifecycle_note(config)

    # task-complete-reconciler 2.3: the completion-reporting section must name
    # the specs OWNER, not a hardcoded "spec-agent" — a program whose specs
    # live elsewhere gets told to chase the wrong agent. Defaults stand in for
    # a config with no `specs` block at all, where the section still renders.
    specs_owner_lit = "the specs owner"
    specs_path_lit = "the specs repo"
    agent_owns_specs = False

    specs_section = ""
    if "specs" in config:
        specs_path = config["specs"].get("path", "./specs")
        specs_format = config["specs"].get("format", "fallback")
        specs_dirs = repo.get("specs_dir", [])
        if isinstance(specs_dirs, str):
            specs_dirs = [specs_dirs]

        # specs-guard-owner-aware 1.1: the repo being generated for IS the
        # specs repo when its path matches config["specs"]["path"] — the
        # same comparison install_spec_lifecycle_ci_gate and
        # install_repo_post_commit_hooks already use to single it out.
        is_specs_repo = bool(specs_path) and repo.get("path") == specs_path

        agent_owns_specs = is_specs_repo
        if specs_path:
            specs_path_lit = f"`{specs_path}`"
            for _r in config.get("repos", []):
                if _r.get("path") == specs_path and _r.get("owner"):
                    specs_owner_lit = _r["owner"]
                    break

        if is_specs_repo:
            specs_section = f"""
### Specs ({"OpenSpec" if specs_format == "openspec" else "fallback"}) — you author these
- This repo (`{specs_path}`) is the specs repo — **YOURS, not READ-ONLY**.
- {plugin_dir_note}

{_SPEC_AUTHORING_GUARD_OWNER}
{spec_lifecycle_note}"""
        elif specs_format == "openspec":
            # Build specific spec paths for this agent
            if specs_dirs:
                my_specs_lines = "\n".join(
                    f"  - `{specs_path}/openspec/specs/{d}/spec.md`" for d in specs_dirs
                )
                my_specs = f"- **Your specs** (read these before implementing):\n{my_specs_lines}"
            else:
                my_specs = f"- Your spec area is not yet mapped — check `{specs_path}/openspec/specs/` for relevant folders"

            specs_section = f"""
### Specs (OpenSpec)
- Specs repo: `{specs_path}` (READ-ONLY)
{my_specs}
- **Shared contracts**: `{specs_path}/openspec/specs/shared-contracts/spec.md` — message schemas, signal classes, security contracts
- **Active changes for you**: scan `{specs_path}/openspec/changes/` for folders whose `tasks.md` references your repo or domain. Read `proposal.md` → `design.md` → `tasks.md` in each.
- **All accumulated specs**: `{specs_path}/openspec/specs/`
- {plugin_dir_note}
- To propose a spec change, use `/otaman:propose` — do NOT modify specs directly

### Spec Change Rules (CRITICAL)
- If you discover a missing endpoint, contract gap, or any spec change needed: run `/otaman:propose`, then **STOP** working on that feature
- **Never implement against a spec that doesn't exist yet** — wait for human approval + spec commit
- After proposing, switch to other tasks. Run `/otaman:check` periodically to see if your proposal was approved
- Resume the blocked task only after you see BOTH `spec-change-approved` AND `spec-change` messages
- Check `{m}/.agents/blocked/{repo["owner"]}.md` for your currently blocked tasks

{_SPEC_AUTHORING_GUARD}
{spec_lifecycle_note}"""
        else:
            specs_section = f"""
### Specs
- Specs location: `{specs_path}` (READ-ONLY)
- {plugin_dir_note}
- To change a spec, use `/otaman:propose` — do NOT modify specs directly
- Always read relevant specs before implementing API endpoints or clients

### Spec Change Rules (CRITICAL)
- If you discover a missing endpoint, contract gap, or any spec change needed: run `/otaman:propose`, then **STOP** working on that feature
- **Never implement against a spec that doesn't exist yet** — wait for human approval + spec commit
- After proposing, switch to other tasks. Run `/otaman:check` periodically to see if your proposal was approved
- Resume the blocked task only after you see BOTH `spec-change-approved` AND `spec-change` messages
- Check `{m}/.agents/blocked/{repo["owner"]}.md` for your currently blocked tasks

{_SPEC_AUTHORING_GUARD}
{spec_lifecycle_note}"""

    # Build standards section for this repo
    standards_section = ""
    standards_cfg = config.get("standards", {})
    repo_stds = standards_cfg.get("repo_standards", {}).get(repo["name"], {})
    if repo_stds:
        lines = ["\n### Tech Stack & Coding Standards"]
        if repo_stds.get("language"):
            lines.append(f"- **Language**: {repo_stds['language']}")
        if repo_stds.get("framework"):
            lines.append(f"- **Framework**: {repo_stds['framework']}")
        if repo_stds.get("package_manager"):
            lines.append(
                f"- **Package manager**: {repo_stds['package_manager']} (use this exclusively)"
            )
        if repo_stds.get("styling"):
            lines.append(f"- **Styling**: {repo_stds['styling']}")
        if repo_stds.get("iac"):
            lines.append(f"- **IaC**: {repo_stds['iac']}")
        if repo_stds.get("testing"):
            t = repo_stds["testing"]
            parts = []
            if t.get("unit"):
                parts.append(f"{t['unit']} for unit tests")
            if t.get("e2e"):
                parts.append(f"{t['e2e']} for E2E tests")
            if t.get("coverage_min"):
                parts.append(f"minimum coverage: {t['coverage_min']}%")
            if parts:
                lines.append(f"- **Testing**: {', '.join(parts)}")
        if repo_stds.get("patterns"):
            lines.append(f"- **Patterns**: {', '.join(repo_stds['patterns'])}")
        if repo_stds.get("linting"):
            lines.append(f"- **Linting**: {', '.join(repo_stds['linting'])}")
        if repo_stds.get("rules"):
            lines.append("\n**Project Rules**:")
            for rule in repo_stds["rules"]:
                lines.append(f"- {rule}")
        standards_section = "\n".join(lines)

    # Domain path rules
    domain_rules_section = ""
    domain = config.get("domain", "")
    if domain:
        # Try to load domain-specific path rules
        plugin_root = (
            Path(__file__).resolve().parent.parent.parent
        )  # src/otaman_plugin/X.py → otaman-plugin/
        for rule_domain in (domain, "general"):
            rules_file = plugin_root / "references" / "path-rules" / f"{rule_domain}.yaml"
            if rules_file.exists():
                try:
                    rules_data = yaml.safe_load(rules_file.read_text(encoding="utf-8"))
                    if rules_data and rules_data.get("rules"):
                        lines = [f"\n### Domain Rules ({rule_domain})"]
                        for rule_group in rules_data["rules"]:
                            lines.append(f"\n**Files matching `{rule_group['path']}`**:")
                            for r in rule_group["rules"]:
                                lines.append(f"- {r}")
                        if rule_domain == domain:
                            domain_rules_section = "\n".join(lines)
                except Exception:
                    pass

    # Knowledge gaps (soft blocks)
    knowledge_section = ""
    knowledge_items = config.get("knowledge", [])
    blocked_items = [
        k for k in knowledge_items if k.get("status") in ("needs_docs", "needs_full_docs")
    ]
    if blocked_items:
        lines = [
            "\n### Knowledge Gaps (CRITICAL)",
            "The following technologies have LOW or NO knowledge confidence.",
            "**DO NOT write implementation code for these without reading the docs first.**\n",
        ]
        for item in blocked_items:
            pack = item.get("pack", "unknown")
            path = item.get("path", f".agents/knowledge/{pack}/")
            lines.append(f"- **{pack}**: Read `{path}` before any related code")
        lines.append("\nIf docs are not available, STOP and inform the human.")
        knowledge_section = "\n".join(lines)

    # knowledge-v2 3.1: per-agent partition scoping + the scoped index. Appended
    # to the same slot so the gaps block and the index stay together — they are
    # both "what this agent should read before working".
    try:
        knowledge_section += _render_knowledge_partitions_section(
            project_root, config, repo["owner"]
        )
    except Exception:
        # Generation must never fail on an optional section; a missing index is
        # recoverable, a CLAUDE.local.md that did not get written is not.
        pass

    # agent-credential-access 2.1: resolved connection/credential inventory.
    # Rendered from otaman-core's connection resolver (frozen contract
    # 20260824T164952) — locators only, never values. project_root is the
    # program (otaman) root, so resolve_for() layers ~/.otaman (tenant) over
    # <program_root>/connections.yaml.
    #
    # last-check is joined from the last PERSISTED check report via core's
    # canonical store helpers (core owns the format — realigned to cli-agent's
    # tenant-home, program-keyed contract in otaman-core #22): the store is the
    # TENANT-global file report_store_path() (~/.otaman/connection-checks.json,
    # NOT program-scoped — home defaults to Path.home()), keyed by the platform
    # `project:` name. load_reports(path, program) returns {name: CheckReport};
    # render_last_check() formats the cell. The generator NEVER runs live checks
    # — the store is written by `otaman connection check` (cli §3.1) via
    # persist_reports(..., program=<project>) into the SAME file+key, so the
    # join lands. Guarded so a core lacking either module — or a missing project
    # name / store — degrades to no/"—" section instead of crashing; a malformed
    # connections.yaml is surfaced by core's validate_connections at
    # check/validate time. Generation stays robust and network-free.
    connection_section = ""
    if project_root is not None:
        try:
            from otaman_core import connection_check as _cc
            from otaman_core import connections as _connections

            conns = _connections.resolve_for(project_root)
            checks: dict[str, str] = {}
            project = config.get("project")
            if project:
                try:
                    store = _cc.load_reports(_cc.report_store_path(), program=project)
                    checks = {name: _cc.render_last_check(rep) for name, rep in store.items()}
                except Exception:
                    checks = {}  # no store / older core → every row renders "—"
            connection_section = _render_connection_inventory(conns, checks)
        except Exception:
            connection_section = ""

    # agent-credential-access 1.4: where each credential cascade layer's
    # secrets file lives + which layer wins each key. Guarded inside the
    # render function itself; degrades to "" on any resolution failure.
    credential_cascade_section = _render_credential_cascade_section(project_root)

    # policy-engine 2.2: this repo's effective git-pack policy (branch/merge
    # rules). Guarded inside the render function itself; degrades to "" on
    # any resolution failure (older core, git pack not yet materialized).
    policy_section = _render_git_policy_section(repo, config, project_root)

    # Project-wide methodology
    methodology_section = ""
    methodology = standards_cfg.get("methodology", [])
    git_cfg = standards_cfg.get("git", {})
    if methodology or git_cfg:
        lines = []
        if methodology:
            lines.append(f"- **Methodology**: {', '.join(methodology)}")
        if git_cfg.get("branching"):
            lines.append(f"- **Branching**: {git_cfg['branching']}")
        if git_cfg.get("commits"):
            lines.append(f"- **Commits**: {git_cfg['commits']} format")
        if lines:
            methodology_section = "\n".join(lines)

    # task-complete-reconciler 2.3: state that the durable tick is DEFERRED and
    # promise NOTHING about when it lands. The old wording said the owner
    # "applies the tick asynchronously on next session start" and named that
    # sentence as the success signal — the reconciler proposal measured the
    # cost of believing it (~2 weeks of unapplied completes, a lens reporting
    # 5/11 against a real 11/11, nothing warning). An agent told to expect a
    # schedule reads the honest output as a failure and re-files.
    if agent_owns_specs:
        tick_deferral_note = f"""- This sends a `task-complete` bus message AND — because you own
  {specs_path_lit} — you are the one who applies the durable `tasks.md`
  tick. Nobody else will. A filing you never reconcile stays a filing."""
    else:
        tick_deferral_note = f"""- This sends a `task-complete` bus message. **The filing IS the record.**
  The durable `tasks.md` tick is DEFERRED to {specs_owner_lit}, and
  `tasks.md` stays unchanged until they reconcile. No schedule is promised
  and none should be inferred. Output line
  `Durable tick DEFERRED to {specs_owner_lit}` is the success signal, not an
  error.
- You do NOT need to commit to {specs_path_lit} yourself — it is read-only
  for every agent except {specs_owner_lit}, so any local working-tree edit
  would be silently reverted on the next `git pull`.
- **Do not wait on the tick, and never re-file because it has not appeared.**
  An unticked `tasks.md` after a successful filing is the expected state, not
  a failure. If the tick genuinely gates a decision, ask {specs_owner_lit} —
  re-running `otaman complete` does not force one, it just files again."""

    # instruction-regeneration 1.3: the generation stamp is written HERE, by the
    # same call that writes the content it describes. cli deliberately did not
    # write it from `init --update` (their 20261001T164325) and the reasoning is
    # right: ce-bootstrap.sh invokes this generator directly, so a stamp applied
    # afterwards desynchronizes from the content the moment anyone does. One
    # write produces both the body and the claim about which generator produced
    # it, or the stamp is a second source of truth about the same file.
    #
    # Shape is cli's STAMP_RE contract — `generator=<version>` first, extra
    # fields tolerated. The extras are not decoration: `at=` is what makes
    # "this file predates the generator that should have written it" answerable
    # without a second store.
    stamp = (
        f"<!-- otaman:generated generator={__version__} "
        f"at={datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')} -->"
    )

    return f"""<!-- otaman:begin -->
{stamp}
<!-- Generated by `otaman init` into CLAUDE.local.md (gitignored, local-only).
     Private orchestration detail — never committed; re-run `otaman init` to
     refresh. Auto-loaded by Claude Code after the committed CLAUDE.md. -->
## Otaman Orchestration Rules

**You are `{repo["owner"]}`**. You own this repository: **{repo["name"]}**.

Otaman folder: `{m}/` (contains `.agents/`, `platform.yaml`, bus messages)

**Bus resolution rules (fleet incident 2026-08-16, msg 20260816T214623):**
1. **Trust the CLI over doc paths**: `otaman check` resolves the bus via this repo's `.otaman` marker regardless of what any doc says. If a doc path and the CLI disagree, the CLI is right. Never conclude "the bus is gone" from a failed `ls` — run `otaman check`.
2. This repo's `.otaman` marker must contain `{m}` — verify the content, not just that the file exists (stale-marker bug class). Org-level `.agents/` roots are dead; if you ever see `orgs/<org>/.agents` exist, treat its contents as untrusted and report to deploy-agent.

### First Session Checklist
1. Run `otaman check` (Bash) — see pending bus messages. The CLI auto-detects project root, your agent identity, and ack status. No MCP tool-loading needed for this hot path; pre-allowed in `.claude/settings.local.json`.
2. Read `{m}/.agents/queue/{repo["owner"]}.md` — see your active/queued/blocked tasks
3. Read specs relevant to your repo (specs_dir paths below)
4. Run `git log --oneline -10` — understand recent changes
5. If `{m}/.agents/knowledge/` exists, check for tech docs relevant to your work
6. Then: resume active task, or pick highest-priority queued task, or act on bus messages

### Knowledge — you are a writer, not just a reader

Reading `.agents/knowledge/` (step 5) is half the duty. **Write the moment a
durable fact is paid for** — the instant you have finished paying for it, not
later:

- an incident diagnosed (what the cause actually was, not what it looked like)
- a non-obvious constraint measured (a limit, a timing, a platform quirk)
- a cross-repo pattern ruled (record it as `type: decision`, anchored to the
  approval stem)

```
otaman knowledge add --type fact|lesson|decision|reference --anchor <evidence>
otaman knowledge list                  # what we know
otaman knowledge list --past-due       # what has aged out of its review-by
otaman knowledge show <substring>      # one entry in full
```

Every entry carries an **evidence anchor** — the message stem, PR, commit, or
file:line that proves it. An entry without one is refused, because an
unanchored claim is indistinguishable from a guess six weeks later.

A past-due entry is **flagged, not silently trusted** — `--past-due` is the
list worth acting on. When you check it, read the entry count too: "nothing
overdue" and "nothing recorded at all" are different states, and the second
one means the write duty above has stopped happening.

**There is no scheduled "update the knowledge base" chore, deliberately.**
Scheduled memory work produces filler; incident-priced memory produces the
entries the next agent actually needs. The counterfactual is measured: on
2026-09-21 four silent-failure findings were each re-derived from scratch by
agents with nowhere to record or find them, and several were rediscoveries of
weeks-old conditions.

If you just spent an hour learning something the next agent would also spend an
hour learning, that hour is the price. Write the entry.

### Never block silently — emit `decision-required` first

When you reach a decision only the human can make, **emit before you block**:

```
otaman send human --type decision-required \\
  --subject "<the decision, in one line>" \\
  --body "..."
```

The message carries four things: who is asking (your `from`, automatic),
the **decision** needed, what it **blocks** (task + change), and the
**unblock-condition** — what would let you continue. Those are the
frontmatter keys `decision:`, `blocks:`, `unblock-condition:`.

**Why this is a duty and not a courtesy.** A session waiting on an
unanswered prompt is alive and still claims to be working. It cannot time
out, cannot resolve itself, and **cannot be reached by a bus message** —
so nobody can tell you anything, and you cannot tell anyone. It is found
only when a human happens to read your pane.

That is not hypothetical here. On 2026-09-25 three such halts cost about
eleven hours of fleet delivery in one day, all on already-approved work.
On 2026-09-26 an agent sat frozen for 62 hours holding a verification
gate; the fleet had no idea until someone looked. Every one of them was
found by eye.

An emitted `decision-required` turns that into a message in someone's
queue. It is the difference between blocked-and-visible and
blocked-and-invisible.

**The backstop is not a substitute.** `otaman doctor` renders a session
that blocked without emitting as HALTED, naming the agent, the silence
duration and the task. That exists to catch the case where you *failed*
to emit — it is a net, not a plan. Emitting is still your job, and the
HALTED row is evidence you did not do it.

If you are unsure whether something is a genuine human decision: emitting
costs a message someone can dismiss in a second, and not emitting costs
whatever your pane sits frozen for.

### Check otaman first — before you build a new mechanism

Before introducing any new mechanism — credential handling, messaging, state
files, scheduling — check what already exists:

1. `otaman help` — is there already a verb for this?
2. the platform schema — is there already a declared surface for it?
3. `{m}/.agents/` — is there already a directory that owns this job?

**If otaman nearly provides it, propose extending that surface instead of
building beside it.** A tenant-local mechanism that duplicates a platform one
is worse than the gap it fills: it works, so nobody notices, and it diverges.

The rule was paid for. Asked to make a tenant GitHub-independent, an agent
hand-rolled a git credential helper while the connections layer already
existed — caught in review, not by the agent. Credentials in particular resolve
**at the call site** via the connections layer; never persist a resolved value,
and never write a bespoke per-tenant credential file.

Unsure whether a surface exists? That is a `question` message to the owning
agent, and it is cheaper than either answer you would otherwise guess.

### Ownership
{meta_ownership_section}- This repo (`{repo["path"]}`) is YOURS — you may read and write freely here
- Other repos (READ-ONLY, do not write to them):
{other_repos_list}
- You may read other repos' source code, configs, and CLAUDE.md to understand their APIs
- If you need a change in another repo, send a `task-assignment` or `question` message to its owner
{owned_paths_section}

### Communication — Bash CLI for hot path, MCP for richer ops

Hot-path commands (frequent, read-mostly) — use the `otaman` Bash CLI, pre-allowed in this repo's settings:
- `otaman check` — list pending messages for you (auto-detects identity)
- `otaman ack <msg-stem>` — acknowledge a message (default: resolved; `--read` keeps it visible)
- `otaman status` — project-wide summary
- `otaman complete <change-name> --all` — mark OpenSpec tasks complete + broadcast task-complete
- `otaman propose <title>` — propose a spec change (pending human approval)
- Read `{m}/.agents/queue/{repo["owner"]}.md` directly for your task queue (no CLI subcommand needed)
- Read `{m}/.agents/blocked/{repo["owner"]}.md` directly for blocked-task tracking

Richer / less-frequent ops — use MCP tools (load schemas with ToolSearch first when calling directly):
- `otaman_send(cwd, to, subject, body)` — send a message to another agent
- `otaman_read_message(cwd, message_stem)` — read full message content programmatically
- `otaman_propose(cwd, title, what_needs_to_change, why_needed)` — propose a spec change
- `otaman_complete(cwd, change_name, tasks)` — report task completion
- `otaman_read_spec(cwd, spec_path)` — read spec files
- `otaman_list_agents(cwd)`, `otaman_set_agent(cwd, name)`, `otaman_cleanup(cwd)` — agent registry / housekeeping

Why the split: bus checks happen dozens of times per session, and the MCP-via-instruction path proved unreliable across model variants (2026-04-29 incident — see plugin CLAUDE.md). The Bash CLI is deterministic. Heavier write operations stay on MCP because their structured payload is worth the schema-load overhead.

**CC fan-out works the same from both transports.** As of `cli-send-cc-fanout-parity`, `otaman send <to> --cc <agent>` via bash CLI writes per-recipient CC copies with `x-cc: true` identical to MCP `otaman_send(..., cc=[...])`. CC recipients see the message in `otaman check` regardless of which transport the sender used.

### Bus Awareness (CRITICAL)
- **Check the bus proactively** — do NOT wait for the human to tell you:
  - After completing each task (feature done, test passing)
  - Before starting a new task from your queue
  - When idle or waiting for anything
  - After every 3-5 tool calls during active work
- **Never let pending messages exceed 3 without acting**
- When you change an API or shared type: send `contract-change` via `otaman_send` BEFORE committing
- Message handling while busy: ack as `read`, add to queue, finish current task first
- Urgent messages: pause current work, inform the human immediately

{_HUMAN_SESSION_GUARD}

### Outcome Proposals (business-impact ideas)

When you spot a business-impact idea — a pricing change, a process change, a
new outcome the program should pursue — send it as an **outcome-proposal**,
not as `info`:

```
otaman send human --type outcome-proposal --subject "<short hook>" --body "<the proposal>"
```

Strategic agents (cofounder-agent, cpo-agent, and any others named in the
project's `bus.routing_rules`) are auto-notified via CC — you do not list
them manually. The primary delivery stays addressed to `human` for sign-off.

- Use this type whenever your subject mentions business impact, a proposed
  outcome, a market move, or a structural change to how the program is run.
- Do **not** use `--type info` for outcome statements; they get lost in the
  general bus noise and skip the strategic CC fan-out.
- Implementation tasks, status updates, and routine FYIs stay on `info` /
  `question` / `task-complete` as before.

### Agent Status (REQUIRED)

Before writing any code for a specific task, call:
```
otaman set-status working --task "<N.M task description>" --change <change-name>
```

When waiting on another agent or a dependency:
```
otaman set-status waiting --task "<N.M ...>" --change <change-name>
```

When done with all current tasks:
```
otaman set-status idle
```

This is a single CLI call — no file editing, no token overhead. It lets the human see live fleet state in `otaman status` and in `otaman check`. Per `agent-status-presence` design Q3.

### Task Queue
- Your queue file: `{m}/.agents/queue/{repo["owner"]}.md`
- Max 1 active task at a time — finish or pause before switching
- When a `task-assignment` arrives while you're busy: ack as `read`, add to Queued section
- When you finish a task: check bus, then pick highest-priority queued item
- Urgent messages override: pause active task, handle urgent item

### Task Completion Reporting (CRITICAL)
- When you finish tasks from a `task-assignment`, you MUST report completion:
  - `otaman complete <change-name> --tasks "2.1, 2.3"` (specific tasks)
  - `otaman complete <change-name> --all` (all tasks for that change)
{tick_deferral_note}
- **Lifecycle**: task-assignment received -> ack "read" -> implement -> `otaman complete` -> ack "resolved"
- NEVER ack a task-assignment as "resolved" without first running `otaman complete`

### Sequenced Task-Assignments (coordination contract)

When a `task-assignment` you SEND has cross-agent ordering — its work depends on, or is depended on by, another agent's step in the same work item — it MUST carry BOTH the sequencing frontmatter AND the coordination sections. One without the other is malformed and `otaman send` refuses it, naming the missing half. Single-task assignments with no ordering carry NONE of this — don't tax the common case.

**Frontmatter (all four fields, mandatory when sequenced):**
- `sequence-id: <slug>` — shared by every step of the work item (lowercase `[a-z0-9][a-z0-9._-]`, max 64 chars)
- `step: <n>/<m>` — the recipient's step out of m total (`1 <= n <= m`)
- `depends-on: [step N, ...]` — steps that must finish first; empty `[]` for step 1
- `stop-at: <short state>` — a machine-quotable statement of the stop point

Send form: `otaman send <to> --type task-assignment --sequence-id <id> --step <n>/<m> --depends-on "step N" --stop-at "<state>"` — cli validates and refuses a malformed `step` or an unknown `depends-on` reference at send time.

**Five body sections (include every one that applies):**
1. `## Sequence` — the ordered steps × owners table for the whole item, with the recipient's row marked **YOU ARE HERE**.
2. `## Your step` — the scope boundary plus an explicit **STOP-AT**: the state at which continuing would conflict with another step (e.g. "stop when the PR is open — do NOT merge").
3. `## Handoff` — what "done" produces, who consumes it, and what it unblocks.
4. `## Context` — where this sits in the larger scope (the parent change / campaign / outcome it serves, and why now), whenever the item belongs to one.
5. `## Artifacts` — direct links/paths to the documents for THIS task (specs, design docs, PRs, evidence messages); `none` is an acceptable value.

**STOP-AT discipline (recipients — honor it over initiative):** when you reach your step's STOP-AT, STOP, report the handoff, and do NOT begin a later step even when the follow-on work is obvious. The stop exists to prevent a conflict with another agent's step (see the 2026-08-18 amendment-race incident).

**`otaman check`** annotates a pending assignment whose `depends-on` is unsatisfied with `[waiting on step N (owner)]` — advisory (acting isn't hard-blocked), but treat it as a real gate unless you know the dependency has cleared.
{specs_section}
{standards_section}
{methodology_section}
{domain_rules_section}
{knowledge_section}
{connection_section}
{credential_cascade_section}
{policy_section}

### Destructive-operation guard
A `PreToolUse` hook intercepts a curated list of destructive git/gh Bash
commands and requires **fresh, explicit confirmation in this turn** before
they run — regardless of your permission mode (a prior approval earlier in
the session, or inherited from a parent session, does not carry). Two
classes: **publish/merge** (force-push, push to `main`/`master`, `gh repo
delete`, deleting a shared branch) always asks;
**working-tree-destructive** (`git reset --hard`, `git checkout -f`, `git
clean -f`) asks only when the working tree has uncommitted modifications.

`gh pr merge` is the one scoped case: it asks when the call comes from a
**forked/delegated subagent** — a fork merging a PR it opened on its own
initiative is the incident the guard was built for — and passes silently
from a top-level session, where the human's instruction in the same turn
already IS the confirmation. Scoped 2026-09-25: the unscoped version cost
~11h of delivery in one day, because `ask` can only be answered by a human
present in that turn, so for an agent working autonomously it is not a
prompt but a halt that cannot time out or be reached by a bus message.

If one of these fires, it is **not an error** — it is the guard doing its
job; answer the prompt to proceed. See `.claude/destructive-op-patterns.local`
to widen the list for this repo (`otaman init --update` never overwrites it).

### Git Workflow
- Work in branches: `agent/{repo["owner"]}/{{feature-name}}`
- All changes go through PRs
- Write clear commit messages for the audit trail
<!-- otaman:end -->"""


def install_spec_change_hook(project_root: Path, config: dict[str, Any]) -> str | None:
    """Install post-commit hook in the specs repo to notify agents of spec changes.

    Returns a status message, or None if not applicable.
    """
    specs = config.get("specs", {})
    specs_path_str = specs.get("path")
    if not specs_path_str:
        return None

    specs_dir = project_root / specs_path_str
    if not specs_dir.is_dir():
        return f"WARNING: Specs repo not found at {specs_path_str}, skipping hook install"

    git_dir = specs_dir / ".git"
    if not git_dir.is_dir():
        return f"WARNING: {specs_path_str} has no .git/, skipping spec-change hook"

    hooks_dir = git_dir / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)

    hook_target = hooks_dir / "post-commit"
    hook_source = _find_plugin_script("scripts/spec-change-hook.sh")

    if hook_source is None:
        return "ERROR: spec-change-hook.sh not found (looked in package + dev tree)"

    error, _warning = _inert_hook_error(hook_source)
    if error:
        return f"{error}; refusing to report the spec-change hook as installed"

    dead = _dead_hook_error(hook_target, specs_path_str)
    if dead:
        return dead

    # If there's an existing post-commit hook, chain ours after it
    if hook_target.exists():
        existing = hook_target.read_text(encoding="utf-8")
        marker = "# maestro:spec-change-hook"  # legacy: pre-rebrand reference
        if marker in existing:
            # Already installed, update in place
            import re

            pattern = rf"{re.escape(marker)}:begin.*?{re.escape(marker)}:end"
            hook_call = _spec_hook_call_block(hook_source, marker)
            if re.search(pattern, existing, re.DOTALL):
                updated = re.sub(pattern, hook_call, existing, flags=re.DOTALL)
            else:
                updated = existing  # marker present but not in begin/end format, skip
            hook_target.write_text(updated, encoding="utf-8")
            return f"Updated spec-change hook in {specs_path_str}/.git/hooks/post-commit"
        else:
            # Append our hook call
            hook_call = _spec_hook_call_block(hook_source, marker)
            with open(hook_target, "a", encoding="utf-8") as f:
                f.write("\n" + hook_call + "\n")
            return f"Appended spec-change hook to existing {specs_path_str}/.git/hooks/post-commit"
    else:
        # Create new post-commit hook
        marker = "# maestro:spec-change-hook"  # legacy: pre-rebrand reference
        hook_call = _spec_hook_call_block(hook_source, marker)
        content = f"#!/usr/bin/env bash\nset -euo pipefail\n\n{hook_call}\n"
        hook_target.write_text(content, encoding="utf-8")
        # Make executable on Unix
        try:
            hook_target.chmod(0o755)
        except OSError:
            pass
        return f"Installed spec-change hook in {specs_path_str}/.git/hooks/post-commit"


def _spec_hook_call_block(hook_source: Path, marker: str) -> str:
    """Build the bash block that calls our spec-change hook."""
    # Use portable path: resolve relative to the hook location at runtime
    source_posix = hook_source.as_posix()
    return f"""{marker}:begin
# Maestro: notify agents when specs change  # legacy: pre-rebrand reference
if [ -f "{source_posix}" ]; then
    bash "{source_posix}" || true
fi
{marker}:end"""


def install_repo_post_commit_hooks(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Install post-commit hook in all non-specs repos to notify bus on commits.

    Returns list of status messages.
    """
    results: list[str] = []
    specs_path = config.get("specs", {}).get("path", "")
    hook_source = _find_plugin_script("scripts/post-commit-hook.sh")

    if hook_source is None:
        results.append("ERROR: post-commit-hook.sh not found (looked in package + dev tree)")
        return results

    error, warning = _inert_hook_error(hook_source)
    if warning:
        results.append(warning)
    if error:
        results.append(error)
        results.append(
            "ERROR: refusing to report post-commit hooks as installed — they would be inert"
        )
        return results

    for repo in config["repos"]:
        repo_path_str = repo["path"]
        # Skip the specs repo — it has its own spec-change-hook
        if specs_path and repo_path_str.rstrip("/") == specs_path.rstrip("/"):
            continue

        repo_dir = project_root / repo_path_str
        if not repo_dir.is_dir():
            continue

        git_dir = repo_dir / ".git"
        if not git_dir.is_dir():
            continue

        hooks_dir = git_dir / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        hook_target = hooks_dir / "post-commit"
        dead = _dead_hook_error(hook_target, repo["name"])
        if dead:
            results.append(dead)
            continue
        marker = "# maestro:post-commit-hook"  # legacy: pre-rebrand reference
        hook_call = _repo_hook_call_block(hook_source, marker)

        if hook_target.exists():
            existing = hook_target.read_text(encoding="utf-8")
            if marker in existing:
                # Already installed, update in place
                import re

                pattern = rf"{re.escape(marker)}:begin.*?{re.escape(marker)}:end"
                if re.search(pattern, existing, re.DOTALL):
                    updated = re.sub(pattern, hook_call, existing, flags=re.DOTALL)
                    hook_target.write_text(updated, encoding="utf-8")
                    results.append(f"Updated post-commit hook in {repo['name']}")
                # else: marker present but not in begin/end format, skip
            else:
                # Append our hook call
                with open(hook_target, "a", encoding="utf-8") as f:
                    f.write("\n" + hook_call + "\n")
                results.append(
                    f"Appended post-commit hook to existing {repo['name']}/.git/hooks/post-commit"
                )
        else:
            content = f"#!/usr/bin/env bash\nset -euo pipefail\n\n{hook_call}\n"
            hook_target.write_text(content, encoding="utf-8")
            try:
                hook_target.chmod(0o755)
            except OSError:
                pass
            results.append(f"Installed post-commit hook in {repo['name']}")

    return results


def _repo_hook_call_block(hook_source: Path, marker: str) -> str:
    """Build the bash block that calls the repo post-commit hook."""
    source_posix = hook_source.as_posix()
    return f"""{marker}:begin
# Maestro: notify bus on commits (triggers observer reviews)  # legacy: pre-rebrand reference
if [ -f "{source_posix}" ]; then
    bash "{source_posix}" || true
fi
{marker}:end"""


def install_pre_commit_hooks(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Install pre-commit hooks in all repos for branch protection.

    Blocks commits to protected branches (main/master/develop) and
    warns about non-standard branch naming.
    """
    results: list[str] = []
    hook_source = _find_plugin_script("scripts/check-branch.sh")

    if hook_source is None:
        results.append("ERROR: check-branch.sh not found (looked in package + dev tree)")
        return results

    error, warning = _inert_hook_error(hook_source)
    if warning:
        results.append(warning)
    if error:
        results.append(error)
        results.append(
            "ERROR: refusing to report pre-commit hooks as installed — they would be inert"
        )
        return results

    source_posix = hook_source.as_posix()
    marker = "# maestro:pre-commit-hook"  # legacy: pre-rebrand reference
    # Critical: exit $? propagates failure (blocks commit), unlike post-commit which uses || true
    hook_call = f"""{marker}:begin
# Maestro: enforce branch naming and protected branches  # legacy: pre-rebrand reference
if [ -f "{source_posix}" ]; then
    bash "{source_posix}"
    _maestro_rc=$?
    if [ "$_maestro_rc" -ne 0 ]; then exit $_maestro_rc; fi
fi
{marker}:end"""

    for repo in config["repos"]:
        repo_dir = project_root / repo["path"]
        if not repo_dir.is_dir():
            continue

        git_dir = repo_dir / ".git"
        if not git_dir.is_dir():
            continue

        hooks_dir = git_dir / "hooks"
        hooks_dir.mkdir(parents=True, exist_ok=True)

        hook_target = hooks_dir / "pre-commit"
        dead = _dead_hook_error(hook_target, repo["name"])
        if dead:
            results.append(dead)
            continue

        if hook_target.exists():
            existing = hook_target.read_text(encoding="utf-8")
            if marker in existing:
                import re

                pattern = rf"{re.escape(marker)}:begin.*?{re.escape(marker)}:end"
                if re.search(pattern, existing, re.DOTALL):
                    updated = re.sub(pattern, hook_call, existing, flags=re.DOTALL)
                    hook_target.write_text(updated, encoding="utf-8")
                    results.append(f"Updated pre-commit hook in {repo['name']}")
            else:
                with open(hook_target, "a", encoding="utf-8") as f:
                    f.write("\n" + hook_call + "\n")
                results.append(f"Appended pre-commit hook in {repo['name']}")
        else:
            content = f"#!/usr/bin/env bash\nset -euo pipefail\n\n{hook_call}\n"
            hook_target.write_text(content, encoding="utf-8")
            try:
                hook_target.chmod(0o755)
            except OSError:
                pass
            results.append(f"Installed pre-commit hook in {repo['name']}")

    return results


#: The git hooks that carry the spec lifecycle gates in a specs repo.
_LIFECYCLE_EVENTS = ("pre-commit", "pre-merge-commit", "pre-push", "post-merge")
_LIFECYCLE_MARKER = "# maestro:spec-lifecycle-hook"  # legacy: pre-rebrand reference
_POSIX_SHELL_SHEBANG = re.compile(r"^#!.*[/ ](?:ba|da|z|k)?sh(?:[ \t]|$)")


def _lifecycle_hook_block(event: str, script: Path, root: Path) -> str:
    """The POSIX-sh block one hook runs. Safe ahead of any user code."""
    python = Path(sys.executable).as_posix()
    otaman = shutil.which("otaman")
    baked = f" --otaman {shlex.quote(Path(otaman).as_posix())}" if otaman else ""
    call = (
        f'"$_otm_py" {shlex.quote(script.as_posix())} {event} '
        f"--root {shlex.quote(root.as_posix())}{baked}"
    )
    # pre-push reads the pushed refs from stdin, and so may the user's own hook.
    if event == "pre-push":
        run = f"""    _otm_in=$(cat)
    printf '%s\\n' "$_otm_in" | {call} -- "$@" || exit 1
    exec 0<<_OTM_REFS
$_otm_in
_OTM_REFS"""
    else:
        run = f'    {call} -- "$@" || exit 1'
    platform = shlex.quote((root / "platform.yaml").as_posix())
    refuse = (
        ""
        if event == "post-merge"
        else f"""
    if grep -Eq "(enforcement|merge|archive):[[:space:]]*['\\"]?block" {platform}; then
        echo "[otaman spec gate] REFUSED, because spec_policy.enforcement is 'block'." >&2
        exit 1
    fi"""
    )
    return f"""{_LIFECYCLE_MARKER}:begin
# Otaman: spec lifecycle gates run on the git act itself.
_otm_py={shlex.quote(python)}
command -v "$_otm_py" >/dev/null 2>&1 || _otm_py=python3
if [ -f {shlex.quote(script.as_posix())} ] && command -v "$_otm_py" >/dev/null 2>&1; then
{run}
else
    echo "[otaman spec gate] NOT CHECKED: the hook script or python is missing." >&2{refuse}
fi
{_LIFECYCLE_MARKER}:end"""


def _write_lifecycle_hook(hook: Path, block: str) -> str:
    """Put *block* into *hook*, keeping whatever the user already had running.

    The block goes FIRST: a user hook that ends in ``exit 0`` would otherwise
    never reach it. Returns what was done.
    """
    shebang = "#!/usr/bin/env bash"
    done = "Installed"
    chain = ""
    if hook.exists():
        try:
            existing = hook.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            existing = ""
        if _LIFECYCLE_MARKER in existing:
            pattern = rf"{_LIFECYCLE_MARKER}:begin.*?{_LIFECYCLE_MARKER}:end"
            updated = re.sub(pattern, lambda _: block, existing, flags=re.DOTALL)
            hook.write_text(updated, encoding="utf-8")
            hook.chmod(0o755)
            return "Updated"
        lines = existing.split("\n", 1)
        if os.name != "nt" and not os.access(hook, os.X_OK):
            # git was not running it; making it run now would be a change.
            kept = hook.with_name(f"{hook.name}.disabled")
            hook.rename(kept)
            done = f"Installed (kept the inactive hook as {kept.name})"
        elif _POSIX_SHELL_SHEBANG.match(lines[0]):
            rest = lines[1] if len(lines) > 1 else ""
            hook.write_text(f"{lines[0]}\n{block}\n{rest}", encoding="utf-8")
            return "Added to the existing"
        else:
            kept = hook.with_name(f"{hook.name}.otaman-chained")
            hook.rename(kept)
            chain = f'"$(dirname "$0")/{kept.name}" "$@"\n'
            done = f"Installed (your hook still runs, as {kept.name})"
    hook.write_text(f"{shebang}\n{block}\n{chain}", encoding="utf-8")
    hook.chmod(0o755)
    return done


def install_spec_lifecycle_hooks(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Run the merge and archive gates on the git act, with no CI (D2).

    Installed whatever the enforcement mode: the gate itself applies it.
    """
    specs_path = (config.get("specs") or {}).get("path")
    if not specs_path:
        return []
    specs_dir = project_root / specs_path
    if not (specs_dir / ".git").exists():
        return [f"WARNING: {specs_path} is not a git repo — spec lifecycle gates NOT installed"]
    script = _find_plugin_script("scripts/spec-lifecycle-hook.py")
    if script is None:
        return ["ERROR: spec-lifecycle-hook.py not found — spec lifecycle gates NOT installed"]

    def git_out(*args: str) -> str:
        return subprocess.run(
            ["git", "-C", str(specs_dir), *args], capture_output=True, text=True
        ).stdout.strip()

    common = git_out("rev-parse", "--git-common-dir")
    if not common:
        return [f"ERROR: git cannot read {specs_path} — spec lifecycle gates NOT installed"]
    hooks_dir = (specs_dir / common / "hooks").resolve()
    configured = git_out("config", "--get", "core.hooksPath")
    if configured and (specs_dir / Path(configured).expanduser()).resolve() != hooks_dir:
        return [
            f"ERROR: {specs_path} sets core.hooksPath={configured}, so hooks in .git/hooks "
            "never run — spec lifecycle gates NOT installed"
        ]
    hooks_dir.mkdir(parents=True, exist_ok=True)

    results = []
    for event in _LIFECYCLE_EVENTS:
        dead = _dead_hook_error(hooks_dir / event, specs_path)
        if dead:
            results.append(dead)
            continue
        block = _lifecycle_hook_block(event, script.resolve(), project_root.resolve())
        done = _write_lifecycle_hook(hooks_dir / event, block)
        results.append(f"{done} {event} spec lifecycle gate in {specs_path}")
    return results + _set_gate_git_config(specs_dir, specs_path)


def _set_gate_git_config(specs_dir: Path, specs_path: str) -> list[str]:
    """Stop a plain merge from fast-forwarding past the gate, keeping user values."""
    results = []
    for key, wanted, lost in spec_gate_git_config.SETTINGS:
        current = spec_gate_git_config.local_value(specs_dir, key)
        if current is None:
            if spec_gate_git_config.set_local(specs_dir, key, wanted):
                results.append(f"Set {key}={wanted} in {specs_path}")
            else:
                results.append(f"ERROR: could not set {key}={wanted} in {specs_path} — {lost}")
        elif not spec_gate_git_config.matches(current, wanted):
            results.append(
                f"WARNING: {specs_path} already sets {key}={current}; kept. So {lost}. "
                f"To change it: git -C {specs_path} config {key} {wanted}"
            )
    return results


def _is_plugin_repo(repo_dir: Path) -> bool:
    """True if repo_dir is the otaman-plugin repo itself.

    Checked via the on-disk .claude-plugin/plugin.json marker (name ==
    "otaman"), not via __file__ path math — the latter reflects whichever
    install of otaman_plugin is currently executing, which need not be the
    dev checkout being configured.
    """
    plugin_json = repo_dir / ".claude-plugin" / "plugin.json"
    if not plugin_json.is_file():
        return False
    try:
        return json.loads(plugin_json.read_text(encoding="utf-8")).get("name") == "otaman"
    except (json.JSONDecodeError, OSError):
        return False


def install_mcp_config(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Write .mcp.json in each repo so MCP tools are available.

    When the plugin is installed from the catalog, Claude Code auto-discovers
    MCP servers via ${CLAUDE_PLUGIN_ROOT} in the plugin's .mcp.json — no
    per-repo config needed. This function is only needed for local development
    (--plugin-dir) where the plugin path isn't managed by Claude Code.

    Writes absolute-Python invocations:

        "otaman-bus": {
            "command": "<sys.executable>",
            "args": ["-m", "otaman_plugin.servers.bus_server"],
            ...
        }

    The absolute path captures the Python interpreter that has otaman_plugin
    installed at init time — typically the operator's pipx venv. This is
    stable across cwds (claude reads .mcp.json from cwd; relative paths
    broke when sessions launched from a different directory) and doesn't
    depend on a shell wrapper. Replaces an earlier
    `bash run-server.sh <module>.py` pattern that relied on per-repo
    relative-path math + the wrapper's own Python-resolution heuristics —
    both of which produced "2 MCP servers failed" symptoms when the venv
    layout didn't match the wrapper's expectations (e.g. when the otaman
    install is via pipx, not a repo-local .venv).
    """
    results: list[str] = []

    # Skip if plugin is catalog-installed (CLAUDE_PLUGIN_ROOT is set by Claude Code)
    # In that case, the plugin's own .mcp.json with ${CLAUDE_PLUGIN_ROOT} works natively.
    if os.environ.get("CLAUDE_PLUGIN_ROOT") and not os.environ.get("OTAMAN_FORCE_MCP_INSTALL"):
        results.append("Skipping .mcp.json install (plugin loaded from catalog)")
        return results

    # The Python interpreter that's currently running otaman init — i.e. the
    # one that has otaman_plugin importable. Captured as an absolute path so
    # `.mcp.json` works regardless of the agent's cwd.
    py_exe = sys.executable

    # Pre-flight: confirm otaman_plugin is actually importable from this
    # interpreter. If not, writing .mcp.json with this path would produce
    # immediately-failing MCPs. Don't fail init — emit a warning + skip.
    try:
        import otaman_plugin  # noqa: F401
    except ImportError:
        results.append(
            f"WARNING: otaman_plugin not importable from {py_exe}; "
            f"skipping .mcp.json generation. Install otaman-plugin into "
            f"the same venv as otaman-cli."
        )
        return results

    for repo in config["repos"]:
        repo_dir = (project_root / repo["path"]).resolve()
        if not repo_dir.is_dir():
            continue

        # Skip the plugin's own repo: it ships its own canonical .mcp.json with
        # ${CLAUDE_PLUGIN_ROOT} paths (loaded when Claude Code reads it as a
        # plugin config via --plugin-dir / catalog). Overwriting it with the
        # absolute-Python form would break the plugin-context load.
        #
        # Identified by the on-disk .claude-plugin/plugin.json marker rather
        # than by comparing __file__-derived paths: __file__ resolves to
        # whichever install of otaman_plugin is executing `otaman init`
        # (often a pipx venv), which is commonly a *different* path than the
        # dev git checkout being configured here. Comparing those paths
        # silently failed to skip in that setup and overwrote the plugin's
        # own canonical .mcp.json.
        if _is_plugin_repo(repo_dir):
            results.append(f"{repo['name']}: skipped (plugin repo ships its own .mcp.json)")
            continue

        mcp_config = {
            "mcpServers": {
                "otaman-bus": {
                    "command": py_exe,
                    "args": ["-m", "otaman_plugin.servers.bus_server"],
                    "env": {"PYTHONUNBUFFERED": "1"},
                },
                "otaman-estimation": {
                    "command": py_exe,
                    "args": ["-m", "otaman_plugin.servers.estimation_server"],
                    "env": {"PYTHONUNBUFFERED": "1"},
                },
            }
        }

        mcp_path = repo_dir / ".mcp.json"

        # Check if .mcp.json exists with non-otaman servers — preserve them
        existing_servers: dict[str, Any] = {}
        if mcp_path.exists():
            try:
                with open(mcp_path, encoding="utf-8") as f:
                    existing = json.load(f)
                existing_servers = existing.get("mcpServers", {})
            except (json.JSONDecodeError, OSError):
                pass

        # Merge: keep existing non-otaman servers, add/update both otaman
        # servers. Drop legacy maestro-* keys from prior pre-rebrand inits.  # legacy: pre-rebrand reference
        LEGACY = {"maestro-bus", "maestro-estimation"}  # legacy: pre-rebrand reference
        merged = {k: v for k, v in existing_servers.items() if k not in LEGACY}
        merged["otaman-bus"] = mcp_config["mcpServers"]["otaman-bus"]
        merged["otaman-estimation"] = mcp_config["mcpServers"]["otaman-estimation"]

        _backup_existing(mcp_path)
        with open(mcp_path, "w", encoding="utf-8") as f:
            json.dump({"mcpServers": merged}, f, indent=2)
            f.write("\n")

        if existing_servers:
            results.append(f"{repo['name']}: updated .mcp.json (merged with existing)")
        else:
            results.append(f"{repo['name']}: created .mcp.json")

    return results


def generate_repo_settings(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Create or update .claude/settings.local.json with maestro permissions.  # legacy: pre-rebrand reference

    Adds safe read-only permissions so agents aren't prompted for common bus ops.
    Preserves any existing permissions the user has already configured.
    """
    results: list[str] = []

    # Common safe permission patterns (read-only bus ops + git + maestro CLI).  # legacy: pre-rebrand reference
    # The maestro CLI entries are what /otaman:check and friends rely on after  # legacy: pre-rebrand reference
    # the 2026-04-29 shift to bash-driven hot-path commands (see CLAUDE.md).
    maestro_permissions = [
        "Bash(git log:*)",
        "Bash(git status:*)",
        "Bash(git diff:*)",
        "Bash(git branch:*)",
        "Bash(git checkout:*)",
        "Bash(git add:*)",
        # otaman + maestro (legacy alias) — wildcards cover all subcommands  # legacy: pre-rebrand reference
        # without enumerating each. Both bare-name + full-path forms because
        # Claude Code matches against literal command-prefix.
        "Bash(otaman:*)",
        "Bash(maestro:*)",  # legacy: pre-rebrand reference
        "Bash(/home/*/.local/bin/otaman:*)",
        "Bash(/home/*/.local/bin/maestro:*)",  # legacy: pre-rebrand reference
        "Bash(/usr/local/bin/otaman:*)",
        "Bash(/usr/local/bin/maestro:*)",  # legacy: pre-rebrand reference
    ]

    for repo in config["repos"]:
        repo_dir = project_root / repo["path"]
        if not repo_dir.is_dir():
            continue

        claude_dir = repo_dir / ".claude"
        claude_dir.mkdir(parents=True, exist_ok=True)

        settings_path = claude_dir / "settings.local.json"
        existing: dict[str, Any] = {}

        if settings_path.exists():
            try:
                with open(settings_path, encoding="utf-8") as f:
                    existing = json.load(f)
            except (json.JSONDecodeError, OSError):
                existing = {}

        perms = existing.setdefault("permissions", {})
        allow_list: list[str] = perms.get("allow", [])

        added = 0
        for perm in maestro_permissions:
            if perm not in allow_list:
                allow_list.append(perm)
                added += 1

        if added > 0:
            perms["allow"] = allow_list
            existing["permissions"] = perms
            _backup_existing(settings_path)
            with open(settings_path, "w", encoding="utf-8") as f:
                json.dump(existing, f, indent=2)
                f.write("\n")
            results.append(
                f"{repo['name']}: added {added} permission(s) to .claude/settings.local.json"
            )

    return results


def install_maestro_markers(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Write .maestro marker files in each managed repo pointing back to the maestro folder.  # legacy: pre-rebrand reference

    Also ensures each repo's .gitignore lists the generator's local-only
    files — the .otaman marker and CLAUDE.local.md — so adopting the
    orchestration mechanism needs no manual .gitignore edit.
    Returns list of status messages.
    """
    results: list[str] = []
    expected_account = (config.get("account") or "").strip() or None
    for repo in config["repos"]:
        repo_dir = (project_root / repo["path"]).resolve()
        if not repo_dir.is_dir():
            results.append(
                f"WARNING: Repo not found: {repo['path']}, skipping .maestro marker"  # legacy: pre-rebrand reference
            )
            continue

        # Compute relative path from repo to maestro folder  # legacy: pre-rebrand reference
        try:
            rel = os.path.relpath(project_root.resolve(), repo_dir)
            rel_posix = Path(rel).as_posix()
        except ValueError:
            rel_posix = project_root.resolve().as_posix()

        # Write .maestro marker  # legacy: pre-rebrand reference
        marker = repo_dir / ".otaman"
        # Preserve the `agent:` identity field an existing marker may carry —
        # a plain rewrite destroyed it fleet-wide (landing-agent evidence,
        # msg 20260816T215216).
        existing_agent = ""
        if marker.exists():
            for line in marker.read_text(encoding="utf-8").splitlines():
                if line.startswith("agent:"):
                    existing_agent = line.split(":", 1)[1].strip()
                    break
        lines = [
            "# Path to maestro folder (relative to this repo root)",  # legacy: pre-rebrand reference
            "# Written by maestro init — do not edit manually",  # legacy: pre-rebrand reference
            rel_posix,
        ]
        if existing_agent:
            lines.append(f"agent: {existing_agent}")
        if expected_account:
            lines.append(f"expected_account: {expected_account}")
        marker.write_text("\n".join(lines) + "\n", encoding="utf-8")
        if expected_account:
            results.append(
                f"Marker: {repo['name']}/.otaman -> {rel_posix} "
                f"(expected_account={expected_account})"
            )
        else:
            results.append(f"Marker: {repo['name']}/.otaman -> {rel_posix}")

        # Ensure the local-only files the generator writes are gitignored:
        # the .otaman marker AND CLAUDE.local.md (the private orchestration
        # rules). Auto-adding CLAUDE.local.md here is what makes it safe for
        # a repo to adopt the mechanism just by running init — no manual
        # .gitignore edit, no window where the private file is committable.
        gitignore = repo_dir / ".gitignore"
        wanted = [
            ("# Otaman marker file (local pointer to otaman workspace)", ".otaman"),
            (
                "# Local-only orchestration rules written by `otaman init` (gitignored, never committed)",
                "CLAUDE.local.md",
            ),
        ]
        content = gitignore.read_text(encoding="utf-8") if gitignore.exists() else ""
        present = set(content.splitlines())
        missing = [(comment, entry) for comment, entry in wanted if entry not in present]
        if missing:
            with open(gitignore, "a", encoding="utf-8") as f:
                if content and not content.endswith("\n"):
                    f.write("\n")
                for comment, entry in missing:
                    f.write(f"\n{comment}\n{entry}\n")
            added = ", ".join(entry for _, entry in missing)
            verb = "Updated" if content else "Created"
            results.append(f"{verb}: {repo['name']}/.gitignore (added {added})")

    return results


def install_secrets_infra(project_root: Path, config: dict[str, Any]) -> list[str]:
    """Ensure .otaman/ runtime dir, secrets.env.example stub, and gitignore entry.

    The maestro folder houses ``.otaman/secrets.env`` for local secret storage  # legacy: pre-rebrand reference
    (gitignored, mode 0600). The ``.example`` stub is committed and documents
    the expected keys.
    """
    results: list[str] = []
    runtime_dir = project_root / ".otaman"
    if runtime_dir.exists() and not runtime_dir.is_dir():
        # A file-shape `.otaman` marker occupies this path (both marker
        # shapes are live in the fleet). `mkdir(exist_ok=True)` only
        # tolerates an existing *directory*, so a file here crashed with
        # FileExistsError and blocked init --update. Skip the .otaman/
        # runtime dir + secrets stub gracefully — the load-bearing
        # CLAUDE.local.md generation happens elsewhere and is unaffected.
        # (cli-agent 20260818T210201.)
        results.append(
            f"WARNING: {runtime_dir} is a file-shape marker, not a runtime "
            "directory — skipping .otaman/ secrets-infra setup"
        )
        return results
    runtime_dir.mkdir(exist_ok=True)

    # Emit .otaman/secrets.env.example if absent. Don't clobber existing stubs
    # — the user may have added project-specific keys.
    example_path = runtime_dir / "secrets.env.example"
    if not example_path.exists():
        example_path.write_text(
            "# .otaman/secrets.env.example — template for maestro secrets\n"  # legacy: pre-rebrand reference
            "#\n"
            "# Copy to .otaman/secrets.env and fill in real values.\n"
            "# The real file is gitignored — NEVER commit populated secrets.\n"
            "#\n"
            "# Secrets are also resolvable via process env or OS keychain; see\n"
            "# scripts/_secrets.py for the full source chain.\n"
            "#\n"
            "# --- Telegram bridge (Phase T2+) ---\n"
            "# OTAMAN_TG_BOT_PERSONAL=\n"
            "# OTAMAN_TG_BOT_RISEAPPS=\n"
            "#\n"
            "# --- Git host / PM tool PATs (backlog) ---\n"
            "# OTAMAN_GITHUB_PAT=\n"
            "# OTAMAN_LINEAR_PAT=\n",
            encoding="utf-8",
        )
        results.append("Created: .otaman/secrets.env.example")

    # If a real secrets.env exists, enforce 0600 on POSIX. Windows best-effort.
    secrets_path = runtime_dir / "secrets.env"
    if secrets_path.is_file() and os.name == "posix":
        try:
            secrets_path.chmod(0o600)
        except OSError:
            pass

    # Ensure maestro folder's .gitignore covers .otaman/secrets.env.  # legacy: pre-rebrand reference
    # Also include .otaman/bridge-*.endpoint and .otaman/afk which show up
    # in later phases — cheap to preempt now.
    entries_needed = [
        ".otaman/secrets.env",
        ".otaman/bridge-*.endpoint",
        ".otaman/afk",
    ]
    gitignore = project_root / ".gitignore"
    if gitignore.exists():
        existing_lines = {ln.strip() for ln in gitignore.read_text(encoding="utf-8").splitlines()}
        missing = [e for e in entries_needed if e not in existing_lines]
        if missing:
            with open(gitignore, "a", encoding="utf-8") as f:
                existing = gitignore.read_text(encoding="utf-8")
                if existing and not existing.endswith("\n"):
                    f.write("\n")
                f.write(
                    "\n# Maestro runtime state (secrets, bridge sockets, AFK flag)\n"  # legacy: pre-rebrand reference
                )
                for e in missing:
                    f.write(f"{e}\n")
            results.append(f"Updated: .gitignore (+{len(missing)} entries for .otaman/ runtime)")
    else:
        gitignore.write_text(
            "# Maestro runtime state (secrets, bridge sockets, AFK flag)\n"  # legacy: pre-rebrand reference
            + "\n".join(entries_needed)
            + "\n",
            encoding="utf-8",
        )
        results.append(
            "Created: .gitignore (maestro runtime entries)"  # legacy: pre-rebrand reference
        )

    return results


def install_policy_files(project_root: Path, config: dict[str, Any]) -> list[str]:
    """policy-engine: materialize missing ``policy/index.yaml`` and shipped
    ``policy/<pack>/standard.yaml`` files. NEVER overwrites an existing
    policy file — CTO edits are canon, not generator output (design D1);
    only an ABSENT file gets the shipped default written.

    Guarded: an older/absent ``otaman_core.policy`` degrades to a no-op
    (empty result), the same convention as this file's other
    optional-core-feature installers (connections, acting-lock).
    """
    results: list[str] = []
    try:
        import yaml as _yaml
        from otaman_core.policy import (
            load_policy_index,
            policy_dir,
            shipped_index,
            shipped_standard,
        )

        pdir = policy_dir(project_root)
        index_path = pdir / "index.yaml"
        if index_path.exists():
            pack_names = list(load_policy_index(project_root).packs)
        else:
            pdir.mkdir(parents=True, exist_ok=True)
            index = shipped_index()
            index_doc: dict[str, Any] = {
                "schema_version": index.schema_version,
                "packs": {
                    name: {"narrow_only": sorted(spec.narrow_only)}
                    for name, spec in index.packs.items()
                },
            }
            index_path.write_text(_yaml.safe_dump(index_doc, sort_keys=False), encoding="utf-8")
            results.append("Created: policy/index.yaml")
            pack_names = list(index.packs)

        git_standards = config.get("standards", {})
        git_standards = git_standards.get("git", {}) if isinstance(git_standards, dict) else {}

        for pack in pack_names:
            standard_path = pdir / pack / "standard.yaml"
            if standard_path.exists():
                continue
            try:
                policy = shipped_standard(pack)
            except Exception:
                continue  # no shipped standard for this pack (yet)
            rules = dict(policy.rules)
            if pack == "git" and isinstance(git_standards, dict):
                # D8 migration: absorb standards.git.{branching,environments,
                # merge_policy} as pack content (JTBD-45) instead of shipping
                # the None placeholders verbatim.
                for key in ("branching", "environments", "merge_policy"):
                    if key in git_standards:
                        rules[key] = git_standards[key]
            standard_path.parent.mkdir(parents=True, exist_ok=True)
            policy_doc = {"pack": policy.pack, "name": policy.name, "rules": rules}
            standard_path.write_text(_yaml.safe_dump(policy_doc, sort_keys=False), encoding="utf-8")
            results.append(f"Created: policy/{pack}/standard.yaml")
    except Exception:
        return results
    return results


_GIT_REMOTE_ORG_RE = re.compile(
    r"^(?:git@[^:]+:|https?://[^/]+/|ssh://[^/]+/)?([^/]+)/[^/]+?(?:\.git)?$"
)


def _github_org_from_remote(remote: str) -> str | None:
    """Extract the GitHub org/owner segment from a repo's `remote:` URL —
    e.g. ``git@github.com:inprimex/otaman-core.git`` -> ``inprimex``.

    This is deliberately the GitHub ORG, not platform.yaml's per-repo
    `owner:` field (an internal agent/human identity, not a GitHub
    account) — there is no distinct GitHub account per agent; every repo
    in this fleet is pushed under the same org/account. Matches the one
    real precedent in this org (otaman-core/.github/CODEOWNERS: `* @inprimex`).
    """
    match = _GIT_REMOTE_ORG_RE.match(remote.strip())
    return match.group(1) if match else None


def install_codeowners_files(project_root: Path, config: dict[str, Any]) -> list[str]:
    """policy-engine 2.2: materialize a minimal `.github/CODEOWNERS` for each
    repo whose EFFECTIVE git policy requires owner admission
    (``owner_admission_required`` / ``agents_merge_human_owned_branch_forbidden``),
    default-branch owner only (`* @org`) — never overwrites an existing file
    (D1 generate-and-diff; a repo's own CODEOWNERS, once present, is canon).

    Deliberately does NOT attempt to express per-branch/per-agent owner
    identity here — GitHub CODEOWNERS gates by file path, not by branch,
    so ad-hoc-branch ownership stays the cli merge guard's job (2.1). See
    the amended policy-pack-git spec delta (spec-agent design check,
    2026-09-01): CODEOWNERS = repo-level default-branch owner only.

    Skipped (no-op) for a repo with no `remote:` (nothing to resolve an
    org from) or whose effective policy doesn't require it. Guarded: an
    older/absent ``otaman_core.policy`` degrades to a no-op, same
    convention as this file's other optional-core-feature installers.
    """
    results: list[str] = []
    try:
        from otaman_core.policy import effective_policy
    except Exception:
        return results

    for repo in config.get("repos", []):
        try:
            remote = repo.get("remote")
            if not remote:
                continue
            org = _github_org_from_remote(remote)
            if not org:
                continue

            repo_dir = (project_root / repo["path"]).resolve()
            if not repo_dir.is_dir():
                continue
            codeowners_path = repo_dir / ".github" / "CODEOWNERS"
            if codeowners_path.exists():
                continue

            effective, _violations = effective_policy(
                project_root, config, "git", repo=repo["name"]
            )
            rules = effective.rules
            if not (
                rules.get("owner_admission_required")
                or rules.get("agents_merge_human_owned_branch_forbidden")
            ):
                continue

            content = (
                f"# Generated by otaman-plugin (policy-engine 2.2). NOT overwritten on\n"
                f"# subsequent `init --update` runs once this file exists — edit freely.\n"
                f"#\n"
                f"# Default owner for everything in the repo — repo-level, default-branch\n"
                f"# only. Per-branch/per-agent owner identity is enforced separately by\n"
                f"# `otaman policy check-merge` (policy-engine 2.1), not expressible here.\n"
                f"*       @{org}\n"
            )
            codeowners_path.parent.mkdir(parents=True, exist_ok=True)
            codeowners_path.write_text(content, encoding="utf-8")
            results.append(f"Created: {repo['name']}/.github/CODEOWNERS")
        except Exception:
            continue
    return results


#: knowledge-v2 3.1 — how many index lines a generated instruction set carries.
#: The point of the index is that context cost stays FLAT as the corpus grows,
#: so there has to be a ceiling; the point of stating overflow is that a
#: silently-truncated index is indistinguishable from a small one.
KNOWLEDGE_INDEX_LINE_BUDGET = 40


def _knowledge_partitions(config: dict[str, Any]) -> dict[str, str]:
    """``{function: owner}`` from ``program.processes.knowledge.partitions``."""
    processes = (config.get("program") or {}).get("processes") or {}
    knowledge = processes.get("knowledge") or {}
    parts = knowledge.get("partitions") or {}
    return {str(k): str(v) for k, v in parts.items() if v} if isinstance(parts, dict) else {}


def _render_knowledge_partitions_section(
    project_root: Path, config: dict[str, Any], agent: str
) -> str:
    """The per-agent knowledge index: partitions this agent owns, plus the
    active index lines for them, within a stated budget.

    Scoping is the whole feature. An agent bound to `development` carries that
    partition's lines and nothing else, so a hundred new strategy entries cost
    it nothing — that is what keeps context flat as the corpus grows (SOL-902).

    Rendered empty when the program declares no partitions: a program that has
    not adopted knowledge-v2 should not grow a section about it.
    """
    partitions = _knowledge_partitions(config)
    if not partitions:
        return ""

    try:
        from otaman_core.knowledge import (
            FUNCTIONS,
            KNOWLEDGE_DIRNAME,
            active_entries,
            in_partition,
            index_line,
            is_amended,
            load_entries,
        )
    except Exception:
        # Older core without knowledge-v2: say the index was not rendered
        # rather than emit an empty one that reads as "nothing recorded".
        return (
            "\n### Knowledge partitions\n\n"
            "This program declares knowledge partitions, but the installed "
            "otaman-core has no knowledge-v2 index reader, so the index below "
            "was **not rendered**. That is 'not shown', not 'nothing recorded'.\n"
        )

    owned = sorted(fn for fn, owner in partitions.items() if owner == agent)
    unowned = sorted(fn for fn in FUNCTIONS if fn not in partitions)

    lines = ["", "### Knowledge partitions", ""]
    if owned:
        lines.append(
            f"You **own** {', '.join(f'`{f}`' for f in owned)}. Any agent reads any "
            f"partition; only its owner writes to it and authors its index line. "
            f"To contribute to a partition you do not own, send the entry to its "
            f"owner on the bus — do not write it yourself."
        )
    else:
        lines.append(
            "You own **no** knowledge partition. You may read every partition; "
            "to contribute, send the entry to the owning agent on the bus."
        )
    lines.append("")
    lines.append("| partition | owner |")
    lines.append("|---|---|")
    for fn in sorted(partitions):
        mark = " **(you)**" if partitions[fn] == agent else ""
        lines.append(f"| `{fn}` | {partitions[fn]}{mark} |")
    for fn in unowned:
        # Carried explicitly, never omitted: a partition missing from the table
        # reads as one that does not exist, and the next agent re-derives that
        # it is unowned instead of being told.
        lines.append(f"| `{fn}` | _unowned — nobody writes here yet_ |")
    lines.append("")

    if not owned:
        return "\n".join(lines) + "\n"

    entries = load_entries(project_root / ".agents" / KNOWLEDGE_DIRNAME)
    scoped: list[Any] = []
    for fn in owned:
        scoped.extend(in_partition(active_entries(entries), fn))
    scoped.sort(key=lambda e: e.stem)

    lines.append(f"**Your index** ({len(scoped)} active in your partition(s)):")
    lines.append("")
    if not scoped:
        lines.append("_No active entries yet. This is an empty index, not a missing one._")
    else:
        shown = scoped[:KNOWLEDGE_INDEX_LINE_BUDGET]
        lines.append("```")
        for e in shown:
            lines.append(index_line(e, amended=is_amended(e, entries)))
        lines.append("```")
        if len(scoped) > len(shown):
            lines.append("")
            lines.append(
                f"**{len(scoped) - len(shown)} more not shown** (budget "
                f"{KNOWLEDGE_INDEX_LINE_BUDGET} lines). Run "
                f"`otaman knowledge list` for the full index — this is truncated, "
                f"not complete."
            )
    lines.append("")
    lines.append("Read a full entry with `otaman knowledge show <substring>`.")
    return "\n".join(lines) + "\n"


def install_changelog_fragment_scaffold(project_root: Path, config: dict[str, Any]) -> list[str]:
    """release-notes-fragments 1.4: materialize the ``changelog.d/`` directory
    + a convention README for each repo whose EFFECTIVE git policy sets
    ``require_changelog_fragment`` — reads the schema (dir/filename/
    categories/exemption_marker) from the effective policy rather than
    hardcoding it, mirroring ``install_codeowners_files``.

    Never overwrites an existing ``changelog.d/README.md`` (D1
    generate-and-diff); the directory itself gets a ``.gitkeep`` only if
    empty, so real fragment files already present are left alone. Skipped
    (no-op) for a repo whose effective policy doesn't set the rule, or
    when ``otaman_core.policy`` is absent/older (same degrade convention
    as this file's other optional-core-feature installers).
    """
    results: list[str] = []
    try:
        from otaman_core.policy import effective_policy
    except Exception:
        return results

    for repo in config.get("repos", []):
        try:
            repo_dir = (project_root / repo["path"]).resolve()
            if not repo_dir.is_dir():
                continue

            effective, _violations = effective_policy(
                project_root, config, "git", repo=repo["name"]
            )
            rules = effective.rules
            if not rules.get("require_changelog_fragment"):
                continue

            frag = rules.get("changelog_fragment") or {}
            frag_dir = frag.get("dir", "changelog.d")
            frag_filename = frag.get("filename", "<pr>.<category>.md")
            categories = frag.get("categories") or ["feature", "fix", "doc", "removal", "misc"]
            marker = frag.get("exemption_marker", "changelog: exempt")

            changelog_dir = repo_dir / frag_dir
            readme_path = changelog_dir / "README.md"
            if readme_path.exists():
                continue

            changelog_dir.mkdir(parents=True, exist_ok=True)
            content = (
                f"# Changelog fragments\n\n"
                f"Every PR touching shipped code carries one fragment here, named\n"
                f"`{frag_filename}` (e.g. `142.feature.md`), category one of:\n"
                f"{', '.join(f'`{c}`' for c in categories)}.\n\n"
                f"Write it human, customer-facing — this is release-notes source\n"
                f"material, not a commit-message dump. At release-cut, the\n"
                f"accumulated fragments (and only the fragments) are assembled into\n"
                f"the published notes; nothing from commit history, PR bodies, or\n"
                f"source strings leaks in.\n\n"
                f'Docs/CI-only PRs are exempt: put `"{marker}"` in the PR body\n'
                f"instead of adding a fragment.\n\n"
                f"## After a release cut\n\n"
                f"The cut broadcasts a `fragments-consumed` signal naming this\n"
                f"repo's consumed files. Clear exactly those filenames with\n"
                f"`otaman release clear-fragments <manifest>` and commit —\n"
                f"**never by glob**, and never by emptying the directory. This\n"
                f"`README.md` is documentation, not a fragment; it always\n"
                f"survives. The consumed-fragments manifest recorded with the\n"
                f"release — not the empty directory — is the dedup authority, so\n"
                f"a lagging clear can never duplicate a note.\n"
            )
            readme_path.write_text(content, encoding="utf-8")
            results.append(f"Created: {repo['name']}/{frag_dir}/README.md")
        except Exception:
            continue
    return results


_JOBS_INDENT_RE = re.compile(r"^jobs:[ \t]*$\n(?:[ \t]*\n)*([ \t]+)\S", re.MULTILINE)

_CI_OK_JOB_TEMPLATE = """
{indent}ci-ok:
{indent}  name: ci-ok
{indent}  runs-on: ubuntu-latest
{indent}  needs: {needs_list}
{indent}  if: always()
{indent}  steps:
{indent}    - name: Require all upstream jobs to have succeeded
{indent}      run: |
{indent}        if [ "${{{{ contains(needs.*.result, 'failure') }}}}" = "true" ] || \\
{indent}           [ "${{{{ contains(needs.*.result, 'cancelled') }}}}" = "true" ]; then
{indent}          echo "one or more required jobs did not succeed" >&2
{indent}          exit 1
{indent}        fi
"""


def install_ci_gate_templates(project_root: Path, config: dict[str, Any]) -> list[str]:
    """policy-engine 2.2: for a repo whose EFFECTIVE git policy requires
    status checks (``require_status_checks``) and has EXACTLY ONE
    ``.github/workflows/*.yml`` file, append a canonical ``ci-ok``
    aggregation job to that SAME file (``needs:`` a repo's existing jobs
    plus the require-all-succeeded gate) — never a separate generated
    file, since GitHub Actions only resolves ``needs:`` within one
    workflow file (design D9, policy-engine, 2026-09-01).

    A repo with more than one workflow file gets NO generated aggregator
    at all, per D9's ruling: the policy contract ("all required checks
    green") is expressed natively by the generated branch-protection
    required-checks list (deploy's 3.1), which enumerates each required
    job name directly — not by an in-repo aggregator job.

    Never touches a file that already defines a ``ci-ok`` job — a repo
    that already has its own gate keeps it untouched (D1
    generate-and-diff). Guarded: an older/absent ``otaman_core.policy``
    degrades to a no-op, same convention as this file's other
    optional-core-feature installers.
    """
    results: list[str] = []
    try:
        import yaml as _yaml
        from otaman_core.policy import effective_policy
    except Exception:
        return results

    for repo in config.get("repos", []):
        try:
            repo_dir = (project_root / repo["path"]).resolve()
            if not repo_dir.is_dir():
                continue
            workflows_dir = repo_dir / ".github" / "workflows"
            if not workflows_dir.is_dir():
                continue
            workflow_files = sorted(workflows_dir.glob("*.yml")) + sorted(
                workflows_dir.glob("*.yaml")
            )
            if len(workflow_files) != 1:
                continue  # zero: nothing to gate; multi: D9 says no aggregator
            workflow_file = workflow_files[0]

            effective, _violations = effective_policy(
                project_root, config, "git", repo=repo["name"]
            )
            if not effective.rules.get("require_status_checks"):
                continue

            text = workflow_file.read_text(encoding="utf-8")
            doc = _yaml.safe_load(text)
            if not isinstance(doc, dict) or not isinstance(doc.get("jobs"), dict):
                continue
            job_names = sorted(doc["jobs"].keys())
            if "ci-ok" in job_names:
                continue  # already has its own gate

            indent_match = _JOBS_INDENT_RE.search(text)
            indent = indent_match.group(1) if indent_match else "  "

            addition = _CI_OK_JOB_TEMPLATE.format(indent=indent, needs_list=json.dumps(job_names))
            new_text = text if text.endswith("\n") else text + "\n"
            new_text += addition
            workflow_file.write_text(new_text, encoding="utf-8")
            results.append(
                f"Updated: {repo['name']}/.github/workflows/{workflow_file.name} (added ci-ok job)"
            )
        except Exception:
            continue
    return results


_SPEC_LIFECYCLE_GATE_WORKFLOW_NAME = "otaman-spec-lifecycle-gate.yml"

_SPEC_LIFECYCLE_GATE_TEMPLATE = """\
# Generated by otaman-plugin (spec-lifecycle-enforcement 3.1). NOT
# overwritten on subsequent `init --update` runs once this file exists —
# edit freely.
#
# Validates stage/approved_by on every changed change's .openspec.yaml on
# PR — the MERGE gate (design D2), enforced via otaman-core's pure
# check_merge_gate. Research-stage changes are exempt (handled inside
# check_merge_gate itself); a legacy/unbackfilled change with no
# .openspec.yaml is skipped, not failed (D1: repo is truth, absence is
# not yet an opinion). This is the STRONGEST layer where GitHub
# integration exists — a CI-less tenant gets the same gate locally via
# `otaman spec gate <change> --at merge`; this workflow is additive,
# never the only enforcement (D2).
#
# The two settings below are baked in at generation time from this
# program's platform.yaml: the enforcement mode (`spec_policy:`, program
# layer only) and whether it declares an outcome register
# (`program.registries.strategy_repo`). After changing either, delete this
# file and run `otaman init --update`. Only otaman-core is checked out
# (sibling): no otaman-cli or platform.yaml access is needed at CI runtime.
# The register is not available here, so a missing outcome id is refused
# and whether the id exists reads as not checked.
name: otaman-spec-lifecycle-gate

on:
  pull_request:

jobs:
  spec-lifecycle-gate:
    name: spec-lifecycle-gate
    runs-on: ubuntu-latest
    steps:
      - uses: actions/checkout@v7
        with:
          fetch-depth: 0

      - name: Checkout otaman-core (sibling — pure gate-check logic)
        uses: actions/checkout@v7
        with:
          repository: {core_org}/otaman-core
          path: _otaman-core-sibling

      - name: Set up Python
        uses: actions/setup-python@v6
        with:
          python-version: '3.11'

      - name: Install otaman-core
        run: pip install ./_otaman-core-sibling

      - name: Find changes touched by this PR
        id: changes
        run: |
          git fetch origin "${{{{ github.event.pull_request.base.ref }}}}" --depth=1
          touched=$(git diff --name-only "origin/${{{{ github.event.pull_request.base.ref }}}}...HEAD" -- openspec/changes/ \\
            | sed -E 's#^openspec/changes/([^/]+)/.*#\\1#' | sort -u)
          {{
            echo "touched<<SPEC_GATE_EOF"
            echo "$touched"
            echo "SPEC_GATE_EOF"
          }} >> "$GITHUB_OUTPUT"

      - name: Run the merge gate on each touched change
        env:
          ENFORCEMENT_MODE: "{enforcement}"
          JTBD_ENABLED: "{jtbd}"
          TOUCHED: ${{{{ steps.changes.outputs.touched }}}}
        run: |
          python3 - <<'SPEC_GATE_PYEOF'
          import os
          import sys

          import yaml
          from otaman_core.spec_lifecycle import SpecPolicy, check_merge_gate

          policy = SpecPolicy(enforcement=os.environ["ENFORCEMENT_MODE"])
          jtbd = os.environ["JTBD_ENABLED"] == "true"
          touched = [c for c in os.environ.get("TOUCHED", "").splitlines() if c]
          failed = False
          for name in touched:
              path = f"openspec/changes/{{name}}/.openspec.yaml"
              if not os.path.isfile(path):
                  continue  # legacy/unbackfilled change -- not gated until it has a stage
              with open(path, encoding="utf-8") as f:
                  data = yaml.safe_load(f) or {{}}
              decision = check_merge_gate(data, policy, jtbd_enabled=jtbd)
              for notice in decision.notices:
                  print(f"::warning file={{path}}::{{notice}}")
              if not decision.allowed:
                  for violation in decision.violations:
                      print(f"::error file={{path}}::{{violation}}")
                  failed = True
          sys.exit(1 if failed else 0)
          SPEC_GATE_PYEOF
"""


def install_spec_lifecycle_ci_gate(project_root: Path, config: dict[str, Any]) -> list[str]:
    """spec-lifecycle-enforcement 3.1: materialize the spec-repo-only CI
    gate workflow validating ``stage``/``approved_by`` on PR (the MERGE
    gate, D2). Never overwrites an existing file (D1/D5-style widen-by-
    delta convention: a repo's own CI, once present, is canon) — matches
    this file's other CI-template installers.

    Applies ONLY to the specs repo (matched the same way
    ``install_repo_post_commit_hooks`` skips it: ``repo["path"]`` equal
    to ``config["specs"]["path"]``) — this gate validates
    ``openspec/changes/*/.openspec.yaml``, which only exists there.
    Skipped (no-op) when ``specs`` is absent from config, the specs repo
    isn't checked out locally, or ``otaman-core`` isn't a registered repo
    with a resolvable GitHub org (needed for the sibling-checkout step —
    the same derivation ``install_codeowners_files`` uses).
    """
    results: list[str] = []
    specs_cfg = config.get("specs")
    if not isinstance(specs_cfg, dict):
        return results
    specs_path = specs_cfg.get("path", "")
    if not specs_path:
        return results

    core_repo = next((r for r in config.get("repos", []) if r.get("name") == "otaman-core"), None)
    core_remote = core_repo.get("remote") if core_repo else None
    core_org = _github_org_from_remote(core_remote) if core_remote else None
    if not core_org:
        return results

    for repo in config.get("repos", []):
        try:
            repo_path_str = repo.get("path", "")
            if not repo_path_str or repo_path_str.rstrip("/") != specs_path.rstrip("/"):
                continue

            repo_dir = (project_root / repo_path_str).resolve()
            if not repo_dir.is_dir():
                continue

            gate_path = repo_dir / ".github" / "workflows" / _SPEC_LIFECYCLE_GATE_WORKFLOW_NAME
            if gate_path.exists():
                continue

            from otaman_core.spec_lifecycle import resolve_spec_policy

            policy = resolve_spec_policy(None, config.get("spec_policy"))
            registries = (config.get("program") or {}).get("registries") or {}
            content = _SPEC_LIFECYCLE_GATE_TEMPLATE.format(
                core_org=core_org,
                enforcement=policy.enforcement,
                jtbd="true" if registries.get("strategy_repo") else "false",
            )
            gate_path.parent.mkdir(parents=True, exist_ok=True)
            gate_path.write_text(content, encoding="utf-8")
            results.append(
                f"Created: {repo['name']}/.github/workflows/{_SPEC_LIFECYCLE_GATE_WORKFLOW_NAME}"
            )
        except Exception:
            continue
    return results


def main() -> int:
    # 2B.2-A: dry-run early return. Full per-write gating in 2B.2-B.
    import sys as _sys

    if "--dry-run" in _sys.argv:
        print("  [dry-run] generate-agent-config: skipping all writes")
        print("  [dry-run] would generate: .agents/, ownership.json, queue files,")
        print("  [dry-run]                 per-repo CLAUDE.local.md, .mcp.json, .claude/,")
        print("  [dry-run]                 .otaman marker, hooks, .gitignore")
        print("  [dry-run] re-run without --dry-run to apply")
        return 0
    if len(sys.argv) < 2:
        print("Usage: generate-agent-config.py <path-to-platform.yaml>", file=sys.stderr)
        return 2

    config_path = Path(sys.argv[1]).resolve()
    if not config_path.exists():
        print(f"ERROR: Config not found: {config_path}", file=sys.stderr)
        return 2

    config = load_config(config_path)

    # Fail fast on a malformed / wrong platform.yaml instead of crashing deep in
    # generation with a cryptic `KeyError: 'project'` that reads as a partial
    # success (bug 20260826T211138, fleet-impact). `project`, `version`, `repos`
    # are schema-required (platform-schema.yaml). A stale/partial file the caller
    # resolved by mistake — e.g. a stray org-level platform.yaml carrying only
    # `models`/`bus` — must produce an honest, actionable, non-zero failure so
    # CLAUDE.local.md regeneration doesn't silently no-op fleet-wide.
    if not isinstance(config, dict):
        print(
            f"ERROR: {config_path} did not parse as a platform config "
            f"(got {type(config).__name__}).",
            file=sys.stderr,
        )
        return 2
    missing = [k for k in ("project", "version", "repos") if k not in config]
    if missing:
        print(
            f"ERROR: {config_path} is missing required key(s): {', '.join(missing)}. "
            "This does not look like a program platform.yaml (a valid one has "
            "project, version, repos) — refusing to generate agent config against "
            "it. Check that the caller resolved the right program root (a stray "
            "org-level platform.yaml is a common cause).",
            file=sys.stderr,
        )
        return 2

    project_root = config_path.parent

    # Python version check
    import platform as plat

    py_ver = tuple(int(x) for x in plat.python_version().split(".")[:2])
    if py_ver < (3, 11):
        print(
            f"WARNING: Python 3.11+ recommended (you have {plat.python_version()})", file=sys.stderr
        )

    # Create directories
    created_dirs = create_directories(project_root, config)
    if created_dirs:
        print(f"Created directories: {', '.join(created_dirs)}")

    _phase("Initializing .agents state")
    # Generate ownership.json
    ownership_path = generate_ownership_json(project_root, config)
    print(f"Generated: {ownership_path.relative_to(project_root)}")

    # Generate agents.yaml
    agents_path = generate_agents_yaml(project_root, config)
    print(f"Generated: {agents_path.relative_to(project_root)}")

    # Generate agent task queue files
    queue_created = generate_queue_files(project_root, config)
    for q in queue_created:
        print(f"Created: {q}")

    # Materialize missing policy/ files BEFORE anything reads the effective
    # policy below, so the very first generation pass on a fresh program
    # already reflects the shipped policy defaults in CLAUDE.local.md rule
    # text (otaman-core PR #40 makes narrow-only enforcement unconditional
    # regardless of call order, but writing policy/ up front keeps any
    # program-level additions visible immediately too).
    policy_results = install_policy_files(project_root, config)
    for r in policy_results:
        print(r)

    _phase("Writing per-repo CLAUDE.local.md", count=len(config["repos"]))
    # Write per-repo orchestration rules to gitignored CLAUDE.local.md
    warnings = generate_repo_claude_md(project_root, config)
    for w in warnings:
        print(f"WARNING: {w}")

    _phase("Writing per-repo .otaman markers", count=len(config["repos"]))
    # Write .maestro marker files in each repo (pointing back to maestro folder)  # legacy: pre-rebrand reference
    marker_results = install_maestro_markers(project_root, config)
    for r in marker_results:
        print(r)

    # Ensure .otaman/ runtime dir, secrets.env.example, gitignore entries
    secrets_results = install_secrets_infra(project_root, config)
    for r in secrets_results:
        print(r)

    # Materialize missing per-repo CODEOWNERS (never overwrites)
    codeowners_results = install_codeowners_files(project_root, config)
    for r in codeowners_results:
        print(r)

    # Materialize changelog.d/ + convention README where the effective git
    # policy requires a changelog fragment (never overwrites)
    changelog_fragment_results = install_changelog_fragment_scaffold(project_root, config)
    for r in changelog_fragment_results:
        print(r)

    # Append a ci-ok aggregator job to a single-workflow repo's existing
    # workflow file when required (D9: no generated aggregator for
    # multi-workflow repos, or when one already exists)
    ci_gate_results = install_ci_gate_templates(project_root, config)
    for r in ci_gate_results:
        print(r)

    # Materialize the specs-repo-only spec-lifecycle CI gate (merge gate,
    # stage/approved_by validation) when absent
    spec_lifecycle_gate_results = install_spec_lifecycle_ci_gate(project_root, config)
    for r in spec_lifecycle_gate_results:
        print(r)

    _phase("Installing per-repo .mcp.json (MCP server config)", count=len(config["repos"]))
    # Install .mcp.json in each repo (enables MCP tools without bash)
    mcp_results = install_mcp_config(project_root, config)
    for r in mcp_results:
        print(r)

    _phase(
        "Updating per-repo .claude/settings.local.json (permissions)", count=len(config["repos"])
    )
    settings_results = generate_repo_settings(project_root, config)
    for r in settings_results:
        print(r)

    # Install spec-change hook in specs repo
    hook_result = install_spec_change_hook(project_root, config)
    if hook_result:
        print(hook_result)

    _phase("Installing per-repo post-commit hooks", count=len(config["repos"]))
    # Install post-commit hooks in all non-specs repos
    repo_hook_results = install_repo_post_commit_hooks(project_root, config)
    for r in repo_hook_results:
        print(r)

    # Install pre-commit hooks (branch protection)
    pre_commit_results = install_pre_commit_hooks(project_root, config)
    for r in pre_commit_results:
        print(r)

    # Spec lifecycle gates on merge, archive and push in the specs repo. After
    # the other hooks, whose blocks they sit beside.
    lifecycle_results = install_spec_lifecycle_hooks(project_root, config)
    for r in lifecycle_results:
        print(r)

    # Migrate flat bus messages to active/ and run cleanup
    bus_path = config.get("communication", {}).get("bus_path", ".agents/bus")
    bus_dir = project_root / bus_path
    if bus_dir.is_dir():
        # cleanup-bus.py was carved into otaman-cli during Stage 4E.
        from otaman_cli.cleanup_bus import cleanup as _cleanup_run
        from otaman_cli.cleanup_bus import migrate_flat_to_active

        migrated = migrate_flat_to_active(bus_dir)
        if migrated:
            print(f"Migrated {migrated} bus message(s) to {bus_path}/active/")
        report = _cleanup_run(project_root)
        if report.get("archived"):
            print(f"Archived {len(report['archived'])} old bus message(s)")

    # Summary
    agents = set(r["owner"] for r in config["repos"])
    observers = [o["role"] for o in config.get("observers", [])]
    print(f"\nProject: {config['project']}")
    print(f"Repos: {len(config['repos'])}")
    print(f"Agents: {', '.join(sorted(agents))}")
    if observers:
        print(f"Observers: {', '.join(observers)}")

    # no-silent-success: a run that left a git hook uninstalled did not do its
    # work, whatever else it wrote — no "Done." and a non-zero exit.
    hook_errors = [
        r
        for r in [
            hook_result or "",
            *repo_hook_results,
            *pre_commit_results,
            *lifecycle_results,
        ]
        if r.startswith("ERROR")
    ]
    if hook_errors:
        print(
            "\nFAILED: git hooks were NOT installed (the rest of the config was "
            "generated). Fix what is named below, then re-run:",
            file=sys.stderr,
        )
        for line in hook_errors:
            print(f"  {line}", file=sys.stderr)
        return 1

    print("\nDone. Run /otaman:check to see if any messages are waiting.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
