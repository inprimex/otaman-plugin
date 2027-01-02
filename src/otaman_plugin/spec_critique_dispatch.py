"""Stage-2 critic dispatch (spec-proposal-constitutional-gate, JTBD-57; JTBD-59).

Two entry points, each usable from Python or ``python -m``:

- :func:`dispatch_critique` — call it once a ``spec-change-request`` is on the
  bus. Runs Stage 1, selects the critic(s) by the declared policy, writes one
  ``review-request`` per critic, and reports every layer that did not run.
- :func:`record_critique_result` — the way back. The critic hands in findings;
  the ``spec-proposal-critique-result`` message that the console reads is
  written from the request, so policy and pass come from the record.

Where the program turns critic sessions on (``verification-gates.yaml``,
``session.auto-start: true``), dispatch asks the runner for a fresh headless
session per critic instead of asking an agent that is already running. The
request to the runner is made by a process of its own (``python -m ...
sessions``), so filing never waits for the session.

Comment-never-block (D1): nothing here refuses a proposal. A critique that
cannot run is reported, and the proposal stays in the human queue.
"""

from __future__ import annotations

import argparse
import inspect
import json
import os
import re
import shlex
import sys
import threading
from collections.abc import Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import TYPE_CHECKING, Any

from otaman_plugin import critic_session_client as sessions
from otaman_plugin.critic_selection import (
    SPEC_CRITIQUE_HOOK,
    CriticChoice,
    build_context,
    cofounder_stack,
    select_critic,
    without_authors,
)

if TYPE_CHECKING:
    from otaman_core.spec_gate import LintResult

#: The versioned rubric skill (design D3). Referenced by id only — this
#: module never reads the skill file; the critic session does that itself.
CONSTITUTION_SKILL_ID = "tech-startup:spec-critique-constitution"

#: The critic-persona skill the dispatched session runs.
CRITIC_SKILL_ID = "spec-critique"

#: Design D2's hard cap — a 3rd pass is refused, not attempted.
MAX_PASSES = 2

#: Requirement text: "emitting a `spec-proposal-critique-result` bus message."
#: Until otaman-core's ``VALID_TYPES`` lists it, every bus writer refuses it.
CRITIQUE_RESULT_TYPE = "spec-proposal-critique-result"

VERDICTS = ("pass", "fail", "has-comments")

#: critique-depth-by-mistake-level: every result says what no critic looked for.
NOT_LOOKED_FOR = "not looked for: conflicts with code, data and other requirements"

#: The sensitivity class that runs the 4-layer stack (JTBD-59).
COFOUNDER_ONLY = "cofounder-only"
_SENDER = "otaman"


def stage1_passed(lint_result: LintResult) -> bool:
    """Whether Stage 1 passed and Stage 2 may run.

    A "pass" is the absence of any error-level finding — a `warn`-only
    result (e.g. a malformed-but-present outcome id) still triggers Stage 2;
    Stage 1's own score/tier is advisory context for the critic, not the
    gate itself (D1: Stage 1 "failures" are what return to the proposer
    immediately, per the spec-proposal-gate delta).
    """
    return not any(f.level == "error" for f in lint_result.findings)


# `select_critic` MOVED to `otaman_plugin.critic_selection` (csp 1.2).
#
# It is not re-exported from here. A re-export is how the old rule would have
# survived as something to edit, and the whole task was retiring the local rule
# in favour of core's declared policies. Import it from its home.


@dataclass(frozen=True)
class CritiqueDispatch:
    """A Stage-2 dispatch request envelope, ready for `otaman send`.

    ``type`` is ``review-request``: a registered type that, unlike
    ``task-assignment``, never makes the bridge spawn a session.
    """

    to: str
    change: str
    pass_index: int
    subject: str
    body: str
    type: str = "review-request"


def build_critique_dispatch(
    *,
    change: str,
    critic: str,
    pass_index: int,
    proposal_summary: str,
) -> CritiqueDispatch:
    """Build the dispatch envelope for one critique pass.

    Raises :class:`ValueError` if ``pass_index`` is outside the D2 cap
    (1 or 2) — the same bound `otaman_core.spec_gate.record_critic_cost`
    enforces, so a caller can't dispatch a pass it could never bill.
    """
    if pass_index < 1 or pass_index > MAX_PASSES:
        raise ValueError(f"pass_index must be 1..{MAX_PASSES} (D2 cap), got {pass_index}")

    subject = f"spec-critique-request: {change} (pass {pass_index}/{MAX_PASSES})"
    body = (
        f"Run the `{CRITIC_SKILL_ID}` skill against `{change}` "
        f"using `{CONSTITUTION_SKILL_ID}`.\n\n"
        f"This is a FRESH session — you have no context from the proposer "
        f"beyond what follows. Critique pass {pass_index} of a {MAX_PASSES}-pass "
        f"maximum (D2). If you wrote this proposal, refuse and report instead "
        f"of critiquing.\n\n"
        f"## Proposal\n\n{proposal_summary}\n"
    )
    return CritiqueDispatch(
        to=critic,
        change=change,
        pass_index=pass_index,
        subject=subject,
        body=body,
    )


@dataclass(frozen=True)
class CritiqueFinding:
    """One rubric-item result, mirroring the constitution's output shape."""

    item: int
    result: str  # "pass" | "fail" | "comment"
    note: str


@dataclass(frozen=True)
class CritiqueResultMessage:
    """The critic's reply envelope — ``type`` is the spec-mandated value."""

    to: str
    cc: tuple[str, ...]
    subject: str
    body: str
    type: str = CRITIQUE_RESULT_TYPE


def derive_verdict(findings: list[CritiqueFinding]) -> str:
    """Overall verdict from per-item findings, per the constitution's rule."""
    if any(f.result == "fail" for f in findings):
        return "fail"
    if any(f.result == "comment" for f in findings):
        return "has-comments"
    return "pass"


