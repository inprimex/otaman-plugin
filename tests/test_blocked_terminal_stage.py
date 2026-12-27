"""The proposal-pending guard stops firing for proposals that stopped pending.

dispatch-idempotency-and-terminal-clear 2.4.

MEASURED DEFECT (core-agent 20261210T104424). `check-blocked.sh` self-healed an
entry only when a `<stem>.human.ack` file existed and said "approved" or
"rejected". That is one of several ways a proposal stops pending: its change can
be authored, spec-approved, dispatched, implemented and ARCHIVED without an ack
ever landing on that stem. Entries like that stayed active forever, and the
guard kept refusing writes on their behalf — it fired on an entry that had been
satisfied for 155 days.

WHY THAT IS WORSE THAN A GAP. A gate that fires on satisfied entries teaches
everyone to route around it deliberately, which turns the OTHER defect in that
report (the guard only intercepts Edit/Write, so a bash heredoc walks past it)
from an oversight into an escape hatch people reach for on purpose.

THE DERIVATION IS CORE'S, consumed here as a third reader of one home —
otaman_core.tracker_resolution, core #138 — not as a third implementation. cli
already reads it in approve.py, retired_requests.py and console/decision.py.
"""

from __future__ import annotations

import json
import re
import subprocess
from pathlib import Path

import pytest
from otaman_core.tracker_resolution import TRACKER_BACKLINK_FIELD
from posix_shell import BASH

REPO = Path(__file__).parent.parent
HOOK = REPO / "scripts" / "check-blocked.sh"
RESOLVER = REPO / "scripts" / "blocked_resolve.py"
AGENT = "test-agent"
STEM = "20260920T212927-plugin-agent-to-human-spec-approval-pending"

pytestmark = pytest.mark.skipif(
    not (REPO.parent / ".venv" / "bin" / "python").exists(),
    reason="needs the workspace venv interpreter that resolve_otaman_python finds",
)


#: How a fixture DECLARES that a change answers a tracker (dic 1.4 / design D8).
#:
#: IMPORTED from core, not spelled here. The first version of this file wrote
#: `TRACKER_BACKLINK_FIELD = "answers_trackers"` — one place, which felt like
#: enough. It is not: a fixture restating a sibling's contract duplicates it
#: exactly as much as source does, and it fails later and more confusingly,
#: because a rename shows up as a behavioural assertion failing rather than as
#: an import error.
#:
#: Learned from cli-agent (20261210T155916), who took core #143's rename
#: straight into a red main — their fixtures spelled `tracker:` — and fixed it
#: by reading the constant instead. I spent today applying the single-home rule
#: to the observers vocabulary, the dispatch slug and the ruff pin, and had the
#: same duplication sitting in my own test file.
#:
#: `requested_by` is deliberately NOT used. It is free-text motivation, and D8
#: rejects backfilling it precisely because a derivation must not depend on
#: prose — the next author writing prose there breaks it invisibly. These
#: fixtures previously used it and core-agent caught that by running this suite
#: against their branch before merging (20261210T141424).
#: (imported at the top of the file with the other imports.)


def declares(stem: str) -> str:
    """The YAML lines by which a change declares it answers *stem*."""
    return f"{TRACKER_BACKLINK_FIELD}:\n  - {stem}\n"


def declares_inline(stem: str) -> str:
    """The same declaration on ONE line, for fixtures that must not parse.

    An unparseable file has no structured field to read, so core matches the
    declaration TEXTUALLY and requires the field name and the stem on the same
    line (`_unparseable_declaring`). The list form above spans two lines and is
    therefore invisible to that detector — see the note on
    `test_an_unparseable_CITING_change_names_that_change`.
    """
    return f"{TRACKER_BACKLINK_FIELD}: [{stem}]\n"


