"""Does an installed git hook actually RUN? (no-silent-success 1.1)

Existence is not liveness. The haulops incident (deploy-agent
20260921T184535) had three hooks installed, readable, executable — and
completely inert, because the wheel shipped the entry points without
`_resolve.sh`, which every one of them sources. `find_maestro_root` was
never defined, `PROJECT_ROOT="$(find_maestro_root)" || exit 0` took the
exit, and every surface reported the install as fine.

So this probes the property that matters: source the hook's dependencies
and confirm the function it dies without is defined. Used by BOTH
`otaman init` (install-time error) and `otaman doctor` (visible failure),
because a check that only runs at install cannot catch a bundle that
degrades afterwards.

Pure enough to test: `probe_hook_liveness` takes the paths, runs one
short bash, and returns a verdict. No I/O beyond the probe itself.
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

#: The function every shipped hook obtains from `_resolve.sh` and cannot
#: proceed without. If sourcing does not define it, the hook is inert.
REQUIRED_FUNCTION = "find_maestro_root"

#: Hooks that source `_resolve.sh` and are therefore subject to this check.
LIVENESS_CHECKED_HOOKS = (
    "post-commit-hook.sh",
    "spec-change-hook.sh",
    "check-branch.sh",
    "session-start-specs-drain.sh",
)

#: Hooks that ship by the PLUGIN TREE rather than by the wheel, and therefore
#: cannot be found relative to an installed package's `scripts/`.
#:
#: THE DISTINCTION IS THE BUG THIS FIXES. The three git hooks are
#: force-included into the wheel (pyproject `[tool.hatch.build.targets.wheel.
#: force-include]`); session hooks live in `hooks/` and reach a tenant through
#: `plugin-tree.tar.gz`, which is a different artifact at a different path.
#: `locate_hook` searched only `scripts/` and its `../hooks/` sibling — correct
#: in a dev checkout, where that sibling exists, and wrong on every WHEEL
#: install, where it does not.
#:
#: Measured on this tenant 2026-12-23: the hook was present and live at
#: ~/.otaman/otaman-plugin-tree/hooks/session-start-specs-drain.sh while doctor
#: reported NSS1_HOOK_INERT at severity error, with a remedy about
#: force-including `_resolve.sh` that could never fix it because the premise was
#: wrong. Found by spec-agent's clean-CE E2E (20261223T110506), where it sent
#: them looking for a packaging defect that did not exist.
#:
#: A false alarm erodes this check faster than a miss would — the same argument
#: `_resolve_sh_for`'s docstring already makes one function down.
TREE_RESIDENT_HOOKS = frozenset({"session-start-specs-drain.sh"})


@dataclass(frozen=True)
class Liveness:
    """Verdict for one hook.

    ``performed`` is the distinction no-silent-success exists for: a check
    that could not run (no bash, unreadable script) is NOT a pass and NOT a
    failure — it is its own state, and callers must render it as such rather
    than as OK or as silence.
    """

    ok: bool
    performed: bool
    reason: str

    @property
    def state(self) -> str:
        if not self.performed:
            return "not-checked"
        return "live" if self.ok else "inert"


def hook_search_paths(
    scripts_dir: Path, hook_name: str, *, tree_dir: Path | None = None
) -> list[Path]:
    """Every location *hook_name* could legitimately be installed at.

    Ordered by how a real install resolves: the package's own `scripts/`, the
    dev checkout's `hooks/` sibling, then the declared plugin TREE's `hooks/`.
    """
    paths = [scripts_dir / hook_name, scripts_dir.parent / "hooks" / hook_name]
    if tree_dir is not None:
        paths.append(tree_dir / "hooks" / hook_name)
    return paths


def locate_hook(scripts_dir: Path, hook_name: str, *, tree_dir: Path | None = None) -> Path | None:
    """Where a checked hook lives, or ``None`` when nowhere was searchable.

    `scripts/` for the git hooks, `hooks/` for the session hooks — and for a
    :data:`TREE_RESIDENT_HOOKS` entry that is the plugin TREE's `hooks/`, which
    is a different artifact from the wheel and must be supplied by the caller
    (`tree_dir`).

    Returns the `scripts/` path when a WHEEL-shipped hook is missing, so a
    genuinely absent git hook still reports against a sensible location rather
    than vanishing from the check.

    Returns ``None`` when a tree-resident hook is not found AND no tree was
    available to look in. That is "did not check", not "inert" — reporting a
    definite negative about a place we could not see is the no-silent-success
    failure in its own checker.
    """
    for candidate in hook_search_paths(scripts_dir, hook_name, tree_dir=tree_dir):
        if candidate.is_file():
            return candidate
    if hook_name in TREE_RESIDENT_HOOKS and tree_dir is None:
        return None
    return scripts_dir / hook_name


def _resolve_sh_for(hook_path: Path) -> Path | None:
    """Where *hook_path* actually sources `_resolve.sh` from.

    Hooks in `scripts/` source it as a sibling; hooks in `hooks/` source
    `../scripts/_resolve.sh`. Probing only the sibling location reported every
    `hooks/`-resident script as inert — a FALSE ALARM, which erodes the check
    faster than missing one would: an install gate that cries wolf gets
    disabled, and then the real haulops shape sails through.
    """
    for candidate in (
        hook_path.parent / "_resolve.sh",
        hook_path.parent.parent / "scripts" / "_resolve.sh",
    ):
        if candidate.is_file():
            return candidate
    return None


def dead_interpreter(hook: Path) -> str | None:
    """Why git cannot start *hook*: its shebang names a program that is not there.

    ``None`` when it can start, and when there is no shebang (git then uses
    ``sh``). Not judged on Windows, where Git reads the shebang itself and looks
    the program up by name on its own PATH.
    """
    if os.name == "nt":
        return None
    try:
        with open(hook, "rb") as handle:
            first = handle.readline(4096)
    except OSError:
        return None
    if not first.startswith(b"#!"):
        return None
    # Only blanks separate: a CR from a Windows line ending is part of the name,
    # which is exactly why such a hook does not start.
    words = [os.fsdecode(w) for w in first[2:].rstrip(b"\n").replace(b"\t", b" ").split(b" ") if w]
    if not words:
        return None

    program = words[0]
    # git runs a hook from the top of the work tree.
    path = hook.parent.parent.parent / program
    missing = None
    if not (path.is_file() and os.access(path, os.X_OK)):
        missing = program
    elif Path(program).name == "env":
        named = (w.removeprefix("-S") for w in words[1:])
        target = next((w for w in named if w and not w.startswith("-") and "=" not in w), None)
        if target and shutil.which(target) is None:
            missing = target
    if missing is None:
        return None
    return f"its shebang names {missing!r}, which cannot be run, so git cannot run this hook"


def probe_hook_liveness(hook_path: Path) -> Liveness:
    """Can *hook_path* load its dependencies and define REQUIRED_FUNCTION?

    Sources the hook's own resolver the way the hook does, rather than
    executing the hook — running a post-commit hook to test it would write
    bus messages as a side effect.
    """
    if not hook_path.is_file():
        return Liveness(False, True, f"{hook_path.name} is not installed at {hook_path}")

    resolve = _resolve_sh_for(hook_path)
    if resolve is None:
        # Report against the path the hook would source, so the message names
        # somewhere real rather than a location we never looked.
        resolve = hook_path.parent / "_resolve.sh"
    if not resolve.is_file():
        # The haulops shape exactly: entry point present, dependency absent.
        return Liveness(
            False,
            True,
            f"{hook_path.name} sources _resolve.sh, which is missing from {resolve.parent} — "
            "so the hook is inert: it would run and do nothing",
        )

    bash = shutil.which("bash")
    if not bash:
        return Liveness(False, False, "no bash on PATH — hook liveness could not be checked")

    try:
        probe = subprocess.run(
            [bash, "-c", f'source "{resolve}" >/dev/null 2>&1; declare -F {REQUIRED_FUNCTION}'],
            capture_output=True,
            text=True,
            timeout=15,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return Liveness(False, False, f"hook liveness could not be checked: {exc}")

    if probe.returncode != 0:
        return Liveness(
            False,
            True,
            f"sourcing _resolve.sh did not define {REQUIRED_FUNCTION}() — "
            f"{hook_path.name} would exit 0 without doing anything",
        )
    return Liveness(True, True, f"{hook_path.name} loads its dependencies and can resolve a root")
