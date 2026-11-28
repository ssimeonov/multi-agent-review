"""Behavioral tests for the root bin/ shims.

These execute the shims for real with a fake ``uv`` on ``PATH`` so we observe
what the shim asks of uv without paying for a real dependency resolve. Two
invariants are load-bearing for an installed plugin, however the shim was
reached:

- uv's venv and cache NEVER land under the plugin root, which is replaced on
  every plugin update and may be read-only.
- Once built, the CLI runs without uv, because uv writes on every run and a
  sandboxed session can write neither its lock nor its cache.
"""

from __future__ import annotations

import shutil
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

# Fake uv. `sync` reports what it was asked and installs a fake CLI for every
# entrypoint; `run` reports what it was asked. FAKE_UV_FAIL makes any use of uv
# an error, which proves a run did not need it.
_FAKE_UV = """#!/usr/bin/env bash
if [ -n "${FAKE_UV_FAIL:-}" ]; then
  echo "fake uv: refused" >&2
  exit 1
fi
echo "UV_PROJECT_ENVIRONMENT=${UV_PROJECT_ENVIRONMENT:-}"
echo "UV_CACHE_DIR=${UV_CACHE_DIR:-}"
if [ "$1" = "sync" ]; then
  echo "SYNC_ARGS=$*"
  mkdir -p "$UV_PROJECT_ENVIRONMENT/bin"
  for entrypoint in multi-agent-review review-summarize; do
    cat > "$UV_PROJECT_ENVIRONMENT/bin/$entrypoint" <<'CLI'
#!/usr/bin/env bash
echo "CLI_ARGC=$#"
echo "CLI_ARGS=$*"
exit "${FAKE_CLI_EXIT:-0}"
CLI
    chmod +x "$UV_PROJECT_ENVIRONMENT/bin/$entrypoint"
  done
  exit 0
fi
echo "RUN_ARGS=$*"
exit 0
"""


def _parse(stdout: str) -> dict[str, str]:
    out: dict[str, str] = {}
    for line in stdout.splitlines():
        if "=" in line:
            key, _, value = line.partition("=")
            out[key] = value
    return out


class ShimTestCase(unittest.TestCase):
    def setUp(self) -> None:
        tools = tempfile.TemporaryDirectory()
        self.addCleanup(tools.cleanup)
        self.fake_bin = Path(tools.name) / "bin"
        self.fake_bin.mkdir()
        fake_uv = self.fake_bin / "uv"
        fake_uv.write_text(_FAKE_UV, encoding="utf-8")
        fake_uv.chmod(0o755)

    def _exec(
        self, shim: Path, env_overrides: dict[str, str], *args: str
    ) -> subprocess.CompletedProcess[str]:
        env = {"PATH": f"{self.fake_bin}:/usr/bin:/bin"}
        env.update(env_overrides)
        return subprocess.run(
            [str(shim), *(args or ("doctor",))],
            env=env,
            capture_output=True,
            text=True,
            check=False,
        )

    def _run(self, shim: Path, env_overrides: dict[str, str], *args: str) -> dict[str, str]:
        proc = self._exec(shim, env_overrides, *args)
        self.assertEqual(proc.returncode, 0, proc.stderr)
        return _parse(proc.stdout)


