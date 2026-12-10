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

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
HOOK = REPO / "scripts" / "post-commit-hook.sh"

pytestmark = pytest.mark.skipif(shutil.which("git") is None, reason="git not on PATH")


def _tenant(tmp_path: pathlib.Path, platform_yaml: str) -> tuple[pathlib.Path, pathlib.Path]:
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
    env = {
        **os.environ,
        "OTAMAN_ROOT": str(root),
        "OTAMAN_PROJECT_ROOT": str(root),
        "GIT_CONFIG_GLOBAL": str(root.parent / "gitconfig"),
    }
    if path_extra is not None:
        env["PATH"] = path_extra
    return subprocess.run(["bash", str(HOOK)], cwd=repo, capture_output=True, text=True, env=env)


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
      - security-change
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
        for trigger in ("code-change", "ci-change", "security-change"):
            assert trigger not in names
        for m in _messages(root):
            head = m.read_text(encoding="utf-8").split("---")[1]
            for trigger in ("code-change", "ci-change", "security-change"):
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
        root, repo = _tenant(tmp_path, "observers:\n  - role: w\n    triggers: []\n")
        result = _run(root, repo)
        assert _messages(root) == []
        assert "empty" in result.stderr.lower()


class TestTheDefenceInDepthIsActuallyREACHABLE:
    """Sabotage caught these as untested: with a map-shaped block the refusal
    fires first, so nothing downstream of it could be exercised that way.

    But both guards are reachable by a flat entry that is still not a usable
    agent name — which is the realistic case anyway, since the refusal only
    screens for `:`."""

    def test_a_name_with_a_SPACE_is_refused_before_frontmatter(self, tmp_path):
        """Passes the `:` screen, would still break the `to:` line's meaning
        and the filename. The guard, not the refusal, catches this."""
        root, repo = _tenant(tmp_path, "observers:\n  - two words\n")
        result = _run(root, repo)
        assert _messages(root) == []
        assert "not a usable agent name" in result.stderr

    def test_a_name_needing_SLUGIFY_keeps_the_real_value_in_to(self, tmp_path):
        """The reporter's design intent: sanitise the FILENAME, never the
        recipient. `agent/foo` is a legal YAML scalar and a bad path
        component."""
        root, repo = _tenant(tmp_path, "observers:\n  - agent/foo\n")
        result = _run(root, repo)
        msgs = _messages(root)
        assert len(msgs) == 1, result.stderr
        assert "/" not in msgs[0].name, "an unslugified name reached the path"
        assert "agent-foo" in msgs[0].name
        assert "to: agent/foo" in msgs[0].read_text(encoding="utf-8"), (
            "the recipient was mangled; only the filename should be slugified"
        )
