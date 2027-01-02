"""critique-depth-by-mistake-level 3.2 and 3.4, against the runner's own code.

The dispatch, its detached process, the runner's HTTP handler and critic service,
and core's record and state are the real ones; only the model is a script that
speaks the harness's ``stream-json``. Skipped when no sibling otaman-runner has
requirement sessions.
"""

from __future__ import annotations

import os
import sys
import threading
import time
from http.server import ThreadingHTTPServer
from pathlib import Path

import pytest
import test_requirement_critique_dispatch as unit

from otaman_plugin import critic_session_client as client
from otaman_plugin import requirement_critique_dispatch as rcd

RUNNER_SRC = Path(__file__).resolve().parents[2] / "otaman-runner" / "src"
CRITIC = RUNNER_SRC / "otaman_runner" / "critic.py"

if os.name == "nt" or not (CRITIC.is_file() and "RequirementRequest" in CRITIC.read_text()):
    pytest.skip(
        "needs a sibling otaman-runner with requirement sessions; CI has none (the repo "
        "is private), so this runs at the gate on a server with the checkout",
        allow_module_level=True,
    )
sys.path.insert(0, str(RUNNER_SRC))

from otaman_core import requirement_critique as state_of  # noqa: E402
from otaman_core.critic_session import read_critic_costs  # noqa: E402
from otaman_runner import daemon as runner_daemon  # noqa: E402
from otaman_runner.auth import write_endpoint_file  # noqa: E402
from otaman_runner.platforms import PlatformRegistry  # noqa: E402

root = unit.root

HARNESS = """#!{python}
import json, sys
from pathlib import Path
Path({seen!r}).write_text(sys.stdin.read())
def say(**event):
    print(json.dumps(event), flush=True)
say(type="system", subtype="init", tools=[], mcp_servers=[])
say(type="result", subtype="success", is_error=False, result={reply!r},
    usage={{"input_tokens": 10, "output_tokens": 5}}, total_cost_usd=0.001)
"""


@pytest.fixture
def given(root, tmp_path):
    """The runner's real handler for this program. Yields what the model was sent."""
    seen = tmp_path / "given.txt"
    harness = tmp_path / "claude"
    harness.write_text(HARNESS.format(python=sys.executable, seen=str(seen), reply=unit.REPLY))
    harness.chmod(0o755)
    daemon = runner_daemon.RunnerDaemon(
        port=0,
        state_dir=tmp_path / "runner-state",
        endpoint_file=client.endpoint_path(),
        platform_registry=PlatformRegistry(platform_yaml=root / "platform.yaml"),
    )
    daemon.critics.binary = str(harness)
    server = ThreadingHTTPServer(("127.0.0.1", 0), runner_daemon._make_handler(daemon))
    threading.Thread(target=server.serve_forever, daemon=True).start()
    write_endpoint_file(
        client.endpoint_path(), host="127.0.0.1", port=server.server_address[1], token=daemon.token
    )
    unit.turn_on(root)
    yield seen
    daemon.critics.stop()
    server.shutdown()


def test_the_result_of_a_real_runner_session_is_read_by_core(root, given):
    done = rcd.start_requirement_critique(root, unit.CHANGE)  # spawns the real process
    assert done.status == "started", done.reason
    log = Path.home() / ".otaman" / "logs" / "critic-sessions.log"
    deadline = time.monotonic() + 30
    while unit.state(root).status != state_of.RESULT:
        assert time.monotonic() < deadline, log.read_text()
        time.sleep(0.1)
    found = unit.state(root)
    assert (found.verdict, found.level, found.model, found.pass_index) == (
        "has-comments",
        3,
        "sonnet",
        1,
    )
    assert not found.earlier_text and found.usd == 0.001
    [cost] = read_critic_costs(root)
    assert (cost.kind, cost.change, cost.critic) == ("requirement", unit.CHANGE, "api-agent")
    sent = given.read_text()
    assert "Requirement-Critique Constitution" in sent
    assert "The list SHALL page." in sent and 'path="specs/paging/spec.md"' in sent


RUNNER_RESTARTS = "again" in CRITIC.read_text()


@pytest.mark.skipif(
    not (unit.CORE_RESTARTS and RUNNER_RESTARTS),
    reason="needs otaman-core (209) and otaman-runner with the explicit restart",
)
def test_start_again_runs_a_failed_text_once_more(root, given, tmp_path):
    harness = tmp_path / "claude"
    answering = harness.read_text()
    # the harness dies after the session began: a pass is used and gives no result
    harness.write_text(answering.replace('say(type="result"', 'sys.exit(1)\nsay(type="result"'))
    rcd.start_requirement_critique(root, unit.CHANGE)
    deadline = time.monotonic() + 30
    while not any(cost.outcome for cost in read_critic_costs(root)):
        assert time.monotonic() < deadline, unit.state(root)
        time.sleep(0.1)
    harness.write_text(answering)
    assert rcd.start_requirement_critique(root, unit.CHANGE).status == "nothing"

    done = rcd.main(["start", str(root), unit.CHANGE, "--again"])
    assert done == 0
    while unit.state(root).status != state_of.RESULT:
        assert time.monotonic() < deadline + 30, unit.state(root)
        time.sleep(0.1)
    first, second = read_critic_costs(root)
    assert (first.outcome, second.outcome) == ("failed", "completed")


def test_documents_too_long_are_not_cut(root, given):
    unit.edit(root, "x" * 200_001)
    rcd.start_requirement_critique(root, unit.CHANGE)
    deadline = time.monotonic() + 30
    while "too-long" not in (unit.state(root).reason or ""):
        assert time.monotonic() < deadline, unit.state(root)
        time.sleep(0.1)
    assert read_critic_costs(root) == [] and not given.exists()
