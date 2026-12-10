#!/usr/bin/env python3
"""Resolve which declared observers a commit's trigger kinds should notify.

observers-schema-ratification 2.1 / 2.4. The canonical `observers:` shape is
stated in otaman-core's platform schema; this is the post-commit consumer of
it, and per design D3 a consumer MAY refuse what the shape excludes but MAY
NOT honour a narrower shape silently. The hook used to honour a flat list of
names only, say so in a source comment, and refuse a map on stderr — while
the schema accepted the map and rejected the flat name. Both sides were
locally reasonable and jointly produced a config nobody could write
correctly.

WHY THIS IS PYTHON AND NOT MORE AWK. The shape is nested now, and the
previous awk parser's hand-rolled indent tracking is exactly what produced
the measured incident: a map-shaped block from the pmeets tenant yielded
FIVE recipients from two observers, three of them trigger values (relayed
20261008T090540). A real YAML parse removes that whole failure class.
`resolve_otaman_python` already hands callers an interpreter that can import
otaman_core, which depends on pyyaml>=6 — so the parser is available wherever
otaman is installed, and the hook degrades loudly rather than silently when
it is not.

Shape rules, from design D1/D2:

  - a bare string is exact sugar for ``{role: <name>}``
  - ``triggers`` absent means ALL kinds, because that is what a bare name
    has always meant and the sugar is only truthful if both forms agree
  - ``triggers: []`` is NOT the same as absent. An explicit subscription to
    nothing is almost certainly a config mistake, so it is an error rather
    than a silent no-op
  - anything that is neither a string nor a ``{role, ...}`` map is refused

Exit codes follow this repo's meta_gate_* convention, where 2 is reserved for
could-not-determine so it is never read as a finding:

  0  resolved — recipients on stdout, one per line, declaration order
  1  refused  — a malformed declaration, reason on stderr
  2  could not determine — unreadable or unparseable platform.yaml
  3  no observers declared at all
  4  observers declared, but none subscribe to this commit's kinds
"""

from __future__ import annotations

import sys
from dataclasses import dataclass, field

EXIT_OK = 0
EXIT_REFUSED = 1
EXIT_UNDETERMINED = 2
EXIT_NONE_DECLARED = 3
EXIT_NONE_MATCHED = 4

#: Sentinel for "triggers was absent", which per D2 means every kind. Kept
#: distinct from the empty list, which D2 makes an error — conflating the two
#: is what would turn `- cto-reviewer` into a subscription to nothing that
#: still reads like a subscription.
ALL_KINDS = object()


@dataclass
class Resolution:
    """What the declaration resolved to for one commit's kinds."""

    recipients: list[str] = field(default_factory=list)
    #: Observers that parsed fine but subscribe to none of this commit's
    #: kinds. Reported (2.4) rather than dropped, so "matched nobody" is a
    #: statement and not a silence.
    unmatched: list[str] = field(default_factory=list)
    refusal: str | None = None
    declared_any: bool = False

    @property
    def exit_code(self) -> int:
        if self.refusal is not None:
            return EXIT_REFUSED
        if not self.declared_any:
            return EXIT_NONE_DECLARED
        if not self.recipients:
            return EXIT_NONE_MATCHED
        return EXIT_OK


def _parse_item(item: object, index: int) -> tuple[str, object] | str:
    """One observers item to ``(role, triggers)``, or a refusal string.

    ``triggers`` comes back either as :data:`ALL_KINDS` or as a list of
    declared kind names.
    """
    where = f"observers[{index}]"

    if isinstance(item, str):
        role = item.strip()
        if not role:
            return f"{where}: an empty name is not an agent"
        # D1: the string is exact sugar for {role: <name>} with triggers
        # absent, which D2 makes "all kinds".
        return (role, ALL_KINDS)

    if isinstance(item, dict):
        if "role" not in item:
            return f"{where}: a mapping observer needs a 'role' (got keys: {sorted(item)})"
        role = item["role"]
        if not isinstance(role, str) or not role.strip():
            return f"{where}.role: must be a non-empty string, got {role!r}"
        role = role.strip()

        if "triggers" not in item:
            return (role, ALL_KINDS)

        triggers = item["triggers"]
        if not isinstance(triggers, list):
            return f"{where}.triggers: must be a list, got {type(triggers).__name__}"
        if not triggers:
            # D2 names this consequence explicitly: absent means all, so
            # explicitly-empty must mean something else, and the only honest
            # reading of "subscribe to nothing" in a config is a mistake.
            return (
                f"{where}.triggers: explicitly empty. Absent 'triggers' means ALL kinds; "
                "an empty list is a subscription to nothing. Remove the key, or name the kinds."
            )
        bad = [t for t in triggers if not isinstance(t, str) or not t.strip()]
        if bad:
            return f"{where}.triggers: every kind must be a non-empty string, got {bad!r}"
        return (role, [t.strip() for t in triggers])

    return (
        f"{where}: expected an agent name or a {{role, triggers}} mapping, "
        f"got {type(item).__name__}"
    )


def resolve_observers(doc: object, kinds: list[str]) -> Resolution:
    """Which declared observers subscribe to *kinds*.

    *doc* is the parsed platform.yaml. *kinds* are the trigger kinds the
    commit actually produced — the hook derives those, so this function never
    needs the canonical vocabulary and stays independent of it (2.2 binds the
    hook's derivation to core's constant; it does not belong here).
    """
    res = Resolution()

    if not isinstance(doc, dict):
        res.refusal = f"platform.yaml did not parse to a mapping (got {type(doc).__name__})"
        return res

    raw = doc.get("observers")
    if raw is None:
        return res
    if not isinstance(raw, list):
        res.refusal = f"observers: must be a list, got {type(raw).__name__}"
        return res
    if not raw:
        return res

    res.declared_any = True
    wanted = set(kinds)

    for index, item in enumerate(raw):
        parsed = _parse_item(item, index)
        if isinstance(parsed, str):
            res.refusal = parsed
            # Refuse the whole declaration rather than notifying the subset
            # that happened to parse. A partially-honoured config is the
            # failure mode that hid the original drift.
            res.recipients = []
            res.unmatched = []
            return res

        role, triggers = parsed
        if triggers is ALL_KINDS or (wanted & set(triggers)):
            if role not in res.recipients:
                res.recipients.append(role)
        elif role not in res.unmatched:
            res.unmatched.append(role)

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
    except ImportError:
        print(
            "otaman: cannot read platform.yaml 'observers:' — no YAML parser available. "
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

    if res.refusal is not None:
        print(
            f"otaman: platform.yaml 'observers:' is malformed — {res.refusal}. "
            "No review-request sent. An observer is either an agent name "
            "('- cto-reviewer') or a mapping ('- {role: cto-reviewer, "
            "triggers: [code-change]}').",
            file=sys.stderr,
        )
        return EXIT_REFUSED

    # 2.4: say that nothing matched, naming who was skipped and why. The old
    # hook exited 0 here with no output at all, which is indistinguishable
    # from "the hook never ran".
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
