"""one-command-upgrade 3.9: the plugin's launcher prints the version difference.

The whole of ``launch-agents.ps1`` is run, with ``ssh.exe`` and ``otaman`` as
scripts on PATH. The words are otaman-cli's; what the launcher owes is to hand
it the server's record, print what it says, and never hold or stop a launch.
"""

from __future__ import annotations

import os
import sys
import time
from pathlib import Path

import pytest
import test_launch_ps1_dry_run as ps1

pytestmark = pytest.mark.skipif(
    not ps1.POWERSHELLS or os.name == "nt",
    reason="needs PowerShell and stand-in commands that are shell scripts",
)

LINE = "otaman releases: this machine v1.0.0, the server v2.0.0. Nothing was installed."
RECORD = "release: v2.0.0\nchannel: ce\n"

#: Records how it was called; answers for the record file only.
SSH = """#!/bin/sh
echo "$@" >> "$STAND_IN/ssh.log"
for last; do :; done
[ "$last" = 'cat ~/.otaman/release.yaml' ] || exit 1
sleep {sleep}
cat "$STAND_IN/server.yaml" 2>/dev/null
"""

#: ``launcher resolve --compare-release`` as otaman-cli 450 answers it.
OTAMAN = """#!{python}
import os, sys
from pathlib import Path
if sys.argv[1:4] != ["launcher", "resolve", "--compare-release"]:
    sys.exit(0)
record = sys.stdin.read()
(Path(os.environ["STAND_IN"]) / "compared").write_text(record)
if {old}:
    print("usage: launch-resolve.py", file=sys.stderr)
    sys.exit(2)
print({line!r} if "v2.0.0" in record else "the server not readable")
"""


def launch(tmp_path, monkeypatch, *args, record=RECORD, sleep=0, old=False, otaman=True):
    stand_in = tmp_path / "bin"
    stand_in.mkdir()
    (stand_in / "ssh.exe").write_text(SSH.format(sleep=sleep))
    if otaman:
        (stand_in / "otaman").write_text(OTAMAN.format(python=sys.executable, line=LINE, old=old))
    for script in stand_in.iterdir():
        script.chmod(0o755)
    if record is not None:
        (stand_in / "server.yaml").write_text(record)
    # Nothing of this machine's own otaman may answer for the stand-in.
    path = [d for d in os.environ["PATH"].split(os.pathsep) if not (Path(d) / "otaman").exists()]
    monkeypatch.setenv("PATH", os.pathsep.join([str(stand_in), *path]))
    monkeypatch.setenv("STAND_IN", str(stand_in))
    started = time.monotonic()
    result = ps1._launch(
        ps1.POWERSHELLS[0], tmp_path, 1, "static:t", "-NoRunner", "-NoConsole", *args
    )
    return result, stand_in, time.monotonic() - started


def calls(stand_in):
    log = stand_in / "ssh.log"
    return log.read_text().splitlines() if log.exists() else []


def test_the_difference_is_printed_and_the_launch_goes_on(tmp_path, monkeypatch):
    result, stand_in, _ = launch(tmp_path, monkeypatch)
    assert LINE in result.stdout, result.stdout + result.stderr
    assert (stand_in / "compared").read_text().strip() == RECORD.strip()
    [asked] = [c for c in calls(stand_in) if "release.yaml" in c]
    assert "BatchMode=yes" in asked and "dev@example.invalid" in asked
    assert "Building 2 sessions" in result.stdout.split(LINE)[1]


def test_a_record_that_cannot_be_read_is_handed_on_as_empty(tmp_path, monkeypatch):
    result, stand_in, _ = launch(tmp_path, monkeypatch, record=None)
    assert "the server not readable" in result.stdout, result.stdout + result.stderr
    assert (stand_in / "compared").read_text().strip() == ""


def test_a_server_that_does_not_answer_is_given_up_on(tmp_path, monkeypatch):
    result, _, took = launch(tmp_path, monkeypatch, sleep=40)
    assert "the server not readable" in result.stdout, result.stdout + result.stderr
    assert "Building 2 sessions" in result.stdout
    assert took < 30


def test_a_cli_that_cannot_compare_yet_shows_nothing(tmp_path, monkeypatch):
    result, _, _ = launch(tmp_path, monkeypatch, old=True)
    assert "usage:" not in result.stdout + result.stderr
    assert "otaman releases" not in result.stdout
    assert "Building 2 sessions" in result.stdout


@pytest.mark.parametrize("args,otaman", [(("-DryRun",), True), ((), False)])
def test_no_connection_is_made_for_a_preview_or_without_the_cli(
    tmp_path, monkeypatch, args, otaman
):
    _, stand_in, _ = launch(tmp_path, monkeypatch, *args, otaman=otaman)
    assert [c for c in calls(stand_in) if "release.yaml" in c] == []
