"""Routing follows declared ownership, never a keyword guess.

task-dispatch-routing-precedence 1.1-1.3, 2.1-2.6.

WHAT WAS THERE. `infer_repo_from_task` resolved a task by looking for a repo
name as a bare SUBSTRING of the task text, then by frontend/backend keyword
sets. It had ZERO test coverage — it appeared in exactly two places, its
definition and its one call site, and nowhere under tests/ — so this file is
net-new surface, not a modification of existing assertions.

MEASURED ON THIS FLEET'S REAL REPO NAMES before deleting it:

    otaman-web    <- "Document the web UI flow in references/"
    otaman-web    <- "Refactor the component layout in the docs site"
    otaman-core   <- "Mention otaman-core's predicate in the plugin hook"

A docs task routes to otaman-web because "component" and "layout" are in a
frontend keyword set; a plugin task routes to core-agent for mentioning core in
prose. Design D1 deletes it outright with no flag to revive it, and these tests
are what stop it coming back in another shape.

THE TWO DEFECTS THIS ALSO CLOSES, both measured on the real parser:

  1. An annotation was recognised only at the END of a task's FIRST line
     (`@([\\w-]+)\\s*$`). A mid-line or continuation-line annotation parsed as
     unannotated — and then reached the right owner anyway, by accident,
     because the keyword matcher found the annotation text still sitting in the
     task body. Delete the matcher without fixing the anchor and that task goes
     silently unrouted, which is why 1.2 and 2.1 are one change.

  2. The DROP detector never fired. It re-searched `task["text"]` for an
     annotation, and the parser had already stripped the annotation out of that
     field — so it matched only annotations the parser had failed to parse, and
     reported zero drops for `@otaman-haulops-firmware`, the exact case its own
     comment cited.
"""

from __future__ import annotations

import json
import pathlib
import subprocess
import sys
import tempfile

import pytest

from otaman_plugin.map_tasks import (
    ROUTED_BY_ANNOTATION,
    ROUTED_BY_HEADER,
    map_tasks_to_owners,
    parse_tasks_md,
    resolve_task_owner,
)

REPO = pathlib.Path(__file__).resolve().parent.parent

OWNERSHIP = {
    "otaman-plugin": "plugin-agent",
    "otaman-core": "core-agent",
    "otaman-cli": "cli-agent",
    "otaman-specs": "spec-agent",
}


def parse(md: str) -> list[dict]:
    with tempfile.TemporaryDirectory() as td:
        p = pathlib.Path(td) / "tasks.md"
        p.write_text(md, encoding="utf-8")
        return parse_tasks_md(p)


def route(md: str, **kw) -> list[dict]:
    return map_tasks_to_owners(parse(md), OWNERSHIP, **kw)


class TestOneOneATaskIsABlockNotALine:
    def test_a_continuation_line_is_part_of_the_task(self):
        tasks = parse("- [ ] 1.1 a wrapped task\n      and its second line\n")
        assert len(tasks) == 1
        assert "and its second line" in tasks[0]["block"]

    def test_a_blank_line_does_not_end_a_block(self):
        """A wrapped task with a blank line before its continuation is common,
        and treating the blank as a terminator lost half the task."""
        tasks = parse("- [ ] 1.1 first\n\n      continued after a blank\n")
        assert len(tasks) == 1
        assert "continued after a blank" in tasks[0]["block"]

    def test_the_next_task_DOES_end_a_block(self):
        tasks = parse("- [ ] 1.1 first\n      more\n- [ ] 1.2 second\n")
        assert len(tasks) == 2
        assert "second" not in tasks[0]["block"]

    def test_a_header_ends_a_block(self):
        tasks = parse("## A\n- [ ] 1.1 first\n      more\n## B\n- [ ] 2.1 second\n")
        assert [t["group"] for t in tasks] == ["A", "B"]
        assert "second" not in tasks[0]["block"]

    def test_the_display_text_is_still_the_first_line(self):
        """`text` feeds reports and bus messages; widening it to the whole
        block would change every rendered assignment."""
        tasks = parse("- [ ] 1.1 first line\n      second line\n")
        assert tasks[0]["text"] == "1.1 first line"


