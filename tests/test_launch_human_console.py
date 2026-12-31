"""Both launchers open the human's console by default (JTBD-151).

The scripts are run whole, in a real terminal and without one, with stubs in
place of the programs they start. A terminal is a pty on Linux and macOS and a
hidden console window on Windows.
"""

from __future__ import annotations

import base64
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest
from pty_run import run_in_pty

SCRIPTS = Path(__file__).parent.parent / "scripts"
WINDOWS = os.name == "nt"
POWERSHELLS = [exe for name in ("powershell", "pwsh") if (exe := shutil.which(name))]
each_powershell = pytest.mark.parametrize("exe", POWERSHELLS, ids=lambda e: Path(e).stem.lower())
#: The console window needs Windows; the script itself opens tabs only there.
windows_only = pytest.mark.skipif(not WINDOWS, reason="opens Windows Terminal tabs")
posix_only = pytest.mark.skipif(WINDOWS, reason="needs a pty and tmux stubs")

PLATFORM = """\
project: demo
repos:
  - name: demo-api
    path: ../demo-api
    owner: api-agent
    launch:
      title: demo-api
      shell: {shell}
      commands:
        - claude
  - name: demo-web
    path: ../demo-web
    owner: web-agent
    launch:
      title: demo-web
      shell: {shell}
      commands:
        - claude
"""

SSH_SETTINGS = """\
active_connection: "lan"

connections:
  lan:
    type: "ssh"
    reliability: tmux
    ssh_client: "ssh"
    ssh_default_host: "dev@example.invalid"
    ssh_key: "C:/keys/id"
    ssh_remote_root: "/srv/demo-otaman"
"""


def _launch_block(include_console: str | None) -> str:
    return "" if include_console is None else f"\nlaunch:\n  include_console: {include_console}\n"


# ---------------------------------------------------------------------------
# launch-agents.ps1


def _tabs(wt_args: str) -> dict[str, str]:
    """Tab title -> the PowerShell command it runs."""
    found = re.findall(r'--title "([^"]+)".*?-EncodedCommand (\S+)', wt_args)
    return {t: base64.b64decode(c).decode("utf-16-le") for t, c in found}


def _ps1(exe, folder: Path, *args, settings=SSH_SETTINGS, shell="ssh", terminal=True, stubs=None):
    program = folder / "demo-otaman"
    program.mkdir(exist_ok=True)
    for repo in ("demo-api", "demo-web"):
        (folder / repo).mkdir(exist_ok=True)
    (program / "platform.yaml").write_text(PLATFORM.format(shell=shell), encoding="utf-8")
    (program / "launch-settings.yaml").write_text(settings, encoding="utf-8")
    trace, out = folder / "trace.txt", folder / "out.txt"
    trace.write_text("", encoding="utf-8")
    out.unlink(missing_ok=True)
    # A function shadows the cmdlet, so nothing opens and the tabs are recorded.
    # `ssh` is shadowed too: -Restart must not reach a network.
    command = (
        "function Start-Process { param($FilePath, $ArgumentList) "
        "Add-Content -LiteralPath $env:TRACE -Value ($FilePath + ' ' + $ArgumentList) }; "
        "function ssh { Add-Content -LiteralPath $env:TRACE -Value ('SSH ' + $args) }; "
        f"& '{SCRIPTS / 'launch-agents.ps1'}' -WorkDir '{program}' -NoRunner {' '.join(args)} "
        f"6> '{out}'; exit $LASTEXITCODE"
    )
    system = Path(os.environ.get("SystemRoot", "/")) / "System32"
    env = {k: v for k, v in os.environ.items() if k != "OTAMAN_HUMAN"} | {
        "PATH": os.pathsep.join([*([str(stubs)] if stubs else []), str(system)]),
        "HOME": str(folder),
        "USERPROFILE": str(folder),
        "TRACE": str(trace),
    }
    argv = [exe, "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", command]
    if terminal:
        hidden = subprocess.STARTUPINFO()
        hidden.dwFlags |= subprocess.STARTF_USESHOWWINDOW
        code = subprocess.run(
            argv,
            env=env,
            timeout=60,
            startupinfo=hidden,
            creationflags=subprocess.CREATE_NEW_CONSOLE,
        ).returncode
    else:
        code = subprocess.run(argv, env=env, timeout=60, capture_output=True).returncode
    raw = out.read_bytes()
    text = raw.decode("utf-16" if raw.startswith(b"\xff\xfe") else "utf-8", "replace")
    return code, text, trace.read_text(encoding="utf-8", errors="replace")


