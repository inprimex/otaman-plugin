"""Doctor checks contributed by otaman-plugin.

These functions are called by ``otaman doctor`` (otaman-cli, task 3.4 of
the ``finish-maestro-to-otaman-migration`` spec change — migration: spec
name retained as-shipped). The plugin owns the *check logic*; the CLI
owns dispatch + rendering.

API contract:

    from otaman_plugin.doctor_checks import run_all_checks
    warnings: list[DoctorWarning] = run_all_checks(otaman_root)

Each warning carries a stable ``code`` (e.g. ``M4_PLUGIN_DIR_DRIFT``) so the
CLI can format / filter / suppress per code if desired.

Implements:

* **M-4** ``check_plugin_dir_consistency`` — warns when ``platform.yaml`` per-repo
  ``launch_commands`` disagrees with ``launch-settings.yaml`` ``ssh_plugin_path``
  on ``--plugin-dir``; also warns when ``launch_commands`` reference WSL paths
  (``/mnt/c/...``) under an SSH connection (likely typo for a remote path).

* **M-13b** ``check_launch_commands_have_continue_flag`` — warns when per-repo
  ``launch_commands`` invoke ``claude`` without ``-c`` / ``--continue`` /
  ``--resume``. The launcher's rewrite logic adds ``-c`` for SSH-rebuild paths,
  but the tmux-wrap path consumes ``launch_commands`` verbatim — drift there
  bypasses the rewrite.
"""

from __future__ import annotations

import os
import re
import shlex
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Literal

from otaman_plugin import spec_gate_git_config

try:
    import yaml
except ImportError as exc:
    raise ImportError("doctor_checks requires PyYAML; install with: pip install pyyaml") from exc


Severity = Literal["info", "warn", "error"]


@dataclass(frozen=True)
class DoctorWarning:
    """One observation surfaced by a plugin-side doctor check.

    Fields:
        severity: ``info`` (notable but not actionable), ``warn`` (drift / latent
            bug), or ``error`` (definite misconfiguration).
        code: Stable identifier the CLI can filter / suppress on. Format:
            ``<TICKET>_<SHORT_NAME>`` (e.g. ``M4_PLUGIN_DIR_DRIFT``).
        message: Human-readable description of the finding.
        repo: Repo name from ``platform.yaml`` this finding is about, if any.
        hint: Optional one-line suggested action.
        evidence: Optional raw values behind the observation, so a renderer or a
            gate record can show the same numbers without recomputing them or
            parsing ``message``. Added 2026-12-27: `check_runtime_freshness`
            mapped `Finding.evidence` to nothing, so plugin #163 could set it
            perfectly and cli still received nothing — the carrier did not
            exist (cli-agent measured it, 20261227T022738). Trailing and
            defaulted, so every existing construction is unaffected; cli reads
            it with `getattr(w, "evidence", None)` and therefore tolerates a
            bundle whose plugin predates this.
    """

    severity: Severity
    code: str
    message: str
    repo: str | None = None
    hint: str | None = None
    evidence: dict[str, Any] | None = None


# ---------------------------------------------------------------------------
# helpers


def _load_yaml(path: Path) -> dict[str, Any]:
    if not path.is_file():
        return {}
    try:
        with open(path, encoding="utf-8") as f:
            return yaml.safe_load(f) or {}
    except (yaml.YAMLError, OSError):
        return {}


_PLUGIN_DIR_RE = re.compile(r"--plugin-dir\s+(\S+)")
_CLAUDE_INVOCATION_RE = re.compile(r"(^|[\s;&|])claude\b(?![-_])")
_CONTINUE_FLAG_RE = re.compile(r"(^|\s)(-c|--continue|--resume)\b")
_VERSION_PROBE_RE = re.compile(r"claude(\s+--plugin-dir\s+\S+)?\s+--version\b")


