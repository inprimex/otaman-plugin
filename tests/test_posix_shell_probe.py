"""The bash probe must reject a `bash` that exists but cannot run a script.

This is the defect the probe exists for: on the Windows runner `bash` IS on
PATH — it is `C:\\Windows\\System32\\bash.exe`, the WSL launcher — and with no
WSL distribution installed it emits a UTF-16LE notice and exits non-zero. A
presence check (`shutil.which("bash") is not None`) says "capable", the hook
never runs, and the test reads the notice as the hook's output.

Each stub below reproduces one way a candidate can be present and useless.
"""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import posix_shell
import pytest
from posix_shell import _runs_a_script

pytestmark = pytest.mark.skipif(
    sys.platform == "win32",
    reason="stubs are POSIX shell scripts; the probe itself is tested on Linux/macOS",
)


def _stub(tmp_path: Path, body: str, name: str = "bash") -> str:
    p = tmp_path / name
    p.write_text(f"#!/bin/sh\n{body}\n", encoding="utf-8")
    p.chmod(p.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)
    return str(p)


def test_rejects_the_wsl_stub_shape(tmp_path):
    """Exits 1 and writes UTF-16LE to stdout, like `bash.exe` with no distro."""
    body = "printf 'W\\000i\\000n\\000d\\000o\\000w\\000s\\000'\nexit 1"
    assert _runs_a_script(_stub(tmp_path, body)) is False


def test_rejects_a_candidate_that_exits_zero_but_runs_nothing(tmp_path):
    """The returncode alone is not enough.

    A stub can print its own notice and still exit 0 — some launchers do. If
    the probe only checked the exit status this would pass as capable, so the
    `stdout == b"ok"` half is load-bearing, not belt-and-braces.
    """
    assert _runs_a_script(_stub(tmp_path, "echo 'no distribution installed'")) is False


def test_rejects_a_candidate_that_ignores_dash_c(tmp_path):
    """Silent success is still not evidence it ran OUR script."""
    assert _runs_a_script(_stub(tmp_path, "exit 0")) is False


def test_accepts_a_real_shell(tmp_path):
    """The positive control — without it the three rejections above would also
    pass against a probe that rejects everything."""
    assert _runs_a_script("/bin/sh") is True


def test_a_missing_path_is_false_not_an_exception(tmp_path):
    assert _runs_a_script(str(tmp_path / "nope")) is False


def test_a_non_executable_file_is_false_not_an_exception(tmp_path):
    p = tmp_path / "bash"
    p.write_text("#!/bin/sh\nprintf ok\n", encoding="utf-8")
    p.chmod(stat.S_IREAD)
    assert _runs_a_script(str(p)) is False


def test_resolved_bash_actually_works_on_this_platform():
    """Whatever `BASH` resolved to here must satisfy the property it claims."""
    from posix_shell import BASH

    assert BASH is not None, "no POSIX bash on a platform that should have one"
    assert os.access(BASH, os.X_OK)
    assert _runs_a_script(BASH) is True


class TestResolveConsultsTheProbe:
    """`_runs_a_script` being correct is worth nothing if `_resolve` stops
    calling it.

    A sabotage pass caught this: reverting `_resolve` to the original bare
    `shutil.which("bash")` left every test above green, because they all
    exercise the probe directly. The defect was never in the probe — it was in
    the resolution path reaching PATH without one.
    """

    def test_a_path_bash_that_cannot_run_a_script_resolves_to_none(self, tmp_path, monkeypatch):
        bad = tmp_path / "bin"
        bad.mkdir()
        _stub(bad, "printf 'W\\000i\\000n\\000'\nexit 1")
        monkeypatch.setattr(posix_shell, "_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(bad))
        assert posix_shell._resolve() is None

    def test_a_path_bash_that_works_is_accepted(self, tmp_path, monkeypatch):
        good = tmp_path / "bin"
        good.mkdir()
        _stub(good, "printf ok")
        monkeypatch.setattr(posix_shell, "_CANDIDATES", ())
        monkeypatch.setenv("PATH", str(good))
        assert posix_shell._resolve() == str(good / "bash")

    def test_a_known_good_candidate_short_circuits_before_path(self, tmp_path, monkeypatch):
        """The candidate list is trusted without probing — that is deliberate
        (one subprocess per test module otherwise), so pin it."""
        candidate = _stub(tmp_path, "exit 1", name="trusted-bash")
        monkeypatch.setattr(posix_shell, "_CANDIDATES", (candidate,))
        monkeypatch.setenv("PATH", "")
        assert posix_shell._resolve() == candidate
