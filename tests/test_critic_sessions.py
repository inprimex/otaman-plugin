"""spec-proposal-constitutional-gate 1.7: the dispatcher asks for fresh sessions.

Real bus, real core settings and cost record. The process that calls the runner
is not started here: ``test_critic_session_seam.py`` covers that with the
runner's own code.
"""

from __future__ import annotations

import json
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

import pytest
from test_critic_dispatch_end_to_end import SECTIONS

from otaman_plugin import critic_session_client as client
from otaman_plugin import spec_critique_dispatch as scd

pytest.importorskip("otaman_core.critic_session")
from otaman_core import critic_session  # noqa: E402

OWNERS = [f"repo-{n}" for n in "abcde"]
GATES = (
    "roles:\n  repo-a-agent: [critic]\nhooks:\n  spec-proposal-critique:\n"
    "    primary: stakeholder-affected\n    fallback: role-based\n    target-role: critic\n"
)
REPLY = """```yaml
verdict: has-comments
constitution_version: "0.0.0"
findings:
  - item: 1
    result: pass
    note: "fine: yes"
  - item: 5
    result: comment
    note: unverified
```"""


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    monkeypatch.delenv("OTAMAN_AGENT", raising=False)
    meta = tmp_path / "meta"
    (meta / ".agents" / "bus" / "active").mkdir(parents=True)
    repos = "".join(f"  - {{name: {r}, path: ../{r}, owner: {r}-agent}}\n" for r in OWNERS)
    (meta / "platform.yaml").write_text(f"project: t\nversion: '1.0'\nrepos:\n{repos}")
    return meta


@pytest.fixture
def spawned(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(client, "spawn_detached", lambda args: calls.append(list(args)))
    return calls


def turn_on(root, session="auto-start: true"):
    (root / "verification-gates.yaml").write_text(f"{GATES}    session: {{{session}}}\n")


def endpoint(port=1, token="t"):
    path = client.endpoint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"host=127.0.0.1\nport={port}\ntoken={token}\npid=1\n")


def propose(root, repos=2, n=0):
    stem = f"20270101T00000{n}-someone-to-human-spec-change-request"
    routing = " ".join(f"{r}." for r in OWNERS[:repos])
    sections = "".join(
        f"### {name}\n\n{routing if name == 'Routing' else 'measured.'}\n\n" for name in SECTIONS
    )
    (root / ".agents" / "bus" / "active" / f"{stem}.md").write_text(
        f"---\nid: {stem}\nfrom: someone\nto: human\npriority: high\n"
        "type: spec-change-request\ntimestamp: 2027-01-01T00:00:00Z\nstatus: pending\n---\n\n"
        f"## Subject: Spec change request: paging {n}\n\n{sections}"
    )
    return stem


def messages(root, pattern):
    return [p.read_text() for p in sorted((root / ".agents" / "bus" / "active").glob(pattern))]


def to_human(root):
    return [m for m in messages(root, "*critic-session*.md") if "to: human" in m]


def layer(report, state):
    return {who: x.reason for x in report.layers if x.state == state for who in x.who}


class TestOff:
    @pytest.mark.parametrize(
        "session,reason",
        [
            (None, "not turned on"),
            ("auto-start: 'true'", "auto-start"),
            ("auto-start: true, max-sessions: -1", "max-sessions"),
            ("auto-start: true, model: huge", "huge"),
        ],
    )
    def test_nothing_starts_and_the_layer_says_why(self, root, spawned, session, reason):
        endpoint()
        if session:
            turn_on(root, session)
        else:
            (root / "verification-gates.yaml").write_text(GATES)
        report = scd.dispatch_critique(root, propose(root))
        assert spawned == []
        why = layer(report, "not-run")
        assert set(why) == {"repo-a-agent", "repo-b-agent"}
        assert reason in why["repo-a-agent"]
        # A running agent is still asked, and is told how to answer.
        [first, _] = messages(root, "*critique-request*.md")
        assert "type: review-request" in first and "Return the result" in first
        # A wrong value is also told to ``human``; not turned on is a choice.
        assert [reason in note for note in to_human(root)] == ([True] if session else [])