def record_critique_cost(
    *,
    change: str,
    critic: str,
    pass_index: int,
    input_tokens: int,
    output_tokens: int,
    usd: float,
    at: str,
    platform_config: Mapping[str, Any] | None = None,
) -> Any:
    """Build the cost record for one completed critic invocation (lrb 1.6).

    The dispatcher owns the invocation and its tokens, so the dispatcher bills.
    The route is resolved through core's `effective_route` — the single
    resolution point the cli doctor and the bridge dispatch also read — rather
    than re-parsed from config here.

    Returns the record; emitting it is the caller's, matching core's own split
    ("this module owns the shape, not the transport").

    Degrades to an unrouted record rather than failing: a telemetry record that
    cannot name its route is still worth having, and losing the cost line
    because routing config is absent would be a worse trade than a null route.
    """
    from otaman_core.spec_gate import record_critic_cost

    # core's `Route.id` INLINE, with no local wrapper — spec-agent's 2.1 gate
    # wants it grep-guardable that no call site formats a route key by hand,
    # and a surviving helper is the drift seed: the next person edits the
    # helper, not the type (core 20261003T022741).
    #
    # `.id` is INSIDE the try deliberately. A core predating #121 raises
    # AttributeError here and lands on None — not on a hand-rolled fallback,
    # which would write keys COLLIDING with core's once the bundle catches up
    # (a local invocation under the off-tenant key). A null route is honestly
    # lossy; a wrong key is silently wrong.
    route_key: str | None = None
    if platform_config is not None:
        try:
            from otaman_core.llm_router import effective_route

            resolved = effective_route(platform_config, critic)
            route_key = resolved.id if resolved is not None else None
        except Exception:  # noqa: BLE001 - router config absent/malformed, or pre-#121 core
            route_key = None

    return record_critic_cost(
        change=change,
        critic=critic,
        pass_index=pass_index,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        usd=usd,
        at=at,
        route=route_key,
    )


def build_critique_result(
    *,
    change: str,
    proposer: str,
    critic: str,
    pass_index: int,
    constitution_version: str,
    findings: list[CritiqueFinding],
    policy: str | None = None,
    session: str | None = None,
    reply: str = "",
    level: int | None = None,
    model: str | None = None,
) -> CritiqueResultMessage:
    """Build the `spec-proposal-critique-result` reply envelope (D1, D3).

    Addressed to the proposer (the human queue's approval stays with
    whoever owns that decision) with `spec-agent` CC'd — spec-agent owns
    tasks.md/queue reconciliation and otaman-cli's console surface (1.3)
    reads the attached metadata from there, per D6 (no parallel state
    store; this rides the existing bus + change-file substrate).
    """
    verdict = derive_verdict(findings)
    lines = [
        f"verdict: {verdict}",
        "kind: proposal",
        # A running agent's level and model are nobody's to declare.
        f"level: {level or 'not declared'}",
        f"model: {model or 'not known'}",
        f"critic: {critic!r}",
        *([f"policy: {policy}"] if policy else []),
        f"constitution_version: {constitution_version!r}",
        f"pass_index: {pass_index}",
        f"session: {session or 'none (an agent in a running session, not a fresh critic)'}",
        *finding_lines(findings),
        NOT_LOOKED_FOR,
        *quoted_reply(reply),
    ]
    body = "\n".join(lines)
    subject = f"Critique: {change} — {verdict}"
    return CritiqueResultMessage(to=proposer, cc=("spec-agent",), subject=subject, body=body)


def finding_lines(findings: list[CritiqueFinding]) -> list[str]:
    """The ``findings:`` block of a result, as the surfaces read it."""
    lines = ["findings:"]
    for f in findings:
        lines.append(f"  - item: {f.item}")
        lines.append(f"    result: {f.result}")
        lines.append(f"    note: {f.note!r}")
    return lines


def quoted_reply(reply: str) -> list[str]:
    """The whole reply, so that no remark outside the rubric is dropped. Quoted,
    so that readers of the other lines cannot take one of these for theirs."""
    if not reply.strip():
        return []
    return ["reply as the critic returned it:", *(f"> {x}" for x in reply.strip().splitlines())]


class CritiqueError(ValueError):
    """The dispatcher or result recorder could not do its job."""


@dataclass(frozen=True)
class Layer:
    """One review layer: ``ran``, ``requested``, ``pending`` or ``not-run``."""

    layer: str
    state: str
    who: tuple[str, ...] = ()
    reason: str = ""

    def render(self) -> str:
        who = f" ({', '.join(self.who)})" if self.who else ""
        why = f": {self.reason}" if self.reason else ""
        return f"{self.layer}: {self.state}{who}{why}"


@dataclass(frozen=True)
class DispatchReport:
    """What :func:`dispatch_critique` did.

    ``status`` is ``dispatched``, ``already-dispatched``, ``stage1-failed``,
    ``pass-limit``, ``not-started`` (no fresh session could start; the layers
    say why) or ``no-critic`` (then ``reason`` is one of
    ``critic_selection``'s reason codes). ``fallback`` is empty unless the
    hook's fallback policy was used; then it says why.
    """

    status: str
    proposal: str
    title: str
    pass_index: int = 0
    policy: str | None = None
    critics: tuple[str, ...] = ()
    requests: tuple[str, ...] = ()
    layers: tuple[Layer, ...] = ()
    reason: str = ""
    score: int | None = None
    findings: tuple[str, ...] = ()
    fallback: str = ""

    @property
    def not_run(self) -> tuple[Layer, ...]:
        return tuple(layer for layer in self.layers if layer.state == "not-run")

    def render(self) -> str:
        head = f"critique {self.status}: {self.title}"
        if self.critics:
            head += f" -> {', '.join(self.critics)}"
        if self.policy:
            head += f" [policy {self.policy}]"
        if self.pass_index:
            head += f" (pass {self.pass_index}/{MAX_PASSES})"
        lines = [head]
        if self.fallback:
            lines.append(f"  fallback: {self.fallback}")
        if self.reason:
            lines.append(f"  reason: {self.reason}")
        lines += [f"  {layer.render()}" for layer in self.layers]
        lines += [f"  stage-1 {finding}" for finding in self.findings]
        return "\n".join(lines)


# -- reading the program ---------------------------------------------------


def _bus(root: Path, config: Mapping[str, Any]) -> Path:
    rel = (config.get("communication") or {}).get("bus_path", ".agents/bus")
    return root / rel / "active"


def _split(text: str) -> tuple[dict[str, Any], str]:
    import yaml

    match = re.match(r"^---\n(.*?)\n---\n?(.*)\Z", text, re.DOTALL)
    if not match:
        return {}, text
    try:
        front = yaml.safe_load(match.group(1))
    except yaml.YAMLError:
        return {}, match.group(2)
    return (front if isinstance(front, dict) else {}), match.group(2)


def _load_program(root: Path) -> tuple[dict[str, Any], Any]:
    """``(platform.yaml mapping, core PlatformConfig)``."""
    import yaml
    from otaman_core.owner_paths import parse_platform_config

    path = root / "platform.yaml"
    try:
        data = yaml.safe_load(path.read_text(encoding="utf-8"))
        return data, parse_platform_config(data)
    except (OSError, yaml.YAMLError, ValueError, TypeError, AttributeError) as exc:
        raise CritiqueError(f"cannot read {path}: {exc}") from exc


