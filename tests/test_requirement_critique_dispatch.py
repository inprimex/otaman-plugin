"""critique-depth-by-mistake-level 3.2 and 3.4: the dispatch of an authored change.

Real bus, real core settings, record and state. The runner is a local server
that reserves and finishes through core, as the runner does. 3.4 is the seam:
what the dispatch writes is read back by ``requirement_critique_state`` and
compared with core's constants. The runner's own code is in
``test_critic_session_seam.py``.
"""

from __future__ import annotations

import functools
import inspect
import json
import os
import shutil
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
import yaml

from otaman_plugin import critic_session_client as client
from otaman_plugin import requirement_critique_dispatch as rcd

pytest.importorskip("otaman_core.requirement_critique")
from otaman_core import critic_session  # noqa: E402
from otaman_core import requirement_critique as state_of  # noqa: E402
from otaman_core.validate_message import validate_message_before_write  # noqa: E402

CHANGE = "paging-by-cursor"
GATES = (
    "roles:\n  api-agent: [critic]\n  web-agent: [critic]\n  review-agent: [critic]\n"
    "hooks:\n  spec-requirement-critique:\n"
    "    primary: stakeholder-affected\n    fallback: role-based\n    target-role: critic\n"
)
ON = "auto-start: true"
REPLY = """```yaml
verdict: has-comments
constitution_version: "1.0.0"
findings:
  - item: 1
    result: comment
    note: "'one page' (proposal) against 'all pages' (spec): which?"
remarks:
  - "the tasks do not say who reads the cursor"
```"""
FAIL = REPLY.replace("result: comment", "result: fail")
ARCHIVE = "archive"


@pytest.fixture
def root(tmp_path, monkeypatch):
    home = tmp_path / "home"
    home.mkdir()
    monkeypatch.setenv("HOME", str(home))
    monkeypatch.setenv("USERPROFILE", str(home))
    meta = tmp_path / "meta"
    (meta / ".agents" / "bus" / "active").mkdir(parents=True)
    repos = "".join(
        f"  - {{name: {n}, path: ../{n}, owner: {n}-agent}}\n" for n in ("api", "web", "specs")
    )
    (meta / "platform.yaml").write_text(
        f"project: t\nversion: '1.0'\nspecs: {{path: ../specs}}\nrepos:\n{repos}"
    )
    write_change(meta)
    return meta


def change_dir(root, change=CHANGE):
    return root.parent / "specs" / "openspec" / "changes" / change


def write_change(root, change=CHANGE, **openspec):
    folder = change_dir(root, change)
    (folder / "specs" / "paging").mkdir(parents=True, exist_ok=True)
    fields = {"stage": "authored", "spec_owner": "specs-agent", **openspec}
    (folder / ".openspec.yaml").write_text(yaml.safe_dump(fields))
    (folder / "proposal.md").write_text("One page at a time.\n")
    (folder / "design.md").write_text("A cursor.\n")
    (folder / "tasks.md").write_text("- [ ] 1.1 @otaman-api the cursor\n")
    (folder / "specs" / "paging" / "spec.md").write_text("The list SHALL page.\n")
    return folder


def turn_on(root, session=ON, gates=GATES):
    (root / "verification-gates.yaml").write_text(f"{gates}    session: {{{session}}}\n")


def edit(root, text="All pages at once.\n"):
    (change_dir(root) / "proposal.md").write_text(text)


def endpoint(port=1):
    path = client.endpoint_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"host=127.0.0.1\nport={port}\ntoken=t\npid=1\n")


def messages(root, pattern="*.md"):
    return [p.read_text() for p in sorted((root / ".agents" / "bus" / "active").glob(pattern))]


def results(root):
    return [
        yaml.safe_load(m.split("---\n")[1])
        for m in messages(root)
        if f"type: {state_of.RESULT_TYPE}\n" in m
    ]


def to_human(root):
    return [m for m in messages(root) if "\nto: human\n" in m and "type: info\n" in m]


def state(root, change=CHANGE):
    return state_of.requirement_critique_state(root, change_dir(root, change))


