"""The post-commit hook notifies declared observers, or nobody.

MEASURED FAILURE THIS FIXES (2026-10-03). The hook's header has always said it
"checks observer triggers from platform.yaml". It never did. It hardcoded
`to: human` and told the human that "observers matching these triggers should
review this commit" — while no observer concept was declared anywhere in the
platform schema. Result: 953 review-requests into one queue over four months,
69% of a 1,385-message backlog, from a notifier with no recipients notifying a
bystander.

A second defect rode along: attribution read `$PROJECT_ROOT/.agents/current-agent`,
a single TENANT-WIDE file. On one sampled day, 43 messages about four different
repos all claimed `from: fswatch-agent`, an agent that had committed nothing —
it was simply the name last written to that file. It is also step 5 of cli's
6-step identity chain and deprecated; cwd-ownership was made authoritative by
team-mode B1 precisely so a stale shared value cannot claim another repo.

THE DEFAULT IS SILENCE. An unresolved recipient is not a reason to pick one.
With no observers declared the hook writes no message and says so on stderr,
which git shows to whoever ran the commit — not to a queue nobody asked for.
That branch is the one that fired 953 times, so it is the one most of these
tests are about.
"""

from __future__ import annotations

import os
import pathlib
import shutil
import subprocess
import sys

import pytest
from posix_shell import BASH

REPO = pathlib.Path(__file__).resolve().parent.parent
HOOK = REPO / "scripts" / "post-commit-hook.sh"

#: THE GATE LIVES IN THE HELPERS, not on the module.
#:
#: #168 put a `pytestmark` skip on the whole file. That stopped 21 false
#: Windows failures and also stopped 11 tests that were PASSING there — they
#: read the shell script's TEXT and never execute it, so they are
#: platform-independent and were real coverage, traded away by a blanket.
#:
#: Gating the capability instead of the file is self-maintaining: a test that
#: invokes the hook must go through these helpers and is skipped
#: automatically, while a new source-only assertion runs everywhere without
#: anyone remembering to exempt it.
_POSIX_HOOK_REASON = (
    "the commit hooks are POSIX shell and shell out to POSIX tools; on "
    "Windows they cannot run at all, so a FAIL here reports a platform "
    "artifact rather than a defect — the same distinction this repo ships "
    "in doctor (#153): a check that cannot RUN must not render as a "
    "definite failure"
)


def _require_git() -> None:
    if shutil.which("git") is None:
        pytest.skip("git not on PATH")


def _require_posix_hook() -> None:
    # Platform FIRST, before any `shutil.which`. On a real Windows runner the
    # order is immaterial, but it matters for anyone reasoning about this
    # locally: faking `sys.platform = "win32"` on Linux sends `shutil.which`
    # into `_winapi`, which is None, and the AttributeError that produces looks
    # like a defect in this gate rather than in the fake. Checking the cheap,
    # total condition first means the function answers honestly either way.
    if sys.platform == "win32" or BASH is None:
        pytest.skip(_POSIX_HOOK_REASON)
    _require_git()


