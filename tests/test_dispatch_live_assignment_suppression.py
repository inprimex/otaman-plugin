"""A live, unresolved assignment suppresses re-dispatch (pmeets via deploy).

Until now a FILED COMPLETION was the only thing that stopped a re-dispatch.
So a task that had been dispatched but not yet completed — the normal state of
in-flight work — went out again on every subsequent tasks.md commit.

MEASURED ON otaman-dev, 20261008T091419:

    357 dispatches across 172 distinct (change, recipient) pairs
    185 re-emissions = 52% of all dispatch traffic
    worst cases 7x

Twenty dispatches exist for otaman-meta-merge-gate alone, seven rounds to
three recipients, for work that was in flight the whole time.

WHAT COUNTS AS LIVE — and the line matters:

    unacked        LIVE     just sent, recipient has not looked
    acked `read`   LIVE     "seen, queued" — exactly what must not duplicate
    acked `resolved`  NOT   recipient says done; if nothing was filed, the
                            MISSING FILING is the defect and re-dispatch is
                            how the fleet notices. Suppressing here would
                            hide it.

That last row is deliberate. deploy's analysis showed spec-agent takes 38% of
all dispatch traffic at a 2.7x dispatch-to-filing ratio precisely because
they tick their own tasks.md and file nothing — and a tick is invisible to a
consult that reads filings. The fix for that is filing, not a wider
suppression here.
"""

from __future__ import annotations

import pathlib

import pytest

from otaman_plugin.map_tasks import _consult_filed, _live_assignment_task_ids

FEATURE = "acme-change"


def _bus(tmp_path: pathlib.Path) -> pathlib.Path:
    active = tmp_path / ".agents" / "bus" / "active"
    (active / "acks").mkdir(parents=True)
    return active


def _dispatch(
    active: pathlib.Path,
    owner: str,
    *task_lines: str,
    stem: str = "20261008T120000",
    ack: str | None = None,
) -> None:
    name = f"{stem}-otaman-to-{owner}-tasks-{FEATURE}"
    body = ["---", "type: task-assignment", f"to: {owner}", "---", ""]
    body += [f"- [ ] {line}" for line in task_lines]
    (active / f"{name}.md").write_text("\n".join(body) + "\n", encoding="utf-8")
    if ack is not None:
        (active / "acks" / f"{name}.{owner}.ack").write_text(ack, encoding="utf-8")


class TestWhatCountsAsLive:
    def test_an_unacked_assignment_is_live(self, tmp_path):
        _dispatch(_bus(tmp_path), "plugin-agent", "1.1 @otaman-plugin do a thing")
        live, problems = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {"plugin-agent": {"1.1"}}
        assert problems == []

    def test_an_assignment_acked_READ_is_still_live(self, tmp_path):
        """ "Seen, queued, in flight" is the case that must not duplicate."""
        _dispatch(_bus(tmp_path), "cli-agent", "2.1 @otaman-cli a thing", ack="read")
        live, _ = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {"cli-agent": {"2.1"}}

    def test_an_assignment_acked_RESOLVED_is_NOT_live(self, tmp_path):
        """The recipient says done. If no completion was filed, the missing
        filing is the defect — suppressing here would hide it."""
        _dispatch(_bus(tmp_path), "core-agent", "3.1 @otaman-core a thing", ack="resolved")
        live, _ = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {}

    def test_a_double_appended_ack_is_read_correctly(self, tmp_path):
        """51 ack files on this tenant contain `readread` / `resolvedresolved`
        from a double-append somewhere. Not my bug, but a substring match has
        to get both right or suppression flips on corrupt data."""
        active = _bus(tmp_path)
        _dispatch(active, "a-agent", "1.1 @otaman-a x", stem="20261008T120001", ack="readread")
        _dispatch(
            active, "b-agent", "1.2 @otaman-b y", stem="20261008T120002", ack="resolvedresolved"
        )
        live, _ = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {"a-agent": {"1.1"}}, "readread must stay live, resolvedresolved must not"

    def test_only_THIS_feature_is_consulted(self, tmp_path):
        """A live assignment for another change must not suppress this one."""
        active = _bus(tmp_path)
        other = "20261008T120003-otaman-to-plugin-agent-tasks-some-other-change.md"
        (active / other).write_text(
            "---\ntype: task-assignment\n---\n\n- [ ] 1.1 @otaman-plugin elsewhere\n",
            encoding="utf-8",
        )
        live, _ = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {}

    def test_several_task_ids_in_one_assignment_all_count(self, tmp_path):
        _dispatch(
            _bus(tmp_path),
            "plugin-agent",
            "1.1 @otaman-plugin first",
            "1.3 @otaman-plugin second",
        )
        live, _ = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {"plugin-agent": {"1.1", "1.3"}}