class ShimPluginModeTests(ShimTestCase):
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
                self.assertIn(f"--project {plugin_root}", parsed["SYNC_ARGS"])

    def test_plugin_mode_builds_frozen(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(
                    shim,
                    {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home},
                )
                # uv must never relock the replace-on-update plugin root.
                self.assertIn("--frozen", parsed["SYNC_ARGS"].split())

    def test_a_built_environment_runs_without_uv(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                env = {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home}
                self.assertEqual(self._run(shim, env)["CLI_ARGS"], "doctor")
                parsed = self._run(shim, {**env, "FAKE_UV_FAIL": "1"})
                self.assertEqual(parsed["CLI_ARGS"], "doctor")
                self.assertNotIn("SYNC_ARGS", parsed)

    def test_a_new_plugin_root_rebuilds_once(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                old_root = Path(home) / "0.1.0"
                new_root = Path(home) / "0.2.0"
                old_root.mkdir()
                new_root.mkdir()
                self._run(shim, {"CLAUDE_PLUGIN_ROOT": str(old_root), "HOME": home})
                updated = {"CLAUDE_PLUGIN_ROOT": str(new_root), "HOME": home}
                self.assertIn(f"--project {new_root}", self._run(shim, updated)["SYNC_ARGS"])
                self.assertNotIn("SYNC_ARGS", self._run(shim, updated))

    def test_a_failed_build_says_what_to_do_and_is_retried(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                env = {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home}
                proc = self._exec(shim, {**env, "FAKE_UV_FAIL": "1"})
                self.assertEqual(proc.returncode, 1)
                self.assertIn("sandbox", proc.stderr)
                self.assertIn("SYNC_ARGS", self._run(shim, env))

    def test_an_interrupted_build_is_not_mistaken_for_a_finished_one(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                venv_bin = Path(home) / ".local" / "share" / "multi-agent-review" / "venv" / "bin"
                venv_bin.mkdir(parents=True)
                leftover = venv_bin / name
                leftover.write_text("#!/usr/bin/env bash\nexit 99\n", encoding="utf-8")
                leftover.chmod(0o755)
                parsed = self._run(shim, {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home})
                self.assertIn("SYNC_ARGS", parsed)

    def test_an_unusable_data_dir_says_what_to_do(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                not_a_dir = Path(home) / "file"
                not_a_dir.write_text("", encoding="utf-8")
                proc = self._exec(
                    shim,
                    {
                        "CLAUDE_PLUGIN_ROOT": str(plugin_root),
                        "HOME": home,
                        "XDG_DATA_HOME": str(not_a_dir),
                    },
                )
                self.assertEqual(proc.returncode, 1)
                self.assertIn("sandbox", proc.stderr)

    def test_a_set_but_missing_plugin_root_fails_loudly(self) -> None:
        # Real uv refuses a missing project; FAKE_UV_FAIL stands in for that.
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                proc = self._exec(
                    shim,
                    {
                        "CLAUDE_PLUGIN_ROOT": str(Path(home) / "missing"),
                        "HOME": home,
                        "FAKE_UV_FAIL": "1",
                    },
                )
                self.assertEqual(proc.returncode, 1)
                self.assertEqual(proc.stdout, "")

    def test_exit_code_and_argv_reach_the_caller_unchanged(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                env = {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home}
                self._run(shim, env)
                proc = self._exec(shim, {**env, "FAKE_CLI_EXIT": "7"}, "one two", "three")
                self.assertEqual(proc.returncode, 7)
                self.assertEqual(_parse(proc.stdout)["CLI_ARGC"], "2")


class ShimSelfLocationTests(ShimTestCase):
    """With nothing set, the shim's own tree decides: a skill's shell commands
    do not receive CLAUDE_PLUGIN_ROOT, so an installed plugin arrives here."""

    def _install_copy(self, parent: str, shim: Path) -> tuple[Path, Path]:
        root = (Path(parent) / "tree").resolve()
        (root / "bin").mkdir(parents=True)
        copy = root / "bin" / shim.name
        shutil.copy2(shim, copy)
        return root, copy

    def test_a_tree_without_git_is_an_installed_plugin(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                root, copy = self._install_copy(home, shim)
                parsed = self._run(copy, {"HOME": home})
                self.assertIn(f"--project {root}", parsed["SYNC_ARGS"])
                self.assertIn("--frozen", parsed["SYNC_ARGS"].split())
                self.assertFalse(parsed["UV_PROJECT_ENVIRONMENT"].startswith(str(root)))
                self.assertFalse(parsed["UV_CACHE_DIR"].startswith(str(root)))
                self.assertEqual(parsed["CLI_ARGS"], "doctor")

    def test_an_installed_plugin_runs_without_uv_once_built(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                _, copy = self._install_copy(home, shim)
                self._run(copy, {"HOME": home})
                parsed = self._run(copy, {"HOME": home, "FAKE_UV_FAIL": "1"})
                self.assertEqual(parsed["CLI_ARGS"], "doctor")

    def test_a_link_to_an_installed_shim_finds_the_plugin(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                root, copy = self._install_copy(home, shim)
                link = Path(home) / name
                link.symlink_to(copy)
                self.assertIn(f"--project {root}", self._run(link, {"HOME": home})["SYNC_ARGS"])

    def test_a_clone_runs_from_source(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                root, copy = self._install_copy(home, shim)
                (root / ".git").mkdir()
                parsed = self._run(copy, {"HOME": home})
                self.assertIn(f"--project {root}", parsed["RUN_ARGS"])
                self.assertNotIn("--frozen", parsed["RUN_ARGS"].split())
                self.assertEqual(parsed["UV_PROJECT_ENVIRONMENT"], "")

    def test_a_linked_worktree_runs_from_source(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                root, copy = self._install_copy(home, shim)
                (root / ".git").write_text("gitdir: elsewhere\n", encoding="utf-8")
                self.assertIn(f"--project {root}", self._run(copy, {"HOME": home})["RUN_ARGS"])

    def test_plugin_root_outranks_a_clone(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                root, copy = self._install_copy(home, shim)
                (root / ".git").mkdir()
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(copy, {"CLAUDE_PLUGIN_ROOT": str(plugin_root), "HOME": home})
                self.assertIn(f"--project {plugin_root}", parsed["SYNC_ARGS"])


class ShimDevModeTests(ShimTestCase):
    """Development modes stay flexibly relockable: no --frozen is injected."""

    def test_dev_home_mode_does_not_freeze(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                project = Path(home) / "checkout"
                project.mkdir()
                parsed = self._run(
                    shim,
                    {"MULTI_AGENT_REVIEW_HOME": str(project), "HOME": home},
                )
                self.assertNotIn("--frozen", parsed["RUN_ARGS"].split())
                self.assertIn(f"--project {project}", parsed["RUN_ARGS"])

    def test_dev_home_outranks_an_installed_plugin(self) -> None:
        for name, shim in SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as home:
                project = Path(home) / "checkout"
                project.mkdir()
                plugin_root = Path(home) / "plugin-root"
                plugin_root.mkdir()
                parsed = self._run(
                    shim,
                    {
                        "MULTI_AGENT_REVIEW_HOME": str(project),
                        "CLAUDE_PLUGIN_ROOT": str(plugin_root),
                        "HOME": home,
                    },
                )
                self.assertIn(f"--project {project}", parsed["RUN_ARGS"])


if __name__ == "__main__":
    unittest.main()