def _load_gates(root: Path) -> Any | None:
    """The parsed ``verification-gates.yaml``; ``None`` when the file is absent."""
    import yaml
    from otaman_core.verification_gates import VerificationGatesError, parse_verification_gates

    path = root / "verification-gates.yaml"
    if not path.is_file():
        return None
    try:
        return parse_verification_gates(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, yaml.YAMLError, VerificationGatesError) as exc:
        raise CritiqueError(f"{path} does not parse: {exc}") from exc


def _find_message(bus: Path, stem: str) -> Path:
    name = stem if stem.endswith(".md") else f"{stem}.md"
    for path in (Path(name), bus / name, *sorted(bus.parent.glob(f"archive/**/{name}"))):
        if path.is_file():
            return path
    raise CritiqueError(f"no bus message {stem!r} under {bus.parent}")


def _chain(root: Path, stem: str) -> tuple[list[str], str]:
    """``(the request and all it revises, why that cannot be followed)``.

    The last stem is the one the proposal is known by. A wrong ``revises``
    leaves the request alone in its chain; core refuses it a session.
    """
    try:
        from otaman_core.proposal_chain import RevisionError, request_chain
    except ImportError:
        return [stem], ""  # a core without `revises`
    try:
        return request_chain(root, stem), ""
    except RevisionError as exc:
        return [stem], str(exc)


def _requests_for(bus: Path, chain: list[str]) -> dict[int, list[tuple[str, dict[str, str]]]]:
    """``{pass: [(request stem, its gate record)]}`` for the proposal of *chain*.

    That is every request that revises the same first one, not only those
    *chain* passes through.
    """
    found: dict[int, list[tuple[str, dict[str, str]]]] = {}
    paths = [
        *bus.glob("*critique-request*.md"),
        *bus.parent.glob("archive/**/*critique-request*.md"),
    ]
    for path in paths:
        record = _gate_record(path.read_text(encoding="utf-8"))
        same = record.get("proposal") in chain or record.get("first") == chain[-1]
        if same and record.get("pass", "").isdigit():
            found.setdefault(int(record["pass"]), []).append((path.stem, record))
    return found


def _gate_record(text: str) -> dict[str, str]:
    """The ``key: value`` lines under a request's ``## Gate record`` heading."""
    match = re.search(r"^## Gate record\n\n(.*?)(?:\n\n|\Z)", text, re.MULTILINE | re.DOTALL)
    if not match:
        return {}
    return dict(line.split(": ", 1) for line in match.group(1).splitlines() if ": " in line)


def _write_message(
    bus: Path,
    *,
    recipient: str,
    slug: str,
    frontmatter: Mapping[str, Any],
    subject: str,
    body: str,
    sender: str = _SENDER,
    stem_recipient: str | None = None,
) -> Path:
    """Write one validated bus message; never overwrites."""
    import yaml
    from otaman_core.bus_stem import build_stem, slugify
    from otaman_core.validate_message import validate_message_before_write

    now = datetime.now(timezone.utc)
    base = build_stem(
        timestamp=now.strftime("%Y%m%dT%H%M%S"),
        sender=sender,
        recipient=stem_recipient or recipient,
        slug=slugify(slug, max_len=60),
    )
    bus.mkdir(parents=True, exist_ok=True)
    (bus / "acks").mkdir(exist_ok=True)
    suffix = 1
    while True:
        stem = base if suffix == 1 else f"{base}-{suffix}"
        front = {
            "id": stem,
            "from": sender,
            "to": recipient,
            "priority": "normal",
            "timestamp": now.strftime("%Y-%m-%dT%H:%M:%SZ"),
            "status": "pending",
            **frontmatter,
        }
        header = yaml.safe_dump(front, sort_keys=False, allow_unicode=True)
        content = f"---\n{header}---\n\n## Subject: {subject}\n\n{body.rstrip()}\n"
        errors = validate_message_before_write(content)
        if errors:
            raise CritiqueError(f"bus refuses the message: {'; '.join(errors)}")
        try:
            with open(bus / f"{stem}.md", "x", encoding="utf-8") as handle:
                handle.write(content)
            return bus / f"{stem}.md"
        except FileExistsError:
            suffix += 1


# -- entry point 1: dispatch -----------------------------------------------


def _stage1(
    body: str, title: str, platform: Any, root: Path | None = None
) -> tuple[LintResult, list[str]]:
    """Core's lint, and every declared repo the proposal routes to."""
    from otaman_core.spec_gate import DEFAULT_REQUIRED_FIELDS, lint_proposal, proposal_from_scr

    names = [repo.name for repo in platform.repos]
    mapping = proposal_from_scr(body, subject=title)
    # `outcome` is assigned at authoring, so a proposer cannot supply it (the
    # same narrowing `otaman propose` applies when it prints the score).
    required = tuple(f for f in DEFAULT_REQUIRED_FIELDS if f != "outcome")
    # A cited JTBD id resolves against this program's register, not the one
    # around the working directory. An older core has no way to be told.
    program = (
        {"program_root": root}
        if root and "program_root" in inspect.signature(lint_proposal).parameters
        else {}
    )
    result = lint_proposal(mapping, platform_repos=names, required_fields=required, **program)
    # With `known_repos`, core matches every declared name, one-word ones too.
    # Asked for separately: that reading drops undeclared names, and the lint
    # above has to see them to report `unknown-repo`.
    if "known_repos" in inspect.signature(proposal_from_scr).parameters:
        by_name = proposal_from_scr(body, subject=title, known_repos=frozenset(names))
        return result, list(by_name.get("affected_repos") or [])
    affected = [r for r in mapping.get("affected_repos") or [] if r in names]
    # An older core reads the Routing section by position. Add the declared
    # repos named elsewhere in it, so their owners are not lost as critics.
    # One-word names are ordinary words too, so those count only as core found them.
    routing = str(mapping.get("routing") or "")
    named = [
        n for n in names if "-" in n and re.search(rf"(?<![\w-]){re.escape(n)}(?![\w-])", routing)
    ]
    return result, list(dict.fromkeys(affected + named))


