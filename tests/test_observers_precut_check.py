"""The pre-cut tenant check: a gate, not a grep.

Built to deploy-agent's ask (20261210T221614) — they declined to re-derive the
check as a regex and asked for the predicate, on the grounds that a grep for
"pr inside a triggers list" stops matching the day a second kind is deprecated.

THE HAZARD. Three correct changes on 2026-12-10 together stranded any tenant
whose platform.yaml still lists `pr`: scan stopped writing it (plugin #141),
it left TRIGGER_KINDS (core c6ca6f9), and the hook began refusing unrecognised
kinds rather than ignoring them (plugin #139). A refused declaration is refused
as a WHOLE, so the blast radius is the tenant's entire observers block.
"""

from __future__ import annotations

import pathlib
import subprocess
import sys

import pytest

REPO = pathlib.Path(__file__).resolve().parent.parent
SCRIPT = REPO / "scripts" / "observers_precut_check.py"

OK_BLOCK = """\
project: acme
observers:
  - role: cto-reviewer
    triggers: [spec-change, architecture-change]
  - role: security
    triggers: [dependency-update]
"""

STALE_PR = """\
project: acme
observers:
  - role: cto-reviewer
    triggers: [pr, spec-change]
  - role: security
    triggers: [dependency-update]
  - role: compliance-officer
    triggers: [code-change]
"""

NO_OBSERVERS = "project: acme\nrepos: []\n"


def write(tmp_path, name: str, body: str) -> pathlib.Path:
    p = tmp_path / name
    p.write_text(body, encoding="utf-8")
    return p


def run(*paths) -> subprocess.CompletedProcess:
    env_path = [str(REPO / "src"), str(REPO.parent / "otaman-core" / "src")]
    import os

    env = {**os.environ, "PYTHONPATH": os.pathsep.join(env_path)}
    return subprocess.run(
        [sys.executable, str(SCRIPT), *[str(p) for p in paths]],
        capture_output=True,
        text=True,
        timeout=60,
        env=env,
    )


class TestItNamesTheTenantsThatWouldBreak:
    def test_a_stale_pr_declaration_is_REFUSED(self, tmp_path):
        out = run(write(tmp_path, "pmeets.yaml", STALE_PR))
        assert out.returncode == 1, out.stdout + out.stderr
        assert "REFUSED" in out.stdout
        assert "pmeets.yaml" in out.stdout

    def test_it_names_the_offending_ENTRY_not_just_the_file(self, tmp_path):
        """An operator with a 30-observer block needs the index, not a verdict."""
        out = run(write(tmp_path, "pmeets.yaml", STALE_PR))
        assert "observers[0]" in out.stdout
        assert "'pr'" in out.stdout or '"pr"' in out.stdout

    def test_it_says_the_WHOLE_block_is_lost(self, tmp_path):
        """The blast radius is the surprising part — two of the three observers
        in the fixture are blameless and still go quiet."""
        out = run(write(tmp_path, "pmeets.yaml", STALE_PR))
        assert "WHOLE observers block" in out.stderr

    def test_a_clean_block_passes(self, tmp_path):
        out = run(write(tmp_path, "good.yaml", OK_BLOCK))
        assert out.returncode == 0, out.stdout + out.stderr
        assert "ok" in out.stdout
        assert "2 observer(s)" in out.stdout

    def test_no_observers_block_is_not_a_failure(self, tmp_path):
        """Most tenants declare none. A gate that fires on them is a gate
        nobody leaves on."""
        out = run(write(tmp_path, "bare.yaml", NO_OBSERVERS))
        assert out.returncode == 0
        assert "no observers block" in out.stdout

    def test_one_bad_tenant_among_several_still_exits_nonzero(self, tmp_path):
        out = run(
            write(tmp_path, "a.yaml", OK_BLOCK),
            write(tmp_path, "b.yaml", STALE_PR),
            write(tmp_path, "c.yaml", NO_OBSERVERS),
        )
        assert out.returncode == 1
        assert "checked 3 file(s): 1 would be refused" in out.stdout


