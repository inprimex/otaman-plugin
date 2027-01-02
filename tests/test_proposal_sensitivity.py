"""proposal-sensitivity-class 1.3: the MCP field, and dispatch by core's class."""

from __future__ import annotations

import pytest
from test_critic_dispatch_end_to_end import SECTIONS
from test_critic_sessions import GATES, messages, root, spawned  # noqa: F401

from otaman_plugin import spec_critique_dispatch as scd
from otaman_plugin.servers import bus_server

pytest.importorskip("otaman_core.sensitivity")

CLEARANCES = "clearances:\n  repo-a-agent: [secret]\n  repo-e-agent: [odd, 'on']\n"
ARGS = dict.fromkeys(
    ("problem", "evidence", "impact", "direction", "scope", "workaround"), "measured."
)
ARGS["routing"] = "repo-a. repo-b."


@pytest.fixture
def program(root, monkeypatch):  # noqa: F811
    (root / "verification-gates.yaml").write_text(GATES + CLEARANCES)
    monkeypatch.setattr(bus_server, "_find_project_root", lambda cwd: root)
    monkeypatch.setattr(bus_server, "_get_agent_identity", lambda r, cwd: "someone")
    return root


def filed(root, **more):  # noqa: F811
    result = bus_server.otaman_propose.fn(str(root), "paging", **ARGS, **more)
    assert result.get("proposed"), result
    text = (root / ".agents" / "bus" / "active" / f"{result['message']}.md").read_text()
    return result, text.split("---")[1]


def asked(root):  # noqa: F811
    return {m.split("to: ")[1].split("\n")[0] for m in messages(root, "*critique-request*.md")}


def test_the_class_is_written_and_only_the_cleared_are_asked(program):
    result, front = filed(program, sensitivity="secret")
    assert "sensitivity: secret\n" in front
    assert asked(program) == {"repo-a-agent"}
    assert result["critique"].startswith("critique dispatched")


def test_no_class_writes_no_field(program):
    _, front = filed(program)
    assert "sensitivity" not in front
    assert asked(program) == {"repo-a-agent", "repo-b-agent"}


def test_a_class_yaml_would_retype_survives(program):
    _, front = filed(program, sensitivity="on")
    assert "sensitivity: 'on'\n" in front


@pytest.mark.parametrize("value", ["nonsense", " secret ", "Secret"])
def test_an_undeclared_class_files_nothing(program, value):
    result = bus_server.otaman_propose.fn(str(program), "paging", **ARGS, sensitivity=value)
    assert "odd, on, secret" in result["error"]
    assert not messages(program, "*.md")
    assert not (program / ".agents" / "blocked").exists()


def test_a_revision_inherits_and_cannot_change_the_class(program):
    first, _ = filed(program, sensitivity="secret")
    refused = bus_server.otaman_propose.fn(
        str(program), "paging", **ARGS, revises=first["message"], sensitivity="odd"
    )
    assert "only human may change it" in refused["error"]
    assert len(messages(program, "*spec-change-request*.md")) == 1

    _, front = filed(program, revises=first["message"])
    assert "sensitivity: secret\n" in front


def by_hand(root, line, n=0):  # noqa: F811
    """A request as another filer left it on the bus."""
    stem = f"20270101T00000{n}-someone-to-human-spec-change-request"
    body = "".join(
        f"### {name}\n\n{'repo-a. repo-b.' if name == 'Routing' else 'measured.'}\n\n"
        for name in SECTIONS
    )
    (root / ".agents" / "bus" / "active" / f"{stem}.md").write_text(
        f"---\nid: {stem}\nfrom: someone\nto: human\npriority: high\n"
        "type: spec-change-request\ntimestamp: 2027-01-01T00:00:00Z\nstatus: pending\n"
        f"{line}---\n\n## Subject: Spec change request: paging\n\n{body}"
    )
    return stem


def test_dispatch_uses_the_inherited_class(program):
    first = by_hand(program, "sensitivity: secret\n")
    second = by_hand(program, f"revises: {first}\n", n=1)
    assert scd.dispatch_critique(program, second).critics == ("repo-a-agent",)


@pytest.mark.parametrize(
    "line,why",
    [
        ("sensitivity: [secret]\n", "unreadable sensitivity"),
        ("revises: 20200101T000000-nobody-to-human-spec-change-request\n", "20200101T000000"),
    ],
)
def test_a_class_that_cannot_be_told_reaches_no_critic(program, spawned, line, why):  # noqa: F811
    stem = by_hand(program, line)
    report = scd.dispatch_critique(program, stem)
    assert report.status == "no-critic" and report.critics == ()
    assert asked(program) == set() and spawned == []
    assert "cannot be told" in report.render() and why in report.render()
    [notice] = [m for m in messages(program, "*critique-not-run*.md")]
    assert "cannot be told" in notice and why in notice


def test_the_dispatcher_flag_cannot_replace_the_filed_class(program):
    first, _ = filed(program, sensitivity="secret")
    with pytest.raises(scd.CritiqueError, match="filed as 'secret'"):
        scd.dispatch_critique(program, first["message"], sensitivity="odd", next_pass=True)