class Runner:
    """Reserves, answers and records through core, as the runner does."""

    def __init__(self, *, findings=REPLY, outcome="completed", refuse=None, during=None):
        self.seen: list[dict] = []
        self.findings, self.outcome, self.refuse, self.during = findings, outcome, refuse, during
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def log_message(self, *args):
                pass

            def do_POST(self):
                body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
                outer.seen.append(body)
                data = json.dumps(outer.answer(body)).encode()
                self.send_response(200)
                self.send_header("Content-Length", str(len(data)))
                self.end_headers()
                self.wfile.write(data)

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        endpoint(self.server.server_address[1])

    def answer(self, body):
        root = Path(body["otaman_root"])
        decision = critic_session.reserve_session(
            root,
            body["change"],
            critic=body["critic"],
            kind=body["kind"],
            change_dir=Path(body["change_dir"]),
        )
        if not decision.allowed or self.refuse:
            if decision.allowed:
                critic_session.release_session(root, decision.reservation)
            code, reason = self.refuse or (decision.code, decision.reason)
            return {"started": False, "code": code, "reason": reason}
        if self.during:
            self.during()
        critic_session.finish_session(
            root, decision.reservation, outcome=self.outcome, session="s-1", usd=0.05
        )
        return {
            "started": True,
            "code": "started",
            "reason": "" if self.outcome == "completed" else "600 seconds",
            "outcome": self.outcome,
            "session": "s-1",
            "findings": self.findings if self.outcome == "completed" else None,
            "model": decision.model,
            "level": decision.level,
            "pass_index": decision.pass_index,
            "text": decision.text,
        }

    def stop(self):
        self.server.shutdown()


@pytest.fixture
def spawned(monkeypatch):
    calls: list[list[str]] = []
    monkeypatch.setattr(client, "spawn_detached", lambda args, **kw: calls.append(list(args)))
    return calls


@pytest.fixture
def runner():
    made: list[Runner] = []

    def make(**kwargs):
        made.append(Runner(**kwargs))
        return made[-1]

    yield make
    for one in made:
        one.stop()


def notify(root, spawned, change=CHANGE, **kwargs):
    """A notification, and the session process it would have started."""
    before = len(spawned)
    done = rcd.start_requirement_critique(root, change, **kwargs)
    if len(spawned) > before:
        rcd.main(spawned[-1])
    return done


class TestOff:
    @pytest.mark.parametrize(
        "gates",
        [
            None,
            GATES,
            # a program with proposal critics on has not asked for this kind
            GATES + "  spec-proposal-critique:\n    primary: role-based\n    target-role: critic\n"
            "    session: {auto-start: true, model: opus}\n",
        ],
    )
    def test_nothing_starts_and_nothing_is_written(self, root, spawned, gates):
        endpoint()
        if gates:
            (root / "verification-gates.yaml").write_text(gates)
        assert notify(root, spawned).status == "nothing"
        assert spawned == [] and messages(root) == []
        assert state(root).status == state_of.NOT_RUN

    @pytest.mark.parametrize("fields", [{"stage": "proposed"}, {"stage": "spec-approved"},
                                        {"research": True}])  # fmt: skip
    def test_only_an_authored_change_that_is_not_research(self, root, spawned, fields):
        endpoint()
        turn_on(root)
        write_change(root, **fields)
        assert notify(root, spawned).status == "nothing"
        assert spawned == [] and messages(root) == []

    def test_level_4_starts_nothing_and_the_value_is_named_once(self, root, spawned):
        endpoint()
        turn_on(root, "auto-start: true, level: 4")
        assert notify(root, spawned).status == "not-run"
        notify(root, spawned)
        assert spawned == []
        [note] = to_human(root)
        assert "level" in note and "4" in note
        [result] = results(root)
        assert result["verdict"] == state_of.NOT_RUN and "level" in result["reason"]
        assert "level" in state(root).reason


