"""proposal-sensitivity-class 1.7: a person's revision, and the copy to spec-agent."""

from __future__ import annotations

import pytest
from test_critic_sessions import GATES, messages, propose, root  # noqa: F401

from otaman_plugin import spec_critique_dispatch as scd

pytest.importorskip("otaman_core.sensitivity")
from otaman_core import sensitivity  # noqa: E402

AUTHOR = "repo-a-agent"
#: Every affected owner may read a ``secret`` proposal, and so may the author.
CLEARED = "clearances:\n  repo-a-agent: [secret]\n  repo-b-agent: [secret]\n"
SPEC_AGENT = "  spec-agent: [secret]\n"
FINDING = scd.CritiqueFinding(1, "comment", "what the restricted proposal says")


def set_gates(root, more="", clearances=CLEARED):  # noqa: F811
    (root / "verification-gates.yaml").write_text(GATES + clearances + more)


def request(root, extra="", n=0, sender=AUTHOR):  # noqa: F811
    stem = propose(root, n=n)
    path = root / ".agents" / "bus" / "active" / f"{stem}.md"
    text = path.read_text().replace("from: someone\n", f"from: {sender}\n")
    path.write_text(text.replace("status: pending\n", f"status: pending\n{extra}"))
    return stem


def asked(report):
    return set(report.critics)


class TestAPersonRevisesAnAgentsRequest:
    @pytest.fixture(autouse=True)
    def _needs_core(self):
        if not hasattr(sensitivity, "request_fields"):
            pytest.skip("needs an otaman-core with a person's revision (1.5)")

    def revised(self, root, **fields):  # noqa: F811
        first = request(root, "sensitivity: secret\n")
        written = sensitivity.request_fields(
            root, sender="human", person=True, revises=first, **fields
        )
        extra = "".join(f"{k}: {str(v).lower() if v is True else v}\n" for k, v in written.items())
        return request(root, extra, n=1, sender="human"), written

    def test_the_agent_that_wrote_it_is_not_asked(self, root):  # noqa: F811
        set_gates(root)
        stem, written = self.revised(root)
        assert written["filed-by-person"] is True
        report = scd.dispatch_critique(root, stem)
        assert (report.status, asked(report)) == ("dispatched", {"repo-b-agent"})

    def test_the_fallback_applies_when_only_the_author_was_picked(self, root):  # noqa: F811
        set_gates(root, clearances=CLEARED + "  repo-c-agent: [secret]\n")
        gates = root / "verification-gates.yaml"
        gates.write_text(
            gates.read_text().replace("repo-a-agent: [critic]", "repo-c-agent: [critic]")
        )
        stem, _ = self.revised(root)
        path = root / ".agents" / "bus" / "active" / f"{stem}.md"
        path.write_text(path.read_text().replace("repo-a. repo-b.", "repo-a."))
        report = scd.dispatch_critique(root, stem)
        assert asked(report) == {"repo-c-agent"}
        assert "those who wrote it" in report.fallback

    def test_a_dropped_class_is_dispatched_without_one(self, root):  # noqa: F811
        set_gates(root)
        stem, written = self.revised(root, drop=True)
        assert "sensitivity" not in written
        report = scd.dispatch_critique(root, stem)
        assert asked(report) == {"repo-b-agent"}
        [request_] = messages(root, "*critique-request*.md")
        assert "sensitivity:" not in request_


class TestTheCopyToSpecAgent:
    def copies(self, root, extra, more=""):  # noqa: F811
        set_gates(root, clearances=CLEARED + more)
        report = scd.dispatch_critique(root, request(root, extra, sender="someone"))
        scd.record_critique_result(root, report.requests[0], [FINDING], constitution_version="1")
        results = messages(root, "*critique-result*.md")
        assert results, "the result itself is always written"
        # a copy is addressed like the result and marked as a copy
        return [m for m in results if "x-cc: true" in m]

    def test_no_class_is_copied(self, root):  # noqa: F811
        assert len(self.copies(root, "")) == 1

    def test_a_class_spec_agent_is_not_cleared_for_is_not_copied(self, root):  # noqa: F811
        assert self.copies(root, "sensitivity: secret\n") == []
        [result] = messages(root, "*critique-result*.md")
        assert "spec-agent" not in result

    def test_a_cleared_spec_agent_has_its_copy(self, root):  # noqa: F811
        assert len(self.copies(root, "sensitivity: secret\n", SPEC_AGENT)) == 1

    def test_no_clearance_to_read_means_no_copy(self, root):  # noqa: F811
        set_gates(root)
        report = scd.dispatch_critique(root, request(root, "sensitivity: secret\n"))
        (root / "verification-gates.yaml").write_text("hooks: [")
        scd.record_critique_result(root, report.requests[0], [FINDING], constitution_version="1")
        [result] = messages(root, "*critique-result*.md")
        assert "spec-agent" not in result
