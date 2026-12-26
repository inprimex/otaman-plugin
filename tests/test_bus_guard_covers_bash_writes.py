"""The bus-message guard sees a heredoc write, not only Write/Edit.

THE GAP, measured by core-agent (20261226T125058) and narrowed by cli-agent
(20261226T130632) to two hooks rather than three:

    PreToolUse  Write|Edit   check-ownership.sh  check-blocked.sh  check-bus-message.sh
    PreToolUse  Bash         check-ownership.sh  check-destructive-op.sh

`check-ownership.sh` was registered under BOTH matchers, so ownership was never
bypassable. `check-bus-message.sh` was Write|Edit-only — and every agent in this
fleet runs under a prefer-Bash-for-edits instruction, so the validator guarded
the route nobody takes. That is the shape this repo found four times in one
week: the guard covers the context that was already being careful.

`check-blocked.sh` is deliberately NOT fixed here. Whether it is a hard control
(and so must cover Bash) or advisory is an open decision with the human
(20261210T151130), and widening a guard the human has not yet scoped would
answer their question by shipping.

SCOPE IS DELIBERATELY NARROW. Only a heredoc redirect is read, matching the
house pattern `check-ownership.sh` set — "not all Bash writes can be detected
statically" — and matching cli-agent's 2026-12-25 lesson twice paid: a
derivation shorter than the truth is indistinguishable from a correct one, so
the limit is documented rather than implied. A `python - <<PY` that writes the
file itself still passes, and that is stated, not hidden.
"""

from __future__ import annotations

import json
import os
import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "check_bus_message.py"
HOOKS_JSON = REPO / "hooks" / "hooks.json"

VALID = (
    "---\n"
    "id: 20261226T140000-plugin-agent-to-human-probe\n"
    "from: plugin-agent\n"
    "to: human\n"
    "priority: normal\n"
    "type: info\n"
    "timestamp: 2026-12-26T14:00:00+00:00\n"
    "status: pending\n"
    "---\n\n"
    "## Subject: probe\n\nbody\n"
)
#: Missing every required field except `from`, and no `## Subject:` line.
INVALID = "---\nfrom: plugin-agent\n---\n\nno subject line\n"


@pytest.fixture
def bus_path(tmp_path):
    d = tmp_path / ".agents" / "bus" / "active"
    d.mkdir(parents=True)
    return str(d / "20261226T140000-plugin-agent-to-human-probe.md")


def run(payload: dict) -> tuple[int, str]:
    env = {**os.environ, "PYTHONPATH": str(REPO.parent / "otaman-core" / "src")}
    r = subprocess.run(
        [sys.executable, str(SCRIPT)],
        input=json.dumps(payload),
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )
    return r.returncode, r.stdout


def heredoc(path: str, body: str) -> dict:
    cmd = f"cat > {path} <<'EOF'\n{body.rstrip()}\nEOF"
    return {"tool_name": "Bash", "tool_input": {"command": cmd}}


class TestTheBashRouteIsNowCovered:
    def test_an_invalid_heredoc_write_is_DENIED(self, bus_path):
        rc, out = run(heredoc(bus_path, INVALID))
        assert rc == 0, "the hook contract is deny-via-stdout, never exit 2 (issue #73)"
        assert "deny" in out, out

    def test_the_denial_names_what_is_wrong(self, bus_path):
        _, out = run(heredoc(bus_path, INVALID))
        assert "Subject" in out or "required field" in out, out

    def test_a_valid_heredoc_write_is_allowed(self, bus_path):
        rc, out = run(heredoc(bus_path, VALID))
        assert rc == 0
        assert "deny" not in out, out

    def test_append_redirect_is_also_read(self, bus_path):
        payload = {
            "tool_name": "Bash",
            "tool_input": {"command": f"cat >> {bus_path} <<'EOF'\n{INVALID.rstrip()}\nEOF"},
        }
        _, out = run(payload)
        assert "deny" in out


class TestItDoesNotOverreach:
    def test_a_heredoc_to_a_NON_bus_path_is_ignored(self, tmp_path):
        rc, out = run(heredoc(str(tmp_path / "notes.md"), INVALID))
        assert rc == 0
        assert "deny" not in out

    def test_an_ordinary_command_is_ignored(self):
        rc, out = run({"tool_name": "Bash", "tool_input": {"command": "git status --short"}})
        assert rc == 0
        assert "deny" not in out

    def test_a_bus_PATH_mentioned_without_a_write_is_ignored(self, bus_path):
        """Reading or grepping a bus file must not be mistaken for writing one."""
        rc, out = run({"tool_name": "Bash", "tool_input": {"command": f"grep -c from: {bus_path}"}})
        assert rc == 0
        assert "deny" not in out


class TestTheLimitIsDocumentedNotHidden:
    def test_a_python_heredoc_that_writes_the_file_still_passes(self, bus_path):
        """The honest boundary. `check-ownership.sh` set this precedent — extract
        what is statically readable, allow what is not. Asserted so the gap is a
        decision with a test on it rather than an assumption."""
        cmd = f"python3 - <<'PY'\nopen({bus_path!r}, 'w').write('garbage')\nPY"
        rc, out = run({"tool_name": "Bash", "tool_input": {"command": cmd}})
        assert rc == 0
        assert "deny" not in out, "if this ever denies, widen the docstring's claim too"

    def test_the_narrow_scope_is_stated_in_the_source(self):
        src = SCRIPT.read_text(encoding="utf-8")
        assert "heredoc" in src.lower()
        assert "statically" in src or "cannot" in src


class TestTheWriteEditRouteIsUnchanged:
    def test_an_invalid_Write_is_still_denied(self, bus_path):
        payload = {"tool_name": "Write", "tool_input": {"file_path": bus_path, "content": INVALID}}
        rc, out = run(payload)
        assert rc == 0
        assert "deny" in out

    def test_a_valid_Write_is_still_allowed(self, bus_path):
        payload = {"tool_name": "Write", "tool_input": {"file_path": bus_path, "content": VALID}}
        rc, out = run(payload)
        assert "deny" not in out


class TestTheRegistrationMatchesTheCapability:
    def _pre(self):
        return json.loads(HOOKS_JSON.read_text(encoding="utf-8"))["hooks"]["PreToolUse"]

    def _matchers_for(self, name: str) -> set[str]:
        return {
            e.get("matcher", "")
            for e in self._pre()
            for h in e.get("hooks", [])
            if name in h.get("command", "")
        }

    def test_check_bus_message_is_registered_under_Bash(self):
        """The code change is useless unwired — this is the half that was missing."""
        assert "Bash" in self._matchers_for("check-bus-message.sh")

    def test_it_is_still_registered_for_Write_and_Edit(self):
        assert "Write|Edit" in self._matchers_for("check-bus-message.sh")

    def test_ownership_remains_on_both(self):
        """core-agent's retraction: this one was never bypassable. Keep it that way."""
        m = self._matchers_for("check-ownership.sh")
        assert "Bash" in m and "Write|Edit" in m

    def test_check_blocked_is_deliberately_still_write_edit_only(self):
        """NOT an oversight. Whether the proposal-pending guard is a hard control
        or advisory is an open human decision (20261210T151130); widening it here
        would answer that question by shipping. If the human rules "hard
        control", this test changes in the same commit as the matcher."""
        assert self._matchers_for("check-blocked.sh") == {"Write|Edit"}
