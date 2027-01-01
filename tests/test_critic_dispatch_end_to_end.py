"""spec-proposal-constitutional-gate 2.1 / critic-selection-policy 2.1.

From a filed spec-change-request to a verdict on the console row, through the
entry points themselves. The previous tests called ``dispatch_critique`` with
hand-built objects; nothing in any repo called it at all.
"""

from __future__ import annotations

import inspect
import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from otaman_core import validate_message as vm

from otaman_plugin import spec_critique_dispatch as scd

REPO = Path(__file__).resolve().parent.parent
REPOS = {
    "otaman-cli": "cli-agent",
    "otaman-core": "core-agent",
    "otaman-plugin": "plugin-agent",
    "otaman-bridge": "bridge-agent",
    "otaman-strategy": "cofounder-agent",
}
GATES = """\
clearances:
  cofounder-agent: [cofounder-only]
roles:
  core-agent: [critic]
  plugin-agent: [critic]
hooks:
  spec-proposal-critique:
    primary: stakeholder-affected
    fallback: role-based
    target-role: critic
    sensitivity-overrides:
      cofounder-only: sensitivity-scoped
"""
SECTIONS = (
    "Problem as observed",
    "Evidence",
    "Impact",
    "Proposed direction",
    "Scope boundary",
    "Routing",
    "Workaround in use",
)


@pytest.fixture
def result_type_registered(monkeypatch):
    """otaman-core does not list the result type yet; these tests assume it does."""
    monkeypatch.setattr(vm, "VALID_TYPES", {*vm.VALID_TYPES, scd.CRITIQUE_RESULT_TYPE})


@pytest.fixture
def root(tmp_path, monkeypatch):
    monkeypatch.delenv("OTAMAN_AGENT", raising=False)
    meta = tmp_path / "meta"
    meta.mkdir()
    repos = "".join(
        f"  - {{name: {name}, path: ../{name}, owner: {owner}}}\n" for name, owner in REPOS.items()
    )
    (meta / "platform.yaml").write_text(
        f"project: t\nversion: '1.0'\nrepos:\n{repos}", encoding="utf-8"
    )
    (meta / "verification-gates.yaml").write_text(GATES)
    (meta / ".agents" / "bus" / "active").mkdir(parents=True)
    return meta


def bus(root: Path) -> Path:
    return root / ".agents" / "bus" / "active"


def file_scr(root, *, sender="cli-agent", routing="otaman-cli (the verb).", evidence="measured."):
    stem = f"20270101T000000-{sender}-to-human-spec-change-request"
    text = {"Routing": routing, "Evidence": evidence}
    sections = "".join(f"### {name}\n\n{text.get(name, 'x.')}\n\n" for name in SECTIONS)
    (bus(root) / f"{stem}.md").write_text(
        f"---\nid: {stem}\nfrom: {sender}\nto: human\npriority: high\n"
        "type: spec-change-request\ntimestamp: 2027-01-01T00:00:00Z\nstatus: pending\n---\n\n"
        f"## Subject: Spec change request: add paging to users\n\n{sections}",
        encoding="utf-8",
    )
    return stem


def requests(root):
    return sorted(bus(root).glob("*critique-request*.md"))


def recipients(root):
    return sorted(p.name.split("-to-")[1].split("-critique")[0] for p in requests(root))


