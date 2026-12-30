"""Tests for auto-clear-blocked-entries (tasks 1.1, 1.3, 1.4, 1.6, 1.7).

Covers the seven unit cases enumerated in task 1.6 plus a full
integration round-trip from ``otaman_propose`` → ``otaman_send`` with a
``spec-change-approved`` payload that should auto-tombstone the
proposing agent's blocked entry.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest
import yaml

sys.path.insert(0, str(Path(__file__).parent.parent / "src"))

from otaman_plugin.servers.bus_server import (  # noqa: E402
    _extract_proposal_stems,
    archived_change_names,
    auto_tombstone_blocked,
    otaman_complete,
    otaman_propose,
    otaman_send,
    sweep_archived_blocked,
)

# ---------------------------------------------------------------------------
# Fixture — project root with a couple of agent blocked files
# ---------------------------------------------------------------------------

_BLOCKED_ENTRY_TEMPLATE = """
## Blocked: {title}
- **Proposal**: {stem}
- **Change**: {change}
- **Blocked since**: 2026-06-10T16:15:00Z
- **Depends on**: spec-change-approved + spec-change notification
- **Task to resume**: Implement feature after spec is committed
"""


# generated-artifact-quality 1.2: otaman_propose now REFUSES an SCR with
# unfilled sections, so these lifecycle tests must file a decision-grade one.
# The content is deliberately minimal-but-real — `n/a because <reason>` is the
# supported way to say a section does not apply, and exercising it here keeps
# these tests honest about the escape hatch the refusal depends on.
_SCR_SECTIONS = {
    "problem": "The thing is broken.",
    "evidence": "Observed once in a local run.",
    "impact": "Blocks this test's lifecycle.",
    "direction": "Add the thing.",
    "scope": "n/a because this is a fixture.",
    "routing": "otaman-plugin",
    "workaround": "n/a because none is needed for a fixture.",
}


def _write_blocked(path: Path, *entries: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = "".join(_BLOCKED_ENTRY_TEMPLATE.format(**e) for e in entries)
    path.write_text(body, encoding="utf-8")


#: A DEPENDENCY-wait fixture. `_BLOCKED_ENTRY_TEMPLATE` carries a
#: `**Proposal**:`, and otaman-core's parser DERIVES
#: `kind == "awaiting-approval"` from that field even with no explicit
#: `**Kind**:`. blocked-entry-lifecycle (archived 2026-09-17) is explicit that
#: "completing tasks SHALL NOT clear an awaiting-approval entry — different
#: wait, different terminator", so a task-complete test must not use the
#: approval template to stand in for a dependency wait.
_BLOCKED_DEPENDENCY_TEMPLATE = """
## Blocked: {title}
- **Kind**: awaiting-dependency
- **Blocked by**: {blocked_by}
- **Change**: {change}
- **Blocked since**: 2026-06-10T16:15:00Z
- **Task to resume**: Resume once the dependency ships
"""


def _write_blocked_dependency(path: Path, *entries: dict[str, str]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(_BLOCKED_DEPENDENCY_TEMPLATE.format(**e) for e in entries),
        encoding="utf-8",
    )


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    root = tmp_path / "my-otaman"
    root.mkdir()
    (root / "platform.yaml").write_text(
        yaml.dump({"project": "test", "version": "1.0"}), encoding="utf-8"
    )
    (root / ".agents").mkdir()
    return root


# ---------------------------------------------------------------------------
# _extract_proposal_stems
# ---------------------------------------------------------------------------


class TestExtractProposalStems:
    def test_finds_canonical_stem(self):
        body = "**Original proposal**: 20260610T161500-plugin-agent-to-human-spec-change-request"
        assert _extract_proposal_stems(body) == [
            "20260610T161500-plugin-agent-to-human-spec-change-request"
        ]

    def test_finds_multi_part_slug(self):
        body = (
            "Proposal "
            "20260609T162536-cofounder-agent-to-human-spec-change-request-differentiator-mapper-skill"
            " approved"
        )
        assert _extract_proposal_stems(body) == [
            "20260609T162536-cofounder-agent-to-human-spec-change-request-differentiator-mapper-skill"
        ]

    def test_empty_body(self):
        assert _extract_proposal_stems("") == []

    def test_no_stem(self):
        assert _extract_proposal_stems("nothing to see here") == []


# ---------------------------------------------------------------------------
# auto_tombstone_blocked — 7 unit cases per task 1.6
# ---------------------------------------------------------------------------


class TestAutoTombstoneBlocked:
    # a) approval tombstones matching entry
    def test_approval_tombstones_matching_entry(self, project):
        stem = "20260610T161500-plugin-agent-to-human-spec-change-request"
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {"title": "foo bar", "stem": stem, "change": "foo-bar"},
        )
        result = auto_tombstone_blocked(
            project,
            "spec-change-approved",
            f"**Original proposal**: {stem}",
        )
        assert len(result) == 1
        assert result[0]["agent"] == "plugin-agent"
        assert result[0]["title"] == "foo bar"
        assert result[0]["reason"] == "approved"
        text = (project / ".agents" / "blocked" / "plugin-agent.md").read_text(encoding="utf-8")
        assert "<!-- ## Blocked: foo bar" in text
        assert "— approved -->" in text
        # The line-leading `^## Blocked:` no longer appears active
        assert "\n## Blocked: foo bar" not in text

    # b) rejection tombstones with correct reason
    def test_rejection_uses_rejected_reason(self, project):
        stem = "20260610T161500-plugin-agent-to-human-spec-change-request"
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {"title": "bad idea", "stem": stem, "change": "bad-idea"},
        )
        result = auto_tombstone_blocked(
            project,
            "spec-change-rejected",
            f"Original proposal {stem} rejected",
        )
        assert result[0]["reason"] == "rejected"
        text = (project / ".agents" / "blocked" / "plugin-agent.md").read_text(encoding="utf-8")
        assert "— rejected -->" in text

    # c) task-assignment fallback tombstones if entry still present
    def test_task_assignment_fallback_tombstones(self, project):
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {
                "title": "ship the feature",
                "stem": "20260610T161500-plugin-agent-to-human-spec-change-request",
                "change": "ship-the-feature",
            },
        )
        result = auto_tombstone_blocked(
            project,
            "task-assignment",
            body="Tasks 1.1-1.5 of ship-the-feature assigned to plugin-agent.",
            change_name="ship-the-feature",
        )
        assert len(result) == 1
        assert result[0]["reason"] == "task-assigned"

    # d) task-assignment no-ops if entry already tombstoned
    def test_idempotent_already_tombstoned(self, project):
        stem = "20260610T161500-plugin-agent-to-human-spec-change-request"
        path = project / ".agents" / "blocked" / "plugin-agent.md"
        _write_blocked(path, {"title": "thing", "stem": stem, "change": "thing"})
        # First call tombstones
        first = auto_tombstone_blocked(project, "spec-change-approved", stem)
        assert len(first) == 1
        before = path.read_text(encoding="utf-8")
        # Second call should be a no-op
        second = auto_tombstone_blocked(project, "spec-change-approved", stem)
        assert second == []
        assert path.read_text(encoding="utf-8") == before

    # e) no-match leaves file unchanged
    def test_no_match_leaves_file_unchanged(self, project):
        stem = "20260610T161500-plugin-agent-to-human-spec-change-request"
        path = project / ".agents" / "blocked" / "plugin-agent.md"
        _write_blocked(path, {"title": "thing", "stem": stem, "change": "thing"})
        before = path.read_text(encoding="utf-8")
        result = auto_tombstone_blocked(
            project,
            "spec-change-approved",
            "Original proposal 20260610T161500-other-agent-to-human-spec-change-request approved",
        )
        assert result == []
        assert path.read_text(encoding="utf-8") == before

    # f) entry without Change: field skipped silently on task-assignment
    def test_missing_change_field_skipped_on_task_assignment(self, project):
        path = project / ".agents" / "blocked" / "plugin-agent.md"
        # Legacy entry format — no Change: field
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            (
                "\n## Blocked: legacy entry\n"
                "- **Proposal**: 20260601T000000-old-agent-to-human-spec-change-request\n"
                "- **Blocked since**: 2026-06-01T00:00:00Z\n"
                "- **Depends on**: spec\n"
                "- **Task to resume**: implement\n"
            ),
            encoding="utf-8",
        )
        before = path.read_text(encoding="utf-8")
        result = auto_tombstone_blocked(
            project,
            "task-assignment",
            body="Tasks for legacy assigned",
            change_name="legacy",
        )
        assert result == []
        assert path.read_text(encoding="utf-8") == before

    # g) multi-agent — only the matching one is updated
    def test_multi_agent_only_matching_updated(self, project):
        match_stem = "20260610T161500-plugin-agent-to-human-spec-change-request"
        other_stem = "20260610T000000-cli-agent-to-human-spec-change-request"
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {"title": "match", "stem": match_stem, "change": "match"},
        )
        cli_path = project / ".agents" / "blocked" / "cli-agent.md"
        _write_blocked(
            cli_path,
            {"title": "other", "stem": other_stem, "change": "other"},
        )
        before_cli = cli_path.read_text(encoding="utf-8")
        result = auto_tombstone_blocked(project, "spec-change-approved", match_stem)
        assert len(result) == 1
        assert result[0]["agent"] == "plugin-agent"
        # cli-agent's file untouched
        assert cli_path.read_text(encoding="utf-8") == before_cli


# ---------------------------------------------------------------------------
# Integration test (task 1.7) — propose → approve → verify tombstoned
# ---------------------------------------------------------------------------


@pytest.fixture
def integration_workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    otaman = tmp_path / "my-otaman"
    otaman.mkdir()
    (otaman / "platform.yaml").write_text(
        yaml.dump({"project": "test", "version": "1.0"}), encoding="utf-8"
    )
    (otaman / ".agents").mkdir()

    # plugin-agent's repo (proposer)
    plugin = tmp_path / "repo-plugin"
    plugin.mkdir()
    (plugin / ".otaman").write_text(
        "otaman_root: ../my-otaman\nagent: plugin-agent\n", encoding="utf-8"
    )
    # human "repo" — purely a cwd to send approval from
    human = tmp_path / "repo-human"
    human.mkdir()
    (human / ".otaman").write_text("otaman_root: ../my-otaman\nagent: human\n", encoding="utf-8")
    return {"root": tmp_path, "otaman": otaman, "plugin": plugin, "human": human}


def test_full_propose_approve_tombstone_lifecycle(integration_workspace):
    """End-to-end: propose creates a blocked entry; an approval referencing
    the proposal stem auto-tombstones the entry and the file no longer
    reads as a `## Blocked:` header.

    F012 (2026-07-08): `spec-change-approved` is a PRIVILEGED_TYPES message
    — otaman_send now categorically refuses to send it over MCP (no
    interactive human confirmation is possible there); real approvals go
    through the CLI's human-confirmed `otaman approve` instead (see
    test_otaman_send_refuses_privileged_approval below). This test now
    exercises `auto_tombstone_blocked` directly with the same body that a
    CLI-written approval message would carry, to keep the tombstone-
    matching logic itself under regression coverage.
    """
    propose_result = otaman_propose.fn(
        cwd=str(integration_workspace["plugin"]),
        title="my new feature",
        **_SCR_SECTIONS,
    )
    assert propose_result["proposed"] is True
    proposal_stem = propose_result["message"]

    blocked_file = integration_workspace["otaman"] / ".agents" / "blocked" / "plugin-agent.md"
    assert blocked_file.is_file()
    pre = blocked_file.read_text(encoding="utf-8")
    assert "## Blocked: my new feature" in pre

    approval_body = (
        "The spec-change-request from **plugin-agent** has been **approved**.\n\n"
        f"**Original proposal**: {proposal_stem}\n"
    )
    tombstoned = auto_tombstone_blocked(
        integration_workspace["otaman"], "spec-change-approved", approval_body
    )
    assert len(tombstoned) == 1
    assert tombstoned[0]["agent"] == "plugin-agent"

    post = blocked_file.read_text(encoding="utf-8")
    # Line-leading active header is gone (would be matched by check-blocked.sh)
    assert "\n## Blocked: my new feature" not in post
    # Tombstone wrapper + reason trailer present
    assert "<!-- ## Blocked: my new feature" in post
    assert "— approved -->" in post


def test_otaman_send_refuses_privileged_approval(integration_workspace):
    """F012: otaman_send must refuse spec-change-approved outright — this is
    exactly the MCP path that would otherwise let any agent self-approve
    its own proposal, bypassing HITL. No blocked-entry file is touched."""
    otaman_propose.fn(
        cwd=str(integration_workspace["plugin"]),
        title="self-approval attempt",
        **_SCR_SECTIONS,
    )
    send_result = otaman_send.fn(
        cwd=str(integration_workspace["human"]),
        to="plugin-agent",
        subject="Approved: self-approval attempt",
        body="**Original proposal**: fake-stem\n",
        msg_type="spec-change-approved",
        priority="high",
    )
    assert "error" in send_result
    assert "sent" not in send_result


def test_task_assignment_uses_change_field(integration_workspace):
    """Sending a task-assignment with ``change`` set tombstones a blocked
    entry whose ``Change:`` field matches — the fallback path that fires
    when the approval message body didn't carry the stem."""
    otaman_propose.fn(
        cwd=str(integration_workspace["plugin"]),
        title="another feature",
        **_SCR_SECTIONS,
    )
    blocked_file = integration_workspace["otaman"] / ".agents" / "blocked" / "plugin-agent.md"
    assert "## Blocked: another feature" in blocked_file.read_text(encoding="utf-8")

    send_result = otaman_send.fn(
        cwd=str(integration_workspace["human"]),
        to="plugin-agent",
        subject="Tasks for another-feature",
        body="Implement task 1.1.",  # no stem in body
        msg_type="task-assignment",
        priority="high",
        change="another-feature",
    )
    assert "auto_tombstoned" in send_result
    assert send_result["auto_tombstoned"][0]["reason"] == "task-assigned"
    text = blocked_file.read_text(encoding="utf-8")
    assert "\n## Blocked: another feature" not in text
    assert "— task-assigned -->" in text


