"""The AFK hooks, run for real with AFK on.

bridge-approval.sh and stop-notify.sh named scripts that live in otaman-bridge,
not in the plugin. Python exits 2 for a file it cannot open, and Claude Code
reads 2 as DENY: with AFK on every Bash/Write/Edit was refused.

The helpers are stood in for by a throwaway ``otaman_bridge`` package on
PYTHONPATH; "not importable" is a package that raises ImportError, which also
hides a bridge installed on the machine running the tests.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

import pytest
from posix_shell import BASH, NO_BASH_REASON

REPO = Path(__file__).resolve().parent.parent

pytestmark = pytest.mark.skipif(BASH is None, reason=NO_BASH_REASON)

PAYLOAD = json.dumps({"session_id": "s1", "tool_name": "Bash", "tool_input": {"command": "ls"}})


def _bridge(tmp_path: Path, modules: dict[str, str] | None) -> Path:
    """A fake ``otaman_bridge``; ``None`` makes the import fail."""
    pkg = tmp_path / "fake-bridge" / "otaman_bridge"
    pkg.mkdir(parents=True)
    init = "raise ImportError('no bridge here')\n" if modules is None else ""
    (pkg / "__init__.py").write_text(init, encoding="utf-8")
    for name, body in (modules or {}).items():
        (pkg / f"{name}.py").write_text(body, encoding="utf-8")
    return pkg.parent


def _main(body: str) -> str:
    """A module whose body runs only as ``python -m``, like the real helpers:
    the hook's interpreter probe imports it first."""
    return "if __name__ == '__main__':\n" + "".join(f"    {line}\n" for line in body.splitlines())


def _run(
    tmp_path: Path,
    hook: str,
    modules: dict[str, str] | None,
    *,
    afk: bool = True,
    extra_env: dict[str, str] | None = None,
):
    root = tmp_path / "program"
    (root / ".otaman").mkdir(parents=True, exist_ok=True)
    (root / "platform.yaml").write_text("project: test\n", encoding="utf-8")
    if afk:
        (root / ".otaman" / "afk").write_text("source: manual\n", encoding="utf-8")
    home = tmp_path / "home"
    home.mkdir(exist_ok=True)
    env = {k: v for k, v in os.environ.items() if not k.startswith(("OTAMAN_", "MAESTRO_"))}
    env.update(HOME=str(home), PYTHONPATH=str(_bridge(tmp_path, modules)))
    # The interpreter running the tests, as `python3`, whatever the box has.
    shim = tmp_path / "bin"
    shim.mkdir(exist_ok=True)
    (shim / "python3").write_text(
        f'#!/usr/bin/env bash\nexec "{Path(sys.executable).as_posix()}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    (shim / "python3").chmod(0o755)
    env["PATH"] = f"{shim}{os.pathsep}{env['PATH']}"
    env.update(extra_env or {})
    return subprocess.run(
        [BASH, str(REPO / "hooks" / hook)],
        cwd=root,
        input=PAYLOAD,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=60,
        env=env,
    )


def _decides(decision: str, code: int) -> str:
    out = {"hookSpecificOutput": {"hookEventName": "PreToolUse", "permissionDecision": decision}}
    text = json.dumps(json.dumps(out))
    return _main(f"import sys\nsys.stdin.read()\nprint({text})\nsys.exit({code})")


class TestBridgeApproval:
    def test_no_importable_bridge_falls_back_to_the_native_prompt(self, tmp_path):
        r = _run(tmp_path, "bridge-approval.sh", None)
        assert r.returncode == 0, r.stderr
        assert r.stdout == ""

    def test_bridge_without_the_module_falls_back(self, tmp_path):
        r = _run(tmp_path, "bridge-approval.sh", {})
        assert r.returncode == 0, r.stderr
        assert r.stdout == ""

    def test_a_real_deny_still_denies(self, tmp_path):
        r = _run(tmp_path, "bridge-approval.sh", {"bridge_approval": _decides("deny", 2)})
        assert r.returncode == 2
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == "deny"
        assert "deny" in r.stderr  # Claude Code reads stderr on exit 2

    @pytest.mark.parametrize("decision", ["allow", "ask"])
    def test_allow_and_ask_pass_through(self, tmp_path, decision):
        r = _run(tmp_path, "bridge-approval.sh", {"bridge_approval": _decides(decision, 0)})
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout)["hookSpecificOutput"]["permissionDecision"] == decision

    def test_the_helper_gets_the_hook_input(self, tmp_path):
        seen = tmp_path / "seen.json"
        body = f"import sys, pathlib\npathlib.Path({str(seen)!r}).write_text(sys.stdin.read())\n"
        _run(tmp_path, "bridge-approval.sh", {"bridge_approval": _main(body)})
        assert json.loads(seen.read_text()) == json.loads(PAYLOAD)

    @pytest.mark.parametrize(
        "body",
        [
            _main("raise RuntimeError('boom')"),
            _main("import sys\nsys.exit(2)"),  # exit 2 with no decision is not a deny
            _main("import sys\nsys.exit(1)"),
            "def broken(:\n",
            _main("print('{\"hookSpecific')\nraise RuntimeError('half written')"),
        ],
        ids=["traceback", "bare-exit-2", "exit-1", "syntax-error", "partial-output"],
    )
    def test_a_crash_never_becomes_a_deny(self, tmp_path, body):
        r = _run(tmp_path, "bridge-approval.sh", {"bridge_approval": body})
        assert r.returncode == 0, r.stderr
        assert r.stdout == ""


