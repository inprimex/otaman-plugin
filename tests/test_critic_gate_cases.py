"""critic-gate-unstated-cases 1.1 and 1.2: the two messages to ``human``."""

from __future__ import annotations

import pytest
from test_critic_sessions import (  # noqa: F401
    GATES,
    endpoint,
    messages,
    propose,
    reply,
    root,
    run,
    spawned,
    turn_on,
)

from otaman_plugin import spec_critique_dispatch as scd

pytest.importorskip("otaman_core.critic_session")


def about(root, kind):  # noqa: F811
    return [m for m in messages(root, f"*{kind}*.md") if "to: human" in m]


@pytest.mark.parametrize(
    "session,named",
    [
        ("auto-start: true, max-passes: 3", "got 3"),
        ("auto-start: true, model: gpt-5", "'gpt-5'"),
        ("auto-start: true, max-sesions: 2", "max-sesions"),
        ("auto-start: 'true'", "'true'"),
        ("auto-start: false, max-sessions: -1", "got -1"),
    ],
)
def test_a_wrong_value_is_told_once_per_proposal(root, spawned, session, named):  # noqa: F811
    endpoint()
    turn_on(root, session)
    stem = propose(root)
    scd.dispatch_critique(root, stem)
    scd.dispatch_critique(root, stem, next_pass=True)
    assert spawned == []
    [note] = about(root, "critic-session-setting")
    assert named in note and f"proposal: {stem}\n" in note


@pytest.mark.parametrize(
    "text",
    [
        GATES,  # no session block
        f"{GATES}    session: {{auto-start: false}}\n",
        None,  # no file
    ],
)
def test_a_choice_is_not_told(root, spawned, text):  # noqa: F811
    if text:
        (root / "verification-gates.yaml").write_text(text)
    scd.dispatch_critique(root, propose(root))
    assert about(root, "critic-session") == []


def test_a_record_not_completed_is_told_once_and_the_result_delivered(root, spawned):  # noqa: F811
    broken = reply(record_error="disk is full")
    stem, code, _ = run(root, spawned, {"repo-a-agent": broken, "repo-b-agent": broken})
    assert code == 0
    assert len([m for m in messages(root, "*critique-result*.md") if "x-cc" not in m]) == 2
    [note] = about(root, "critic-session-record")
    assert f"proposal: {stem}\n" in note and "critic-cost.jsonl" in note
    assert "repo-a-agent: disk is full" in note and "repo-b-agent: disk is full" in note