def test_change_field_written_to_outgoing_frontmatter(integration_workspace):
    """When ``change`` is passed to ``otaman_send`` it surfaces as a
    ``change:`` frontmatter field on the message file."""
    result = otaman_send.fn(
        cwd=str(integration_workspace["plugin"]),
        to="spec-agent",
        subject="task complete on x",
        body="done",
        msg_type="task-complete",
        change="some-change-name",
    )
    bus = integration_workspace["otaman"] / ".agents" / "bus" / "active"
    msg_file = bus / f"{result['stem']}.md"
    text = msg_file.read_text(encoding="utf-8")
    assert "change: some-change-name" in text


def test_task_complete_uses_change_field(integration_workspace):
    """blocked-entry-lifecycle 1.2: task-complete is a dependency-wait
    terminator, exactly like task-assignment, and — because
    ``auto_tombstone_blocked`` scans EVERY agent's blocked file, not just
    the sender's — it clears a genuinely cross-agent wait: cli-agent is
    blocked on plugin-agent's change, plugin-agent completes it."""
    other_blocked = integration_workspace["otaman"] / ".agents" / "blocked" / "cli-agent.md"
    _write_blocked_dependency(
        other_blocked,
        {
            "title": "waiting on plugin's work",
            "blocked_by": "plugin-agent",
            "change": "the-change",
        },
    )
    send_result = otaman_send.fn(
        cwd=str(integration_workspace["plugin"]),
        to="all",
        subject="Tasks complete: the-change",
        body="done",
        msg_type="task-complete",
        change="the-change",
    )
    assert send_result["auto_tombstoned"][0]["agent"] == "cli-agent"
    assert send_result["auto_tombstoned"][0]["reason"] == "task-completed"
    text = other_blocked.read_text(encoding="utf-8")
    assert "— task-completed -->" in text