class TestOneTwoTheAnnotationIsFoundANYWHEREInTheBlock:
    def test_at_the_end_of_the_first_line(self):
        tasks = route("- [ ] 1.1 do it @otaman-plugin\n")
        assert tasks[0]["owner"] == "plugin-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_ANNOTATION

    def test_MID_LINE(self):
        """The anchor this change removes was `@([\\w-]+)\\s*$` — end of the
        first line only."""
        tasks = route("- [ ] 1.1 do it @otaman-plugin and then more words\n")
        assert tasks[0]["owner"] == "plugin-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_ANNOTATION

    def test_on_a_CONTINUATION_line(self):
        tasks = route("- [ ] 1.1 do it\n      with the annotation here @otaman-plugin\n")
        assert tasks[0]["owner"] == "plugin-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_ANNOTATION

    def test_a_trailing_annotation_is_still_stripped_from_the_display_text(self):
        tasks = parse("- [ ] 1.1 do it @otaman-plugin\n")
        assert tasks[0]["text"] == "1.1 do it"
        assert tasks[0]["annotation"] == "otaman-plugin"

    def test_a_mid_line_annotation_is_LEFT_in_the_display_text(self):
        """Removing it from mid-sentence would mangle the task's wording. The
        annotation is recorded separately, so nothing needs to be cut out."""
        tasks = parse("- [ ] 1.1 do it @otaman-plugin and then more words\n")
        assert "@otaman-plugin" in tasks[0]["text"]
        assert tasks[0]["annotation"] == "otaman-plugin"

    def test_the_bold_prefix_form_still_routes(self):
        tasks = route("- [ ] **otaman-core**: do the thing\n")
        assert tasks[0]["owner"] == "core-agent"


class TestOneThreeTheHeaderIsAResolvedCandidate:
    def test_a_header_naming_a_repo_routes_its_tasks(self):
        tasks = route("## 1. Core — the canonical shape (otaman-core)\n- [ ] 1.1 do it\n")
        assert tasks[0]["owner"] == "core-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_HEADER

    def test_a_header_naming_an_AGENT_routes_its_tasks(self):
        """Real headers in this program name the agent as often as the repo:
        `## 1. core-agent — otaman-core (shared types)`."""
        tasks = route("## 1. cli-agent — the console half\n- [ ] 1.1 do it\n")
        assert tasks[0]["owner"] == "cli-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_HEADER

    def test_a_header_with_no_routing_information_leaves_the_task_unrouted(self):
        tasks = route("## 1. Implementation\n- [ ] 1.1 do it\n")
        assert tasks[0]["owner"] == ""
        assert tasks[0]["routed_by"] is None

    def test_an_annotation_BEATS_the_header(self):
        """Precedence, asserted where it could silently invert."""
        tasks = route("## 1. core-agent — core work\n- [ ] 1.1 do it @otaman-plugin\n")
        assert tasks[0]["owner"] == "plugin-agent"
        assert tasks[0]["routed_by"] == ROUTED_BY_ANNOTATION

    def test_the_group_is_still_recorded(self):
        tasks = route("## 1. Implementation\n- [ ] 1.1 do it\n")
        assert tasks[0]["group"] == "1. Implementation"


class TestTwoOneTheKeywordGUESSIsGone:
    """D1: delete `infer_repo_from_task` and its keyword sets entirely, with no
    flag to revive them."""

    def test_the_function_no_longer_exists(self):
        import otaman_plugin.map_tasks as mt

        assert not hasattr(mt, "infer_repo_from_task")

    def test_no_keyword_set_survives_anywhere_in_the_module(self):
        src = (REPO / "src" / "otaman_plugin" / "map_tasks.py").read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        for kw in ("frontend_keywords", "backend_keywords", "endpoint", "migration"):
            assert kw not in code, f"a keyword heuristic came back: {kw!r}"

    def test_a_task_MENTIONING_a_repo_in_prose_is_not_routed_to_it(self):
        """The measured misroute: a plugin task that mentions otaman-core went
        to core-agent, because the first check was a bare substring match."""
        tasks = route("- [ ] 1.1 Mention otaman-core's predicate in the plugin hook\n")
        assert tasks[0]["owner"] == "", f"prose still routes: got {tasks[0]['owner']!r}"

    @pytest.mark.parametrize(
        "text",
        [
            "Document the web UI flow in references/",
            "Refactor the component layout in the docs site",
            "Update the API endpoint for the dashboard page",
            "Add a database migration for the audit log",
        ],
    )
    def test_the_measured_misroutes_all_resolve_to_NOBODY_now(self, text):
        tasks = route(f"- [ ] {text}\n")
        assert tasks[0]["owner"] == ""
        assert tasks[0]["routed_by"] is None


