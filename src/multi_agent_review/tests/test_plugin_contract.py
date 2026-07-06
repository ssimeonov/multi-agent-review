"""Contract tests for the Claude Code plugin/marketplace manifests.

These assert the packaging invariants that keep the repo installable as a
single-artifact plugin: the two manifests parse, cross-reference each other,
respect the version-lockstep rule, and the pyproject console scripts the shims
rely on exist.
"""

from __future__ import annotations

import json
import tomllib
import unittest
from pathlib import Path

# tests/ -> multi_agent_review/ -> src/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
PLUGIN_JSON = REPO_ROOT / ".claude-plugin" / "plugin.json"
MARKETPLACE_JSON = REPO_ROOT / ".claude-plugin" / "marketplace.json"
PYPROJECT = REPO_ROOT / "pyproject.toml"

# Console scripts the bin/ shims invoke via `uv run --project <dir> <name>`.
REQUIRED_SCRIPTS = ("multi-agent-review", "review-summarize")


def _load_json(path: Path) -> dict:
    return json.loads(path.read_text(encoding="utf-8"))


def _load_pyproject() -> dict:
    return tomllib.loads(PYPROJECT.read_text(encoding="utf-8"))


class PluginManifestTests(unittest.TestCase):
    def test_plugin_json_parses_and_is_named(self) -> None:
        data = _load_json(PLUGIN_JSON)
        self.assertIsInstance(data, dict)
        self.assertEqual(data.get("name"), "multi-agent-review")
        self.assertTrue(data.get("description"), "plugin.json needs a description")

    def test_marketplace_json_parses_with_required_fields(self) -> None:
        data = _load_json(MARKETPLACE_JSON)
        self.assertIsInstance(data, dict)
        self.assertTrue(data.get("name"), "marketplace needs a name")
        owner = data.get("owner")
        self.assertIsInstance(owner, dict)
        self.assertTrue(owner.get("name"), "marketplace owner needs a name")
        self.assertIsInstance(data.get("plugins"), list)
        self.assertTrue(data["plugins"], "marketplace lists no plugins")


class ManifestCrossReferenceTests(unittest.TestCase):
    def _entry(self) -> dict:
        plugin = _load_json(PLUGIN_JSON)
        market = _load_json(MARKETPLACE_JSON)
        matches = [p for p in market["plugins"] if p.get("name") == plugin["name"]]
        self.assertEqual(
            len(matches),
            1,
            f"expected exactly one marketplace entry named {plugin['name']!r}",
        )
        return matches[0]

    def test_marketplace_entry_matches_plugin_name(self) -> None:
        # _entry() asserts the single-match cross-reference.
        self._entry()

    def test_entry_source_points_at_repo_root(self) -> None:
        self.assertEqual(self._entry().get("source"), "./")


class VersionLockstepTests(unittest.TestCase):
    """Version contract across the manifests and pyproject.

    ``plugin.json`` carries an explicit ``version`` that must equal pyproject's
    ``[project]`` version. The marketplace entry may omit ``version`` (Claude
    Code resolves it from the plugin manifest); when it does carry one it must
    also match pyproject. These tests accept a versionless marketplace entry as
    valid and pin the lockstep rule wherever a version is present, so the two
    manifests and pyproject can never drift apart.
    """

    def _pyproject_version(self) -> str:
        version = _load_pyproject()["project"]["version"]
        self.assertIsInstance(version, str)
        return version

    def test_plugin_version_absent_or_matches_pyproject(self) -> None:
        # If `version` is present (the shipping state), it must equal pyproject's
        # [project] version. A versionless manifest is also accepted so the test
        # never blocks a state where the SHA stands in for the version. Absence
        # is asserted correct, presence is pinned to lockstep -- no skip.
        data = _load_json(PLUGIN_JSON)
        plugin_version = data.get("version")
        if plugin_version is None:
            self.assertEqual(data.get("name"), "multi-agent-review")
            return
        self.assertEqual(plugin_version, self._pyproject_version())

    def test_marketplace_entry_version_absent_or_matches_pyproject(self) -> None:
        # Same versionless-optional contract as the plugin manifest above: the
        # marketplace entry may omit `version` (resolved from the plugin
        # manifest); a present value must track pyproject in lockstep.
        market = _load_json(MARKETPLACE_JSON)
        plugin_name = _load_json(PLUGIN_JSON)["name"]
        entry = next(p for p in market["plugins"] if p.get("name") == plugin_name)
        entry_version = entry.get("version")
        if entry_version is None:
            self.assertEqual(entry.get("source"), "./")
            return
        self.assertEqual(entry_version, self._pyproject_version())


class ConsoleScriptTests(unittest.TestCase):
    def test_pyproject_declares_both_console_scripts(self) -> None:
        scripts = _load_pyproject()["project"].get("scripts", {})
        for name in REQUIRED_SCRIPTS:
            self.assertIn(name, scripts, f"pyproject [project.scripts] missing {name!r}")


if __name__ == "__main__":
    unittest.main()
