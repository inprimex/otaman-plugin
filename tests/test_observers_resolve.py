"""The observers declaration resolves to recipients, both shapes honoured.

observers-schema-ratification 2.1 / 2.4. The defect this closes is a DRIFT, not
a bug on one side: the hook honoured a flat list of agent names and refused a
map; core's schema accepted the map and rejected the flat name. Each side
passed its own fixtures, which is exactly how the two contracts diverged, so
these tests assert the union both sides must now accept.

The measured contradiction (proposal, via deploy-agent 20261008T090603):

    observers: [cto-reviewer]                      schema-INVALID, hook-honoured
    observers: [{role: cto-reviewer, triggers: …}] schema-VALID,   hook-REFUSED

Both are valid and both are honoured after this change.

Design rulings asserted here: D1 (string is exact sugar for the mapping), D2
(absent `triggers` means ALL kinds, explicitly empty is an ERROR), D3 (a
consumer may refuse what the shape excludes but may not silently honour a
narrower shape).
"""

from __future__ import annotations

import pathlib
import re
import subprocess
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent.parent / "scripts"))

from observers_resolve import (  # noqa: E402
    EXIT_NONE_DECLARED,
    EXIT_NONE_MATCHED,
    EXIT_OK,
    EXIT_REFUSED,
    EXIT_UNDETERMINED,
    EXIT_VOCABULARY_DRIFT,
    resolve_observers,
)

RESOLVER = pathlib.Path(__file__).resolve().parent.parent / "scripts" / "observers_resolve.py"


class TestD1TheStringIsExactSugarForTheMapping:
    """A bare name and `{role: name}` must be indistinguishable in effect.
    If they differ at all, the sugar lies."""

    def test_a_bare_name_is_notified(self):
        res = resolve_observers({"observers": ["cto-reviewer"]}, ["code-change"])
        assert res.recipients == ["cto-reviewer"]
        assert res.exit_code == EXIT_OK

    def test_a_role_mapping_with_no_triggers_is_notified_identically(self):
        bare = resolve_observers({"observers": ["cto-reviewer"]}, ["code-change"])
        mapped = resolve_observers({"observers": [{"role": "cto-reviewer"}]}, ["code-change"])
        assert bare.recipients == mapped.recipients
        assert bare.exit_code == mapped.exit_code

    def test_the_two_forms_can_be_mixed_in_one_list(self):
        """Nothing in the shape says a tenant must pick one form per file, and
        a tenant migrating from one to the other has both for a while."""
        res = resolve_observers(
            {
                "observers": [
                    "security-agent",
                    {"role": "cto-reviewer", "triggers": ["code-change"]},
                ]
            },
            ["code-change"],
        )
        assert res.recipients == ["security-agent", "cto-reviewer"]

    def test_the_role_SHAPE_is_canons_and_not_a_local_lenience(self):
        """The first version of this file stripped surrounding whitespace and
        accepted the result. Core's ROLE_PATTERN does not, and canon wins: a
        row this consumer accepts while the schema refuses it is a NEW drift
        row, which is the thing the 5.1 gate fails on."""
        res = resolve_observers({"observers": ["  cto-reviewer  "]}, ["code-change"])
        assert res.exit_code == EXIT_REFUSED
        assert "ROLE_PATTERN" in res.refusal or "must match" in res.refusal


class TestD2AbsentTriggersMeansAllKinds:
    """Absent-means-all is what a bare name has always meant. Absent-means-
    nothing would make `- cto-reviewer` read as a subscription while
    subscribing to nothing, which is the silent-failure class."""

    @pytest.mark.parametrize(
        "kind",
        [
            "spec-change",
            "architecture-change",
            "dependency-update",
            "auth-change",
            "infra-change",
            "dockerfile-change",
            "ci-change",
            "code-change",
        ],
    )
    def test_every_emittable_kind_notifies_an_unscoped_observer(self, kind):
        res = resolve_observers({"observers": [{"role": "watcher"}]}, [kind])
        assert res.recipients == ["watcher"], f"{kind} did not reach an unscoped observer"

    def test_an_explicitly_empty_triggers_list_is_an_ERROR_not_a_silent_no_op(self):
        """D2 names this consequence: if absent means all, empty cannot also
        mean all, and 'subscribed to nothing' in a config is a mistake."""
        res = resolve_observers(
            {"observers": [{"role": "watcher", "triggers": []}]}, ["code-change"]
        )
        assert res.exit_code == EXIT_REFUSED
        assert res.refusal is not None
        assert "empty" in res.refusal.lower()

    def test_the_empty_list_refusal_explains_the_difference_from_absent(self):
        """A refusal that does not say what to do instead just moves the
        confusion."""
        res = resolve_observers(
            {"observers": [{"role": "watcher", "triggers": []}]}, ["code-change"]
        )
        assert "empty list" in res.refusal
        assert "Omit 'triggers' entirely" in res.refusal, (
            "the refusal must name the remedy, not just the fault"
        )


