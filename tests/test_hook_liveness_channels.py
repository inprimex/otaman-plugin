"""A hook is looked for on the channel it actually ships by.

THE DEFECT, measured on this tenant 2026-12-23 and found by spec-agent's
clean-CE E2E (20261223T110506).

`session-start-specs-drain.sh` was present and live at
`~/.otaman/otaman-plugin-tree/hooks/`, and `otaman doctor` reported
`NSS1_HOOK_INERT` at severity **error** — with a remedy ("reinstall so
scripts/_resolve.sh ships alongside the hooks") that could never fix it,
because the premise was wrong. It sent spec-agent looking for a packaging
defect that did not exist, in the middle of an E2E whose real finding was
somewhere else entirely.

THE CAUSE IS A CHANNEL ASYMMETRY:

    post-commit-hook.sh           wheel  (pyproject force-include)
    spec-change-hook.sh           wheel
    check-branch.sh               wheel
    session-start-specs-drain.sh  plugin TREE (plugin-tree.tar.gz) — a
                                  different artifact at a different path

`locate_hook` searched `scripts/` and its `../hooks/` sibling. That sibling
exists in a dev checkout, so the check passed here and failed on every real
wheel install — the inverse of the usual trap, where dev is the broken one.

WHY THIS IS THE SAME FAMILY AS THE CHECK ITSELF. no-silent-success exists
because a check that cannot run must not render as OK. This is its mirror: a
check that cannot SEE must not render as a definite failure. `Liveness.performed`
already modelled the distinction; the locator just never used it.
"""

from __future__ import annotations

import pathlib

import pytest

from otaman_plugin.hook_liveness import (
    LIVENESS_CHECKED_HOOKS,
    TREE_RESIDENT_HOOKS,
    hook_search_paths,
    locate_hook,
)

TREE_HOOK = "session-start-specs-drain.sh"
WHEEL_HOOK = "post-commit-hook.sh"


def wheel_layout(tmp_path: pathlib.Path) -> pathlib.Path:
    """An installed package: `scripts/` with NO `hooks/` sibling."""
    scripts = tmp_path / "site-packages" / "otaman_plugin" / "scripts"
    scripts.mkdir(parents=True)
    (scripts / WHEEL_HOOK).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    return scripts


def tree_layout(tmp_path: pathlib.Path, *, with_hook: bool = True) -> pathlib.Path:
    """A plugin tree: `hooks/` plus `scripts/`, as plugin-tree.tar.gz ships."""
    tree = tmp_path / "otaman-plugin-tree"
    (tree / "hooks").mkdir(parents=True)
    (tree / "scripts").mkdir(parents=True)
    if with_hook:
        (tree / "hooks" / TREE_HOOK).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
    return tree


class TestTheWheelInstallCaseThatWasBroken:
    def test_a_tree_hook_is_FOUND_when_the_tree_is_declared(self, tmp_path):
        """The bug, directly. Before the fix this returned the scripts/ path
        and the probe reported the hook missing."""
        scripts = wheel_layout(tmp_path)
        tree = tree_layout(tmp_path)
        found = locate_hook(scripts, TREE_HOOK, tree_dir=tree)
        assert found == tree / "hooks" / TREE_HOOK
        assert found.is_file()

    def test_without_a_tree_it_reports_NOT_CHECKED_rather_than_inert(self, tmp_path):
        """`None` means the caller must render 'did not check'. Returning the
        scripts/ path here is what produced a definite negative about a place
        the check could not see."""
        scripts = wheel_layout(tmp_path)
        assert locate_hook(scripts, TREE_HOOK, tree_dir=None) is None

    def test_a_declared_tree_that_lacks_the_hook_IS_a_real_finding(self, tmp_path):
        """Not-checked is for 'nowhere to look', not for 'looked and absent'.
        A tree that exists without the hook is the haulops shape and must still
        report."""
        scripts = wheel_layout(tmp_path)
        tree = tree_layout(tmp_path, with_hook=False)
        found = locate_hook(scripts, TREE_HOOK, tree_dir=tree)
        assert found is not None, "an absent hook in a real tree must not be silenced"
        assert not found.is_file()


