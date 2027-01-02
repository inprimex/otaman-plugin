"""spec-lifecycle-enforcement: an archived change is not dispatched.

The commit that archives a change adds ``changes/archive/<date>-<name>/tasks.md``,
and the commit hook dispatched it as a new change. Real ``git commit`` through
the installed hooks, with the moves ``openspec archive`` makes.
"""

from __future__ import annotations

import os
import sys
from pathlib import Path

import pytest
import test_map_tasks_hook_waiver as hook

from otaman_plugin import map_tasks

posix_hook = pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX commit hook")


@pytest.fixture(autouse=True)
def _own_otaman(tmp_path, monkeypatch):
    """The lifecycle hook runs ``otaman spec gate`` on the archive commit. CI has
    no ``otaman`` on PATH, and a server's installed one is not what we test."""
    if sys.platform == "win32":
        return  # the commit-hook tests do not run there
    import otaman_core

    sources = [hook.REPO / "src"]
    sources += [Path(m.__file__).parents[1] for m in (hook.otaman_cli, otaman_core)]
    shim = tmp_path / "otaman"
    shim.write_text(
        f'#!/bin/sh\nPYTHONPATH="{os.pathsep.join(map(str, sources))}" '
        f'exec "{sys.executable}" -c '
        "'import sys; from otaman_cli.main import main; sys.exit(main())' \"$@\"\n",
        encoding="utf-8",
    )
    shim.chmod(0o755)
    monkeypatch.setenv("OTAMAN_BIN", str(shim))


def assignments(program) -> list[str]:
    return [
        text
        for p in sorted((program.meta / ".agents" / "bus" / "active").glob("*.md"))
        if "type: task-assignment" in (text := p.read_text(encoding="utf-8"))
    ]


def archive(program, name: str) -> None:
    """``openspec archive``: the folder moves and the main spec is written."""
    changes = program.specs / "openspec" / "changes"
    (changes / "archive").mkdir(exist_ok=True)
    (changes / name).rename(changes / "archive" / f"2027-01-02-{name}")
    spec = program.specs / "openspec" / "specs" / "x" / "spec.md"
    spec.parent.mkdir(parents=True, exist_ok=True)
    spec.write_text("d\n", encoding="utf-8")


def commit(program, message: str) -> str:
    program.git("add", "-A")
    r = program.git("commit", "-qm", message)
    return r.stdout + r.stderr


@posix_hook
@pytest.mark.parametrize(
    "mode,stage", [("self-waive", "authored"), ("warn", "authored"), ("block", "spec-approved")]
)
def test_the_archive_commit_dispatches_nothing(tmp_path, mode, stage):
    program = hook._Program(tmp_path, mode)
    program.commit_change(stage)
    sent, recorded = assignments(program), program.waivers()
    assert len(sent) == 1
    archive(program, "c1")
    out = commit(program, "archive c1")
    assert assignments(program) == sent, out
    assert [w for w in program.waivers() if w["action"] == "dispatch"] == [
        w for w in recorded if w["action"] == "dispatch"
    ]
    assert "NOT dispatched" not in out


@posix_hook
def test_a_change_edited_by_the_same_commit_is_still_dispatched(tmp_path):
    program = hook._Program(tmp_path, "self-waive")
    program.commit_change("spec-approved")
    other = program.specs / "openspec" / "changes" / "c2"
    other.mkdir(parents=True)
    (other / ".openspec.yaml").write_text(
        "stage: spec-approved\napproved_by: h\n", encoding="utf-8"
    )
    (other / "tasks.md").write_text("## 1. Work\n\n- [ ] 1.1 @app first\n", encoding="utf-8")
    commit(program, "c2")
    before = assignments(program)
    archive(program, "c1")
    with (other / "tasks.md").open("a", encoding="utf-8") as f:
        f.write("- [ ] 1.2 @app second\n")
    out = commit(program, "archive c1, extend c2")
    [new] = [a for a in assignments(program) if a not in before]
    assert "second" in new and "c2" in new and "do the thing" not in new, out


def test_the_dispatcher_refuses_an_archived_path_however_it_is_called(
    tmp_path, monkeypatch, capsys
):
    """``otaman assign`` and ``notify-change`` call the same entry point."""
    tasks_md = hook._layout(tmp_path)
    changes = tasks_md.parent.parent
    (changes / "archive").mkdir()
    tasks_md.parent.rename(changes / "archive" / "2027-01-02-c1")
    monkeypatch.setattr(map_tasks, "find_project_root", lambda _path: tmp_path)
    for target in ("tasks.md", "."):
        monkeypatch.setattr(
            sys, "argv", ["map-tasks", str(changes / "archive" / "2027-01-02-c1" / target)]
        )
        assert map_tasks.main() == 0
    assert list((tmp_path / ".agents" / "bus" / "active").glob("*.md")) == []
    assert not (tmp_path / ".agents" / "audit").exists()
    assert "archived" in capsys.readouterr().err
