#!/usr/bin/env python3
"""Decide which blocked-entry proposals have stopped waiting for approval.

dispatch-idempotency-and-terminal-clear 2.4: apply core's terminal-stage
derivation to spec-approval-pending trackers, reading core's predicate rather
than reimplementing it.

WHAT WAS WRONG. `check-blocked.sh` self-healed an entry only when a
`<stem>.human.ack` file existed and contained "approved" or "rejected". That is
one of several ways a proposal stops pending: a change can be authored,
spec-approved, dispatched, implemented and ARCHIVED without an ack landing at
that exact stem. Those entries stayed "active" forever, and the guard kept
refusing writes on their behalf. Measured by core-agent (20261210T104424): the
guard fired on an entry that had been satisfied for 155 days.

A gate that fires on satisfied entries is worse than a gate with a gap, because
it teaches everyone to route around it deliberately.

WHY THIS IS NOT A SECOND PREDICATE. `otaman_core.tracker_resolution` owns the
derivation and cli already consumes it (approve.py, retired_requests.py,
console/decision.py). This module decides nothing about lifecycle; it maps
core's verdict onto the one question the hook asks — does this entry still
block? — and reports the cause. Per seam 4.1 the verdicts and ack suffixes are
imported, never spelled as literals here.

IT NEVER WRITES. Retiring a row is cli's path, and core makes the refusal
mechanical anyway (`write_system_resolution` rejects a LIVE or unverifiable
verdict, and any stem that would land on a human-ack path). A PreToolUse hook
runs on every edit; it is the wrong place to mutate the approval queue. So this
reads, and `retired_by` is consulted rather than inferred — the human record
wins when both exist.

UNVERIFIABLE IS ITS OWN STATE, not a flavour of "live". A tracker no change
cites, or one whose change has an unparseable `.openspec.yaml`, cannot be
judged either way. Folding that into "still blocking" would report an
unperformed check as a performed one — the same honesty rule 2.2 applies to
suppression consults. It still blocks, and it says it could not tell.

Output, one line per stem, tab-separated:

    <stem>\t<state>\t<evidence>

where state is `resolved`, `blocking` or `unverifiable`.

Exit codes follow this repo's convention, 2 reserved for could-not-determine:

  0  every stem classified
  2  could not determine — core unavailable, or no specs changes directory
"""

from __future__ import annotations

import sys
from pathlib import Path

EXIT_OK = 0
EXIT_UNDETERMINED = 2

STATE_RESOLVED = "resolved"
STATE_BLOCKING = "blocking"
STATE_UNVERIFIABLE = "unverifiable"


def classify(stem: str, acks_dir: Path, changes_dir: Path) -> tuple[str, str]:
    """One stem to ``(state, evidence)``.

    Evidence is never empty. A verdict without the thing that decided it is an
    assertion the reader has to take on trust, which is what made the approval
    queue untriageable in the first place.
    """
    from otaman_core.tracker_resolution import (
        RETIRING_VERDICTS,
        resolve_tracker_by_stem,
        retired_by,
    )

    # A recorded retirement is cheaper and more authoritative than deriving
    # one. `retired_by` reports which of the two retired the row and prefers
    # the human record when both exist, so this does not re-decide anything a
    # human already decided.
    who = retired_by(acks_dir, stem)
    if who is not None:
        return STATE_RESOLVED, f"retired by {who}"

    resolution = resolve_tracker_by_stem(stem, changes_dir)
    if resolution.verdict in RETIRING_VERDICTS:
        return STATE_RESOLVED, f"{resolution.verdict}: {resolution.evidence}"
    if resolution.unverifiable:
        # Still blocks — but as a could-not-tell, not as a positive "this is
        # live". The distinction is the whole point: of 42 unacked trackers on
        # this bus 28 are cited by no change at all (core-agent
        # 20261210T110128 / 20261210T121739), and reporting those as pending
        # would be claiming a check that never ran.
        #
        # MEASURED WHILE BUILDING THIS, and it changed the reporting: through
        # resolve_tracker_by_stem EVERY blocking verdict is unverifiable. The
        # slug is discovered by finding a folder, so "no change folder" cannot
        # arise, and the only two blocking outcomes are "no change cites this
        # tracker" and "the change exists but its .openspec.yaml will not
        # parse". There is no known-pending state reachable here — which means
        # the guard's old wording ("N pending spec proposal(s) awaiting
        # approval") overclaimed on every single entry it ever printed.
        #
        # TWO causes, and they are distinguishable — but only since core #141
        # (02551af). I reported this as unreachable-and-indistinguishable while
        # building 2.4: find_change_citing skips a change whose
        # `.openspec.yaml` will not parse, so the caller fell through to the
        # absent-citation branch and got "no change declares this tracker" —
        # FALSE, since one does. The verdict was always safe; the evidence sent
        # an operator to the wrong fix (add a backlink, rather than repair the
        # YAML). core-agent fixed it in their module rather than here, which is
        # the right home: the evidence now names the broken change.
        #
        # Pinned by a test so the distinction cannot quietly collapse back into
        # one string. Not coded around — this consumer reports core's evidence
        # verbatim and does not classify the cause itself.
        return STATE_UNVERIFIABLE, resolution.evidence
    return STATE_BLOCKING, f"{resolution.verdict}: {resolution.evidence}"


def main(argv: list[str]) -> int:
    if len(argv) < 2:
        print(
            "usage: blocked_resolve.py <changes-dir> <acks-dir> <stem> [<stem>...]",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    changes_dir, acks_dir, stems = Path(argv[0]), Path(argv[1]), argv[2:]

    try:
        import otaman_core.tracker_resolution  # noqa: F401
    except ImportError as exc:
        print(
            f"otaman: cannot resolve blocked entries — {exc.__class__.__name__}: {exc}",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    if not changes_dir.is_dir():
        # Fail CLOSED on the hook's behalf: with no changes directory nothing
        # can be shown to have stopped pending, so the caller keeps blocking.
        # Saying so matters — the alternative is a guard that quietly stops
        # guarding because a path moved.
        print(
            f"otaman: cannot resolve blocked entries — no specs changes directory at {changes_dir}",
            file=sys.stderr,
        )
        return EXIT_UNDETERMINED

    for stem in stems:
        state, evidence = classify(stem, acks_dir, changes_dir)
        print(f"{stem}\t{state}\t{evidence}")

    return EXIT_OK


if __name__ == "__main__":  # pragma: no cover - CLI entry
    sys.exit(main(sys.argv[1:]))