def stage1_report(otaman_root: Path | str, body: str, title: str) -> dict[str, Any]:
    """The Stage-1 score of a proposal body and the findings that lowered it.

    For the author, at filing time. Never raises: ``score`` is ``None`` and
    ``text`` says why when the proposal could not be scored.
    """
    root = Path(otaman_root).resolve()
    try:
        _, platform = _load_program(root)
        lint, _ = _stage1(body, title, platform, root)
    except Exception as exc:  # noqa: BLE001 - advisory; the proposal is filed
        reason = f"{type(exc).__name__}: {exc}"
        return {"score": None, "findings": [], "text": f"Stage-1 gate: not scored ({reason})"}
    findings = [f"{f.level}: {f.message} [{f.code}]" for f in lint.findings]
    text = "\n".join(
        [f"Stage-1 gate: {lint.score}/100 {lint.tier}", *(f"  {line}" for line in findings)]
    )
    return {"score": lint.score, "tier": lint.tier, "findings": findings, "text": text}


def _quote(path: Path | str) -> str:
    """One shell word. On Windows, double quotes and ``/`` work in bash and cmd."""
    if os.name == "nt":
        return f'"{Path(path).as_posix()}"'
    return shlex.quote(str(path))


def _fallback_reason(
    platform: Any,
    gates: Any,
    affected: list[str],
    *,
    proposer: str,
    authors: frozenset[str],
    sensitivity: str | None,
    used: str | None,
) -> str:
    """Why the first policy picked nobody and *used* was applied instead."""
    from otaman_core.verification_gates import select_critics

    hook = gates.hooks[SPEC_CRITIQUE_HOOK]
    primary = hook.sensitivity_overrides.get(sensitivity, hook.primary)
    # The same selection without the fallback, so core says what happened.
    alone = replace(gates, hooks={SPEC_CRITIQUE_HOOK: replace(hook, fallback=None)})
    context = build_context(
        platform, affected_repos=tuple(affected), proposer=proposer, sensitivity=sensitivity
    )
    earlier = authors - {proposer}
    alone, context = without_authors(alone, context, earlier)
    first = select_critics(alone, SPEC_CRITIQUE_HOOK, context)
    if primary == "stakeholder-affected" and not affected:
        why = "no declared repo was recognised in the Routing section"
    elif first.could_not_evaluate:
        why = f"undeclared input: {', '.join(first.could_not_evaluate)}"
    elif first.dropped_uncleared:
        why = f"no clearance for {sensitivity!r}: {', '.join(first.dropped_uncleared)}"
    elif first.excluded_proposer:
        why = f"it selected only the proposer, {proposer}, who cannot review their own proposal"
    elif earlier:
        why = f"it selected nobody but those who wrote it: {', '.join(sorted(authors))}"
    else:
        why = "it selected nobody"
    return f"{primary} picked no critic ({why}); {used} was used instead"


def _result_command(root: Path, request: str) -> str:
    return (
        f"{_quote(sys.executable)} -m otaman_plugin.spec_critique_dispatch result "
        f"{_quote(root)} {request} --findings findings.json"
    )


def _authors(root: Path, stem: str, proposer: str) -> frozenset[str]:
    """Everyone whose request this one revises, and its own sender.

    A person may revise an agent's request, and that agent still wrote the text.
    """
    try:
        from otaman_core.proposal_chain import RevisionError, revision_chain
    except ImportError:
        return frozenset({proposer})  # a core without `revises`
    try:
        return frozenset(str(front.get("from")) for _, front in revision_chain(root, stem))
    except RevisionError:
        return frozenset({proposer})  # core refuses such a request a session


def _copied(root: Path, recipients: tuple[str, ...], sensitivity: str) -> tuple[str, ...]:
    """Those of *recipients* who may have a copy of a result of class *sensitivity*."""
    if not sensitivity:
        return recipients
    try:
        cleared = _load_gates(root).cleared_for(sensitivity)
    except (AttributeError, CritiqueError):  # no gates file, or one that does not parse
        return ()  # clearance unknown is not cleared
    return tuple(r for r in recipients if r in cleared)


def _filed_sensitivity(root: Path, stem: str, front: Mapping[str, Any]) -> tuple[str | None, str]:
    """``(the class the request carries, inherited included; why that cannot be told)``."""
    try:
        from otaman_core.sensitivity import proposal_sensitivity
    except ImportError:
        if "revises" in front:
            return None, "the installed otaman-core cannot read the class a revision inherits"
        value = front.get("sensitivity")
        if "sensitivity" in front and not (isinstance(value, str) and value.strip()):
            return None, f"{stem} carries an unreadable sensitivity: {value!r}"
        return value, ""
    try:
        return proposal_sensitivity(root, stem), ""
    except ValueError as exc:
        return None, str(exc)


