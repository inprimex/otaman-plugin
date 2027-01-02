"""Two ``otaman_propose`` calls in one second keep both requests."""

from __future__ import annotations

from datetime import datetime, timezone

import pytest

from otaman_plugin.servers import bus_server

SECTIONS = ("problem", "evidence", "impact", "direction", "scope", "workaround")


class OneSecond(datetime):
    @classmethod
    def now(cls, tz=None):
        return datetime(2027, 1, 1, 12, 0, 0, tzinfo=timezone.utc)


def test_both_requests_are_kept(tmp_path, monkeypatch):
    (tmp_path / "platform.yaml").write_text("project: t\nversion: '1.0'\nrepos: []\n")
    monkeypatch.setattr(bus_server, "_find_project_root", lambda cwd: tmp_path)
    monkeypatch.setattr(bus_server, "_get_agent_identity", lambda root, cwd: "someone")
    monkeypatch.setattr(bus_server, "datetime", OneSecond)

    def propose(title, **more):
        return bus_server.otaman_propose.fn(
            str(tmp_path),
            title,
            routing="repo-a.",
            evidence_level="measured",
            **dict.fromkeys(SECTIONS, "measured."),
            **more,
        )

    results = [propose(title) for title in ("first", "second", "third")]
    stems = [r["message"] for r in results]
    assert len(set(stems)) == 3
    active = tmp_path / ".agents" / "bus" / "active"
    for stem, title in zip(stems, ("first", "second", "third"), strict=True):
        text = (active / f"{stem}.md").read_text()
        assert f"Spec change request: {title}\n" in text
    ids = {
        line for stem in stems for line in (active / f"{stem}.md").read_text().splitlines()
        if line.startswith("id: ")
    }  # fmt: skip
    assert len(ids) == 3  # the slug differs by title, the number where it does not
    blocked = (tmp_path / ".agents" / "blocked" / "someone.md").read_text()
    assert all(f"**Proposal**: {stem}\n" in blocked for stem in stems)

    # A numbered request can be named by a revision.
    pytest.importorskip("otaman_core.proposal_chain")
    assert propose("again", revises=stems[1]).get("proposed")