class TestTwoTwoAmbiguityIsNeverResolvedByIterationOrder:
    MD = "## 4. Ambiguous — otaman-core and otaman-cli\n- [ ] 4.1 do it\n"

    def test_two_owners_at_one_level_yields_unrouted(self):
        tasks = route(self.MD)
        assert tasks[0]["owner"] == ""

    def test_it_NAMES_the_competitors(self):
        tasks = route(self.MD)
        assert "cli-agent" in tasks[0]["drop_reason"]
        assert "core-agent" in tasks[0]["drop_reason"]

    def test_the_outcome_does_not_depend_on_ownership_order(self):
        """The actual guarantee. A dict-order-dependent resolver would pass a
        single-ordering test and still be a coin flip in production."""
        forward = map_tasks_to_owners(parse(self.MD), OWNERSHIP)[0]["owner"]
        reversed_map = dict(reversed(list(OWNERSHIP.items())))
        backward = map_tasks_to_owners(parse(self.MD), reversed_map)[0]["owner"]
        assert forward == backward == ""

    def test_two_MENTIONS_of_one_owner_is_not_ambiguous(self):
        """`## 0. Questions stage — @otaman-specs (spec-agent)` names the repo
        and its agent; that is one owner, not two."""
        task = resolve_task_owner(
            {"annotation": None, "group": "1. otaman-core work by core-agent", "text": "x"},
            OWNERSHIP,
        )
        assert task["owner"] == "core-agent"

    def test_a_longer_repo_name_is_not_shadowed_by_a_shorter_one(self):
        own = {"otaman-core": "core-agent", "otaman-core-extras": "extras-agent"}
        task = resolve_task_owner(
            {"annotation": None, "group": "1. otaman-core-extras work", "text": "x"}, own
        )
        assert task["owner"] == "extras-agent"


class TestTwoThreeAnUnknownAnnotationIsADropAndStopsResolution:
    def test_it_is_reported_as_a_drop_with_a_reason(self):
        tasks = route("- [ ] 1.1 do it @otaman-haulops-firmware\n")
        assert tasks[0]["owner"] == ""
        assert "resolves to no owner" in tasks[0]["drop_reason"]

    def test_resolution_STOPS_rather_than_falling_through_to_the_header(self):
        """design D5. Falling through would silently reassign work that named
        its destination — the loudest possible way to be wrong quietly."""
        tasks = route("## 1. core-agent — core work\n- [ ] 1.1 do it @otaman-haulops-firmware\n")
        assert tasks[0]["owner"] == ""
        assert tasks[0]["routed_by"] is None

    def test_the_haulops_case_is_no_longer_silent(self):
        """The regression that matters. The old detector re-searched `text`,
        from which the parser had already removed the annotation, so this exact
        fixture reported ZERO drops."""
        tasks = route("- [ ] 1.1 do it @otaman-haulops-firmware\n")
        dropped = [t for t in tasks if t.get("drop_reason")]
        assert len(dropped) == 1, "the haulops silence is back"