def dispatch_critique(
    otaman_root: Path | str,
    proposal: str,
    *,
    sensitivity: str | None = None,
    next_pass: bool = False,
) -> DispatchReport:
    """Run the gate for one filed proposal and request the critique(s).

    *proposal* is the ``spec-change-request`` message stem (or path). Calling
    again is safe: it reports ``already-dispatched``. *next_pass* asks for the
    second and last pass. The sensitivity class is the one core reads from the
    request, inherited from what it revises included; when that cannot be told,
    no critic is asked and the layers say why. *sensitivity* may name a class for
    a request that carries none, never replace one it carries. Raises
    :class:`CritiqueError` when the proposal or the program cannot be read, the
    class given contradicts the filed one, or the bus refuses a message.
    """
    root = Path(otaman_root).resolve()
    config, platform = _load_program(root)
    bus = _bus(root, config)
    path = _find_message(bus, proposal)
    front, body = _split(path.read_text(encoding="utf-8"))
    if front.get("type") != "spec-change-request":
        raise CritiqueError(f"{path.name} is not a spec-change-request")
    stem = path.stem
    proposer = str(front.get("from") or "")
    filed, class_unknown = _filed_sensitivity(root, stem, front)
    if sensitivity and filed and sensitivity != filed:
        raise CritiqueError(f"{path.name} is filed as {filed!r}, not {sensitivity!r}")
    sensitivity = sensitivity or filed
    match = re.search(r"^## Subject:\s*(?:Spec change request:\s*)?(.+?)\s*$", body, re.MULTILINE)
    if not match:
        raise CritiqueError(f"{path.name} has no '## Subject:' line")
    title = match.group(1)

    chain, bad_reference = _chain(root, stem)
    authors = _authors(root, stem, proposer)
    first = chain[-1]
    done = _requests_for(bus, chain)
    # What was asked for this request itself, as against its whole proposal.
    own = {
        number: mine
        for number, entries in done.items()
        if (mine := [entry for entry in entries if entry[1].get("proposal") == stem])
    }
    last = max(done, default=0)
    # A start that never ran uses no pass: asking for the next one tries it again.
    never_ran = bool(last) and all(
        record.get("session-state") == "not-started" for _, record in _latest(done[last])
    )
    if own and not next_pass:
        asked = max(own)
        records = [record for _, record in _latest(own[asked])]
        return DispatchReport(
            "already-dispatched",
            stem,
            title,
            pass_index=asked,
            policy=records[0].get("policy"),
            critics=tuple(record.get("critic", "") for record in records),
            requests=tuple(name for name, _ in _latest(own[asked])),
            layers=_session_layers(records),
            fallback=records[0].get("fallback", ""),
        )
    pass_index = last if never_ran else last + 1
    if pass_index > MAX_PASSES:
        used_up = f"{MAX_PASSES} critique passes already requested; a third is refused"
        # A revision that gets no review at all must not look merely unreviewed.
        gates = _load_gates(root)
        if not own and gates is not None and SPEC_CRITIQUE_HOOK in gates.hooks:
            _tell_human_once(
                bus,
                first,
                "critic-session-passes",
                f"Critic not run: {title}",
                f"proposal: {first}\n\nrequest: {stem}\n{used_up} for this proposal.",
            )
        return DispatchReport(
            "pass-limit",
            stem,
            title,
            layers=(Layer("critic", "not-run", reason=used_up), Layer("human", "pending")),
            reason=used_up,
        )

    lint, affected = _stage1(body, title, platform, root)
    if not stage1_passed(lint):
        return DispatchReport(
            "stage1-failed",
            stem,
            title,
            score=lint.score,
            layers=(
                Layer("deterministic", "ran", reason=f"score {lint.score}/100, failed"),
                Layer("critic", "not-run", reason="Stage 1 did not pass"),
                Layer("human", "pending"),
            ),
            findings=tuple(f"{f.level}: {f.message} [{f.code}]" for f in lint.findings),
        )

    gates = _load_gates(root)
    if class_unknown:
        # Whoever is asked might not be cleared for it, so nobody is.
        choice = CriticChoice(
            reason=f"the sensitivity class of the proposal cannot be told: {class_unknown}"
        )
    else:
        choice = select_critic(
            platform,
            affected,
            proposer=proposer,
            authors=authors,
            config=gates,
            sensitivity=sensitivity,
        )
    # Every affected owner reviews; any other policy names one critic's worth.
    critics = choice.critics if choice.policy == "stakeholder-affected" else choice.critics[:1]
    why = ""
    if not critics:
        why = choice.reason or "no eligible critic"
        if choice.missing_inputs:
            why += f" (undeclared: {', '.join(choice.missing_inputs)})"
        if choice.dropped_uncleared:
            why += f" (no clearance for {sensitivity!r}: {', '.join(choice.dropped_uncleared)})"

    fallback = ""
    if choice.fell_back:
        fallback = _fallback_reason(
            platform,
            gates,
            affected,
            proposer=proposer,
            authors=authors,
            sensitivity=sensitivity,
            used=choice.policy,
        )

    layers = [Layer("deterministic", "ran", reason=f"score {lint.score}/100")]
    peer = "cleared-peer" if sensitivity == COFOUNDER_ONLY else "critic"
    if sensitivity == COFOUNDER_ONLY:
        stack_reason = why
        if gates is not None and SPEC_CRITIQUE_HOOK in gates.hooks:
            context = build_context(
                platform, affected_repos=tuple(affected), proposer=proposer, sensitivity=sensitivity
            )
            peers, context = without_authors(gates, context, authors - {proposer})
            stack = cofounder_stack(
                peers, context, hook=SPEC_CRITIQUE_HOOK, self_critique_agent=proposer or None
            )
            stack_reason = next(
                (x.reason for x in stack.layers if x.layer == "cleared-peer" and x.reason), why
            )
        if proposer and proposer != "human":
            layers.append(Layer("self-critique", "requested", (proposer,)))
        else:
            layers.append(Layer("self-critique", "not-run", reason="no proposing agent"))
    else:
        stack_reason = why
    selected = critics
    plan = _plan_sessions(root, stem, critics, pass_index, chain)
    if not critics:
        layers.append(Layer(peer, "not-run", reason=stack_reason))
    elif not plan.on:
        why_none = f"{plan.off_reason}; asked in a running session instead"
        layers.append(Layer(peer, "not-run", critics, f"no fresh session: {why_none}"))
        if bad_reference:
            why_wrong = f"wrong revises reference: {bad_reference}"
            layers.append(Layer(peer, "not-run", critics, why_wrong))
    else:
        critics = plan.start
        if plan.start and plan.blocked:
            layers.append(Layer(peer, "not-run", plan.start, plan.blocked))
        elif plan.start:
            layers.append(
                Layer(peer, "requested", plan.start, "fresh session; the result comes by bus")
            )
        if plan.left_out:
            layers.append(Layer(peer, "not-run", plan.left_out, plan.limit_reason))
        layers += [Layer(peer, "not-run", (who,), reason) for who, reason in plan.refused]
    layers.append(Layer("human", "pending"))

    requests: list[str] = []
    for critic in critics:
        dispatch = build_critique_dispatch(
            change=title, critic=critic, pass_index=pass_index, proposal_summary=body.strip()
        )
        record = (
            f"## Gate record\n\nproposal: {stem}\nproposer: {proposer}\npass: {pass_index}\n"
            f"policy: {choice.policy}\ncritic: {critic}\n"
            + (f"first: {first}\n" if first != stem else "")
            + ("mode: fresh-session\n" if plan.on else "")
            + (f"sensitivity: {sensitivity}\n" if sensitivity else "")
            + (f"fallback: {fallback}\n" if fallback else "")
        )

        # A running agent is not asked when a fresh session does the review:
        # its copy is the record of the request, and says so.
        kind = "info" if plan.on else dispatch.type

        def write(
            text: str, critic: str = critic, subject: str = dispatch.subject, kind: str = kind
        ) -> Path:
            return _write_message(
                bus,
                recipient=critic,
                slug=f"critique-request-{title}",
                frontmatter={"type": kind},
                subject=subject,
                body=text,
            )

        if plan.on:
            written = write(
                f"{record}\nA fresh headless session is reviewing this proposal under your "
                "name. Do not critique it yourself; nothing is asked of you.\n"
            )
            requests.append(written.stem)
            continue
        written = write(f"{record}\n{dispatch.body}")
        # The command names the request, which has a name only once written.
        written.write_text(
            written.read_text(encoding="utf-8")
            + "\n## Return the result\n\nWrite `findings.json` as "
            '`{"constitution_version": "...", "findings": '
            '[{"item": 1, "result": "pass|fail|comment", "note": "..."}]}` '
            "with one finding per rubric item. The version is the `version:` of the "
            "`spec-critique-constitution` skill you actually applied. Then run:\n\n"
            f"    {_result_command(root, written.stem)}\n",
            encoding="utf-8",
        )
        requests.append(written.stem)

    new_record = not own
    if new_record and sensitivity == COFOUNDER_ONLY and proposer and proposer != "human":
        _write_message(
            bus,
            recipient=proposer,
            slug=f"self-critique-{title}",
            frontmatter={"type": "review-request"},
            subject=f"self-critique: {title}",
            body=(
                f"Your proposal `{stem}` is {COFOUNDER_ONLY}. Layer 2 of its review is yours: "
                f"check it against `{CONSTITUTION_SKILL_ID}` and amend what fails."
            ),
        )

    status = "dispatched" if critics else "no-critic"
    if plan.on and (plan.blocked or not critics) and (plan.start or plan.left_out or plan.refused):
        status = "not-started"
    report = DispatchReport(
        status,
        stem,
        title,
        pass_index=pass_index if critics else 0,
        policy=choice.policy,
        critics=critics,
        requests=tuple(requests),
        layers=tuple(layers),
        reason=why,
        score=lint.score,
        fallback=fallback,
    )
    # A tenant that declared this gate is told when part of it did not run.
    declared = gates is not None and SPEC_CRITIQUE_HOOK in gates.hooks
    slug = f"critique-not-run-{title}"
    from otaman_core.bus_stem import slugify

    # Why there is no fresh session has its own message below, or needs none.
    quiet = {peer} if selected else set()
    gaps = [layer for layer in report.not_run if layer.layer not in quiet]
    if declared and gaps and not list(bus.glob(f"*-{slugify(slug, max_len=60)}*.md")):
        _write_message(
            bus,
            recipient="human",
            slug=slug,
            frontmatter={"type": "info"},
            subject=f"Critique layers not run: {title}",
            body=f"proposal: {stem}\n\n{report.render()}",
        )
    if plan.left_out:
        _tell_human_once(
            bus,
            first,
            "critic-session-limit",
            f"Critic sessions left out by max-sessions: {title}",
            f"proposal: {first}\n\nrequest: {stem}\n"
            f"Not run: {', '.join(plan.left_out)}. {plan.limit_reason}.",
        )
    if plan.failed:
        _tell_failed(bus, first, stem, title, [f"{who}: {reason}" for who, reason in plan.failed])
    # A block core could read and found wrong. A file it cannot parse never got
    # here, and an absent block or `auto-start: false` is a choice.
    hook = gates.hooks.get(SPEC_CRITIQUE_HOOK) if gates is not None else None
    if wrong := getattr(getattr(hook, "session", None), "problems", ()):
        _tell_human_once(
            bus,
            first,
            "critic-session-setting",
            f"Critic session setting is wrong: {title}",
            f"proposal: {first}\n\nrequest: {stem}\n"
            + "".join(f"- {line}\n" for line in wrong)
            + "\nNo critic session starts until it is corrected.",
        )
    if plan.on and requests:
        if plan.blocked:
            for name in requests:
                _mark(bus / f"{name}.md", "not-started", plan.blocked)
            _tell_failed(bus, first, stem, title, [f"{c}: {plan.blocked}" for c in critics])
        else:
            _start_sessions(root, requests)
    return report


