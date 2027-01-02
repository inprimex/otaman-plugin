"""outcome-id-key-and-enforcement 3.3: one table, the same answer everywhere.

Core, the real ``otaman spec gate``, task dispatch and the generated CI check's
own script. The CI job has no register, so its answer is core's without one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys

import pytest
import yaml
from test_outcome_link_gates import PLATFORM, generated_check, run_check

from otaman_plugin import map_tasks

lifecycle = pytest.importorskip("otaman_core.spec_lifecycle")
pytest.importorskip("otaman_core.outcome_link")
pytest.importorskip(
    "otaman_cli.outcome_link_gate", reason="this otaman-cli does not check the outcome link yet"
)

REGISTER = """outcomes:
  - {id: JTBD-1-ready, status: Approved, chosen-solution: SOL-1}
  - {id: JTBD-2-drafting, status: Drafting}
  - {id: JTBD-3-unchosen, status: Approved}
"""
DELIVERED = "outcomes:\n  - {id: JTBD-4-done, status: Done}\n"

#: name -> (lines of .openspec.yaml beside the approval, refused, noted)
CASES = {
    "missing": ("", True, False),
    "prose only": ("outcome: users can log in\n", True, False),
    "id in the older key": ("outcome: JTBD-1-ready\n", False, False),
    "ready": ("outcome-id: JTBD-1-ready\n", False, False),
    "delivered": ("outcome-id: JTBD-4-done\n", False, False),
    "unknown": ("outcome-id: JTBD-9\n", True, False),
    "drafting": ("outcome-id: JTBD-2-drafting\n", False, True),
    "no solution": ("outcome-id: JTBD-3-unchosen\n", False, True),
    "two ids": ("outcome-id: JTBD-1-ready\noutcome: JTBD-4-done\n", False, True),
    "research": ("research: true\n", False, False),
}


@pytest.fixture
def program(tmp_path, monkeypatch):
    monkeypatch.delenv("OTAMAN_STRATEGY_DIR", raising=False)
    meta, change = tmp_path / "meta", tmp_path / "specs" / "openspec" / "changes" / "c1"
    for d in (meta, change, tmp_path / "strategy"):
        d.mkdir(parents=True)
    platform = {**PLATFORM, "specs": {"path": "../specs", "framework": "openspec"}}
    (meta / "platform.yaml").write_text(yaml.safe_dump(platform))
    (tmp_path / "strategy" / "outcomes.yaml").write_text(REGISTER)
    (tmp_path / "strategy" / "outcomes-delivered.yaml").write_text(DELIVERED)
    return meta, change, platform


def about_outcome(lines):
    return any("outcome" in str(line) for line in lines)


def spec_gate(meta, at):
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTAMAN_", "MAESTRO_"))}
    env.update(OTAMAN_ROOT=str(meta), HOME=str(meta.parent), PYTHONPATH=os.pathsep.join(sys.path))
    result = subprocess.run(
        [sys.executable, "-m", "otaman_cli.main", "spec", "gate", "c1", "--at", at, "--json"],
        cwd=meta.parent / "specs",
        env=env,
        capture_output=True,
        text=True,
    )
    assert "{" in result.stdout, result.stdout + result.stderr
    verdict = json.loads(result.stdout[result.stdout.index("{") :])
    return about_outcome(verdict["violations"]), about_outcome(verdict["notices"])


@pytest.mark.parametrize("case", CASES)
def test_core_spec_gate_dispatch_and_ci_agree(program, case, tmp_path):
    meta, change, platform = program
    lines, refused, noted = CASES[case]
    text = f"stage: spec-approved\napproved_by: h\n{lines}"
    (change / ".openspec.yaml").write_text(text)
    data = yaml.safe_load(text)

    core = lifecycle.check_outcome_link(data, program_root=meta)
    assert (core.refuses, bool(core.notices)) == (refused, noted)
    for at in ("merge", "dispatch", "archive"):
        assert spec_gate(meta, at) == (refused, noted), at

    allowed, said = map_tasks.check_dispatch_allowed(
        change / "tasks.md", platform, program_root=meta
    )
    assert (not allowed, about_outcome(x for x in said if "NOTE" in x)) == (refused, noted)

    # CI: a missing id is refused; whether an id exists is not checked.
    without = lifecycle.check_outcome_link(data, jtbd_enabled=True)
    ci = tmp_path / "ci"
    ci.mkdir()
    result = run_check(ci, generated_check(ci, {"strategy_repo": "strategy"}), lines)
    assert result.returncode == (1 if without.refuses else 0), result.stderr
    assert ("::warning" in result.stdout) == bool(without.notices), result.stdout
    assert without.refuses == (case in ("missing", "prose only"))