class TestStopNotify:
    def test_the_helper_is_run_with_the_hook_input(self, tmp_path):
        seen = tmp_path / "seen.json"
        body = f"import sys, pathlib\npathlib.Path({str(seen)!r}).write_text(sys.stdin.read())\n"
        r = _run(tmp_path, "stop-notify.sh", {"stop_notify": _main(body)})
        assert r.returncode == 0, r.stderr
        assert json.loads(seen.read_text()) == json.loads(PAYLOAD)

    @pytest.mark.parametrize("modules", [None, {}, {"stop_notify": _main("raise RuntimeError")}])
    def test_it_never_fails_the_session(self, tmp_path, modules):
        r = _run(tmp_path, "stop-notify.sh", modules)
        assert r.returncode == 0, r.stderr
        assert r.stdout == ""


@pytest.mark.parametrize(
    ("hook", "event", "afk", "extra"),
    [
        ("session-start-clear-afk.sh", "cleared", True, {}),
        ("ssh-auto-afk.sh", "enabled", False, {"OTAMAN_UNATTENDED": "1"}),
    ],
)
def test_afk_change_is_announced_through_the_bridge(tmp_path, hook, event, afk, extra):
    seen = tmp_path / "argv.json"
    write = f"pathlib.Path({str(seen)!r}).write_text(json.dumps(sys.argv))"
    body = f"import sys, json, pathlib\n{write}\n"
    r = _run(tmp_path, hook, {"afk": _main(body)}, afk=afk, extra_env=extra)
    assert r.returncode == 0, r.stderr
    for _ in range(200):  # the notification runs in the background
        if seen.is_file() and seen.read_text():
            break
        time.sleep(0.05)
    assert json.loads(seen.read_text())[1:3] == ["_send-event", event]


# --- no hook may name a file the plugin does not have -------------------------

_REFERENCE = re.compile(
    r"\$\{?(?P<base>HOOK_DIR|SCRIPT_DIR|CLAUDE_PLUGIN_ROOT|PLUGIN_ROOT)\}?"
    r"/(?P<path>[A-Za-z0-9_./-]+\.(?:sh|py|awk|ps1))"
)


def _hook_files() -> list[Path]:
    wired = re.findall(
        r"\$\{CLAUDE_PLUGIN_ROOT\}/([\w./-]+)",
        (REPO / "hooks" / "hooks.json").read_text(encoding="utf-8"),
    )
    return sorted({*(REPO / "hooks").glob("*.sh"), *(REPO / p for p in wired)})


def _missing(source: Path, text: str) -> list[str]:
    bases = {
        "HOOK_DIR": source.parent,
        "SCRIPT_DIR": source.parent,
        "CLAUDE_PLUGIN_ROOT": REPO,
        "PLUGIN_ROOT": REPO,
    }
    code = "\n".join(line for line in text.splitlines() if not line.lstrip().startswith("#"))
    return [
        m.group(0)
        for m in _REFERENCE.finditer(code)
        if not (bases[m["base"]] / m["path"]).is_file()
    ]


def test_every_file_a_hook_names_is_in_the_plugin():
    files = [*_hook_files(), REPO / "hooks" / "hooks.json"]
    absent = [str(f) for f in files if not f.is_file()]
    assert not absent, f"hooks.json names missing files: {absent}"
    bad = {f.name: _missing(f, f.read_text(encoding="utf-8")) for f in files}
    assert not {k: v for k, v in bad.items() if v}


def test_the_missing_file_check_sees_a_missing_file():
    source = REPO / "hooks" / "x.sh"
    assert _missing(source, 'py "$HOOK_DIR/../scripts/nope.py"')
    assert not _missing(source, 'source "$HOOK_DIR/../scripts/_resolve.sh"')