def _extract_plugin_dirs(commands: list[str]) -> list[str]:
    """Pull --plugin-dir <path> args out of a launch_commands list."""
    found: list[str] = []
    for cmd in commands or []:
        for m in _PLUGIN_DIR_RE.finditer(cmd or ""):
            found.append(m.group(1).strip("\"'"))
    return found


def _commands_invoke_claude_without_probe(commands: list[str]) -> list[str]:
    """Return commands that invoke ``claude`` for the slash-command call —
    excluding probe-only lines like ``claude --version``.
    """
    out: list[str] = []
    for cmd in commands or []:
        if not _CLAUDE_INVOCATION_RE.search(cmd):
            continue
        # Strip any --version probe pieces so we don't false-positive on lines
        # whose only claude invocation is the probe.
        without_probe = _VERSION_PROBE_RE.sub("", cmd)
        if _CLAUDE_INVOCATION_RE.search(without_probe):
            out.append(cmd)
    return out


# ---------------------------------------------------------------------------
# checks


def check_plugin_dir_consistency(otaman_root: Path) -> list[DoctorWarning]:
    """M-4: warn on plugin-dir drift between platform.yaml and launch-settings.yaml.

    Two failure modes covered:

    1. **Plugin-dir drift**: a repo's ``launch_commands`` contain a
       ``--plugin-dir <X>`` arg that disagrees with the active SSH connection's
       ``ssh_plugin_path``. When the launcher detects this drift it can
       silently rebuild the commands using ``ssh_plugin_path``, hiding the
       real configuration intent.

    2. **WSL path under SSH**: ``launch_commands`` reference a ``/mnt/c/...``
       path while the active connection is ``ssh`` or ``mesh`` — almost
       certainly a leftover from when the project was running locally in WSL
       and was migrated to SSH without a path rewrite.
    """
    warnings: list[DoctorWarning] = []
    platform = _load_yaml(otaman_root / "platform.yaml")
    settings = _load_yaml(otaman_root / "launch-settings.yaml")

    if not platform or not settings:
        return warnings

    active_name = settings.get("active_connection")
    connections = settings.get("connections") or {}
    active_conn = connections.get(active_name) or {}
    conn_type = (active_conn.get("type") or "").lower()
    ssh_plugin_path = active_conn.get("ssh_plugin_path") or ""

    repos = platform.get("repos") or []
    for repo in repos:
        if not isinstance(repo, dict) or repo.get("disabled"):
            continue
        name = repo.get("name", "<unnamed>")
        launch_block = repo.get("launch") or {}
        commands = launch_block.get("commands") or []
        if not commands:
            continue

        plugin_dirs = _extract_plugin_dirs(commands)
        if ssh_plugin_path and plugin_dirs and conn_type in {"ssh", "mesh"}:
            for found in plugin_dirs:
                if found != ssh_plugin_path:
                    warnings.append(
                        DoctorWarning(
                            severity="warn",
                            code="M4_PLUGIN_DIR_DRIFT",
                            repo=name,
                            message=(
                                f"platform.yaml launch_commands reference "
                                f"--plugin-dir '{found}' but active connection "
                                f"'{active_name}' has ssh_plugin_path='{ssh_plugin_path}'. "
                                f"The SSH-rebuild path will silently use ssh_plugin_path; "
                                f"the tmux-wrap path will use launch_commands as-is."
                            ),
                            hint=(
                                f"Align them: either update launch_commands to use "
                                f"'{ssh_plugin_path}', or update ssh_plugin_path to "
                                f"'{found}'."
                            ),
                        )
                    )

        if conn_type in {"ssh", "mesh"}:
            for cmd in commands:
                if "/mnt/c/" in cmd:
                    warnings.append(
                        DoctorWarning(
                            severity="warn",
                            code="M4_WSL_PATH_UNDER_SSH",
                            repo=name,
                            message=(
                                f"launch_commands reference a WSL path "
                                f"('/mnt/c/...') while active connection "
                                f"'{active_name}' is SSH. The remote shell "
                                f"won't resolve that path."
                            ),
                            hint=(
                                "Rewrite the path to its remote form (e.g. "
                                "/home/<user>/<project>/) and re-run the launcher."
                            ),
                        )
                    )

    return warnings


