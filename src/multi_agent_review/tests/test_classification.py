from __future__ import annotations

import os
import re
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

from multi_agent_review.classification import (
    _file_contains,
    classify_failure_reason,
    mutation_guard_state,
    status_for_reason,
)


class ClassificationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmpdir = tempfile.TemporaryDirectory()
        self.addCleanup(self.tmpdir.cleanup)
        self.root = Path(self.tmpdir.name)

    def _path(self, name: str) -> Path:
        return self.root / name

    def test_success(self) -> None:
        report = self._path("report.md")
        report.write_text("ok", encoding="utf-8")
        exit_file = self._path("lane.exit")
        exit_file.write_text("0\n", encoding="utf-8")
        log = self._path("lane.log")
        log.write_text("", encoding="utf-8")
        reason = classify_failure_reason("codex", report, exit_file, log)
        self.assertEqual(reason, "success")
        self.assertEqual(status_for_reason(reason), "succeeded")

    def test_missing_exit_with_log_is_in_progress(self) -> None:
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            self._path("lane.exit"),
            self._path("lane.log"),
        )
        self.assertEqual(reason, "no_exit_marker")
        self._path("lane.log").write_text("still running", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            self._path("lane.exit"),
            self._path("lane.log"),
        )
        self.assertEqual(reason, "in_progress")

    def test_missing_exit_with_stale_empty_log_is_not_started(self) -> None:
        log = self._path("lane.log")
        log.write_text("", encoding="utf-8")
        stale_epoch = time.time() - 3600
        log.touch()
        os.utime(log, (stale_epoch, stale_epoch))
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            self._path("lane.exit"),
            log,
        )
        self.assertEqual(reason, "no_exit_marker")

    def test_missing_exit_with_report_is_incomplete_reason(self) -> None:
        report = self._path("report.md")
        report.write_text("ok", encoding="utf-8")
        log = self._path("lane.log")
        log.write_text("done but marker missing", encoding="utf-8")
        reason = classify_failure_reason("codex", report, self._path("lane.exit"), log)
        self.assertEqual(reason, "missing_exit_marker_with_report")
        self.assertEqual(status_for_reason(reason), "incomplete")

    def test_mcp_discovery_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("20\n", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "mcp_discovery_failed")

    def test_stalled_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("126\n", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "lane_stalled_no_output")

    def test_lane_config_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("21\n", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "lane_config_error")

    def test_lane_runtime_error_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("23\n", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "lane_runtime_error")

    def test_lane_launch_os_error_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("24\n", encoding="utf-8")
        reason = classify_failure_reason(
            "codex",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "lane_launch_os_error")

    def test_mcp_failure_regex(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("1\n", encoding="utf-8")
        log = self._path("lane.log")
        log.write_text("oauth token refresh failed: invalid_grant", encoding="utf-8")
        reason = classify_failure_reason("codex", self._path("report.md"), exit_file, log)
        self.assertEqual(reason, "mcp_failure")

    def test_claude_result_extraction_vs_missing_result(self) -> None:
        exit_file = self._path("claude.exit")
        exit_file.write_text("1\n", encoding="utf-8")
        log = self._path("claude.log")
        log.write_text("", encoding="utf-8")
        stream = self._path("claude.stream.jsonl")

        stream.write_text('{"type":"assistant"}\n', encoding="utf-8")
        reason = classify_failure_reason("claude", self._path("report.md"), exit_file, log, stream)
        self.assertEqual(reason, "no_result_event")

        stream.write_text('{"type":"result","result":"x"}\n', encoding="utf-8")
        reason = classify_failure_reason("claude", self._path("report.md"), exit_file, log, stream)
        self.assertEqual(reason, "result_extraction_failed")

    def test_claude_exit10_uses_stream_to_disambiguate_reason(self) -> None:
        exit_file = self._path("claude.exit")
        exit_file.write_text("10\n", encoding="utf-8")
        log = self._path("claude.log")
        log.write_text("", encoding="utf-8")
        stream = self._path("claude.stream.jsonl")

        stream.write_text('{"type":"assistant","message":"x"}\n', encoding="utf-8")
        reason = classify_failure_reason("claude", self._path("report.md"), exit_file, log, stream)
        self.assertEqual(reason, "no_result_event")

        stream.write_text('{"type":"result","result":"x"}\n', encoding="utf-8")
        reason = classify_failure_reason("claude", self._path("report.md"), exit_file, log, stream)
        self.assertEqual(reason, "result_extraction_failed")

    def test_claude_exit10_with_mcp_error_maps_to_mcp_failure(self) -> None:
        exit_file = self._path("claude.exit")
        exit_file.write_text("10\n", encoding="utf-8")
        log = self._path("claude.log")
        log.write_text("oauth token refresh failed: invalid_grant", encoding="utf-8")
        stream = self._path("claude.stream.jsonl")
        stream.write_text('{"type":"assistant","message":"x"}\n', encoding="utf-8")
        reason = classify_failure_reason("claude", self._path("report.md"), exit_file, log, stream)
        self.assertEqual(reason, "mcp_failure")

    def test_worktree_modified_exit_code(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("127\n", encoding="utf-8")
        reason = classify_failure_reason(
            "claude",
            self._path("report.md"),
            exit_file,
            self._path("lane.log"),
        )
        self.assertEqual(reason, "worktree_modified")

    def test_codex_exit10_with_mcp_error_maps_to_mcp_failure(self) -> None:
        exit_file = self._path("codex.exit")
        exit_file.write_text("10\n", encoding="utf-8")
        log = self._path("codex.log")
        log.write_text("oauth token refresh failed: invalid_grant", encoding="utf-8")
        reason = classify_failure_reason("codex", self._path("report.md"), exit_file, log)
        self.assertEqual(reason, "mcp_failure")

    def test_cli_missing_path_regex_matches_non_first_line(self) -> None:
        exit_file = self._path("lane.exit")
        exit_file.write_text("1\n", encoding="utf-8")
        log = self._path("lane.log")
        log.write_text(
            "prefix line\nlaunch_lane.sh: line 42: codex: command not found\n",
            encoding="utf-8",
        )
        reason = classify_failure_reason("codex", self._path("report.md"), exit_file, log)
        self.assertEqual(reason, "cli_missing_or_bad_path")

    def test_file_contains_matches_pattern_across_chunk_boundary(self) -> None:
        haystack = self._path("boundary.log")
        haystack.write_text("x" * 15 + "invalid_grant" + "y" * 15, encoding="utf-8")
        pattern = re.compile(r"invalid_grant")
        self.assertTrue(_file_contains(haystack, pattern, chunk_size=16, overlap=12))

    def test_file_contains_returns_false_on_oserror(self) -> None:
        haystack = self._path("oserror.log")
        haystack.write_text("content", encoding="utf-8")
        pattern = re.compile(r"content")
        with mock.patch.object(Path, "open", side_effect=OSError("boom")):
            self.assertFalse(_file_contains(haystack, pattern))

    def test_status_for_reason_maps_all_branches(self) -> None:
        self.assertEqual(status_for_reason("success"), "succeeded")
        self.assertEqual(status_for_reason("in_progress"), "running_or_stalled")
        self.assertEqual(status_for_reason("no_exit_marker"), "not_started")
        self.assertEqual(status_for_reason("missing_report"), "incomplete")
        self.assertEqual(status_for_reason("missing_exit_marker_with_report"), "incomplete")
        self.assertEqual(status_for_reason("worktree_modified"), "failed")
        self.assertEqual(status_for_reason("lane_launch_os_error"), "failed")
        self.assertEqual(status_for_reason("lane_runtime_error"), "failed")

    def test_mutation_guard_state_reports_disabled_when_warning_present(self) -> None:
        log = self._path("lane.log")
        log.write_text(
            "[launch_lane] worktree fingerprint unavailable; mutation detection guard is disabled for this run\n",
            encoding="utf-8",
        )
        self.assertEqual(mutation_guard_state(log), "disabled")

    def test_mutation_guard_state_reports_enabled_without_warning(self) -> None:
        log = self._path("lane.log")
        log.write_text("normal lane log content\n", encoding="utf-8")
        self.assertEqual(mutation_guard_state(log), "enabled")


if __name__ == "__main__":
    unittest.main()