class TestTwoFourSpecsAndHumanStagesNeverDispatch:
    @pytest.mark.parametrize(
        "header",
        [
            "5. Verification gate (otaman-specs)",
            "0. Questions stage — @otaman-specs (spec-agent) + Roman",
            "6. Human sign-off",
            "7. HITL review",
            "8. Verify the delta",
        ],
    )
    def test_such_a_group_routes_to_nobody(self, header):
        tasks = route(f"## {header}\n- [ ] 1.1 do it\n", specs_repo="otaman-specs")
        assert tasks[0]["owner"] == "", f"{header!r} dispatched to {tasks[0]['owner']!r}"

    def test_even_when_the_header_also_names_a_CODE_repo(self):
        """The dangerous shape: a verification stage that mentions the repo
        under test would otherwise route the gate to the agent it checks."""
        tasks = route(
            "## 5. Verification gate — assert otaman-core's predicate\n- [ ] 1.1 do it\n",
            specs_repo="otaman-specs",
        )
        assert tasks[0]["owner"] == ""

    def test_an_explicit_annotation_still_wins_over_the_group(self):
        """Precedence is precedence: if a task under a verification heading is
        explicitly annotated, someone said so on purpose."""
        tasks = route(
            "## 5. Verification gate\n- [ ] 1.1 do it @otaman-plugin\n",
            specs_repo="otaman-specs",
        )
        assert tasks[0]["owner"] == "plugin-agent"

    def test_a_normal_header_is_unaffected(self):
        tasks = route(
            "## 2. Plugin — the consumer (otaman-plugin)\n- [ ] 1.1 do it\n",
            specs_repo="otaman-specs",
        )
        assert tasks[0]["owner"] == "plugin-agent"


