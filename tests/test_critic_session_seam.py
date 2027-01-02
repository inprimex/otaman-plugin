"""spec-proposal-constitutional-gate 1.9: the plugin against the runner's own code.

The request and the reply are the real ones: the dispatcher, run as the command
it runs as, the runner's HTTP handler and critic service, and core's settings and
cost record. Only the model is replaced, by a harness script that speaks its
``stream-json``. Skipped when no sibling otaman-runner has critic sessions.
"""

from __future__ import annotations

import os
import subprocess
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import test_critic_sessions as unit

from otaman_plugin import critic_session_client as client
from otaman_plugin import spec_critique_dispatch as scd

REPO = Path(__file__).resolve().parent.parent
RUNNER_SRC = REPO.parent / "otaman-runner" / "src"

if os.name == "nt" or not (RUNNER_SRC / "otaman_runner" / "critic.py").is_file():
    pytest.skip(
        "needs a sibling otaman-runner with critic sessions; CI has none (the repo is "
        "private), so this runs at the gate on a server with the checkout",
        allow_module_level=True,
    )
sys.path.insert(0, str(RUNNER_SRC))

from otaman_core.critic_session import read_critic_costs  # noqa: E402
from otaman_core.spec_gate import CRITIC_OUTCOMES  # noqa: E402
from otaman_runner import daemon as runner_daemon  # noqa: E402
from otaman_runner.auth import write_endpoint_file  # noqa: E402
from otaman_runner.platforms import PlatformRegistry  # noqa: E402

root = unit.root
layer, messages, propose = unit.layer, unit.messages, unit.propose
to_human, turn_on = unit.to_human, unit.turn_on

HARNESS = """#!{python}
import json, sys, time
from pathlib import Path
sys.stdin.read()
mode = Path({mode!r}).read_text().strip()
def say(**event):
    print(json.dumps(event), flush=True)
usage = {{"input_tokens": 10, "output_tokens": 5}}
say(type="system", subtype="init", tools=[], mcp_servers=[])
if mode == "timeout":
    time.sleep(60)
time.sleep(float(Path({delay!r}).read_text()))
if mode == "completed":
    say(type="result", subtype="success", is_error=False, result={reply!r},
        usage=usage, total_cost_usd=0.001)
elif mode == "usage-limit":
    say(type="result", subtype="success", is_error=True, api_error_status=429,
        result="usage limit reached", usage=usage, total_cost_usd=0.0)
    sys.exit(1)
else:
    say(type="result", subtype="error_during_execution", is_error=True, usage=usage)
    sys.exit(1)
"""


@pytest.fixture
def runner(root, tmp_path):
    """The runner's real handler for this program, with a scripted harness."""
    mode, delay = tmp_path / "mode", tmp_path / "delay"
    mode.write_text("completed")
    delay.write_text("0")
    harness = tmp_path / "claude"
    harness.write_text(
        HARNESS.format(python=sys.executable, mode=str(mode), delay=str(delay), reply=unit.REPLY)
    )
    harness.chmod(0o755)
    daemon = runner_daemon.RunnerDaemon(
        port=0,
        state_dir=tmp_path / "runner-state",
        endpoint_file=client.endpoint_path(),
        platform_registry=PlatformRegistry(platform_yaml=root / "platform.yaml"),
    )
    daemon.critics.binary = str(harness)
    daemon.critics.time_limit_s = 3.0
    server = ThreadingHTTPServer(("127.0.0.1", 0), runner_daemon._make_handler(daemon))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    write_endpoint_file(
        client.endpoint_path(), host="127.0.0.1", port=server.server_address[1], token=daemon.token
    )
    turn_on(root)

    class Runner:
        def set(self, name: str, seconds: float = 0) -> None:
            mode.write_text(name)
            delay.write_text(str(seconds))

    yield Runner()
    daemon.critics.stop()
    server.shutdown()