def declared_plugin_tree(otaman_root: Path) -> Path | None:
    """The plugin TREE this program declares, or ``None`` if it declares none.

    `runner.agent_bootstrap.plugin_dir` in platform.yaml. Session hooks ship by
    this tree, not by the wheel, so a check that only knows the installed
    package cannot see them — which is what made the hook-liveness check report
    a live hook as inert on every wheel install.

    One reader, here, because `runtime_freshness` reads the same key and two
    readers of one config path is the shape that produced the dispatch-slug and
    observers-vocabulary defects this month.
    """
    boot = (_load_yaml(otaman_root / "platform.yaml").get("runner") or {}).get(
        "agent_bootstrap"
    ) or {}
    declared = boot.get("plugin_dir")
    if not declared:
        return None
    tree = Path(str(declared)).expanduser()
    return tree if tree.is_dir() else None


def check_installed_hooks_are_live(otaman_root: Path) -> list[DoctorWarning]:
    """NSS-1: an installed git hook that cannot RUN renders as a failure.

    Existence is not liveness. haulops had post-commit, spec-change and
    check-branch all installed — and all inert, because the wheel shipped the
    entry points without `_resolve.sh`, which every one of them sources. Every
    surface said the install was fine while nothing dispatched for weeks.

    Per the no-silent-success delta, a check that could not be PERFORMED (no
    bash, unreadable script) renders as its own visible state — never [OK] and
    never silence — so `not-checked` is reported as `info` rather than being
    dropped.
    """
    from otaman_plugin.hook_liveness import (
        LIVENESS_CHECKED_HOOKS,
        TREE_RESIDENT_HOOKS,
        locate_hook,
        probe_hook_liveness,
    )

    out: list[DoctorWarning] = []
    scripts_dir = _plugin_scripts_dir()
    if scripts_dir is None:
        return [
            DoctorWarning(
                severity="info",
                code="NSS1_HOOK_LIVENESS_NOT_CHECKED",
                message="plugin scripts/ directory not found — hook liveness was not checked",
                hint="This is 'did not check', not 'checked clean'.",
            )
        ]

    tree_dir = declared_plugin_tree(otaman_root)
    for hook_name in LIVENESS_CHECKED_HOOKS:
        hook_path = locate_hook(scripts_dir, hook_name, tree_dir=tree_dir)
        if hook_path is None:
            # A tree-resident hook with no declared tree to look in. "Did not
            # check" — never inert, which is the false alarm this fixes.
            out.append(
                DoctorWarning(
                    severity="info",
                    code="NSS1_HOOK_LIVENESS_NOT_CHECKED",
                    message=(
                        f"{hook_name} ships by the plugin tree, and this program declares "
                        "no runner.agent_bootstrap.plugin_dir — its liveness was not checked"
                    ),
                    hint="This is 'did not check', not 'checked clean'.",
                )
            )
            continue
        verdict = probe_hook_liveness(hook_path)
        if verdict.ok:
            continue
        out.append(
            DoctorWarning(
                severity="error" if verdict.performed else "info",
                code=("NSS1_HOOK_INERT" if verdict.performed else "NSS1_HOOK_LIVENESS_NOT_CHECKED"),
                message=verdict.reason,
                hint=(
                    (
                        "Reinstall the plugin tree (plugin-tree.tar.gz) so "
                        f"hooks/{hook_name} ships with scripts/_resolve.sh beside it."
                        if hook_name in TREE_RESIDENT_HOOKS
                        else "Reinstall the plugin so scripts/_resolve.sh ships alongside "
                        "the hooks (pyproject force-include), then re-run `otaman init`."
                    )
                    if verdict.performed
                    else "This is 'did not check', not 'checked clean'."
                ),
            )
        )
    return out