def test_otaman_complete_stamps_change_so_cross_agent_sweep_fires(
    integration_workspace, monkeypatch
):
    """The real defect this closes: ``otaman_complete`` called ``otaman_send``
    with ``msg_type="task-complete"`` but never passed ``change=``, so the
    dispatch table's dependency-wait branch (``elif msg_type in (...) and
    change:``) could never fire no matter how correct its own logic was.
    Mocks ``subprocess.run`` (the ``actualize_tasks`` call) so this doesn't
    need a real specs-repo tasks.md — only the bus side effect is under
    test here."""
    import subprocess as _subprocess

    monkeypatch.setattr(
        _subprocess,
        "run",
        lambda *a, **k: _subprocess.CompletedProcess(
            args=a, returncode=0, stdout='{"updated": 3}', stderr=""
        ),
    )

    other_blocked = integration_workspace["otaman"] / ".agents" / "blocked" / "cli-agent.md"
    _write_blocked_dependency(
        other_blocked,
        {
            "title": "waiting on release-notes-fragments",
            "blocked_by": "plugin-agent",
            "change": "release-notes-fragments",
        },
    )

    result = otaman_complete.fn(
        cwd=str(integration_workspace["plugin"]),
        change_name="release-notes-fragments",
        mark_all=True,
    )
    assert result["bus_message"]["sent"] is True
    assert result["bus_message"]["auto_tombstoned"][0]["agent"] == "cli-agent"
    assert other_blocked.read_text(encoding="utf-8").count("— task-completed -->") == 1


