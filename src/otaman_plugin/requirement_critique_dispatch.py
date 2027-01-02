"""The critique of an authored requirement with its design.

critique-depth-by-mistake-level 3.2. :func:`start_requirement_critique` is what a
spec-change notification calls, for one change. Where the program has turned the
critique on, it chooses one critic and starts one fresh session in a process of
its own, which writes the ``spec-requirement-critique-result`` message that
``otaman_core.requirement_critique`` reads.

Whether a session may start, which pass it is and what it cost are core's
(``otaman_core.critic_session``), and the runner reads the documents. Nothing
here blocks a notification, a dispatch or an approval: every way of not running
is a ``not-run`` message with its reason.
"""

from __future__ import annotations

import argparse
import inspect
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from otaman_plugin import critic_session_client as sessions
from otaman_plugin import spec_critique_dispatch as proposal_gate
from otaman_plugin.critic_selection import build_context, without_authors

#: The line that ties a "told once" message to its change.
_MARKER = "change: {}\n"
_HUMAN = "human"
_ANNOTATION = re.compile(r"(?<![\w@])@([A-Za-z0-9][A-Za-z0-9._-]*[A-Za-z0-9])")
#: Start refusals that say nothing new: the same text is not critiqued twice.
_SILENT = ("off", "same-text", "already-started")
#: The refusal an explicit restart must not swallow: the caller asked for a session.
_SAME_TEXT = "same-text"
#: Runner and start refusals that are a fault somebody should hear of, once.
_FAULTS = frozenset(
    {
        "bad-setting",
        "no-record",
        "no-runner",
        "no-constitution",
        "no-reply",
        "no-harness",
        "no-credential",
        "unknown-model",
        "usage-limit",
        "start-failed",
        "core-too-old",
        "shutting-down",
        "bad-reference",
        "failed-session",
        "unreadable-reply",
        "error",
    }
)


@dataclass(frozen=True)
class Started:
    """What a notification led to.

    ``status`` is ``started``, ``not-run`` (``reason`` says why, and so does a
    bus message) or ``nothing`` (no critique is due: ``reason`` says why).
    """

    status: str
    change: str
    reason: str = ""
    critic: str | None = None

    def render(self) -> str:
        who = f" ({self.critic})" if self.critic else ""
        why = f": {self.reason}" if self.reason else ""
        return f"requirement critique of {self.change}: {self.status}{who}{why}"


def constitution() -> tuple[str, str] | None:
    """``(text, version)`` of the requirement rubric this install carries."""
    return sessions.constitution("spec-requirement-critique-constitution")


# -- the program and the change -------------------------------------------


@dataclass(frozen=True)
class _Program:
    root: Path
    config: dict[str, Any]
    platform: Any

    @property
    def bus(self) -> Path:
        return proposal_gate._bus(self.root, self.config)

    def change_dir(self, change: str) -> Path | None:
        """The folder of *change* while it is not archived."""
        specs = (self.config.get("specs") or {}).get("path")
        if not specs or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]*", change):
            return None
        folder = (self.root / specs / "openspec" / "changes" / change).resolve()
        return folder if change != "archive" and folder.is_dir() else None


def _program(root: Path) -> _Program:
    config, platform = proposal_gate._load_program(root)
    return _Program(root, config, platform)


def _affected(program: _Program, change_dir: Path) -> tuple[str, ...]:
    """The repos the tasks are annotated for, as ``@repo`` or ``@otaman-repo``."""
    try:
        tasks = (change_dir / "tasks.md").read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return ()
    names = {repo.name for repo in program.platform.repos}
    found = []
    for annotation in _ANNOTATION.findall(tasks):
        for name in (annotation, annotation.removeprefix("otaman-")):
            if name in names and name not in found:
                found.append(name)
    return tuple(found)


def _proposers(root: Path, openspec: Mapping[str, Any]) -> set[str]:
    from otaman_core.change_documents import request_stems
    from otaman_core.proposal_chain import revision_chain

    return {
        str(front.get("from"))
        for stem in request_stems(openspec)
        for _, front in revision_chain(root, stem)
    }