class TestTwoFiveTheSummaryNamesItsChangeAndItsRealCause:
    """Both obligations from the corrected D7 (spec-agent 20261210T123507,
    specs #580).

    The rationale D7 originally gave was wrong — spec-agent asserted the two
    contradictory lines could not come from one dispatcher run, then observed
    them doing exactly that. Mechanism, verified in this module: `pending_tasks`
    filters on `done` while `assigned` counts over ALL tasks, so a change whose
    tasks are all complete yields assigned>0 and created==0 — and the
    zero-dispatch branch then claimed none were annotated, which was false.
    """

    @staticmethod
    def _run(md: str, tmp_path, change: str = "my-change") -> tuple[int, str, dict]:
        """Drive the real script, mirroring test_map_tasks.py's harness.

        Two details copied rather than reinvented, because both cost a failing
        run here first: `feature_name` comes from the tasks.md PARENT DIRECTORY
        (main() takes one positional path and no --feature), and OTAMAN_ROOT /
        MAESTRO_ROOT must be stripped from the child's env — the autouse
        isolate_bus fixture pins them at a sandbox the child would otherwise
        resolve instead of this fixture.
        """
        import os

        project = tmp_path / "my-project"
        (project / ".agents" / "bus" / "active").mkdir(parents=True)
        (project / "platform.yaml").write_text(
            "project: test\nversion: '1.0'\n"
            "specs:\n  path: ../otaman-specs\n"
            "repos:\n"
            "  - name: otaman-plugin\n    path: ../otaman-plugin\n    owner: plugin-agent\n"
            "  - name: otaman-core\n    path: ../otaman-core\n    owner: core-agent\n",
            encoding="utf-8",
        )
        change_dir = project / "openspec" / "changes" / change
        change_dir.mkdir(parents=True)
        tasks_md = change_dir / "tasks.md"
        tasks_md.write_text(md, encoding="utf-8")

        env = {k: v for k, v in os.environ.items() if k not in ("OTAMAN_ROOT", "MAESTRO_ROOT")}
        # The child gets its import path EXPLICITLY rather than inheriting it.
        # pyproject's `pythonpath` serves pytest, not a subprocess it spawns,
        # so without this the child exits 2 with "cannot import
        # otaman_plugin.map_tasks" — green in CI, where the package is
        # installed, and red locally. A test that only passes in one of the two
        # is a test people learn to ignore, which is how a real regression here
        # would read as noise.
        env["PYTHONPATH"] = os.pathsep.join(
            [
                str(REPO / "src"),
                str(REPO.parent / "otaman-core" / "src"),
                str(REPO.parent / "otaman-cli" / "src"),
                env.get("PYTHONPATH", ""),
            ]
        ).rstrip(os.pathsep)
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "map-tasks.py"), str(tasks_md)],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        report = {}
        if proc.stdout.strip():
            try:
                report = json.loads(proc.stdout)
            except json.JSONDecodeError:
                pass
        return proc.returncode, proc.stderr, report

    def test_the_counts_line_names_the_change(self, tmp_path):
        rc, err, _ = self._run("- [ ] 1.1 do it @otaman-plugin\n", tmp_path)
        assert "[my-change]" in err, (
            "a summary line that does not name its change is unattributable across "
            f"the hook's per-tasks.md invocations: {err!r}"
        )

    def test_the_counts_separate_annotated_from_header_routed_from_unrouted(self, tmp_path):
        md = (
            "## 1. otaman-plugin work\n"
            "- [ ] 1.1 annotated @otaman-plugin\n"
            "- [ ] 1.2 header routed\n"
            "## 2. Nothing here\n"
            "- [ ] 2.1 unrouted\n"
        )
        rc, err, report = self._run(md, tmp_path)
        assert report.get("routed_annotated") == 1, report
        assert report.get("routed_header") == 1, report
        assert report.get("unrouted") == 1, report
        assert "annotated" in err and "header-routed" in err and "unrouted" in err

    def test_an_ALL_COMPLETE_change_does_not_claim_nothing_was_annotated(self, tmp_path):
        """The measured contradiction. Every task here is annotated AND
        resolved; none is dispatched because all are ticked."""
        rc, err, report = self._run("- [x] 1.1 done already @otaman-plugin\n", tmp_path)
        assert "already complete" in err, f"the false cause is back: {err!r}"
        assert "are annotated for a known repo" not in err
        assert report.get("outcome") == "all-complete"

    def test_a_genuinely_unrouted_change_says_SO(self, tmp_path):
        rc, err, report = self._run("- [ ] 1.1 nobody owns this\n", tmp_path)
        assert "resolved to no owner" in err
        assert report.get("outcome") == "nothing-to-dispatch"

    def test_the_two_zero_dispatch_causes_are_DIFFERENT_sentences(self, tmp_path):
        """They need different fixes — tick nothing versus annotate something —
        so sharing a sentence is the defect, not the wording."""
        _, complete_err, _ = self._run("- [x] 1.1 done @otaman-plugin\n", tmp_path / "a")
        _, unrouted_err, _ = self._run("- [ ] 1.1 nobody\n", tmp_path / "b")
        assert complete_err != unrouted_err

    def test_a_drop_still_exits_NON_ZERO_and_names_the_reason(self, tmp_path):
        rc, err, report = self._run("- [ ] 1.1 do it @otaman-nowhere\n", tmp_path)
        assert rc == 5, f"a drop must be a non-zero outcome, got {rc}: {err}"
        assert "resolves to no owner" in err
        assert report.get("drop_reasons")


class TestThreeOneTheSeamWithDispatchIdempotency:
    """3.1: this change and dispatch-idempotency both write the `task-dispatch`
    capability and both touch map_tasks' resolution and reporting. The
    suppression consult must read the owner THIS change resolved rather than
    re-deriving it, and both capabilities' scenarios must pass together.
    """

    def test_the_consult_reads_the_resolved_owner_and_derives_nothing(self):
        """Asserted on the source: a second resolution inside the consult is
        the seam failing, and it would look correct in isolation."""
        src = (REPO / "src" / "otaman_plugin" / "map_tasks.py").read_text(encoding="utf-8")
        consult = src[src.index("def _consult_filed") : src.index("def main(")]
        code = "\n".join(ln for ln in consult.splitlines() if not ln.lstrip().startswith("#"))
        assert "resolve_task_owner" not in code, "the consult re-resolves ownership"
        assert "_candidates_in" not in code, "the consult re-derives a candidate"

    def test_both_suites_pass_together_not_merely_each_alone(self):
        """The literal requirement. Run the other capability's suite in the
        same interpreter as this one — each passing its own fixtures is how two
        halves of one capability drift."""
        import os

        # The spawned pytest gets the import path explicitly, for the same
        # reason the dispatcher child above does: test_map_tasks.py's own
        # harness spawns subprocesses that need otaman_plugin importable, and
        # without this the assertion measures the local environment instead of
        # the seam it is about.
        env = {k: v for k, v in os.environ.items() if k not in ("OTAMAN_ROOT", "MAESTRO_ROOT")}
        env["PYTHONPATH"] = os.pathsep.join(
            [
                str(REPO / "src"),
                str(REPO.parent / "otaman-core" / "src"),
                str(REPO.parent / "otaman-cli" / "src"),
                env.get("PYTHONPATH", ""),
            ]
        ).rstrip(os.pathsep)
        out = subprocess.run(
            [
                sys.executable,
                "-m",
                "pytest",
                "-q",
                "--tb=line",
                "-p",
                "no:cacheprovider",
                str(REPO / "tests" / "test_dispatch_live_assignment_suppression.py"),
                str(REPO / "tests" / "test_dispatch_consults_bus.py"),
                str(REPO / "tests" / "test_map_tasks.py"),
            ],
            capture_output=True,
            text=True,
            timeout=300,
            cwd=str(REPO),
            env=env,
        )
        assert out.returncode == 0, (
            "dispatch-idempotency's scenarios do not pass alongside this change:\n"
            + out.stdout[-2000:]
        )


