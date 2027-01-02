"""spec-lifecycle-enforcement 5.1: a waived merge or archive is recorded in the
real program, not in the temporary copy the local hook gates.

Real ``git merge``, real installed hooks and the real ``otaman spec gate``.
"""

from __future__ import annotations

import json
import os

import pytest
import test_spec_lifecycle_hooks as hooks

pytestmark = pytest.mark.skipif(os.name == "nt", reason="drives POSIX git hooks")
make = hooks.make


def waivers(program) -> list[dict]:
    log = program.meta / ".agents" / "audit" / "gate-waivers.jsonl"
    if not log.is_file():
        return []
    return [json.loads(line) for line in log.read_text().splitlines()]


@pytest.mark.parametrize("mode", ["warn", "self-waive"])
def test_a_waived_merge_and_archive_are_recorded_in_the_program(make, mode):
    program = make(mode)
    program.env["OTAMAN_AGENT"] = "spec-agent"
    program.install()
    program.change("sneaky", hooks.UNAPPROVED)
    merged = program.merge("sneaky")
    assert merged.returncode == 0, merged.stderr
    [entry] = waivers(program)
    assert (entry["change"], entry["action"], entry["actor"]) == ("sneaky", "merge", "spec-agent")
    assert program.archive("sneaky").returncode == 0
    assert [w["action"] for w in waivers(program)] == ["merge", "archive"]


def test_an_approved_merge_records_nothing(make):
    program = make("self-waive")
    program.install()
    program.change("good", hooks.SPEC_APPROVED)
    assert program.merge("good").returncode == 0
    assert waivers(program) == []


def test_an_older_cli_ignores_the_variable(make):
    """A cli from before it records nothing and must not be disturbed."""
    program = make("self-waive")
    # Stands in for the older cli: the same command with the variable unread.
    text = program.otaman.read_text().replace(
        "import sys; ", 'import os, sys; os.environ.pop("OTAMAN_GATE_AUDIT_ROOT", None); '
    )
    program.otaman.write_text(text)
    program.install()
    program.change("sneaky", hooks.UNAPPROVED)
    merged = program.merge("sneaky")
    assert merged.returncode == 0, merged.stderr
    assert "waived by enforcement=self-waive" in merged.stderr
    assert "NOT CHECKED" not in merged.stderr
    assert waivers(program) == []
