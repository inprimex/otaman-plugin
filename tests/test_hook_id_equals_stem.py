"""The commit hooks write `id` == the stem, and never overwrite a sibling.

THE DEFECT. Both hooks built `MSG_ID="${MSG_TIMESTAMP}-${COMMIT_HASH}"`. A short
commit hash is a COMMIT identity, not a message identity, so every tool emitting
more than one message per commit collides with itself and with every other such
tool. cli-agent measured it across 7220 active messages (20261227T055252): of
104 genuine collisions — same id, DIFFERENT bodies — **91 are this form**,
against 11 for the sender-truncation form plugin #166 fixed. Their worked
example, id `20260104T100633-454248d`: a spec-change notification and a
post-commit review from one commit.

CORRECTED 2026-12-27: this claimed `otaman ack` keys on the id, so a collision
meant acking one message could resolve another. False — `bus_messaging.py:953`
keys the sidecar on the FILE's stem, so acknowledgement was never affected
(cli-agent verified against a replica, 20261227T072047). The real cost is
id-based LOOKUP: `otaman read <id>` refuses or resolves arbitrarily, and the
confirmation ledger's "stem OR id" key loses uniqueness on the id half.

THE WORSE HALF, which nobody reported: `cat > "$MSG_FILE"` TRUNCATES. Two
commits in the same second in one repo silently lost the first message — no
error, no second file. Resolving the path before deriving the id fixes both, and
`<stem>-2` matches the suffix convention core's `write_message_exclusive`
already uses.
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
POST_COMMIT = REPO / "scripts" / "post-commit-hook.sh"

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


PLATFORM = """\
project: acme
repos:
  - name: acme-widget
    path: acme-widget
    owner: plugin-agent
observers:
  - role: cto-reviewer
    triggers: [code-change]
"""


def _tenant(tmp_path: pathlib.Path) -> tuple[pathlib.Path, pathlib.Path]:
    _require_git()
    root = tmp_path / "otaman-meta"
    (root / ".agents" / "bus" / "active").mkdir(parents=True)
    (root / "platform.yaml").write_text(PLATFORM, encoding="utf-8")
    repo = tmp_path / "acme-widget"
    repo.mkdir()
    env = {**os.environ, "GIT_CONFIG_GLOBAL": str(tmp_path / "gitconfig")}
    subprocess.run(["git", "init", "-q"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "config", "user.email", "t@t"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "config", "user.name", "t"], cwd=repo, check=True, env=env)
    (repo / "README.md").write_text("acme\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "chore: init"], cwd=repo, check=True, env=env)
    (repo / "thing.py").write_text("x = 1\n", encoding="utf-8")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True, env=env)
    subprocess.run(["git", "commit", "-qm", "feat: a thing"], cwd=repo, check=True, env=env)
    return root, repo


def _run(root: pathlib.Path, repo: pathlib.Path):
    _require_posix_hook()
    env = {
        **os.environ,
        "OTAMAN_ROOT": str(root),
        "OTAMAN_PROJECT_ROOT": str(root),
        "GIT_CONFIG_GLOBAL": str(root.parent / "gitconfig"),
    }
    return subprocess.run(
        [BASH, str(POST_COMMIT)], cwd=repo, capture_output=True, text=True, env=env
    )


def _run_at(root: pathlib.Path, repo: pathlib.Path, stamp: str, tmp_path: pathlib.Path):
    _require_posix_hook()
    """Run the hook with `date` pinned, so a same-second collision is forced.

    The hook takes its timestamp from `date -u +%Y%m%dT%H%M%S`, which is not
    injectable — so the clock is shimmed on PATH. Without this the two runs
    land in different seconds, no collision occurs, and the suffix loop is
    never exercised: removing it passed the whole suite until this existed.
    """
    shim = tmp_path / "shim"
    shim.mkdir(exist_ok=True)
    fake = shim / "date"
    fake.write_text(f'#!/usr/bin/env bash\nprintf "%s\\n" "{stamp}"\n', encoding="utf-8")
    fake.chmod(0o755)
    env = {
        **os.environ,
        "OTAMAN_ROOT": str(root),
        "OTAMAN_PROJECT_ROOT": str(root),
        "GIT_CONFIG_GLOBAL": str(root.parent / "gitconfig"),
        "PATH": f"{shim}{os.pathsep}{os.environ['PATH']}",
    }
    return subprocess.run(
        [BASH, str(POST_COMMIT)], cwd=repo, capture_output=True, text=True, env=env
    )


def _messages(root: pathlib.Path) -> list[pathlib.Path]:
    return sorted((root / ".agents" / "bus" / "active").glob("*.md"))


def _id_of(path: pathlib.Path) -> str:
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("id:"):
            return line.split(":", 1)[1].strip()
    return ""


class TestTheIdIsTheStem:
    def test_a_written_message_carries_its_own_stem_as_id(self, tmp_path):
        root, repo = _tenant(tmp_path)
        _run(root, repo)
        msgs = _messages(root)
        assert msgs, "the hook wrote nothing; fixture is wrong, not the code"
        for m in msgs:
            assert _id_of(m) == m.stem, f"{m.name} carries another identity"

    def test_the_id_is_not_a_commit_hash(self, tmp_path):
        """The shape cli measured: `<ts>-<7hex>` is a commit identity and two
        messages from one commit shared it."""
        import re

        root, repo = _tenant(tmp_path)
        _run(root, repo)
        for m in _messages(root):
            assert not re.fullmatch(r"\d{8}T\d{6}-[0-9a-f]{7}", _id_of(m))

    def test_the_commit_hash_is_still_in_the_BODY(self, tmp_path):
        """It belongs there — a reviewer needs to know which commit. What it
        must not be is the message's identity."""
        root, repo = _tenant(tmp_path)
        _run(root, repo)
        msgs = _messages(root)
        assert any("Commit" in m.read_text(encoding="utf-8") for m in msgs)