def wait_for(ready, seconds=30.0):
    deadline = time.monotonic() + seconds
    while not ready():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.1)


def test_filing_returns_first_and_the_result_arrives_after_the_caller_ended(root, runner):
    runner.set("completed", seconds=2)
    stem = propose(root)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    started = time.monotonic()
    done = subprocess.run(
        [sys.executable, "-m", "otaman_plugin.spec_critique_dispatch", "dispatch", str(root), stem],
        capture_output=True,
        text=True,
        env=env,
        timeout=60,
    )
    assert done.returncode == 0, done.stdout + done.stderr
    assert "critic: requested" in done.stdout
    assert messages(root, "*critique-result*.md") == [], "the caller waited for the sessions"
    assert time.monotonic() - started < 20

    def both_recorded():
        return len(scd.dispatch_critique(root, stem).layers) == 2 and set(
            layer(scd.dispatch_critique(root, stem), "ran")
        ) == {"repo-a-agent", "repo-b-agent"}

    wait_for(both_recorded)
    costs = read_critic_costs(root)
    assert {c.outcome for c in costs} == {"completed"}
    results = "".join(messages(root, "*critique-result*.md"))
    for cost in costs:
        assert f"session: {cost.session}" in results
    assert to_human(root) == []


@pytest.mark.parametrize("outcome", CRITIC_OUTCOMES)
def test_every_outcome_core_defines_is_handled(root, runner, outcome):
    runner.set(outcome)
    stem = propose(root, repos=1)
    report = scd.dispatch_critique(root, stem)  # spawns the real caller
    log = Path.home() / ".otaman" / "logs" / "critic-sessions.log"
    wait_for(lambda: "session-state:" in messages(root, "*critique-request*.md")[0])
    [cost] = read_critic_costs(root)
    assert cost.outcome == outcome, log.read_text()
    after = scd.dispatch_critique(root, stem)
    if outcome == "completed":
        wait_for(lambda: messages(root, "*critique-result*.md"))
        assert set(layer(after, "ran")) == set(report.critics)
    else:
        assert outcome in layer(after, "not-run")[report.critics[0]]
        wait_for(lambda: to_human(root))
        assert len(to_human(root)) == 1


def test_the_reply_carries_the_fields_the_plugin_reads(root, runner):
    endpoint = client.runner_endpoint()
    reply = client.start_session(
        endpoint,
        {
            "otaman_root": str(root),
            "proposal": propose(root),
            "critic": "repo-a-agent",
            "pass_index": 1,
            "proposal_text": "p",
            "constitution": "c",
        },
    )
    assert (reply.started, reply.code, reply.outcome) == (True, "started", "completed")
    assert reply.session and reply.findings == unit.REPLY and reply.record_error is None
    assert client.parse_findings(reply.findings)[1] == (5, "comment", "unverified")
    # The shape is the runner's own, not one written down here.
    from otaman_runner import critic

    read = set(client.Reply.__dataclass_fields__)
    if not hasattr(critic, "RequirementRequest"):  # a runner before requirement sessions
        read -= {"model", "level", "pass_index", "text"}
    assert read <= set(critic._result("x"))


def test_a_reservation_refused_for_the_stem_is_reported_with_core_s_reason(
    root, runner, monkeypatch
):
    """The request is broken between planning and the runner's reservation."""
    monkeypatch.setattr(client, "spawn_detached", lambda args: None)
    stem = propose(root, repos=1)
    report = scd.dispatch_critique(root, stem)
    path = root / ".agents" / "bus" / "active" / f"{stem}.md"
    text = path.read_text().replace("status: pending\n", "status: pending\nrevises: gone\n")
    path.write_text(text)
    scd.run_sessions(root, list(report.requests))
    [request] = messages(root, "*critique-request*.md")
    assert "not-run: bad-reference: 'gone' names no message" in request
    [note] = to_human(root)
    assert "names no message" in note and f"request: {stem}\n" in note
    assert read_critic_costs(root) == []