@pytest.fixture
def project(tmp_path):
    """An otaman project WITH a specs path, so the derivation can run.

    The existing guard fixture deliberately has no `specs:` block, which is why
    every test in test_check_blocked_hook.py still passes unchanged: with no
    changes directory the resolver fails closed and the hook blocks exactly as
    it did before. That is correct behaviour and it also means those tests
    cannot exercise any of this, which is why this file exists.
    """
    root = tmp_path / "proj"
    (root / ".agents" / "blocked").mkdir(parents=True)
    (root / ".agents" / "bus" / "active" / "acks").mkdir(parents=True)
    (root / "platform.yaml").write_text(
        'project: test\nversion: "1.0"\nspecs:\n  path: ../specs\n  format: openspec\n',
        encoding="utf-8",
    )
    (root / ".otaman").write_text(f".\nagent: {AGENT}\n", encoding="utf-8")
    (root / ".agents" / "ownership.json").write_text(
        json.dumps(
            {
                "project": "test",
                "repos": [{"name": "myrepo", "path": "../myrepo", "owner": AGENT}],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    (tmp_path / "myrepo" / "src").mkdir(parents=True)
    (tmp_path / "specs" / "openspec" / "changes" / "archive").mkdir(parents=True)
    return {
        "root": root,
        "owned_file": tmp_path / "myrepo" / "src" / "foo.py",
        "blocked_path": root / ".agents" / "blocked" / f"{AGENT}.md",
        "acks": root / ".agents" / "bus" / "active" / "acks",
        "changes": tmp_path / "specs" / "openspec" / "changes",
    }


def set_blocked(project, stem: str = STEM, title: str = "a pending thing") -> None:
    project["blocked_path"].write_text(
        f"# Blocked — {AGENT}\n\n## Blocked: {title}\n- **Proposal**: {stem}\n",
        encoding="utf-8",
    )


def cite(project, slug: str, stem: str = STEM, *, archived: bool = False) -> Path:
    """A change whose .openspec.yaml cites *stem*, live or archived."""
    parent = project["changes"] / "archive" if archived else project["changes"]
    folder = parent / (f"2026-10-01-{slug}" if archived else slug)
    folder.mkdir(parents=True)
    (folder / ".openspec.yaml").write_text(f"name: {slug}\n" + declares(stem), encoding="utf-8")
    return folder


def run_hook(project, stub_bin) -> tuple[int, dict | None]:
    payload = json.dumps(
        {
            "tool_name": "Edit",
            "tool_input": {"file_path": str(project["owned_file"])},
            "file_path": str(project["owned_file"]),
        }
    )
    proc = subprocess.run(
        [BASH, str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=30,
        cwd=str(project["root"]),
        env={"PATH": f"{stub_bin}:/usr/bin:/bin", "HOME": str(project["root"])},
    )
    out = proc.stdout.strip()
    return proc.returncode, (json.loads(out) if out else None)


def reason(parsed: dict) -> str:
    return parsed["hookSpecificOutput"]["permissionDecisionReason"]


class TestATerminallyStagedProposalStopsBlocking:
    """The 155-day entry, in the shape that produced it."""

    def test_an_archived_change_clears_the_entry_with_no_human_ack(self, project, otaman_stub_bin):
        set_blocked(project)
        cite(project, "shared-logic-single-home", archived=True)
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert rc == 0
        assert parsed is None, (
            "an archived change's tracker still blocked a write — this is the "
            f"155-day defect: {parsed and reason(parsed)}"
        )

    def test_a_LIVE_change_also_clears_it_and_that_is_core_semantics(
        self, project, otaman_stub_bin
    ):
        """I wrote this as a control expecting a live change to keep blocking,
        and measured the opposite. Core is right and my premise was wrong.

        `SATISFIED` means "its change folder exists — the approval happened,
        however it came to be recorded". The guard's job is to stop an agent
        implementing against a spec that does not exist; once a change exists
        for the tracker, it does. Archived-vs-live is not the distinguisher —
        cited-by-a-change versus not-cited is.
        """
        set_blocked(project)
        cite(project, "still-in-flight", archived=False)
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert rc == 0
        assert parsed is None, (
            "a tracker whose change EXISTS still blocked: the proposal was "
            f"approved, so there is nothing to wait for. {parsed and reason(parsed)}"
        )

    def test_the_real_control_is_a_tracker_no_change_cites(self, project, otaman_stub_bin):
        """What actually still blocks. If this cleared too, the fix would be
        'never block', which is not a fix."""
        set_blocked(project)
        cite(project, "unrelated-change", stem="20991231T000000-someone-else")
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert parsed is not None, "an unlinked tracker must still block"


class TestUnverifiableIsItsOwnStateNotAFlavourOfLive:
    """core-agent's second point (20261210T110128): an unperformed check must
    report as unperformed. Of 42 unacked trackers on the live bus, 28 are cited
    by no change at all — so this is the normal case, not an edge one."""

    def test_a_tracker_no_change_cites_still_blocks(self, project, otaman_stub_bin):
        set_blocked(project)
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert parsed is not None, "an unlinkable tracker must stay in the queue"

    def test_and_it_SAYS_the_status_could_not_be_established(self, project, otaman_stub_bin):
        set_blocked(project)
        rc, parsed = run_hook(project, otaman_stub_bin)
        text = reason(parsed)
        assert "could NOT be checked" in text, f"unverifiable was folded into known-pending: {text}"
        assert "unknown rather than known-pending" in text

    def test_EVERY_blocking_entry_is_unverifiable_which_is_the_real_finding(
        self, project, otaman_stub_bin
    ):
        """Measured, and it is why the old wording was wrong on every entry.

        Through `resolve_tracker_by_stem` there is no known-pending verdict to
        be had: the slug is discovered by FINDING a folder, so "no change
        folder" cannot arise, an archived folder is TERMINAL and an existing
        one is SATISFIED. The only blocking outcome left is "no change cites
        this tracker" — a could-not-establish.

        So `BLOCKED: N pending spec proposal(s) awaiting approval` overclaimed
        on every entry it ever printed. The count was real; the word
        "pending" was an assertion nothing had checked.
        """
        set_blocked(project)
        rc, parsed = run_hook(project, otaman_stub_bin)
        text = reason(parsed)
        assert "could NOT be checked" in text
        assert "1 could NOT be checked" in text, (
            f"the unverifiable count should cover the whole blocking set: {text}"
        )


class TestTheCheapPathAndTheFailClosedPathBothSurvive:
    def test_a_human_ack_still_clears_without_consulting_any_change(self, project, otaman_stub_bin):
        """The pre-existing self-heal, preserved — and it must not need the
        derivation: `retired_by` prefers the human record, and a human decision
        is not re-decided by a predicate."""
        set_blocked(project)
        (project["acks"] / f"{STEM}.human.ack").write_text("approved\n", encoding="utf-8")
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert parsed is None, f"a human-approved entry still blocked: {parsed}"

    def test_a_missing_resolver_keeps_blocking_rather_than_stops_guarding(
        self, project, otaman_stub_bin, tmp_path
    ):
        """FAIL CLOSED. A guard that silently stops guarding because a path
        moved is the one failure this hook cannot have."""
        set_blocked(project)
        cite(project, "shared-logic-single-home", archived=True)
        # Point the specs path at nothing, as a moved/renamed checkout would.
        (project["root"] / "platform.yaml").write_text(
            "project: test\nspecs:\n  path: ../gone\n", encoding="utf-8"
        )
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert parsed is not None, (
            "with no changes directory the hook stopped blocking — it must fail closed"
        )
        assert "could NOT be checked" in reason(parsed), (
            "failing closed must report as could-not-tell, not as known-pending"
        )

    def test_an_entry_with_no_proposal_stem_still_blocks(self, project, otaman_stub_bin):
        """There is nothing to resolve, so there is nothing that can clear it."""
        project["blocked_path"].write_text(
            f"# Blocked — {AGENT}\n\n## Blocked: no stem recorded\n", encoding="utf-8"
        )
        rc, parsed = run_hook(project, otaman_stub_bin)
        assert parsed is not None


class TestSeamFourOneTheVocabularyIsCORES:
    """A test on each side must fail if the vocabulary is inlined or shadowed."""

    def test_the_resolver_spells_no_verdict_or_suffix_literal(self):
        src = RESOLVER.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        for literal in ('"terminal"', '"satisfied"', '".human.ack"', '".system.resolved"'):
            assert literal not in code, (
                f"{literal} is written into the resolver — import it from "
                "otaman_core.tracker_resolution instead"
            )

    def test_it_imports_the_predicate_rather_than_deriving_a_stage(self):
        src = RESOLVER.read_text(encoding="utf-8")
        assert "from otaman_core.tracker_resolution import" in src
        assert "RETIRING_VERDICTS" in src, "the retiring set is core's to define"
        assert "retired_by" in src, "who retired a row is core's answer, not a local guess"

    def test_the_hook_probes_the_SUBMODULE_for_the_interpreter(self):
        """Same trap as the observers resolver: an installed venv can import
        otaman_core from a bundle predating tracker_resolution."""
        body = HOOK.read_text(encoding="utf-8")
        assert "otaman_core.tracker_resolution" in body

    def test_it_NEVER_writes_a_resolution_from_a_pretooluse_hook(self):
        """Retiring a row is cli's path. A hook that runs on every edit is the
        wrong place to mutate the approval queue, and core makes the refusal
        mechanical anyway."""
        src = RESOLVER.read_text(encoding="utf-8")
        # Asserted on CALL syntax, not on the token: the module docstring
        # explains why it does not write, and a token match flagged its own
        # explanation. Same shape as the observers probe test that matched a
        # comment instead of the call it was about.
        assert "write_system_resolution(" not in src
        assert ".write_text(" not in src
        assert "open(" not in src.replace("with open(path", "")


class TestTheResolverCLIContract:
    def test_it_classifies_each_stem_on_its_own_line(self, project):
        cite(project, "shared-logic-single-home", archived=True)
        py = str(REPO.parent / ".venv" / "bin" / "python")
        out = subprocess.run(
            [
                py,
                str(RESOLVER),
                str(project["changes"]),
                str(project["acks"]),
                STEM,
                "20991231T000000-nope",
            ],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert out.returncode == 0, out.stderr
        rows = dict(ln.split("\t")[:2] for ln in out.stdout.strip().splitlines())
        assert rows[STEM] == "resolved"
        assert rows["20991231T000000-nope"] == "unverifiable"

    def test_evidence_is_never_empty(self, project):
        cite(project, "shared-logic-single-home", archived=True)
        py = str(REPO.parent / ".venv" / "bin" / "python")
        out = subprocess.run(
            [py, str(RESOLVER), str(project["changes"]), str(project["acks"]), STEM],
            capture_output=True,
            text=True,
            timeout=30,
        )
        parts = out.stdout.strip().split("\t")
        assert len(parts) == 3 and parts[2].strip(), (
            "a verdict without the thing that decided it is an assertion the "
            "reader has to take on trust"
        )

    def test_a_missing_changes_dir_is_UNDETERMINED_not_a_verdict(self, tmp_path):
        py = str(REPO.parent / ".venv" / "bin" / "python")
        out = subprocess.run(
            [py, str(RESOLVER), str(tmp_path / "nope"), str(tmp_path), STEM],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert out.returncode == 2
        assert out.stdout.strip() == "", "nothing may be classified without a changes dir"


class TestTheHookDependencyClosureCoversTHISChannelToo:
    """A gap this change walked straight through, so it is closed here.

    `test_wheel_smoke.py::test_every_shipped_hook_has_its_dependencies_in_the_wheel`
    is the closure test that caught `observers_resolve.py` missing from the
    wheel one commit after I added it. But its `_SHIPPED_HOOKS` is three GIT
    hooks — spec-change, post-commit, check-branch — because those are invoked
    through `.git/hooks` shims pointing into the installed wheel.

    `check-blocked.sh` is a Claude Code hook, wired from `hooks/hooks.json` via
    `CLAUDE_PLUGIN_ROOT` to the plugin TREE, which ships wholesale. So adding
    `blocked_resolve.py` needed no `pyproject.toml` entry — verified: the
    installed tree at ~/.otaman/otaman-plugin-tree/scripts/ carries
    `check_bus_message.py`, `map-tasks.py`, `_resolve.py` and friends with no
    per-file list anywhere.

    That is correct and it was also UNTESTED. The wheel closure cannot see a
    Claude Code hook's dependencies, so a renamed or deleted helper would have
    been caught only at runtime, on a tenant, as a hook that silently stopped
    guarding. `observers_resolve.py` was caught only because post-commit-hook
    happens to ship down both channels.
    """

    @staticmethod
    def _hook_scripts() -> list[Path]:
        import json as _json

        spec = _json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
        names = sorted(set(re.findall(r"/scripts/([A-Za-z0-9_.-]+\.sh)", _json.dumps(spec))))
        assert names, "no scripts/ hooks found in hooks.json — the extractor is broken"
        return [REPO / "scripts" / n for n in names]

    def test_every_hook_json_script_exists(self):
        for path in self._hook_scripts():
            assert path.is_file(), f"hooks.json references {path.name}, which does not exist"

    def test_every_helper_those_hooks_invoke_exists(self):
        """The transitive half — the one the wheel test does for git hooks."""
        dep_re = re.compile(r"\$SCRIPT_DIR/([A-Za-z0-9_.-]+\.(?:sh|py))")
        missing: dict[str, list[str]] = {}
        for path in self._hook_scripts():
            gaps = [
                name
                for name in sorted(set(dep_re.findall(path.read_text(encoding="utf-8"))))
                if not (REPO / "scripts" / name).is_file()
            ]
            if gaps:
                missing[path.name] = gaps
        assert not missing, (
            "a Claude Code hook invokes a scripts/ helper that is not in the repo — "
            f"it will be inert wherever the tree ships: {missing}"
        )

    def test_check_blocked_declares_its_new_helper(self):
        """Pins the specific dependency this change introduced, so a rename
        cannot quietly orphan it."""
        body = (REPO / "scripts" / "check-blocked.sh").read_text(encoding="utf-8")
        assert "blocked_resolve.py" in body
        assert (REPO / "scripts" / "blocked_resolve.py").is_file()


class TestTheTwoUnverifiableCausesStayDISTINGUISHABLE:
    """Both block, and they send an operator to OPPOSITE fixes.

    I reported these as indistinguishable while building 2.4: a change whose
    `.openspec.yaml` will not parse is skipped by `find_change_citing`, so the
    caller fell through to the absent-citation branch and reported "no change
    declares this tracker" — false, since one does. The verdict was always safe
    (nothing wrongly retired); the EVIDENCE was wrong, and evidence is what the
    reader acts on: add a backlink versus repair the YAML.

    core-agent fixed it in their module (core #141, 02551af) rather than here,
    which is the right home — this consumer reports core's evidence verbatim and
    classifies no causes of its own. These tests exist so the distinction cannot
    quietly collapse back into one string, on either side of the seam.
    """

    @staticmethod
    def _evidence(tmp_path, *, cite_it: bool, parseable: bool) -> str:
        import sys as _sys

        _sys.path.insert(0, str(REPO / "scripts"))
        from blocked_resolve import classify

        changes = tmp_path / "changes"
        acks = tmp_path / "acks"
        (changes / "archive").mkdir(parents=True)
        acks.mkdir()
        folder = changes / "some-change"
        folder.mkdir()
        body = "name: some-change\n" if parseable else "name: [unclosed\n"
        if cite_it:
            # INLINE, not the list form: this fixture is deliberately
            # unparseable, and core's textual detector requires the field name
            # and the stem on one line.
            body += declares_inline(STEM)
        (folder / ".openspec.yaml").write_text(body, encoding="utf-8")
        state, evidence = classify(STEM, acks, changes)
        assert state == "unverifiable", f"expected unverifiable, got {state}"
        return evidence

    def test_an_unparseable_CITING_change_names_that_change(self, tmp_path):
        evidence = self._evidence(tmp_path, cite_it=True, parseable=False)
        assert "some-change" in evidence, (
            "the refusal must name the change whose file is broken, or the "
            f"operator cannot find it: {evidence}"
        )
        assert "does not parse" in evidence

    def test_a_tracker_nothing_cites_says_exactly_that(self, tmp_path):
        evidence = self._evidence(tmp_path, cite_it=False, parseable=True)
        assert "no change declares this tracker" in evidence
        assert "some-change" not in evidence, (
            "naming an unrelated change would send the operator to the wrong file"
        )

    def test_the_two_evidences_are_NOT_the_same_string(self, tmp_path):
        """The regression that actually matters. Before core #141 both cases
        produced the absent-citation text, which is how a wrong fix gets
        attempted on a file that was never the problem."""
        broken = self._evidence(tmp_path / "a", cite_it=True, parseable=False)
        absent = self._evidence(tmp_path / "b", cite_it=False, parseable=True)
        assert broken != absent, (
            "both unverifiable causes report identically again — they need "
            "different fixes and must read differently"
        )
