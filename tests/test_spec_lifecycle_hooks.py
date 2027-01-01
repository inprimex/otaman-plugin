"""spec-lifecycle-enforcement clauses 1 and 3: the gate runs on the git act.

Real git, real installed hooks and the real ``otaman spec gate`` in a throwaway
program with no remote service and no CI. Verification 2027-01-01 found that the
gate command said BLOCKED while ``git merge`` and an archive commit succeeded.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from otaman_plugin import generate_agent_config as gac

REPO = Path(__file__).resolve().parent.parent
pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives POSIX git hooks")

APPROVED_TO_AUTHOR = "stage: authored\nscr_approved_by: h\n"
UNAPPROVED = "stage: authored\n"
SPEC_APPROVED = "stage: spec-approved\napproved_by: h\n"


class Program:
    def __init__(self, tmp_path: Path, mode: str):
        self.home = tmp_path / "home"
        self.meta = self.home / "prog" / "meta"
        self.specs = self.home / "prog" / "specs"
        self.meta.mkdir(parents=True)
        self.specs.mkdir()
        (self.meta / "platform.yaml").write_text(
            "project: throwaway\nversion: '1.0'\n"
            "repos: [{name: specs, path: ../specs, owner: spec-agent}]\n"
            "specs: {path: ../specs}\n"
            f"spec_policy: {{enforcement: {mode}}}\n"
        )
        # The real CLI, run from the sibling checkouts.
        self.otaman = tmp_path / "otaman"
        paths = os.pathsep.join(
            str(p)
            for p in (REPO / "src", REPO.parent / "otaman-cli/src", REPO.parent / "otaman-core/src")
        )
        self.otaman.write_text(
            f'#!/bin/sh\nPYTHONPATH="{paths}" exec "{sys.executable}" -c '
            "'import sys; from otaman_cli.main import main; sys.exit(main())' \"$@\"\n"
        )
        self.otaman.chmod(0o755)
        self.env = {
            **os.environ,
            "HOME": str(self.home),
            "OTAMAN_BIN": str(self.otaman),
            "GIT_CONFIG_GLOBAL": os.devnull,
            "GIT_AUTHOR_NAME": "t",
            "GIT_AUTHOR_EMAIL": "t@example.invalid",
            "GIT_COMMITTER_NAME": "t",
            "GIT_COMMITTER_EMAIL": "t@example.invalid",
        }
        self.git("init", "-q", "-b", "main")
        (self.specs / "README.md").write_text("x\n")
        self.commit("base")

    @property
    def hooks(self) -> Path:
        return self.specs / ".git" / "hooks"

    def git(self, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            ["git", *args], cwd=self.specs, env=self.env, capture_output=True, text=True
        )

    def commit(self, message: str) -> subprocess.CompletedProcess[str]:
        self.git("add", "-A")
        return self.git("commit", "-qm", message)

    def install(self) -> list[str]:
        config = gac.load_config(self.meta / "platform.yaml")
        return gac.install_spec_lifecycle_hooks(self.meta, config)

    def change(self, name: str, openspec: str | None, *, delta: bool = True) -> None:
        """A change on its own branch, leaving ``main`` checked out."""
        assert self.git("switch", "-qc", name, "main").returncode == 0
        directory = self.specs / "openspec" / "changes" / name
        (directory / "specs" / "cap").mkdir(parents=True)
        if delta:
            (directory / "specs" / "cap" / "spec.md").write_text("delta\n")
        (directory / "proposal.md").write_text("p\n")
        if openspec is not None:
            (directory / ".openspec.yaml").write_text(openspec)
        assert self.commit(name).returncode == 0
        assert self.git("switch", "-q", "main").returncode == 0

    def head(self) -> str:
        return self.git("log", "-1", "--format=%s").stdout.strip()

    def merge(self, branch: str, *flags: str) -> subprocess.CompletedProcess[str]:
        return self.git("merge", *(flags or ("--no-ff",)), "-m", f"merge {branch}", branch)

    def archive(self, name: str) -> subprocess.CompletedProcess[str]:
        (self.specs / "openspec" / "changes" / "archive").mkdir(exist_ok=True)
        self.git("mv", f"openspec/changes/{name}", f"openspec/changes/archive/2027-01-01-{name}")
        return self.git("commit", "-qm", f"archive {name}")


@pytest.fixture
def make(tmp_path, monkeypatch):
    def _make(mode: str = "block") -> Program:
        program = Program(tmp_path, mode)
        monkeypatch.setenv("HOME", str(program.home))
        return program

    return _make


class TestMergeCommit:
    @pytest.mark.parametrize("openspec", [UNAPPROVED, None])
    def test_block_refuses_an_unapproved_delta(self, make, openspec):
        program = make()
        program.install()
        program.change("sneaky", openspec)
        result = program.merge("sneaky")
        assert result.returncode != 0
        assert "BLOCKED at merge: 'sneaky'" in result.stderr
        assert program.head() == "base"
        # Finishing the stopped merge by hand is refused too.
        assert program.git("commit", "-qm", "anyway").returncode != 0

    @pytest.mark.parametrize("openspec", [APPROVED_TO_AUTHOR, SPEC_APPROVED])
    def test_an_approved_change_merges(self, make, openspec):
        program = make()
        program.install()
        program.change("good", openspec)
        result = program.merge("good")
        assert result.returncode == 0, result.stderr
        assert program.head() == "merge good"

    def test_a_delta_free_change_merges(self, make):
        program = make()
        program.install()
        program.change("docs", UNAPPROVED, delta=False)
        assert program.merge("docs").returncode == 0

    @pytest.mark.parametrize("mode", ["warn", "self-waive"])
    def test_other_modes_proceed_and_say_so(self, make, mode):
        program = make(mode)
        program.install()
        program.change("sneaky", UNAPPROVED)
        result = program.merge("sneaky")
        assert result.returncode == 0, result.stderr
        assert f"waived by enforcement={mode}" in result.stderr

    def test_a_squash_merge_is_refused_at_its_commit(self, make):
        program = make()
        program.install()
        program.change("sneaky", UNAPPROVED)
        program.git("merge", "--squash", "sneaky")
        assert program.git("commit", "-qm", "squashed").returncode != 0
        assert program.head() == "base"

    def test_unparseable_record_is_refused_even_in_warn(self, make):
        program = make("warn")
        program.install()
        program.change("broken", "stage: [unclosed\n")
        result = program.merge("broken")
        assert result.returncode != 0
        assert "does not parse" in result.stderr

    def test_the_committed_record_is_judged_not_the_working_tree(self, make):
        program = make()
        program.install()
        program.change("sneaky", UNAPPROVED)
        program.git("merge", "--no-ff", "--no-commit", "sneaky")
        record = program.specs / "openspec/changes/sneaky/.openspec.yaml"
        record.write_text(APPROVED_TO_AUTHOR)  # edited, never staged
        assert program.git("commit", "-qm", "m").returncode != 0


class TestFastForwardAndPush:
    def _remote(self, program, tmp_path):
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        program.git("remote", "add", "origin", str(remote))
        assert program.git("push", "-q", "origin", "main").returncode == 0

    def test_fast_forward_is_reported_and_its_push_refused(self, make, tmp_path):
        program = make()
        program.install()
        self._remote(program, tmp_path)
        program.change("sneaky", UNAPPROVED)
        result = program.merge("sneaky", "--ff-only")
        assert result.returncode == 0  # git offers no hook that can refuse it
        assert "ALREADY on the branch" in result.stderr
        push = program.git("push", "origin", "main")
        assert push.returncode != 0
        assert "BLOCKED at merge: 'sneaky'" in push.stderr

    def test_approved_push_and_feature_branch_push_pass(self, make, tmp_path):
        program = make()
        program.install()
        self._remote(program, tmp_path)
        program.change("sneaky", UNAPPROVED)
        assert program.git("push", "origin", "sneaky").returncode == 0
        program.change("good", APPROVED_TO_AUTHOR)
        program.merge("good")
        push = program.git("push", "origin", "main")
        assert push.returncode == 0, push.stderr


class TestArchive:
    def test_block_refuses_archiving_an_unapproved_change(self, make):
        program = make()
        program.change("early", APPROVED_TO_AUTHOR)  # approved to author only
        program.merge("early")
        program.install()
        result = program.archive("early")
        assert result.returncode != 0
        assert "BLOCKED at archive: 'early'" in result.stderr

    def test_an_approved_change_archives(self, make):
        program = make()
        program.change("done", SPEC_APPROVED)
        program.merge("done")
        program.install()
        result = program.archive("done")
        assert result.returncode == 0, result.stderr


class TestGateCannotRun:
    @pytest.mark.parametrize("mode,merges", [("block", False), ("warn", True)])
    def test_failing_otaman_is_named_and_follows_the_mode(self, make, mode, merges):
        program = make(mode)
        program.install()
        program.change("sneaky", APPROVED_TO_AUTHOR)
        program.otaman.write_text("#!/bin/sh\necho boom >&2\nexit 1\n")
        result = program.merge("sneaky")
        assert (result.returncode == 0) is merges, result.stderr
        assert "NOT CHECKED" in result.stderr and "boom" in result.stderr

    @pytest.mark.parametrize("mode,merges", [("block", False), ("warn", True)])
    def test_missing_hook_script_follows_the_mode(self, make, mode, merges):
        program = make(mode)
        program.install()
        program.change("sneaky", UNAPPROVED)
        hook = program.hooks / "pre-merge-commit"
        hook.write_text(hook.read_text().replace("spec-lifecycle-hook.py", "gone.py"))
        result = program.merge("sneaky")
        assert (result.returncode == 0) is merges, result.stderr
        assert "NOT CHECKED" in result.stderr


class TestUsersOwnHooks:
    def _user_hook(self, program, name, text, mode=0o755):
        hook = program.hooks / name
        hook.write_text(text)
        hook.chmod(mode)

    def test_hook_ending_in_exit_0_still_runs_and_cannot_skip_the_gate(self, make, tmp_path):
        program = make()
        self._user_hook(program, "pre-merge-commit", "#!/bin/sh\necho MINE >&2\nexit 0\n")
        program.install()
        program.change("good", APPROVED_TO_AUTHOR)
        assert "MINE" in program.merge("good").stderr
        program.change("sneaky", UNAPPROVED)
        assert program.merge("sneaky").returncode != 0

    def test_users_pre_push_still_reads_stdin(self, make, tmp_path):
        program = make()
        self._user_hook(program, "pre-push", '#!/bin/sh\nread a b c d\necho "SAW $c" >&2\n')
        program.install()
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        program.git("remote", "add", "origin", str(remote))
        result = program.git("push", "origin", "main")
        assert result.returncode == 0, result.stderr
        assert "SAW refs/heads/main" in result.stderr

    def test_non_shell_hook_is_chained_and_its_failure_kept(self, make):
        program = make()
        self._user_hook(program, "pre-commit", f"#!{sys.executable}\nraise SystemExit('PY-HOOK')\n")
        program.install()
        (program.specs / "a").write_text("a\n")
        result = program.commit("a")
        assert result.returncode != 0 and "PY-HOOK" in result.stderr

    def test_inactive_hook_is_kept_and_not_switched_on(self, make):
        program = make()
        self._user_hook(program, "pre-push", "#!/bin/sh\nexit 1\n", mode=0o644)
        program.install()
        assert (program.hooks / "pre-push.disabled").read_text() == "#!/bin/sh\nexit 1\n"

    def test_reinstall_is_idempotent(self, make):
        program = make()
        self._user_hook(program, "pre-commit", "#!/bin/sh\necho mine\n")
        program.install()
        first = {p.name: p.read_text() for p in program.hooks.iterdir() if p.suffix != ".sample"}
        program.install()
        again = {p.name: p.read_text() for p in program.hooks.iterdir() if p.suffix != ".sample"}
        assert first == again

    def test_hooks_path_elsewhere_is_an_error(self, make):
        program = make()
        program.git("config", "core.hooksPath", "elsewhere")
        assert program.install()[0].startswith("ERROR")


def test_init_installs_the_gates(make):
    program = make()
    result = subprocess.run(
        [sys.executable, "-m", "otaman_plugin.generate_agent_config", "platform.yaml"],
        cwd=program.meta,
        env={
            **program.env,
            "PYTHONPATH": os.pathsep.join([str(REPO / "src"), str(REPO.parent / "otaman-cli/src")]),
        },
        capture_output=True,
        text=True,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    program.change("sneaky", UNAPPROVED)
    assert "BLOCKED at merge" in program.merge("sneaky").stderr


class TestPlainMergeCannotFastForwardPastTheGate:
    """Roman's decision of 2027-01-01: merge.ff=false and pull.ff=only."""

    def _config(self, program, key):
        return program.git("config", "--local", "--get", key).stdout.strip()

    def test_plain_merge_of_an_unapproved_change_is_refused(self, make):
        program = make()
        program.install()
        program.change("sneaky", UNAPPROVED)
        result = program.git("merge", "--no-edit", "sneaky")  # could fast-forward
        assert result.returncode != 0
        assert "BLOCKED at merge: 'sneaky'" in result.stderr
        assert program.head() == "base"

    def test_plain_merge_of_an_approved_change_passes(self, make):
        program = make()
        program.install()
        program.change("good", APPROVED_TO_AUTHOR)
        result = program.git("merge", "--no-edit", "good")
        assert result.returncode == 0, result.stderr
        assert (program.specs / "openspec" / "changes" / "good").is_dir()

    def test_explicit_ff_is_a_bypass_that_push_still_refuses(self, make, tmp_path):
        program = make()
        program.install()
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", str(remote)], check=True)
        program.git("remote", "add", "origin", str(remote))
        assert program.git("push", "-q", "origin", "main").returncode == 0
        program.change("sneaky", UNAPPROVED)
        assert program.git("merge", "--ff", "sneaky").returncode == 0
        assert program.git("push", "origin", "main").returncode != 0

    def test_git_pull_still_works(self, make, tmp_path):
        program = make()
        remote = tmp_path / "remote.git"
        subprocess.run(["git", "init", "-q", "--bare", "-b", "main", str(remote)], check=True)
        program.git("remote", "add", "origin", str(remote))
        assert program.git("push", "-qu", "origin", "main").returncode == 0
        other = tmp_path / "other"

        def elsewhere(*args):
            subprocess.run(["git", *args], cwd=other, env=program.env, check=True)

        subprocess.run(["git", "clone", "-q", str(remote), str(other)], env=program.env, check=True)
        elsewhere("commit", "-q", "--allow-empty", "-m", "theirs")
        elsewhere("push", "-q")
        program.install()
        result = program.git("pull")
        assert result.returncode == 0, result.stderr
        assert program.head() == "theirs"  # fast-forwarded, no merge commit
        # Diverged: pull.ff=only refuses to merge, and rebasing still works.
        elsewhere("commit", "-q", "--allow-empty", "-m", "theirs again")
        elsewhere("push", "-q")
        program.git("commit", "-q", "--allow-empty", "-m", "mine")
        assert program.git("pull").returncode != 0
        assert program.git("pull", "--rebase").returncode == 0

    def test_a_users_values_are_kept_and_reported(self, make):
        program = make()
        program.git("config", "merge.ff", "only")
        program.git("config", "pull.ff", "false")
        results = program.install()
        assert (self._config(program, "merge.ff"), self._config(program, "pull.ff")) == (
            "only",
            "false",
        )
        warnings = [r for r in results if r.startswith("WARNING")]
        assert len(warnings) == 2
        assert "merge.ff=only" in warnings[0] and "NOT gated" in warnings[0]

    def test_reinstall_says_nothing_about_its_own_values(self, make):
        program = make()
        assert any("Set merge.ff=false" in r for r in program.install())
        assert not any("ff=" in r for r in program.install())