def choose_critic(
    program: _Program, change_dir: Path, openspec: Mapping[str, Any]
) -> tuple[str | None, str]:
    """``(the one critic, "")`` or ``(None, why nobody may be asked)``.

    The spec owner and the proposers are taken out of what the policy selects
    from, so its fallback applies when that empties the choice.
    """
    from otaman_core.change_documents import change_sensitivity
    from otaman_core.verification_gates import REQUIREMENT_HOOK, select_critics

    gates = proposal_gate._load_gates(program.root)
    if gates is None or REQUIREMENT_HOOK not in gates.hooks:
        return None, f"no selection policy under hooks.{REQUIREMENT_HOOK}"
    try:
        sensitivity = change_sensitivity(program.root, openspec)
        excluded = _proposers(program.root, openspec)
    except ValueError as exc:  # SensitivityError and RevisionError
        return None, f"who may read this change cannot be told: {exc}"
    excluded.add(str(openspec.get("spec_owner") or "").strip())

    context = build_context(
        program.platform,
        affected_repos=_affected(program, change_dir),
        sensitivity=sensitivity,
    )
    gates, context = without_authors(gates, context, excluded)
    selected = select_critics(gates, REQUIREMENT_HOOK, context)
    if selected.critics:
        return selected.critics[0], ""
    why = "no eligible critic: the spec owner and the proposer are never asked"
    if sensitivity:
        why = f"no eligible critic cleared for the sensitivity class {sensitivity!r}"
        if selected.dropped_uncleared:
            why += f" (not cleared: {', '.join(selected.dropped_uncleared)})"
    if selected.could_not_evaluate:
        why += f" (undeclared: {', '.join(selected.could_not_evaluate)})"
    return None, why


# -- what is on the bus ----------------------------------------------------


def _messages(program: _Program, change: str) -> list[dict[str, Any]]:
    """Frontmatter of the change's result and not-run messages, oldest first."""
    from otaman_core.requirement_critique import RESULT_TYPE

    bus = program.bus
    found = []
    for path in [*bus.glob("*.md"), *bus.parent.glob("archive/**/*.md")]:
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeError):
            continue
        front, _ = proposal_gate._split(text)
        if front.get("type") == RESULT_TYPE and str(front.get("change")) == change:
            if not front.get("x-cc"):
                found.append((str(front.get("timestamp")), path.stem, front))
    return [front for _, _, front in sorted(found, key=lambda m: m[:2])]


def _owner(openspec: Mapping[str, Any]) -> str:
    return str(openspec.get("spec_owner") or "").strip() or _HUMAN


def _tell_human_once(program: _Program, change: str, kind: str, subject: str, body: str) -> None:
    from otaman_core.bus_stem import slugify

    slug = f"{kind}-{change}"
    marker = _MARKER.format(change)
    bus = program.bus
    for existing in bus.glob(f"*-{slugify(slug, max_len=60)}*.md"):
        if marker in existing.read_text(encoding="utf-8"):
            return
    proposal_gate._write_message(
        bus,
        recipient=_HUMAN,
        slug=slug,
        frontmatter={"type": "info"},
        subject=subject,
        body=marker + "\n" + body,
    )


def _not_run(
    program: _Program,
    change: str,
    recipient: str,
    code: str,
    reason: str,
    *,
    text: str | None = None,
    reply: str = "",
) -> Started:
    """Put *reason* where the surfaces read it. *text* marks that text as tried."""
    from otaman_core.requirement_critique import NOT_RUN, RESULT_TYPE

    reason = " ".join(reason.split())[:500] or code
    earlier = _messages(program, change)
    last = earlier[-1] if earlier else {}
    if not (last.get("verdict") == NOT_RUN and last.get("reason") == reason):
        body = f"change: {change}\nThe requirement critique did not run: {reason}"
        if reply.strip():
            body += "\n\n" + "\n".join(proposal_gate.quoted_reply(reply))
        proposal_gate._write_message(
            program.bus,
            recipient=recipient,
            slug=f"requirement-critique-not-run-{change}",
            frontmatter={
                "type": RESULT_TYPE,
                "change": change,
                "verdict": NOT_RUN,
                "reason": reason,
                **({"text": text} if text else {}),
            },
            subject=f"Requirement critique not run: {change}",
            body=body,
        )
    if code in _FAULTS or code.startswith("http-"):
        _tell_human_once(
            program,
            change,
            "requirement-critique-failed",
            f"Requirement critique not run: {change}",
            f"{reason}\n\nNothing is retried by itself, and approval is not held.",
        )
    return Started("not-run", change, reason)


