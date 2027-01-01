"""no-silent-success gate repair (verification 2027-01-01), clauses 1-3.

Each test runs the real module or entry point against a throwaway program.
The previous tests called the helpers, which returned ERROR strings correctly
while the run around them still printed "Done." and exited 0.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from otaman_plugin.doctor_checks import run_all_checks

REPO = Path(__file__).resolve().parent.parent
PLATFORM = """\
project: throwaway
version: "1.0"
repos:
  - {name: app, path: ../app, owner: app-agent, tech: python}
  - {name: specs, path: ../specs, owner: spec-agent, tech: docs}
specs: {path: ../specs, owner: spec-agent, framework: openspec}
"""

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives POSIX git hooks")


@pytest.fixture
def program(tmp_path, monkeypatch):
    home = tmp_path / "home"
    meta = home / "prog" / "meta"
    meta.mkdir(parents=True)
    monkeypatch.setenv("HOME", str(home))
    (meta / "platform.yaml").write_text(PLATFORM)
    for name in ("app", "specs"):
        repo = meta.parent / name
        repo.mkdir()
        subprocess.run(["git", "init", "-q", str(repo)], check=True)
        (repo / ".otaman").write_text("../meta\n")
    change = meta.parent / "specs" / "openspec" / "changes" / "c1"
    change.mkdir(parents=True)
    (change / "tasks.md").write_text("## 1. Work\n\n- [ ] 1.1 do the thing @app\n")
    return meta


def _tree(tmp_path: Path, name: str = "tree") -> Path:
    """A private copy of the plugin tree that a test may damage or move."""
    tree = tmp_path / name
    for part in ("src", "scripts", "servers", "hooks"):
        shutil.copytree(REPO / part, tree / part, ignore=shutil.ignore_patterns("__pycache__"))
    return tree


def _run(tree: Path, cwd: Path, module: str, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join([str(tree / "src"), str(REPO.parent / "otaman-cli" / "src")]),
    }
    return subprocess.run(
        [sys.executable, "-m", module, *args], cwd=cwd, env=env, capture_output=True, text=True
    )


def _init(tree: Path, meta: Path) -> subprocess.CompletedProcess[str]:
    return _run(tree, meta, "otaman_plugin.generate_agent_config", str(meta / "platform.yaml"))


def _shim_findings(meta: Path):
    return [w for w in run_all_checks(meta) if w.code.startswith("NSS1_HOOK_SHIM")]


class TestInertHookAtInstall:
    def test_healthy_tree_succeeds(self, program, tmp_path):
        result = _init(_tree(tmp_path), program)
        assert result.returncode == 0, result.stdout + result.stderr
        assert "Done." in result.stdout

    def test_inert_tree_ends_non_zero_without_done(self, program, tmp_path):
        tree = _tree(tmp_path)
        (tree / "scripts" / "_resolve.sh").unlink()
        result = _init(tree, program)
        assert result.returncode == 1, result.stdout + result.stderr
        assert "Done." not in result.stdout
        assert "NOT installed" in result.stderr
        # None of the three hook kinds is installed from a tree that cannot run them.
        for repo in ("app", "specs"):
            hooks = program.parent / repo / ".git" / "hooks"
            # A hook file may exist for some other gate; none may call these three.
            for hook in ("post-commit", "pre-commit"):
                text = (hooks / hook).read_text() if (hooks / hook).exists() else ""
                for script in ("post-commit-hook.sh", "spec-change-hook.sh", "check-branch.sh"):
                    assert script not in text

    @pytest.mark.parametrize("script", ["spec-change-hook.sh", "check-branch.sh"])
    def test_a_missing_hook_script_fails_the_run(self, program, tmp_path, script):
        tree = _tree(tmp_path)
        (tree / "scripts" / script).unlink()
        result = _init(tree, program)
        assert result.returncode == 1, result.stdout + result.stderr
        assert script in result.stderr


class TestDoctorProbesInstalledHook:
    def test_healthy_install_has_no_findings(self, program, tmp_path):
        _init(_tree(tmp_path), program)
        assert _shim_findings(program) == []

    def test_shim_calling_a_missing_script_is_an_error(self, program, tmp_path):
        tree = _tree(tmp_path)
        _init(tree, program)
        tree.rename(tmp_path / "moved")
        broken = _shim_findings(program)
        assert {(w.repo, w.severity) for w in broken} == {("app", "error"), ("specs", "error")}
        assert all("does not exist" in w.message for w in broken)

    def test_shim_into_an_inert_tree_is_an_error(self, program, tmp_path):
        tree = _tree(tmp_path)
        _init(tree, program)
        (tree / "scripts" / "_resolve.sh").unlink()
        assert any("_resolve.sh" in w.message for w in _shim_findings(program))

    def test_non_executable_shim_is_an_error(self, program, tmp_path):
        _init(_tree(tmp_path), program)
        (program.parent / "app" / ".git" / "hooks" / "post-commit").chmod(0o644)
        assert [w.repo for w in _shim_findings(program) if "executable" in w.message] == ["app"]

    def test_hooks_path_elsewhere_is_an_error(self, program, tmp_path):
        _init(_tree(tmp_path), program)
        app = program.parent / "app"
        subprocess.run(["git", "-C", str(app), "config", "core.hooksPath", "x"], check=True)
        assert any(w.repo == "app" and "hooksPath" in w.message for w in _shim_findings(program))

    def test_a_users_own_hook_is_not_judged(self, program):
        hook = program.parent / "app" / ".git" / "hooks" / "post-commit"
        hook.write_text("#!/bin/sh\necho mine\n")
        assert _shim_findings(program) == []


class TestDeadInterpreter:
    """A hook whose shebang names a missing program: git cannot start it."""

    DEAD = "#!/nonexistent/bash\necho mine\n"

    def _hook(self, program, repo: str, name: str, text: str) -> Path:
        hook = program.parent / repo / ".git" / "hooks" / name
        hook.write_text(text)
        hook.chmod(0o755)
        return hook

    def _reported(self, program) -> set[tuple[str, str]]:
        return {
            (w.repo, w.message.split(":")[0].rsplit("/", 1)[1])
            for w in _shim_findings(program)
            if w.severity == "error" and "shebang" in w.message
        }

    @pytest.mark.parametrize(
        "repo,name", [("app", "post-commit"), ("app", "pre-commit"), ("specs", "post-commit")]
    )
    def test_init_fails_names_the_hook_and_leaves_it(self, program, tmp_path, repo, name):
        hook = self._hook(program, repo, name, self.DEAD)
        result = _init(_tree(tmp_path), program)
        assert result.returncode == 1
        assert f"{repo}/.git/hooks/{name}" in result.stderr
        assert "/nonexistent/bash" in result.stderr
        assert "Done." not in result.stdout
        assert hook.read_text() == self.DEAD
        assert self._reported(program) == {(repo, name)}

    def test_installed_hook_whose_shebang_was_changed(self, program, tmp_path):
        tree = _tree(tmp_path)
        assert _init(tree, program).returncode == 0
        hook = program.parent / "app" / ".git" / "hooks" / "post-commit"
        body = hook.read_text().split("\n", 1)[1]
        hook.write_text("#!/nonexistent/bash\n" + body)
        assert self._reported(program) == {("app", "post-commit")}
        assert _init(tree, program).returncode == 1

    @pytest.mark.parametrize(
        "first",
        ["#!/usr/bin/env no-such-shell", "#!/usr/bin/env -S no-such-shell -e", "#!/bin/sh\r"],
    )
    def test_other_dead_forms(self, program, first):
        self._hook(program, "app", "post-commit", first + "\necho mine\n")
        assert self._reported(program) == {("app", "post-commit")}

    @pytest.mark.parametrize(
        "text",
        ["#!/usr/bin/env bash\n", "#! /bin/sh -e\n", "#!/usr/bin/env -S bash -e\n", "true\n"],
    )
    def test_hooks_that_start_are_accepted(self, program, tmp_path, text):
        self._hook(program, "app", "post-commit", text)
        assert _init(_tree(tmp_path), program).returncode == 0
        assert self._reported(program) == set()


class TestMapTasksWithoutPlatformYaml:
    def _dispatch(self, program, tmp_path):
        change = program.parent / "specs" / "openspec" / "changes" / "c1"
        return _run(_tree(tmp_path), program, "otaman_plugin.map_tasks", str(change))

    @pytest.mark.parametrize("with_ownership", [True, False])
    def test_missing_file_is_refused_by_name(self, program, tmp_path, with_ownership):
        (program / ".agents").mkdir()
        if with_ownership:
            (program / ".agents" / "ownership.json").write_text(
                '{"repos": [{"name": "app", "owner": "app-agent"}]}'
            )
        (program / "platform.yaml").unlink()
        result = self._dispatch(program, tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "platform.yaml not found" in result.stderr
        assert not list(program.glob(".agents/bus/active/*.md"))

    @pytest.mark.parametrize("content", ["", "a: [unclosed\n"])
    def test_unusable_file_is_refused(self, program, tmp_path, content):
        (program / "platform.yaml").write_text(content)
        result = self._dispatch(program, tmp_path)
        assert result.returncode == 3, result.stdout + result.stderr
        assert "platform.yaml" in result.stderr
