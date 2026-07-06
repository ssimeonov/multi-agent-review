from __future__ import annotations

import errno
import subprocess
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import os

from multi_agent_review.runner import (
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
            with mock.patch("multi_agent_review.runner.Path.home", return_value=home):
                names = _discover_codex_mcp_servers_from_config()
            self.assertEqual(names, ["empty", "my.server", "notion"])

    def test_discover_codex_mcp_servers_from_config_handles_malformed_toml(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            config_dir = home / ".codex"
            config_dir.mkdir(parents=True, exist_ok=True)
            (config_dir / "config.toml").write_text("[mcp_servers\nbad", encoding="utf-8")
            with mock.patch("multi_agent_review.runner.Path.home", return_value=home):
                self.assertEqual(_discover_codex_mcp_servers_from_config(), [])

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
                "-c",
                "mcp_servers.a.enabled=false",
                "-c",
                "mcp_servers.b.enabled=false",
            ],
        )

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

    def test_build_codex_mcp_overrides_disable_all_empty_discovery_is_noop_when_config_empty(self) -> None:
        with (
            mock.patch("multi_agent_review.runner._discover_codex_mcp_servers", return_value=[]),
            mock.patch("multi_agent_review.runner._discover_codex_mcp_servers_from_config", return_value=[]),
        ):
            self.assertEqual(_build_codex_mcp_overrides("codex", Path("."), "disable-all", ""), [])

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
                ["-c", "mcp_servers.notion.enabled=false"],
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
        self.assertEqual(overrides, ["-c", "mcp_servers.notion.enabled=false"])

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
            with mock.patch(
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
            with mock.patch(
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

            with mock.patch("multi_agent_review.runner._run_command_with_watchdog", side_effect=_watchdog_side_effect):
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
