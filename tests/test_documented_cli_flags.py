"""Commands our templates and messages tell people to run, run on the real cli.

otaman-cli refuses an unknown flag (cli 439), so a wrong one in our text is a
command that fails. Each command here is read from the shipped file.
"""

from __future__ import annotations

import importlib.util
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path

import pytest

otaman_cli = pytest.importorskip("otaman_cli")
import otaman_core  # noqa: E402

REPO = Path(__file__).resolve().parent.parent
REFUSALS = ("unknown flag", "unrecognized arguments", "unknown or unparsed", "usage:")


def documented(path: str, start: str) -> str:
    """The one command in *path* that begins with *start*."""
    found = re.findall(rf"{re.escape(start)}[^`\n]*", (REPO / path).read_text(encoding="utf-8"))
    assert len(found) == 1, found
    return found[0].strip()


@pytest.fixture
def run(tmp_path):
    meta = tmp_path / "prog" / "meta"
    (meta / ".agents" / "bus" / "active").mkdir(parents=True)
    (meta / "platform.yaml").write_text(
        "project: throwaway\nversion: '1.0'\n"
        "repos:\n  - {name: app, path: ../app, owner: app-agent}\n",
        encoding="utf-8",
    )
    env = {
        k: v
        for k, v in os.environ.items()
        if k not in ("OTAMAN_ROOT", "MAESTRO_ROOT", "OTAMAN_AGENT")
    }
    # cli imports jinja2 ahead of the companion-repos flag check, and this suite
    # does not install cli's dependencies. Nothing is rendered in a dry run.
    stubs = tmp_path / "stubs"
    stubs.mkdir()
    if importlib.util.find_spec("jinja2") is None:
        (stubs / "jinja2.py").write_text(
            "Environment = FileSystemLoader = select_autoescape = lambda *a, **k: None\n",
            encoding="utf-8",
        )
    sources = [
        stubs,
        REPO / "src",
        *(Path(m.__file__).parents[1] for m in (otaman_cli, otaman_core)),
    ]
    env.update(
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
        OTAMAN_ROOT=str(meta),
        OTAMAN_AGENT="app-agent",
        PYTHONPATH=os.pathsep.join(str(s) for s in sources),
    )

    def _run(command: str) -> tuple[int, str]:
        words = [
            w.replace("~", str(tmp_path), 1) if w.startswith("~") else w
            for w in shlex.split(command)
        ]
        assert words[0] == "otaman"
        r = subprocess.run(
            [
                sys.executable,
                "-c",
                "import sys; from otaman_cli.main import main; sys.exit(main())",
                *words[1:],
            ],
            cwd=meta,
            env=env,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            stdin=subprocess.DEVNULL,
            timeout=60,
        )
        return r.returncode, (r.stdout + r.stderr).lower()

    return _run


def assert_accepted(result: tuple[int, str]) -> None:
    code, output = result
    assert code == 0, output
    assert not any(text in output for text in REFUSALS), output


@pytest.mark.parametrize("repo", ["business", "strategy"])
def test_companion_repo_templates(run, repo):
    command = documented(
        f"templates/companion-repos/{repo}-claude-md.md", "otaman init companion-repos"
    )
    assert_accepted(run(f"{command} --dry-run"))


def test_the_outcome_proposal_command_in_the_generated_rules_sends(run):
    command = documented(
        "src/otaman_plugin/generate_agent_config.py", "otaman send human --type outcome-proposal"
    )
    code, output = run(command)
    assert code == 0 and "[+] sent" in output, output


def test_the_emergency_halt_remedy_names_a_command_that_exists(run):
    command = documented("src/otaman_plugin/servers/bus_server.py", "otaman emergency-halt")
    code, output = run(f"{command} --help")
    assert code == 0 and "usage: otaman emergency-halt" in output, output


def test_the_launcher_walkthrough(run, tmp_path):
    command = documented("references/launcher-walkthrough.md", "otaman launcher ~/launchers/test")
    assert_accepted(run(command))
    assert (tmp_path / "launchers" / "test" / "launch-settings.yaml").is_file()
