"""session-watchdog 3.1-3.4: a session that waits for a human is recorded and reported.

The real hook scripts are run with hook input as Claude Code sends it, on a
program in a temporary folder with a temporary HOME. The message helper lives
in otaman-bridge and is stood in for by a throwaway ``otaman_bridge`` package;
``test_waiting_hooks_real_bridge.py`` runs the same hooks against the real one.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
import yaml
from posix_shell import BASH, NO_BASH_REASON

REPO = Path(__file__).resolve().parent.parent
SET = REPO / "hooks" / "waiting-set.sh"
CLEAR = REPO / "hooks" / "waiting-clear.sh"
HEARTBEAT = REPO / "hooks" / "status-heartbeat.sh"

pytestmark = pytest.mark.skipif(BASH is None, reason=NO_BASH_REASON)

PROMPTS = ["permission_prompt", "elicitation_dialog", "elicitation_url_dialog", "agent_needs_input"]
ERRORS = {
    "rate_limit": "usage limit",
    "authentication_failed": "failed sign-in",
    "oauth_org_not_allowed": "failed sign-in",
    "cloud_credential_error": "failed sign-in",
    "billing_error": "billing problem",
    "account_on_hold": "account on hold",
    "server_error": "server error",
}

# The fake helper records how it was called. It does so only under __main__,
# because the hook's interpreter probe imports it first.
HELPER = """
import json, os, pathlib, sys
if __name__ == "__main__":
    with open(os.environ["CALLS"], "a", encoding="utf-8") as fh:
        fh.write(json.dumps({"cwd": os.getcwd(), "stdin": sys.stdin.read(),
                             "agent": os.environ.get("OTAMAN_AGENT")}) + "\\n")
