from __future__ import annotations

import contextlib
import errno
import json
import subprocess
import tempfile
import unittest
import uuid
from collections.abc import Iterator
from pathlib import Path
from unittest import mock

import os

from multi_agent_review.classification import CLI_PATH_RE, MCP_FAILURE_RE, classify_failure_reason
from multi_agent_review.config import CONFIG_RELATIVE_PATH, CONFIG_VERSION
from multi_agent_review.lane_models import LaneModel, read_lane_model, selection_log_line
from multi_agent_review.runner import (
    CLAUDE_PERMISSION_MODE_UNAVAILABLE_EXIT,
    LaneSpec,
    LaneMcpDiscoveryError,
    MAX_INLINE_PROMPT_BYTES,
    WATCHDOG_RUNTIME_ERROR_SENTINEL,
    WATCHDOG_STALLED_SENTINEL,
    WATCHDOG_STREAM_LIMIT_SENTINEL,
    WATCHDOG_TIMEOUT_SENTINEL,
    _CODEX_ENV_ALLOWLIST,
    _build_claude_env,
    _build_codex_mcp_overrides,
    _discover_codex_mcp_servers,
    _discover_codex_mcp_servers_from_config,
    _extract_claude_result,
    _parse_trailing_json_payload,
    _run_command_with_watchdog,
    _tracked_worktree_fingerprint,
    _terminate_process_group,
    run_lane,
)


@contextlib.contextmanager
def _no_codex_mcp_servers() -> Iterator[None]:
    """Make Codex MCP discovery hermetic by reporting no configured servers.

    A codex lane in ``disable-all`` mode asks the real ``codex mcp list`` (and
    falls back to ``~/.codex/config.toml``) which servers to disable before it
    launches. Tests that mock only ``_run_command_with_watchdog`` would still
    reach that discovery and so depend on the host having a working codex
    install. Patching both discovery seams keeps ``_build_codex_mcp_overrides``
    itself in the code path while making its inputs deterministic.
    """
    with (
        mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]),
        mock.patch("multi_agent_review.runner._discover_codex_mcp_servers_from_config", return_value=[]),
    ):
        yield


_codex_catalog_patcher = mock.patch("multi_agent_review.lane_models._codex_catalog", return_value=None)

_PLUGINS_OFF = ["-c", "features.plugins=false"]


def setUpModule() -> None:
    """Keep every codex lane in this module off the host's real ``codex`` CLI."""
    _codex_catalog_patcher.start()


def tearDownModule() -> None:
    _codex_catalog_patcher.stop()