# -- fresh sessions --------------------------------------------------------


@dataclass(frozen=True)
class _SessionPlan:
    """Which selected critics get a fresh session, and why the others do not."""

    on: bool
    off_reason: str = ""
    start: tuple[str, ...] = ()
    left_out: tuple[str, ...] = ()
    limit_reason: str = ""
    refused: tuple[tuple[str, str], ...] = ()
    blocked: str = ""  # why none of ``start`` can be asked for at all
    failed: tuple[tuple[str, str], ...] = ()  # those of ``refused`` that are faults


def _plan_sessions(
    root: Path, stem: str, critics: tuple[str, ...], pass_index: int, chain: list[str]
) -> _SessionPlan:
    try:
        from otaman_core import critic_session
    except ImportError:
        return _SessionPlan(False, "the installed otaman-core has no critic sessions")
    settings = critic_session.load_session_settings(root)
    if settings.problems:
        return _SessionPlan(False, "; ".join(settings.problems))
    if not settings.on:
        return _SessionPlan(False, "critic sessions are not turned on for this program")
    try:
        used = sum(c.change in chain for c in critic_session.read_critic_costs(root))
    except (ValueError, OSError):
        used = 0  # may_start_session refuses with no-record
    limit = f"the limit of {settings.max_sessions} sessions per proposal (max-sessions) is reached"
    start: list[str] = []
    left_out: list[str] = []
    refused: list[tuple[str, str]] = []
    failed: list[tuple[str, str]] = []
    faults = {getattr(critic_session, "BAD_REFERENCE", None), critic_session.NO_RECORD}
    # In the order the policy selected them.
    for critic in critics:
        decision = critic_session.may_start_session(
            root, stem, critic=critic, pass_index=pass_index
        )
        full = bool(settings.max_sessions) and used + len(start) >= settings.max_sessions
        if decision.code == critic_session.SESSION_LIMIT or (decision.allowed and full):
            left_out.append(critic)
        elif not decision.allowed:
            refused.append((critic, decision.reason))
            if decision.code in faults:
                failed.append((critic, decision.reason))
        else:
            start.append(critic)
    blocked = ""
    if sessions.runner_endpoint() is None:
        blocked = f"no runner: {sessions.endpoint_path()} is missing or incomplete"
    elif sessions.constitution() is None:
        blocked = "this install carries no spec-critique-constitution to send"
    return _SessionPlan(
        True,
        start=tuple(start),
        left_out=tuple(left_out),
        limit_reason=limit if left_out else "",
        refused=tuple(refused),
        blocked=blocked if start else "",
        failed=tuple(failed),
    )


def _start_sessions(root: Path, requests: list[str]) -> None:
    sessions.spawn_detached(["sessions", str(root), *requests])


def _latest(entries: list[tuple[str, dict[str, str]]]) -> list[tuple[str, dict[str, str]]]:
    """The newest request per critic: a start that never ran may be asked again."""
    newest = {record.get("critic", ""): (name, record) for name, record in sorted(entries)}
    return sorted(newest.values())