# -- the notification ------------------------------------------------------


def start_requirement_critique(
    otaman_root: Path | str, change: str, *, again: bool = False
) -> Started:
    """A spec change of *change* was notified: start its critique if one is due.

    Never raises and never waits for the session. A text whose session did not
    run is not tried again by a later notification. *again* is for an explicit
    command only: it starts a failed critique of an unchanged text once more,
    unless one is still running or a result of that text is on the bus.
    """
    root = Path(otaman_root).resolve()
    try:
        return _start(root, change, again)
    except Exception as exc:  # noqa: BLE001 - a notification must go on
        return Started("not-run", change, f"{type(exc).__name__}: {exc}")


def _start(root: Path, change: str, again: bool) -> Started:
    try:
        from otaman_core import critic_session
        from otaman_core.verification_gates import KIND_REQUIREMENT

        settings = critic_session.load_session_settings(root, kind=KIND_REQUIREMENT)
    except (ImportError, TypeError):
        return Started("nothing", change, "the installed otaman-core has no requirement critique")
    if not settings.on and not settings.problems:
        return Started("nothing", change, "not turned on for this program")

    from otaman_core.spec_lifecycle import is_research, openspec_is_unreadable, read_openspec

    program = _program(root)
    change_dir = program.change_dir(change)
    if change_dir is None:
        return Started("nothing", change, "no change of that name that is not archived")
    path = change_dir / ".openspec.yaml"
    if not path.is_file():
        return Started("nothing", change, "not a change with a stage")
    if openspec_is_unreadable(path):
        return _not_run(program, change, _HUMAN, "unreadable-change", f"{path} cannot be read")
    openspec = read_openspec(path)
    if is_research(openspec):
        return Started("nothing", change, "a research change is not critiqued")
    if openspec.get("stage") != "authored":
        return Started("nothing", change, f"stage {openspec.get('stage')!r}, not 'authored'")
    owner = _owner(openspec)

    if settings.problems:
        reason = "; ".join(settings.problems)
        _tell_human_once(
            program,
            change,
            "requirement-critique-setting",
            f"Requirement critique setting is wrong: {change}",
            f"- {reason}\n\nNo requirement critique starts until it is corrected.",
        )
        return _not_run(program, change, owner, "setting-told", reason)

    from otaman_core.change_documents import documents_digest, requirement_documents

    try:
        documents = requirement_documents(change_dir)
    except (OSError, UnicodeError) as exc:
        return _not_run(program, change, owner, "no-documents", f"a document cannot be read: {exc}")
    digest = documents_digest(documents)
    if not again and any(m.get("text") == digest for m in _messages(program, change)):
        return Started("nothing", change, "this text was already tried")

    critic, why = choose_critic(program, change_dir, openspec)
    if critic is None:
        return _not_run(program, change, owner, "not-eligible", why)

    # A core without the argument must not be passed it: it would raise.
    restart = again and "again" in inspect.signature(critic_session.may_start_session).parameters
    decision = critic_session.may_start_session(
        root,
        change,
        critic=critic,
        kind=KIND_REQUIREMENT,
        change_dir=change_dir,
        **({"again": True} if restart else {}),
    )
    if not decision.allowed:
        if again and not restart and decision.code == _SAME_TEXT:
            why = "core-too-old: the installed otaman-core cannot start the same text again"
            return Started("not-run", change, why)
        if decision.code in _SILENT:
            return Started("nothing", change, decision.reason)
        return _not_run(program, change, owner, decision.code, decision.reason)
    if sessions.runner_endpoint() is None:
        reason = f"no runner: {sessions.endpoint_path()} is missing or incomplete"
        return _not_run(program, change, owner, "no-runner", reason)
    if constitution() is None:
        reason = "this install carries no spec-requirement-critique-constitution to send"
        return _not_run(program, change, owner, "no-constitution", reason)

    sessions.spawn_detached(
        ["session", str(root), change, critic, *(["--again"] if restart else [])],
        module="otaman_plugin.requirement_critique_dispatch",
    )
    return Started("started", change, "a fresh session; the result comes by bus", critic)