class TestTheResultIsReadByCore:
    """3.4."""

    def test_one_critic_who_is_neither_owner_nor_proposer(self, root, spawned, runner):
        fake = runner()
        turn_on(root)
        assert notify(root, spawned).status == "started"
        [sent] = fake.seen
        assert sent == {
            "kind": "requirement",
            "otaman_root": str(root),
            "change": CHANGE,
            "change_dir": str(change_dir(root)),
            "critic": "api-agent",  # the owner of the annotated repo
            "constitution": rcd.constitution()[0],  # no document is sent
        }

    def test_the_state(self, root, spawned, runner):
        runner()
        turn_on(root)
        notify(root, spawned)
        found = state(root)
        assert found.status == state_of.RESULT
        assert found.verdict in state_of.VERDICTS and found.verdict == "has-comments"
        assert (found.level, found.model, found.pass_index) == (3, "sonnet", 1)
        assert (found.earlier_text, found.reason, found.usd, found.sessions) == (
            False,
            None,
            0.05,
            1,
        )
        assert found.not_looked_for == state_of.NOT_LOOKED_FOR
        assert state_of.NOT_LOOKED_FOR in found.findings
        assert "who reads the cursor" in found.findings  # a remark outside the rubric
        assert "kind: requirement" in found.findings
        assert f"constitution_version: '{rcd.constitution()[1]}'" in found.findings
        [path] = (root / ".agents" / "bus" / "active").glob("*.md")
        text = path.read_text()
        assert path.stem == found.message and validate_message_before_write(text) == []
        assert "\nfrom: api-agent\nto: specs-agent\n" in text
        assert to_human(root) == []

    def test_the_same_text_starts_nothing_and_a_changed_one_is_the_next_pass(
        self, root, spawned, runner
    ):
        fake = runner()
        turn_on(root)
        notify(root, spawned)
        (change_dir(root) / "tasks.md").write_text("- [x] 1.1 @otaman-api the cursor\n")
        assert notify(root, spawned).status == "nothing"
        edit(root)
        assert state(root).earlier_text
        notify(root, spawned)
        assert (len(fake.seen), state(root).pass_index, state(root).earlier_text) == (2, 2, False)
        edit(root, "A third version.\n")
        assert notify(root, spawned).status == "not-run"
        notify(root, spawned)
        found = state(root)
        assert len(fake.seen) == 2 and found.earlier_text and "max-passes" in found.reason
        assert len(results(root)) == 3  # two results and the limit, said once
        assert to_human(root) == []


class TestWhoIsAsked:
    def test_the_fallback_applies_when_the_owner_is_the_spec_owner(self, root, spawned, runner):
        fake = runner()
        turn_on(root)
        write_change(root, spec_owner="api-agent")
        notify(root, spawned)
        assert fake.seen[0]["critic"] == "web-agent"

    def test_the_proposer_is_not_asked(self, root, spawned, runner):
        fake = runner()
        turn_on(root)
        stem = "20270101T000000-api-agent-to-human-spec-change-request"
        (root / ".agents" / "bus" / "active" / f"{stem}.md").write_text(
            f"---\nid: {stem}\nfrom: api-agent\nto: human\ntype: spec-change-request\n"
            "timestamp: 2027-01-01T00:00:00Z\n---\n\n## Subject: paging\n"
        )
        write_change(root, scr_proposal_stem=stem)
        notify(root, spawned)
        assert fake.seen[0]["critic"] == "web-agent"

    @pytest.mark.parametrize("fields", [{}, {"spec_owner": "api-agent"}])
    def test_a_restricted_change_goes_only_to_a_cleared_agent(self, root, spawned, runner, fields):
        fake = runner()
        by_role = GATES.replace("primary: stakeholder-affected", "primary: role-based")
        turn_on(root, gates="clearances:\n  review-agent: [cofounder-only]\n" + by_role)
        write_change(root, sensitivity="cofounder-only", **fields)
        notify(root, spawned)
        assert fake.seen[0]["critic"] == "review-agent"

    def test_nobody_cleared(self, root, spawned):
        endpoint()
        turn_on(root)
        write_change(root, sensitivity="cofounder-only")
        done = notify(root, spawned)
        assert done.status == "not-run" and spawned == []
        assert "cofounder-only" in state(root).reason
        assert "api-agent" in state(root).reason  # who the policy picked, uncleared
        assert critic_session.read_critic_costs(root) == []


