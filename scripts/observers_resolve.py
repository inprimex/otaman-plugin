#!/usr/bin/env python3
"""Resolve which declared observers a commit's trigger kinds should notify.

observers-schema-ratification 2.1 / 2.2 / 2.4. This is the post-commit consumer
of the `observers:` shape, and per design D3 a consumer MAY refuse what the
shape excludes but MAY NOT honour a narrower shape silently.

ONE HOME FOR THE SHAPE (2.2, seam 4.1). Everything about what an `observers:`
item MEANS — the bare string expanding to every kind, absent `triggers`
meaning all, explicitly empty being an error, the role-name pattern, which
kinds are declarable — lives in `otaman_core.observers` and is imported here.
The first version of this file reimplemented D1/D2 locally. That was a second
implementation of the shape, which is the defect this change exists to delete
even though the vocabulary itself was never inlined: a second implementation
defends a different answer the moment either side is edited, which is exactly
how the hook and the schema drifted in the first place.

WHY A PARSE AND NOT MORE AWK. The shape is nested, and the previous awk
parser's hand-rolled indent tracking produced the measured incident: a
map-shaped block from the pmeets tenant yielded FIVE recipients from two
observers, three of them trigger values (relayed 20261008T090540).

THE VOCABULARY IS CHECKED IN BOTH DIRECTIONS, on every run. The hook derives
kinds from changed files (post-commit-hook.sh:54-98) — that is pattern-matching
logic and stays there. The kind NAMES it produces are validated against core's
`EMITTABLE_KINDS` here, so a kind the hook can emit but canon does not declare
fails loudly instead of silently matching nothing. spec-agent's 5.5 gate
asserts the same equality from the specs side; this makes it a runtime
property too, which is strictly stronger than a test.

Exit codes follow this repo's meta_gate_* convention, where 2 is reserved for
could-not-determine so it is never read as a finding:

  0  resolved — recipients on stdout, one per line, declaration order
  1  refused  — a malformed declaration, reason on stderr
  2  could not determine — unreadable or unparseable platform.yaml
  3  no observers declared at all
  4  observers declared, but none subscribe to this commit's kinds
  5  vocabulary drift — the caller emitted a kind canon does not declare
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNDETERMINED = 2
EXIT_NONE_DECLARED = 3
EXIT_NONE_MATCHED = 4
EXIT_VOCABULARY_DRIFT = 5


@dataclass
class Resolution:
    """What the declaration resolved to for one commit's kinds."""

    recipients: list[str] = field(default_factory=list)
    #: Observers that parsed fine but subscribe to none of this commit's
    #: kinds. Reported (2.4) rather than dropped, so "matched nobody" is a
    #: statement and not a silence.
    unmatched: list[str] = field(default_factory=list)
    #: Declared kinds that no consumer can emit, from core's `unemittable`.
    #: A subscription that can never fire is indistinguishable from a working
    #: one, which is why it is named rather than left to look healthy (D4/D5).
    unemittable: list[str] = field(default_factory=list)
    refusal: str | None = None
    drift: str | None = None
    declared_any: bool = False

    @property
    def exit_code(self) -> int:
        if self.drift is not None:
            return EXIT_VOCABULARY_DRIFT
        if self.refusal is not None:
            return EXIT_REFUSED
        if not self.declared_any:
            return EXIT_NONE_DECLARED
        if not self.recipients:
            return EXIT_NONE_MATCHED
        return EXIT_OK


def resolve_observers(doc: object, kinds: list[str]) -> Resolution:
    """Which declared observers subscribe to *kinds*.

    *doc* is the parsed platform.yaml. *kinds* are the trigger kinds the commit
    produced, as derived by the caller and validated here against canon.
    """
    from otaman_core.observers import EMITTABLE_KINDS, ObserversError, parse_observers, unemittable

    res = Resolution()

    unknown = sorted({k for k in kinds if k not in EMITTABLE_KINDS})
    if unknown:
        res.drift = (
            f"caller emitted kind(s) {unknown!r} that otaman_core.observers does not "
            f"declare as emittable (known: {list(EMITTABLE_KINDS)})"
        )
        return res

    if not isinstance(doc, dict):
        res.refusal = f"platform.yaml did not parse to a mapping (got {type(doc).__name__})"
        return res

    try:
        observers = parse_observers(doc)
    except ObserversError as exc:
        # Core's message already carries the position and the remedy, so it is
        # quoted rather than re-composed. Nothing partial is honoured: a
        # declaration with one bad item notifies NOBODY, because a
        # partially-honoured config is the failure mode that hid this drift.
        res.refusal = str(exc)
        return res

    if not observers:
        return res

    res.declared_any = True
    res.unemittable = list(unemittable(observers))

    for obs in observers:
        if obs.matches(kinds):
            if obs.role not in res.recipients:
                res.recipients.append(obs.role)
        elif obs.role not in res.unmatched:
            res.unmatched.append(obs.role)

    return res


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            "usage: observers_resolve.py <platform.yaml> <kind> [<kind>...]",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    path, kinds = argv[0], argv[1:]

    try:
        import yaml
        from otaman_core import observers as _core_observers  # noqa: F401
    except ImportError as exc:
        # The hook probes for otaman_core.observers before calling this, so
        # reaching here means the interpreter changed under us. Say which
        # import failed rather than reporting a generic unavailability.
        print(
            f"otaman: cannot resolve observers — {exc.__class__.__name__}: {exc}. "
            "No review-request sent.",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    try:
        with open(path, encoding="utf-8") as fh:
            doc = yaml.safe_load(fh)
    except (OSError, yaml.YAMLError) as exc:
        print(
            f"otaman: cannot read {path} ({exc.__class__.__name__}) — no review-request sent.",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    res = resolve_observers(doc, kinds)

    if res.drift is not None:
        # Our bug, not the operator's: the hook's derivation and canon's
        # vocabulary disagree. Loud, because the alternative is an emitted kind
        # that silently matches nothing for every tenant.
        print(
            f"otaman: BUG — observers vocabulary drift: {res.drift}. "
            "No review-request sent; this needs a code fix, not a config change.",
            file=sys.stderr,
        )
        return EXIT_VOCABULARY_DRIFT

    if res.refusal is not None:
        print(
            f"otaman: platform.yaml 'observers:' is malformed — {res.refusal}. "
            "No review-request sent. An observer is either an agent name "
            "('- cto-reviewer') or a mapping ('- {role: cto-reviewer, "
            "triggers: [code-change]}').",
            file=sys.stderr,
        )
        return EXIT_REFUSED

    # D4/D5: a declared kind that can never fire reads as a working
    # subscription. doctor is the primary surface for this (cli 3.1); saying it
    # here too costs one line and reaches whoever is committing.
    if res.unemittable:
        print(
            "otaman: observers declare kind(s) that no consumer can emit, so those "
            "subscriptions can never fire: " + ", ".join(res.unemittable),
            file=sys.stderr,
        )

    # 2.4: say that nothing matched, naming who was skipped. The old path
    # exited 0 with no output at all, which is indistinguishable from the hook
    # never having run.
    if res.unmatched:
        print(
            "otaman: observers not notified (no declared trigger matched ["
            + " ".join(kinds)
            + "]): "
            + ", ".join(res.unmatched),
            file=sys.stderr,
        )

    for name in res.recipients:
        print(name)

    return res.exit_code


if __name__ == "__main__":  # pragma: no cover - CLI entry
    sys.exit(main(sys.argv[1:]))
