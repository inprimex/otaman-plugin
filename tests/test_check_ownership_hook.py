"""Tests for scripts/check-ownership.sh.

Focus of this suite: the deny path must surface its reason. The hook used
to print JSON *and* exit 2, but exit 2 makes Claude Code ignore stdout JSON
and read (empty) stderr — so denials showed only a generic "denied" (the
same opacity bug fixed in check-blocked.sh, issue #73). Every deny site now
emits permissionDecision:deny + permissionDecisionReason + systemMessage and
exits 0. These tests also lock in the underlying ownership / spec / contract
protection behaviour, which previously had no regression coverage.

F013 (2026-07-08): the hook resolves enforcement identity by shelling out
to `otaman whoami --resolve-only` (see resolve_enforcement_identity in
scripts/_resolve.sh) instead of trusting the agent-writable OTAMAN_AGENT
env var directly. Identity is asserted here via a `.otaman` `agent:`
marker in the fixture project root, consumed through a stub `otaman`
binary (tests/conftest.py::otaman_stub_bin) that delegates to the real
otaman_core.identity.resolve_enforcement_identity().

Runs the real shell hook via subprocess against a fixture otaman project.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest
from _hook_env import hook_path
from posix_shell import BASH

REPO = Path(__file__).parent.parent
HOOK = REPO / "scripts" / "check-ownership.sh"
AGENT = "test-agent"


@pytest.fixture
def project(tmp_path):
    root = tmp_path / "proj"
    (root / ".agents" / "blocked").mkdir(parents=True)
    (root / "platform.yaml").write_text(
        'project: test\nversion: "1.0"\nspecs:\n  path: ../specsrepo\n  format: openspec\n',
        encoding="utf-8",
    )
    # Bare line ("." → maestro_root, for find_maestro_root) plus an
    # `agent:` field — the F013 enforcement resolver reads this via a CWD
    # ancestry walk starting at the hook subprocess's cwd (== root).
    (root / ".otaman").write_text(f".\nagent: {AGENT}\n", encoding="utf-8")
    # Pretty-printed (one field per line) — matches `otaman init` output,
    # which the sed field extraction relies on.
    (root / ".agents" / "ownership.json").write_text(
        json.dumps(
            {
                "project": "test",
                "repos": [
                    {"name": "myrepo", "path": "../myrepo", "owner": AGENT},
                    {"name": "otherrepo", "path": "../otherrepo", "owner": "other-agent"},
                    {"name": "specsrepo", "path": "../specsrepo", "owner": "spec-agent"},
                ],
            },
            indent=2,
        ),
        encoding="utf-8",
    )
    for r in ("myrepo", "otherrepo", "specsrepo"):
        (tmp_path / r / "src").mkdir(parents=True)
    return {"root": root, "base": tmp_path}


def run_write(project, target: Path, path=None) -> tuple[int, dict | None]:
    payload = json.dumps(
        {"tool_name": "Edit", "tool_input": {"file_path": str(target)}, "file_path": str(target)}
    )
    return _run(project, payload, path=path)


def run_bash(project, command: str, path=None) -> tuple[int, dict | None]:
    payload = json.dumps(
        {"tool_name": "Bash", "tool_input": {"command": command}, "command": command}
    )
    return _run(project, payload, path=path)


def _run(project, payload: str, path=None) -> tuple[int, dict | None]:
    root = project["root"]
    env_path = hook_path(path) if path else hook_path()
    proc = subprocess.run(
        [BASH, str(HOOK)],
        input=payload,
        capture_output=True,
        text=True,
        timeout=15,
        cwd=str(root),
        env={"PATH": env_path, "HOME": str(root)},
    )
    out = proc.stdout.strip()
    if not out and proc.stderr.strip():
        # A hook that wrote to stderr and nothing to stdout made NO decision.
        # Returning (rc, None) here reads as "allow" to `assert_allowed`, which
        # only checks rc == 0 and parsed is None — exactly what a hook that
        # never ran returns. Measured on the allow path: rc 0, stdout empty,
        # stderr EMPTY. So non-empty stderr with no stdout is never an allow.
        #
        # This is also the diagnostic the Windows leg has been throwing away:
        # 14 of its 58 failures are "deny must emit JSON on stdout" with
        # `assert None is not None` and no clue why, because stderr never left
        # this function (otaman-plugin#176 measured the class).
        raise AssertionError(
            f"hook produced no decision (rc={proc.returncode}); stderr: {proc.stderr.strip()[:800]}"
        )
    return proc.returncode, (json.loads(out) if out else None)


def assert_allowed(rc: int, parsed: dict | None):
    assert rc == 0
    assert parsed is None, f"expected allow (no output), got {parsed}"


def assert_denied(rc: int, parsed: dict | None) -> str:
    # The core fix: deny MUST exit 0 (not 2) so the JSON is honoured.
    assert rc == 0, f"deny must exit 0 (not {rc}); exit 2 discards stdout JSON"
    assert parsed is not None, "deny must emit JSON on stdout"
    hso = parsed["hookSpecificOutput"]
    assert hso["hookEventName"] == "PreToolUse"
    assert hso["permissionDecision"] == "deny"
    assert hso.get("permissionDecisionReason"), "reason must reach the model"
    assert parsed.get("systemMessage"), "reason must reach the operator"
    return hso["permissionDecisionReason"]


class TestAllow:
    def test_own_repo_write_allowed(self, project, otaman_stub_bin):
        assert_allowed(
            *run_write(project, project["base"] / "myrepo" / "src" / "foo.py", path=otaman_stub_bin)
        )

    def test_coordination_file_allowed(self, project, otaman_stub_bin):
        assert_allowed(
            *run_write(
                project,
                project["root"] / ".agents" / "blocked" / f"{AGENT}.md",
                path=otaman_stub_bin,
            )
        )

    def test_own_repo_contract_allowed(self, project, otaman_stub_bin):
        # Repo owner may modify contracts in their own repo.
        assert_allowed(
            *run_write(
                project, project["base"] / "myrepo" / "api.openapi.yaml", path=otaman_stub_bin
            )
        )

    def test_own_repo_bash_redirect_allowed(self, project, otaman_stub_bin):
        tgt = project["base"] / "myrepo" / "src" / "x.txt"
        assert_allowed(*run_bash(project, f"echo hi > {tgt}", path=otaman_stub_bin))


class TestDenySurfacesReason:
    def test_other_agent_repo_denied(self, project, otaman_stub_bin):
        reason = assert_denied(
            *run_write(
                project, project["base"] / "otherrepo" / "src" / "bar.py", path=otaman_stub_bin
            )
        )
        assert "otherrepo" in reason and "other-agent" in reason

    def test_specs_repo_denied_for_non_owner(self, project, otaman_stub_bin):
        reason = assert_denied(
            *run_write(
                project,
                project["base"] / "specsrepo" / "openspec" / "spec.md",
                path=otaman_stub_bin,
            )
        )
        assert "/otaman:propose" in reason

    def test_contract_in_other_repo_denied(self, project, otaman_stub_bin):
        reason = assert_denied(
            *run_write(
                project, project["base"] / "otherrepo" / "api.openapi.yaml", path=otaman_stub_bin
            )
        )
        assert "contract" in reason.lower()
        assert "/otaman:propose" in reason

    def test_schemas_dir_in_other_repo_denied(self, project, otaman_stub_bin):
        reason = assert_denied(
            *run_write(
                project, project["base"] / "otherrepo" / "schemas" / "x.json", path=otaman_stub_bin
            )
        )
        assert "/otaman:propose" in reason

    def test_bash_redirect_to_other_repo_denied(self, project, otaman_stub_bin):
        tgt = project["base"] / "otherrepo" / "src" / "x.txt"
        reason = assert_denied(
            *run_bash(project, f"echo hi > {tgt.as_posix()}", path=otaman_stub_bin)
        )
        assert "Bash redirect" in reason

    def test_deny_json_is_valid_with_quoted_agent_name(self, project, otaman_stub_bin):
        # The reason quotes the agent name (Agent "test-agent" ...); the
        # helper must JSON-escape those quotes. json.loads in _run already
        # proves validity — assert the quoting made it through intact.
        reason = assert_denied(
            *run_write(
                project, project["base"] / "otherrepo" / "src" / "bar.py", path=otaman_stub_bin
            )
        )
        assert '"test-agent"' in reason


class TestF013EnforcementIdentity:
    """F013: enforcement identity no longer trusts OTAMAN_AGENT / current-agent."""

    def test_otaman_agent_env_spoof_is_ignored(self, project, otaman_stub_bin, monkeypatch):
        # Spoof OTAMAN_AGENT to claim ownership of otherrepo. The real
        # .otaman marker (test-agent) must win — the write is still denied.
        root = project["root"]
        proc_env = {
            "PATH": hook_path(otaman_stub_bin),
            "HOME": str(root),
            "OTAMAN_AGENT": "other-agent",
        }
        payload = json.dumps(
            {
                "tool_name": "Edit",
                "tool_input": {"file_path": str(project["base"] / "otherrepo" / "src" / "bar.py")},
            }
        )
        proc = subprocess.run(
            [BASH, str(HOOK)],
            input=payload,
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(root),
            env=proc_env,
        )
        out = proc.stdout.strip()
        parsed = json.loads(out) if out else None
        reason = assert_denied(proc.returncode, parsed)
        assert "test-agent" in reason

    def test_stale_cli_banner_output_fails_open_not_garbage_deny(
        self, project, otaman_stale_stub_bin
    ):
        # A pre-F013 `otaman` build without --resolve-only prints its full
        # human-readable whoami banner instead of erroring. The hook must
        # treat this as "identity unresolved" (allow — same as the existing
        # fail-open default for unknown identity), never misparse the
        # banner text as a garbage agent name that then fails closed and
        # denies every legitimate write in the agent's own repo.
        assert_allowed(
            *run_write(
                project, project["base"] / "myrepo" / "src" / "foo.py", path=otaman_stale_stub_bin
            )
        )


class TestTheStubRunsTheTestInterpreter:
    """A guard on the fixture, not the hook — see the note on `_STUB_SHEBANG`
    in tests/conftest.py.

    The hooks run with PATH restricted to the stub dir plus /usr/bin:/bin, so
    a `#!/usr/bin/env python3` stub resolved to the SYSTEM python instead of
    the one running the tests. Linux CI's happened to import otaman_core;
    macOS's (Xcode CLT, pre-3.11) did not, so the stub exited non-zero,
    identity came back unresolved, and every hook here took its fail-open
    path. Thirteen tests asserting a DENY quietly saw an ALLOW — and reported
    it as a JSON-formatting problem, which is what made it look cosmetic.

    That is the dangerous shape: a security control's tests going green-ish on
    the platform nobody blocks on, because the fixture could not give the
    control an identity to enforce with.
    """

    @pytest.mark.skipif(os.name == "nt", reason="Windows runs the stub through a bash wrapper")
    def test_stub_shebang_is_absolute_not_a_path_lookup(self, otaman_stub_bin):
        shebang = (otaman_stub_bin / "otaman").read_text(encoding="utf-8").splitlines()[0]
        assert shebang.startswith("#!/"), shebang
        assert "/usr/bin/env" not in shebang, (
            "the stub resolves its interpreter through PATH again — on a "
            "machine whose system python cannot import otaman_core, every "
            "deny test in this file silently becomes an allow test"
        )
        assert shebang == f"#!{sys.executable}", shebang

    def test_the_stub_actually_resolves_an_identity(self, project, otaman_stub_bin):
        """The assertion the 13 failures were really making, stated directly:
        if this fails, no deny test below can mean anything."""
        prefix = [BASH] if os.name == "nt" else []  # Windows cannot start a script directly
        proc = subprocess.run(
            [*prefix, str(otaman_stub_bin / "otaman"), "whoami", "--resolve-only"],
            capture_output=True,
            text=True,
            timeout=15,
            cwd=str(project["root"]),
            env={"PATH": hook_path(), "HOME": str(project["root"])},
        )
        assert proc.returncode == 0, f"stub could not resolve identity: {proc.stderr}"
        assert proc.stdout.strip() == AGENT, proc.stdout


class TestUnattributableWriteFailsClosed:
    """The ownership-hook member of the fail-open family, closed.

    It used to `exit 0` on EVERY unresolved identity, so an agent nobody could
    name wrote anywhere, silently. The reason it could not simply fail closed
    is that denying would brick every tenant on a lagging bundle — and a
    lagging bundle is this fleet's designed steady state, not an anomaly.

    cli's exit 3 (UNRESOLVED_BUT_CAPABLE) is the discriminator core confirmed
    (20261001T143851): a build too old to support `--resolve-only` prints a
    banner and exits 0, so it can NEVER emit 3. Seeing 3 proves the chain ran
    and found nothing.

      exit 3   -> asked, found nothing  -> DENY
      anything -> could not ask         -> ALLOW (stale CLI, no CLI)
    """

    @staticmethod
    def _capable_but_empty_stub(tmp_path):
        """A CURRENT build that resolves no identity: exits 3, prints nothing."""
        bin_dir = tmp_path / "_exit3_stub"
        bin_dir.mkdir()
        stub = bin_dir / "otaman"
        stub.write_text("#!/bin/sh\nexit 3\n", encoding="utf-8")
        stub.chmod(0o755)
        return str(bin_dir)

    def test_exit_3_denies_the_write(self, project, tmp_path):
        rc, parsed = run_write(
            project,
            project["base"] / "myrepo" / "x.py",
            path=self._capable_but_empty_stub(tmp_path),
        )
        assert rc == 0
        assert parsed is not None, "an unattributable write was allowed silently"
        assert parsed["hookSpecificOutput"]["permissionDecision"] == "deny"

    def test_the_denial_is_actionable(self, project, tmp_path):
        """A deny nobody can act on just looks like a broken hook."""
        _, parsed = run_write(
            project,
            project["base"] / "myrepo" / "x.py",
            path=self._capable_but_empty_stub(tmp_path),
        )
        reason = parsed["hookSpecificOutput"]["permissionDecisionReason"]
        assert "could not be identified" in reason
        assert ".otaman" in reason and "whoami --resolve-only" in reason

    def test_exit_3_and_stale_cli_reach_OPPOSITE_decisions(
        self, project, tmp_path, otaman_stale_stub_bin
    ):
        """The distinction itself, asserted in one place.

        Both are 'no identity'. Only one of them proves the chain ran. If a
        future change collapses them again — in either direction — this fails
        even if each case above could be satisfied another way.
        """
        denied, parsed_deny = run_write(
            project,
            project["base"] / "myrepo" / "x.py",
            path=self._capable_but_empty_stub(tmp_path),
        )
        allowed, parsed_allow = run_write(
            project, project["base"] / "myrepo" / "x.py", path=otaman_stale_stub_bin
        )
        assert parsed_deny is not None and parsed_allow is None
        assert denied == 0 and allowed == 0

    def test_a_resolvable_identity_is_untouched(self, project, otaman_stub_bin):
        """The guard must not fire on the ordinary path — one that denies
        everything gets disabled, and then it guards nothing."""
        assert_allowed(
            *run_write(project, project["base"] / "myrepo" / "x.py", path=str(otaman_stub_bin))
        )
