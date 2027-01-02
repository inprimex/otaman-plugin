"""critique-depth-by-mistake-level 3.1: every remark is recorded with the result."""

from __future__ import annotations

import json

import pytest
from test_critic_sessions import messages, reply, root, run, spawned  # noqa: F401

from otaman_plugin import spec_critique_dispatch as scd

pytest.importorskip("otaman_core.critic_session")

RAW = """Beside the rubric: rule 2 and rule 4 contradict each other.
```yaml
verdict: has-comments
constitution_version: "9.9.9"
# a remark in a comment
findings:
  - item: 1
    result: pass
    note: fine
    also: "an extra field"
remarks:
  - |
    verdict: fail
    - item: 9
```
"""


def results(root):  # noqa: F811
    return [m for m in messages(root, "*critique-result*.md") if "x-cc" not in m]


def test_a_sessions_whole_reply_is_on_the_result(root, spawned):  # noqa: F811
    _, code, _ = run(
        root, spawned, {a: reply(findings=RAW) for a in ("repo-a-agent", "repo-b-agent")}
    )
    assert code == 0
    for text in results(root):
        for remark in ("Beside the rubric", "a remark in a comment", "an extra field"):
            assert remark in text
        assert scd.NOT_LOOKED_FOR in text
        # Quoted lines are nobody's verdict or finding.
        body = [line for line in text.splitlines() if not line.startswith(">")]
        assert "verdict: fail" not in body and "  - item: 9" not in body
        assert "verdict: pass" in body  # derived from the findings


def test_a_running_agents_remarks_are_recorded(root, tmp_path):  # noqa: F811
    from test_critic_sessions import GATES, propose

    (root / "verification-gates.yaml").write_text(GATES)

    report = scd.dispatch_critique(root, propose(root))
    findings = tmp_path / "findings.json"
    findings.write_text(
        json.dumps(
            {
                "constitution_version": "1.2.0",
                "findings": [{"item": 1, "result": "pass", "note": "n"}],
                "remarks": ["the scope contradicts itself"],
            }
        )
    )
    code = scd.main(["result", str(root), report.requests[0], "--findings", str(findings)])
    assert code == 0
    [text] = results(root)
    assert "the scope contradicts itself" in text and scd.NOT_LOOKED_FOR in text