class TestTriggerScoping:
    def test_a_matching_kind_notifies(self):
        res = resolve_observers(
            {"observers": [{"role": "ci-watcher", "triggers": ["ci-change"]}]},
            ["ci-change"],
        )
        assert res.recipients == ["ci-watcher"]

    def test_a_non_matching_kind_does_not_notify(self):
        res = resolve_observers(
            {"observers": [{"role": "ci-watcher", "triggers": ["ci-change"]}]},
            ["code-change"],
        )
        assert res.recipients == []

    def test_any_overlap_is_enough_not_every_kind(self):
        """A commit can produce several kinds; an observer subscribed to one
        of them is subscribed."""
        res = resolve_observers(
            {"observers": [{"role": "ci-watcher", "triggers": ["ci-change"]}]},
            ["code-change", "ci-change"],
        )
        assert res.recipients == ["ci-watcher"]

    def test_declaration_order_is_preserved(self):
        """The hook makes the first recipient `to:` and the rest `cc:`, so
        order is behaviour, not cosmetics."""
        res = resolve_observers({"observers": ["a-agent", "b-agent", "c-agent"]}, ["code-change"])
        assert res.recipients == ["a-agent", "b-agent", "c-agent"]

    def test_the_same_role_declared_twice_is_one_recipient(self):
        """Otherwise a duplicated declaration becomes a duplicated CC entry."""
        res = resolve_observers(
            {
                "observers": [
                    {"role": "dup", "triggers": ["code-change"]},
                    {"role": "dup", "triggers": ["ci-change"]},
                ]
            },
            ["code-change", "ci-change"],
        )
        assert res.recipients == ["dup"]


class TestTwoFourMatchedNobodyIsAStatementNotASilence:
    """2.4. The old hook exited 0 with no output when nothing matched, which
    is indistinguishable from the hook never having run."""

    def test_unmatched_observers_are_named(self):
        res = resolve_observers(
            {"observers": [{"role": "ci-watcher", "triggers": ["ci-change"]}]},
            ["code-change"],
        )
        assert res.unmatched == ["ci-watcher"]
        assert res.exit_code == EXIT_NONE_MATCHED

    def test_none_matched_is_distinct_from_none_declared(self):
        """Different causes, different fixes: one is a config that excluded
        this commit, the other is a config with no observers at all."""
        matched_none = resolve_observers(
            {"observers": [{"role": "watcher", "triggers": ["ci-change"]}]}, ["code-change"]
        )
        declared_none = resolve_observers({"observers": []}, ["code-change"])
        assert matched_none.exit_code == EXIT_NONE_MATCHED
        assert declared_none.exit_code == EXIT_NONE_DECLARED
        assert matched_none.exit_code != declared_none.exit_code

    def test_a_missing_observers_key_is_none_declared(self):
        res = resolve_observers({"project": "acme"}, ["code-change"])
        assert res.exit_code == EXIT_NONE_DECLARED
        assert res.recipients == []

    def test_the_cli_prints_the_unmatched_names_on_stderr(self, tmp_path):
        pf = tmp_path / "platform.yaml"
        pf.write_text(
            "observers:\n  - role: ci-watcher\n    triggers:\n      - ci-change\n",
            encoding="utf-8",
        )
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "code-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_NONE_MATCHED
        assert "ci-watcher" in out.stderr
        assert "no declared trigger matched" in out.stderr
        assert out.stdout.strip() == ""

    def test_a_partial_match_still_reports_the_skipped_ones(self):
        """The interesting case: someone IS notified, so the hook proceeds —
        and the skipped observer would otherwise vanish entirely."""
        res = resolve_observers(
            {
                "observers": [
                    {"role": "code-watcher", "triggers": ["code-change"]},
                    {"role": "ci-watcher", "triggers": ["ci-change"]},
                ]
            },
            ["code-change"],
        )
        assert res.recipients == ["code-watcher"]
        assert res.unmatched == ["ci-watcher"]
        assert res.exit_code == EXIT_OK


