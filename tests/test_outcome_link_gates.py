"""outcome-id-key-and-enforcement 3.2: dispatch, the generated check, the hooks."""

from __future__ import annotations

import importlib.util
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml

from otaman_plugin import generate_agent_config as gen
from otaman_plugin import map_tasks

outcome_link = pytest.importorskip("otaman_core.outcome_link")

REPO = Path(__file__).parent.parent
PLATFORM = {
    "project": "t",
    "version": "1.0",
    "program": {"registries": {"strategy_repo": "strategy"}},
    "repos": [{"name": "strategy", "path": "../strategy", "owner": "cpo-agent"}],
    "spec_policy": {"enforcement": "block"},
}
OUTCOMES = """outcomes:
  - {id: JTBD-1-ready, status: Approved, chosen-solution: SOL-1}
  - {id: JTBD-2-early, status: Drafting}
"""


@pytest.fixture(autouse=True)
def _no_moved_register(monkeypatch):
    monkeypatch.delenv("OTAMAN_STRATEGY_DIR", raising=False)


@pytest.fixture
def program(tmp_path):
    meta, change = tmp_path / "meta", tmp_path / "specs" / "openspec" / "changes" / "c1"
    for d in (meta, change, tmp_path / "strategy"):
        d.mkdir(parents=True)
    (meta / "platform.yaml").write_text(yaml.safe_dump(PLATFORM))
    (tmp_path / "strategy" / "outcomes.yaml").write_text(OUTCOMES)
    return meta, change


def dispatch(program, outcome, platform=PLATFORM):
    meta, change = program
    (change / ".openspec.yaml").write_text(
        f"stage: spec-approved\napproved_by: h\n{outcome and f'outcome-id: {outcome}'}\n"
    )
    return map_tasks.check_dispatch_allowed(change / "tasks.md", platform, program_root=meta)


@pytest.mark.parametrize("outcome,why", [("", "missing outcome-id"), ("JTBD-9", "'JTBD-9' is not")])
def test_dispatch_refuses_a_missing_or_unknown_id(program, outcome, why):
    allowed, lines = dispatch(program, outcome)
    assert not allowed
    assert why in "\n".join(lines)


def test_dispatch_reports_an_outcome_not_ready_and_goes_on(program):
    allowed, lines = dispatch(program, "JTBD-2-early")
    assert allowed
    [note] = lines
    assert "NOTE" in note and "Drafting" in note


def test_dispatch_says_nothing_about_a_ready_outcome(program):
    assert dispatch(program, "JTBD-1-ready") == (True, [])


def test_a_program_without_a_register_is_not_asked(program):
    plain = {k: v for k, v in PLATFORM.items() if k != "program"}
    (program[0] / "platform.yaml").write_text(yaml.safe_dump(plain))
    assert dispatch(program, "", plain) == (True, [])


def generated_check(tmp_path, registries):
    config = {
        "specs": {"path": "specs"},
        "repos": [
            {"name": "otaman-core", "path": "core", "remote": "git@github.com:o/otaman-core.git"},
            {"name": "specs", "path": "specs"},
        ],
        "spec_policy": {"enforcement": "block"},
        "program": {"registries": registries},
    }
    (tmp_path / "specs").mkdir(exist_ok=True)
    gen.install_spec_lifecycle_ci_gate(tmp_path, config)
    path = tmp_path / "specs" / ".github" / "workflows" / "otaman-spec-lifecycle-gate.yml"
    steps = yaml.safe_load(path.read_text())["jobs"]["spec-lifecycle-gate"]["steps"]
    return steps[-1]


def run_check(tmp_path, step, outcome):
    """The workflow's own last step, on one change."""
    change = tmp_path / "specs" / "openspec" / "changes" / "c1"
    change.mkdir(parents=True, exist_ok=True)
    (change / ".openspec.yaml").write_text(f"stage: spec-approved\napproved_by: h\n{outcome}")
    code = step["run"].split("<<'SPEC_GATE_PYEOF'\n")[1].split("SPEC_GATE_PYEOF")[0]
    env = {**os.environ, **step["env"], "TOUCHED": "c1"}
    env["PYTHONPATH"] = os.pathsep.join(sys.path)
    return subprocess.run(
        [sys.executable, "-c", code],
        cwd=tmp_path / "specs",
        env=env,
        capture_output=True,
        text=True,
    )


def test_the_generated_check_refuses_a_missing_id(tmp_path):
    step = generated_check(tmp_path, {"strategy_repo": "strategy"})
    assert step["env"]["JTBD_ENABLED"] == "true"
    refused = run_check(tmp_path, step, "")
    assert refused.returncode == 1, refused.stderr
    assert "missing outcome-id" in refused.stdout
    allowed = run_check(tmp_path, step, "outcome-id: JTBD-9\n")
    assert allowed.returncode == 0, allowed.stderr
    assert "register not checked" in allowed.stdout


def test_the_generated_check_of_a_program_without_a_register_asks_nothing(tmp_path):
    step = generated_check(tmp_path, {})
    assert step["env"]["JTBD_ENABLED"] == "false"
    result = run_check(tmp_path, step, "")
    assert (result.returncode, result.stdout) == (0, ""), result.stderr


def hook_module():
    spec = importlib.util.spec_from_file_location("hook", REPO / "scripts/spec-lifecycle-hook.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_the_hooks_copy_of_the_program_still_finds_the_register(program, tmp_path, monkeypatch):
    hook = hook_module()
    monkeypatch.setattr(hook, "files_in", lambda state, prefix: [])
    copy = tmp_path / "copy"
    copy.mkdir()
    hook.snapshot(copy, program[0], None, "c1", "openspec/changes/c1")
    [register] = outcome_link.register_files(copy / "meta")
    assert register.resolve() == (tmp_path / "strategy" / "outcomes.yaml").resolve()


def test_the_hook_shows_what_the_gate_reports(program, monkeypatch, capsys):
    hook = hook_module()
    monkeypatch.setattr(hook, "files_in", lambda state, prefix: [])
    verdict = {"allowed": True, "notices": ["outcome 'JTBD-2-early' is Drafting"]}
    monkeypatch.setattr(
        hook.subprocess,
        "run",
        lambda *a, **k: subprocess.CompletedProcess(a, 0, json.dumps(verdict), ""),
    )
    assert hook.run_gate("otaman", program[0], None, "merge", "c1", "d") is False
    assert "is Drafting" in "".join(capsys.readouterr())