class TestOn:
    def test_one_session_per_critic_and_no_running_agent_is_asked(self, root, spawned):
        endpoint()
        turn_on(root)
        report = scd.dispatch_critique(root, propose(root))
        assert report.status == "dispatched"
        assert set(layer(report, "requested")) == {"repo-a-agent", "repo-b-agent"}
        assert spawned == [["sessions", str(root), *report.requests]]
        for message in messages(root, "*critique-request*.md"):
            assert "type: info" in message and "mode: fresh-session" in message
            assert "Return the result" not in message

    def test_a_running_agent_cannot_answer_for_the_session(self, root, spawned):
        endpoint()
        turn_on(root)
        report = scd.dispatch_critique(root, propose(root))
        finding = scd.CritiqueFinding(1, "pass", "n")
        with pytest.raises(scd.CritiqueError, match="fresh session"):
            scd.record_critique_result(
                root, report.requests[0], [finding], constitution_version="1"
            )

    def test_the_limit_leaves_out_by_name_and_tells_human_once(self, root, spawned):
        endpoint()
        turn_on(root)
        stem = propose(root, repos=5)
        report = scd.dispatch_critique(root, stem)
        assert len(report.requests) == 4
        assert "limit of 4" in layer(report, "not-run")["repo-e-agent"]
        # The four sessions now exist, as the runner would have recorded them.
        for critic in report.critics:
            assert critic_session.reserve_session(root, stem, critic=critic, pass_index=1).allowed
        second = scd.dispatch_critique(root, stem, next_pass=True)
        assert second.status == "not-started" and second.requests == ()
        assert len(layer(second, "not-run")) == 5
        assert len(spawned) == 1
        [note] = to_human(root)
        assert "repo-e-agent" in note and "max-sessions" in note

    def test_zero_means_no_limit(self, root, spawned):
        endpoint()
        turn_on(root, "auto-start: true, max-sessions: 0")
        assert len(scd.dispatch_critique(root, propose(root, repos=5)).requests) == 5

    def test_no_runner_is_a_failed_start_and_uses_no_pass(self, root, spawned):
        turn_on(root)
        stem = propose(root)
        report = scd.dispatch_critique(root, stem)
        assert report.status == "not-started" and spawned == []
        assert "no runner" in layer(report, "not-run")["repo-a-agent"]
        [note] = to_human(root)
        assert f"request: {stem}\n" in note
        again = scd.dispatch_critique(root, stem)
        assert again.status == "already-dispatched"
        assert "no runner" in layer(again, "not-run")["repo-b-agent"]
        endpoint()
        retried = scd.dispatch_critique(root, stem, next_pass=True)
        assert (retried.status, retried.pass_index) == ("dispatched", 1)
        after = scd.dispatch_critique(root, stem)
        assert set(layer(after, "requested")) == {"repo-a-agent", "repo-b-agent"}


class FakeRunner:
    """Answers like the runner, with whatever each critic is given."""

    def __init__(self, replies: dict[str, tuple[int, dict]]):
        self.seen: list[dict] = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append({**body, "auth": self.headers["Authorization"]})
                status, reply = replies[body["critic"]]
                data = json.dumps(reply).encode()
                self.send_response(status)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        endpoint(self.server.server_address[1])

    def stop(self):
        self.server.shutdown()


def reply(**fields):
    base = dict(
        started=True, code="started", reason="", outcome="completed", session="s-1",
        findings=REPLY, record_error=None,
    )  # fmt: skip
    return 200, {**base, **fields}


def run(root, spawned, replies):
    runner = FakeRunner(replies)
    turn_on(root)
    stem = propose(root)
    scd.dispatch_critique(root, stem)
    try:
        code = scd.main(spawned[0])
    finally:
        runner.stop()
    return stem, code, runner