class TestAbsentBusIsAnAnswerUnreadableBusIsNot:
    """The distinction the existing suite caught me getting wrong.

    My first version reported "SKIPPED — no bus" as a problem, which made the
    could-not-consult warning fire on every first-ever dispatch.
    `test_available_reader_reports_no_problem` refused it, on the grounds that
    "a warning that is always on is a warning nobody reads" — and it was
    right: an ABSENT bus is a determinate answer (nothing dispatched, so
    nothing live), whereas an UNREADABLE one is genuinely indeterminate.
    """

    def test_an_absent_bus_is_not_a_problem(self, tmp_path):
        live, problems = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {}
        assert problems == [], "the always-on warning is back"

    def test_an_unreadable_bus_IS_a_problem(self, tmp_path, monkeypatch):
        """Indeterminate, so it must say so rather than suppressing nothing
        silently — which is indistinguishable from a clean scan."""
        _bus(tmp_path)

        def _boom(self, pattern):
            raise OSError("permission denied")

        monkeypatch.setattr(pathlib.Path, "glob", _boom)
        live, problems = _live_assignment_task_ids(tmp_path, FEATURE, {})
        assert live == {}
        assert problems and "SKIPPED" in problems[0]
        assert "OSError" in problems[0]


class TestTheFourOutcomesStayDistinct:
    """nss clause 1. "skipped" collapsing filed-complete and already-live
    would leave an operator unable to tell a correct skip from a stuck
    assignment nobody is acting on."""

    def _tasks(self, owner="plugin-agent"):
        return [
            {"text": "1.1 @otaman-plugin a thing", "done": False, "owner": owner},
            {"text": "1.2 @otaman-plugin another", "done": False, "owner": owner},
        ]

    def test_already_live_is_reported_separately_from_filed_complete(self, tmp_path):
        _dispatch(_bus(tmp_path), "plugin-agent", "1.1 @otaman-plugin a thing")
        tasks = self._tasks()
        filed, already_live, retracted, problems = _consult_filed(
            tasks, tmp_path / "tasks.md", tmp_path, FEATURE, {}
        )
        assert [t[:3] for t in already_live] == ["1.1"]
        assert filed == []
        assert retracted == []
        assert problems == []

    def test_a_suppressed_task_is_marked_done_for_dispatch(self, tmp_path):
        _dispatch(_bus(tmp_path), "plugin-agent", "1.1 @otaman-plugin a thing")
        tasks = self._tasks()
        _consult_filed(tasks, tmp_path / "tasks.md", tmp_path, FEATURE, {})
        assert tasks[0]["done"] is True
        assert tasks[0].get("already_live") is True
        assert tasks[1]["done"] is False, "an unrelated task must still dispatch"

    def test_it_does_not_claim_the_task_was_FILED(self, tmp_path):
        """The flags are different facts: one says evidence of completion
        exists, the other says nobody has answered yet."""
        _dispatch(_bus(tmp_path), "plugin-agent", "1.1 @otaman-plugin a thing")
        tasks = self._tasks()
        _consult_filed(tasks, tmp_path / "tasks.md", tmp_path, FEATURE, {})
        assert tasks[0].get("filed_complete") is not True

    def test_a_task_with_no_owner_is_never_suppressed(self, tmp_path):
        """Suppression is per (owner, task). An unowned task has nobody who
        could already be holding it."""
        _dispatch(_bus(tmp_path), "plugin-agent", "1.1 @otaman-plugin a thing")
        tasks = [{"text": "1.1 @otaman-plugin a thing", "done": False, "owner": None}]
        _, already_live, _, _ = _consult_filed(tasks, tmp_path / "tasks.md", tmp_path, FEATURE, {})
        assert already_live == []


