"""proposal-sensitivity-class 1.4: both propose paths write the same field.

The real `otaman propose` and the real MCP tool, each against what core's
``sensitivity_to_file`` says for the same input.
"""

from __future__ import annotations

import sys

import pytest
from test_critic_sessions import root  # noqa: F401

from otaman_plugin.servers import bus_server

core = pytest.importorskip("otaman_core.sensitivity")
pytest.importorskip(
    "otaman_cli.sensitivity_class", reason="this otaman-cli has no `propose --sensitivity` yet"
)
from otaman_cli.commands.propose_team import cmd_propose  # noqa: E402

SECTIONS = ("problem", "evidence", "impact", "direction", "scope", "workaround")
EARLIER = "20270101T000000-someone-to-human-spec-change-request"


@pytest.fixture
def program(root, monkeypatch):  # noqa: F811
    (root / "verification-gates.yaml").write_text("clearances:\n  a: [secret, 'on', other]\n")
    for name, value in (
        ("OTAMAN_ROOT", str(root)),
        ("OTAMAN_AGENT", "someone"),
        ("OTAMAN_TEST_MODE", "1"),
    ):
        monkeypatch.setenv(name, value)
    monkeypatch.chdir(root)
    monkeypatch.setattr(bus_server, "_find_project_root", lambda cwd: root)
    monkeypatch.setattr(bus_server, "_get_agent_identity", lambda r, cwd: "someone")
    # Filing is what is compared; no critique is asked for.
    monkeypatch.setitem(sys.modules, "otaman_plugin.spec_critique_dispatch", None)
    monkeypatch.setattr(bus_server, "dispatch_critique", lambda *a: 1 / 0)
    monkeypatch.setattr(bus_server, "stage1_report", lambda *a: {})
    return root


def by_cli(root, value, revises):  # noqa: F811
    args = ["paging", "--routing", "repo-a.", "--evidence-level", "measured"]
    for section in SECTIONS:
        args += [f"--{section}", "measured."]
    args += ["--sensitivity", value] if value is not None else []
    args += ["--revises", revises] if revises else []
    cmd_propose(args)


def by_mcp(root, value, revises):  # noqa: F811
    bus_server.otaman_propose.fn(
        str(root),
        "paging",
        routing="repo-a.",
        evidence_level="measured",
        sensitivity=value or "",
        revises=revises or "",
        **dict.fromkeys(SECTIONS, "measured."),
    )


def field_filed(root, path_of, value, revises):  # noqa: F811
    """The field of the request *path_of* filed, or ``"refused"``; then remove it."""
    active = root / ".agents" / "bus" / "active"
    before = set(active.glob("*.md"))
    path_of(root, value, revises)
    new = [p for p in set(active.glob("*.md")) - before if "spec-change-request" in p.name]
    if not new:
        return "refused"
    (path,) = new
    front = path.read_text().split("---")[1]
    path.unlink()
    return [line for line in front.splitlines() if line.startswith("sensitivity")]


@pytest.mark.parametrize("inherited", [None, "secret"])
@pytest.mark.parametrize("value", [None, "secret", "on", "other", "nonsense", "Secret", " secret "])
def test_both_paths_file_what_core_says(program, value, inherited):
    revises = None
    if inherited:
        revises = EARLIER
        (program / ".agents" / "bus" / "active" / f"{EARLIER}.md").write_text(
            f"---\nid: {EARLIER}\nfrom: someone\nto: human\ntype: spec-change-request\n"
            f"sensitivity: {inherited}\n---\n\n## Subject: earlier\n"
        )
    try:
        written = core.sensitivity_to_file(program, value, sender="someone", revises=revises)
    except ValueError:
        expected = "refused"
    else:
        quoted = "'on'" if written == "on" else written
        expected = [] if written is None else [f"sensitivity: {quoted}"]
    assert field_filed(program, by_cli, value, revises) == expected
    assert field_filed(program, by_mcp, value, revises) == expected
