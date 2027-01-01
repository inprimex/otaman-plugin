"""ce-org-agent-bootstrap 3.3: prove the servers import cleanly from an
actual built-and-installed wheel, not just this repo's editable dev
install.

Tasks 3.1 (package restructure) and 3.2 (packaging config) are covered by
test_servers_package_import.py against the dev install; that gives no
signal on whether a future `[tool.hatch.build.targets.wheel]` edit
silently drops the `servers/` subpackage from the actual distributable
artifact (editable installs don't go through wheel-building at all). This
file builds a real wheel, installs it into a throwaway venv alongside a
local otaman-core checkout, and proves `python -m
otaman_plugin.servers.<name>` starts without ImportError there.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import zipfile
from pathlib import Path

import pytest
from posix_shell import bash_or_skip

REPO_ROOT = Path(__file__).resolve().parent.parent
CORE_ROOT = REPO_ROOT.parent / "otaman-core"

pytestmark = [
    pytest.mark.skipif(shutil.which("uv") is None, reason="uv not on PATH"),
    pytest.mark.skipif(not CORE_ROOT.is_dir(), reason="otaman-core sibling checkout not present"),
]


@pytest.fixture(scope="module")
def wheel_path(tmp_path_factory):
    out_dir = tmp_path_factory.mktemp("wheel-build")
    subprocess.run(
        ["uv", "build", "--out-dir", str(out_dir)],
        cwd=REPO_ROOT,
        check=True,
        capture_output=True,
        text=True,
        timeout=120,
    )
    wheels = list(out_dir.glob("otaman_plugin-*.whl"))
    assert len(wheels) == 1, f"expected exactly one built wheel, got {wheels}"
    return wheels[0]


@pytest.fixture(scope="module")
def fresh_venv_python(tmp_path_factory, wheel_path):
    venv_dir = tmp_path_factory.mktemp("fresh-venv") / "venv"
    subprocess.run(
        ["uv", "venv", str(venv_dir)], check=True, capture_output=True, text=True, timeout=60
    )
    python = venv_dir / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    subprocess.run(
        ["uv", "pip", "install", "--python", str(python), str(wheel_path), str(CORE_ROOT)],
        check=True,
        capture_output=True,
        text=True,
        timeout=180,
    )
    return python


@pytest.mark.parametrize(
    "module",
    ["otaman_plugin.servers.bus_server", "otaman_plugin.servers.estimation_server"],
)
def test_module_starts_without_import_error_from_built_wheel(fresh_venv_python, module):
    """`python -m <module>` must not raise ImportError from a plain
    `pip install otaman-plugin` — proves the servers subpackage actually
    shipped in the built wheel, per task 3.3.

    Neither server recognizes `--help` as a real flag (they're stdio MCP
    servers, not argparse CLIs) — passing it is harmless and the process
    just starts serving and blocks on stdin, which IS the "no ImportError"
    outcome under test. Kill it once that's evident from the timeout.
    """
    proc = subprocess.Popen(
        [str(fresh_venv_python), "-m", module, "--help"],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _, stderr = proc.communicate(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        _, stderr = proc.communicate()
    assert "ImportError" not in stderr, stderr
    assert "ModuleNotFoundError" not in stderr, stderr


# ---------------------------------------------------------------------------
# Shipped-hook dependency closure
#
# The wheel shipped three .sh entry points but NOT `_resolve.sh`, which all
# three source at line ~20. `find_maestro_root` was therefore never defined,
# and `PROJECT_ROOT="$(find_maestro_root)" || exit 0` took the exit —
# silently, with status 0. Every git hook was inert in a wheel install while
# looking perfectly healthy. Verified on haulops by deploy-agent
# (20260921T184535); the vendored tree had 20 files, the wheel had 3.
#
# These assert the CLOSURE, not a hardcoded list, so adding a new `source`
# line to a shipped hook fails here instead of in a tenant's silent hook.
# ---------------------------------------------------------------------------

_SHIPPED_HOOKS = ("spec-change-hook.sh", "post-commit-hook.sh", "check-branch.sh")

_DEP_RE = re.compile(r"\$SCRIPT_DIR/([A-Za-z0-9_.-]+)|/scripts/([A-Za-z0-9_.-]+)")


def _wheel_script_names(wheel_path) -> set[str]:
    with zipfile.ZipFile(wheel_path) as z:
        return {n.rsplit("/", 1)[-1] for n in z.namelist() if "/otaman_plugin/scripts/" in f"/{n}"}


def _sourced_deps(script: Path) -> set[str]:
    """Filenames a shipped hook sources or execs out of scripts/."""
    text = script.read_text(encoding="utf-8")
    found: set[str] = set()
    for a, b in _DEP_RE.findall(text):
        name = a or b
        # Only real files in scripts/, not glob-ish or templated fragments.
        if name and (REPO_ROOT / "scripts" / name).is_file():
            found.add(name)
    return found


def test_every_shipped_hook_has_its_dependencies_in_the_wheel(wheel_path):
    shipped = _wheel_script_names(wheel_path)
    missing: dict[str, set[str]] = {}
    for hook in _SHIPPED_HOOKS:
        assert hook in shipped, f"{hook} itself is not in the wheel"
        gap = _sourced_deps(REPO_ROOT / "scripts" / hook) - shipped
        if gap:
            missing[hook] = gap
    assert not missing, (
        "shipped hooks reference scripts that the wheel does not carry — "
        f"they will be inert in an installed tenant: {missing}"
    )


def test_resolve_sh_is_shipped(wheel_path):
    """Named explicitly because it is the fatal one: every shipped hook
    sources it, so its absence disables all of them at once."""
    assert "_resolve.sh" in _wheel_script_names(wheel_path)


def test_find_maestro_root_is_defined_for_a_wheel_installed_hook(fresh_venv_python):
    """The behavioural end of it, mirroring deploy-agent's reproduction: the
    function the hook dies without must actually be defined when the hook is
    sourced from an INSTALLED tree, not just present in the zip."""
    pkg_dir = subprocess.run(
        [
            str(fresh_venv_python),
            "-c",
            "import otaman_plugin,os;print(os.path.dirname(otaman_plugin.__file__))",
        ],
        capture_output=True,
        text=True,
        check=True,
    ).stdout.strip()
    resolve_sh = Path(pkg_dir) / "scripts" / "_resolve.sh"
    assert resolve_sh.is_file(), f"_resolve.sh missing from installed tree: {resolve_sh}"

    probe = subprocess.run(
        [
            bash_or_skip(),
            "-c",
            f'source "{resolve_sh}" && declare -F find_maestro_root >/dev/null && echo DEFINED',
        ],
        capture_output=True,
        text=True,
        timeout=30,
    )
    assert "DEFINED" in probe.stdout, probe.stderr


# ---------------------------------------------------------------------------
# The critic's way back, from an installed wheel: a wheel carries no skills/, so
# a command that took the constitution version from there failed on every install.


@pytest.fixture(scope="module")
def critique_python(tmp_path_factory, wheel_path):
    """A venv outside the repo holding the built wheel and a core that lists the type."""
    base = tmp_path_factory.mktemp("critique-venv")
    core = base / "otaman-core"
    shutil.copytree(
        CORE_ROOT, core, ignore=shutil.ignore_patterns(".git", ".venv", "__pycache__", "dist")
    )
    validator = core / "src" / "otaman_core" / "validate_message.py"
    text = validator.read_text(encoding="utf-8")
    if '"spec-proposal-critique-result"' not in text:  # not registered by core yet
        assert "VALID_TYPES = {\n" in text
        validator.write_text(
            text.replace(
                "VALID_TYPES = {\n", 'VALID_TYPES = {\n    "spec-proposal-critique-result",\n'
            ),
            encoding="utf-8",
        )
    python = base / "venv" / ("Scripts/python.exe" if os.name == "nt" else "bin/python")
    for command in (
        ["uv", "venv", str(base / "venv")],
        ["uv", "pip", "install", "--python", str(python), str(wheel_path), str(core)],
    ):
        subprocess.run(command, check=True, capture_output=True, text=True, timeout=180)
    return python


def test_dispatch_then_the_printed_command_work_from_the_wheel(critique_python, tmp_path):
    root = tmp_path / "meta"
    bus = root / ".agents" / "bus" / "active"
    bus.mkdir(parents=True)
    (root / "platform.yaml").write_text(
        "project: t\nversion: '1.0'\nrepos:\n"
        "  - {name: otaman-cli, path: ../cli, owner: cli-agent}\n"
        "  - {name: otaman-core, path: ../core, owner: core-agent}\n",
        encoding="utf-8",
    )
    (root / "verification-gates.yaml").write_text(
        "roles:\n  core-agent: [critic]\n  cli-agent: [critic]\nhooks:\n"
        "  spec-proposal-critique:\n    primary: stakeholder-affected\n"
        "    fallback: role-based\n    target-role: critic\n",
        encoding="utf-8",
    )
    sections = "".join(
        f"### {name}\n\n{'otaman-core (rule).' if name == 'Routing' else 'measured.'}\n\n"
        for name in (
            "Problem as observed",
            "Evidence",
            "Impact",
            "Proposed direction",
            "Scope boundary",
            "Routing",
            "Workaround in use",
        )
    )
    stem = "20270101T000000-cli-agent-to-human-spec-change-request"
    (bus / f"{stem}.md").write_text(
        f"---\nid: {stem}\nfrom: cli-agent\nto: human\npriority: high\n"
        "type: spec-change-request\ntimestamp: 2027-01-01T00:00:00Z\nstatus: pending\n---\n\n"
        f"## Subject: Spec change request: add paging\n\n{sections}",
        encoding="utf-8",
    )
    env = {k: v for k, v in os.environ.items() if k not in ("PYTHONPATH", "OTAMAN_AGENT")}

    sent = subprocess.run(
        [critique_python, "-m", "otaman_plugin.spec_critique_dispatch", "dispatch", root, stem],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
    )
    assert sent.returncode == 0, sent.stdout + sent.stderr
    [request] = bus.glob("*critique-request*.md")
    [command] = [
        line.strip()
        for line in request.read_text(encoding="utf-8").splitlines()
        if "otaman_plugin.spec_critique_dispatch result" in line
    ]
    (tmp_path / "findings.json").write_text(
        '{"constitution_version": "9.9.9", '
        '"findings": [{"item": 1, "result": "pass", "note": "n"}]}',
        encoding="utf-8",
    )
    # Exactly as printed, through the shell.
    back = subprocess.run(
        command, shell=True, cwd=tmp_path, env=env, capture_output=True, text=True
    )
    assert back.returncode == 0, back.stdout + back.stderr
    [result] = bus.glob("*-to-cli-agent-critique-result*.md")
    assert "constitution_version: '9.9.9'" in result.read_text(encoding="utf-8")