class TestWhatComesBack:
    def test_result_carries_the_session_and_the_sent_version(self, root, spawned, monkeypatch):
        monkeypatch.setenv("OTAMAN_AGENT", "someone")  # inherited from the proposer
        stem, code, runner = run(
            root, spawned, {"repo-a-agent": reply(), "repo-b-agent": reply(session="s-2")}
        )
        assert code == 0
        sent = next(r for r in runner.seen if r["critic"] == "repo-a-agent")
        assert (sent["proposal"], sent["pass_index"], sent["auth"]) == (stem, 1, "Bearer t")
        assert "Spec-Critique Constitution" in sent["constitution"]
        assert "paging 0" in sent["proposal_text"]
        results = [m for m in messages(root, "*critique-result*.md") if "x-cc" not in m]
        assert len(results) == 2
        version = client.constitution()[1]
        for text in results:
            assert "verdict: has-comments" in text
            assert f"constitution_version: '{version}'" in text
        assert {s for s in ("session: s-1", "session: s-2") if s in "".join(results)} == {
            "session: s-1",
            "session: s-2",
        }
        after = scd.dispatch_critique(root, stem)
        assert set(layer(after, "ran")) == {"repo-a-agent", "repo-b-agent"}
        assert to_human(root) == []

    def test_every_failure_is_named_in_one_message(self, root, spawned):
        stem, code, _ = run(
            root,
            spawned,
            {
                "repo-a-agent": reply(
                    started=False,
                    code="usage-limit",
                    reason="limit reached",
                    outcome=None,
                    session=None,
                    findings=None,
                ),  # fmt: skip
                "repo-b-agent": reply(outcome="timeout", reason="600 seconds", findings=None),
            },
        )
        assert code == 3
        [note] = to_human(root)
        assert "repo-a-agent: usage-limit: limit reached" in note
        assert "repo-b-agent: the session ended timeout" in note
        why = layer(scd.dispatch_critique(root, stem), "not-run")
        assert "usage-limit" in why["repo-a-agent"] and "timeout" in why["repo-b-agent"]

    @pytest.mark.parametrize(
        "bad,says",
        [
            (reply(findings="I think it is fine."), "could not be recorded"),
            ((404, {"error": "no loaded program has its otaman folder at x"}), "http-404"),
            ((200, {"nonsense": 1}), "could not be read"),
        ],
    )
    def test_unusable_replies(self, root, spawned, bad, says):
        _, code, _ = run(root, spawned, {"repo-a-agent": bad, "repo-b-agent": reply()})
        assert code == 3
        [note] = to_human(root)
        assert says in note and "repo-b-agent" not in note.split("## Subject")[1]


def refile(root, revises, n):
    """A proposal that says it replaces *revises*."""
    stem = propose(root, repos=2, n=n)
    path = root / ".agents" / "bus" / "active" / f"{stem}.md"
    text = path.read_text().replace("status: pending\n", f"status: pending\nrevises: {revises}\n")
    path.write_text(text)
    return stem


def reserve(root, stem, report):
    """The lines the runner would have written for *report*'s sessions."""
    for critic in report.critics:
        decision = critic_session.reserve_session(
            root, stem, critic=critic, pass_index=report.pass_index
        )
        assert decision.allowed, decision.reason