# ---------------------------------------------------------------------------
# sweep_archived_blocked / archived_change_names — blocked-entry-lifecycle
# 1.2's archive backstop
# ---------------------------------------------------------------------------


class TestSweepArchivedBlocked:
    def test_sweeps_matching_change_regardless_of_kind(self, project):
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {"title": "old work", "stem": "x", "change": "long-gone-change"},
        )
        result = sweep_archived_blocked(project, {"long-gone-change"})
        assert len(result) == 1
        assert result[0]["reason"] == "change archived"
        text = (project / ".agents" / "blocked" / "plugin-agent.md").read_text(encoding="utf-8")
        assert "— change archived -->" in text

    def test_empty_archived_set_is_a_noop(self, project):
        _write_blocked(
            project / ".agents" / "blocked" / "plugin-agent.md",
            {"title": "t", "stem": "x", "change": "c"},
        )
        assert sweep_archived_blocked(project, set()) == []

    def test_non_matching_change_left_alone(self, project):
        path = project / ".agents" / "blocked" / "plugin-agent.md"
        _write_blocked(path, {"title": "t", "stem": "x", "change": "still-active"})
        before = path.read_text(encoding="utf-8")
        assert sweep_archived_blocked(project, {"some-other-change"}) == []
        assert path.read_text(encoding="utf-8") == before