class TestDispatch:
    def test_writes_a_valid_request_that_records_the_policy(self, root):
        report = scd.dispatch_critique(root, file_scr(root))
        assert (report.status, report.policy) == ("dispatched", "role-based")
        [request] = requests(root)
        text = request.read_text(encoding="utf-8")
        assert vm.validate_message(request)[0] == []
        assert "type: review-request" in text
        assert "policy: role-based" in text
        assert "add paging to users" in text and "otaman-cli (the verb)." in text
        assert f"result {scd._quote(root)} {request.stem}" in text

    def test_three_affected_repos_get_all_their_owners(self, root):
        stem = file_scr(
            root,
            sender="bridge-agent",
            routing="otaman-cli (verb); otaman-core (rule). Then otaman-plugin follows.",
        )
        report = scd.dispatch_critique(root, stem)
        assert report.policy == "stakeholder-affected"
        assert sorted(report.critics) == ["cli-agent", "core-agent", "plugin-agent"]
        assert recipients(root) == ["cli-agent", "core-agent", "plugin-agent"]

    def test_the_proposer_never_reviews_their_own(self, root):
        stem = file_scr(root, routing="otaman-cli (a); otaman-core (b).")
        assert scd.dispatch_critique(root, stem).critics == ("core-agent",)

    def test_calling_again_asks_nobody_twice_and_a_third_pass_is_refused(self, root):
        stem = file_scr(root)
        scd.dispatch_critique(root, stem)
        assert scd.dispatch_critique(root, stem).status == "already-dispatched"
        assert len(requests(root)) == 2 - 1
        assert scd.dispatch_critique(root, stem, next_pass=True).pass_index == 2
        third = scd.dispatch_critique(root, stem, next_pass=True)
        assert third.status == "pass-limit"
        assert len(requests(root)) == 2

    def test_stage1_failure_requests_nothing_and_says_so(self, root):
        report = scd.dispatch_critique(root, file_scr(root, evidence="TODO"))
        assert report.status == "stage1-failed"
        assert any("placeholder" in f for f in report.findings)
        assert "critic: not-run" in report.render()
        assert requests(root) == []

    def test_no_config_is_a_stated_reason_and_writes_nothing(self, root):
        (root / "verification-gates.yaml").unlink()
        stem = file_scr(root)
        before = set(bus(root).iterdir())
        report = scd.dispatch_critique(root, stem)
        assert (report.status, report.reason) == ("no-critic", "no-config")
        assert set(bus(root).iterdir()) == before

    def test_broken_config_is_an_error(self, root):
        (root / "verification-gates.yaml").write_text("nonsense: 1\n")
        with pytest.raises(scd.CritiqueError, match="does not parse"):
            scd.dispatch_critique(root, file_scr(root))

    def test_cofounder_only_renders_every_layer(self, root):
        stem = file_scr(root)
        report = scd.dispatch_critique(root, stem, sensitivity="cofounder-only")
        assert report.critics == ("cofounder-agent",)
        # Critic sessions are off here, so the peer layer is a running agent's.
        assert [(x.layer, x.state) for x in report.layers] == [
            ("deterministic", "ran"),
            ("self-critique", "requested"),
            ("cleared-peer", "not-run"),
            ("human", "pending"),
        ]
        assert "asked in a running session" in report.layers[2].reason

    def test_no_cleared_peer_is_rendered_and_nothing_reaches_the_uncleared(self, root):
        stem = file_scr(root, sender="cofounder-agent", routing="otaman-strategy (deck).")
        report = scd.dispatch_critique(root, stem, sensitivity="cofounder-only")
        assert report.status == "no-critic"
        [layer] = report.not_run
        assert layer.layer == "cleared-peer" and "clearance" in layer.reason
        assert requests(root) == []
        [note] = bus(root).glob("*critique-not-run*.md")
        assert "to: human" in note.read_text(
            encoding="utf-8"
        ) and "cleared-peer: not-run" in note.read_text(encoding="utf-8")
        assert vm.validate_message(note)[0] == []


def findings(result="pass"):
    return [scd.CritiqueFinding(1, result, "because")]


class TestTheWayBack:
    def test_result_reaches_what_the_console_parses(self, root, result_type_registered):
        from otaman_cli.spec_gate_surface import parse_critique

        scd.dispatch_critique(root, file_scr(root))
        [request] = requests(root)
        written = scd.record_critique_result(
            root, request.stem, findings("fail"), constitution_version="1.0.0"
        )
        text = written.read_text(encoding="utf-8")
        parsed = parse_critique(text)
        assert (parsed.verdict, parsed.critic, parsed.pass_index) == ("fail", "core-agent", 1)
        assert "policy: role-based" in text
        # The console joins on the title appearing in the proposal's subject.
        assert "## Subject: Critique: add paging to users — fail" in text
        assert "to: cli-agent" in text
        assert list(bus(root).glob("*-to-spec-agent-critique-result*.md"))

    def test_cofounder_only_result_is_not_copied_on(self, root, result_type_registered):
        scd.dispatch_critique(root, file_scr(root), sensitivity="cofounder-only")
        [request] = requests(root)
        scd.record_critique_result(root, request.stem, findings(), constitution_version="1.0.0")
        assert not list(bus(root).glob("*-to-spec-agent-*"))

    def test_second_result_and_wrong_caller_are_refused(
        self, root, result_type_registered, monkeypatch
    ):
        scd.dispatch_critique(root, file_scr(root))
        [request] = requests(root)
        monkeypatch.setenv("OTAMAN_AGENT", "cli-agent")
        with pytest.raises(scd.CritiqueError, match="for core-agent"):
            scd.record_critique_result(root, request.stem, findings(), constitution_version="1")
        monkeypatch.setenv("OTAMAN_AGENT", "core-agent")
        scd.record_critique_result(root, request.stem, findings(), constitution_version="1")
        with pytest.raises(scd.CritiqueError, match="already"):
            scd.record_critique_result(root, request.stem, findings(), constitution_version="1")

    def test_an_unregistered_type_is_refused_not_slipped_past_the_validator(
        self, root, monkeypatch
    ):
        monkeypatch.setattr(vm, "VALID_TYPES", vm.VALID_TYPES - {scd.CRITIQUE_RESULT_TYPE})
        scd.dispatch_critique(root, file_scr(root))
        [request] = requests(root)
        with pytest.raises(scd.CritiqueError, match="Unknown type"):
            scd.record_critique_result(root, request.stem, findings(), constitution_version="1")
        assert not list(bus(root).glob("*critique-result*"))


