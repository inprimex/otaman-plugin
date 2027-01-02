"""The hooks against the real otaman-bridge: its helpers and a local daemon.

CI does not check otaman-bridge out, so this runs only where it is installed
beside the plugin:

    uv run ... --with-editable <otaman-bridge checkout> pytest tests/

It needs a bridge that has ``otaman_bridge.wait_notify`` (session-watchdog 2.1).
The daemon uses the null transport: nothing leaves the machine.
"""

from __future__ import annotations

import json
import subprocess
import threading
import time
from datetime import datetime, timezone

import pytest
from posix_shell import BASH, NO_BASH_REASON
from test_waiting_hooks import REPO, World

pytest.importorskip("otaman_bridge.wait_notify", reason="needs otaman-bridge with wait_notify")

from otaman_bridge import afk  # noqa: E402
from otaman_bridge.core import InboundReply  # noqa: E402
from otaman_bridge.daemon import BridgeDaemon  # noqa: E402
from otaman_bridge.transports.null import NullTransport  # noqa: E402

pytestmark = pytest.mark.skipif(BASH is None, reason=NO_BASH_REASON)

ACCOUNT = "waittest"
SECRET = "rm -rf /very/secret/path"


class RealWorld(World):
    def __init__(self, tmp_path):
        super().__init__(tmp_path)
        self.env.update(
            OTAMAN_ACTIVE_ACCOUNT=ACCOUNT,
            OTAMAN_BRIDGE_DIR=str(tmp_path / "bridge"),
            OTAMAN_TEST_MODE="1",
            NO_PROXY="127.0.0.1",
        )
        afk.write_afk(
            self.root,
            afk.AfkState(enabled_at=datetime.now(timezone.utc), expires_at=None, source="manual"),
        )

    def run(self, hook, payload, **kw):
        # No fake bridge in front of the real one.
        kw["env"] = {"PYTHONPATH": "", **kw.get("env", {})}
        return super().run(hook, payload, **kw)


@pytest.fixture
def world(tmp_path):
    return RealWorld(tmp_path)


@pytest.fixture
def bridge(tmp_path):
    transport = NullTransport(allowlist={"*"})
    daemon = BridgeDaemon(
        account=ACCOUNT,
        transport=transport,
        endpoint_file=tmp_path / "bridge" / f"bridge-{ACCOUNT}.endpoint",
    )
    daemon.start()
    yield transport
    daemon.stop()


@pytest.mark.parametrize(
    ("task", "ends"), [(None, "idle"), ("3.1 the review", "working")], ids=["no-task", "task"]
)
def test_one_message_per_prompt_with_no_content(world, bridge, task, ends):
    if task:
        world.write_record(task=task)
    world.prompt()
    world.prompt()
    (info,) = bridge.sent_infos
    assert info.source_agent == "web-agent"
    assert "web-agent" in info.body and "permission" in info.body
    assert SECRET not in json.dumps(info.to_dict())
    assert world.record()["state"] == "waiting"
    world.goes_on()
    assert (world.record()["state"], world.record()["task"]) == (ends, task)


def test_the_usage_limit_is_sent_once(world, bridge):
    world.error()
    world.error()
    (info,) = bridge.sent_infos
    assert "usage limit" in info.body


def test_no_bridge_is_recorded_and_the_session_goes_on(world):
    world.prompt()
    assert world.record()["state"] == "waiting"
    assert "no bridge is running" in world.failure()["reason"]


def test_the_end_of_turn_question_is_sent(world, bridge):
    transcript = world.tmp / "t.jsonl"
    entry = {"type": "assistant", "message": {"content": [{"type": "text", "text": "Go on?"}]}}
    transcript.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    world.run(REPO / "hooks" / "stop-notify.sh", world.base("Stop"))
    (info,) = bridge.sent_infos
    assert "Go on?" in info.body


@pytest.mark.parametrize(
    ("action", "decision", "code"), [("reject", "deny", 2), ("approve", "allow", 0)]
)
def test_a_reply_from_the_phone_decides(world, bridge, action, decision, code):
    def reply():
        for _ in range(600):
            if bridge.sent_approvals:
                request = bridge.sent_approvals[0]
                bridge.push_reply(InboundReply(request.request_id, action, "tester"))
                return
            time.sleep(0.05)

    thread = threading.Thread(target=reply)
    thread.start()
    payload = world.base("PreToolUse", tool_name="Bash", tool_input={"command": "ls"})
    r = _run_raw(world, REPO / "hooks" / "bridge-approval.sh", payload)
    thread.join()
    assert r.returncode == code, r.stderr
    assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == decision


def _run_raw(world, hook, payload):
    return subprocess.run(
        [BASH, str(hook)],
        cwd=world.repo,
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        env={**world.env, "PYTHONPATH": "", "MAESTRO_BRIDGE_TIMEOUT": "20"},
    )
