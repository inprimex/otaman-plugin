"""The MCP writer's `id` is the stem of the file it lands in.

THE DEFECT, measured by cli-agent across this program's 7220 active messages
(20261227T054009):

    distinct frontmatter ids              6497
    ids held by >1 file                    529
      identical body (CC copies)           425
      DIFFERENT bodies                     104   <- genuine collisions

`bus_server` wrote `id: {ts}-{agent[:8]}` — second-resolution AND truncated to
eight characters of the sender — so two messages from one agent in one second
shared an id. (CORRECTED 2026-12-27: this said `otaman ack` keys on the id so
acking one could resolve another — false; the sidecar is keyed on the FILE's
stem. The real cost is id-based lookup and audit.)

cli fixed their own writer in B2 (`bus_messaging.py:462`) and this was the last
one still emitting the old form, while its own docstring claims the two paths
produce byte-identical files.

WHY EACH CC COPY CARRIES ITS OWN STEM, not the primary's: verified empirically
against cli's sends before choosing — every copy's id equals its own filename.
The 425 copies sharing an id are the old form's artifact, not a convention, and
they are precisely what makes `ack` unable to tell two recipients' copies apart.
"""

from __future__ import annotations

import pytest
import yaml

from otaman_plugin.servers.bus_server import _STEM_PLACEHOLDER, otaman_send


@pytest.fixture
def workspace(tmp_path, monkeypatch):
    monkeypatch.setenv("HOME", str(tmp_path))
    otaman = tmp_path / "my-otaman"
    (otaman / ".agents" / "bus" / "active").mkdir(parents=True)
    (otaman / "platform.yaml").write_text(
        yaml.dump({"project": "t", "version": "1.0"}), encoding="utf-8"
    )
    repo = tmp_path / "repo-plugin"
    repo.mkdir()
    (repo / ".otaman").write_text(
        "otaman_root: ../my-otaman\nagent: plugin-agent\n", encoding="utf-8"
    )
    return {"otaman": otaman, "repo": repo}


def written(workspace):
    return sorted((workspace["otaman"] / ".agents" / "bus" / "active").glob("*.md"))


def frontmatter(path):
    text = path.read_text(encoding="utf-8")
    return yaml.safe_load(text.split("---")[1])


class TestIdEqualsStem:
    def test_the_primary_id_is_its_own_stem(self, workspace):
        otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject="a subject", body="body")
        (f,) = written(workspace)
        assert frontmatter(f)["id"] == f.stem

    def test_every_cc_copy_carries_ITS_OWN_stem(self, workspace):
        otaman_send.fn(
            cwd=str(workspace["repo"]),
            to="human",
            subject="a subject",
            body="body",
            cc=["core-agent", "cli-agent"],
        )
        files = written(workspace)
        assert len(files) == 3, [f.name for f in files]
        for f in files:
            assert frontmatter(f)["id"] == f.stem, f"{f.name} carries another file's id"

    def test_the_ids_are_DISTINCT_across_copies(self, workspace):
        """The collision this fixes: one id across several files means any
        id-based LOOKUP cannot tell them apart. (Not `ack` — that keys on the
        file's stem; corrected 2026-12-27.)"""
        otaman_send.fn(
            cwd=str(workspace["repo"]),
            to="human",
            subject="a subject",
            body="body",
            cc=["core-agent", "cli-agent"],
        )
        ids = [frontmatter(f)["id"] for f in written(workspace)]
        assert len(set(ids)) == len(ids) == 3

    def test_no_placeholder_survives_into_a_written_file(self, workspace):
        """A substitution that silently fails to fire would leave the sentinel
        on the bus, which is worse than the truncated id it replaced."""
        otaman_send.fn(
            cwd=str(workspace["repo"]),
            to="human",
            subject="a subject",
            body="body",
            cc=["core-agent"],
        )
        for f in written(workspace):
            assert _STEM_PLACEHOLDER not in f.read_text(encoding="utf-8")

    def test_the_old_truncated_form_is_gone_from_the_source(self):
        """`{agent[:8]}` is the whole defect; pin that it cannot come back by
        copy-paste."""
        import pathlib

        from otaman_plugin.servers import bus_server

        src = pathlib.Path(bus_server.__file__).read_text(encoding="utf-8")
        code = "\n".join(ln for ln in src.splitlines() if not ln.lstrip().startswith("#"))
        assert "{ts}-{agent[:8]}" not in code


class TestTwoMessagesInOneSecondDoNotCollide:
    def test_same_sender_same_second_different_subjects(self, workspace):
        """The exact shape cli measured: two spec-agent pings about different
        repos, one second apart, both filed as `20260831T200344-spec-age`."""
        for subject in (
            "report for otaman-deploy outstanding",
            "report for otaman-plugin outstanding",
        ):
            otaman_send.fn(cwd=str(workspace["repo"]), to="human", subject=subject, body="body")
        files = written(workspace)
        assert len(files) == 2
        ids = [frontmatter(f)["id"] for f in files]
        assert len(set(ids)) == 2, f"collision: {ids}"
