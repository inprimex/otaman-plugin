"""The Bash guards read the whole command, and know what is quoted.

They used to stop at the first double quote, so anything after `-m "..."` was
invisible. Reading further without understanding quotes would be worse: a
commit message that names a dangerous command would halt an agent.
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


def decide(hook: str, cwd: Path, command: str, *stub: Path, ascii_json: bool = False) -> str:
    payload = {"tool_name": "Bash", "tool_input": {"command": command}}
    proc = subprocess.run(
        [BASH, (REPO / "scripts" / hook).as_posix()],
        input=json.dumps(payload, ensure_ascii=ascii_json).encode(),
        capture_output=True,
        timeout=30,
        cwd=cwd,
        env={"PATH": hook_path(*stub), "HOME": str(cwd.parent)},
    )
    assert proc.returncode == 0, proc.stderr
    assert not proc.stderr.strip(), proc.stderr
    if not proc.stdout.strip():
        return "allow"
    return json.loads(proc.stdout)["hookSpecificOutput"]["permissionDecision"]


ASKS = [
    'git commit -m "x" && git push --force',
    'git add "a b"\ngit push origin main',
    "git commit -F - <<'EOF'\ntext\nEOF\ngit push -f",
    'echo "$(gh repo delete a/b --yes)"',
    'git push origin "$(git branch --show-current)" --force',
    "git push \\\n  --force",
    "bash <<EOF\ngit push --force\nEOF",
    "# don't stop here\ngit push -f",
    "git push -qf",
    'echo "привіт — ok" && git push origin --delete old',
]
PASSES = [
    "git push --force-with-lease=topic:abc123 origin topic",
    'git commit -m "docs: git push --force is refused"',
    'git commit -m "one; git push --force" && git push origin topic',
    "git commit -m 'fix main menu' && git push origin topic",
    'git push -u origin topic && gh pr create --base main --title "x"',
    "git push origin topic; rm -f notes.txt",
    "git commit -F - <<'EOF'\ngit push --force\nEOF",
    "cat > notes.md <<EOF\ngh repo delete a/b\nEOF",
    'echo "$(date) git push --force"',
]


@pytest.mark.parametrize("command", ASKS)
def test_dangerous_command_is_seen(tmp_path, command):
    assert decide("check-destructive-op.sh", tmp_path, command) == "ask"


@pytest.mark.parametrize("command", PASSES)
def test_text_about_a_command_is_not_the_command(tmp_path, command):
    assert decide("check-destructive-op.sh", tmp_path, command) == "allow"


def test_escaped_unicode_payload(tmp_path):
    command = 'echo "привіт" && git push --force'
    assert decide("check-destructive-op.sh", tmp_path, command, ascii_json=True) == "ask"


@pytest.fixture
def program(tmp_path):
    root = tmp_path / "proj"
    (root / ".agents").mkdir(parents=True)
    for name in ("mine", "their repo"):
        (tmp_path / name).mkdir()
    (root / "platform.yaml").write_text("project: test\n", encoding="utf-8")
    (root / ".otaman").write_text(".\nagent: me-agent\n", encoding="utf-8")
    repos = [
        {"name": "mine", "path": "../mine", "owner": "me-agent"},
        {"name": "theirs", "path": "../their repo", "owner": "other-agent"},
    ]
    (root / ".agents" / "ownership.json").write_text(
        json.dumps({"repos": repos}, indent=2), encoding="utf-8"
    )
    return root


@pytest.mark.parametrize(
    ("command", "want"),
    [
        ('echo "hi" > "../their repo/x"', "deny"),
        ("echo 'hi' | tee -a '../their repo/x'", "deny"),
        ('echo "a" > ../mine/x && echo "b" > "../their repo/x"', "deny"),
        ('echo "hi" > ../mine/x 2>/dev/null', "allow"),
        ('git commit -m "a > ../their repo/x"', "allow"),
        ('cat "../their repo/x" 2>&1', "allow"),
        ("cat > ../mine/x <<'EOF'\na > '../their repo/x'\nEOF", "allow"),
    ],
)
def test_ownership_sees_quoted_targets(program, otaman_stub_bin, command, want):
    assert decide("check-ownership.sh", program, command, otaman_stub_bin) == want


def test_a_long_command_stays_fast(tmp_path):
    body = "line with 'quotes' and \"more\"\n" * 4000
    command = f"cat > x <<'EOF'\n{body}EOF\ngit push --force"
    assert decide("check-destructive-op.sh", tmp_path, command) == "ask"


@pytest.mark.skipif(os.name == "nt", reason="mawk is a Linux package")
@pytest.mark.skipif(not shutil.which("mawk"), reason="mawk not installed")
def test_scanner_runs_on_mawk():
    proc = subprocess.run(
        ["mawk", "-f", str(REPO / "scripts" / "command_scan.awk")],
        input=json.dumps({"command": 'echo "a" > "b c" && git push -f'}),
        capture_output=True,
        text=True,
        timeout=15,
        check=True,
    )
    assert proc.stdout.split("\n")[:3] == ["W b c", 'S echo "a" > "b c"', "S git push -f"]