class TestTheRealCorpus:
    """The live tenant, which is why this exists at all."""

    @pytest.mark.skipif(
        not (pathlib.Path(__file__).resolve().parents[2] / "otaman-meta" / ".agents").is_dir(),
        reason="otaman-meta checkout not present",
    )
    def test_omg_has_live_assignments_that_would_have_been_re_dispatched(self):
        meta = pathlib.Path(__file__).resolve().parents[2] / "otaman-meta"
        live, problems = _live_assignment_task_ids(meta, "otaman-meta-merge-gate", {})
        assert problems == []
        assert live, (
            "no live assignments found for a change with 20 dispatches on disk — "
            "the consult is not reading the corpus"
        )


class TestTwoOneTheWriterAndTheReaderShareONEDerivation:
    """The defect: the writer truncated the feature slug to 30 characters and
    the reader globbed the FULL name, so suppression could only ever match a
    change whose name was short enough not to be cut.

    MEASURED against the live bus before the fix:

        observers-schema-ratification (29)       reader found 6 of 6
        task-dispatch-routing-precedence (32)    reader found 0 of 2
        dispatch-idempotency-and-terminal-clear  reader found 0 of 9

    So the suppression written because re-dispatch was 52% of all dispatch
    traffic never fired for a long change name — and reported NO problems while
    not firing, which makes "found nothing live" and "could not match anything"
    the same observable. That is the exact failure the consult exists to end,
    occurring inside the consult.

    It was found because the dispatcher re-dispatched this very change's tasks
    while the original assignment was still live and unacked.
    """

    LONG = "dispatch-idempotency-and-terminal-clear"

    def test_the_writers_filename_is_matched_by_the_readers_pattern(self, tmp_path):
        """The invariant, asserted directly rather than through behaviour: if
        these two ever disagree again, suppression silently stops working."""
        import fnmatch

        from otaman_plugin.map_tasks import dispatch_slug

        slug = dispatch_slug(self.LONG)
        written = f"20261210T101346-otaman-to-plugin-agent-tasks-{slug}.md"
        assert fnmatch.fnmatch(written, f"*-otaman-to-*-tasks-{slug}.md")

    def test_a_long_change_name_is_truncated_the_same_way_on_both_sides(self):
        from otaman_plugin.map_tasks import _DISPATCH_SLUG_MAX, dispatch_slug

        slug = dispatch_slug(self.LONG)
        assert len(slug) <= _DISPATCH_SLUG_MAX
        assert slug != self.LONG, "this fixture must exercise the truncating case"

    def test_a_short_change_name_is_unchanged(self):
        """The regression that matters in the other direction: the names that
        already worked must keep working."""
        from otaman_plugin.map_tasks import dispatch_slug

        assert dispatch_slug("observers-schema-ratification") == "observers-schema-ratification"

    def test_there_is_only_ONE_derivation_in_the_module(self):
        """Two matching constants is the same defect waiting for someone to
        edit one of them."""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parent.parent / "src" / "otaman_plugin" / "map_tasks.py"
        ).read_text(encoding="utf-8")
        # Matched on an ASSIGNMENT, not on the token: `dispatch_slug`'s own
        # docstring quotes the old implementation to say what it replaced, and
        # a token match flagged that explanation. Third time today a test of
        # mine matched its own prose instead of the code it was about.
        assert "slug = feature_name.lower()" not in src, "the hand-rolled slug is back"
        assert src.count("def dispatch_slug") == 1
        assert src.count("slug = dispatch_slug(") >= 1, "the writer must use the shared one"