class TestItIsAGateNotAGrep:
    """deploy-agent's actual requirement: it must catch a block broken for any
    reason, not only for `pr`."""

    @pytest.mark.parametrize(
        "block,why",
        [
            ("observers:\n  - role: x\n    trigers: [code-change]\n", "misspelled key"),
            ("observers:\n  - role: cto\n    triggers: []\n", "explicitly empty"),
            ("observers:\n  - role: CTO-Reviewer\n", "uppercase role"),
            ("observers:\n  - 42\n", "not a name or a mapping"),
            ("observers:\n  - role: cto\n    triggers: [invented-kind]\n", "unknown kind"),
        ],
    )
    def test_it_refuses_a_block_broken_for_a_reason_other_than_pr(self, tmp_path, block, why):
        out = run(write(tmp_path, "t.yaml", f"project: acme\n{block}"))
        assert out.returncode == 1, f"{why!r} was not caught: {out.stdout}"

    def test_it_asserts_against_cores_vocabulary_not_a_local_copy(self):
        """Seam 4.1 on this side: a local kind list would pass every test above
        and still be the defect."""
        src = SCRIPT.read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        assert "from otaman_core.observers import" in src
        for kind in ("spec-change", "architecture-change", "dependency-update"):
            assert kind not in code, f"{kind!r} is spelled in the checker"

    def test_the_only_hardcoded_kind_name_is_in_PROSE(self):
        """`pr` appears in the docstring because it is the incident this was
        built for. It must not appear in a comparison."""
        src = SCRIPT.read_text(encoding="utf-8")
        code = "\n".join(
            ln
            for ln in src.splitlines()
            if not ln.lstrip().startswith("#") and not ln.lstrip().startswith('"')
        )
        assert '"pr"' not in code and "'pr'" not in code


class TestItFailsCLOSEDBecauseItIsAGate:
    def test_a_missing_file_is_UNDETERMINED_not_clean(self, tmp_path):
        """The failure that matters for a pre-cut check: a typo'd path must not
        render as a tenant that passed."""
        out = run(tmp_path / "nope.yaml")
        assert out.returncode == 2, out.stdout + out.stderr
        assert "INCOMPLETE, not clean" in out.stderr

    def test_an_unparseable_file_is_UNDETERMINED(self, tmp_path):
        out = run(write(tmp_path, "broken.yaml", "observers: [unclosed\n"))
        assert out.returncode == 2
        assert "UNREADABLE" in out.stdout

    def test_a_partial_run_outranks_a_refusal(self, tmp_path):
        """One readable-and-refused plus one unreadable is INCOMPLETE, not
        'one refusal found'. Reporting the refusal count would imply the rest
        were checked."""
        out = run(
            write(tmp_path, "bad.yaml", STALE_PR),
            tmp_path / "missing.yaml",
        )
        assert out.returncode == 2
        assert "INCOMPLETE" in out.stderr

    def test_no_arguments_is_UNDETERMINED_with_usage(self):
        out = run()
        assert out.returncode == 2
        assert "usage:" in out.stderr

    def test_an_unimportable_core_says_so_loudly(self, tmp_path):
        """`I could not check` must never render as `nothing to report` — this
        script exists because of a hazard that was invisible until someone
        looked.

        Driven with the SYSTEM interpreter, not by unsetting PYTHONPATH. The
        workspace venv has otaman-core editable-installed, so no environment
        manipulation can hide it from `sys.executable` — this repo already
        recorded that trap once (fc3caaf: "the otaman_core unimportable ->
        exit 2 path cannot be driven here"). It can be driven; it just needs an
        interpreter that genuinely lacks the module.
        """
        import os

        system_py = "/usr/bin/python3"
        if not os.path.exists(system_py):
            pytest.skip("no system interpreter to exercise the missing-core path")
        probe = subprocess.run(
            [system_py, "-c", "import otaman_core"], capture_output=True, text=True
        )
        if probe.returncode == 0:
            pytest.skip("the system interpreter CAN import otaman_core")
        out = subprocess.run(
            [system_py, str(SCRIPT), str(write(tmp_path, "t.yaml", OK_BLOCK))],
            capture_output=True,
            text=True,
            timeout=60,
            env={k: v for k, v in os.environ.items() if k != "PYTHONPATH"},
        )
        assert out.returncode == 2, out.stdout + out.stderr
        assert "CANNOT CHECK" in out.stderr
        assert "do NOT read this as a clean result" in out.stderr


class TestTheUnemittableWarningIsEmptyByConstructionToday:
    def test_a_clean_block_reports_all_kinds_emittable(self, tmp_path):
        """`pr` was the last unemittable kind and it is gone, so this branch
        should be silent now. If it ever speaks, a NEW deprecation is
        mid-flight and someone should know."""
        out = run(write(tmp_path, "good.yaml", OK_BLOCK))
        assert "all kinds emittable" in out.stdout
        assert "can never fire" not in out.stdout

    def test_the_warning_wording_exists_for_the_next_deprecation(self):
        from otaman_core.observers import PENDING_REMOVAL

        assert PENDING_REMOVAL == (), (
            "something is pending removal again — re-read this checker's "
            "unemittable branch, it is no longer dead code"
        )
        assert "can never fire" in SCRIPT.read_text(encoding="utf-8")