def _session_layers(records: list[dict[str, str]]) -> tuple[Layer, ...]:
    layers = []
    for record in records:
        if record.get("mode") != "fresh-session":
            continue
        who = (record.get("critic", ""),)
        state = record.get("session-state")
        if state is None:
            layers.append(Layer("critic", "requested", who, "fresh session, no result yet"))
        elif state == "completed":
            layers.append(Layer("critic", "ran", who, "fresh session"))
        else:
            layers.append(Layer("critic", "not-run", who, record.get("not-run", state)))
    return tuple(layers)


def _one_line(text: str) -> str:
    return " ".join(str(text).split())[:300]


def _mark(request: Path, state: str, reason: str = "") -> None:
    """Record on the request what became of its session."""
    lines = f"session-state: {state}\n" + (f"not-run: {_one_line(reason)}\n" if reason else "")
    text = request.read_text(encoding="utf-8")
    request.write_text(
        text.replace("## Gate record\n\n", f"## Gate record\n\n{lines}", 1), encoding="utf-8"
    )


def _tell_human_once(bus: Path, proposal: str, kind: str, subject: str, body: str) -> None:
    """One message per proposal and kind, however many passes or critics."""
    from otaman_core.bus_stem import slugify

    slug = f"{kind}-{proposal.split('-', 1)[0]}"
    marker = f"proposal: {proposal}\n"
    for existing in bus.glob(f"*-{slugify(slug, max_len=60)}*.md"):
        if marker in existing.read_text(encoding="utf-8"):
            return
    _write_message(
        bus,
        recipient="human",
        slug=slug,
        frontmatter={"type": "info"},
        subject=subject,
        body=body,
    )


def _tell_failed(bus: Path, proposal: str, request: str, title: str, failures: list[str]) -> None:
    """*proposal* is the first stem; *request* is the one that was filed."""
    body = f"proposal: {proposal}\n\nrequest: {request}\n"
    body += "\n".join(f"- {line}" for line in failures)
    body += "\n\nThe proposal stays in your queue. Nothing is retried by itself."
    _tell_human_once(bus, proposal, "critic-session-failed", f"Critic not run: {title}", body)


def run_sessions(otaman_root: Path | str, requests: list[str]) -> int:
    """Ask the runner for each request's session and record what comes back.

    Run in a process of its own: each call lasts as long as its session.
    """
    root = Path(otaman_root).resolve()
    config, _platform = _load_program(root)
    bus = _bus(root, config)
    failures: list[str] = []
    limited: list[str] = []
    unrecorded: list[str] = []
    title = proposal = ""
    firsts: list[str] = []  # one dispatch, so they all agree
    filed: list[str] = []  # likewise

    def one(name: str) -> None:
        nonlocal title, proposal
        path = _find_message(bus, name)
        text = path.read_text(encoding="utf-8")
        record = _gate_record(text)
        critic, proposal = record["critic"], record["proposal"]
        firsts.append(record.get("first") or proposal)
        filed.append(proposal)
        title = re.search(r"spec-critique-request: (.+) \(pass \d+/\d+\)", text).group(1)

        def failed(state: str, reason: str) -> None:
            _mark(path, state, reason)
            failures.append(f"{critic}: {reason}")
            print(f"{name}: {critic}: {state}: {_one_line(reason)}", flush=True)

        _front, body = _split(_find_message(bus, record["proposal"]).read_text(encoding="utf-8"))
        endpoint, rubric = sessions.runner_endpoint(), sessions.constitution()
        if endpoint is None or rubric is None:
            failed("not-started", "no runner endpoint or no constitution to send")
            return
        reply = sessions.start_session(
            endpoint,
            {
                "otaman_root": str(root),
                "proposal": proposal,
                "critic": critic,
                "pass_index": int(record["pass"]),
                "proposal_text": body.strip(),
                "constitution": rubric[0],
            },
        )
        if reply.record_error:
            unrecorded.append(f"{critic}: {reply.record_error}")
            print(f"{name}: cost record not completed: {reply.record_error}", flush=True)
        if reply.started is None:
            failed("unknown", f"{reply.reason}. A session may have run; see the cost record")
        elif not reply.started:
            if reply.code == "session-limit":
                _mark(path, "not-started", reply.reason)
                limited.append(f"{critic}: {reply.reason}")
            elif reply.code == "already-started":
                print(f"{name}: {critic}: {reply.reason}", flush=True)
            else:
                failed("not-started", f"{reply.code}: {reply.reason}")
        elif reply.outcome != "completed":
            failed(str(reply.outcome), f"the session ended {reply.outcome}: {reply.reason}")
        else:
            try:
                findings = [
                    CritiqueFinding(*row) for row in sessions.parse_findings(reply.findings or "")
                ]
                record_critique_result(
                    root,
                    name,
                    findings,
                    constitution_version=rubric[1],
                    session=reply.session,
                    reply=reply.findings or "",
                    level=reply.level,
                    model=reply.model,
                )
            except ValueError as exc:  # CritiqueError too
                failed("failed", f"the session's reply could not be recorded: {exc}")
                print(reply.findings, flush=True)
            else:
                _mark(path, "completed")
                print(f"{name}: {critic}: recorded, session {reply.session}", flush=True)

    def guarded(name: str) -> None:
        try:
            one(name)
        except Exception as exc:  # noqa: BLE001 - nobody else would hear of it
            failures.append(f"{name}: {type(exc).__name__}: {exc}")
            print(f"{name}: {type(exc).__name__}: {exc}", flush=True)

    threads = [threading.Thread(target=guarded, args=(name,)) for name in requests]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    if limited:
        _tell_human_once(
            bus,
            firsts[0],
            "critic-session-limit",
            f"Critic sessions left out by max-sessions: {title}",
            f"proposal: {firsts[0]}\n\nrequest: {filed[0]}\n" + "\n".join(limited),
        )
    if unrecorded:
        from otaman_core.critic_session import COST_RECORD

        _tell_human_once(
            bus,
            firsts[0],
            "critic-session-record",
            f"Critic session not recorded: {title}",
            f"proposal: {firsts[0]}\n\nrequest: {filed[0]}\n"
            f"The cost record {root / COST_RECORD} could not be written:\n"
            + "".join(f"- {line}\n" for line in unrecorded)
            + "\nThe line stays without an outcome and counts toward the limits.",
        )
    if failures:
        _tell_failed(
            bus,
            firsts[0] if firsts else proposal,
            filed[0] if filed else proposal,
            title,
            failures,
        )
    return 3 if failures or limited else 0


# -- entry point 2: the way back -------------------------------------------