class TestTheZeroDispatchCauseReadsTheFileNotTheConsultMutation:
    """spec-agent's E2E, 20261223T130318 — the D7 class recurring inside the
    branch written to end it.

    One run printed BOTH, for the same change:

        0 dispatched to 3 agent(s); ... 2 already live, skipped
          unresolved assignment already out, not re-dispatched: 5.1 ...
          unresolved assignment already out, not re-dispatched: 5.2 ...
        0 dispatched: all 19 task(s) are already complete

    while tasks.md had 17 `[x]` and 2 `[ ]`. The same run named 5.1 and 5.2 as
    live and unresolved, then said all nineteen were complete.

    CAUSE: `_consult_filed` sets `task["done"] = True` on everything it
    suppresses, so `t["done"]` means "ticked in the file" before that call and
    "ticked OR suppressed" after it. The cause branch computed `pending` after,
    and read the mutation as the file's tick state.

    spec-agent filed the observation WITHOUT claiming a cause, noting the guard
    looked correct. It was correct — the input had changed under it, which is
    the hardest version of this to see and the reason they were right not to
    guess. The first D7 fix made the SENTENCE honest and left the VALUE it was
    computed from ambiguous.
    """

    MD = (
        "## 1. Plugin\n"
        + "".join(f"- [x] {i}.1 done @otaman-plugin\n" for i in range(1, 18))
        + "- [ ] 5.1 live and unresolved @otaman-plugin\n"
        + "- [ ] 5.2 also live and unresolved @otaman-plugin\n"
    )

    @staticmethod
    def _after_consult(md: str) -> tuple[list, list]:
        """Parse, then apply the mutation `_consult_filed` makes for an
        already-live task — the state the cause branch actually sees."""
        tasks = parse(md)
        already_live = []
        for t in tasks:
            if not t["done"]:
                t["done"] = True
                t["already_live"] = True
                already_live.append(t["text"])
        return tasks, already_live

    def test_the_file_state_and_the_post_consult_state_DIFFER(self):
        """The precondition. If these agreed, nothing downstream could lie."""
        tasks = parse(self.MD)
        in_file = [t for t in tasks if not t["done"]]
        after, live = self._after_consult(self.MD)
        assert len(in_file) == 2, "fixture must have 2 unticked tasks"
        assert len(live) == 2
        assert [t for t in after if not t["done"]] == [], (
            "the consult must mark them done — that is what makes the old read wrong"
        )

    @staticmethod
    def _run_with_live_assignment(md: str, tmp_path, task_ids: tuple[str, ...]):
        """The real script, with a LIVE UNACKED assignment on the fixture bus.

        Without one the consult suppresses nothing, nothing is mutated, and the
        old and fixed code agree — which is exactly what my first version of
        this test did. Sabotage caught it: reverting the fix left the
        behavioural assertion green and only the source check failed. Testing
        the shape without the input that triggers it is not testing it.
        """
        import os

        from otaman_plugin.map_tasks import dispatch_slug

        change = "snake-playable-round"
        project = tmp_path / "my-project"
        active = project / ".agents" / "bus" / "active"
        (active / "acks").mkdir(parents=True)
        (project / "platform.yaml").write_text(
            "project: test\nversion: '1.0'\n"
            "repos:\n"
            "  - name: otaman-plugin\n    path: ../otaman-plugin\n    owner: plugin-agent\n",
            encoding="utf-8",
        )
        change_dir = project / "openspec" / "changes" / change
        change_dir.mkdir(parents=True)
        (change_dir / "tasks.md").write_text(md, encoding="utf-8")

        stem = f"20261223T100000-otaman-to-plugin-agent-tasks-{dispatch_slug(change)}"
        (active / f"{stem}.md").write_text(
            "---\n"
            "from: otaman\nto: plugin-agent\ntype: task-assignment\nstatus: pending\n"
            "---\n\n"
            f'## Subject: Tasks assigned from "{change}"\n\n'
            f'The following tasks from the feature "{change}" are assigned to you:\n\n'
            + "".join(f"- [ ] {tid} live and unresolved (otaman-plugin)\n" for tid in task_ids),
            encoding="utf-8",
        )

        env = {k: v for k, v in os.environ.items() if k not in ("OTAMAN_ROOT", "MAESTRO_ROOT")}
        env["PYTHONPATH"] = os.pathsep.join(
            [
                str(REPO / "src"),
                str(REPO.parent / "otaman-core" / "src"),
                str(REPO.parent / "otaman-cli" / "src"),
                env.get("PYTHONPATH", ""),
            ]
        ).rstrip(os.pathsep)
        proc = subprocess.run(
            [sys.executable, str(REPO / "scripts" / "map-tasks.py"), str(change_dir / "tasks.md")],
            capture_output=True,
            text=True,
            timeout=60,
            env=env,
        )
        report = {}
        if proc.stdout.strip():
            try:
                report = json.loads(proc.stdout)
            except json.JSONDecodeError:
                pass
        return proc.returncode, proc.stderr, report

    def test_the_cause_is_SKIPPED_not_all_complete(self, tmp_path):
        """The reported run, reproduced: 17 ticked, 2 unticked AND live."""
        rc, err, report = self._run_with_live_assignment(self.MD, tmp_path, ("5.1", "5.2"))
        assert "already live" in err, (
            f"fixture did not reproduce a live suppression, so it tests nothing: {err!r}"
        )
        assert "already complete" not in err, (
            f"the file has 2 unticked tasks and the run claimed all complete: {err!r}"
        )
        assert report.get("outcome") != "all-complete", report

    def test_a_GENUINELY_all_ticked_change_still_says_all_complete(self, tmp_path):
        """The control. Fixing the false positive must not silence the true
        one — this is the case the branch exists for."""
        md = "## 1. Plugin\n" + "".join(f"- [x] {i}.1 done @otaman-plugin\n" for i in range(1, 4))
        rc, err, report = TestTwoFiveTheSummaryNamesItsChangeAndItsRealCause._run(md, tmp_path)
        assert "already complete" in err, f"the true all-complete case went silent: {err!r}"
        assert report.get("outcome") == "all-complete"

    def test_the_cause_branch_does_not_read_done_after_the_consult(self):
        """Asserted on the source, because the behavioural test above can only
        see the shapes I thought to write. The ambiguity is that `done` means
        two things either side of one call; the guard is that the cause branch
        uses the snapshot."""
        src = (
            pathlib.Path(__file__).resolve().parent.parent
            / "src"
            / "otaman_plugin"
            / "map_tasks.py"
        ).read_text(encoding="utf-8")
        tail = src[src.index("if not created:") :]
        code = "\n".join(ln for ln in tail.splitlines() if not ln.lstrip().startswith("#"))
        assert "pending = pending_in_file" in code
        assert 'for t in tasks if not t["done"]' not in code, (
            "the cause branch is reading post-consult state again"
        )