def _tenant(tmp_path: pathlib.Path, platform_yaml: str) -> tuple[pathlib.Path, pathlib.Path]:
    _require_git()
    """A sandbox otaman root + one repo inside it, with a real commit."""
    root = tmp_path / "otaman-meta"
    (root / ".agents" / "bus" / "active").mkdir(parents=True)
    (root / "platform.yaml").write_text(platform_yaml, encoding="utf-8")

    repo = tmp_path / "acme-widget"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, env=env)
    # Two commits: `git diff-tree -r HEAD` is empty on a root commit (no
    # parent), so a single-commit fixture would exercise nothing and pass.
    (repo / "README.md").write_text("acme\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "chore: init"], cwd=repo, check=True, env=env)
    (repo / "thing.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "feat: a thing"], cwd=repo, check=True, env=env)
    return root, repo


def _run(root: pathlib.Path, repo: pathlib.Path, *, path_extra: str | None = None):
    _require_posix_hook()
    env = {
        **os.environ,
        "OTAMAN_ROOT": str(root),
        "OTAMAN_PROJECT_ROOT": str(root),
        "GIT_CONFIG_GLOBAL": str(root.parent / "gitconfig"),
    }
    if path_extra is not None:
        env["PATH"] = path_extra
    return subprocess.run([BASH, str(HOOK)], cwd=repo, capture_output=True, text=True, env=env)


def _messages(root: pathlib.Path) -> list[pathlib.Path]:
    return sorted((root / ".agents" / "bus" / "active").glob("*.md"))


NO_OBSERVERS = """\
project: acme
repos:
  - name: acme-widget
    path: ../acme-widget
    owner: widget-agent
"""

WITH_OBSERVERS = """\
project: acme
observers:
  - security-agent
  - arch-agent
repos:
  - name: acme-widget
    path: ../acme-widget
    owner: widget-agent
"""


class TestTheDefaultIsSilence:
    """The branch that fired 953 times."""

    def test_no_observers_declared_writes_NO_message(self, tmp_path):
        root, repo = _tenant(tmp_path, NO_OBSERVERS)
        result = _run(root, repo)
        assert result.returncode == 0, result.stderr
        assert _messages(root) == [], (
            "a commit with no declared observers still produced a bus message — "
            "this is the 953-message defect"
        )

    def test_it_SAYS_why_on_stderr_rather_than_silently(self, tmp_path):
        """Silence toward the bus, not toward the person who ran the commit.
        git shows hook stderr, so the one human in a position to act sees it."""
        root, repo = _tenant(tmp_path, NO_OBSERVERS)
        result = _run(root, repo)
        assert "no observers are declared" in result.stderr
        assert "no review-request sent" in result.stderr

    def test_the_human_is_never_the_fallback_recipient(self, tmp_path):
        root, repo = _tenant(tmp_path, NO_OBSERVERS)
        _run(root, repo)
        assert not list((root / ".agents" / "bus" / "active").glob("*to-human*"))

    def test_no_recipient_is_hard_coded_in_the_script(self):
        """A reinstated `to: human` is the whole defect returning."""
        body = HOOK.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
        assert "to: human" not in code
        assert "to-human" not in code


class TestDeclaredObserversAreNotified:
    def test_the_first_observer_is_the_recipient(self, tmp_path):
        root, repo = _tenant(tmp_path, WITH_OBSERVERS)
        result = _run(root, repo)
        assert result.returncode == 0, result.stderr
        msgs = _messages(root)
        assert len(msgs) == 1, f"expected one message, got {[m.name for m in msgs]}"
        assert "to-security-agent" in msgs[0].name
        assert "to: security-agent" in msgs[0].read_text(encoding="utf-8")

    def test_the_rest_are_CC_not_dropped(self, tmp_path):
        """Two declared observers and one notified is a silent half-delivery."""
        root, repo = _tenant(tmp_path, WITH_OBSERVERS)
        _run(root, repo)
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "cc: [arch-agent]" in text

    def test_a_single_observer_emits_no_empty_cc(self, tmp_path):
        root, repo = _tenant(tmp_path, "observers:\n  - solo-agent\n")
        _run(root, repo)
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "to: solo-agent" in text
        assert "cc:" not in text, "an empty cc list is malformed frontmatter"


class TestAttributionIsThisRepoNotTheTenantFile:
    def test_the_deprecated_shared_file_is_not_read(self):
        """`.agents/current-agent` is step 5 of cli's chain and deprecated; it
        is one file for the whole tenant, so reading it attributes every repo's
        commits to whoever wrote it last."""
        body = HOOK.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
        assert "current-agent" not in code

    def test_a_stale_tenant_file_cannot_claim_this_repo(self, tmp_path):
        """The measured failure, reproduced: a tenant file naming a completely
        different agent must not end up on this repo's commit."""
        root, repo = _tenant(tmp_path, WITH_OBSERVERS)
        (root / ".agents" / "current-agent").write_text("someone-else\n", encoding="utf-8")
        _run(root, repo, path_extra="/usr/bin:/bin")  # no `otaman` on PATH
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "someone-else" not in text
        assert "from: acme-widget" in text, "the fallback should be the repo itself"

    def test_it_asks_otaman_when_otaman_is_available(self):
        """Resolution belongs to cli's identity chain, not to a second copy
        of ownership logic in a shell script."""
        body = HOOK.read_text(encoding="utf-8")
        assert "whoami --resolve-only" in body
        assert "platform.yaml" in body
        # ...but it must NOT hand-roll ownership parsing to get there.
        assert "owner:" not in body.replace("# ", ""), "ownership is resolved, not parsed"


MAP_SHAPED = """\
project: acme
observers:
  - role: cto-reviewer
    triggers:
      - code-change
      - ci-change
  - role: security-observer
    triggers:
      - dependency-update
repos:
  - name: acme-widget
    path: ../acme-widget
    owner: widget-agent
"""


class TestAMapShapedObserversBlockIsHonouredWithItsTriggerScoping:
    """Relayed from the pmeets tenant (20261008T090540) and first fixed by
    REFUSING the map, because the shape was documented as unratified and
    honouring a key is not the same as inventing a contract.

    observers-schema-ratification ratified it (approved 20261209T224440), so
    the refusal is no longer the right answer: design D1 makes the map and the
    bare name two spellings of one shape, and D3 forbids a consumer from
    honouring the narrower one silently. What the original three defects
    demanded is still demanded, just from a parser that honours the shape:

      1. two observers must not produce FIVE names;
      2. nothing may write `to: role: cto-reviewer`, which is invalid YAML;
      3. a trigger value must never become a recipient — the `cc:` form of
         that defect PARSED, which made it the quieter and worse half.

    The parse moved to scripts/observers_resolve.py precisely because those
    came from hand-rolled indent tracking in awk, which a nested shape breaks
    again every time it grows.
    """

    def test_the_map_form_now_produces_a_message(self, tmp_path):
        root, repo = _tenant(tmp_path, MAP_SHAPED)
        result = _run(root, repo)
        assert result.returncode == 0, result.stderr
        assert len(_messages(root)) == 1, (
            "a ratified map-shaped observers block was not honoured: " + result.stderr
        )

    def test_it_yields_ONE_recipient_not_five(self, tmp_path):
        """The incident shape, by count. The commit is a `.py` change, so
        `code-change`: cto-reviewer subscribes to it, security-observer
        subscribes to `security-change` which this commit is not."""
        root, repo = _tenant(tmp_path, MAP_SHAPED)
        _run(root, repo)
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "to: cto-reviewer" in text
        assert "cc:" not in text, "security-observer does not subscribe to code-change"

    def test_the_skipped_observer_is_NAMED_not_dropped(self, tmp_path):
        """2.4 at the hook level: a declared observer that matched nothing is
        a statement on stderr, never a silence."""
        root, repo = _tenant(tmp_path, MAP_SHAPED)
        result = _run(root, repo)
        assert "security-observer" in result.stderr
        assert "no declared trigger matched" in result.stderr

    def test_no_unparseable_frontmatter_can_be_written(self, tmp_path):
        """Defect 2 directly: nothing in the bus may carry `to: role: x`."""
        root, repo = _tenant(tmp_path, MAP_SHAPED)
        _run(root, repo)
        for m in _messages(root):
            assert "to: role:" not in m.read_text(encoding="utf-8")

    def test_trigger_names_never_become_recipients(self, tmp_path):
        """Defect 1 and 3: `code-change` is a trigger, not an agent. Asserted
        on the filename AND the frontmatter, since the `cc:` half of this
        defect produced valid YAML with garbage semantics."""
        root, repo = _tenant(tmp_path, MAP_SHAPED)
        _run(root, repo)
        names = " ".join(m.name for m in _messages(root))
        for trigger in ("code-change", "ci-change", "dependency-update"):
            assert trigger not in names
        for m in _messages(root):
            head = m.read_text(encoding="utf-8").split("---")[1]
            for trigger in ("code-change", "ci-change", "dependency-update"):
                assert trigger not in head, f"{trigger} reached the frontmatter"

    def test_a_FLAT_block_still_works(self, tmp_path):
        """The regression that matters in the other direction: honouring the
        map must not break the shape tenants already wrote."""
        root, repo = _tenant(tmp_path, WITH_OBSERVERS)
        _run(root, repo)
        msgs = _messages(root)
        assert len(msgs) == 1
        text = msgs[0].read_text(encoding="utf-8")
        assert "to: security-agent" in text
        assert "cc: [arch-agent]" in text

    def test_a_bare_name_is_notified_for_a_kind_a_scoped_observer_misses(self, tmp_path):
        """D1/D2 end to end through the real hook: the sugar means ALL kinds,
        so the flat observer gets a commit the scoped one is skipped for."""
        root, repo = _tenant(
            tmp_path,
            "observers:\n"
            "  - everything-agent\n"
            "  - role: ci-only\n"
            "    triggers:\n"
            "      - ci-change\n",
        )
        result = _run(root, repo)
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "to: everything-agent" in text
        assert "ci-only" not in text
        assert "ci-only" in result.stderr, "the skipped observer should still be named"

    def test_the_hook_does_not_reimplement_the_SHAPE(self, tmp_path):
        """D3's real requirement, and what the old awk test was reaching for:
        one implementation of what an observers item means. A second parser in
        the hook is how the two contracts drifted in the first place."""
        code = "\n".join(
            ln
            for ln in HOOK.read_text(encoding="utf-8").splitlines()
            if not ln.lstrip().startswith("#")
        )
        assert "observers_resolve.py" in code, "the hook must delegate the parse"
        assert "awk" not in code, "a second observers parser is back in the hook"
        assert "role:" not in code, "the hook is reading the shape again instead of delegating"


class TestTheResolverExitCodeContractIsHONOURED:
    """The hook branches on the resolver's exit code, so those codes are an
    interface between two files and need asserting from this side.

    ADDED AFTER A SABOTAGE PASS, with its result stated honestly: removing
    `1` from the hook's refusal branch, and even moving it into the success
    branch, keeps every test green. That is not a hole in these tests — a
    refusal yields no recipients, and the empty-recipient guard below the case
    statement refuses to write a message with no `to:`. The two layers mean no
    miswiring of this one branch can put a message in the bus.

    What WAS missing is a test from this side that a refused declaration sends
    nothing and explains itself to the committer at all. The resolver's own
    tests cover the refusal; nothing covered the hook honouring it.
    """

    MALFORMED = """\
project: acme
observers:
  - 42
repos:
  - name: acme-widget
    path: ../acme-widget
    owner: widget-agent
"""

    def test_a_malformed_declaration_writes_NO_message(self, tmp_path):
        root, repo = _tenant(tmp_path, self.MALFORMED)
        result = _run(root, repo)
        assert result.returncode == 0, result.stderr
        assert _messages(root) == [], "a refused declaration still produced a bus message"

    def test_the_refusal_reaches_the_person_who_COMMITTED(self, tmp_path):
        """git shows hook stderr, so this is the one place the config author
        finds out. The resolver writes it; the hook must not swallow it."""
        root, repo = _tenant(tmp_path, self.MALFORMED)
        result = _run(root, repo)
        assert "malformed" in result.stderr
        assert "observers[0]" in result.stderr, "the refusal should name the bad item"
        assert "no review-request sent" in result.stderr.lower()

    def test_the_refusal_names_BOTH_accepted_spellings(self, tmp_path):
        """A refusal that does not show the valid forms makes the author guess
        — and guessing between two shapes is how this drift started."""
        root, repo = _tenant(tmp_path, self.MALFORMED)
        result = _run(root, repo)
        assert "- cto-reviewer" in result.stderr
        assert "role: cto-reviewer" in result.stderr

    def test_an_explicitly_empty_triggers_list_is_refused_through_the_hook(self, tmp_path):
        """D2's consequence, end to end: `triggers: []` is a config mistake,
        not a silent subscription to nothing."""
        root, repo = _tenant(tmp_path, "observers:\n  - role: watcher\n    triggers: []\n")
        result = _run(root, repo)
        assert _messages(root) == []
        assert "empty" in result.stderr.lower()


class TestCanonsRoleShapeNowSCREENSWhatTheGuardsUsedToCatch:
    """This class used to be called ...IsActuallyREACHABLE, and the rename is
    the finding.

    Its two cases — `- two words` and `- agent/foo` — were chosen because they
    pass the old parser's `:` screen and are still not usable agent names, so
    they were the only realistic way to reach the hook's downstream guards (the
    space/colon refusal, and filename slugification).

    Adopting `otaman_core.observers` in 2.2 made both inputs REFUSALS at parse
    time, because canon's `ROLE_PATTERN` (`^[a-z][a-z0-9-]{1,63}$`) permits
    neither a space nor a slash. So the guards are now unreachable VIA THE
    OBSERVERS PATH.

    That is the right trade and not a loss of coverage: a row this consumer
    accepted while core's schema refused it would be a NEW drift row, and the
    5.1 gate asserts exactly that the two sides accept and refuse the same
    table. `agent/foo` is not a legal role, so honouring it was the bug.

    THE GUARDS STAY in the hook. Same reasoning design D5 gives for keeping the
    hook's refusal after config-time validation exists: a detector that assumes
    its upstream check ran is not a detector. If the resolver is ever swapped
    again, the guards are what stands between a bad value and the frontmatter.
    They are dead weight that costs nothing and the next parser change is
    exactly when they stop being dead.
    """

    def test_a_name_with_a_SPACE_is_refused(self, tmp_path):
        """Still refused, still writes nothing — by canon's role shape now
        rather than by the hook's own screen."""
        root, repo = _tenant(tmp_path, "observers:\n  - two words\n")
        result = _run(root, repo)
        assert _messages(root) == []
        assert "must match" in result.stderr
        assert "two words" in result.stderr, "the refusal must name the offending value"

    def test_a_name_with_a_SLASH_is_refused_rather_than_slugified(self, tmp_path):
        """The behaviour change worth stating out loud. The original reporter's
        intent was 'sanitise the FILENAME, never the recipient', which was
        right while `agent/foo` was a legal-but-awkward role. Under canon it is
        not a legal role at all, so the honest answer is a refusal, not a
        sanitised path."""
        root, repo = _tenant(tmp_path, "observers:\n  - agent/foo\n")
        result = _run(root, repo)
        assert _messages(root) == [], "a role canon refuses must not reach the bus"
        assert "agent/foo" in result.stderr
        assert "must match" in result.stderr

    def test_the_guards_are_still_PRESENT_even_though_canon_screens_first(self):
        """Asserted on the source, because behaviour cannot reach them any
        more. Deleting them would be removing the only thing that catches a
        bad value if the resolver is replaced."""
        body = HOOK.read_text(encoding="utf-8")
        assert "not a usable agent name" in body, "the downstream recipient guard was deleted"
        assert "PRIMARY_SLUG" in body, "filename slugification was deleted"

    def test_a_legal_role_with_a_hyphen_still_works(self, tmp_path):
        """The shape canon DOES permit, so the screen is not simply refusing
        everything interesting."""
        root, repo = _tenant(tmp_path, "observers:\n  - cto-reviewer-2\n")
        result = _run(root, repo)
        msgs = _messages(root)
        assert len(msgs) == 1, result.stderr
        assert "to: cto-reviewer-2" in msgs[0].read_text(encoding="utf-8")


class TestTwoTwoTheHookAndCANONAgreeOnTheVocabulary:
    """2.2 / seam 4.1 / the consumer half of spec-agent's 5.5 gate.

    5.5 asserts that the declarable kinds and the consumer-emittable kinds are
    equal, and that the test fails if either side gains a kind alone. This
    asserts it from the consumer, against core's constant — so the hook cannot
    grow a kind canon does not know, and canon cannot grow one nothing emits,
    without a red test here.
    """

    @staticmethod
    def _kinds_the_hook_can_emit() -> set[str]:
        """Every kind the hook's derivation can assign, read out of its source.

        Deliberately parsed from the script rather than listed here: a list in
        this file would be the third copy of the vocabulary.
        """
        import re

        body = HOOK.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
        appended = set(re.findall(r'TRIGGERS="\$TRIGGERS ([a-z][a-z0-9-]*)"', code))
        assigned = set(re.findall(r'TRIGGERS="([a-z][a-z0-9-]*)"', code))
        return appended | assigned

    def test_the_hook_emits_exactly_what_core_declares_emittable(self):
        from otaman_core.observers import EMITTABLE_KINDS

        emitted = self._kinds_the_hook_can_emit()
        assert emitted, "could not read any kind out of the hook — the extractor is broken"
        assert emitted == set(EMITTABLE_KINDS), (
            "the hook's derivation and otaman_core.observers.EMITTABLE_KINDS have "
            f"diverged. only the hook: {sorted(emitted - set(EMITTABLE_KINDS))}; "
            f"only core: {sorted(set(EMITTABLE_KINDS) - emitted)}"
        )

    def test_the_hook_never_emits_a_kind_pending_removal(self):
        """`pr` is declarable and unemittable by design (D4). If the hook ever
        emits it, the asymmetry 5.5 exists to catch has flipped sides."""
        from otaman_core.observers import PENDING_REMOVAL

        emitted = self._kinds_the_hook_can_emit()
        for kind in PENDING_REMOVAL:
            assert kind not in emitted, f"the hook now emits {kind!r}, which is pending removal"

    def test_the_hook_probes_the_SUBMODULE_not_the_package(self):
        """An installed venv can import `otaman_core` from a bundle predating
        core #137 and still raise on `otaman_core.observers` — reproduced on
        this tenant, reported in 20261210T104743. A package-level probe returns
        an interpreter that cannot run the resolver."""
        import re

        body = HOOK.read_text(encoding="utf-8")
        calls = re.findall(r"resolve_otaman_python\s+\S+\s+(\S+)", body)
        assert calls, "the hook no longer resolves an interpreter at all"
        assert all(m == "otaman_core.observers" for m in calls), (
            "the probe must name the SUBMODULE; `otaman_core` alone passes on an "
            f"interpreter that cannot import the shape. got: {calls}"
        )
        # Asserted on the call, not on the file: a sabotage that weakened the
        # probe to `otaman_core` went undetected while this test matched the
        # explanatory COMMENT above it, which still said the right thing.

    def test_the_hook_carries_no_kind_list_for_SCOPING(self):
        """The derivation (file pattern -> kind) stays in the hook; deciding
        which kinds EXIST does not. A membership test against a local list
        would be the shadowed vocabulary 4.1 forbids."""
        body = HOOK.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in body.splitlines() if not ln.lstrip().startswith("#"))
        assert "EMITTABLE_KINDS" not in code, (
            "the hook should pass its kinds to the resolver, which reads core's "
            "constant — not inline the constant's name into bash"
        )


class TestTheTriggerListRendersCleanly:
    def test_no_leading_space_inside_the_brackets(self, tmp_path):
        """`[ spec-change]` — the accumulator starts empty and every branch
        appends " $kind", so the first kind carried the separator. Cosmetic,
        but it reached operators: spotted on a real commit (20261210T104317).

        THE FIXTURE MATTERS, and the first version of this test was vacuous
        because of it. A `.py` commit falls through to the `TRIGGERS="code-change"`
        FALLBACK, which assigns rather than appends and so never carries the
        separator. Reverting the fix left that case green. The bug needs a kind
        that comes from an APPEND branch, so this commits a workflow file.
        """
        root, repo = _tenant(tmp_path, NO_OBSERVERS)
        wf = repo / ".github" / "workflows"
        wf.mkdir(parents=True)
        (wf / "ci.yml").write_text("on: push\n", encoding="utf-8")
        env = {**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}
        subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
        subprocess.run(
            ["git", "commit", "-qm", "ci: add a workflow"], cwd=repo, check=True, env=env
        )

        result = _run(root, repo)
        assert "ci-change" in result.stderr, (
            f"fixture did not produce an appended kind: {result.stderr!r}"
        )
        assert "[ " not in result.stderr, f"leading space in the kind list: {result.stderr!r}"

    def test_the_fallback_kind_renders_cleanly_too(self, tmp_path):
        """The other branch: assigned rather than appended."""
        root, repo = _tenant(tmp_path, NO_OBSERVERS)
        result = _run(root, repo)
        assert "[code-change]" in result.stderr

    def test_the_kind_list_also_renders_cleanly_in_the_MESSAGE(self, tmp_path):
        root, repo = _tenant(tmp_path, WITH_OBSERVERS)
        _run(root, repo)
        text = _messages(root)[0].read_text(encoding="utf-8")
        assert "- code-change" in text
        assert "- \n" not in text, "an empty bullet means the accumulator leaked a blank field"
