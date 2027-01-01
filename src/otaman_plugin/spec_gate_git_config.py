"""The git settings that keep a plain merge in a specs repo behind the gate.

git runs no hook that can refuse a fast-forward, so the specs repo is told not
to make one: ``merge.ff=false`` turns a plain ``git merge`` into a merge commit,
which ``pre-merge-commit`` can refuse, and ``pull.ff=only`` keeps ``git pull``
fast-forwarding as before. An explicit ``--ff`` is a deliberate bypass that
``pre-push`` still refuses.
"""

from __future__ import annotations

import subprocess
from pathlib import Path

#: ``(key, value otaman sets, what is lost when the user's value differs)``.
SETTINGS = (
    ("merge.ff", "false", "a plain `git merge` that can fast-forward is NOT gated, only its push"),
    ("pull.ff", "only", "`git pull` does not keep to fast-forwards"),
)
_FALSE_WORDS = ("false", "no", "off", "0")


def matches(value: str, wanted: str) -> bool:
    low = value.strip().lower()
    return low in _FALSE_WORDS if wanted == "false" else low == wanted


def local_value(repo_dir: Path, key: str) -> str | None:
    """The repo's own setting, or None when it has none."""
    result = subprocess.run(
        ["git", "-C", str(repo_dir), "config", "--local", "--get", key],
        capture_output=True,
        text=True,
    )
    return result.stdout.strip() if result.returncode == 0 else None


def set_local(repo_dir: Path, key: str, value: str) -> bool:
    return (
        subprocess.run(
            ["git", "-C", str(repo_dir), "config", "--local", key, value],
            capture_output=True,
            text=True,
        ).returncode
        == 0
    )