class TestTwoOneASharedSlugMustNotSuppressACROSSChanges:
    """A truncated slug is shared by any change with the same first 30
    characters, so the filename narrows the search and the BODY decides.

    A wrongly suppressed assignment is invisible — nobody looks for a message
    that never arrived — so this direction is the dangerous one.
    """

    @staticmethod
    def _declared(body: str):
        from otaman_plugin.map_tasks import declared_feature_of

        return declared_feature_of(body)

    def test_the_declared_feature_is_read_from_the_body(self):
        body = 'The following tasks from the feature "some-change-alpha" are assigned to you:'
        assert self._declared(body) == "some-change-alpha"

    def test_the_subject_wording_is_also_accepted(self):
        assert self._declared('## Subject: Tasks assigned from "some-change-alpha"') == (
            "some-change-alpha"
        )

    def test_a_body_declaring_nothing_returns_None(self):
        """Accepted rather than refused at the call site: older assignments
        predate the wording, and refusing them would reintroduce the
        re-dispatch this consult exists to stop."""
        assert self._declared("no declaration here") is None

    def test_two_changes_sharing_a_thirty_character_prefix_produce_one_slug(self):
        """The collision this guards. If these differed, the body check would
        be unnecessary — it is necessary because they do not."""
        from otaman_plugin.map_tasks import dispatch_slug

        a = "dispatch-idempotency-and-terminal-clear"
        b = "dispatch-idempotency-and-terminal-xyz"
        assert dispatch_slug(a) == dispatch_slug(b)


class TestTwoThreeTheBlindSpotRegisterIsExecutableAndFRESH:
    """design D6: an executable register of the shapes NOT suppressed, each with
    a reason, plus a test that fails when the guard's shape changes."""

    def test_every_entry_names_a_shape_a_reason_and_an_anchor(self):
        from otaman_plugin.map_tasks import SUPPRESSION_BLIND_SPOTS

        assert SUPPRESSION_BLIND_SPOTS, "an empty register is the silence D6 forbids"
        for entry in SUPPRESSION_BLIND_SPOTS:
            assert entry["shape"].strip()
            assert len(entry["reason"].strip()) > 40, (
                f"{entry['shape']!r} has a reason too short to be one: {entry['reason']!r}"
            )
            assert entry["anchor"].strip(), (
                f"{entry['shape']!r} has no evidence anchor — an unanchored limit is "
                "indistinguishable from an oversight"
            )

    def test_the_three_authoring_time_blind_spots_are_all_registered(self):
        from otaman_plugin.map_tasks import SUPPRESSION_BLIND_SPOTS

        shapes = " ".join(e["shape"] for e in SUPPRESSION_BLIND_SPOTS)
        assert "acked" in shapes
        assert "text" in shapes
        assert "off-bus" in shapes

    def test_the_FIXED_truncation_defect_is_NOT_in_the_register(self):
        """A register is for limits you keep, not defects you fixed. Listing a
        caught shape as a blind spot is how the list stops being read."""
        from otaman_plugin.map_tasks import SUPPRESSION_BLIND_SPOTS

        text = " ".join(e["shape"] + e["reason"] for e in SUPPRESSION_BLIND_SPOTS)
        assert "truncat" not in text.lower()

    def test_changing_the_guards_SIGNALS_forces_the_register_to_be_restated(self):
        """The tripwire, and the honest limit of it: this cannot discover a
        blind spot nobody has thought of — the truncation defect sat in this
        module for weeks and no test could have named it. What it catches is the
        next person widening or narrowing the guard and leaving the register
        describing the old one."""
        from otaman_plugin.map_tasks import SUPPRESSION_SIGNALS

        assert SUPPRESSION_SIGNALS == (
            "filed-complete",
            "live-unacked-assignment",
            "retraction-by-untick",
        ), (
            "the suppression signals changed. Re-read SUPPRESSION_BLIND_SPOTS and "
            "update it before updating this assertion — that order is the point."
        )

    def test_each_declared_signal_is_actually_implemented(self):
        """A register that lists signals the code does not have is as misleading
        as one that omits signals it does."""
        from pathlib import Path

        src = (
            Path(__file__).resolve().parent.parent / "src" / "otaman_plugin" / "map_tasks.py"
        ).read_text(encoding="utf-8")
        assert "filed_complete" in src
        assert "already_live" in src
        assert "retracted" in src