"""


class World:
    def __init__(self, tmp_path: Path):
        self.tmp = tmp_path
        # The program sits under HOME, as on a real machine: otaman-core rejects
        # a marker that leads outside it.
        self.home = tmp_path
        self.root = tmp_path / "program-meta"
        self.repo = tmp_path / "web-repo"
        self.calls = tmp_path / "calls.jsonl"
        for d in (self.root / ".agents", self.root / ".otaman", self.repo):
            d.mkdir(parents=True)
        (self.root / "platform.yaml").write_text("project: demo\n", encoding="utf-8")
        self.marker(agent="web-agent")
        self.bridge({"wait_notify": HELPER})
        shim = tmp_path / "bin"
        shim.mkdir()
        (shim / "python3").write_text(
            f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        (shim / "python3").chmod(0o755)
        env = {
            k: v
            for k, v in os.environ.items()
            if not k.startswith(("OTAMAN_", "MAESTRO_", "CLAUDE_"))
        }
        env.update(
            HOME=str(self.home),
            CALLS=str(self.calls),
            PATH=f"{shim}{os.pathsep}{env['PATH']}",
            CLAUDE_PROJECT_DIR=str(self.repo),
        )
        self.env = env

    def marker(self, agent: str | None) -> None:
        line = f"agent: {agent}\n" if agent else ""
        (self.repo / ".otaman").write_text(f"../program-meta\n{line}", encoding="utf-8")

    def bridge(self, modules: dict[str, str] | None) -> None:
        pkg = self.tmp / "fake-bridge" / "otaman_bridge"
        pkg.mkdir(parents=True, exist_ok=True)
        for old in pkg.glob("*.py"):
            old.unlink()
        init = "raise ImportError('no bridge')\n" if modules is None else ""
        (pkg / "__init__.py").write_text(init, encoding="utf-8")
        for name, body in (modules or {}).items():
            (pkg / f"{name}.py").write_text(body, encoding="utf-8")

    def afk(self, on: bool = True) -> None:
        path = self.root / ".otaman" / "afk"
        if on:
            path.write_text("source: manual\n", encoding="utf-8")
        else:
            path.unlink(missing_ok=True)

    def record(self, agent: str = "web-agent") -> dict | None:
        path = self.root / ".agents" / "status" / f"{agent}.yaml"
        if not path.is_file():
            return None
        return yaml.safe_load(path.read_text(encoding="utf-8"))

    def write_record(self, agent: str = "web-agent", **fields) -> Path:
        path = self.root / ".agents" / "status" / f"{agent}.yaml"
        path.parent.mkdir(parents=True, exist_ok=True)
        data = {
            "agent": agent,
            "state": "working",
            "task": "3.1 a long task name that yaml will fold onto a second line " * 2,
            "change": "session-watchdog",
            "outcome": None,
            "blocked_by": None,
            "since": "2026-01-01T00:00:00Z",
            "updated_at": "2026-01-01T00:00:00Z",
        }
        data.update(fields)
        path.write_text(yaml.safe_dump(data, sort_keys=False), encoding="utf-8")
        return path

    def run(self, hook: Path, payload: dict, *, env: dict | None = None, args=()):
        env = {**self.env, "PYTHONPATH": str(self.tmp / "fake-bridge"), **(env or {})}
        r = subprocess.run(
            [BASH, *args, str(hook)],
            cwd=self.repo,
            input=json.dumps(payload, separators=(",", ":")),
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
            env=env,
        )
        assert r.returncode == 0, r.stderr
        assert r.stdout == "", "a waiting hook says nothing to the model"
        return r

    def base(self, event: str, session: str = "sess-1", **extra) -> dict:
        return {
            "session_id": session,
            "transcript_path": str(self.tmp / "t.jsonl"),
            "cwd": str(self.repo),
            "hook_event_name": event,
            **extra,
        }

    def prompt(self, kind: str = "permission_prompt", session: str = "sess-1", **kw):
        payload = self.base(
            "Notification",
            session,
            prompt_id="p-1",
            notification_type=kind,
            message="Claude needs your permission",
        )
        return self.run(SET, payload, **kw)

    def error(self, kind: str = "rate_limit", session: str = "sess-1", **kw):
        return self.run(SET, self.base("StopFailure", session, error=kind), **kw)

    def goes_on(self, event: str = "PostToolUse", session: str = "sess-1", **extra):
        return self.run(CLEAR, self.base(event, session, **extra))

    def helper_calls(self) -> list[dict]:
        if not self.calls.is_file():
            return []
        return [json.loads(x) for x in self.calls.read_text(encoding="utf-8").splitlines()]

    def failure(self) -> dict | None:
        path = self.root / ".otaman" / "wait-notify-failure.json"
        return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else None


@pytest.fixture
def world(tmp_path):
    return World(tmp_path)


# --- 3.1 ----------------------------------------------------------------------


@pytest.mark.parametrize("kind", PROMPTS)
def test_a_prompt_is_recorded_as_waiting_and_keeps_the_work(world, kind):
    world.write_record()
    before = world.record()
    world.prompt(kind)
    after = world.record()
    assert (after["state"], after["blocked_by"]) == ("waiting", "human")
    assert (after["task"], after["change"]) == (before["task"], before["change"])
    assert after["since"] != before["since"]
    assert after["updated_at"] == after["since"]


def test_a_session_with_no_record_is_shown_waiting(world):
    world.prompt()
    rec = world.record()
    assert (rec["agent"], rec["state"], rec["blocked_by"]) == ("web-agent", "waiting", "human")
    assert rec["task"] is None


def test_idle_prompt_does_nothing(world):
    world.write_record()
    world.afk()
    world.prompt("idle_prompt")
    assert world.record()["state"] == "working"
    assert world.helper_calls() == []


def test_the_screen_message_is_not_written_to_the_record(world):
    world.write_record()
    world.prompt()
    text = (world.root / ".agents" / "status" / "web-agent.yaml").read_text()
    assert "permission" not in text


def test_presence_switched_off_writes_nothing(world):
    (world.root / "platform.yaml").write_text("project: demo\nagent_presence: false\n")
    world.prompt()
    assert world.record() is None


def test_afk_off_sends_nothing(world):
    world.prompt()
    assert world.helper_calls() == []


def test_afk_on_hands_the_input_to_the_helper_in_the_session_folder(world):
    world.afk()
    world.prompt()
    (call,) = world.helper_calls()
    assert json.loads(call["stdin"])["notification_type"] == "permission_prompt"
    assert os.path.samefile(call["cwd"], world.repo)
    assert call["agent"] == "web-agent"  # from the marker; the helper reads no marker


@pytest.mark.parametrize("modules", [None, {}], ids=["no-bridge", "bridge-without-module"])
def test_a_bridge_that_cannot_send_is_harmless_and_recorded(world, modules):
    world.bridge(modules)
    world.write_record()
    world.afk()
    world.prompt()
    assert world.record()["state"] == "waiting"
    failure = world.failure()
    assert failure["agent"] == "web-agent"
    assert failure["waiting_for"] == "a permission or an answer"
    assert "otaman_bridge.wait_notify" in failure["reason"]
    assert failure["failed_at"].endswith("+00:00")


def test_a_crashing_helper_does_not_fail_the_session(world):
    world.bridge({"wait_notify": "if __name__ == '__main__':\n    raise SystemExit(2)\n"})
    world.afk()
    world.prompt()
    assert world.record()["state"] == "waiting"


# --- who is waiting -----------------------------------------------------------


@pytest.mark.parametrize("how", ["env", "marker"])
def test_the_humans_console_session_is_skipped(world, how):
    world.afk()
    if how == "env":
        world.prompt(env={"OTAMAN_AGENT": "human"})
    else:
        world.marker(agent="human")
        world.prompt()
    assert not (world.root / ".agents" / "status").exists()
    assert world.helper_calls() == []


def test_launcher_and_runner_sessions_are_named_by_the_environment(world):
    world.marker(agent=None)
    world.prompt(env={"OTAMAN_AGENT": "runner-started-agent"})
    assert world.record("runner-started-agent")["state"] == "waiting"


def test_a_session_started_by_hand_is_named_by_repo_ownership(world):
    world.marker(agent=None)
    (world.root / "platform.yaml").write_text(
        "project: demo\nrepos:\n  - name: web-repo\n    path: ../web-repo\n    owner: owner-agent\n"
    )
    world.prompt()
    assert world.record("owner-agent")["state"] == "waiting"


def test_moving_to_another_folder_does_not_change_who_waits(world):
    other = world.tmp / "other-repo"
    other.mkdir()
    (other / ".otaman").write_text("../program-meta\nagent: other-agent\n")
    payload = world.base("Notification", notification_type="permission_prompt")
    payload["cwd"] = str(other)
    world.run(SET, payload)
    assert world.record("web-agent")["state"] == "waiting"
    assert world.record("other-agent") is None


def test_outside_a_program_nothing_happens(world):
    (world.repo / ".otaman").unlink()
    world.prompt()
    assert world.record() is None


# --- 3.2 ----------------------------------------------------------------------


@pytest.mark.parametrize(("kind", "reason"), ERRORS.items())
def test_an_account_or_service_error_is_recorded_with_its_kind(world, kind, reason):
    world.write_record()
    world.afk()
    world.error(kind)
    rec = world.record()
    assert (rec["state"], rec["blocked_by"], rec["reason"]) == ("waiting", "human", reason)
    assert rec["change"] == "session-watchdog"
    assert len(world.helper_calls()) == 1


@pytest.mark.parametrize("kind", ["invalid_request", "max_output_tokens", "unknown"])
def test_other_stop_failures_are_ignored(world, kind):
    world.write_record()
    world.afk()
    world.error(kind)
    assert world.record()["state"] == "working"
    assert world.helper_calls() == []


# --- 3.3 ----------------------------------------------------------------------


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure", "UserPromptSubmit"])
def test_going_on_sets_working_again(world, event):
    world.write_record()
    before = world.record()
    world.error()
    world.goes_on(event)
    after = world.record()
    assert (after["state"], after["blocked_by"]) == ("working", None)
    assert (after["task"], after["change"]) == (before["task"], before["change"])
    assert "reason" not in after


def test_the_hook_finds_its_files_when_run_without_a_slash(world):
    """As on Windows, where a backslash path has no `/` to cut at."""
    world.write_record()
    world.prompt()
    subprocess.run(
        [BASH, CLEAR.name],
        cwd=CLEAR.parent,
        input=json.dumps(world.base("PostToolUse")),
        text=True,
        timeout=60,
        env=world.env,
        check=True,
    )
    assert world.record()["state"] == "working"


def test_a_large_tool_result_is_handled(world):
    world.write_record()
    world.prompt()
    world.goes_on(tool_response="x" * 300_000)
    assert world.record()["state"] == "working"
    world.goes_on(tool_response="x" * 300_000)  # and again with nothing to do


def test_another_session_does_not_end_the_wait(world):
    world.write_record()
    world.prompt(session="sess-1")
    world.goes_on(session="sess-2")
    assert world.record()["state"] == "waiting"


def test_a_waiting_status_the_agent_set_is_kept(world):
    world.write_record(state="waiting", task="review of the API")
    world.goes_on()
    world.prompt()  # a prompt on top of it does not take it over
    world.goes_on()
    rec = world.record()
    assert (rec["state"], rec["task"], rec["blocked_by"]) == ("waiting", "review of the API", None)


def test_a_status_the_agent_sets_after_the_prompt_is_kept(world):
    world.write_record()
    world.prompt()
    world.write_record(state="waiting", task="review of the API")  # `otaman set-status`
    world.goes_on()
    assert world.record()["state"] == "waiting"
    assert list((world.home / ".otaman" / "waiting").iterdir()) == []


def test_without_a_wait_nothing_is_touched(world):
    path = world.write_record(state="idle", task=None)
    before = path.read_bytes()
    world.goes_on()
    assert path.read_bytes() == before


@pytest.mark.parametrize("someone_else_waits", [False, True])
def test_the_common_path_starts_no_process(world, someone_else_waits):
    """PostToolUse fires after every tool: no external command (PATH is empty)
    and no subshell (every traced line has the shell's own pid)."""
    if someone_else_waits:
        world.prompt(session="sess-other")
    empty = world.tmp / "empty"
    empty.mkdir()
    r = world.run(
        CLEAR,
        world.base("PostToolUse", tool_response="ok"),
        env={"PATH": str(empty), "PS4": "+${BASHPID:-$$} "},
        args=("-x",),
    )
    assert "command not found" not in r.stderr
    pids = {line.lstrip("+").split()[0] for line in r.stderr.splitlines() if line.startswith("+")}
    assert len(pids) == 1, r.stderr


def test_the_heartbeat_leaves_a_wait_alone(world):
    """It runs beside the clearing hook on UserPromptSubmit; rewriting the
    record it had read would put `waiting` back."""
    path = world.write_record(state="waiting", blocked_by="human")
    os.utime(path, (1, 1))
    before = path.read_bytes()
    world.run(HEARTBEAT, world.base("UserPromptSubmit"))
    assert path.read_bytes() == before


def test_the_record_stays_readable_by_the_status_command(world):
    from otaman_cli.status import FileStatusBackend, State

    world.write_record()
    world.error()
    waiting = FileStatusBackend(world.root).read("web-agent")
    assert (waiting.state, waiting.blocked_by) == (State.WAITING, "human")
    world.goes_on()
    assert FileStatusBackend(world.root).read("web-agent").state == State.WORKING


# --- wiring -------------------------------------------------------------------


def test_the_events_are_wired():
    hooks = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))["hooks"]

    def matchers(event: str, script: str) -> list[str]:
        return [
            group["matcher"]
            for group in hooks.get(event, [])
            for h in group["hooks"]
            if h["command"].endswith(f"/hooks/{script}")
        ]

    assert matchers("Notification", "waiting-set.sh") == ["|".join(PROMPTS)]
    assert matchers("StopFailure", "waiting-set.sh") == ["|".join(ERRORS)]
    for event in ("PostToolUse", "PostToolUseFailure", "UserPromptSubmit"):
        assert matchers(event, "waiting-clear.sh") == ["*"]


