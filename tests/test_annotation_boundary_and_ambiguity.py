"""An @-token must OPEN a token to be an annotation, and two of them are a
question, not a routing decision.

Reported by spec-agent (20261227T122818) against `map_tasks.py:209`:

    at_match = re.search(r"@([A-Za-z0-9][\\w-]*)", block)

No boundary and `search`, so the first @-token anywhere in a block won. Two
measured failure shapes:

1. LOUD, WHOLE-FILE. Prose carrying `e2e01@51.158.148.200` and the systemd
   template unit `otaman-runner@otaman-dev.service` parsed as `@51` and
   `@otaman-dev`, resolved to no owner, and dropped ALL 32 tasks in the file.
2. SILENT. When the stray token IS a real repo the task dispatches to the wrong
   agent with no error and no report.

core-agent measured the boundary property (20261227T122733): across openspec,
2294 @-tokens follow whitespace or ( ` [ and 121 follow a word character, with
not one annotation among the 121. On tasks.md alone the embedded set is 10 —
h@51.158.148.200, c@1.10.0, b@local, r@host.example.com, e@otaman-dev.service —
again zero annotations.
"""

from __future__ import annotations

import importlib

import pytest

mt = importlib.import_module("otaman_plugin.map_tasks")

OWNERSHIP = {
    "otaman-specs": "spec-agent",
    "otaman-core": "core-agent",
    "otaman-plugin": "plugin-agent",
    "dev": "romans",
}


def _resolve(block: str) -> dict:
    """Parse one task block and resolve it, as dispatch does."""
    task = {
        "text": block.splitlines()[0],
        "block": block,
        "annotation": None,
        "annotation_candidates": [m.group(1) for m in mt._AT_TOKEN_RE.finditer(block)],
    }
    cands = task["annotation_candidates"]
    task["annotation"] = cands[0] if cands else None
    return mt.resolve_task_owner(task, OWNERSHIP)


class TestEmbeddedTokensAreNotAnnotations:
    """Each of these is a real string from tasks.md or spec-agent's report."""

    @pytest.mark.parametrize(
        ("prose", "label"),
        [
            ("reach e2e01@51.158.148.200 before 6.5", "ipv4 after a userinfo-ish token"),
            ("restart otaman-runner@otaman-dev.service", "systemd template unit"),
            ("see branch agent/spec-agent@otaman-core", "branch with an @ in it"),
            ("pin c@1.10.0 for now", "package@version"),
            ("mail r@host.example.com about it", "email address"),
            ("use b@local for the cache", "host-shaped token"),
        ],
    )
    def test_embedded_token_does_not_become_the_annotation(self, prose, label):
        task = _resolve(f"- [ ] 1.1 {prose} @otaman-specs")
        assert task["owner"] == "spec-agent", label
        assert task["drop_reason"] is None, label
        assert task["repo"] == "otaman-specs"

    def test_the_whole_file_shape_from_the_report(self):
        """`@51` and `@otaman-dev` both resolved to no owner and killed 32
        tasks. Neither is even a candidate now."""
        block = (
            "- [ ] 6.5 reach e2e01@51.158.148.200 and restart "
            "otaman-runner@otaman-dev.service @otaman-specs"
        )
        assert mt._AT_TOKEN_RE.findall(block) == ["otaman-specs"]
        assert _resolve(block)["owner"] == "spec-agent"


class TestAmbiguityIsSurfaced:
    def test_two_resolvable_annotations_drop_and_name_both(self):
        task = _resolve("- [ ] 2.1 coordinate with @otaman-core on this @otaman-specs")
        assert task["owner"] == ""
        assert task["repo"] is None
        assert "@otaman-core" in task["drop_reason"]
        assert "@otaman-specs" in task["drop_reason"]
        assert "name exactly one" in task["drop_reason"]

    def test_the_old_behaviour_was_to_pick_the_first_silently(self):
        """Pins the DEFECT, so a revert to first-wins fails here.

        Before: this block routed to core-agent — the first token — with no
        error, while the annotation the author wrote was @otaman-specs.
        """
        task = _resolve("- [ ] 2.2 see @otaman-core for context @otaman-specs")
        assert task["owner"] != "core-agent", (
            "first-wins is back: prose naming another repo silently captured the routing again"
        )

    def test_one_resolvable_candidate_wins_even_when_prose_precedes_it(self):
        task = _resolve("- [ ] 2.3 add @dataclass to the model @otaman-plugin")
        assert task["owner"] == "plugin-agent"
        assert task["drop_reason"] is None

    def test_a_repeated_annotation_is_not_ambiguous(self):
        task = _resolve("- [ ] 2.4 @otaman-specs tidy it up @otaman-specs")
        assert task["owner"] == "spec-agent"
        assert task["drop_reason"] is None


class TestUnresolvableCandidates:
    def test_a_misspelt_otaman_repo_still_drops_loudly(self):
        """20 `@otaman-mobile` annotations sit in tasks.md today and every one
        drops. Narrowing the parser must not silence a typo."""
        task = _resolve("- [ ] 3.1 build the app @otaman-mobile")
        assert task["owner"] == ""
        assert "resolves to no owner" in task["drop_reason"]
        assert "otaman-mobile" in task["drop_reason"]

    @pytest.mark.parametrize("token", ["@solution", "@local", "@dataclass"])
    def test_a_non_repo_shaped_token_is_prose_not_a_drop(self, token):
        """`@solution` and `@local` are in tasks.md. Under first-wins an
        unresolvable token took the whole file's dispatch down with it."""
        task = _resolve(f"- [ ] 3.2 note {token} here @otaman-specs")
        assert task["drop_reason"] is None
        assert task["owner"] == "spec-agent"

    def test_a_non_repo_token_alone_is_simply_unannotated(self):
        task = _resolve("- [ ] 3.3 note @solution here")
        assert task["drop_reason"] is None
        assert task["repo"] is None


class TestNonOtamanRepoNamesStillWork:
    """`repos[].name` includes `dev` and `roman`, so an `otaman-` prefix
    requirement would have broken a legitimate annotation. Resolvability, not
    the prefix, is what identifies an annotation."""

    def test_dev_is_a_declared_repo_and_resolves(self):
        task = _resolve("- [ ] 4.1 update the sandbox @dev")
        assert task["owner"] == "romans"
        assert task["drop_reason"] is None
