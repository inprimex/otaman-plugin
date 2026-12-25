"""The MCP transport refuses a subject that is command output.

SECOND TRANSPORT for cli #349. cli-agent shipped three checks in `otaman send`
and left this path explicitly to plugin-agent (20261225T150702): "that
transport does not go through a shell, so the backtick class cannot arise there
— but a caller could still pass a multi-line subject programmatically, and I
have not looked at whether yours would accept it."

It did. Measured against the real helpers before the guard existed:

    slugify("two change-name required\nUsage: otaman complete <change>\n...",
            max_len=40)      -> 'two-change-name-required-usage-otaman-co'

which is spec-agent's garbled stem byte-for-byte (20261225T142906, resent as
142932 because the first copy was garbled the same way). Three things go wrong
at once and none of them reports: the newlines flatten into the stem, the
`## Subject:` line keeps only its first line under `spec_gate._SUBJECT_RE`, and
every later line silently becomes body text.

ONE HOME, as of core a43e3d0. #155 mirrored cli #349's three checks into this
repo, which made the rule exist twice — the two-writers shape I had argued
against while adding a second writer. core now owns `subject_refusal`, cli
deleted its copy (#361), and this suite now drives CORE's predicate through MY
transport. That is the only thing left worth testing here: not whether the rule
is right (core's suite owns that) but whether `otaman_send` CONSULTS it before
writing.
"""

from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from otaman_core.validate_message import SUBJECT_MAX_LEN, subject_refusal

from otaman_plugin.servers.bus_server import otaman_send

#: spec-agent's real incident, verbatim from 20261225T142932.
GARBLED = (
    "two change-name required\nUsage: otaman complete <change-name>\n"
    "  --tasks TASKS  comma-separated task ids\n  --all          every task"
)


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    otaman = tmp_path / "my-otaman"
    (otaman / ".agents" / "bus" / "active").mkdir(parents=True)
    (otaman / "platform.yaml").write_text(
        yaml.dump({"project": "test", "version": "1.0"}), encoding="utf-8"
    )
    repo = tmp_path / "repo-plugin"
    repo.mkdir()
    (repo / ".otaman").write_text(
        "otaman_root: ../my-otaman\nagent: plugin-agent\n", encoding="utf-8"
    )
    return {"otaman": otaman, "repo": repo}


def sent_files(workspace) -> list[Path]:
    return sorted((workspace["otaman"] / ".agents" / "bus" / "active").glob("*.md"))


class TestTheRealIncidentIsRefusedAndNOTHINGIsWritten:
    """Driven through `otaman_send.fn`, not `_subject_refusal` — a guard
    asserted in isolation passes while the caller never consults it, which is
    how four tests in this repo asserted nothing in December."""

    def test_the_garbled_subject_is_refused(self, workspace):
        result = otaman_send.fn(
            cwd=str(workspace["repo"]), to="human", subject=GARBLED, body="real body"
        )
        assert "error" in result, result

    def test_no_message_file_is_created(self, workspace):
        """The whole point is refusing BEFORE anything is written. A refusal
        that still leaves a file is the stem-sanitiser's job, done too late."""
        otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject=GARBLED, body="real body")
        assert sent_files(workspace) == []

    def test_the_error_names_the_reason_not_just_that_it_failed(self, workspace):
        """Asserts the REASON reaches the caller, not core's prose. An earlier
        version also required the word "body" — my own copy's wording — and it
        failed the moment core became the owner, because core names the cause
        instead (bash splices a backticked command into a double-quoted
        --subject). Pinning another repo's sentences is how a consumer's suite
        starts dictating the owner's copy."""
        result = otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject=GARBLED, body="b")
        assert "newline" in result["error"]
        assert len(result["error"]) > 40, "a bare 'invalid subject' is not a reason"

    def test_a_good_subject_still_sends(self, workspace):
        """The control must not cost the common case."""
        result = otaman_send.fn(
            cwd=str(workspace["repo"]),
            to="human",
            subject="pcod 1b.1/1.3 seam: which source owns the mapping?",
            body="real body",
        )
        assert "error" not in result, result
        assert len(sent_files(workspace)) == 1


class TestTheOtherTwoChecks:
    def test_an_over_long_subject_is_refused(self, workspace):
        result = otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject="x" * 401, body="b")
        assert "error" in result
        assert sent_files(workspace) == []

    def test_the_longest_REAL_subject_still_passes(self, workspace):
        """291 is the longest of 10,776 live subjects. A limit at or below it
        starts refusing real messages, which is how a guard becomes the thing
        people route around."""
        result = otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject="x" * 291, body="b")
        assert "error" not in result, result

    def test_a_single_line_usage_banner_is_refused(self, workspace):
        """The shape the newline check misses."""
        result = otaman_send.fn(
            cwd=str(workspace["repo"]),
            to="human",
            subject="Usage: otaman complete [-h] --tasks TASKS",
            body="b",
        )
        assert "error" in result
        assert sent_files(workspace) == []


class TestTheOverCorrectionCliSabotageTested:
    """Refusing these would be worse than the defect."""

    @pytest.mark.parametrize(
        "subject",
        [
            "see `otaman check` for the list",
            "Disk usage: the archive grew 40% this week",
            "otaman complete now files a wildcard — here is the measurement",
            "usage of the term 'partition' is inconsistent across three specs",
        ],
    )
    def test_prose_mentioning_a_command_is_allowed(self, workspace, subject):
        result = otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject=subject, body="b")
        assert "error" not in result, f"{subject!r} was refused: {result}"


class TestTheThresholdComesFromCore:
    def test_the_limit_is_cores_number(self):
        assert SUBJECT_MAX_LEN == 400

    def test_the_limit_stays_above_the_longest_real_subject(self):
        """Mirrors cli #349's own assertion. If someone tightens this to 'look
        safer', the number that starts refusing real traffic is 291."""
        assert SUBJECT_MAX_LEN > 291

    def test_a_clean_subject_has_no_refusal(self):
        assert subject_refusal("an ordinary subject") is None