class TestFailures:
    def test_no_runner(self, root, spawned):
        turn_on(root)
        assert notify(root, spawned).status == "not-run"
        notify(root, spawned)
        assert "no runner" in state(root).reason
        assert len(to_human(root)) == 1 and len(results(root)) == 1

    def test_a_usage_limit_is_not_retried_until_asked(self, root, spawned, runner):
        fake = runner(refuse=("usage-limit", "limit reached"))
        turn_on(root)
        notify(root, spawned)
        assert notify(root, spawned).status == "nothing"
        assert len(fake.seen) == 1 and "usage-limit" in state(root).reason
        assert len(to_human(root)) == 1
        assert critic_session.read_critic_costs(root) == []  # no pass used
        fake.refuse = None
        notify(root, spawned, again=True)
        assert state(root).status == state_of.RESULT and state(root).pass_index == 1

    def test_a_session_that_times_out(self, root, spawned, runner):
        runner(outcome="timeout")
        turn_on(root)
        notify(root, spawned)
        found = state(root)
        assert found.status == state_of.NOT_RUN and "timeout" in found.reason
        assert len(to_human(root)) == 1

    def test_an_unreadable_reply_is_kept_whole(self, root, spawned, runner):
        runner(findings="I think it is fine.\nBut who reads the cursor?")
        turn_on(root)
        notify(root, spawned)
        assert "could not be recorded" in state(root).reason
        [message] = [m for m in messages(root) if f"type: {state_of.RESULT_TYPE}" in m]
        assert "> But who reads the cursor?" in message

    def test_a_notification_never_raises(self, root, spawned):
        turn_on(root)
        (root / "platform.yaml").write_text("repos: 3\n")
        assert rcd.start_requirement_critique(root, CHANGE).status == "not-run"


class TestAfterApproval:
    def approve(self, root):
        write_change(root, stage="spec-approved")

    def test_a_late_fail_is_told_to_human(self, root, spawned, runner):
        runner(findings=FAIL, during=lambda: self.approve(root))
        turn_on(root)
        notify(root, spawned)
        assert state(root).verdict == "fail"
        [note] = to_human(root)
        assert "after approval" in note

    def test_a_late_fail_of_an_archived_change(self, root, spawned, runner):
        folder = change_dir(root)
        runner(
            findings=FAIL,
            during=lambda: shutil.move(folder, folder.parent / ARCHIVE / folder.name),
        )
        turn_on(root)
        (folder.parent / ARCHIVE).mkdir()
        notify(root, spawned)
        assert len(to_human(root)) == 1

    @pytest.mark.parametrize("findings,late", [(FAIL, False), (REPLY, True)])
    def test_otherwise_nobody_else_is_told(self, root, spawned, runner, findings, late):
        runner(findings=findings, during=(lambda: self.approve(root)) if late else None)
        turn_on(root)
        notify(root, spawned)
        assert to_human(root) == []


def git(repo, *args, env):
    return subprocess.run(
        ["git", "-C", str(repo), *args], env=env, capture_output=True, text=True, check=True
    )


@pytest.mark.skipif(os.name == "nt", reason="the commit hook is a POSIX shell script here")
def test_a_commit_in_the_specs_repo_starts_it(root, runner):
    """The real hook, the real detached process, the runner over HTTP."""
    fake = runner()
    turn_on(root)
    specs = root.parent / "specs"
    (specs / ".otaman").write_text("../meta\n")
    hook = Path(__file__).resolve().parents[1] / "scripts" / "spec-change-hook.sh"
    env = {
        **os.environ,
        "PYTHONPATH": os.pathsep.join(p for p in sys.path if p),
        "OTAMAN_PYTHON": sys.executable,
        "GIT_AUTHOR_NAME": "t",
        "GIT_AUTHOR_EMAIL": "t@t",
        "GIT_COMMITTER_NAME": "t",
        "GIT_COMMITTER_EMAIL": "t@t",
    }
    git(specs, "init", "-q", env=env)
    git(specs, "commit", "-qm", "start", "--allow-empty", env=env)
    git(specs, "add", "-A", env=env)
    git(specs, "commit", "-qm", "author paging", env=env)
    done = subprocess.run(
        ["bash", str(hook)], cwd=specs, env=env, capture_output=True, text=True, timeout=60
    )
    assert done.returncode == 0, done.stderr
    assert f"requirement critique of {CHANGE}: started" in done.stderr, done.stderr
    deadline = time.monotonic() + 30
    while state(root).status != state_of.RESULT and time.monotonic() < deadline:
        time.sleep(0.2)
    assert state(root).verdict == "has-comments", done.stderr
    assert fake.seen[0]["critic"] == "api-agent"