# -- the session -----------------------------------------------------------


def run_session(otaman_root: Path | str, change: str, critic: str, *, again: bool = False) -> int:
    """Ask the runner for the session and record what comes back. Lasts as long."""
    root = Path(otaman_root).resolve()
    program = _program(root)
    change_dir = program.change_dir(change)
    if change_dir is None:
        print(f"{change}: no such change any more", flush=True)
        return 3
    from otaman_core.change_documents import documents_digest, requirement_documents
    from otaman_core.spec_lifecycle import read_openspec

    owner = _owner(read_openspec(change_dir / ".openspec.yaml"))
    try:
        digest = documents_digest(requirement_documents(change_dir))
        done = _run(program, change, change_dir, critic, owner, digest, again)
    except Exception as exc:  # noqa: BLE001 - nobody else would hear of it
        done = _not_run(program, change, owner, "error", f"{type(exc).__name__}: {exc}")
    print(done.render(), flush=True)
    return 3 if done.status == "not-run" else 0


def _run(
    program: _Program,
    change: str,
    change_dir: Path,
    critic: str,
    owner: str,
    digest: str,
    again: bool,
) -> Started:
    endpoint, rubric = sessions.runner_endpoint(), constitution()
    if endpoint is None or rubric is None:
        reason = "no runner endpoint or no constitution to send"
        return _not_run(program, change, owner, "no-runner", reason)
    reply = sessions.start_session(
        endpoint,
        {
            "kind": "requirement",
            "otaman_root": str(program.root),
            "change": change,
            "change_dir": str(change_dir),
            "critic": critic,
            "constitution": rubric[0],
            **({"again": True} if again else {}),
        },
    )
    if reply.record_error:
        from otaman_core.critic_session import COST_RECORD

        _tell_human_once(
            program,
            change,
            "requirement-critique-record",
            f"Critic session not recorded: {change}",
            f"The cost record {program.root / COST_RECORD} could not be written: "
            f"{reply.record_error}\n\nThe line stays without an outcome and counts "
            "toward the limit.",
        )
    if reply.started is None:
        reason = f"{reply.reason}. A session may have run; see the cost record"
        return _not_run(program, change, owner, "no-reply", reason, text=digest)
    if not reply.started:
        # Core had just allowed the restart, so same-text here means the runner
        # did not pass it on; that is written down, not swallowed.
        if reply.code in _SILENT and not (again and reply.code == _SAME_TEXT):
            return Started("nothing", change, reply.reason)
        reason = f"{reply.code}: {reply.reason}"
        return _not_run(program, change, owner, reply.code, reason, text=digest)
    # From here the session ran, on the text the runner says it read.
    read = reply.text or digest
    if reply.outcome != "completed":
        reason = f"the session of pass {reply.pass_index} ended {reply.outcome}: {reply.reason}"
        return _not_run(program, change, owner, "failed-session", reason, text=read)
    try:
        findings = [
            proposal_gate.CritiqueFinding(*row)
            for row in sessions.parse_findings(reply.findings or "")
        ]
        written = record_result(
            program.root,
            change,
            critic,
            findings,
            level=reply.level,
            model=reply.model,
            pass_index=reply.pass_index,
            text=read,
            constitution_version=rubric[1],
            session=reply.session,
            reply=reply.findings or "",
        )
    except ValueError as exc:  # CritiqueError too
        reason = f"the session's reply could not be recorded: {exc}"
        return _not_run(
            program,
            change,
            owner,
            "unreadable-reply",
            reason,
            text=read,
            reply=reply.findings or "",
        )
    return Started("recorded", change, written.name, critic)


