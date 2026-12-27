"""The committed dev guide must not re-home the ruff pin, and must not
document a workspace root that does not exist.

Both defects shipped together in CLAUDE.md and were found by running the
commands, not by reading them:

    uv sync --all-packages            -> error: No `pyproject.toml` found
    uv run --package otaman-plugin …  -> otaman-core was not found in the
                                         package registry
    uvx ruff@0.16.3 check .           -> uvx not on PATH, and the fleet pin
                                         had been 0.16.9 since #148

The version one is the drift this file guards. #148 moved the pin into
`[dependency-groups] dev` and made CI *derive* it precisely so there would be
one number per fleet; a literal in the guide is a second home that nothing
keeps equal, and it was already unequal by two patch releases.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
GUIDE = REPO / "CLAUDE.md"

# `ruff@0.16.3`, `ruff==0.16.9`, `ruff 0.16.9` — a concrete version glued to
# the tool name. The derivation line in the guide spells the version as the
# regex `[0-9]+\.[0-9]+\.[0-9]+`, which is deliberately not matched here.
_LITERAL_RUFF_VERSION = re.compile(r"ruff\s*[@=]{1,2}\s*\d+\.\d+\.\d+")


def test_guide_does_not_re_home_the_ruff_pin() -> None:
    hits = _LITERAL_RUFF_VERSION.findall(GUIDE.read_text())
    assert not hits, (
        f"CLAUDE.md names a concrete ruff version {hits}. The pin lives once, in "
        "pyproject.toml's `[dependency-groups] dev`, and CI derives it from there "
        "(#148). Derive it in the guide too instead of copying the number."
    )


def test_the_pin_is_actually_single_homed_where_the_guide_says_it_is() -> None:
    """The guide's derivation only works if the pin is where it claims."""
    pins = re.findall(r"ruff==(\d+\.\d+\.\d+)", (REPO / "pyproject.toml").read_text())
    assert len(pins) == 1, (
        f"expected exactly one exact ruff pin in pyproject.toml, found {pins}. "
        "The guide's `grep -oE 'ruff==…' | head -1` silently takes the first of "
        "several, which is how two homes stay unequal without anyone noticing."
    )


@pytest.mark.parametrize(
    "dead_command",
    [
        "uv sync --all-packages",
        "uv run --package otaman-plugin pytest",
        "uvx ",
    ],
)
def test_guide_does_not_document_commands_that_cannot_run_here(
    dead_command: str,
) -> None:
    """Each of these was in the guide and each errors out.

    `uv sync --all-packages` and `uv run --package` both need a
    workspace-root pyproject.toml, which does not exist and should not be
    created — CI generates an ephemeral one per run. `uvx` is not on PATH.
    """
    assert dead_command not in GUIDE.read_text(), (
        f"CLAUDE.md documents `{dead_command}`, which does not run in this "
        "layout. Verify a documented command by running it before committing it."
    )


def test_guide_documents_the_sibling_requirement_pytest_actually_imposes() -> None:
    """`pythonpath` imports otaman-cli without installing it — a checkout the
    guide must name, or a contributor gets a bare ImportError."""
    assert "../otaman-cli/src" in (REPO / "pyproject.toml").read_text()
    guide = GUIDE.read_text()
    assert "otaman-cli" in guide and "otaman-core" in guide, (
        "pytest puts both sibling checkouts on the path; the guide names only some of them."
    )
