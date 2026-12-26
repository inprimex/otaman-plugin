"""QUIET: a session that is ACTIVE but producing nothing.

THE GAP. `check_halted_sessions` measures silence from `updated_at`, which
`status-heartbeat.sh` refreshes on every `PreToolUse`/`UserPromptSubmit`. So it
proves ACTIVITY, not PROGRESS — and a loop that never exits keeps it fresh
forever. The instance is mine: seven `until gh pr checks` watchers polling PRs
that had already merged, for hours, with constant Bash calls and zero output. A
human found them; the check said nothing.

    rendering     the runtime does it; survives a freeze       -> fails open (tty)
    activity      a tool call does it; survives a dead loop    -> fails open (updated_at)
    work product  only a progressing agent does it             -> does not

AGREED SHAPE (cli-agent 20261226T135142, after I could not reproduce their
original mechanism — the heartbeat PINS updated_at at freeze time, it does not
hold it open). Two signals, three states:

    activity STALE + product stale  -> HALTED   (unchanged, 1800s, tuned)
    activity FRESH + product stale  -> QUIET    (this check)
    activity fresh + product fresh  -> alive

Deliberately a SECOND verdict rather than a redefinition: a human answering a
prompt does nothing for seven watcher loops, and killing a loop does nothing for
a frozen prompt. One verdict for two remedies misdirects whoever reads it — and
keeping them apart means HALTED gains no false positives, which is the expensive
direction.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

from otaman_plugin import runtime_freshness as rf


def ago(**kw) -> str:
    return (datetime.now(tz=timezone.utc) - timedelta(**kw)).strftime("%Y-%m-%dT%H:%M:%SZ")


class Fleet:
    """One agent, one repo, one status record — the shape TestHalted uses."""

    def __init__(
        self, tmp_path: Path, *, state="working", updated_at=None, since=None, task="null"
    ):
        self.agent = "a-agent"
        self.root = tmp_path / "meta"
        (self.root / ".agents" / "status").mkdir(parents=True)
        (self.root / ".agents" / "bus" / "active").mkdir(parents=True)
        self.repo = tmp_path / "r"
        self.repo.mkdir()
        (self.root / "platform.yaml").write_text(
            f"project: t\nrepos:\n  - name: r\n    path: {self.repo}\n    owner: {self.agent}\n",
            encoding="utf-8",
        )
        (self.root / ".agents" / "status" / f"{self.agent}.yaml").write_text(
            f"agent: {self.agent}\nstate: {state}\ntask: {task}\n"
            f"since: '{since or ago(days=30)}'\nupdated_at: '{updated_at or ago(minutes=2)}'\n",
            encoding="utf-8",
        )

    def arm(self, monkeypatch, *, pid=99):
        monkeypatch.setattr(rf, "_sessions_for", lambda r: [pid])
        monkeypatch.setattr(rf, "_proc_cwd", lambda p: self.repo)
        monkeypatch.setattr(rf, "check_sessions_vs_inputs", lambda r: [])
        # No git history in the fixture; the commit signal is covered separately.
        monkeypatch.setattr(rf, "_newest_commit_by", lambda cwd, agent: None)

    def send(self, when: str, *, frm: str | None = None) -> None:
        frm = frm or self.agent
        stem = f"{when.replace('-', '').replace(':', '')}-{frm}-to-human-probe"
        (self.root / ".agents" / "bus" / "active" / f"{stem}.md").write_text(
            f"---\nid: {stem}\nfrom: {frm}\nto: human\npriority: normal\ntype: info\n"
            f"timestamp: {when}\nstatus: pending\n---\n\n## Subject: probe\n\nbody\n",
            encoding="utf-8",
        )


class TestTheDeadLoopCaseIsCaught:
    def test_active_but_producing_nothing_is_QUIET(self, monkeypatch, tmp_path):
        """The seven-watchers shape: updated_at fresh, no work product for days."""
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(days=3))
        (found,) = rf.check_quiet_sessions(f.root)
        assert found.verdict == "quiet"
        assert found.evidence["idle_seconds"] > rf.QUIET_BAND_S

    def test_it_says_activity_is_fresh_so_nobody_goes_to_the_pane(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(days=3))
        (found,) = rf.check_quiet_sessions(f.root)
        assert "NOT" in found.reason and "halted" in found.reason
        assert "kill the loop" in found.remedy

    def test_the_escalated_band_names_the_loop_hypothesis(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(hours=9))
        f.arm(monkeypatch)
        f.send(ago(hours=9))
        (found,) = rf.check_quiet_sessions(f.root)
        assert found.evidence["escalated"] is True
        assert "cannot exit" in found.reason

    def test_a_recent_bus_message_clears_it(self, monkeypatch, tmp_path):
        """Progress, measured — the agent emitted something."""
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(minutes=10))
        assert rf.check_quiet_sessions(f.root) == []

    def test_another_agents_message_does_NOT_clear_it(self, monkeypatch, tmp_path):
        """`from:` must be the agent's own. Someone else's traffic is not its work."""
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(minutes=10), frm="other-agent")
        f.send(ago(days=3))
        (found,) = rf.check_quiet_sessions(f.root)
        assert found.verdict == "quiet"

    def test_a_recent_commit_clears_it(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(days=3))
        monkeypatch.setattr(
            rf, "_newest_commit_by", lambda cwd, agent: datetime.now(tz=timezone.utc)
        )
        assert rf.check_quiet_sessions(f.root) == []


class TestItAddsNoFalsePositivesToTheExpensiveDirection:
    def test_a_long_single_task_under_the_band_is_silent(self, monkeypatch, tmp_path):
        """A 40-minute test run emits no commit, no message, no transition — and
        must not be reported. This is the false positive cli-agent and I both
        named as the one that would erode the verdict."""
        f = Fleet(tmp_path, updated_at=ago(minutes=1), since=ago(minutes=40))
        f.arm(monkeypatch)
        f.send(ago(minutes=40))
        assert rf.check_quiet_sessions(f.root) == []

    def test_an_already_HALTED_session_is_not_also_reported_quiet(self, monkeypatch, tmp_path):
        """Activity stale is HALTED's case. Naming it twice with two different
        remedies is the misdirection this split exists to avoid."""
        f = Fleet(tmp_path, updated_at=ago(minutes=90), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(days=3))
        assert [x.verdict for x in rf.check_halted_sessions(f.root)] == ["halted"]
        assert rf.check_quiet_sessions(f.root) == []

    def test_a_STALE_INPUTS_session_is_not_claimed_either(self, monkeypatch, tmp_path):
        """The case the activity gate actually protects, found by sabotage.

        `check_halted_sessions` deliberately SKIPS a session whose snapshotted
        inputs are stale — it has no heartbeat hook loaded, so its silence is
        already explained and reported by check 1. That means such a session is
        absent from the halted set, and without the activity-freshness gate
        QUIET would pick it up and report an agent that is working fine.

        Removing `if (now - activity).total_seconds() > window: continue` passed
        the whole suite before this test existed, because every other case was
        covered by the halted-set exclusion instead.
        """
        f = Fleet(tmp_path, updated_at=ago(minutes=90), since=ago(days=3))
        f.arm(monkeypatch)
        monkeypatch.setattr(
            rf,
            "check_sessions_vs_inputs",
            lambda r: [rf.Finding("session pid 99", "session-inputs", "stale", "wiring")],
        )
        f.send(ago(days=3))
        assert rf.check_halted_sessions(f.root) == [], "precondition: HALTED skips stale inputs"
        assert rf.check_quiet_sessions(f.root) == [], (
            "activity is stale, so this is HALTED's population even though HALTED "
            "correctly declines to report it — QUIET must not claim it instead"
        )

    def test_an_idle_agent_is_never_quiet(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path, state="idle", updated_at=ago(minutes=2), since=ago(days=3))
        f.arm(monkeypatch)
        f.send(ago(days=3))
        assert rf.check_quiet_sessions(f.root) == []

    def test_halted_results_are_unchanged_by_this_check_existing(self, monkeypatch, tmp_path):
        """The guarantee given to cli-agent: every current HALTED result is
        identical. Asserted directly rather than promised."""
        f = Fleet(tmp_path, updated_at=ago(minutes=90), since=ago(days=3))
        f.arm(monkeypatch)
        (h,) = rf.check_halted_sessions(f.root)
        assert h.verdict == "halted"
        assert "unanswered interactive prompt" in h.reason


class TestItCannotSEEIsNotItIsFine:
    def test_no_work_product_at_all_is_NOT_CHECKED_not_quiet(self, monkeypatch, tmp_path):
        """no-silent-success, clause 2: an unperformed check never renders a
        verdict. A record with no `since`, no message and no commit means there
        is nothing to date from — which is different from being unproductive."""
        f = Fleet(tmp_path, updated_at=ago(minutes=2))
        (f.root / ".agents" / "status" / f"{f.agent}.yaml").write_text(
            f"agent: {f.agent}\nstate: working\ntask: null\nupdated_at: '{ago(minutes=2)}'\n",
            encoding="utf-8",
        )
        f.arm(monkeypatch)
        (found,) = rf.check_quiet_sessions(f.root)
        assert found.verdict == "not-checked"
        assert "nothing to date from" in found.reason or "no bus message" in found.reason

    def test_unenumerable_processes_is_NOT_CHECKED(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path)
        monkeypatch.setattr(rf, "_sessions_for", lambda r: None)
        (found,) = rf.check_quiet_sessions(f.root)
        assert found.verdict == "not-checked"


class TestTheSignalChoiceIsHonest:
    def test_updated_at_is_NOT_a_work_product(self):
        """The whole point. If `updated_at` ever counts as progress this check
        becomes a second copy of HALTED and the dead-loop case goes dark again."""
        src = Path(rf.__file__).read_text(encoding="utf-8")
        body = src[src.index("def _newest_work_product") : src.index("def check_quiet_sessions")]
        assert "updated_at" not in body.split('"""')[2], "updated_at must not be a candidate"

    def test_since_IS_a_work_product_because_it_needs_a_declaration(self, monkeypatch, tmp_path):
        f = Fleet(tmp_path, updated_at=ago(minutes=2), since=ago(minutes=5))
        f.arm(monkeypatch)
        assert rf.check_quiet_sessions(f.root) == []

    def test_quiet_is_a_declared_verdict(self):
        assert "quiet" in rf.Verdict.__args__

    def test_the_aggregator_actually_CALLS_it(self):
        """An unconsumed check is inert code wearing a verdict. Asserted against
        the source because the aggregator short-circuits on a non-program root,
        so a behavioural test here would prove nothing about wiring."""
        src = Path(rf.__file__).read_text(encoding="utf-8")
        agg = src[src.index("out.extend(check_sessions_vs_inputs") :]
        agg = agg[: agg.index("return out")]
        assert "check_quiet_sessions(otaman_root)" in agg

    def test_the_bands_are_advisory_and_generous(self):
        assert rf.QUIET_BAND_S == 2 * 3600
        assert rf.QUIET_ESCALATED_S == 6 * 3600
        assert rf.QUIET_BAND_S > rf.HALT_WINDOW_DEFAULT_S, (
            "a band tighter than HALTED's window would fire on sessions HALTED "
            "has not even considered yet"
        )