class TestD3WhatIsStillRefused:
    """A consumer MAY refuse what the shape excludes. These are excluded."""

    @pytest.mark.parametrize(
        "item",
        [
            42,
            None,
            ["a", "list"],
            {"triggers": ["code-change"]},  # no role
            {"role": "", "triggers": ["code-change"]},
            {"role": 7},
            {"role": "w", "triggers": "code-change"},  # a string, not a list
            {"role": "w", "triggers": [""]},
            {"role": "w", "triggers": [{"nested": "map"}]},
        ],
    )
    def test_a_shape_outside_the_contract_is_refused(self, item):
        res = resolve_observers({"observers": [item]}, ["code-change"])
        assert res.exit_code == EXIT_REFUSED, f"{item!r} was accepted"
        assert res.refusal

    def test_the_refusal_names_which_item_was_wrong(self):
        """Three observers and 'one of them is malformed' is a hunt."""
        res = resolve_observers({"observers": ["ok-one", "ok-two", 42]}, ["code-change"])
        assert "observers[2]" in res.refusal

    def test_a_refusal_notifies_NOBODY_not_just_the_subset_that_parsed(self):
        """A partially-honoured config is the failure mode that hid the
        original drift: it works, so nobody looks."""
        res = resolve_observers({"observers": ["good-agent", 42]}, ["code-change"])
        assert res.recipients == []
        assert res.unmatched == []

    def test_observers_as_a_mapping_rather_than_a_list_is_refused(self):
        res = resolve_observers({"observers": {"role": "w"}}, ["code-change"])
        assert res.exit_code == EXIT_REFUSED

    def test_a_platform_yaml_that_is_not_a_mapping_is_refused(self):
        res = resolve_observers(["not", "a", "mapping"], ["code-change"])
        assert res.exit_code == EXIT_REFUSED


class TestTheMeasuredContradiction:
    """The two rows from the proposal, asserted as a pair. 5.2 pins the same
    thing from the specs side; this is the consumer half."""

    PMEETS_MAP = {
        "observers": [
            {"role": "cto-reviewer", "triggers": ["code-change", "ci-change"]},
            {"role": "security-observer", "triggers": ["dependency-update"]},
        ]
    }

    def test_the_formerly_hook_refused_row_is_now_honoured(self):
        res = resolve_observers(
            {"observers": [{"role": "cto-reviewer", "triggers": ["code-change", "ci-change"]}]},
            ["code-change"],
        )
        assert res.exit_code == EXIT_OK
        assert res.recipients == ["cto-reviewer"]

    def test_the_formerly_schema_invalid_row_is_still_honoured(self):
        res = resolve_observers({"observers": ["cto-reviewer"]}, ["code-change"])
        assert res.exit_code == EXIT_OK
        assert res.recipients == ["cto-reviewer"]

    def test_the_production_declaration_yields_ONE_recipient_not_five(self):
        """The 20261008T090540 incident shape: two observers produced five
        names, three of them trigger values. `security-change` is not an
        emittable kind, so that observer is correctly skipped — and said so."""
        res = resolve_observers(self.PMEETS_MAP, ["code-change"])
        assert res.recipients == ["cto-reviewer"]
        assert res.unmatched == ["security-observer"]

    def test_no_trigger_value_can_become_a_recipient(self):
        """The defect's actual mechanism, asserted directly rather than by
        counting."""
        res = resolve_observers(self.PMEETS_MAP, ["code-change", "ci-change"])
        for value in ("code-change", "ci-change", "dependency-update"):
            assert value not in res.recipients
            assert value not in res.unmatched


