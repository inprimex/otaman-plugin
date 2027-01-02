"""The scaffolder takes the otaman folder under the name its help gives.

The help said ``--otaman-root`` and only ``--maestro-root`` was parsed.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

import pytest

from otaman_plugin import scaffold_launcher as sl

REPO = Path(__file__).resolve().parent.parent


def program(tmp_path: Path) -> Path:
    meta = tmp_path / "meta"
    meta.mkdir()
    (meta / "platform.yaml").write_text("project: p\n", encoding="utf-8")
    return meta


@pytest.mark.parametrize("flag", ["--otaman-root", "--maestro-root"])
def test_either_spelling_is_used(tmp_path, flag):
    meta = program(tmp_path)
    target = tmp_path / "launcher"
    assert sl.main([str(target), flag, str(meta)]) == 0
    assert (target / "platform.yaml").read_text(encoding="utf-8") == "project: p\n"
    settings = (target / "launch-settings.yaml").read_text(encoding="utf-8")
    assert f'local_root: "{meta.as_posix()}"' in settings


@pytest.mark.parametrize("flag", ["--otaman-root", "--maestro-root"])
def test_otaman_launcher_takes_it(tmp_path, flag):
    """cli reads the accepted flags from this scaffolder's options."""
    otaman_cli = pytest.importorskip("otaman_cli")
    import otaman_core

    meta = program(tmp_path)
    sources = [REPO / "src", *(Path(m.__file__).parents[1] for m in (otaman_cli, otaman_core))]
    env = {
        **os.environ,
        "HOME": str(tmp_path),
        "USERPROFILE": str(tmp_path),
        "PYTHONPATH": os.pathsep.join(str(s) for s in sources),
    }
    r = subprocess.run(
        [
            sys.executable,
            "-c",
            "import sys; from otaman_cli.main import main; sys.exit(main())",
            "launcher",
            str(tmp_path / "launcher"),
            flag,
            str(meta),
        ],
        cwd=meta,
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=60,
    )
    assert r.returncode == 0, r.stdout + r.stderr
    assert (tmp_path / "launcher" / "platform.yaml").is_file()