#: A block `otaman init` writes into a git hook, and the script it calls.
_SHIM_BLOCK_RE = re.compile(
    r"# maestro:(?P<kind>[a-z-]+):begin(?P<body>.*?)# maestro:(?P=kind):end",  # legacy: marker
    re.DOTALL,
)
_SHIM_TARGET_RE = re.compile(r'if \[ -f "(?P<target>[^"]+)" \]')
_SHIM_HINT = "Re-run `otaman init --update` to rewrite the hook."

#: The specs-repo hooks that carry the spec lifecycle gates, and their block.
_GATE_HOOKS = ("pre-commit", "pre-merge-commit", "pre-push", "post-merge")
_GATE_KIND = "spec-lifecycle-hook"


def check_installed_shims(otaman_root: Path) -> list[DoctorWarning]:
    """NSS-1: probe the hook installed in each repo, not only the plugin tree.

    The shim guards its call with ``if [ -f <script> ]``, so one pointing at a
    path that has since moved runs nothing and exits 0. The plugin tree can be
    healthy while every installed hook is dead.
    """
    config = _load_yaml(otaman_root / "platform.yaml")
    repos = [
        (str(r.get("name") or r["path"]), str(r["path"]))
        for r in config.get("repos") or []
        if isinstance(r, dict) and r.get("path") and not r.get("disabled")
    ]
    specs_path = (config.get("specs") or {}).get("path")
    if specs_path and not any(path.rstrip("/") == str(specs_path).rstrip("/") for _, path in repos):
        repos.append(("specs", str(specs_path)))
    out: list[DoctorWarning] = []
    for repo_name, repo_path in repos:
        repo_dir = otaman_root / repo_path
        if (repo_dir / ".git").is_dir():
            for hook_name in ("post-commit", *_GATE_HOOKS):
                out.extend(_probe_shim(repo_name, repo_dir, hook_name))
            out.extend(_probe_missing_gates(repo_name, repo_dir))
    if specs_path:
        name = next(
            (n for n, path in repos if path.rstrip("/") == str(specs_path).rstrip("/")), "specs"
        )
        out.extend(_probe_gate_setup(name, otaman_root / str(specs_path), config))
    return out


