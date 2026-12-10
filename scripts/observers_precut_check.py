#!/usr/bin/env python3
"""Pre-cut check: which tenant platform.yaml files have an observers block
that the shipping parser would REFUSE?

Built for deploy-agent, who asked for the predicate as a gate rather than
re-deriving it as a grep (20261210T221614): "I'd rather call your predicate
against known tenant platform.yaml copies as one more pre-cut check than
hand-roll a regex for 'pr inside a triggers list' that stops matching the day
the schema grows a second deprecated kind."

THE HAZARD IT CHECKS FOR. Three correct changes landed within an hour on
2026-12-10 and together created a migration hazard neither owned:

    plugin #141   otaman scan stops WRITING the pr trigger
    core  c6ca6f9 pr leaves TRIGGER_KINDS entirely (D4)
    plugin #139   the post-commit hook parses via otaman_core.observers, so an
                  unrecognised trigger is REFUSED rather than ignored

A tenant whose platform.yaml still lists `pr` therefore loses its ENTIRE
observers block at the cut — not just that entry — because a malformed
declaration is refused as a whole. That refusal policy is deliberate (a
partially-honoured config is the failure mode that hid the original drift), so
the blast radius of one stale trigger is the tenant's whole observer-review
flow. Measured: a three-observer block whose first entry lists `pr` notifies
nobody.

WHY A PREDICATE AND NOT A GREP. `pr` is only today's instance. The check is
"would the shipping parser accept this?", and the only honest way to answer it
is to call the shipping parser. A regex for `pr` would pass a tenant whose
block is broken for any other reason and would stop matching the day a second
kind is deprecated.

Exit codes follow this repo's convention, 2 reserved for could-not-determine:

  0  every file checked has an acceptable observers block (or none at all)
  1  at least one file would be REFUSED — named, with the reason
  2  could not determine — core unavailable, or a file unreadable
"""

from __future__ import annotations

import sys
from pathlib import Path

EXIT_OK = 0
EXIT_WOULD_REFUSE = 1
EXIT_UNDETERMINED = 2


def check_one(path: Path) -> tuple[str, str]:
    """``(verdict, detail)`` for one platform.yaml.

    Verdicts: ``ok``, ``none`` (no observers block), ``refused``, ``unreadable``.
    """
    import yaml
    from otaman_core.observers import ObserversError, parse_observers, unemittable

    try:
        doc = yaml.safe_load(path.read_text(encoding="utf-8"))
    except (OSError, yaml.YAMLError) as exc:
        return "unreadable", f"{exc.__class__.__name__}: {exc}"

    if not isinstance(doc, dict):
        return "unreadable", f"did not parse to a mapping (got {type(doc).__name__})"
    if doc.get("observers") is None:
        return "none", "no observers block declared"

    try:
        observers = parse_observers(doc)
    except ObserversError as exc:
        # Core's message carries the item position and the remedy, so it is
        # quoted rather than re-composed. The operator needs to know WHICH
        # entry, and the whole block is lost either way.
        return "refused", str(exc)

    # Not a refusal, but worth saying: a declared kind no consumer can emit is
    # a subscription that is correct, silent and undiagnosable (D4/D5). Today
    # this is empty by construction — `pr` was the last one and it is gone —
    # so a non-empty result here means a NEW deprecation is mid-flight.
    dead = unemittable(observers)
    if dead:
        return "ok", (
            f"{len(observers)} observer(s); declares kind(s) that can never fire: "
            + ", ".join(dead)
        )
    return "ok", f"{len(observers)} observer(s), all kinds emittable"


def main(argv: list[str]) -> int:
    if not argv:
        print(
            "usage: observers_precut_check.py <platform.yaml> [<platform.yaml>...]\n"
            "  exit 0 = all acceptable, 1 = at least one would be REFUSED,\n"
            "       2 = could not determine",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    try:
        import yaml  # noqa: F401
        from otaman_core import observers as _core  # noqa: F401
    except ImportError as exc:
        # FAIL CLOSED for a gate: "I could not check" must never render as
        # "nothing to report". That distinction is the whole of
        # no-silent-success and this script exists because of a hazard that
        # was invisible until someone looked.
        print(
            f"CANNOT CHECK — {exc.__class__.__name__}: {exc}. "
            "No tenant was examined; do NOT read this as a clean result.",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    refused: list[tuple[str, str]] = []
    undetermined: list[tuple[str, str]] = []
    checked = 0

    for raw in argv:
        path = Path(raw)
        if not path.is_file():
            undetermined.append((raw, "no such file"))
            continue
        verdict, detail = check_one(path)
        checked += 1
        if verdict == "refused":
            refused.append((raw, detail))
            print(f"REFUSED   {raw}\n          {detail}")
        elif verdict == "unreadable":
            undetermined.append((raw, detail))
            print(f"UNREADABLE {raw}\n          {detail}")
        else:
            print(f"ok        {raw}  ({detail})")

    print()
    print(
        f"checked {checked} file(s): {len(refused)} would be refused, "
        f"{len(undetermined)} could not be read"
    )

    if undetermined:
        # Reported BEFORE the refusal verdict so a partial run is never
        # mistaken for a complete one.
        print(
            "WARNING: the files above could not be examined. This run is INCOMPLETE, not clean.",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED
    if refused:
        print(
            "Each refused tenant loses its WHOLE observers block at the cut, not "
            "just the offending entry — a malformed declaration is refused as a "
            "whole. Fix the named entry before shipping to them.",
            file=sys.stderr,
        )
        return EXIT_WOULD_REFUSE
    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - CLI entry
    sys.exit(main(sys.argv[1:]))