@windows_only
@each_powershell
@pytest.mark.parametrize(
    ("include_console", "args", "terminal", "human"),
    [
        (None, [], True, True),
        (None, [], False, False),
        (None, ["-NoConsole"], True, False),
        ("true", [], True, True),
        ("false", [], True, False),
        ("true", ["-Filter", "demo-api"], True, False),
        (None, ["-Restart", "-Yes"], True, False),
    ],
)
def test_ps1_console_table(exe, tmp_path, include_console, args, terminal, human):
    settings = SSH_SETTINGS + _launch_block(include_console)
    code, output, trace = _ps1(exe, tmp_path, *args, settings=settings, terminal=terminal)
    assert code == 0, output
    tabs = _tabs(trace)
    assert ("Human" in tabs) is human, output
    assert "demo-api" in tabs
    assert ("demo-web" in tabs) is ("-Filter" not in args)


@windows_only
@each_powershell
@pytest.mark.parametrize(
    ("repos", "human"),
    [("all", True), ("[demo-api, demo-web]", True), ("[demo-api]", False)],
)
def test_ps1_a_profile_that_names_every_agent_is_the_whole_fleet(
    exe, tmp_path, monkeypatch, repos, human
):
    profiles = f"\nprofiles:\n  full:\n    description: demo\n    repos: {repos}\n"
    monkeypatch.setitem(globals(), "PLATFORM", PLATFORM + profiles)
    code, output, trace = _ps1(exe, tmp_path, "-Profile", "full")
    assert code == 0, output
    tabs = _tabs(trace)
    assert ("Human" in tabs) is human, output
    assert ("demo-web" in tabs) is human


@windows_only
@each_powershell
def test_ps1_console_runs_on_the_server_outside_the_agents_tmux(exe, tmp_path):
    _code, _output, trace = _ps1(exe, tmp_path)
    tabs = _tabs(trace)
    assert "base64" in tabs["demo-api"], "this connection does put agents into tmux"
    assert tabs["Human"] == (
        'ssh -i C:/keys/id -t dev@example.invalid "cd /srv/demo-otaman && '
        "bash -lc 'printenv OTAMAN_HUMAN >/dev/null || echo Decisions will be marked "
        "unverified until you run: otaman human enroll; otaman -i'\""
    )


@windows_only
@each_powershell
def test_ps1_restart_and_close_name_only_agent_sessions(exe, tmp_path):
    for switch in ("-Restart", "-Close"):
        _code, _output, trace = _ps1(exe, tmp_path, switch, "-Yes")
        kills = [line for line in trace.splitlines() if "kill" in line]
        assert len(kills) == 2 and all("=demo-" in line for line in kills)
        assert "otaman-human" not in trace and "otaman-console" not in trace


@windows_only
@each_powershell
@pytest.mark.parametrize(("include_console", "code"), [(None, 0), ("true", 1)])
def test_ps1_a_console_that_cannot_open_fails_only_when_asked(exe, tmp_path, include_console, code):
    # A local program, and no `otaman` on PATH.
    root = (tmp_path / "demo-otaman").as_posix()
    settings = 'active_connection: "here"\n\nconnections:\n  here:\n    type: "local"\n'
    settings += (
        '    local_shell: "powershell"\n'
        + f'    local_root: "{root}"\n'
        + _launch_block(include_console)
    )
    got, output, trace = _ps1(exe, tmp_path, settings=settings, shell="powershell")
    assert set(_tabs(trace)) == {"demo-api", "demo-web"}, output
    assert "otaman is not on PATH" in output and "otaman -i" in output
    assert got == code, output