def _probe_gate_setup(
    repo_name: str, specs_dir: Path, config: dict[str, Any]
) -> list[DoctorWarning]:
    """The specs repo as a whole: are the gates there, and can a merge slip past?"""
    if not (specs_dir / ".git").exists():
        return []

    def finding(severity: str, code: str, message: str, hint: str) -> DoctorWarning:
        return DoctorWarning(
            severity=severity, code=code, message=message, hint=hint, repo=repo_name
        )

    policy = config.get("spec_policy")
    blocking = isinstance(policy, dict) and policy.get("enforcement") == "block"
    try:
        common = subprocess.run(
            ["git", "-C", str(specs_dir), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout.strip()
        installed = any(
            f":{_GATE_KIND}:begin" in _hook_text(specs_dir / common / "hooks" / name)
            for name in _GATE_HOOKS
        )
        values = [
            (key, wanted, lost, spec_gate_git_config.local_value(specs_dir, key))
            for key, wanted, lost in spec_gate_git_config.SETTINGS
        ]
    except (OSError, subprocess.SubprocessError):
        return [
            finding(
                "info",
                "SPEC_GATE_NOT_CHECKED",
                "git could not be asked about the spec lifecycle gates",
                "This is 'did not check', not 'checked clean'.",
            )
        ]

    if not installed:
        mode = policy.get("enforcement") if isinstance(policy, dict) else None
        return [
            finding(
                "error" if blocking else "info",
                "SPEC_GATE_NOT_INSTALLED",
                "the spec lifecycle gates are not installed "
                f"(spec_policy.enforcement is '{mode or 'warn'}')",
                _SHIM_HINT,
            )
        ]
    out = []
    for key, wanted, lost, current in values:
        if current is not None and spec_gate_git_config.matches(current, wanted):
            continue
        state = "is not set" if current is None else f"is {current}, not {wanted}"
        out.append(
            finding(
                "error" if blocking else "warn",
                "SPEC_GATE_FF_CONFIG",
                f"{key} {state} in this repo: {lost}",
                f"git -C {specs_dir} config {key} {wanted}",
            )
        )
    return out


def _hook_text(hook: Path) -> str:
    try:
        return hook.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return ""


def _probe_shim(repo_name: str, repo_dir: Path, hook_name: str) -> list[DoctorWarning]:
    """Findings for one installed hook file; empty when it carries no block of ours."""
    from otaman_plugin.hook_liveness import (
        LIVENESS_CHECKED_HOOKS,
        dead_interpreter,
        probe_hook_liveness,
    )

    shim = repo_dir / ".git" / "hooks" / hook_name
    if not shim.is_file():
        return []
    label = f"{shim.parent.name}/{hook_name}"

    def finding(severity: str, code: str, message: str, hint: str = _SHIM_HINT) -> DoctorWarning:
        return DoctorWarning(
            severity=severity,
            code=code,
            message=f"installed {label}: {message}",
            hint=hint,
            repo=repo_name,
        )

    try:
        text = shim.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return [finding("info", "NSS1_HOOK_SHIM_NOT_CHECKED", f"unreadable ({exc})")]
    out: list[DoctorWarning] = []
    # Judged with or without our block: init refuses to add to such a file, so
    # the marker is exactly what it will not have.
    dead = dead_interpreter(shim)
    if dead:
        out.append(
            finding("error", "NSS1_HOOK_SHIM_BROKEN", dead, f"Fix the first line of {shim}.")
        )
    if "# maestro:" not in text:  # legacy: marker
        return out

    if os.name != "nt" and not os.access(shim, os.X_OK):
        out.append(
            finding(
                "error",
                "NSS1_HOOK_SHIM_BROKEN",
                "not executable, so git never runs it",
                f"chmod +x {shim}",
            )
        )

    try:
        used = subprocess.run(
            ["git", "-C", str(repo_dir), "rev-parse", "--git-path", "hooks"],
            capture_output=True,
            text=True,
            timeout=15,
            check=True,
        ).stdout.strip()
    except (OSError, subprocess.SubprocessError):
        out.append(
            finding(
                "info",
                "NSS1_HOOK_SHIM_NOT_CHECKED",
                "git could not say which hooks directory it uses",
            )
        )
    else:
        if (repo_dir / used).resolve() != shim.parent.resolve():
            out.append(
                finding(
                    "error",
                    "NSS1_HOOK_SHIM_BROKEN",
                    f"git runs hooks from {used} (core.hooksPath), so this one never runs",
                    "Unset core.hooksPath, or call this hook from the configured directory.",
                )
            )

    blocks = list(_SHIM_BLOCK_RE.finditer(text))
    gates = [b.group("body") for b in blocks if b.group("kind") == _GATE_KIND]
    for body in gates:
        broken = _probe_gate_block(body)
        if broken:
            severity, message = broken
            code = "NSS1_HOOK_SHIM_BROKEN" if severity == "error" else "NSS1_HOOK_SHIM_NOT_CHECKED"
            out.append(finding(severity, code, f"spec lifecycle gate: {message}"))
    targets = [
        m.group("target")
        for block in blocks
        if block.group("kind") != _GATE_KIND
        for m in _SHIM_TARGET_RE.finditer(block.group("body"))
    ]
    if not targets and not gates:
        out.append(
            finding(
                "info",
                "NSS1_HOOK_SHIM_NOT_CHECKED",
                "carries an otaman marker but no call this check can read",
            )
        )
    for target in targets:
        script = Path(target)
        if not script.is_file():
            out.append(
                finding(
                    "error",
                    "NSS1_HOOK_SHIM_BROKEN",
                    f"calls {target}, which does not exist — the hook runs nothing",
                )
            )
        elif script.name in LIVENESS_CHECKED_HOOKS:
            verdict = probe_hook_liveness(script)
            if not verdict.ok:
                out.append(
                    finding(
                        "error" if verdict.performed else "info",
                        "NSS1_HOOK_SHIM_BROKEN"
                        if verdict.performed
                        else "NSS1_HOOK_SHIM_NOT_CHECKED",
                        verdict.reason,
                    )
                )
    return out


def _probe_gate_block(body: str) -> tuple[str, str] | None:
    """``(severity, why)`` when a lifecycle gate block cannot run its gate.

    The block quotes its paths for the shell, so they are read back with
    ``shlex``. The script is loaded by the python the hook would use, without
    running it: a gate that cannot load only says NOT CHECKED at commit time.
    """
    try:
        script_word = re.search(r"^if \[ -f (.+?) \] && command -v", body, re.MULTILINE)
        python_word = re.search(r"^_otm_py=(.+)$", body, re.MULTILINE)
        call = next(line for line in body.splitlines() if " --root " in line)
        words = shlex.split(call)
        root = Path(words[words.index("--root") + 1])
        script = Path(shlex.split(script_word.group(1))[0])
        python = shlex.split(python_word.group(1))[0]
    except (AttributeError, IndexError, StopIteration, ValueError):
        return "info", "its call could not be read by this check"

    if not script.is_file():
        return "error", f"calls {script}, which does not exist — nothing is checked"
    if not (root / "platform.yaml").is_file():
        return "error", f"points at {root}, which has no platform.yaml — nothing is checked"
    interpreter = shutil.which(python) or shutil.which("python3")
    if interpreter is None:
        return "error", f"neither {python} nor python3 can be run — nothing is checked"
    probe = "import runpy, sys, yaml; runpy.run_path(sys.argv[1], run_name='probe')"
    try:
        result = subprocess.run(
            [interpreter, "-c", probe, str(script)],
            cwd=script.parent,
            capture_output=True,
            text=True,
            errors="replace",
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return "info", f"{script.name} could not be probed ({exc})"
    if result.returncode != 0:
        lines = result.stderr.strip().splitlines()
        why = lines[-1] if lines else f"exit {result.returncode}"
        return "error", f"{script.name} cannot load under {interpreter}: {why}"
    return None


def _probe_missing_gates(repo_name: str, repo_dir: Path) -> list[DoctorWarning]:
    """A repo with some gate hooks but not all four: one was removed or replaced."""
    missing = []
    installed = 0
    for hook_name in _GATE_HOOKS:
        text = _hook_text(repo_dir / ".git" / "hooks" / hook_name)
        if f":{_GATE_KIND}:begin" in text:
            installed += 1
        else:
            missing.append(hook_name)
    if not installed:
        return []
    return [
        DoctorWarning(
            severity="error",
            code="NSS1_HOOK_SHIM_BROKEN",
            message=f"installed hooks/{name}: the spec lifecycle gate is gone from this hook",
            hint=_SHIM_HINT,
            repo=repo_name,
        )
        for name in missing
    ]


def _plugin_scripts_dir() -> Path | None:
    """Where the installed hooks live — package tree first, then dev tree."""
    here = Path(__file__).resolve().parent
    for candidate in (here / "scripts", here.parent.parent / "scripts"):
        if candidate.is_dir():
            return candidate
    return None


def check_launch_commands_have_continue_flag(otaman_root: Path) -> list[DoctorWarning]:
    """M-13b: warn when per-repo ``launch_commands`` invoke ``claude`` without
    ``-c`` / ``--continue`` / ``--resume``.

    The launcher's SSH-rebuild path rewrites commands to include ``-c``
    (see M-3); the tmux-wrap path consumes ``launch_commands`` verbatim, so
    drift in platform.yaml will silently strand a fresh session on SSH
    reconnect.
    """
    warnings: list[DoctorWarning] = []
    platform = _load_yaml(otaman_root / "platform.yaml")
    if not platform:
        return warnings

    repos = platform.get("repos") or []
    for repo in repos:
        if not isinstance(repo, dict) or repo.get("disabled"):
            continue
        name = repo.get("name", "<unnamed>")
        launch_block = repo.get("launch") or {}
        commands = launch_block.get("commands") or []
        offending = _commands_invoke_claude_without_probe(commands)
        for cmd in offending:
            if not _CONTINUE_FLAG_RE.search(cmd):
                warnings.append(
                    DoctorWarning(
                        severity="warn",
                        code="M13B_MISSING_CONTINUE_FLAG",
                        repo=name,
                        message=(
                            f"launch_commands invoke claude without -c / --continue / "
                            f"--resume: '{cmd.strip()}'. SSH reconnect into this "
                            f"tab will land in a fresh session, losing prior context."
                        ),
                        hint=(
                            "Add -c (or --continue) before the slash command, "
                            "matching the pattern in launch-agents.{sh,ps1}."
                        ),
                    )
                )

    return warnings


# ---------------------------------------------------------------------------
# entry point


def check_runtime_freshness(otaman_root: Path) -> list[DoctorWarning]:
    """session-runtime-freshness 1.1 — is the thing RUNNING the thing on disk?

    Every other check in this file inspects files, which is exactly why the
    2026-09-17 incident was invisible: thirteen sessions were running a plugin
    tree rewritten five days after they booted, and every artifact on disk was
    correct throughout. Doctor was green while no session had the heartbeat
    hook.

    The computation lives in `runtime_freshness` rather than here because
    cli's console session view renders the same verdicts from it (task 1.3,
    single-home — no second checker). This function only maps verdicts onto
    the doctor severity vocabulary.

    `not-checked` is surfaced as `info`, never dropped: a subject the checker
    could not inspect must not render as one it inspected and cleared.
    """
    from otaman_plugin.runtime_freshness import assess

    severity_for = {
        "stale": "warn",
        "skewed": "warn",
        # A halted session is blocking delivery right now and needs a human at
        # a specific pane — that is more actionable than drift, and it is the
        # one verdict here nothing else on the fleet reports.
        "halted": "error",
        "not-checked": "info",
        # QUIET is advisory by construction — it names a session that is making
        # tool calls and producing nothing, which needs a loop killed rather
        # than a human at a pane, and nothing blocks on it. It was absent here
        # and fell to the `.get` default of "warn", which overstated it against
        # its own design. Declared rather than defaulted, so the next verdict
        # added to the module fails loudly here instead of silently renting
        # someone else's severity.
        "quiet": "info",
    }
    out: list[DoctorWarning] = []
    for f in assess(otaman_root):
        if f.verdict == "fresh":
            continue
        slug = f"{f.check}_{f.verdict}".upper().replace("-", "_")
        out.append(
            DoctorWarning(
                severity=severity_for.get(f.verdict, "warn"),
                code=f"SRF_{slug}",
                message=f"{f.subject}: {f.reason}",
                hint=f.remedy,
                evidence=f.evidence,
            )
        )
    return out


def run_all_checks(otaman_root: Path) -> list[DoctorWarning]:
    """Run every plugin-side doctor check and return the combined warnings.

    This is the CLI's entry point. Order is stable across calls so the output
    is deterministic for tests.
    """
    out: list[DoctorWarning] = []
    out.extend(check_plugin_dir_consistency(otaman_root))
    out.extend(check_launch_commands_have_continue_flag(otaman_root))
    out.extend(check_installed_hooks_are_live(otaman_root))
    out.extend(check_installed_shims(otaman_root))
    out.extend(check_runtime_freshness(otaman_root))
    return out
