"""Behavioral tests for the root bin/ shims.

These execute the shims for real with a fake ``uv`` on ``PATH`` so we observe
the environment the shim hands to ``uv run`` without paying for a real
dependency resolve. The load-bearing invariant is that in plugin mode
(``CLAUDE_PLUGIN_ROOT`` set) uv's venv and cache NEVER land under the plugin
root -- that directory is wiped and rebuilt on every plugin update and may be
read-only in cache installs.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

# tests/ -> multi_agent_review/ -> src/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
SHIMS = {
    "multi-agent-review": REPO_ROOT / "bin" / "multi-agent-review",
    "review-summarize": REPO_ROOT / "bin" / "review-summarize",
}

# Fake uv: echo the uv-relevant environment and argv, then exit without work.
_FAKE_UV = """#!/usr/bin/env bash
echo "UV_PROJECT_ENVIRONMENT=${UV_PROJECT_ENVIRONMENT:-}"
echo "UV_CACHE_DIR=${UV_CACHE_DIR:-}"
echo "ARGS=$*"
exit 0
"""


def _parse(stdout: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key] = value
    return out


class ShimPluginModeTests(unittest.TestCase):
    def _run(self, shim: Path, env_overrides: dict[str, str]) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            fake_uv = fake_bin / "uv"
            fake_uv.write_text(_FAKE_UV, encoding="utf-8")
            fake_uv.chmod(0o755)
            env = {
                "PATH": f"{fake_bin}:/usr/bin:/bin",
                # Keep the dev override and self-locating branches from firing.
            }
            env.update(env_overrides)
            proc = subprocess.run(
                [str(shim), "doctor"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return _parse(proc.stdout)

    def test_plugin_data_unset_directs_state_to_xdg_home(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(
                    shim,
                    {
                        "CLAUDE_PLUGIN_ROOT": str(plugin_root),
                        "HOME": home,
                        # XDG_DATA_HOME intentionally unset -> $HOME/.local/share.
                    },
                )
                expected_data = Path(home) / ".local" / "share" / "multi-agent-review"
                self.assertEqual(
                    parsed["UV_PROJECT_ENVIRONMENT"], str(expected_data / "venv")
                )
                self.assertEqual(parsed["UV_CACHE_DIR"], str(expected_data / "uv-cache"))
                # The uv state must not live under the replace-on-update root.
                self.assertFalse(
                    parsed["UV_PROJECT_ENVIRONMENT"].startswith(str(plugin_root))
                )
                self.assertFalse(parsed["UV_CACHE_DIR"].startswith(str(plugin_root)))
                self.assertTrue(expected_data.is_dir(), "data dir must be created")

    def test_xdg_data_home_honored_when_set(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                xdg = Path(home) / "xdg-data"
                parsed = self._run(
                    shim,
                    {
                        "CLAUDE_PLUGIN_ROOT": str(plugin_root),
                        "HOME": home,
                        "XDG_DATA_HOME": str(xdg),
                    },
                )
                expected_data = xdg / "multi-agent-review"
                self.assertEqual(
                    parsed["UV_PROJECT_ENVIRONMENT"], str(expected_data / "venv")
                )
                self.assertTrue(expected_data.is_dir())

    def test_plugin_data_set_directs_state_under_it(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                data_dir = Path(home) / "plugin-data"
                parsed = self._run(
                    shim,
                    {
                        "CLAUDE_PLUGIN_ROOT": str(plugin_root),
                        "CLAUDE_PLUGIN_DATA": str(data_dir),
                        "HOME": home,
                    },
                )
                self.assertEqual(
                    parsed["UV_PROJECT_ENVIRONMENT"], str(data_dir / "venv")
                )
                self.assertEqual(parsed["UV_CACHE_DIR"], str(data_dir / "uv-cache"))
                self.assertFalse(
                    parsed["UV_PROJECT_ENVIRONMENT"].startswith(str(plugin_root))
                )
                self.assertTrue(data_dir.is_dir())

    def test_project_dir_is_plugin_root(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(
                    shim,
                    {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home},
                )
                self.assertIn(f"--project {plugin_root}", parsed["ARGS"])

    def test_plugin_mode_pins_uv_run_frozen(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(
                    shim,
                    {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home},
                )
                # --frozen must come before --project so uv never relocks the
                # replace-on-update plugin root.
                self.assertIn("--frozen", parsed["ARGS"].split())


class ShimDevModeTests(unittest.TestCase):
    """Development modes stay flexibly relockable: no --frozen is injected."""

    def _run(self, shim: Path, env_overrides: dict[str, str]) -> dict[str, str]:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            fake_uv = fake_bin / "uv"
            fake_uv.write_text(_FAKE_UV, encoding="utf-8")
            fake_uv.chmod(0o755)
            env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
            env.update(env_overrides)
            proc = subprocess.run(
                [str(shim), "doctor"],
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return _parse(proc.stdout)

    def test_dev_home_mode_does_not_freeze(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                project = Path(home) / "checkout"
                project.mkdir()
                parsed = self._run(
                    shim,
                    {"MULTI_AGENT_REVIEW_HOME": str(project), "HOME": home},
                )
                self.assertNotIn("--frozen", parsed["ARGS"].split())
                self.assertIn(f"--project {project}", parsed["ARGS"])


if __name__ == "__main__":
    unittest.main()
