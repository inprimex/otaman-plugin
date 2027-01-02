"""The plugin's side of a fresh critic session (spec-proposal-constitutional-gate 1.7).

The runner starts the session (``POST /critic-sessions``) and replies when it
ends, which can take ten minutes. Filing a proposal must not wait for that, so
:func:`spawn_detached` runs the caller of :func:`start_session` as a process of
its own that outlives whoever filed.

Nothing here decides whether a session may start or writes the cost record:
``otaman_core.critic_session`` does both, and the runner calls it.
"""

from __future__ import annotations

import http.client
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

#: Longer than the runner's 600 s session limit, as the runner asks. No retry.
CLIENT_TIMEOUT_S = 660.0

_PROPOSAL_RUBRIC = "spec-critique-constitution"
_FENCE = re.compile(r"```(?:yaml|yml|json)?[ \t]*\n(.*?)\n[ \t]*```", re.DOTALL)


def constitution(rubric: str = _PROPOSAL_RUBRIC) -> tuple[str, str] | None:
    """``(text, version)`` of the *rubric* this install carries, or ``None``."""
    here = Path(__file__).resolve().parent
    for base in (here, here.parent.parent):  # wheel layout, then source tree
        try:
            text = (base / "skills" / rubric / "SKILL.md").read_text(encoding="utf-8")
        except OSError:
            continue
        version = re.search(r"^version:\s*[\"']?([\w.-]+)", text, re.MULTILINE)
        if version:
            return text, version.group(1)
    return None


@dataclass(frozen=True)
class Endpoint:
    host: str
    port: int
    token: str


def endpoint_path() -> Path:
    return Path.home() / ".otaman" / "runner.endpoint"


def runner_endpoint() -> Endpoint | None:
    """Where the local runner listens, or ``None`` when none has said so."""
    try:
        lines = endpoint_path().read_text(encoding="utf-8").splitlines()
        fields = dict(line.strip().split("=", 1) for line in lines if "=" in line)
        return Endpoint(fields["host"], int(fields["port"]), fields["token"])
    except (OSError, KeyError, ValueError):
        return None


@dataclass(frozen=True)
class Reply:
    """What became of one request.

    ``started`` is ``None`` when the request was sent and no reply came: nobody
    here knows whether a session ran.
    """

    started: bool | None
    code: str
    reason: str = ""
    outcome: str | None = None
    session: str | None = None
    findings: str | None = None
    record_error: str | None = None
    model: str | None = None
    level: int | None = None
    pass_index: int | None = None
    #: The digest of the documents a requirement session read.
    text: str | None = None


def start_session(
    endpoint: Endpoint, payload: Mapping[str, Any], *, timeout: float = CLIENT_TIMEOUT_S
) -> Reply:
    """Ask the runner for one session and wait for it to end."""
    host = f"[{endpoint.host}]" if ":" in endpoint.host else endpoint.host
    request = urllib.request.Request(
        f"http://{host}:{endpoint.port}/critic-sessions",
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {endpoint.token}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    # The runner is on this machine: a proxy from the environment must not see
    # the token or the proposal.
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    try:
        with opener.open(request, timeout=timeout) as response:  # noqa: S310 - http only
            body = json.loads(response.read().decode("utf-8"))
    except urllib.error.HTTPError as exc:
        try:
            detail = json.loads(exc.read().decode("utf-8")).get("error") or exc.reason
        except (ValueError, AttributeError, OSError):
            detail = exc.reason
        if exc.code == 404 and "otaman folder" not in str(detail):
            detail = f"{detail} (a runner without critic sessions?)"
        return Reply(False, f"http-{exc.code}", f"the runner refused the request: {detail}")
    except urllib.error.URLError as exc:
        if isinstance(exc.reason, ConnectionRefusedError):
            return Reply(False, "no-runner", "no runner is listening on the endpoint it declared")
        return Reply(None, "no-reply", f"no reply from the runner: {exc.reason}")
    except (OSError, ValueError, http.client.HTTPException) as exc:
        return Reply(None, "no-reply", f"no reply from the runner: {type(exc).__name__}: {exc}")
    if not isinstance(body, dict) or not isinstance(body.get("started"), bool):
        return Reply(None, "no-reply", "the runner's reply could not be read")
    return Reply(
        body["started"],
        str(body.get("code") or ""),
        str(body.get("reason") or ""),
        body.get("outcome"),
        body.get("session"),
        body.get("findings"),
        body.get("record_error"),
        model=body.get("model"),
        level=body.get("level"),
        pass_index=body.get("pass_index"),
        text=body.get("text"),
    )


def parse_findings(raw: str) -> list[tuple[int, str, str]]:
    """``(item, result, note)`` from a session's reply, fenced or not.

    Raises :class:`ValueError` when the reply is not the constitution's output.
    """
    import yaml

    fenced = _FENCE.search(raw)
    try:
        data = yaml.safe_load(fenced.group(1) if fenced else raw)
        rows = data["findings"]
        found = [(int(r["item"]), str(r["result"]), str(r.get("note") or "")) for r in rows]
    except (yaml.YAMLError, TypeError, KeyError, AttributeError) as exc:
        raise ValueError(f"not the constitution's output ({type(exc).__name__})") from exc
    if not found or any(result not in ("pass", "fail", "comment") for _, result, _ in found):
        raise ValueError("not the constitution's output (no findings, or an unknown result)")
    return found


def spawn_detached(
    args: Sequence[str], *, module: str = "otaman_plugin.spec_critique_dispatch"
) -> None:
    """Run ``python -m <module> <args>`` on its own.

    A new session, no inherited pipes: it goes on when the caller exits, and its
    output is kept in ``~/.otaman/logs/critic-sessions.log``.
    """
    log = Path.home() / ".otaman" / "logs" / "critic-sessions.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(p for p in sys.path if p)}
    detach: dict[str, Any] = (
        {"creationflags": subprocess.DETACHED_PROCESS | subprocess.CREATE_NEW_PROCESS_GROUP}
        if os.name == "nt"
        else {"start_new_session": True}
    )
    with open(log, "ab") as handle:
        subprocess.Popen(
            [sys.executable, "-m", module, *args],
            stdin=subprocess.DEVNULL,
            stdout=handle,
            stderr=handle,
            env=env,
            **detach,
        )