def _module(*args):
    env = {**os.environ, "PYTHONPATH": str(REPO / "src")}
    env.pop("OTAMAN_AGENT", None)
    return subprocess.run(
        [sys.executable, "-m", "otaman_plugin.spec_critique_dispatch", *args],
        env=env,
        capture_output=True,
        text=True,
    )


def test_command_line_exit_codes_and_json(root):
    stem = file_scr(root)
    done = _module("dispatch", str(root), stem, "--json")
    assert done.returncode == 0, done.stderr
    assert json.loads(done.stdout)["critics"] == ["core-agent"]
    assert _module("dispatch", str(root), "nope").returncode == 2
    (root / "verification-gates.yaml").unlink()
    for path in requests(root):
        path.unlink()
    assert _module("dispatch", str(root), stem).returncode == 3


def test_mcp_propose_requests_the_critique(root, monkeypatch):
    from otaman_plugin.servers import bus_server

    monkeypatch.setattr(bus_server, "_find_project_root", lambda cwd: root)
    monkeypatch.setattr(bus_server, "_get_agent_identity", lambda r, cwd: "cli-agent")
    tool = getattr(bus_server.otaman_propose, "fn", bus_server.otaman_propose)
    result = tool(
        cwd=str(root),
        title="add paging",
        problem="p happened",
        evidence="measured it",
        impact="users",
        direction="page it",
        scope="only users",
        routing="otaman-cli (verb).",
        workaround="n/a because none is needed",
    )
    assert result.get("proposed") is True, result
    assert "critique dispatched" in result["critique"], result["critique"]
    assert len(requests(root)) == 1


def mcp_propose(root, monkeypatch, **sections):
    from otaman_plugin.servers import bus_server

    monkeypatch.setattr(bus_server, "_find_project_root", lambda cwd: root)
    monkeypatch.setattr(bus_server, "_get_agent_identity", lambda r, cwd: "cli-agent")
    tool = getattr(bus_server.otaman_propose, "fn", bus_server.otaman_propose)
    given = dict(
        problem="p happened",
        evidence="measured it",
        impact="users",
        direction="page it",
        scope="only users",
        routing="otaman-cli (verb).",
        workaround="n/a because none is needed",
    )
    return tool(cwd=str(root), title="add paging", **{**given, **sections})


class TestMcpProposeShowsStageOne:
    """generated-artifact-quality 2.1 clause 6: the author gets score and findings."""

    def test_the_findings_that_lowered_the_score(self, root, monkeypatch):
        result = mcp_propose(root, monkeypatch, routing="nosuch-repo")
        stage1 = result["stage1"]
        assert stage1["score"] < 100
        assert any("unknown-repo" in f and "nosuch-repo" in f for f in stage1["findings"])
        assert f"Stage-1 gate: {stage1['score']}/100 {stage1['tier']}" in stage1["text"]
        assert "unknown-repo" in stage1["text"]
        assert "critique stage1-failed" in result["critique"]

    def test_a_clean_proposal_scores_with_no_findings(self, root, monkeypatch):
        result = mcp_propose(root, monkeypatch)
        assert (result["stage1"]["score"], result["stage1"]["findings"]) == (100, [])
        assert "critique dispatched" in result["critique"]

    def test_a_cited_id_is_checked_against_this_programs_register(
        self, root, monkeypatch, tmp_path
    ):
        # The server's working directory is not the program.
        monkeypatch.chdir(tmp_path)
        monkeypatch.delenv("OTAMAN_STRATEGY_DIR", raising=False)
        platform = root / "platform.yaml"
        platform.write_text(
            platform.read_text()
            + "  - {name: strategy, path: ../strategy, owner: x}\n"
            + "program: {registries: {strategy_repo: strategy}}\n"
        )
        (tmp_path / "strategy").mkdir()
        (tmp_path / "strategy" / "outcomes.yaml").write_text("outcomes: [{id: JTBD-1-real}]\n")
        result = mcp_propose(root, monkeypatch, evidence="measured for JTBD-999.")
        assert any("JTBD-999" in f for f in result["stage1"]["findings"])

    def test_score_survives_a_critique_that_cannot_be_requested(self, root, monkeypatch):
        (root / "verification-gates.yaml").write_text("hooks: [")
        result = mcp_propose(root, monkeypatch)
        assert result["stage1"]["score"] == 100
        assert "critique not requested" in result["critique"]

    def test_unscorable_says_so(self, root, monkeypatch):
        (root / "platform.yaml").write_text("repos: [")
        result = mcp_propose(root, monkeypatch)
        assert result["stage1"]["score"] is None
        assert "not scored" in result["stage1"]["text"]