class TestTwoOneTheREADERItselfFindsALongNamedChange:
    """Sabotage found both of the tests above to be vacuous as integration
    checks, which is why this class exists.

    Reverting the reader to glob the UNTRUNCATED name — the original defect —
    passed every test in this file, because those assert on `dispatch_slug` and
    `declared_feature_of` in ISOLATION and never drive the reader. Removing the
    body confirmation passed too, for the same reason. Testing the helpers is
    not testing the thing built out of them.
    """

    LONG = "dispatch-idempotency-and-terminal-clear"
    SIBLING = "dispatch-idempotency-and-terminal-xyz"

    @staticmethod
    def _bus(tmp_path, feature: str, owner: str = "plugin-agent", task_id: str = "2.1"):
        """A bus with one live, unacked assignment for *feature*."""
        from otaman_plugin.map_tasks import dispatch_slug

        root = tmp_path
        active = root / ".agents" / "bus" / "active"
        (active / "acks").mkdir(parents=True, exist_ok=True)
        stem = f"20261210T101346-otaman-to-{owner}-tasks-{dispatch_slug(feature)}"
        (active / f"{stem}.md").write_text(
            "---\n"
            f"id: 20261210T101346-tasks-{dispatch_slug(feature)}\n"
            "from: otaman\n"
            f"to: {owner}\n"
            "type: task-assignment\n"
            "status: pending\n"
            "---\n\n"
            f'## Subject: Tasks assigned from "{feature}"\n\n'
            f'The following tasks from the feature "{feature}" are assigned to you:\n\n'
            f"- [ ] {task_id} do the thing (otaman-plugin)\n",
            encoding="utf-8",
        )
        return root

    def test_the_reader_FINDS_a_live_assignment_for_a_long_change_name(self, tmp_path):
        """The defect, end to end. Before the fix this returned an empty map
        and no problems: 0 of 9 real assignments on the live bus."""
        from otaman_plugin.map_tasks import _live_assignment_task_ids

        root = self._bus(tmp_path, self.LONG)
        live, problems = _live_assignment_task_ids(root, self.LONG, {})
        assert problems == []
        assert live.get("plugin-agent") == {"2.1"}, (
            f"the reader did not see a live assignment for a {len(self.LONG)}-character "
            f"change name: {live}"
        )

    def test_it_still_finds_one_for_a_SHORT_change_name(self, tmp_path):
        from otaman_plugin.map_tasks import _live_assignment_task_ids

        short = "observers-schema-ratification"
        root = self._bus(tmp_path, short)
        live, _ = _live_assignment_task_ids(root, short, {})
        assert live.get("plugin-agent") == {"2.1"}

    def test_it_does_NOT_suppress_across_two_changes_sharing_a_slug(self, tmp_path):
        """The dangerous direction. Both names truncate to one slug, so the
        filename alone cannot tell them apart — and a wrongly suppressed
        assignment is invisible, because nobody looks for a message that never
        arrived."""
        from otaman_plugin.map_tasks import _live_assignment_task_ids, dispatch_slug

        assert dispatch_slug(self.LONG) == dispatch_slug(self.SIBLING), (
            "this fixture only tests anything while the two slugs collide"
        )
        root = self._bus(tmp_path, self.LONG)
        live, problems = _live_assignment_task_ids(root, self.SIBLING, {})
        assert problems == []
        assert live == {}, (
            f"an assignment for {self.LONG!r} was treated as live for {self.SIBLING!r}: {live}"
        )

    def test_an_assignment_acked_resolved_is_not_live(self, tmp_path):
        """The pre-existing contract, re-asserted through the reader so the
        rewrite cannot have broken it."""
        from otaman_plugin.map_tasks import _live_assignment_task_ids, dispatch_slug

        root = self._bus(tmp_path, self.LONG)
        stem = f"20261210T101346-otaman-to-plugin-agent-tasks-{dispatch_slug(self.LONG)}"
        acks = root / ".agents" / "bus" / "active" / "acks"
        (acks / f"{stem}.plugin-agent.ack").write_text("resolved\n", encoding="utf-8")
        live, _ = _live_assignment_task_ids(root, self.LONG, {})
        assert live == {}

    def test_an_assignment_acked_READ_is_still_live(self, tmp_path):
        """`read` means seen and queued — exactly the case that must not be
        duplicated."""
        from otaman_plugin.map_tasks import _live_assignment_task_ids, dispatch_slug

        root = self._bus(tmp_path, self.LONG)
        stem = f"20261210T101346-otaman-to-plugin-agent-tasks-{dispatch_slug(self.LONG)}"
        acks = root / ".agents" / "bus" / "active" / "acks"
        (acks / f"{stem}.plugin-agent.ack").write_text("read\n", encoding="utf-8")
        live, _ = _live_assignment_task_ids(root, self.LONG, {})
        assert live.get("plugin-agent") == {"2.1"}