def record_result(
    otaman_root: Path | str,
    change: str,
    critic: str,
    findings: list[proposal_gate.CritiqueFinding],
    *,
    level: int | None,
    model: str | None,
    pass_index: int | None,
    text: str,
    constitution_version: str,
    session: str | None,
    reply: str = "",
) -> Path:
    """Write the result to the change's spec owner, in the shape core reads."""
    from otaman_core.requirement_critique import NOT_LOOKED_FOR, RESULT_TYPE
    from otaman_core.spec_lifecycle import read_openspec

    program = _program(Path(otaman_root).resolve())
    change_dir = program.change_dir(change)
    openspec = read_openspec(change_dir / ".openspec.yaml") if change_dir else {}
    verdict = proposal_gate.derive_verdict(findings)
    lines = [
        f"verdict: {verdict}",
        "kind: requirement",
        f"level: {level}",
        f"model: {model}",
        f"critic: {critic!r}",
        f"constitution_version: {constitution_version!r}",
        f"pass_index: {pass_index}",
        f"session: {session}",
        *proposal_gate.finding_lines(findings),
        NOT_LOOKED_FOR,
        *proposal_gate.quoted_reply(reply),
    ]
    written = proposal_gate._write_message(
        program.bus,
        sender=critic,
        recipient=_owner(openspec),
        slug=f"requirement-critique-result-{change}",
        frontmatter={
            "type": RESULT_TYPE,
            "change": change,
            "verdict": verdict,
            "level": level,
            "model": model,
            "pass": pass_index,
            "text": text,
        },
        subject=f"Requirement critique: {change} — {verdict}",
        body="\n".join(lines),
    )
    if verdict == "fail" and _approved(change_dir, openspec):
        _tell_human_once(
            program,
            change,
            "requirement-critique-late-fail",
            f"Requirement critique failed after approval: {change}",
            f"The verdict came when the change was already approved. Read `{written.stem}` "
            f"or run `otaman spec status`. Nothing is held.",
        )
    return written


def _approved(change_dir: Path | None, openspec: Mapping[str, Any]) -> bool:
    """Past approval. A change that is gone from the changes folder is."""
    from otaman_core.spec_lifecycle import spec_approved_reached

    return change_dir is None or spec_approved_reached(openspec)


def main(argv: list[str] | None = None) -> int:
    """``start``: exit 0, or 3 when a due critique does not run."""
    parser = argparse.ArgumentParser(prog="python -m otaman_plugin.requirement_critique_dispatch")
    commands = parser.add_subparsers(dest="command", required=True)
    start = commands.add_parser("start", help="a spec change was notified")
    start.add_argument("root")
    start.add_argument("change")
    start.add_argument(
        "--again", action="store_true", help="start a failed critique of an unchanged text again"
    )
    start.add_argument("--quiet", action="store_true", help="say nothing when none is due")
    run = commands.add_parser("session", help="(started by start) ask the runner")
    run.add_argument("root")
    run.add_argument("change")
    run.add_argument("critic")
    run.add_argument("--again", action="store_true")
    args = parser.parse_args(argv)
    if args.command == "session":
        return run_session(args.root, args.change, args.critic, again=args.again)
    done = start_requirement_critique(args.root, args.change, again=args.again)
    if not (args.quiet and done.status == "nothing"):
        print(done.render())
    return 3 if done.status == "not-run" else 0


__all__ = [
    "Started",
    "choose_critic",
    "constitution",
    "main",
    "record_result",
    "run_session",
    "start_requirement_critique",
]


if __name__ == "__main__":
    sys.exit(main())