def record_critique_result(
    otaman_root: Path | str,
    request: str,
    findings: list[CritiqueFinding],
    *,
    constitution_version: str,
    session: str | None = None,
    reply: str = "",
    level: int | None = None,
    model: str | None = None,
) -> Path:
    """Write the ``spec-proposal-critique-result`` for one critique request.

    Critic, proposer, pass and policy come from the request, not from the
    caller. The subject carries the proposal title, which is what the console
    matches a proposal row on. Refuses a second result for the same request,
    and a caller whose ``OTAMAN_AGENT`` is not the requested critic.
    *session* is the fresh session the runner started; without it the result
    says it came from a running one.
    """
    root = Path(otaman_root).resolve()
    config, _platform = _load_program(root)
    bus = _bus(root, config)
    path = _find_message(bus, request)
    text = path.read_text(encoding="utf-8")
    record = _gate_record(text)
    if not {"proposal", "critic", "pass", "policy"} <= set(record):
        raise CritiqueError(f"{path.name} is not a critique request")
    critic = record["critic"]
    if record.get("mode") == "fresh-session" and not session:
        raise CritiqueError("a fresh session reviews this request; only its reply is recorded")
    # The process that holds a session's reply is not the critic's own.
    caller = None if session else os.environ.get("OTAMAN_AGENT")
    if caller and caller != critic:
        raise CritiqueError(f"this request is for {critic}, not {caller}")
    if not findings:
        raise CritiqueError("no findings — a critique that checked nothing has no verdict")
    bad = sorted({f.result for f in findings} - {"pass", "fail", "comment"})
    if bad:
        raise CritiqueError(f"finding result must be pass, fail or comment, got {bad}")
    marker = f"request: {path.stem}\n"
    for existing in bus.glob("*critique-result*.md"):
        if marker in existing.read_text(encoding="utf-8"):
            raise CritiqueError(f"a result for {path.stem} is already on the bus: {existing.name}")

    subject_line = re.search(r"spec-critique-request: (.+) \(pass \d+/\d+\)", text)
    if not subject_line:
        raise CritiqueError(f"{path.name} has no critique-request subject")
    title = subject_line.group(1)
    proposer = record.get("proposer") or "human"
    result = build_critique_result(
        change=title,
        proposer=proposer,
        critic=critic,
        pass_index=int(record["pass"]),
        constitution_version=constitution_version,
        findings=findings,
        policy=record["policy"],
        session=session,
        reply=reply,
        level=level,
        model=model,
    )
    # Findings quote the proposal, so a restricted result is copied only to the cleared.
    cc = _copied(root, result.cc, record.get("sensitivity", ""))
    body = f"{result.body}\nproposal: {record['proposal']}\nrequest: {path.stem}\n"

    def write(stem_recipient: str, extra: Mapping[str, Any]) -> Path:
        return _write_message(
            bus,
            sender=critic,
            recipient=result.to,
            stem_recipient=stem_recipient,
            slug=f"critique-result-{title}",
            frontmatter={"type": result.type, **({"cc": list(cc)} if cc else {}), **extra},
            subject=result.subject,
            body=body,
        )

    written = write(result.to, {})
    for recipient in cc:
        if recipient not in (result.to, critic):
            write(recipient, {"x-cc": True})
    return written


def _read_findings(raw: str, flag: str | None) -> tuple[list[CritiqueFinding], str]:
    """The findings and the constitution version the critic says they applied.

    Only the critic knows which copy of the rubric was read, so this install's
    copy (a wheel carries none) is never used as a default.
    """
    data = json.loads(raw)
    stated = data.get("constitution_version") if isinstance(data, dict) else None
    items = data["findings"] if isinstance(data, dict) else data
    if stated and flag and str(stated) != flag:
        raise CritiqueError(
            f"findings say constitution {stated}, --constitution-version says {flag}"
        )
    version = str(stated or flag or "").strip()
    if not version:
        raise CritiqueError(
            'the findings file must state "constitution_version": the version of the '
            "spec-critique-constitution skill you applied"
        )
    findings = [CritiqueFinding(int(x["item"]), str(x["result"]), str(x["note"])) for x in items]
    return findings, version


def main(argv: list[str] | None = None) -> int:
    """Exit 0 done, 3 no critique requested (stated why), 2 error."""
    parser = argparse.ArgumentParser(prog="python -m otaman_plugin.spec_critique_dispatch")
    commands = parser.add_subparsers(dest="command", required=True)
    send = commands.add_parser("dispatch", help="request the critique of a filed proposal")
    send.add_argument("root")
    send.add_argument("proposal", help="spec-change-request message stem")
    send.add_argument("--sensitivity")
    send.add_argument("--next-pass", action="store_true")
    send.add_argument("--json", action="store_true")
    back = commands.add_parser("result", help="record a critic's findings")
    back.add_argument("root")
    back.add_argument("request", help="critique request message stem")
    back.add_argument("--findings", required=True, help="JSON file, or - for stdin")
    back.add_argument("--constitution-version", help="if the findings file does not state it")
    run = commands.add_parser("sessions", help="(started by dispatch) ask the runner")
    run.add_argument("root")
    run.add_argument("requests", nargs="+")
    args = parser.parse_args(argv)
    try:
        if args.command == "sessions":
            return run_sessions(args.root, args.requests)
        if args.command == "dispatch":
            report = dispatch_critique(
                args.root, args.proposal, sensitivity=args.sensitivity, next_pass=args.next_pass
            )
            print(json.dumps(asdict(report), indent=2) if args.json else report.render())
            return 0 if report.status in ("dispatched", "already-dispatched") else 3
        raw = (
            sys.stdin.read()
            if args.findings == "-"
            else Path(args.findings).read_text(encoding="utf-8")
        )
        findings, version = _read_findings(raw, args.constitution_version)
        written = record_critique_result(
            args.root, args.request, findings, constitution_version=version, reply=raw
        )
        print(f"recorded: {written.name}")
        return 0
    except (CritiqueError, OSError, KeyError, TypeError, ValueError) as exc:
        print(f"ERROR: {type(exc).__name__}: {exc}", file=sys.stderr)
        return 2


__all__ = [
    "CONSTITUTION_SKILL_ID",
    "CRITIC_SKILL_ID",
    "CRITIQUE_RESULT_TYPE",
    "MAX_PASSES",
    "VERDICTS",
    "CritiqueDispatch",
    "CritiqueError",
    "CritiqueFinding",
    "CritiqueResultMessage",
    "DispatchReport",
    "Layer",
    "build_critique_dispatch",
    "build_critique_result",
    "derive_verdict",
    "dispatch_critique",
    "main",
    "record_critique_result",
    "run_sessions",
    "stage1_passed",
]


if __name__ == "__main__":
    sys.exit(main())
