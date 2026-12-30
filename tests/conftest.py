"""Shared pytest fixtures for hook subprocess tests."""

from __future__ import annotations

import os
import stat
import sys
from pathlib import Path

import pytest

_CORE_SRC = str(Path(__file__).resolve().parent.parent.parent / "otaman-core" / "src")

# The stub `otaman` executables below run the interpreter RUNNING THE TESTS,
# not `#!/usr/bin/env python3`.
#
# The hooks are invoked with PATH restricted to the stub dir plus
# /usr/bin:/bin, so `env python3` resolved to the SYSTEM python rather than
# the venv pytest is running under. On Linux CI that happened to be new
# enough to import otaman_core; on macOS it is the Xcode CLT python, which is
# not (`from datetime import UTC` is 3.11+). The stub then exited non-zero,
# `resolve_enforcement_identity` returned 1, and every ownership/blocked hook
# took its `|| exit 0` FAIL-OPEN path — so 13 tests asserting a deny saw an
# allow. The hooks were behaving correctly for an unresolvable identity; the
# fixture simply never gave them one.
#
# Pinning to sys.executable makes the stub independent of whatever python
# happens to sit in /usr/bin, which is the only thing these fixtures ever
# wanted from it.
_STUB_SHEBANG = f"#!{sys.executable}"


def _install_stub(stub: Path, text: str) -> None:
    """Write *text* as an executable. Windows cannot use a `#!C:\\...` line, so
    there the Python goes beside a small bash wrapper that runs it."""
    if os.name == "nt":
        script = stub.with_name("_otaman_stub.py")
        script.write_text(text, encoding="utf-8")
        python = Path(sys.executable).as_posix()
        text = (
            "#!/usr/bin/env bash\n"
            'export PYTHONUTF8=1 USERPROFILE="${USERPROFILE:-$(cygpath -w "$HOME")}"\n'
            f'exec "{python}" "{script.as_posix()}" "$@"\n'
        )
    stub.write_text(text, encoding="utf-8", newline="\n")
    stub.chmod(stub.stat().st_mode | stat.S_IEXEC | stat.S_IXGRP | stat.S_IXOTH)


# bus-test-isolation 4.2: adopt the shared otaman_core.testing primitive
# (autouse `isolate_bus` fixture, discovered by name) in place of the
# interim env-strip-only fixture (deploy-agent broadcast 20260816T193911).
# Unlike the interim fixture, isolate_bus PINS OTAMAN_ROOT at a fresh tmp
# sandbox (not just stripped) and exports OTAMAN_TEST_MODE so a resolver
# call that slips past the fixture still refuses any non-tmp root. Tests
# that exercise this repo's own scripts/_resolve.py (MAESTRO_ROOT-based,
# unrelated env var) or that set OTAMAN_ROOT/MAESTRO_ROOT explicitly are
# unaffected — their own monkeypatch calls run after this autouse fixture
# and win.
from otaman_core.testing import isolate_bus  # noqa: E402, F401


@pytest.fixture
def otaman_stub_bin(tmp_path):
    """A fake `otaman` executable, on its own PATH-prependable directory,
    implementing only `whoami --resolve-only` (F013).

    Delegates to the real `otaman_core.identity.resolve_enforcement_identity()`
    — the same function the real CLI wraps (see
    otaman-cli/src/otaman_cli/commands/status_cluster.py
    `_cmd_whoami_resolve_only`) — rather than reimplementing the resolution
    logic in the test. This exercises the hooks' actual shell-out contract
    without depending on whatever otaman-cli release happens to be
    pipx-installed on the machine running the tests (which may predate the
    --resolve-only flag entirely and would otherwise silently print its full
    human-readable `whoami` banner instead of erroring).
    """
    bin_dir = tmp_path / "_stub_bin"
    bin_dir.mkdir()
    stub = bin_dir / "otaman"
    _install_stub(
        stub,
        f"""{_STUB_SHEBANG}
import sys
sys.path.insert(0, {_CORE_SRC!r})
if sys.argv[1:] == ["whoami", "--resolve-only"]:
    from otaman_core.identity import resolve_enforcement_identity
    result = resolve_enforcement_identity()
    if result.agent:
        print(result.agent)
        sys.exit(0)
    sys.exit(1)
sys.exit(2)
""",
    )
    return bin_dir


@pytest.fixture
def otaman_stale_stub_bin(tmp_path):
    """A fake `otaman` simulating a pre-F013 CLI build: it doesn't recognize
    `--resolve-only` and falls through to printing a multi-line human-
    readable banner instead of erroring (the real failure mode observed
    from a stale pipx-installed otaman-cli during development of this fix).

    Used to prove resolve_enforcement_identity() in _resolve.sh fails
    closed (treats this as unresolved) rather than misparsing the banner as
    a garbage agent identity.
    """
    bin_dir = tmp_path / "_stale_stub_bin"
    bin_dir.mkdir()
    stub = bin_dir / "otaman"
    _install_stub(
        stub,
        f"""{_STUB_SHEBANG}
print("  ──────────────────────────────────────")
print("    Otaman: plugin-agent")
print("  ──────────────────────────────────────")
""",
    )
    return bin_dir
