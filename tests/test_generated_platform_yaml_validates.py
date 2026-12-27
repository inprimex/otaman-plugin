"""Whatever the scan generator writes must pass the validator `otaman validate`
actually runs — the strict one.

`tests/test_discover.py::test_draft_validates` already validated the draft, and
a sabotage pass showed it could not fail: adding an undeclared root key to the
generator left all 42 tests in that file green.

The reason is that it called `validate_builtin`, whose own docstring says
"Basic structural validation without jsonschema dependency". It checks required
keys and types and is structurally unable to see an extra key.
`validate_platform.main()` tries jsonschema FIRST, and the schema root is
`additionalProperties: false`:

    bogus key, strict  -> (root): Additional properties are not allowed
                          ('harness_credentials_sabotage' was unexpected)
    bogus key, builtin -> no errors

So the generator was checked against a weaker contract than the command a user
runs, and an undeclared key would ship as a platform.yaml that `otaman validate`
refuses. That is not hypothetical for this generator: my own queue note on the
observers `pr` trigger records that removing core's enum value before fixing the
generator "would make the next `otaman scan` emit a platform.yaml that `otaman
validate` refuses".

core-agent hit the same class in otaman-core #189 four hours earlier --
`harness_credentials` shipped a constant, a parser and a published shape with no
property in the schema, so `otaman init` refused every program declaring one.
Their tests covered the parser, not the artifact the parser must agree with;
mine covered the generator against the lax validator. Both suites were adjacent
to the defect and both stayed green under sabotage.
"""

from __future__ import annotations

import importlib
from pathlib import Path

import pytest
import yaml

discover = importlib.import_module("otaman_plugin.discover_repos")
vp = importlib.import_module("otaman_core.validate_platform")


def strict_errors(config: dict) -> list[str]:
    """The validator `otaman validate` prefers, not the fallback."""
    if vp.jsonschema is None:
        pytest.skip("jsonschema not installed; the strict path is what this pins")
    return vp.validate_with_jsonschema(config, vp.load_yaml(vp.SCHEMA_PATH))


def _repo(tmp_path: Path, name: str) -> Path:
    d = tmp_path / name
    (d / "src").mkdir(parents=True)
    (d / "pyproject.toml").write_text("[project]\nname='x'\n", encoding="utf-8")
    return d


def test_the_strict_validator_is_actually_stricter_here():
    """Positive control for the whole file.

    If `validate_builtin` ever starts rejecting undeclared root keys, these
    tests stop proving anything about which validator they call, and this one
    fails to say so.
    """
    base = {
        "project": "demo",
        "version": "1.0",
        "repos": [{"name": "a-repo", "path": "../a-repo", "owner": "some-agent"}],
    }
    bogus = dict(base, totally_undeclared_block={"x": 1})
    assert strict_errors(bogus), "strict validator accepted an undeclared root key"
    assert vp.validate_builtin(bogus) == [], (
        "validate_builtin now rejects undeclared root keys — if so, update this "
        "file: the distinction it is built on has gone away."
    )


class TestDraftPath:
    def test_generated_draft_passes_the_strict_validator(self, tmp_path):
        _repo(tmp_path, "svc-api")
        report = discover.scan_directory(tmp_path)
        draft = discover.generate_draft_yaml(tmp_path, report)
        config = yaml.safe_load(draft.read_text(encoding="utf-8"))
        assert strict_errors(config) == []

    def test_every_root_key_the_draft_emits_is_declared(self, tmp_path):
        """Names the offending key, where the schema error names only the first.

        A generator that grows a block is the expected way this breaks, so the
        failure should say which block rather than 'additional properties'.
        """
        _repo(tmp_path, "svc-api")
        report = discover.scan_directory(tmp_path)
        draft = discover.generate_draft_yaml(tmp_path, report)
        config = yaml.safe_load(draft.read_text(encoding="utf-8"))
        declared = set(vp.load_yaml(vp.SCHEMA_PATH)["properties"])
        undeclared = sorted(set(config) - declared)
        assert not undeclared, (
            f"scan generator emits root key(s) {undeclared} that "
            f"platform-schema.yaml does not declare; the schema root is "
            f"additionalProperties: false, so `otaman validate` refuses this file"
        )


class TestUpdatePath:
    """`update_existing_config` had NO validation of its output at all — the
    draft at least had the lax check."""

    def _existing(self, tmp_path: Path) -> dict:
        return {
            "project": "demo",
            "version": "1.0",
            "repos": [
                {
                    "name": "svc-api",
                    "path": "./svc-api",
                    "owner": "my-custom-agent",
                    "tech": ["python"],
                }
            ],
        }

    def test_updated_config_passes_the_strict_validator(self, tmp_path):
        _repo(tmp_path, "svc-api")
        _repo(tmp_path, "svc-new")
        cfg_path = tmp_path / "platform.yaml"
        cfg_path.write_text(yaml.safe_dump(self._existing(tmp_path)), encoding="utf-8")
        report = discover.scan_directory(tmp_path)
        out_path, _ = discover.update_existing_config(tmp_path, report)
        # NOT cfg_path: update writes platform.yaml.updated and leaves the input
        # alone. Reading the input made both of these tests vacuous — the
        # sabotage pass is what caught it.
        assert out_path.name == "platform.yaml.updated"
        config = yaml.safe_load(out_path.read_text(encoding="utf-8"))
        assert strict_errors(config) == []

    def test_every_root_key_the_update_emits_is_declared(self, tmp_path):
        _repo(tmp_path, "svc-api")
        cfg_path = tmp_path / "platform.yaml"
        cfg_path.write_text(yaml.safe_dump(self._existing(tmp_path)), encoding="utf-8")
        report = discover.scan_directory(tmp_path)
        out_path, _ = discover.update_existing_config(tmp_path, report)
        # NOT cfg_path: update writes platform.yaml.updated and leaves the input
        # alone. Reading the input made both of these tests vacuous — the
        # sabotage pass is what caught it.
        assert out_path.name == "platform.yaml.updated"
        config = yaml.safe_load(out_path.read_text(encoding="utf-8"))
        declared = set(vp.load_yaml(vp.SCHEMA_PATH)["properties"])
        undeclared = sorted(set(config) - declared)
        assert not undeclared, f"update path emits undeclared root key(s) {undeclared}"
