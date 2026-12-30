"""Environment helpers for tests that run the bash hooks on any OS."""

from __future__ import annotations

import os
import shutil
from pathlib import Path


def hook_path(*dirs: object) -> str:
    """A PATH with *dirs* first, then the basic Unix tools.

    Git Bash on Windows expects a Windows PATH (`;`, drive letters). Given
    `C:\\stub:/usr/bin:/bin` it never finds the stub, so the hook cannot
    identify the agent, allows the write, and a deny test fails for a reason
    that has nothing to do with the hook.
    """
    if os.name != "nt":
        return ":".join([*map(str, dirs), "/usr/bin", "/bin"])
    bash = Path(shutil.which("bash") or "bash").resolve()
    git = next((p for p in bash.parents if (p / "usr" / "bin" / "bash.exe").is_file()), None)
    if git is None:
        raise RuntimeError("Git Bash is needed to run the hook tests on Windows")
    tools = [git / "usr" / "bin", git / "bin", git / "mingw64" / "bin", git / "cmd"]
    return ";".join(map(str, [*dirs, *tools]))