# --- 3.5 ----------------------------------------------------------------------


@pytest.mark.parametrize("event", ["PostToolUse", "PostToolUseFailure", "UserPromptSubmit"])
def test_a_wait_of_a_session_with_no_record_ends_idle(world, event):
    world.prompt()
    world.goes_on(event)
    rec = world.record()
    assert (rec["state"], rec["task"], rec["blocked_by"]) == ("idle", None, None)


@pytest.mark.parametrize("task", [None, ""], ids=["null", "empty"])
@pytest.mark.parametrize("state", ["idle", "working"])
def test_a_wait_that_began_with_no_task_ends_idle(world, state, task):
    world.write_record(state=state, task=task)
    world.prompt()
    assert world.record()["state"] == "waiting"
    world.goes_on()
    assert world.record()["state"] == "idle"


def test_an_error_wait_with_no_task_ends_idle_without_its_reason(world):
    world.write_record(state="idle", task=None, change=None)
    world.error()
    world.goes_on("UserPromptSubmit")
    rec = world.record()
    assert rec["state"] == "idle" and "reason" not in rec


@pytest.mark.parametrize("task", ["null", "~", "3.5"])
def test_a_task_that_only_looks_like_no_value_is_still_a_task(world, task):
    world.write_record(task=task)  # yaml quotes these
    world.prompt()
    world.goes_on()
    assert (world.record()["state"], world.record()["task"]) == ("working", task)