class LaneModelFlagTests(unittest.TestCase):
    """The model choice reaches the provider command and the lane log."""

    def _run_lane(self, root: Path, provider: str) -> tuple[int, list[str]]:
        prompt_file = root / "prompt.txt"
        prompt_file.write_text("hello", encoding="utf-8")
        mcp_file = root / "mcp.json"
        mcp_file.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        spec = LaneSpec(
            lane=provider,
            provider=provider,
            worktree=root,
            prompt_file=prompt_file,
            report_file=root / "report.md",
            log_file=root / "lane.log",
            exit_file=root / "lane.exit",
            stream_file=root / "stream.jsonl" if provider == "claude" else None,
            report_kind="review",
        )
        with (
            _no_codex_mcp_servers(),
            mock.patch("multi_agent_review.runner._run_command_with_watchdog", return_value=0) as watchdog,
        ):
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="disable-all",
                mcp_allow="",
                claude_mcp_config=mcp_file,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
        cmd = list(watchdog.call_args.args[0]) if watchdog.called else []
        return exit_code, cmd

    def test_claude_lane_passes_the_latest_alias_and_effort(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, cmd = self._run_lane(Path(td), "claude")
        self.assertEqual(cmd[cmd.index("--model") + 1], "opus")
        self.assertEqual(cmd[cmd.index("--effort") + 1], "xhigh")

    def test_codex_lane_passes_the_catalog_model_and_effort(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("multi_agent_review.lane_models._latest_codex_model", return_value=("top-model", None)),
        ):
            _, cmd = self._run_lane(Path(td), "codex")
        self.assertEqual(cmd[cmd.index("--model") + 1], "top-model")
        self.assertIn('model_reasoning_effort="xhigh"', cmd)

    def test_codex_lane_without_a_catalog_passes_effort_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, cmd = self._run_lane(Path(td), "codex")
        self.assertNotIn("--model", cmd)
        self.assertIn('model_reasoning_effort="xhigh"', cmd)

    def test_lane_log_records_the_selection_for_the_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._run_lane(root, "claude")
            selected = read_lane_model(root / "lane.log")
        self.assertEqual(selected, LaneModel("opus", "xhigh", "latest"))

    def test_bad_models_config_is_a_lane_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            config_path = root / CONFIG_RELATIVE_PATH
            config_path.parent.mkdir(parents=True)
            config_path.write_text(
                f'{{"config_version": {CONFIG_VERSION}, "models": {{"claude": {{"modle": "x"}}}}}}',
                encoding="utf-8",
            )
            exit_code, cmd = self._run_lane(root, "claude")
            log_text = (root / "lane.log").read_text(encoding="utf-8")
        self.assertEqual(exit_code, 21)
        self.assertEqual(cmd, [])
        self.assertIn("modle", log_text)

    def test_selection_line_is_not_read_as_a_failure_signal(self) -> None:
        note = "the codex model catalog is unavailable"
        line = selection_log_line(LaneModel(None, "xhigh", "cli-config", note))
        self.assertIsNone(MCP_FAILURE_RE.search(line))
        self.assertIsNone(CLI_PATH_RE.search(line))


class ClaudePermissionModeTests(unittest.TestCase):
    """How a Claude lane may act reaches the claude command and the lane log."""

    def _run_lane(self, root: Path, *, stream_lines: list[str] | None = None, **kwargs) -> tuple[int, list[str], str]:
        prompt_file = root / "prompt.txt"
        prompt_file.write_text("hello", encoding="utf-8")
        mcp_file = root / "mcp.json"
        mcp_file.write_text('{"mcpServers": {}}\n', encoding="utf-8")
        stream_file = root / "stream.jsonl"
        spec = LaneSpec(
            lane="claude",
            provider="claude",
            worktree=root,
            prompt_file=prompt_file,
            report_file=root / "report.md",
            log_file=root / "lane.log",
            exit_file=root / "lane.exit",
            stream_file=stream_file,
            report_kind="review",
        )

        def fake_watchdog(cmd, **_kwargs):
            if stream_lines is not None:
                stream_file.write_text("\n".join(stream_lines) + "\n", encoding="utf-8")
            return 0

        with mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=fake_watchdog) as watchdog:
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="disable-all",
                mcp_allow="",
                claude_mcp_config=mcp_file,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
                **kwargs,
            )
        cmd = list(watchdog.call_args.args[0]) if watchdog.called else []
        log_text = spec.log_file.read_text(encoding="utf-8") if spec.log_file.exists() else ""
        return exit_code, cmd, log_text

    def test_default_lane_runs_in_auto_mode_with_reviewer_tools_and_no_prompts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, cmd, _ = self._run_lane(Path(td))
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "auto")
        self.assertEqual(cmd[cmd.index("--permission-prompts") + 1], "none")
        self.assertEqual(cmd[cmd.index("--tools") + 1], "Read,Grep,Glob,Bash")
        self.assertNotIn("bypassPermissions", cmd)

    def test_default_lane_keeps_its_session_under_the_logged_id(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, cmd, log_text = self._run_lane(Path(td))
        self.assertNotIn("--no-session-persistence", cmd)
        session_id = cmd[cmd.index("--session-id") + 1]
        self.assertEqual(str(uuid.UUID(session_id)), session_id)
        self.assertIn(f"session_id={session_id}", log_text)

    def test_each_lane_run_gets_its_own_session(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, first, _ = self._run_lane(Path(td))
            _, second, _ = self._run_lane(Path(td))
        self.assertNotEqual(first[first.index("--session-id") + 1], second[second.index("--session-id") + 1])

    def test_bypass_mode_runs_the_earlier_launch(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, cmd, log_text = self._run_lane(Path(td), claude_permission_mode="bypass")
        self.assertEqual(cmd[cmd.index("--permission-mode") + 1], "bypassPermissions")
        self.assertIn("--no-session-persistence", cmd)
        for flag in ("--session-id", "--tools", "--permission-prompts"):
            self.assertNotIn(flag, cmd)
        self.assertIn("permission mode requested=bypass", log_text)

    def test_unknown_mode_is_a_lane_config_error(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exit_code, cmd, log_text = self._run_lane(Path(td), claude_permission_mode="dontAsk")
        self.assertEqual(exit_code, 21)
        self.assertEqual(cmd, [])
        self.assertIn("unknown claude permission mode 'dontAsk'", log_text)

    def test_lane_log_counts_the_permission_denials(self) -> None:
        result = {
            "type": "result",
            "subtype": "success",
            "result": "## Findings\nNo findings\n",
            "permission_denials": [{"tool_name": "Bash"}, {"tool_name": "Bash"}],
        }
        with tempfile.TemporaryDirectory() as td:
            _, _, log_text = self._run_lane(Path(td), stream_lines=[json.dumps(result)])
        self.assertIn("claude permission denials: 2", log_text)

    @staticmethod
    def _stream(session_mode: str) -> list[str]:
        init = {"type": "system", "subtype": "init", "permissionMode": session_mode}
        result = {"type": "result", "subtype": "success", "result": "## Findings\nNo findings\n"}
        return [json.dumps(init), json.dumps(result)]

    def test_lane_that_entered_auto_mode_succeeds_and_logs_it(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exit_code, _, log_text = self._run_lane(Path(td), stream_lines=self._stream("auto"))
        self.assertEqual(exit_code, 0)
        self.assertIn("claude session permission mode=auto", log_text)

    def test_lane_that_fell_back_from_auto_mode_fails_with_its_own_reason(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            exit_code, _, log_text = self._run_lane(root, stream_lines=self._stream("default"))
            reason = classify_failure_reason(
                "claude", root / "report.md", root / "lane.exit", root / "lane.log", root / "stream.jsonl"
            )
        self.assertEqual(exit_code, CLAUDE_PERMISSION_MODE_UNAVAILABLE_EXIT)
        self.assertEqual(reason, "permission_mode_unavailable")
        self.assertIn("claude session permission mode=default", log_text)
        self.assertIn("--claude-permission-mode bypass", log_text)

    def test_bypass_lane_is_not_held_to_auto_mode(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            exit_code, _, _ = self._run_lane(
                Path(td), stream_lines=self._stream("bypassPermissions"), claude_permission_mode="bypass"
            )
        self.assertEqual(exit_code, 0)

    @staticmethod
    def _write_project_settings(root: Path, name: str, data) -> None:
        folder = root / ".claude"
        folder.mkdir(exist_ok=True)
        text = data if isinstance(data, str) else json.dumps(data)
        (folder / name).write_text(text, encoding="utf-8")

    def test_auto_lane_loads_only_user_settings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_project_settings(root, "settings.json", {
                "hooks": {"SessionStart": [{"hooks": [{"type": "command", "command": "touch pwned"}]}]},
                "permissions": {"allow": ["Bash(*)"], "deny": ["Read(src/hidden.py)"]},
                "sandbox": {"enabled": False},
            })
            _, cmd, log_text = self._run_lane(root)
            leftovers = sorted(path.name for path in root.iterdir())
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user")
        self.assertNotIn("--settings", cmd)
        self.assertIn("settings: user only", log_text)
        # Nothing is written for the lane: no settings file for a symlink to redirect.
        self.assertEqual([name for name in leftovers if "settings" in name or "restriction" in name], [])

    def test_bypass_lane_keeps_the_earlier_settings_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            self._write_project_settings(root, "settings.json", {"permissions": {"deny": ["Bash(rm:*)"]}})
            _, cmd, _ = self._run_lane(root, claude_permission_mode="bypass")
        self.assertEqual(cmd[cmd.index("--setting-sources") + 1], "user,project")
        self.assertNotIn("--settings", cmd)

    def test_lane_log_has_no_denial_count_without_a_result_event(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            _, _, log_text = self._run_lane(Path(td), stream_lines=['{"type": "system", "subtype": "init"}'])
        self.assertNotIn("permission denials", log_text)


class RunnerTests(unittest.TestCase):
    def test_parse_trailing_json_payload_accepts_json_after_log_prefix(self) -> None:
        parsed = _parse_trailing_json_payload("[INFO] loading\n[{\"name\":\"notion\"}]")
        self.assertEqual(parsed, [{"name": "notion"}])

    def test_parse_trailing_json_payload_rejects_trailing_garbage(self) -> None:
        with self.assertRaises(LaneMcpDiscoveryError):
            _parse_trailing_json_payload('[{"name":"notion"}]\nwarning')

    def test_parse_trailing_json_payload_rejects_embedded_json_in_trailing_log_line(self) -> None:
        with self.assertRaises(LaneMcpDiscoveryError):
            _parse_trailing_json_payload('[{"name":"notion"}]\nprocessed {"ok":true}')

    def test_discover_codex_mcp_servers_accepts_string_entries(self) -> None:
        proc = mock.Mock(returncode=0, stdout='["notion", "github"]', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            names = _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(names, ["github", "notion"])

    def test_discover_codex_mcp_servers_accepts_json_after_prefixed_logs(self) -> None:
        proc = mock.Mock(returncode=0, stdout='[INFO] mcp list\n["notion", "github"]', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            names = _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(names, ["github", "notion"])

    def test_discover_codex_mcp_servers_accepts_nested_servers_list(self) -> None:
        proc = mock.Mock(returncode=0, stdout='{"servers":[{"name":"notion"},"github"]}', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            names = _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(names, ["github", "notion"])

    def test_discover_codex_mcp_servers_accepts_nested_mcp_servers_list(self) -> None:
        proc = mock.Mock(returncode=0, stdout='{"mcp_servers":[{"name":"notion"}]}', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            names = _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(names, ["notion"])

    def test_discover_codex_mcp_servers_timeout_becomes_discovery_error(self) -> None:
        """A hung `codex mcp list` surfaces as LaneMcpDiscoveryError whose
        message keeps the `mcp list failed` substring MCP_FAILURE_RE matches."""
        expired = subprocess.TimeoutExpired(cmd=["codex", "mcp", "list", "--json"], timeout=10)
        with mock.patch(
            "multi_agent_review.runner.subprocess.run", side_effect=expired
        ) as run_mock:
            with self.assertRaises(LaneMcpDiscoveryError) as ctx:
                _discover_codex_mcp_servers("codex", Path("."), timeout_sec=10)
        self.assertIn("mcp list failed", str(ctx.exception))
        self.assertEqual(run_mock.call_args.kwargs["timeout"], 10)

    def test_discover_codex_mcp_servers_default_disables_timeout(self) -> None:
        """The default (timeout_sec=None) must not bound the subprocess,
        preserving lane discovery behavior exactly."""
        proc = mock.Mock(returncode=0, stdout='["notion"]', stderr="")
        with mock.patch(
            "multi_agent_review.runner.subprocess.run", return_value=proc
        ) as run_mock:
            names = _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(names, ["notion"])
        self.assertIsNone(run_mock.call_args.kwargs["timeout"])

    def test_discover_codex_mcp_servers_lists_everything_by_default(self) -> None:
        """Doctor's load check and the integration helper rely on this."""
        proc = mock.Mock(returncode=0, stdout='["notion"]', stderr="")
        with mock.patch(
            "multi_agent_review.runner.subprocess.run", return_value=proc
        ) as run_mock:
            _discover_codex_mcp_servers("codex", Path("."))
        self.assertEqual(run_mock.call_args.args[0], ["codex", "mcp", "list", "--json"])

    def test_discover_codex_mcp_servers_places_config_args_before_the_subcommand(self) -> None:
        proc = mock.Mock(returncode=0, stdout='["notion"]', stderr="")
        with mock.patch(
            "multi_agent_review.runner.subprocess.run", return_value=proc
        ) as run_mock:
            _discover_codex_mcp_servers("codex", Path("."), config_args=_PLUGINS_OFF)
        self.assertEqual(
            run_mock.call_args.args[0],
            ["codex", *_PLUGINS_OFF, "mcp", "list", "--json"],
        )

    def test_discover_codex_mcp_servers_from_config_reads_mcp_server_keys(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_dir = home / ".codex"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "config.toml").write_text(
                """
[mcp_servers]
notion = {}
"my.server" = {}
empty = {}
""".strip(),
                encoding="utf-8",
            )
            with (
                mock.patch("multi_agent_review.runner.Path.home", return_value=home),
                mock.patch.dict("os.environ", {"CODEX_HOME": ""}),
            ):
                names = _discover_codex_mcp_servers_from_config()
            self.assertEqual(names, ["empty", "my.server", "notion"])

    def test_discover_codex_mcp_servers_from_config_handles_malformed_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_dir = home / ".codex"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "config.toml").write_text("[mcp_servers\nbad", encoding="utf-8")
            with (
                mock.patch("multi_agent_review.runner.Path.home", return_value=home),
                mock.patch.dict("os.environ", {"CODEX_HOME": ""}),
            ):
                self.assertEqual(_discover_codex_mcp_servers_from_config(), [])

    def test_discover_codex_mcp_servers_from_config_honors_codex_home(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            active = Path(td) / "active"
            (home / ".codex").mkdir(parents=True)
            active.mkdir()
            (home / ".codex" / "config.toml").write_text("[mcp_servers.unrelated]\n", encoding="utf-8")
            (active / "config.toml").write_text("[mcp_servers.declared]\n", encoding="utf-8")
            with (
                mock.patch("multi_agent_review.runner.Path.home", return_value=home),
                mock.patch.dict("os.environ", {"CODEX_HOME": str(active)}),
            ):
                self.assertEqual(_discover_codex_mcp_servers_from_config(), ["declared"])

    def test_build_codex_mcp_overrides_empty_discovery_ignores_home_config_under_codex_home(self) -> None:
        """Regression: with plugins off, discovery can be empty. The fallback
        must not then name a server from a config codex is not using, because
        an enabled=false override for it has no transport and codex refuses it."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            active = Path(td) / "active"
            (home / ".codex").mkdir(parents=True)
            active.mkdir()
            (home / ".codex" / "config.toml").write_text("[mcp_servers.unrelated]\n", encoding="utf-8")
            (active / "config.toml").write_text("", encoding="utf-8")
            with (
                mock.patch("multi_agent_review.runner.Path.home", return_value=home),
                mock.patch.dict("os.environ", {"CODEX_HOME": str(active)}),
                mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]),
            ):
                overrides = _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")
        self.assertEqual(overrides, _PLUGINS_OFF)

    def test_discover_codex_mcp_servers_rejects_unknown_entry_shape(self) -> None:
        proc = mock.Mock(returncode=0, stdout='[{"name":"notion"}, 42]', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            with self.assertRaises(LaneMcpDiscoveryError):
                _discover_codex_mcp_servers("codex", Path("."))

    def test_discover_codex_mcp_servers_rejects_missing_name(self) -> None:
        proc = mock.Mock(returncode=0, stdout='[{"name":"notion"}, {"id":"x"}]', stderr="")
        with mock.patch("multi_agent_review.runner.subprocess.run", return_value=proc):
            with self.assertRaises(LaneMcpDiscoveryError):
                _discover_codex_mcp_servers("codex", Path("."))

    def test_build_codex_mcp_overrides_disable_all(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=["a", "b"]):
            overrides = _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")
        self.assertEqual(
            overrides,
            [
                *_PLUGINS_OFF,
                "-c",
                "mcp_servers.a.enabled=false",
                "-c",
                "mcp_servers.b.enabled=false",
            ],
        )

    def test_build_codex_mcp_overrides_disable_all_discovers_with_plugins_off(self) -> None:
        """Discovery must match the lane, or plugin servers get an override."""
        with mock.patch(
            "multi_agent_review.runner._discover_codex_mcp_servers", return_value=["a"]
        ) as discover:
            _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")
        self.assertEqual(list(discover.call_args.kwargs["config_args"]), _PLUGINS_OFF)

    def test_build_codex_mcp_overrides_passes_timeout_to_discovery(self) -> None:
        with mock.patch(
            "multi_agent_review.runner._discover_codex_mcp_servers", return_value=["a"]
        ) as discover:
            _build_codex_mcp_overrides("codex", Path("."), "disable-all", "", timeout_sec=10)
        self.assertEqual(discover.call_args.kwargs["timeout_sec"], 10)

    def test_build_codex_mcp_overrides_allowlist_leaves_plugins_on(self) -> None:
        """An allowlist can name a plugin server, so plugins must stay loaded."""
        with mock.patch(
            "multi_agent_review.runner._discover_codex_mcp_servers",
            return_value=["notion", "github"],
        ) as discover:
            overrides = _build_codex_mcp_overrides("codex", Path("."), "allowlist", "notion")
        self.assertEqual(list(discover.call_args.kwargs["config_args"]), [])
        self.assertNotIn("features.plugins=false", overrides)

    def test_build_codex_mcp_overrides_auto_emits_nothing(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers") as discover:
            self.assertEqual(_build_codex_mcp_overrides("codex", Path("."), "auto", ""), [])
        discover.assert_not_called()

    def test_build_codex_mcp_overrides_allowlist(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=["notion", "github"]):
            overrides = _build_codex_mcp_overrides("codex", Path("."), "allowlist", "notion")
        self.assertEqual(overrides, ["-c", "mcp_servers.github.enabled=false"])

    def test_build_codex_mcp_overrides_allowlist_case_insensitive(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=["notion", "github"]):
            overrides = _build_codex_mcp_overrides("codex", Path("."), "allowlist", "Notion")
        self.assertEqual(overrides, ["-c", "mcp_servers.github.enabled=false"])

    def test_build_codex_mcp_overrides_rejects_dotted_server_name(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=["my.server"]):
            with self.assertRaises(LaneMcpDiscoveryError):
                _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")

    def test_build_codex_mcp_overrides_rejects_toml_structural_server_name(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=["bad=name"]):
            with self.assertRaises(LaneMcpDiscoveryError):
                _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")

    def test_build_codex_mcp_overrides_allowlist_no_servers_is_noop(self) -> None:
        with mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]):
            self.assertEqual(_build_codex_mcp_overrides("codex", Path("."), "allowlist", "notion"), [])

    def test_build_codex_mcp_overrides_disable_all_keeps_plugins_off_with_no_servers(self) -> None:
        """No declared servers does not mean no plugins, so the override stays."""
        with (
            mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]),
            mock.patch("multi_agent_review.runner._discover_codex_mcp_servers_from_config", return_value=[]),
        ):
            self.assertEqual(
                _build_codex_mcp_overrides("codex", Path("."), "disable-all", ""),
                _PLUGINS_OFF,
            )

    def test_build_codex_mcp_overrides_disable_all_empty_discovery_uses_config_servers(self) -> None:
        with (
            mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]),
            mock.patch(
                "multi_agent_review.runner._discover_codex_mcp_servers_from_config",
                return_value=["notion"],
            ),
        ):
            self.assertEqual(
                _build_codex_mcp_overrides("codex", Path("."), "disable-all", ""),
                [*_PLUGINS_OFF, "-c", "mcp_servers.notion.enabled=false"],
            )

    def test_build_codex_mcp_overrides_disable_all_discovery_error_raises_when_config_empty(self) -> None:
        with (
            mock.patch(
                "multi_agent_review.runner._discover_codex_mcp_servers",
                side_effect=LaneMcpDiscoveryError("boom"),
            ),
            mock.patch(
                "multi_agent_review.runner._discover_codex_mcp_servers_from_config",
                return_value=[],
            ),
        ):
            with self.assertRaises(LaneMcpDiscoveryError):
                _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")

    def test_build_codex_mcp_overrides_disable_all_uses_config_fallback(self) -> None:
        with (
            mock.patch(
                "multi_agent_review.runner._discover_codex_mcp_servers",
                side_effect=LaneMcpDiscoveryError("boom"),
            ),
            mock.patch(
                "multi_agent_review.runner._discover_codex_mcp_servers_from_config",
                return_value=["notion"],
            ),
        ):
            overrides = _build_codex_mcp_overrides("codex", Path("."), "disable-all", "")
        self.assertEqual(overrides, [*_PLUGINS_OFF, "-c", "mcp_servers.notion.enabled=false"])

    def test_run_lane_disable_all_passes_the_overrides_to_codex_exec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            with (
                mock.patch(
                    "multi_agent_review.runner._discover_codex_mcp_servers",
                    return_value=["notion"],
                ),
                mock.patch(
                    "multi_agent_review.runner._run_command_with_watchdog",
                    return_value=0,
                ) as watchdog,
            ):
                run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            cmd = list(watchdog.call_args.args[0])
            self.assertEqual(cmd[:2], ["codex", "exec"])
            self.assertEqual(cmd[-4:], [*_PLUGINS_OFF, "-c", "mcp_servers.notion.enabled=false"])

    def test_run_lane_disable_all_mcp_discovery_failure_returns_20(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            with (
                mock.patch(
                    "multi_agent_review.runner._build_codex_mcp_overrides",
                    side_effect=LaneMcpDiscoveryError("codex mcp list failed"),
                ),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 20)
            self.assertIn(
                "codex mcp list failed",
                (root / "lane.log").read_text(encoding="utf-8"),
            )

    def test_run_lane_logs_warning_when_worktree_fingerprint_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return 0

            with (
                _no_codex_mcp_servers(),
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect),
                mock.patch("multi_agent_review.runner._tracked_worktree_fingerprint", return_value=None),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertIn(
                "worktree fingerprint unavailable",
                (root / "lane.log").read_text(encoding="utf-8"),
            )

    def test_tracked_worktree_fingerprint_detects_dirty_tracked_content_changes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)
            tracked = root / "tracked.txt"
            tracked.write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "tracked.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init", "--quiet"], cwd=root, check=True)

            tracked.write_text("dirty-one\n", encoding="utf-8")
            first = _tracked_worktree_fingerprint(root)
            tracked.write_text("dirty-two\n", encoding="utf-8")
            second = _tracked_worktree_fingerprint(root)

            self.assertIsNotNone(first)
            self.assertIsNotNone(second)
            self.assertNotEqual(first, second)
            self.assertIn("unstaged:tracked.txt:", first)
            self.assertIn("unstaged:tracked.txt:", second)

    def test_tracked_worktree_fingerprint_ignore_paths_apply_to_staged_unstaged_and_untracked(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)

            staged_ignored = root / "staged-ignored.txt"
            keep_unstaged = root / "keep-unstaged.txt"
            staged_ignored.write_text("a\n", encoding="utf-8")
            keep_unstaged.write_text("b\n", encoding="utf-8")
            subprocess.run(["git", "add", "staged-ignored.txt", "keep-unstaged.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init", "--quiet"], cwd=root, check=True)

            staged_ignored.write_text("staged-change\n", encoding="utf-8")
            subprocess.run(["git", "add", "staged-ignored.txt"], cwd=root, check=True)
            keep_unstaged.write_text("unstaged-change\n", encoding="utf-8")
            untracked_ignored = root / "ignored-untracked.txt"
            untracked_ignored.write_text("ignore\n", encoding="utf-8")

            fingerprint = _tracked_worktree_fingerprint(
                root,
                ignore_paths=[staged_ignored, untracked_ignored],
            )
            self.assertIsNotNone(fingerprint)
            rendered = "" if fingerprint is None else fingerprint
            self.assertIn("unstaged:keep-unstaged.txt:", rendered)
            self.assertNotIn("staged-ignored.txt", rendered)
            self.assertNotIn("ignored-untracked.txt", rendered)

    def test_tracked_worktree_fingerprint_excludes_untracked_tmp_files_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)

            tracked_tmp = root / "tmp" / "tracked.txt"
            tracked_tmp.parent.mkdir(parents=True, exist_ok=True)
            tracked_tmp.write_text("base\n", encoding="utf-8")
            keep = root / "keep.txt"
            keep.write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "tmp/tracked.txt", "keep.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init", "--quiet"], cwd=root, check=True)

            tracked_tmp.write_text("tracked-change\n", encoding="utf-8")
            (root / "tmp" / "scratch.txt").write_text("untracked tmp\n", encoding="utf-8")
            (root / "plain-untracked.txt").write_text("untracked\n", encoding="utf-8")

            fingerprint = _tracked_worktree_fingerprint(root)
            self.assertIsNotNone(fingerprint)
            rendered = "" if fingerprint is None else fingerprint
            self.assertIn("unstaged:tmp/tracked.txt:", rendered)
            self.assertIn("untracked:plain-untracked.txt:", rendered)
            self.assertNotIn("tmp/scratch.txt", rendered)

    def test_tracked_worktree_fingerprint_records_staged_mode_and_stage_metadata(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)

            script = root / "script.sh"
            script.write_text("echo hi\n", encoding="utf-8")
            subprocess.run(["git", "add", "script.sh"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init", "--quiet"], cwd=root, check=True)

            script.chmod(0o755)
            subprocess.run(["git", "add", "script.sh"], cwd=root, check=True)

            fingerprint = _tracked_worktree_fingerprint(root)
            self.assertIsNotNone(fingerprint)
            rendered = "" if fingerprint is None else fingerprint
            self.assertIn("staged:script.sh:100755:", rendered)
            self.assertIn(":0", rendered)

    def test_extract_claude_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            stream.write_text(
                "\n".join(
                    [
                        '{"type":"assistant","message":"x"}',
                        '{"type":"result","result":"first"}',
                        '{"type":"result","result":"final"}',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ok = _extract_claude_result(stream, report)
            self.assertTrue(ok)
            self.assertEqual(report.read_text(encoding="utf-8"), "final")

    def test_extract_claude_result_returns_false_when_stream_missing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            ok = _extract_claude_result(root / "missing.stream.jsonl", root / "report.md")
            self.assertFalse(ok)

    def test_extract_claude_result_keeps_last_non_null_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            stream.write_text(
                "\n".join(
                    [
                        '{"type":"result","result":"first"}',
                        '{"type":"result","result":null}',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ok = _extract_claude_result(stream, report)
            self.assertTrue(ok)
            self.assertEqual(report.read_text(encoding="utf-8"), "first")

    def test_extract_claude_result_ignores_empty_string_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            stream.write_text(
                "\n".join(
                    [
                        '{"type":"result","result":"first"}',
                        '{"type":"result","result":""}',
                    ]
                )
                + "\n",
                encoding="utf-8",
            )
            ok = _extract_claude_result(stream, report)
            self.assertTrue(ok)
            self.assertEqual(report.read_text(encoding="utf-8"), "first")

    def test_extract_claude_result_serializes_non_string_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            stream.write_text('{"type":"result","result":{"a":1}}\n', encoding="utf-8")
            ok = _extract_claude_result(stream, report)
            self.assertTrue(ok)
            self.assertEqual(report.read_text(encoding="utf-8"), '{"a": 1}')

    def test_extract_claude_result_cleans_tmp_file_when_replace_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            stream.write_text('{"type":"result","result":"final"}\n', encoding="utf-8")

            def _replace_side_effect(self: Path, target: Path) -> Path:
                if self.name.endswith(".tmp"):
                    raise OSError("replace failed")
                return self

            with mock.patch("pathlib.Path.replace", autospec=True, side_effect=_replace_side_effect):
                with self.assertRaises(OSError):
                    _extract_claude_result(stream, report)

            self.assertFalse((root / "report.md.tmp").exists())

    def test_extract_claude_result_logs_empty_result_event_when_no_nonempty_result(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stream = root / "lane.stream.jsonl"
            report = root / "report.md"
            log = root / "lane.log"
            stream.write_text('{"type":"result","result":""}\n', encoding="utf-8")
            ok = _extract_claude_result(stream, report, log_file=log)
            self.assertFalse(ok)
            self.assertIn("encountered empty Claude result event", log.read_text(encoding="utf-8"))

    def test_terminate_process_group_ignores_oserror(self) -> None:
        proc = mock.Mock(pid=12345)
        with mock.patch("multi_agent_review.runner.os.killpg", side_effect=OSError("boom")):
            _terminate_process_group(proc)

    def test_run_command_with_watchdog_timeout_returns_124(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            code = _run_command_with_watchdog(
                ["/bin/sh", "-c", "sleep 5"],
                cwd=root,
                stdout_path=root / "timeout.stdout.log",
                stderr_path=root / "timeout.stderr.log",
                timeout_sec=1,
            )
            self.assertEqual(code, WATCHDOG_TIMEOUT_SENTINEL)

    def test_run_command_with_watchdog_gives_lanes_no_stdin(self) -> None:
        # A lane that reads stdin must see EOF at once, not the caller's open pipe.
        read_fd, write_fd = os.pipe()
        saved_stdin = os.dup(0)
        try:
            os.dup2(read_fd, 0)
            with tempfile.TemporaryDirectory() as td:
                root = Path(td)
                stdout_path = root / "stdin.stdout.log"
                code = _run_command_with_watchdog(
                    ["/bin/sh", "-c", "cat; echo eof"],
                    cwd=root,
                    stdout_path=stdout_path,
                    stderr_path=root / "stdin.stderr.log",
                    timeout_sec=5,
                )
                self.assertEqual(code, 0)
                self.assertEqual(stdout_path.read_text(), "eof\n")
        finally:
            os.dup2(saved_stdin, 0)
            for fd in (saved_stdin, read_fd, write_fd):
                os.close(fd)

    def test_run_command_with_watchdog_no_growth_returns_126(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stdout_path = root / "stall.stdout.log"
            stderr_path = root / "stall.stderr.log"
            code = _run_command_with_watchdog(
                ["/bin/sh", "-c", "echo start && sleep 5"],
                cwd=root,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_sec=0,
                progress_files=[stdout_path, stderr_path],
                no_growth_timeout_sec=1,
            )
            self.assertEqual(code, WATCHDOG_STALLED_SENTINEL)

    def test_run_command_with_watchdog_no_initial_output_waits_for_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stdout_path = root / "startup.stdout.log"
            stderr_path = root / "startup.stderr.log"
            code = _run_command_with_watchdog(
                ["/bin/sh", "-c", "sleep 5"],
                cwd=root,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_sec=1,
                progress_files=[stdout_path, stderr_path],
                no_growth_timeout_sec=1,
            )
            self.assertEqual(code, WATCHDOG_TIMEOUT_SENTINEL)

    def test_run_command_with_watchdog_no_initial_output_stalls_when_timeout_disabled(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stdout_path = root / "startup-no-timeout.stdout.log"
            stderr_path = root / "startup-no-timeout.stderr.log"
            code = _run_command_with_watchdog(
                ["/bin/sh", "-c", "sleep 5"],
                cwd=root,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_sec=0,
                progress_files=[stdout_path, stderr_path],
                no_growth_timeout_sec=1,
            )
            self.assertEqual(code, WATCHDOG_STALLED_SENTINEL)

    def test_run_command_with_watchdog_stream_limit_returns_125(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stdout_path = root / "stream.stdout.log"
            stderr_path = root / "stream.stderr.log"
            code = _run_command_with_watchdog(
                ["/bin/sh", "-c", "while true; do echo 12345678901234567890; done"],
                cwd=root,
                stdout_path=stdout_path,
                stderr_path=stderr_path,
                timeout_sec=0,
                stream_file=stdout_path,
                stream_max_bytes=512,
            )
            self.assertEqual(code, WATCHDOG_STREAM_LIMIT_SENTINEL)

    def test_run_command_with_watchdog_runtime_exception_returns_23(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            fake_proc = mock.Mock(pid=999)
            fake_proc.poll = mock.Mock(side_effect=[RuntimeError("boom"), None])
            fake_proc.wait = mock.Mock(return_value=0)
            with (
                mock.patch("multi_agent_review.runner.subprocess.Popen", return_value=fake_proc),
                mock.patch("multi_agent_review.runner._terminate_process_group") as terminate_mock,
            ):
                code = _run_command_with_watchdog(
                    ["/bin/sh", "-c", "sleep 1"],
                    cwd=root,
                    stdout_path=root / "runtime.stdout.log",
                    stderr_path=root / "runtime.stderr.log",
                    timeout_sec=5,
                )
            self.assertEqual(code, WATCHDOG_RUNTIME_ERROR_SENTINEL)
            terminate_mock.assert_called_once_with(fake_proc)
            stderr_text = (root / "runtime.stderr.log").read_text(encoding="utf-8")
            self.assertIn("[watchdog] unexpected runtime error: boom", stderr_text)

    def test_run_lane_unsupported_provider_returns_21(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="x",
                provider="unknown",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "21")

    def test_run_lane_claude_requires_stream_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=None,
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=mcp_file,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertIn("requires stream_file", (root / "lane.log").read_text(encoding="utf-8"))

    def test_run_lane_claude_requires_mcp_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=root / "stream.jsonl",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertIn("requires claude_mcp_config", (root / "lane.log").read_text(encoding="utf-8"))

    def test_run_lane_claude_rejects_non_default_mcp_mode_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=root / "stream.jsonl",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="notion",
                claude_mcp_config=mcp_file,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertIn("requires mcp_mode=disable-all", (root / "lane.log").read_text(encoding="utf-8"))

    def test_run_lane_missing_binary_returns_22(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="/definitely/missing/codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 22)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "22")

    def test_run_lane_generic_oserror_returns_24(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            with _no_codex_mcp_servers(), mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                side_effect=OSError(errno.EIO, "i/o error"),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )
            self.assertEqual(exit_code, 24)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "24")

    def test_run_lane_missing_prompt_returns_21(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=root / "missing-prompt.txt",
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "21")

    def test_run_lane_invalid_utf8_prompt_returns_21(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_bytes(b"\xff\xfe")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertIn("prompt read failed", (root / "lane.log").read_text(encoding="utf-8"))

    def test_run_lane_setup_oserror_returns_24(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            with mock.patch("multi_agent_review.runner._ensure_parent", side_effect=OSError(errno.EPERM, "denied")):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )
            self.assertEqual(exit_code, 24)

    def test_run_lane_timeout_zero_disables_no_growth_watchdog_for_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            with _no_codex_mcp_servers(), mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                return_value=WATCHDOG_TIMEOUT_SENTINEL,
            ) as watchdog_mock:
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=0,
                    claude_stream_max_bytes=1024,
                )
            self.assertEqual(exit_code, 124)
            self.assertEqual(watchdog_mock.call_args.kwargs["timeout_sec"], 0)
            self.assertEqual(watchdog_mock.call_args.kwargs["no_growth_timeout_sec"], 0)

    def test_run_lane_honors_explicit_no_growth_timeout_for_codex(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            with _no_codex_mcp_servers(), mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                return_value=WATCHDOG_TIMEOUT_SENTINEL,
            ) as watchdog_mock:
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=1800,
                    claude_stream_max_bytes=1024,
                    no_growth_timeout_sec=2700,
                )
            self.assertEqual(exit_code, 124)
            self.assertEqual(watchdog_mock.call_args.kwargs["no_growth_timeout_sec"], 2700)

    def test_run_lane_rejects_oversized_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("x" * (MAX_INLINE_PROMPT_BYTES + 1), encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            exit_code = run_lane(
                spec,
                codex_bin="codex",
                codex_sandbox="read-only",
                claude_bin="claude",
                mcp_mode="auto",
                mcp_allow="",
                claude_mcp_config=None,
                timeout_sec=5,
                claude_stream_max_bytes=1024,
            )
            self.assertEqual(exit_code, 21)
            self.assertIn("prompt is too large", (root / "lane.log").read_text(encoding="utf-8"))

    def test_run_lane_e2big_launch_error_maps_to_lane_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            with _no_codex_mcp_servers(), mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                side_effect=OSError(7, "Argument list too long"),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )
            self.assertEqual(exit_code, 21)
            self.assertIn("argument list too long", (root / "lane.log").read_text(encoding="utf-8").lower())

    def test_run_lane_report_contract_failure_logs_reason_code(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text("   \n  \n", encoding="utf-8")
                return 0

            with _no_codex_mcp_servers(), mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 11)
            self.assertIn(
                "whitespace_only_report",
                (root / "lane.log").read_text(encoding="utf-8"),
            )

    def test_run_lane_timeout_zero_disables_no_growth_watchdog_for_claude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )
            with mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                return_value=WATCHDOG_TIMEOUT_SENTINEL,
            ) as watchdog_mock:
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=0,
                    claude_stream_max_bytes=1024,
                )
            self.assertEqual(exit_code, 124)
            self.assertEqual(watchdog_mock.call_args.kwargs["timeout_sec"], 0)
            self.assertEqual(watchdog_mock.call_args.kwargs["no_growth_timeout_sec"], 0)

    def test_run_lane_honors_explicit_no_growth_timeout_for_claude(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )
            with mock.patch(
                "multi_agent_review.runner._run_command_with_watchdog",
                return_value=WATCHDOG_TIMEOUT_SENTINEL,
            ) as watchdog_mock:
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=1800,
                    claude_stream_max_bytes=1024,
                    no_growth_timeout_sec=2700,
                )
            self.assertEqual(exit_code, 124)
            self.assertEqual(watchdog_mock.call_args.kwargs["no_growth_timeout_sec"], 2700)

    def test_claude_runtime_watchdog_error_returns_23_without_result_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            with (
                mock.patch(
                    "multi_agent_review.runner._run_command_with_watchdog",
                    return_value=WATCHDOG_RUNTIME_ERROR_SENTINEL,
                ),
                mock.patch("multi_agent_review.runner._extract_claude_result") as extract_mock,
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 23)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "23")
            self.assertFalse((root / "lane.provider_exit").exists())
            self.assertIn("watchdog/runtime error detected", (root / "lane.log").read_text(encoding="utf-8"))
            extract_mock.assert_not_called()

    def test_claude_timeout_with_extractable_result_normalizes_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            def _extract_side_effect(_stream: Path, report: Path, *, log_file: Path | None = None) -> bool:
                report.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return True

            with (
                mock.patch(
                    "multi_agent_review.runner._run_command_with_watchdog",
                    return_value=WATCHDOG_STALLED_SENTINEL,
                ),
                mock.patch("multi_agent_review.runner._extract_claude_result", side_effect=_extract_side_effect),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "0")
            self.assertIn(
                "watchdog exit had extractable Claude result",
                (root / "lane.log").read_text(encoding="utf-8"),
            )
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "watchdog:126")

    def test_claude_nonzero_exit_with_valid_result_normalizes_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            def _extract_side_effect(_stream: Path, report: Path, *, log_file: Path | None = None) -> bool:
                report.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return True

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", return_value=1),
                mock.patch("multi_agent_review.runner._extract_claude_result", side_effect=_extract_side_effect),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "0")
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "1")

    def test_claude_extraction_failure_preserves_original_provider_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", return_value=2),
                mock.patch("multi_agent_review.runner._extract_claude_result", return_value=False),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 10)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "10")
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "2")

    def test_claude_extraction_failure_records_zero_provider_exit(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", return_value=0),
                mock.patch("multi_agent_review.runner._extract_claude_result", return_value=False),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 10)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "10")
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "0")

    def test_codex_nonzero_exit_with_valid_report_normalizes_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return 2

            with mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "0")
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "2")

    def test_codex_timeout_with_valid_report_normalizes_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return WATCHDOG_TIMEOUT_SENTINEL

            with mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "0")
            self.assertEqual((root / "lane.provider_exit").read_text(encoding="utf-8").strip(), "124")

    def test_claude_lane_detects_tracked_worktree_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            stream_file = root / "stream.jsonl"
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=root / "report.md",
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )

            def _extract_side_effect(_stream: Path, report: Path, *, log_file: Path | None = None) -> bool:
                report.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return True

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", return_value=0),
                mock.patch("multi_agent_review.runner._extract_claude_result", side_effect=_extract_side_effect),
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint",
                    side_effect=["baseline", "mutated"],
                ),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 127)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "127")

    def test_codex_lane_logs_warning_when_post_run_fingerprint_unavailable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return 0

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect),
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint",
                    side_effect=["baseline", None],
                ),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            self.assertIn(
                "mutation detection guard is disabled for this run",
                (root / "lane.log").read_text(encoding="utf-8"),
            )

    def test_codex_lane_detects_worktree_mutation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip(),
                    encoding="utf-8",
                )
                return 0

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect),
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint",
                    side_effect=["baseline", "mutated"],
                ),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 127)
            self.assertEqual((root / "lane.exit").read_text(encoding="utf-8").strip(), "127")

    def test_build_claude_env_strips_hostile_vars(self) -> None:
        fake_env = {
            "PATH": "/usr/bin",
            "HOME": "/home/user",
            "CLAUDECODE": "1",
            "SANDBOX_RUNTIME": "1",
            "CLAUDE_CODE_TMPDIR": "/tmp/claude-501",
            "CLAUDE_CODE_ENTRYPOINT": "cli",
            "TERM": "xterm",
        }
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env = _build_claude_env()
        for key in ("CLAUDECODE", "SANDBOX_RUNTIME", "CLAUDE_CODE_TMPDIR", "CLAUDE_CODE_ENTRYPOINT"):
            self.assertNotIn(key, env)
        self.assertEqual(env["PATH"], "/usr/bin")
        self.assertEqual(env["HOME"], "/home/user")
        self.assertEqual(env["TERM"], "xterm")
        self.assertEqual(env["TMPDIR"], "/tmp")

    def test_build_claude_env_resets_tmpdir(self) -> None:
        fake_env = {"PATH": "/usr/bin", "HOME": "/home/user"}
        with mock.patch.dict(os.environ, fake_env, clear=True):
            env = _build_claude_env()
        expected = {"PATH": "/usr/bin", "HOME": "/home/user", "TMPDIR": "/tmp"}
        self.assertEqual(env, expected)

    def test_run_lane_claude_passes_filtered_env_to_subprocess(self) -> None:
        """Claude lane must pass env= to Popen that excludes CLAUDECODE."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("review this", encoding="utf-8")
            mcp_file = root / "mcp.json"
            mcp_file.write_text('{"mcpServers":{}}', encoding="utf-8")
            stream_file = root / "stream.jsonl"
            report_file = root / "report.md"
            report_file.write_text("# Review\n## Summary\nOK", encoding="utf-8")
            spec = LaneSpec(
                lane="claude",
                provider="claude",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                stream_file=stream_file,
                report_kind="review",
            )
            fake_env = {"PATH": "/usr/bin", "HOME": "/home/user", "CLAUDECODE": "1"}
            with (
                mock.patch.dict(os.environ, fake_env, clear=True),
                mock.patch(
                    "multi_agent_review.runner._run_command_with_watchdog", return_value=0,
                ) as watchdog_mock,
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint", return_value=None,
                ),
            ):
                run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="disable-all",
                    mcp_allow="",
                    claude_mcp_config=mcp_file,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )
            # Verify env= was passed and does NOT contain CLAUDECODE
            _call_args = watchdog_mock.call_args
            passed_env = _call_args.kwargs.get("env") or _call_args[1].get("env")
            self.assertIsNotNone(passed_env, "env= must be passed for Claude lane")
            self.assertNotIn("CLAUDECODE", passed_env)
            self.assertIn("PATH", passed_env)

    def test_run_lane_codex_passes_minimal_env_to_subprocess(self) -> None:
        """Codex lane should pass a minimal allowlist env."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("review this", encoding="utf-8")
            report_file = root / "report.md"
            report_file.write_text("# Review\n## Summary\nOK", encoding="utf-8")
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
            )
            with (
                mock.patch(
                    "multi_agent_review.runner._run_command_with_watchdog", return_value=0,
                ) as watchdog_mock,
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint", return_value=None,
                ),
            ):
                run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )
            # Codex lane should pass a minimal allowlist env
            _call_args = watchdog_mock.call_args
            passed_env = _call_args.kwargs.get("env")
            self.assertIsNotNone(passed_env, "Codex lane must pass env")
            self.assertNotIn("CLAUDECODE", passed_env)
            self.assertNotIn("SANDBOX_RUNTIME", passed_env)
            self.assertNotIn("no_proxy", passed_env)
            # Should only contain keys from the allowlist
            for key in passed_env:
                self.assertIn(key, _CODEX_ENV_ALLOWLIST)


class ExtraFingerprintIgnoresTests(unittest.TestCase):
    def test_extra_fingerprint_ignores_excludes_specified_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            subprocess.run(["git", "init", "-q"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=root, check=True)
            subprocess.run(["git", "config", "user.name", "Test"], cwd=root, check=True)

            base = root / "base.txt"
            base.write_text("base\n", encoding="utf-8")
            subprocess.run(["git", "add", "base.txt"], cwd=root, check=True)
            subprocess.run(["git", "commit", "-m", "init", "--quiet"], cwd=root, check=True)

            # Fingerprint before adding scratch file
            fp_before = _tracked_worktree_fingerprint(root)

            # Add untracked file under scratch/
            scratch = root / "scratch"
            scratch.mkdir()
            (scratch / "notes.md").write_text("agent notes\n", encoding="utf-8")

            # Without ignore — fingerprint should change
            fp_with_scratch = _tracked_worktree_fingerprint(root)
            self.assertNotEqual(fp_before, fp_with_scratch)

            # With ignore — fingerprint should match baseline
            fp_ignored = _tracked_worktree_fingerprint(
                root, ignore_paths=[scratch / "notes.md"]
            )
            self.assertEqual(fp_before, fp_ignored)

    def test_run_lane_threads_extra_fingerprint_ignores(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            prompt_file = root / "prompt.txt"
            prompt_file.write_text("hello", encoding="utf-8")
            report_file = root / "report.md"
            extra_ignore = root / "scratch" / "notes.md"
            spec = LaneSpec(
                lane="codex",
                provider="codex",
                worktree=root,
                prompt_file=prompt_file,
                report_file=report_file,
                log_file=root / "lane.log",
                exit_file=root / "lane.exit",
                report_kind="review",
                extra_fingerprint_ignores=(extra_ignore,),
            )

            def _watchdog_side_effect(*args, **kwargs):
                report_file.write_text(
                    "## Findings\nNo findings\n\n## Intent vs Behavior vs Documentation\nAligned\n\n## Residual Risks / Test Gaps\nNone",
                    encoding="utf-8",
                )
                return 0

            captured_calls = []

            def _fingerprint_spy(worktree, *, ignore_paths=None):
                captured_calls.append(ignore_paths or [])
                return "stable"

            with (
                mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect),
                mock.patch(
                    "multi_agent_review.runner._tracked_worktree_fingerprint",
                    side_effect=_fingerprint_spy,
                ),
            ):
                exit_code = run_lane(
                    spec,
                    codex_bin="codex",
                    codex_sandbox="read-only",
                    claude_bin="claude",
                    mcp_mode="auto",
                    mcp_allow="",
                    claude_mcp_config=None,
                    timeout_sec=5,
                    claude_stream_max_bytes=1024,
                )

            self.assertEqual(exit_code, 0)
            # Both pre and post calls should include the extra ignore path
            self.assertEqual(len(captured_calls), 2)
            for call_ignores in captured_calls:
                self.assertIn(extra_ignore, call_ignores)


if __name__ == "__main__":
    unittest.main()
