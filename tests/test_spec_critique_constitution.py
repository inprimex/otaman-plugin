"""spec-proposal-constitutional-gate: what the critic rubric says.

Roman, 2027-01-02: the proposer is not asked for a change id, an outcome or an
artifact list, so their absence is a comment. A wrong value can still fail.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from otaman_plugin import critic_session_client as client

TEXT = (
    Path(__file__).resolve().parent.parent / "skills/spec-critique-constitution/SKILL.md"
).read_text(encoding="utf-8")


def row(item: int) -> str:
    [found] = re.findall(rf"^\| {item} \|.*$", TEXT, re.MULTILINE)
    return found


@pytest.mark.parametrize("item", [1, 2, 4, 6])
def test_an_absence_the_proposer_was_not_asked_for_is_a_comment(item):
    assert "`comment`, not a `fail`" in row(item)
    assert "can `fail`" in row(item)


def test_evidence_about_something_else_can_still_fail():
    assert "evidence that is about something other than the stated problem" in row(2)


def test_the_version_is_the_same_everywhere_in_the_rubric():
    version = client.constitution()[1]
    assert version == "1.2.0"
    assert f"# Spec-Critique Constitution v{version}" in TEXT
    assert f'constitution_version: "{version}"' in TEXT
