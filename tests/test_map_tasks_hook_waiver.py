"""spec-lifecycle-enforcement 5.1: a waived dispatch from the commit hook is
marked and recorded.

`otaman assign` stamped `x-gate-waived` and wrote the audit line; the commit
hook, which calls the dispatcher directly, sent the same assignment with
neither. These tests run the real init and a real `git commit`.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from otaman_plugin import map_tasks

otaman_cli = pytest.importorskip("otaman_cli")

REPO = Path(__file__).parent.parent


def _env(home: Path, **extra: str) -> dict[str, str]:
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("OTAMAN_ROOT", "MAESTRO_ROOT", "OTAMAN_AGENT", "OTAMAN_GATE_WAIVED")
    }
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        GIT_CONFIG_GLOBAL=str(home / "gitconfig"),
        # init imports otaman-cli, which the suite takes from the sibling checkout
        PYTHONPATH=os.pathsep.join(
            [
                str(REPO / "src"),
                str(Path(otaman_cli.__file__).parents[1]),
                env.get("PYTHONPATH", ""),
            ]
        ),
        PATH=os.pathsep.join([str(Path(sys.executable).parent), env["PATH"]]),
    )
    env.update(extra)
    return env


def _run(cmd: list[str], cwd: Path, env: dict[str, str]) -> subprocess.CompletedProcess:
    return subprocess.run(
        cmd,
        cwd=cwd,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        stdin=subprocess.DEVNULL,
        timeout=120,
    )


class _Program:
    """A throwaway program with the git hooks that init installs."""

    def __init__(self, home: Path, mode: str):
        self.home = home
        self.meta = home / "p" / "meta"
        self.specs = home / "p" / "specs"
        self.change = self.specs / "openspec" / "changes" / "c1"
        for d in (self.meta, self.specs, home / "p" / "app"):
            d.mkdir(parents=True)
        (home / "gitconfig").write_text(
            "[user]\n\tname = t\n\temail = t@example.invalid\n", encoding="utf-8"
        )
        self.git("init", "-q", "-b", "main")
        _run(["git", "init", "-q"], home / "p" / "app", _env(home))
        (self.meta / "platform.yaml").write_text(
            'project: throwaway\nversion: "1.0"\nrepos:\n'
            "  - {name: app, path: ../app, owner: app-agent, tech: python}\n"
            "  - {name: specs, path: ../specs, owner: spec-agent, tech: docs}\n"
            "specs: {path: ../specs, owner: spec-agent, framework: openspec}\n"
            f"spec_policy: {{enforcement: {mode}}}\n",
            encoding="utf-8",
        )
        init = _run(
            [sys.executable, "-m", "otaman_plugin.generate_agent_config", "platform.yaml"],
            self.meta,
            _env(home),
        )
        assert init.returncode == 0, init.stdout + init.stderr
        self.git("add", "-A")
        self.git("commit", "-qm", "base", "--no-verify")
        self.git("switch", "-qc", "agent/spec-agent/c1")

    def git(self, *args: str) -> subprocess.CompletedProcess:
        r = _run(["git", *args], self.specs, _env(self.home))
        assert r.returncode == 0, r.stdout + r.stderr
        return r

    def commit_change(self, stage: str) -> str:
        (self.change / "specs" / "x").mkdir(parents=True)
        (self.change / "specs" / "x" / "spec.md").write_text("d\n", encoding="utf-8")
        (self.change / ".openspec.yaml").write_text(
            f"stage: {stage}\nscr_approved_by: h\napproved_by: h\n", encoding="utf-8"
        )
        (self.change / "tasks.md").write_text(
            "## 1. Work\n\n- [ ] 1.1 @app do the thing\n", encoding="utf-8"
        )
        self.git("add", "-A")
        r = self.git("commit", "-qm", "c1")
        return r.stdout + r.stderr

    def assignment(self) -> str:
        found = [
            text
            for p in (self.meta / ".agents" / "bus" / "active").glob("*.md")
            if "type: task-assignment" in (text := p.read_text(encoding="utf-8"))
        ]
        assert len(found) == 1, found
        return found[0]

    def waivers(self) -> list[dict]:
        log = self.meta / ".agents" / "audit" / "gate-waivers.jsonl"
        if not log.is_file():
            return []
        return [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines()]


@pytest.mark.skipif(sys.platform == "win32", reason="runs the POSIX commit hook")
class TestCommitHook:
    @pytest.mark.parametrize("mode", ["self-waive", "warn"])
    def test_waived_dispatch_is_marked_and_recorded(self, tmp_path, mode):
        program = _Program(tmp_path, mode)
        out = program.commit_change("authored")
        assert "x-gate-waived: not-spec-approved" in program.assignment().split("---")[1], out
        (entry,) = program.waivers()
        assert entry["change"] == "c1"
        assert entry["action"] == "dispatch"
        assert entry["actor"] == "spec-agent"
        assert "not spec-approved" in entry["violation"]
        assert entry["at"]

    def test_approved_change_is_not_marked(self, tmp_path):
        program = _Program(tmp_path, "self-waive")
        out = program.commit_change("spec-approved")
        assert "x-gate-waived" not in program.assignment(), out
        assert program.waivers() == []

    def test_a_second_commit_records_nothing_new(self, tmp_path):
        program = _Program(tmp_path, "self-waive")
        program.commit_change("authored")
        with (program.change / "tasks.md").open("a", encoding="utf-8") as f:
            f.write("\nA note.\n")
        program.git("add", "-A")
        program.git("commit", "-qm", "note")
        program.assignment()
        assert len(program.waivers()) == 1


def _layout(tmp_path: Path) -> Path:
    (tmp_path / ".agents" / "bus" / "active").mkdir(parents=True)
    (tmp_path / "platform.yaml").write_text(
        "project: p\nrepos:\n  - {name: app, path: ../app, owner: app-agent}\n"
        "spec_policy: {enforcement: self-waive}\n",
        encoding="utf-8",
    )
    change = tmp_path / "openspec" / "changes" / "c1"
    change.mkdir(parents=True)
    (change / ".openspec.yaml").write_text("stage: authored\n", encoding="utf-8")
    (change / "tasks.md").write_text("- [ ] 1.1 @app do the thing\n", encoding="utf-8")
    return change / "tasks.md"


def _main(monkeypatch, tmp_path: Path, tasks_md: Path) -> None:
    monkeypatch.setattr(map_tasks, "find_project_root", lambda _path: tmp_path)
    monkeypatch.setattr(sys, "argv", ["map-tasks", str(tasks_md)])
    assert map_tasks.main() == 0


class TestDispatcher:
    def test_caller_that_recorded_the_waiver_is_not_recorded_again(self, tmp_path, monkeypatch):
        """`otaman assign` records before it calls in."""
        tasks_md = _layout(tmp_path)
        monkeypatch.setenv("OTAMAN_GATE_WAIVED", "not-spec-approved")
        _main(monkeypatch, tmp_path, tasks_md)
        assert not (tmp_path / ".agents" / "audit").exists()

    def test_record_without_cli_matches_cli(self, tmp_path, monkeypatch):
        """The hook's interpreter may not have otaman-cli."""
        tasks_md = _layout(tmp_path)
        log = tmp_path / ".agents" / "audit" / "gate-waivers.jsonl"
        map_tasks._record_waivers(tmp_path, tasks_md, "c1", ["v (x)"])
        monkeypatch.setitem(sys.modules, "otaman_cli.gate_audit", None)
        map_tasks._record_waivers(tmp_path, tasks_md, "c1", ["v (x)"])
        first, second = (json.loads(s) for s in log.read_text(encoding="utf-8").splitlines())
        assert {**first, "at": ""} == {**second, "at": ""}

    def test_unwritable_audit_trail_is_reported(self, tmp_path, monkeypatch, capsys):
        tasks_md = _layout(tmp_path)
        monkeypatch.delenv("OTAMAN_GATE_WAIVED", raising=False)
        (tmp_path / ".agents" / "audit").write_text("a file, not a folder", encoding="utf-8")
        _main(monkeypatch, tmp_path, tasks_md)
        assert "NOT recorded" in capsys.readouterr().err