class TestArchivedChangeNames:
    def test_reads_archive_dir_from_platform_yaml(self, tmp_path):
        root = tmp_path / "otaman-root"
        root.mkdir()
        (root / "platform.yaml").write_text("specs:\n  path: ../otaman-specs\n", encoding="utf-8")
        archive = tmp_path / "otaman-specs" / "openspec" / "changes" / "archive"
        (archive / "old-change-1").mkdir(parents=True)
        (archive / "old-change-2").mkdir(parents=True)
        assert archived_change_names(root) == {"old-change-1", "old-change-2"}

    def test_no_platform_yaml_returns_empty(self, tmp_path):
        root = tmp_path / "otaman-root"
        root.mkdir()
        assert archived_change_names(root) == set()

    def test_specs_path_missing_on_disk_returns_empty(self, tmp_path):
        root = tmp_path / "otaman-root"
        root.mkdir()
        (root / "platform.yaml").write_text("specs:\n  path: ../nonexistent\n", encoding="utf-8")
        assert archived_change_names(root) == set()

    def test_no_archive_dir_returns_empty(self, tmp_path):
        root = tmp_path / "otaman-root"
        root.mkdir()
        (root / "platform.yaml").write_text("specs:\n  path: ../otaman-specs\n", encoding="utf-8")
        (tmp_path / "otaman-specs").mkdir()
        assert archived_change_names(root) == set()
