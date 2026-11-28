"""Failure classification helpers shared by status/debug/orchestration."""

from __future__ import annotations

import re
import time
from pathlib import Path

from .artifacts import read_exit_code

MCP_FAILURE_RE = re.compile(
    r"failed to start.*mcp|mcp startup failed|oauth token refresh failed|"
    r"invalid_grant|invalid refresh token|auth error: oauth|"
    r"error loading config\.toml: invalid transport|mcp list failed",
    re.IGNORECASE,
)
CLI_PATH_RE = re.compile(
    r"(^\[launch_lane\]|launch_lane\.sh: line [0-9]+: ).*"
    r"(command not found|No such file or directory|is not executable)",
    re.IGNORECASE | re.MULTILINE,
)
RESULT_EVENT_RE = re.compile(r'"type"\s*:\s*"result"')
MUTATION_GUARD_DISABLED_RE = re.compile(
    r"worktree fingerprint unavailable; mutation detection guard is disabled",
    re.IGNORECASE,
)


def _file_contains(path: Path | None, pattern: re.Pattern[str], *, chunk_size: int = 65536, overlap: int = 512) -> bool:
    if path is None:
        return False
    if not path.exists():
        return False
    tail = ""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as handle:
            while True:
                chunk = handle.read(chunk_size)
                if not chunk:
                    break
                haystack = tail + chunk
                if pattern.search(haystack):
                    return True
                tail = haystack[-overlap:]
    except OSError:
        return False
    return False


def _is_recent_file(path: Path, *, max_age_sec: int = 300) -> bool:
    try:
        age = time.time() - path.stat().st_mtime
    except OSError:
        return False
    return age <= max_age_sec


def classify_failure_reason(
    lane: str,
    report_file: Path,
    exit_file: Path,
    log_file: Path,
    stream_file: Path | None = None,
) -> str:
    """Classify a lane result from artifacts."""
    exit_code = read_exit_code(exit_file)
    report_ready = report_file.exists() and report_file.stat().st_size > 0
    log_has_mcp = _file_contains(log_file, MCP_FAILURE_RE)
    log_has_cli_path_error = _file_contains(log_file, CLI_PATH_RE)
    stream_has_result_event = _file_contains(stream_file, RESULT_EVENT_RE)

    # The workflow writes a "<lane>.skipped" sentinel next to the exit file when
    # a lane was intentionally not launched (e.g., merge lane in the degraded
    # single-lane path). This takes precedence over everything else so status
    # tooling does not treat a synthetic stand-in as a real success.
    skipped_marker = exit_file.with_name(f"{lane}.skipped")
    if skipped_marker.exists():
        return "skipped"

    if exit_code == "0" and report_ready:
        return "success"
    if exit_code == "missing":
        if report_ready:
            return "missing_exit_marker_with_report"
        if log_file.exists():
            try:
                log_size = log_file.stat().st_size
            except OSError:
                log_size = 0
            if log_size > 0 or _is_recent_file(log_file):
                return "in_progress"
        return "no_exit_marker"
    if exit_code == "10":
        if lane == "claude":
            if log_has_mcp:
                return "mcp_failure"
            if stream_has_result_event:
                return "result_extraction_failed"
            return "no_result_event"
        if log_has_mcp:
            return "mcp_failure"
        return "missing_report"
    if exit_code == "11":
        return "report_contract_failed"
    if exit_code == "20":
        return "mcp_discovery_failed"
    if exit_code == "21":
        return "lane_config_error"
    if exit_code == "22":
        return "cli_missing_or_bad_path"
    if exit_code == "28":
        return "permission_mode_unavailable"
    if exit_code == "24":
        return "lane_launch_os_error"
    if exit_code == "23":
        return "lane_runtime_error"
    if exit_code == "124":
        return "lane_timeout"
    if exit_code == "125":
        return "stream_limit_exceeded"
    if exit_code == "126":
        return "lane_stalled_no_output"
    if exit_code == "127":
        return "worktree_modified"

    if log_has_mcp:
        return "mcp_failure"
    if log_has_cli_path_error:
        return "cli_missing_or_bad_path"

    if lane == "claude" and not report_ready:
        if stream_has_result_event:
            return "result_extraction_failed"
        return "no_result_event"

    if not report_ready:
        return "missing_report"
    return "unknown_failure"


def status_for_reason(reason: str) -> str:
    if reason == "success":
        return "succeeded"
    if reason == "skipped":
        return "skipped"
    if reason == "in_progress":
        return "running_or_stalled"
    if reason == "no_exit_marker":
        return "not_started"
    if reason in {"missing_report", "missing_exit_marker_with_report"}:
        return "incomplete"
    return "failed"


def mutation_guard_state(log_file: Path) -> str:
    if not log_file.exists():
        return "unknown"
    if _file_contains(log_file, MUTATION_GUARD_DISABLED_RE):
        return "disabled"
    return "enabled"