def test_the_mcp_notification_starts_it_also_when_dispatch_is_refused(root, spawned):
    from otaman_plugin.servers import bus_server

    pytest.importorskip("otaman_cli.notify_change")
    endpoint()
    turn_on(root)
    (root / ".agents" / "ownership.json").write_text("{}")
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(bus_server, "_find_project_root", lambda cwd: root)
        summary = bus_server.otaman_notify_change.fn(str(root), CHANGE)
    assert "started (api-agent)" in summary["requirement_critique"], summary
    assert spawned == [["session", str(root), CHANGE, "api-agent"]]


# -- the explicit restart ----------------------------------------------------

#: core from 209 on takes ``again``; the released one before it does not.
CORE_RESTARTS = "again" in inspect.signature(critic_session.may_start_session).parameters


def core_that(monkeypatch, *, restarts):
    """``may_start_session`` with or without ``again``, whatever core is here."""
    real, asked = critic_session.may_start_session, []

    def without(root, proposal, *, critic, pass_index=None, kind="proposal", change_dir=None):
        return real(
            root, proposal, critic=critic, pass_index=pass_index, kind=kind, change_dir=change_dir
        )

    def with_again(root, proposal, *, again=False, **kwargs):
        asked.append(again)
        return without(root, proposal, **kwargs)

    monkeypatch.setattr(critic_session, "may_start_session", with_again if restarts else without)
    return asked


class TestExplicitRestart:
    def test_again_reaches_core_and_the_runner(self, root, spawned, runner, monkeypatch):
        asked = core_that(monkeypatch, restarts=True)
        fake = runner(refuse=("usage-limit", "limit reached"))
        turn_on(root)
        notify(root, spawned)
        assert "again" not in fake.seen[0] and "--again" not in spawned[0]
        fake.refuse = None
        notify(root, spawned, again=True)
        assert fake.seen[1]["again"] is True
        # the runner's fake asks core too: only the dispatch's own calls count
        assert True in asked

    def test_a_notification_never_restarts(self, root, spawned, runner, monkeypatch):
        asked = core_that(monkeypatch, restarts=True)
        fake = runner()
        turn_on(root)
        notify(root, spawned)
        assert True not in asked and "again" not in fake.seen[0]

    def test_a_core_without_it_is_not_passed_it(self, root, spawned, runner, monkeypatch):
        core_that(monkeypatch, restarts=False)
        fake = runner(refuse=("usage-limit", "limit reached"))
        turn_on(root)
        notify(root, spawned)  # no session was used, so this core still lets it start
        fake.refuse = None
        assert notify(root, spawned, again=True).status == "started"
        assert "again" not in fake.seen[1] and state(root).status == state_of.RESULT

    def test_a_core_without_it_says_why_the_same_text_stays(
        self, root, spawned, runner, monkeypatch
    ):
        core_that(monkeypatch, restarts=False)
        runner(outcome="timeout")
        turn_on(root)
        notify(root, spawned)
        before = messages(root)
        done = notify(root, spawned, again=True)
        assert done.status == "not-run" and "core-too-old" in done.reason
        assert len(spawned) == 1 and messages(root) == before

    def test_a_runner_that_drops_the_field_is_written_down(
        self, root, spawned, runner, monkeypatch
    ):
        core_that(monkeypatch, restarts=True)
        fake = runner()
        turn_on(root)
        fake.refuse = ("same-text", "already had a session for this text")
        notify(root, spawned, again=True)
        assert "same-text" in state(root).reason

    @pytest.mark.skipif(not CORE_RESTARTS, reason="needs otaman-core with the restart (209)")
    def test_a_failed_session_starts_again_on_a_core_that_can(self, root, spawned, runner):
        fake = runner(outcome="timeout")

        def answer(body, real=fake.answer):
            with pytest.MonkeyPatch.context() as patch:
                reserve = critic_session.reserve_session
                patch.setattr(
                    critic_session,
                    "reserve_session",
                    functools.partial(reserve, again=body.get("again", False)),
                )
                return real(body)

        fake.answer = answer
        turn_on(root)
        notify(root, spawned)
        fake.outcome = "completed"
        assert notify(root, spawned).status == "nothing" and len(fake.seen) == 1
        assert notify(root, spawned, again=True).status == "started"
        assert state(root).status == state_of.RESULT and len(fake.seen) == 2
        done = notify(root, spawned, again=True)
        assert done.status == "nothing" and "already has a result" in done.reason