class TestTheWheelHooksAreUnaffected:
    """The three git hooks resolved correctly before and must keep doing so —
    this fix must not trade one channel's correctness for the other's."""

    def test_a_wheel_hook_resolves_from_scripts(self, tmp_path):
        scripts = wheel_layout(tmp_path)
        assert locate_hook(scripts, WHEEL_HOOK) == scripts / WHEEL_HOOK

    def test_a_MISSING_wheel_hook_still_reports_against_scripts(self, tmp_path):
        """Never None for a wheel hook: it genuinely should be in scripts/, so
        absence is a finding, not an unknown."""
        scripts = wheel_layout(tmp_path)
        found = locate_hook(scripts, "spec-change-hook.sh", tree_dir=None)
        assert found == scripts / "spec-change-hook.sh"
        assert not found.is_file()

    def test_a_wheel_hook_is_not_diverted_to_the_tree(self, tmp_path):
        """Precedence: the installed package wins for its own hooks, even when
        a tree is declared and also carries one."""
        scripts = wheel_layout(tmp_path)
        tree = tree_layout(tmp_path)
        (tree / "hooks" / WHEEL_HOOK).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        assert locate_hook(scripts, WHEEL_HOOK, tree_dir=tree) == scripts / WHEEL_HOOK


class TestTheDevCheckoutStillWorks:
    """The sibling layout is why this bug hid: it is correct here and only here."""

    def test_the_hooks_sibling_is_still_searched(self, tmp_path):
        repo = tmp_path / "otaman-plugin"
        (repo / "scripts").mkdir(parents=True)
        (repo / "hooks").mkdir(parents=True)
        (repo / "hooks" / TREE_HOOK).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        assert locate_hook(repo / "scripts", TREE_HOOK) == repo / "hooks" / TREE_HOOK

    def test_the_sibling_is_preferred_over_a_declared_tree(self, tmp_path):
        """A dev checkout is what the developer is editing; a stale tree must
        not shadow it."""
        repo = tmp_path / "otaman-plugin"
        (repo / "scripts").mkdir(parents=True)
        (repo / "hooks").mkdir(parents=True)
        (repo / "hooks" / TREE_HOOK).write_text("#!/usr/bin/env bash\n", encoding="utf-8")
        tree = tree_layout(tmp_path)
        assert locate_hook(repo / "scripts", TREE_HOOK, tree_dir=tree) == (
            repo / "hooks" / TREE_HOOK
        )


class TestTheChannelClassificationIsHONEST:
    def test_every_tree_resident_hook_is_a_checked_hook(self):
        """A classification naming a hook nobody checks is dead data."""
        assert TREE_RESIDENT_HOOKS <= set(LIVENESS_CHECKED_HOOKS)

    def test_the_tree_set_matches_what_the_WHEEL_actually_omits(self):
        """The classification is a claim about pyproject's force-include list.
        If someone adds a session hook to the wheel, or adds a hooks/-resident
        hook to the checked set, this fails rather than drifting."""
        repo = pathlib.Path(__file__).resolve().parent.parent
        forced = (repo / "pyproject.toml").read_text(encoding="utf-8")
        for hook in LIVENESS_CHECKED_HOOKS:
            in_wheel = f'"scripts/{hook}"' in forced
            is_tree = hook in TREE_RESIDENT_HOOKS
            assert in_wheel != is_tree, (
                f"{hook}: force-included={in_wheel}, classified tree-resident={is_tree} "
                "— the classification and the packaging disagree"
            )

    @pytest.mark.parametrize("hook", sorted(TREE_RESIDENT_HOOKS))
    def test_a_tree_hook_really_lives_under_hooks_in_this_repo(self, hook):
        repo = pathlib.Path(__file__).resolve().parent.parent
        assert (repo / "hooks" / hook).is_file()
        assert not (repo / "scripts" / hook).exists()

    def test_search_paths_are_ordered_package_then_sibling_then_tree(self, tmp_path):
        """Order is behaviour: it decides which of two installed copies wins."""
        scripts = tmp_path / "pkg" / "scripts"
        tree = tmp_path / "tree"
        paths = hook_search_paths(scripts, TREE_HOOK, tree_dir=tree)
        assert paths == [
            scripts / TREE_HOOK,
            scripts.parent / "hooks" / TREE_HOOK,
            tree / "hooks" / TREE_HOOK,
        ]