class TestRevisions:
    def test_a_revision_takes_the_next_pass_and_a_third_is_refused(self, root, spawned):
        endpoint()
        turn_on(root, "auto-start: true, max-sessions: 0")
        first = propose(root)
        one = scd.dispatch_critique(root, first)
        reserve(root, first, one)
        second = refile(root, first, n=1)
        two = scd.dispatch_critique(root, second)
        assert (two.status, two.pass_index) == ("dispatched", 2)
        reserve(root, second, two)
        assert {c.change for c in critic_session.read_critic_costs(root)} == {first}
        assert scd.dispatch_critique(root, second).status == "already-dispatched"

        third = scd.dispatch_critique(root, refile(root, second, n=2))
        assert third.status == "pass-limit" and third.requests == ()
        assert "critique passes" in third.layers[0].reason and third.layers[0].state == "not-run"
        [note] = to_human(root)
        assert f"proposal: {first}\n" in note

    def test_two_revisions_of_one_request_share_its_passes(self, root, spawned):
        endpoint()
        turn_on(root)
        first = propose(root)
        scd.dispatch_critique(root, first)
        scd.dispatch_critique(root, refile(root, first, n=1))
        assert scd.dispatch_critique(root, refile(root, first, n=2)).status == "pass-limit"

    def test_the_session_limit_covers_the_whole_chain(self, root, spawned):
        """Spec scenario "refiling does not reset the limit"."""
        endpoint()
        turn_on(root, "auto-start: true, max-sessions: 2")
        first = propose(root)
        reserve(root, first, scd.dispatch_critique(root, first))
        second = refile(root, first, n=1)
        report = scd.dispatch_critique(root, second)
        assert report.status == "not-started" and len(spawned) == 1
        assert all("limit of 2" in why for why in layer(report, "not-run").values())
        [note] = to_human(root)
        assert f"proposal: {first}\n" in note and f"request: {second}\n" in note

    def test_a_wrong_reference_starts_nothing_and_names_the_value(self, root, spawned):
        endpoint()
        turn_on(root)
        stem = refile(root, "no-such-message", n=1)
        report = scd.dispatch_critique(root, stem)
        # The class it would inherit is unknown too, so nobody is asked at all.
        assert report.status == "no-critic" and report.requests == () and spawned == []
        assert any("no-such-message" in x.reason for x in report.not_run)
        [note] = messages(root, "*critique-not-run*.md")
        assert "no-such-message" in note and f"proposal: {stem}\n" in note

    def test_a_wrong_reference_is_named_with_sessions_off(self, root, spawned):
        (root / "verification-gates.yaml").write_text(GATES)
        report = scd.dispatch_critique(root, refile(root, "no-such-message", n=1))
        assert any("no-such-message" in x.reason for x in report.not_run)

    def test_a_request_core_cannot_find_is_reported_as_that(self, root, spawned):
        """Deeper in the archive than core looks: no reservation is possible."""
        endpoint()
        turn_on(root)
        stem = propose(root)
        bus = root / ".agents" / "bus"
        deep = bus / "archive" / "2027" / "01"
        deep.mkdir(parents=True)
        (bus / "active" / f"{stem}.md").rename(deep / f"{stem}.md")
        report = scd.dispatch_critique(root, stem)
        assert report.status == "no-critic" and spawned == []
        assert any("names no message" in x.reason for x in report.not_run)
        assert len(messages(root, "*critique-not-run*.md")) == 1


class TestMcpProposeRevises:
    def propose(self, root, monkeypatch, revises):
        from otaman_plugin.servers import bus_server

        monkeypatch.setattr(bus_server, "_find_project_root", lambda _cwd: root)
        monkeypatch.setattr(bus_server, "_get_agent_identity", lambda _root, _cwd: "someone")
        fields = dict.fromkeys(
            ("problem", "evidence", "impact", "direction", "scope", "routing", "workaround"),
            "repo-a. measured.",
        )
        tool = getattr(bus_server.otaman_propose, "fn", bus_server.otaman_propose)
        return tool(str(root), "paging again", revises=revises, **fields)

    def test_the_reference_is_filed(self, root, spawned, monkeypatch):
        first = propose(root)
        result = self.propose(root, monkeypatch, first)
        assert result.get("proposed"), result
        text = (root / ".agents" / "bus" / "active" / f"{result['message']}.md").read_text()
        assert f"\nrevises: {first}\n---\n" in text

    @pytest.mark.parametrize("revises", ["no-such-message", "../platform.yaml", "a\nstatus: x"])
    def test_a_wrong_reference_files_nothing(self, root, spawned, monkeypatch, revises):
        result = self.propose(root, monkeypatch, revises)
        assert "Nothing was filed" in result["error"]
        assert messages(root, "*.md") == []
