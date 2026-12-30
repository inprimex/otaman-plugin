"""``launch-agents.ps1 -DryRun`` previews a runner launch without spawning.

The whole script is executed against a local HTTP server standing in for the
runner. A preview used to POST /spawn for every selected repo, so "preview
without launching" started real agent sessions.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

LAUNCHER = Path(__file__).parent.parent / "scripts" / "launch-agents.ps1"
POWERSHELLS = [exe for name in ("pwsh", "powershell") if (exe := shutil.which(name))]

pytestmark = pytest.mark.skipif(not POWERSHELLS, reason="no PowerShell in this environment")

PLATFORM = """\
project: demo
repos:
  - name: demo-api
    path: ../demo-api
    owner: api-agent
    launch:
      title: demo-api
      shell: ssh
      commands:
        - claude
  - name: demo-web
    path: ../demo-web
    owner: web-agent
    launch:
      title: demo-web
      shell: ssh
      commands:
        - claude
"""

SETTINGS = """\
active_connection: "lan"

connections:
  lan:
    type: "ssh"
    ssh_client: "ssh"
    ssh_default_host: "dev@example.invalid"
    ssh_remote_root: "/srv/demo-otaman"
    runner_uri: "http://127.0.0.1:{port}"
    runner_token_source: "{token_source}"
"""


@pytest.fixture
def runner():
    requests: list[str] = []

    class Handler(BaseHTTPRequestHandler):
        def do_POST(self):
            requests.append(self.path)
            self.send_response(500)
            self.end_headers()

        def log_message(self, *_args):
            pass

    server = HTTPServer(("127.0.0.1", 0), Handler)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    try:
        yield server.server_port, requests
    finally:
        server.shutdown()
        server.server_close()


def _launch(exe: str, folder: Path, port: int, token_source: str, *args: str):
    (folder / "platform.yaml").write_text(PLATFORM, encoding="utf-8")
    (folder / "launch-settings.yaml").write_text(
        SETTINGS.format(port=port, token_source=token_source), encoding="utf-8"
    )
    command = [exe, "-NoProfile", "-NonInteractive"]
    if Path(exe).stem.lower() == "powershell":
        command += ["-ExecutionPolicy", "Bypass"]
    command += ["-File", str(LAUNCHER), "-WorkDir", str(folder), "-Filter", "demo", *args]
    # A real launch registers its folder in ~/.otaman, so give it a throwaway home.
    env = {**os.environ, "HOME": str(folder), "USERPROFILE": str(folder)}
    return subprocess.run(
        command, capture_output=True, text=True, errors="replace", timeout=60, env=env
    )


@pytest.mark.parametrize("exe", POWERSHELLS)
# The second source cannot be resolved: a preview must not need the token either,
# since the default source opens an SSH connection to read it.
@pytest.mark.parametrize("token_source", ["static:t", "env:OTAMAN_TEST_UNSET_TOKEN"])
def test_dry_run_previews_every_repo_and_never_calls_the_runner(
    exe, token_source, runner, tmp_path
):
    port, requests = runner
    result = _launch(exe, tmp_path, port, token_source, "-DryRun")
    assert requests == []
    assert result.returncode == 0, result.stdout + result.stderr
    assert "would spawn api-agent@demo-api" in result.stdout
    assert "would spawn web-agent@demo-web" in result.stdout


def test_real_launch_does_call_the_runner(runner, tmp_path):
    """Guards the test above: this setup reaches /spawn when it is not a preview."""
    port, requests = runner
    _launch(POWERSHELLS[0], tmp_path, port, "static:t")
    assert requests == ["/spawn"]
