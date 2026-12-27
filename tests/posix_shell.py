"""One answer to "is there a bash here that can run our hook scripts?".

The suite had THREE answers and two of them were wrong on Windows:

    shutil.which("bash")                      -> C:\\Windows\\System32\\bash.exe
    ["bash", str(HOOK)]                       -> the same, via PATH
    a Git-bash path list, then which("bash")  -> correct (test_user_activity_hook)

`System32\\bash.exe` is the **WSL launcher**, not a POSIX shell. On a runner with
no WSL distribution installed it prints, in UTF-16LE, "Windows Subsystem for
Linux has no installed distributions" and exits 1 — so the hook never runs and
the test reads that message as its output. In the 2026-12-27 run it produced
`json.decoder.JSONDecodeError: Expecting value: line 1 column 1` from
`s = "W\\x00i\\x00n\\x00d\\x00o\\x00w\\x00s\\x00 \\x00S\\x00u\\x00b..."`, which is
why the cause survived this long: the visible error names JSON, not bash.

So `shutil.which("bash")` answers "is something called bash on PATH", and
nothing in the suite was asking that question. The question is whether a bash
here can RUN A SCRIPT, and the only way to answer it is to run one — the same
reasoning as #169's "gate the capability, not the file", one layer deeper:
#169 gated on `which("bash") is None`, which is False on Windows, so the gate
opened and the tests failed anyway.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

#: Checked before PATH. Git for Windows ships a real POSIX bash; the runner has
#: it at the first of these. Absolute POSIX paths are listed too so a Linux or
#: macOS box never pays for the PATH lookup or the probe below.
_CANDIDATES = (
    r"C:\Program Files\Git\bin\bash.exe",
    r"C:\Program Files\Git\usr\bin\bash.exe",
    r"C:\Program Files (x86)\Git\bin\bash.exe",
    "/usr/bin/bash",
    "/bin/bash",
)


def _runs_a_script(candidate: str) -> bool:
    """Whether *candidate* executes a trivial POSIX script and says so.

    Deliberately behavioural. Sniffing for ``System32`` would also catch the
    WSL stub today, but it is a proxy for the property we need and would miss
    the next shell that exists without working. Timeout because the WSL stub
    can block on a first-run prompt rather than returning.
    """
    try:
        proc = subprocess.run(
            [candidate, "-c", "printf ok"],
            capture_output=True,
            timeout=30,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return proc.returncode == 0 and proc.stdout.strip() == b"ok"


def _resolve() -> str | None:
    for candidate in _CANDIDATES:
        if Path(candidate).is_file():
            return candidate
    found = shutil.which("bash")
    # Only the PATH fallback is probed: the candidates above are known-good
    # installs, and probing on every Linux import would spawn a process per
    # test module for no information.
    if found is not None and _runs_a_script(found):
        return found
    return None


#: Absolute path to a usable bash, or None. Resolved once per session.
BASH: str | None = _resolve()

#: Reason string for `pytest.mark.skipif`, so every suite words it the same.
NO_BASH_REASON = (
    "no POSIX bash available (on Windows `bash` on PATH is the WSL launcher, "
    "which cannot run these hooks)"
)


def bash_or_skip() -> str:
    """Return a usable bash or skip the calling test.

    For suites that resolve per-test rather than at import.
    """
    import pytest

    if BASH is None:
        pytest.skip(NO_BASH_REASON)
    return BASH
