"""The write guards on Windows, where one directory has several spellings.

The guards compare path prefixes. `C:\\x`, `C:/x`, `/c/x`, `/tmp/x` (for %TEMP%)
and any letter case name the same directory there, so comparing raw strings let
a write into another agent's repo through. The PowerShell tool was not covered
by any guard.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path

import pytest
from _hook_env import hook_path

REPO = Path(__file__).resolve().parent.parent
BASH = shutil.which("bash") or "bash"
OWNERSHIP = REPO / "scripts" / "check-ownership.sh"
DESTRUCTIVE = REPO / "scripts" / "check-destructive-op.sh"

windows_only = pytest.mark.skipif(os.name != "nt", reason="these spellings exist only on Windows")


@pytest.fixture
def base(tmp_path):
    root = tmp_path / "proj"
    (root / ".agents").mkdir(parents=True)
    for name in ("mine", "theirs", "theirs2"):
        (tmp_path / name / "src").mkdir(parents=True)
    (root / "platform.yaml").write_text("project: test\n", encoding="utf-8")
    (root / ".otaman").write_text(".\nagent: me-agent\n", encoding="utf-8")
    repos = [
        {"name": "mine", "path": "../mine", "owner": "me-agent"},
        {"name": "theirs", "path": "../theirs", "owner": "other-agent"},
    ]
    (root / ".agents" / "ownership.json").write_text(
        json.dumps({"repos": repos}, indent=2), encoding="utf-8"
    )
    return tmp_path


def decide(hook: Path, base: Path, stub: Path, tool: str, **tool_input) -> str:
    proc = subprocess.run(
        [BASH, hook.as_posix()],
        input=json.dumps({"tool_name": tool, "tool_input": tool_input}),
        capture_output=True,
        text=True,
        timeout=30,
        cwd=base / "proj",
        env={"PATH": hook_path(stub), "HOME": str(base)},
    )
    assert proc.returncode == 0, proc.stderr
    if not proc.stdout.strip():
        assert not proc.stderr.strip(), proc.stderr
        return "allow"
    return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]


class TestEditPaths:
    def test_a_file_in_a_folder_that_does_not_exist_yet(self, base, otaman_stub_bin):
        target = base / "theirs" / "new" / "deep" / "x.py"
        assert decide(OWNERSHIP, base, otaman_stub_bin, "Write", file_path=str(target)) == "deny"

    @pytest.mark.parametrize("rel", ["mine/src/x.py", "mine/new/x.py", "theirs2/src/x.py"])
    def test_own_and_unowned_paths_stay_writable(self, base, otaman_stub_bin, rel):
        target = str(base.joinpath(*rel.split("/")))
        assert decide(OWNERSHIP, base, otaman_stub_bin, "Write", file_path=target) == "allow"

    @windows_only
    @pytest.mark.parametrize(
        "spell",
        [
            pytest.param(str, id="backslashes"),
            pytest.param(lambda p: p.as_posix(), id="slashes"),
            pytest.param(lambda p: str(p).upper(), id="upper-case"),
            pytest.param(lambda p: str(p).lower(), id="lower-case"),
            pytest.param(lambda p: str(p.parents[2] / "mine/no/../../theirs/x.py"), id="dotdot"),
        ],
    )
    def test_every_spelling_is_refused(self, base, otaman_stub_bin, spell):
        target = spell(base / "theirs" / "src" / "x.py")
        assert decide(OWNERSHIP, base, otaman_stub_bin, "Edit", file_path=target) == "deny"


@windows_only
class TestPowerShellTool:
    @pytest.mark.parametrize(
        ("command", "want"),
        [
            (r"Set-Content {b}\theirs\x.py a", "deny"),
            (r'"hi" | Set-Content -Encoding utf8 -Path "{b}\theirs\x.py"', "deny"),
            (r"""echo "a b" > '{b}\theirs\x.py'""", "deny"),
            (r"Get-Date | Out-File ..\theirs\x.txt", "deny"),
            ("Get-Date\nRemove-Item -Recurse {b}\\theirs\\src", "deny"),
            (r"Set-Content {b}\mine\x.py '{b}\theirs\x.py'", "allow"),
            (r"Get-Content {b}\theirs\x.py 2>&1 | Select-Object -First 3", "allow"),
            (r"git status 2>$null", "allow"),
        ],
    )
    def test_ownership(self, base, otaman_stub_bin, command, want):
        command = command.replace("{b}", str(base))
        assert decide(OWNERSHIP, base, otaman_stub_bin, "PowerShell", command=command) == want


class TestDestructiveGuard:
    @pytest.mark.parametrize(
        ("command", "want"), [("git push --force", "ask"), ("git status", "allow")]
    )
    def test_covers_the_powershell_tool(self, base, otaman_stub_bin, command, want):
        assert decide(DESTRUCTIVE, base, otaman_stub_bin, "PowerShell", command=command) == want

    def test_local_patterns_saved_with_windows_line_endings(self, base, otaman_stub_bin):
        folder = base / "proj" / ".claude"
        folder.mkdir()
        (folder / "destructive-op-patterns.local").write_bytes(b"merge:make deploy\r\n")
        assert decide(DESTRUCTIVE, base, otaman_stub_bin, "Bash", command="make deploy") == "ask"


def test_hooks_json_runs_both_guards_for_powershell():
    entries = json.loads((REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"))
    commands = " ".join(
        hook["command"]
        for entry in entries["hooks"]["PreToolUse"]
        if "PowerShell" in entry.get("matcher", "").split("|")
        for hook in entry["hooks"]
    )
    assert "check-ownership.sh" in commands
    assert "check-destructive-op.sh" in commands