@windows_only
@each_powershell
def test_ps1_local_program_opens_the_console_in_its_folder(exe, tmp_path):
    stubs = tmp_path / "bin"
    stubs.mkdir()
    root = (tmp_path / "demo-otaman").as_posix()
    (stubs / "otaman.cmd").write_text("@exit /b 0\n", encoding="utf-8")
    settings = 'active_connection: "here"\n\nconnections:\n  here:\n    type: "local"\n'
    settings += '    local_shell: "powershell"\n' + f'    local_root: "{root}"\n'
    _code, output, trace = _ps1(exe, tmp_path, settings=settings, shell="powershell", stubs=stubs)
    human = _tabs(trace)["Human"]
    assert human.endswith("demo-otaman'; otaman -i"), output
    assert "otaman human enroll" in output


# ---------------------------------------------------------------------------
# launch-agents.sh

STUB = '#!/usr/bin/env bash\necho "{name}[$PWD]: $*" >> "$TRACE"\n{body}\n'


def _sh(folder: Path, *args, include_console=None, terminal=True, seat_rc=0, where="root", **extra):
    program = folder / "demo-otaman"
    (program / "launcher").mkdir(parents=True, exist_ok=True)
    (program / "platform.yaml").write_text(PLATFORM.format(shell="wsl"), encoding="utf-8")
    target = program if where == "root" else program / "launcher"
    (target / "launch-settings.yaml").write_text(
        "version: 1\n" + _launch_block(include_console), encoding="utf-8"
    )
    stubs = folder / "bin"
    stubs.mkdir(exist_ok=True)
    for name, body in {
        "tmux": 'case "$1" in has-session) exit 1 ;; esac',
        "otaman": f'[ "$1 $2" = "console seat" ] && exit {seat_rc}; exit 0',
        "claude": "exit 0",
    }.items():
        (stubs / name).write_text(STUB.format(name=name, body=body), encoding="utf-8")
        (stubs / name).chmod(0o755)
    trace = folder / "trace.txt"
    trace.write_text("", encoding="utf-8")
    env = {k: v for k, v in os.environ.items() if k not in ("OTAMAN_HUMAN", "TMUX")} | {
        "PATH": f"{stubs}{os.pathsep}{os.environ['PATH']}",
        "HOME": str(folder),
        "OTAMAN_ROOT": str(program),
        "TRACE": str(trace),
        **extra,
    }
    command = ["bash", str(SCRIPTS / "launch-agents.sh"), "--shell", "tmux", "--no-runner", *args]
    if terminal:
        code, output = run_in_pty(command, env, str(program))
    else:
        proc = subprocess.run(
            command,
            env=env,
            cwd=program,
            capture_output=True,
            text=True,
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        code, output = proc.returncode, proc.stdout + proc.stderr
    return code, output, trace.read_text(encoding="utf-8")


@posix_only
@pytest.mark.parametrize("where", ["root", "launcher"])
@pytest.mark.parametrize(
    ("include_console", "args", "terminal", "seats"),
    [
        (None, [], True, 1),
        (None, [], False, 0),
        (None, ["--no-console"], True, 0),
        ("true", [], True, 1),
        ("false", [], True, 0),
        ("true", ["--repo", "demo-api"], True, 0),
    ],
)
def test_sh_console_table(tmp_path, where, include_console, args, terminal, seats):
    code, output, trace = _sh(
        tmp_path, *args, include_console=include_console, terminal=terminal, where=where
    )
    assert code == 0, output
    assert trace.count("console seat") == seats, trace
    assert trace.count("new-session") == (1 if "--repo" in args else 2)
    if seats:
        assert "demo-otaman]: console seat" in trace
        assert "otaman human enroll" in output


@posix_only
@pytest.mark.parametrize(("include_console", "code"), [(None, 0), ("true", 1)])
def test_sh_a_console_that_cannot_open_fails_only_when_asked(tmp_path, include_console, code):
    got, output, trace = _sh(tmp_path, include_console=include_console, seat_rc=1)
    assert got == code, output
    assert trace.count("new-session") == 2
    assert "Open it by hand" in output
