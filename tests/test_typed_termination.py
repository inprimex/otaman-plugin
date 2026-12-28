"""An entry declares what it waits on, and that is what ends it.

spec-agent reported (20261227T230030, evidence level "observed-once") that a
blocked entry they had just written was tombstoned about one second later as
"cleared — completed harness-credential-cascade", while that change was
`spec-approved in-flight` with an open task and the entry's own blocker — a
human act — was unresolved.

Reproduced deterministically in a sandbox on 2026-12-28, so it is measured now:
`auto_tombstone_blocked` matched on the `**Change**:` field ALONE for both
`task-assignment` and `task-complete`, which is broader than either governing
spec.

    blocked-entry-lifecycle (archived 2026-09-17), proposal.md:
      "an entry declares what it waits on, and that is what ends it:
       awaiting-approval ends on its proposal's spec-change-approved/rejected;
       awaiting-dependency ends when the referenced task completes"
      "completing tasks SHALL NOT clear an awaiting-approval entry — different
       wait, different terminator"

    auto-clear-blocked-entries (archived 2026-09-09), spec.md:49:
      "This path is a fallback only — the primary tombstone fires on
       spec-change-approved/spec-change-rejected."

So a task-assignment stands in for a MISSED APPROVAL and terminates an
approval wait; it never terminates a dependency wait, because being handed the
work is not the work shipping.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from otaman_plugin.servers.bus_server import auto_tombstone_blocked

CHANGE = "harness-credential-cascade"

HUMAN_DEPENDENCY = f"""## Blocked: the SNAKE E2E and hcc 6.11 both wait on one human act
- **Kind**: awaiting-dependency
- **Blocked by**: human (enrol yourself, or send your key fingerprint)
- **Change**: {CHANGE}
"""

AGENT_DEPENDENCY = f"""## Blocked: waiting for the v0.5.29 roll
- **Kind**: awaiting-dependency
- **Blocked by**: deploy-agent
- **Change**: {CHANGE}
"""

APPROVAL_WAIT = f"""## Blocked: waiting on the SCR
- **Kind**: awaiting-approval
- **Proposal**: 20260101T000000-plugin-agent-to-human-spec-change-request
- **Change**: {CHANGE}
"""


def _sweep(tmp_path: Path, entry: str, msg_type: str) -> tuple[int, str]:
    blocked = tmp_path / ".agents" / "blocked"
    blocked.mkdir(parents=True)
    f = blocked / "spec-agent.md"
    f.write_text(entry, encoding="utf-8")
    hits = auto_tombstone_blocked(
        tmp_path, msg_type, body="completed 6.5, 6.10", change_name=CHANGE
    )
    return len(hits), f.read_text(encoding="utf-8")


class TestTheReportedDefect:
    def test_a_human_blocker_survives_a_task_complete(self, tmp_path):
        """spec-agent's entry, verbatim. The human act is still outstanding."""
        n, after = _sweep(tmp_path, HUMAN_DEPENDENCY, "task-complete")
        assert n == 0
        assert "<!--" not in after, "the entry was tombstoned while its blocker stood"

    def test_a_dependency_wait_is_STILL_cleared_by_a_task_assignment(self, tmp_path):
        """NOT fixed, and pinned so the gap is visible rather than forgotten.

        Found while reproducing spec-agent's report and not in it: a
        task-assignment clears a dependency wait, so being HANDED the work
        ends the entry that was waiting for the work. By typed termination
        that is wrong; by `auto-clear-blocked-entries` spec.md:53 it is
        required. The conflict is spec-agent's to rule, so this asserts what
        the code does today — deliberately, not approvingly.
        """
        n, after = _sweep(tmp_path, AGENT_DEPENDENCY, "task-assignment")
        assert n == 1
        assert "<!--" in after


class TestBehaviourThatMustSurvive:
    """spec-agent asked explicitly for no change to the correct behaviour: the
    entry waiting on the v0.5.29 roll was cleared rightly."""

    def test_an_agent_dependency_still_clears_on_task_complete(self, tmp_path):
        n, after = _sweep(tmp_path, AGENT_DEPENDENCY, "task-complete")
        assert n == 1
        assert "<!--" in after

    def test_an_approval_wait_still_clears_on_task_assignment(self, tmp_path):
        """The documented fallback for a missed approval."""
        n, after = _sweep(tmp_path, APPROVAL_WAIT, "task-assignment")
        assert n == 1
        assert "<!--" in after


class TestTypedTerminationBothWays:
    def test_completing_tasks_does_not_clear_an_approval_wait(self, tmp_path):
        """ "different wait, different terminator" — the spec's own words."""
        n, after = _sweep(tmp_path, APPROVAL_WAIT, "task-complete")
        assert n == 0
        assert "<!--" not in after

    @pytest.mark.parametrize("msg_type", ["task-complete", "task-assignment"])
    def test_a_different_change_never_matches(self, tmp_path, msg_type):
        """Positive control: without this, every assertion above would also
        pass against a predicate that refuses everything."""
        blocked = tmp_path / ".agents" / "blocked"
        blocked.mkdir(parents=True)
        (blocked / "spec-agent.md").write_text(AGENT_DEPENDENCY, encoding="utf-8")
        hits = auto_tombstone_blocked(
            tmp_path, msg_type, body="done", change_name="some-other-change"
        )
        assert hits == []


def test_a_change_only_entry_still_clears_on_task_assignment(tmp_path):
    """Pins the SPEC CONFLICT rather than a preference.

    `auto-clear-blocked-entries` spec.md:53 requires a task-assignment to
    tombstone an entry carrying only `**Change**:`. otaman-core's parser
    derives `kind='awaiting-dependency'` for exactly that entry (measured —
    there is no untyped state), and blocked-entry-lifecycle's typed
    termination says a dependency wait ends on completion, not assignment.

    Until spec-agent rules, the older explicit scenario stands. If that
    ruling goes the other way, this test is the one to change, and its
    failure should read as "the conflict was resolved", not as a regression.
    """
    entry = f"## Blocked: old entry\n- **Change**: {CHANGE}\n"
    n, after = _sweep(tmp_path, entry, "task-assignment")
    assert n == 1
    assert "<!--" in after