class TestASecondMessageDoesNotOverwriteTheFirst:
    """Clock-pinned, because the unpinned version was vacuous.

    Two plain runs land in different seconds, so no collision occurs and the
    suffix loop is never reached — removing the loop entirely passed all ten
    tests until `date` was shimmed. Caught by the sabotage pass, which is the
    second time today a test of mine asserted nothing.
    """

    STAMP = "20261227T060000"

    def test_two_runs_in_ONE_second_produce_TWO_files(self, tmp_path):
        """`cat >` truncates. Before the fix the second run silently replaced
        the first message — no error, no second file."""
        root, repo = _tenant(tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        assert len(_messages(root)) == 1
        _run_at(root, repo, self.STAMP, tmp_path)
        msgs = _messages(root)
        assert len(msgs) == 2, f"a same-second message was overwritten: {[m.name for m in msgs]}"

    def test_the_second_file_carries_the_suffix(self, tmp_path):
        root, repo = _tenant(tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        names = [m.name for m in _messages(root)]
        assert any(n.endswith("-2.md") for n in names), names

    def test_the_suffixed_file_also_has_id_EQUAL_to_its_own_stem(self, tmp_path):
        """The suffix must reach the id too, or the collision fix reintroduces
        the identity bug it was meant to remove."""
        root, repo = _tenant(tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        for m in _messages(root):
            assert _id_of(m) == m.stem

    def test_the_ids_across_the_two_files_are_DISTINCT(self, tmp_path):
        root, repo = _tenant(tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        _run_at(root, repo, self.STAMP, tmp_path)
        ids = [_id_of(m) for m in _messages(root)]
        assert len(set(ids)) == len(ids) == 2, f"collision survived: {ids}"


class TestTheOldFormCannotReturn:
    @pytest.mark.parametrize("hook", ["post-commit-hook.sh", "spec-change-hook.sh"])
    def test_no_hook_assigns_MSG_ID_from_a_commit_hash(self, hook):
        src = (REPO / "scripts" / hook).read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        assert 'MSG_ID="${MSG_TIMESTAMP}-${COMMIT_HASH}"' not in code

    @pytest.mark.parametrize("hook", ["post-commit-hook.sh", "spec-change-hook.sh"])
    def test_every_hook_derives_MSG_ID_from_the_resolved_filename(self, hook):
        src = (REPO / "scripts" / hook).read_text(encoding="utf-8")
        assert 'MSG_ID="$(basename "$MSG_FILE" .md)"' in src