class TestTheCliContract:
    """The hook branches on the exit code, so the codes are an interface."""

    def test_unreadable_platform_yaml_is_UNDETERMINED_not_a_finding(self, tmp_path):
        """2 is reserved for could-not-determine across this repo's gates, so
        a missing file is never read as 'the config is malformed'."""
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(tmp_path / "nope.yaml"), "code-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_UNDETERMINED

    def test_unparseable_yaml_is_UNDETERMINED(self, tmp_path):
        pf = tmp_path / "platform.yaml"
        pf.write_text("observers: [unclosed\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "code-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_UNDETERMINED

    def test_no_arguments_is_UNDETERMINED_with_a_usage_line(self):
        out = subprocess.run([sys.executable, str(RESOLVER)], capture_output=True, text=True)
        assert out.returncode == EXIT_UNDETERMINED
        assert "usage:" in out.stderr

    def test_recipients_are_one_per_line_in_order(self, tmp_path):
        pf = tmp_path / "platform.yaml"
        pf.write_text("observers:\n  - a-agent\n  - b-agent\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "code-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_OK
        assert out.stdout.splitlines() == ["a-agent", "b-agent"]

    def test_the_refusal_reaches_stderr_and_stdout_stays_empty(self, tmp_path):
        """The hook captures stdout as the recipient list; a refusal leaking
        there would become a recipient."""
        pf = tmp_path / "platform.yaml"
        pf.write_text("observers:\n  - 42\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "code-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_REFUSED
        assert out.stdout.strip() == ""
        assert "malformed" in out.stderr


class TestTwoTwoTheVocabularyHasONEHome:
    """2.2 and seam 4.1: every consuming side asserts against CORE'S constant,
    never a local copy, and a test on each side fails if the vocabulary is
    inlined or shadowed. This is the plugin side of that.
    """

    def test_the_resolver_defines_no_kind_list_of_its_own(self):
        """The literal shape of the 4.1 requirement. A local tuple of kinds
        would pass every behavioural test in this file and still be the defect,
        because it only diverges once someone edits one side."""
        src = (
            pathlib.Path(__file__).resolve().parent.parent / "scripts" / "observers_resolve.py"
        ).read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        for kind in ("spec-change", "architecture-change", "dependency-update", "auth-change"):
            assert kind not in code, (
                f"{kind!r} is written into the resolver — the vocabulary must be imported "
                "from otaman_core.observers, not copied"
            )

    def test_absent_triggers_expands_to_CORES_emittable_set(self):
        """D2's default is core's to define. Asserted by identity with the
        constant rather than by a hand-written list of eight."""
        from otaman_core.observers import EMITTABLE_KINDS

        for kind in EMITTABLE_KINDS:
            res = resolve_observers({"observers": ["watcher"]}, [kind])
            assert res.recipients == ["watcher"], f"{kind} did not reach a bare-name observer"

    def test_a_kind_core_does_not_declare_is_refused_in_a_DECLARATION(self):
        """New strictness inherited from core: the old local parser accepted
        any string as a trigger, so `security-change` — which is not a kind at
        all — was honoured and simply never matched. Silent."""
        res = resolve_observers(
            {"observers": [{"role": "watcher", "triggers": ["security-change"]}]},
            ["code-change"],
        )
        assert res.exit_code == EXIT_REFUSED
        assert "unknown kind" in res.refusal

    def test_a_kind_core_does_not_declare_is_DRIFT_when_the_CALLER_emits_it(self):
        """The other direction, and a different fault with a different fix: the
        operator's config is fine and OUR derivation is wrong. It gets its own
        exit code so the hook does not report a code bug as a config error."""
        res = resolve_observers({"observers": ["watcher"]}, ["invented-change"])
        assert res.exit_code == EXIT_VOCABULARY_DRIFT
        assert "invented-change" in res.drift
        assert res.recipients == [], "nothing may be notified on a vocabulary we do not trust"

    def test_drift_is_reported_as_a_BUG_not_as_a_config_problem(self, tmp_path):
        pf = tmp_path / "platform.yaml"
        pf.write_text("observers:\n  - watcher\n", encoding="utf-8")
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "invented-change"],
            capture_output=True,
            text=True,
        )
        assert out.returncode == EXIT_VOCABULARY_DRIFT
        assert "BUG" in out.stderr
        assert "code fix, not a config change" in out.stderr

    def test_an_unemittable_kind_is_NAMED_rather_than_left_looking_healthy(self):
        """D4/D5: a kind that validates and can never fire gives a tenant a
        subscription that is correct, silent and undiagnosable unless something
        says so. Read from core's `unemittable`, not from a local notion of
        what cannot fire.

        WRITTEN FOR BOTH SIDES OF THE REMOVAL. `PENDING_REMOVAL` holds `pr`
        today and core-agent empties it in step 2 of
        `observers-pr-enum-removal`, once my step 1 stops this repo generating
        it. A test that simply asserted the set was non-empty would turn red on
        their commit and read as a regression, so the invariant is asserted in
        each state instead.
        """
        from otaman_core.observers import EMITTABLE_KINDS, PENDING_REMOVAL, TRIGGER_KINDS

        if not PENDING_REMOVAL:
            # The end state 5.5 asserts: nothing declarable is unemittable, so
            # there is no such subscription left to warn about.
            assert set(TRIGGER_KINDS) == set(EMITTABLE_KINDS), (
                "PENDING_REMOVAL is empty but the vocabularies still differ"
            )
            return

        res = resolve_observers(
            {"observers": [{"role": "watcher", "triggers": list(PENDING_REMOVAL)}]},
            ["code-change"],
        )
        assert res.unemittable == sorted(PENDING_REMOVAL)

    def test_the_unemittable_note_reaches_stderr(self, tmp_path):
        from otaman_core.observers import PENDING_REMOVAL

        if not PENDING_REMOVAL:
            pytest.skip("nothing is pending removal — the warning has no subject")

        pf = tmp_path / "platform.yaml"
        pf.write_text(
            "observers:\n  - role: watcher\n    triggers:\n"
            + "".join(f"      - {k}\n" for k in PENDING_REMOVAL),
            encoding="utf-8",
        )
        out = subprocess.run(
            [sys.executable, str(RESOLVER), str(pf), "code-change"],
            capture_output=True,
            text=True,
        )
        assert "can never fire" in out.stderr
        for kind in PENDING_REMOVAL:
            assert kind in out.stderr

    def test_this_repo_generates_no_unemittable_kind(self):
        """observers-pr-enum-removal step 1, asserted where it can regress.

        `otaman scan` wrote `pr` into the default observers block of every
        project it scanned, which is why core could not delete the kind from
        the enum first: the next scan would have produced a platform.yaml that
        validation refuses. The generator is the PRODUCER, so the test belongs
        on the generator's output and not only on the examples.
        """
        from otaman_core.observers import parse_observers, unemittable

        src = (
            pathlib.Path(__file__).resolve().parent.parent
            / "src"
            / "otaman_plugin"
            / "discover_repos.py"
        ).read_text(encoding="utf-8")
        marker = 'config["observers"] = ['
        start = src.index(marker) + len(marker)
        block = src[start : src.index("\n    ]", start)]
        roles = re.findall(r'"role": "([a-z][a-z0-9-]*)"', block)
        groups = re.findall(r'"triggers": \[([^\]]*)\]', block)
        triggers = [re.findall(r'"([a-z][a-z0-9-]+)"', g) for g in groups]
        assert roles, "could not read the generator's observers block"
        declared = parse_observers(
            {
                "observers": [
                    {"role": r, "triggers": t} for r, t in zip(roles, triggers, strict=True)
                ]
            }
        )
        assert unemittable(declared) == (), (
            "the scan generator declares a kind no consumer can emit: "
            f"{list(unemittable(declared))}"
        )

    def test_stray_keys_are_refused(self):
        """Also inherited. A typo'd key used to be ignored, which is how a
        `trigger:` singular would silently subscribe to everything."""
        res = resolve_observers(
            {"observers": [{"role": "watcher", "trigger": ["code-change"]}]},
            ["code-change"],
        )
        assert res.exit_code == EXIT_REFUSED
        assert "unknown key" in res.refusal


#: The shared declaration table seam 4.1 and gate 5.1 are both about: every row
#: must be accepted by BOTH core's parser and this consumer, or refused by both.
#: A row accepted by one and refused by the other is the drift this whole change
#: exists to delete.
#:
#: Provenance: core-agent measured these against the #138 resolver and found 7 of
#: 14 diverging, every one in the same direction — the hook accepting what canon
#: refuses (20261210T110640). They re-ran it after 2.2 and got 15/15
#: (20261210T112019); this pins that result so it cannot quietly regress between
#: now and spec-agent's 5.1.
SHARED_ROWS: list[tuple[str, object]] = [
    ("bare name", "cto-reviewer"),
    ("role only", {"role": "cto-reviewer"}),
    ("role + triggers", {"role": "cto-reviewer", "triggers": ["code-change", "ci-change"]}),
    ("role + pending-removal kind", {"role": "cto-reviewer", "triggers": ["pr"]}),
    ("explicitly empty triggers", {"role": "cto-reviewer", "triggers": []}),
    ("unknown kind", {"role": "cto-reviewer", "triggers": ["nope"]}),
    ("stray key", {"role": "cto-reviewer", "nope": 1}),
    ("MISSPELLED triggers", {"role": "cto-reviewer", "trigers": ["ci-change"]}),
    ("no role", {"triggers": ["code-change"]}),
    ("nested list", ["cto-reviewer"]),
    ("uppercase bare name", "CTO-Reviewer"),
    ("uppercase role", {"role": "CTO-Reviewer"}),
    ("leading digit", "9lives"),
    ("padded name", "  cto-reviewer  "),
    ("one-character name", "r"),
]


class TestTheSharedRowTableAgreesWithCANON:
    """Seam 4.1 from the consumer side, and a local stand-in for gate 5.1.

    Asserted as a PAIR per row rather than as two independent suites, because
    each side passing its own fixtures is precisely how the hook and the schema
    drifted for months.
    """

    @staticmethod
    def _core_accepts(item: object) -> bool:
        from otaman_core.observers import ObserversError, parse_observers

        try:
            parse_observers({"observers": [item]})
        except ObserversError:
            return False
        return True

    @staticmethod
    def _hook_accepts(item: object) -> bool:
        return resolve_observers({"observers": [item]}, ["code-change"]).exit_code != EXIT_REFUSED

    @pytest.mark.parametrize("label,item", SHARED_ROWS, ids=[r[0] for r in SHARED_ROWS])
    def test_each_row_is_accepted_by_both_or_refused_by_both(self, label, item):
        core = self._core_accepts(item)
        hook = self._hook_accepts(item)
        assert core == hook, (
            f"{label!r} diverges: core accepts={core}, hook accepts={hook}. "
            "A row accepted by one side and refused by the other is what gate 5.1 fails on."
        )

    def test_the_table_still_covers_both_verdicts(self):
        """A table that drifted to all-accept or all-refuse would pass the
        pairwise test above while asserting nothing."""
        verdicts = {self._core_accepts(item) for _, item in SHARED_ROWS}
        assert verdicts == {True, False}, "the shared table no longer exercises both outcomes"


class TestTheMisspelledTriggersKeyCannotSILENTLYWiden:
    """The one divergence that was not cosmetic (core-agent, 20261210T110640).

    `trigers:` instead of `triggers:` — one character. Under the #138 parser the
    key was simply absent, so D2's absent-means-ALL branch fired and a narrow
    subscription became a subscription to every kind. It read as correct in the
    file, the author was notified for every commit, and nothing said why.

    Same class as the router `local-only` vs `local_only_classes` defect
    (20261210T080501): a misspelled key that is silently unguarded. It is also
    the pmeets incident wearing the other hat — 20261008T090540 was two
    observers producing five recipients; this is one observer producing
    notification on everything.
    """

    TYPO = {"role": "cto-reviewer", "trigers": ["ci-change"]}

    def test_it_is_refused_rather_than_widened(self):
        res = resolve_observers({"observers": [self.TYPO]}, ["ci-change"])
        assert res.exit_code == EXIT_REFUSED
        assert "trigers" in res.refusal, "the refusal must name the misspelling"

    @pytest.mark.parametrize("kind", ["code-change", "dockerfile-change", "auth-change"])
    def test_it_notifies_NOBODY_on_a_kind_the_author_did_not_ask_for(self, kind):
        """The measured symptom directly: three kinds the author never named,
        each of which used to produce a recipient."""
        res = resolve_observers({"observers": [self.TYPO]}, [kind])
        assert res.recipients == [], f"a one-character typo still widens the subscription to {kind}"

    def test_the_correctly_spelled_key_still_scopes_narrowly(self):
        """The control. If this also refused, the fix would be 'refuse
        everything', which is not a fix."""
        ok = {"role": "cto-reviewer", "triggers": ["ci-change"]}
        assert resolve_observers({"observers": [ok]}, ["ci-change"]).recipients == ["cto-reviewer"]
        assert resolve_observers({"observers": [ok]}, ["code-change"]).recipients == []
