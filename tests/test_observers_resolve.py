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

    def test_surrounding_whitespace_in_a_name_is_not_a_different_agent(self):
        res = resolve_observers({"observers": ["  cto-reviewer  "]}, ["code-change"])
        assert res.recipients == ["cto-reviewer"]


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
        res = resolve_observers({"observers": [{"role": "w", "triggers": []}]}, ["code-change"])
        assert "ALL kinds" in res.refusal
        assert "Remove the key" in res.refusal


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
            {"observers": [{"role": "w", "triggers": ["ci-change"]}]}, ["code-change"]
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
            {"role": "security-observer", "triggers": ["security-change"]},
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
        for value in ("code-change", "ci-change", "security-change"):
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
