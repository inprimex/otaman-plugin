"""no-silent-success 2.1 rerun: a git hook whose interpreter is missing.

Git cannot start such a hook, yet ``init`` added to it and reported success, and
``doctor`` said nothing.
"""

from __future__ import annotations

import os
from pathlib import Path

import pytest
import test_nss_gate_repair as nss
from test_nss_gate_repair import _init, _shim_findings, _tree

program = nss.program  # the same throwaway program fixture

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives POSIX git hooks")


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

    @pytest.mark.parametrize("name", nss.GATE_HOOKS)
    def test_lifecycle_gate_installer_refuses_it(self, program, tmp_path, name):
        hook = self._hook(program, "specs", name, self.DEAD)
        result = _init(_tree(tmp_path), program)
        assert result.returncode == 1
        assert f"specs/.git/hooks/{name}" in result.stderr
        assert "Done." not in result.stdout
        assert "spec-lifecycle-hook" not in hook.read_text()
        # The other gate hooks are still installed.
        for other in set(nss.GATE_HOOKS) - {name}:
            assert "spec-lifecycle-hook" in (hook.parent / other).read_text()
        assert ("specs", name) in self._reported(program)

    def test_missing_resolver_text_claims_no_installation(self, program, tmp_path):
        tree = _tree(tmp_path)
        (tree / "scripts" / "_resolve.sh").unlink()
        result = _init(tree, program)
        assert result.returncode == 1
        assert "would run and do nothing" in result.stdout + result.stderr
        assert "is installed" not in result.stdout + result.stderr
