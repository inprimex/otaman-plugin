"""DoctorWarning carries the evidence behind a runtime-freshness finding.

Placed here rather than appended to an unrelated suite: these assert the
Finding -> DoctorWarning mapping in `doctor_checks.check_runtime_freshness`,
which is where a reader looking for that contract will come.
"""

from __future__ import annotations


class TestDoctorWarningCarriesEvidence:
    """The carrier `Finding.evidence` needed and did not have.

    `check_runtime_freshness` mapped Finding -> DoctorWarning with
    severity/code/message/hint and dropped `f.evidence` on the floor, while
    `DoctorWarning` had no field for it (cli-agent measured 0 mentions in both
    worktree and main, 20261227T022738). So plugin #163 could set evidence on
    the Finding perfectly and cli received nothing — implemented-but-unwired,
    one layer below where I had been checking for it.

    cli #393 reads it with `getattr(w, "evidence", None)`, which tolerates a
    bundle whose plugin predates this field. The field is trailing and
    defaulted for the same reason.
    """

    def _stub(self, monkeypatch, findings):
        import otaman_plugin.runtime_freshness as rf_mod

        monkeypatch.setattr(rf_mod, "assess", lambda root: findings)

    def test_evidence_reaches_the_warning(self, monkeypatch, tmp_path):
        import otaman_plugin.runtime_freshness as rf_mod
        from otaman_plugin.doctor_checks import check_runtime_freshness

        ev = {"silent_seconds": 9000, "stale_input": "/t/hooks.json"}
        self._stub(
            monkeypatch,
            [rf_mod.Finding("a (pid 1)", "halted", "not-checked", "why", "fix", ev)],
        )
        (w,) = check_runtime_freshness(tmp_path)
        assert w.evidence == ev, "the carrier exists but did not carry"

    def test_a_finding_without_evidence_is_still_fine(self, monkeypatch, tmp_path):
        import otaman_plugin.runtime_freshness as rf_mod
        from otaman_plugin.doctor_checks import check_runtime_freshness

        self._stub(monkeypatch, [rf_mod.Finding("a (pid 1)", "halted", "halted", "why", "fix")])
        (w,) = check_runtime_freshness(tmp_path)
        assert w.evidence is None

    def test_quiet_is_DECLARED_info_not_defaulted_to_warn(self, monkeypatch, tmp_path):
        """QUIET is advisory by construction — a loop to kill, not a pane to
        visit, and nothing blocks on it. It was absent from `severity_for` and
        fell to the `.get` default of "warn", overstating it against its own
        design."""
        import otaman_plugin.runtime_freshness as rf_mod
        from otaman_plugin.doctor_checks import check_runtime_freshness

        self._stub(monkeypatch, [rf_mod.Finding("a (pid 1)", "quiet", "quiet", "why", "fix")])
        (w,) = check_runtime_freshness(tmp_path)
        assert w.severity == "info"

    def test_every_verdict_the_module_emits_has_a_DECLARED_severity(self):
        """Guards the default rather than relying on it: a verdict added to
        runtime_freshness without a severity here silently rents "warn"."""
        import inspect

        from otaman_plugin import doctor_checks as dc
        from otaman_plugin.runtime_freshness import Verdict

        src = inspect.getsource(dc.check_runtime_freshness)
        for verdict in Verdict.__args__:
            if verdict == "fresh":
                continue  # skipped before the lookup
            assert f'"{verdict}"' in src, f"{verdict!r} has no declared severity"