def _core_with_known_repos(monkeypatch):
    """Give the installed core the `known_repos` keyword when it lacks it."""
    from otaman_core import spec_gate

    real = spec_gate.proposal_from_scr
    if "known_repos" in inspect.signature(real).parameters:
        return

    def with_known_repos(body, openspec=None, *, subject=None, known_repos=None):
        mapping = real(body, openspec, subject=subject)
        if known_repos:
            mapping["affected_repos"] = spec_gate._repos_from_routing(
                mapping.get("routing", ""), known_repos=frozenset(known_repos)
            )
        return mapping

    monkeypatch.setattr(spec_gate, "proposal_from_scr", with_known_repos)


def _one_word_program(root):
    (root / "platform.yaml").write_text(
        "project: t\nversion: '1.0'\nrepos:\n"
        "  - {name: app, path: ../app, owner: app-agent}\n"
        "  - {name: specs, path: ../specs, owner: spec-agent}\n",
        encoding="utf-8",
    )
    return file_scr(root, sender="app-agent", routing="app and specs change.")


class TestOneWordRepoNames:
    def test_owner_of_a_one_word_repo_is_selected(self, root, monkeypatch):
        _core_with_known_repos(monkeypatch)
        report = scd.dispatch_critique(root, _one_word_program(root))
        assert (report.policy, report.critics) == ("stakeholder-affected", ("spec-agent",))
        assert report.fallback == ""

    def test_an_undeclared_repo_is_still_reported(self, root, monkeypatch):
        _core_with_known_repos(monkeypatch)
        stem = file_scr(root, routing="otaman-cli (a); otaman-nope (b).")
        report = scd.dispatch_critique(root, stem)
        assert report.status == "stage1-failed"
        assert any("unknown-repo" in finding for finding in report.findings)

    def test_a_core_without_the_keyword_behaves_as_before(self, root, monkeypatch):
        from otaman_core import spec_gate

        real = spec_gate.proposal_from_scr

        def without(body, openspec=None, *, subject=None):
            return real(body, openspec, subject=subject)

        monkeypatch.setattr(spec_gate, "proposal_from_scr", without)
        report = scd.dispatch_critique(root, _one_word_program(root))
        assert report.policy == "role-based"
        assert "no declared repo was recognised" in report.fallback


class TestFallbackIsVisible:
    def test_report_says_why_and_still_says_it_on_the_next_call(self, root):
        stem = file_scr(root)  # cli-agent proposes a change to its own repo only
        first = scd.dispatch_critique(root, stem)
        expected = (
            "stakeholder-affected picked no critic (it selected only the proposer, cli-agent, "
            "who cannot review their own proposal); role-based was used instead"
        )
        assert first.fallback == expected
        assert f"  fallback: {expected}" in first.render()
        assert scd.dispatch_critique(root, stem).fallback == expected

    def test_no_fallback_no_line(self, root):
        stem = file_scr(root, routing="otaman-cli (a); otaman-core (b).")
        assert "fallback" not in scd.dispatch_critique(root, stem).render()


class TestConstitutionVersion:
    def test_the_critics_version_is_recorded(self):
        raw = '{"constitution_version": "2.3.0", "findings": []}'
        assert scd._read_findings(raw, None)[1] == "2.3.0"

    @pytest.mark.parametrize(
        "raw,flag",
        [
            ('[{"item": 1, "result": "pass", "note": "n"}]', None),
            ('{"constitution_version": "1.0.0", "findings": []}', "2.0.0"),
        ],
    )
    def test_missing_or_contradicting_version_is_refused(self, raw, flag):
        with pytest.raises(scd.CritiqueError, match="constitution"):
            scd._read_findings(raw, flag)
