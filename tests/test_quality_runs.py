"""critique-depth-by-mistake-level 3.3: a rubric version has a recorded run.

No model is called. A new rubric version, or a new default model, fails here
until ``quality-set/run.py`` has been run for it and the result judged.
"""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest

SET = Path(__file__).resolve().parent.parent / "quality-set"

_spec = importlib.util.spec_from_file_location("quality_run", SET / "run.py")
run = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(run)


@pytest.mark.parametrize("kind", run.KINDS)
def test_the_current_rubric_and_default_model_have_a_whole_judged_run(kind):
    skill, model, level, texts = run.KINDS[kind]
    path = run.record_path(kind)
    assert path.is_file(), f"no run recorded for this rubric version: {path.name}"
    record = json.loads(path.read_text(encoding="utf-8"))
    assert (record["rubric"], record["version"], record["model"], record["level"]) == (
        skill,
        run.rubric(skill)[1],
        model,
        level,
    )
    done = sorted(
        (s["text"], s["variant"], s["repeat"])
        for s in record["sessions"]
        if s["outcome"] == "completed"
    )
    assert done == sorted(
        (text, variant, repeat)
        for text in texts
        for variant in ("planted", "clean")
        for repeat in range(1, run.REPEATS + 1)
    )
    judged = record["judgement"]
    assert judged["judged_by"]
    assert set(judged) >= {"found", "false_alarms_planted", "false_alarms_clean", "cost_usd"}


@pytest.mark.parametrize("path", sorted(SET.glob("runs/*.json")), ids=lambda p: p.stem)
def test_every_recorded_run_is_whole_and_judged(path):
    record = json.loads(path.read_text(encoding="utf-8"))
    texts = run.KINDS[record["kind"]][3]
    assert sum(s["outcome"] == "completed" for s in record["sessions"]) == (
        len(texts) * 2 * run.REPEATS
    )
    assert record["judgement"]["judged_by"]


def test_the_proposal_default_model_is_core_s():
    gates = pytest.importorskip("otaman_core.verification_gates")
    default = getattr(gates, "DEFAULT_CRITIC_MODEL", None)
    if default is None:
        pytest.skip("this otaman-core has no critic model setting")
    assert run.KINDS["proposal"][1] == default


def test_every_text_has_a_clean_version():
    for _, _, _, texts in run.KINDS.values():
        for text in texts:
            planted = (SET / "texts" / f"{text}.md").read_text(encoding="utf-8")
            assert (SET / "texts" / f"{text}.clean.md").read_text(encoding="utf-8") != planted
