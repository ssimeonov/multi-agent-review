from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import threading
import time
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from multi_agent_review.config import ReviewConfigError
from multi_agent_review.contracts import validate_report_contract_with_reason
from multi_agent_review.lane_models import LaneModel, selection_log_line
from multi_agent_review.runner import LaneSpec
from multi_agent_review.workflow import (
    _append_review_models_section,
    ChangedFilesInputError,
    KickoffConfig,
    _build_result_dict,
    _clear_wave_artifacts,
    _changed_files_markdown,
    _copy_review_artifacts,
    _create_review_worktree,
    _emit_result,
    _list_auto_review_worktrees,
    _load_changed_files_input,
    _normalize_single_lane_report,
    ReviewWorktreeConflictError,
    _origin_git_lock,
    _origin_git_lock_path,
    _pid_is_alive,
    _propagate_uncommitted_state,
    _read_kickoff_marker,
    _read_log_tail,
    _remove_review_worktree,
    _remove_stale_auto_worktree,
    _resolve_worktree_root,
    _run_git_lines,
    _snapshot_attempt_artifacts,
    _worktree_liveness,
    _write_kickoff_marker,
    discover_changed_files,
    recommendation_for_reason,
    resolve_path,
    run_cleanup_review_worktrees,
    run_debug,
    run_global_merge,
    run_kickoff,
    run_status,
)
from multi_agent_review.templates import TemplateConfigError


REVIEW_OK = """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()


MERGE_OK = """
## Integrated Findings
No findings

## Explicit Disagreements
None

## Cross-lane confidence notes
High confidence

## Recommended fix order
1. None

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()


def _unused_pid() -> int:
    """Return a pid that is not currently alive (best effort).

    Uses a range well above any real pid so ``os.kill(pid, 0)`` reports the
    process as gone (ESRCH) on Linux and macOS alike.
    """
    for candidate in range(2_000_000, 2_000_500):
        if not _pid_is_alive(candidate):
            return candidate
    return 2_000_000


class KickoffTestMixin:
    def _git_run_side_effect(self, worktree: Path):
        def _inner(cmd, **kwargs):
            args = list(cmd)
            if args[-2:] == ["rev-parse", "HEAD"]:
                return mock.Mock(returncode=0, stdout="abc123\n", stderr="")
            if args[-2:] == ["rev-parse", "--show-toplevel"]:
                return mock.Mock(returncode=0, stdout=f"{worktree}\n", stderr="")
            if args[-3:] == ["rev-parse", "--abbrev-ref", "HEAD"]:
                return mock.Mock(returncode=0, stdout="main\n", stderr="")
            raise AssertionError(f"Unexpected subprocess.run command: {args}")

        return _inner

    def _config(self, worktree: Path, wave: str, changed_files_path: Path | None, **overrides: object) -> KickoffConfig:
        params: dict[str, object] = {
            "wave": wave,
            "worktree": worktree,
            "scope": "dirty",
            "changed_files_path": changed_files_path,
            "max_attempts": 2,
            "mcp_mode": "disable-all",
            "mcp_allow": "",
            "lane_timeout_sec": 30,
            "claude_stream_max_bytes": 1_000_000,
            "skip_preflight": True,
            "codex_bin": "codex",
            "codex_sandbox": "read-only",
            "claude_bin": "claude",
            "merge_max_attempts": 2,
        }
        params.update(overrides)
        return KickoffConfig(**params)

    def _mark_success(self, report: Path, exit_file: Path, *, merge: bool = False) -> None:
        report.write_text(MERGE_OK if merge else REVIEW_OK, encoding="utf-8")
        exit_file.write_text("0\n", encoding="utf-8")


class WorkflowArtifactTests(unittest.TestCase):
    def test_clear_wave_artifacts_preserves_keep_file_but_removes_siblings(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "wave-preserve"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            keep_dir = job_dir / "keep"
            keep_dir.mkdir(parents=True, exist_ok=True)
            keep_file = keep_dir / "keep.txt"
            keep_file.write_text("keep", encoding="utf-8")
            sibling_file = keep_dir / "sibling.txt"
            sibling_file.write_text("sibling", encoding="utf-8")
            (job_dir / "remove.txt").write_text("remove", encoding="utf-8")
            reviews_dir.mkdir(parents=True, exist_ok=True)
            (reviews_dir / f"{wave}-codex.md").write_text("stale", encoding="utf-8")

            _clear_wave_artifacts(
                job_dir=job_dir,
                reviews_dir=reviews_dir,
                wave=wave,
                preserve_paths=[keep_file],
                clear_reports=True,
            )

            self.assertTrue(keep_file.exists())
            self.assertFalse(sibling_file.exists())
            self.assertFalse((job_dir / "remove.txt").exists())
            self.assertFalse((reviews_dir / f"{wave}-codex.md").exists())

    def test_merge_ok_fixture_is_merge_contract_valid(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "merge.md"
            report.write_text(MERGE_OK, encoding="utf-8")
            valid, _ = validate_report_contract_with_reason(report, "merge")
            self.assertTrue(valid)

    def test_load_changed_files_input_supports_json_array(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.json"
            path.write_text(json.dumps(["a.py", " ", 42, "b.py"]) + "\n", encoding="utf-8")
            self.assertEqual(_load_changed_files_input(path), ["a.py", "b.py"])

    def test_load_changed_files_input_falls_back_to_line_delimited(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.txt"
            path.write_text(" leading.py\n   \ntrailing.py \n\t\n", encoding="utf-8")
            self.assertEqual(_load_changed_files_input(path), [" leading.py", "trailing.py "])

    def test_load_changed_files_input_normalizes_relative_entries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.txt"
            path.write_text("./a.py\npkg//b.py\npkg/./c.py\n", encoding="utf-8")
            self.assertEqual(_load_changed_files_input(path), ["a.py", "pkg/b.py", "pkg/c.py"])

    def test_load_changed_files_input_rejects_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.txt"
            path.write_text("ok.py\n/etc/passwd\n", encoding="utf-8")
            with self.assertRaises(ChangedFilesInputError) as ctx:
                _load_changed_files_input(path, source="--changed-files-path")
            message = str(ctx.exception)
            self.assertIn("--changed-files-path", message)
            self.assertIn("absolute path", message)

    def test_load_changed_files_input_rejects_parent_traversal_json(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.json"
            path.write_text(json.dumps(["ok.py", "../escape.py"]) + "\n", encoding="utf-8")
            with self.assertRaises(ChangedFilesInputError) as ctx:
                _load_changed_files_input(path, source="--materialize-files-path")
            message = str(ctx.exception)
            self.assertIn("--materialize-files-path", message)
            self.assertIn("parent traversal", message)

    def test_load_changed_files_input_rejects_embedded_parent_traversal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "changed.txt"
            # Normalizes to "../escape.py", which escapes the worktree root.
            path.write_text("pkg/../../escape.py\n", encoding="utf-8")
            with self.assertRaises(ChangedFilesInputError):
                _load_changed_files_input(path)

    def test_snapshot_attempt_artifacts_noop_for_attempt_one(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            job_dir = root / "job"
            job_dir.mkdir(parents=True, exist_ok=True)
            report = job_dir / "lane-report.md"
            log = job_dir / "lane.log"
            exit_file = job_dir / "lane.exit"
            report.write_text("report-v1", encoding="utf-8")
            log.write_text("log-v1", encoding="utf-8")
            exit_file.write_text("10\n", encoding="utf-8")

            _snapshot_attempt_artifacts(
                lane="codex",
                attempt=1,
                job_dir=job_dir,
                report_file=report,
                log_file=log,
                exit_file=exit_file,
            )

            self.assertFalse((job_dir / "attempt-artifacts").exists())

    def test_snapshot_attempt_artifacts_copies_previous_attempt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            job_dir = root / "job"
            job_dir.mkdir(parents=True, exist_ok=True)

            report = job_dir / "lane-report.md"
            log = job_dir / "lane.log"
            exit_file = job_dir / "lane.exit"
            stream = job_dir / "lane.stream.jsonl"
            provider_exit = exit_file.with_suffix(".provider_exit")

            report.write_text("report-v1", encoding="utf-8")
            log.write_text("log-v1", encoding="utf-8")
            exit_file.write_text("10\n", encoding="utf-8")
            stream.write_text("stream-v1", encoding="utf-8")
            provider_exit.write_text("1\n", encoding="utf-8")

            _snapshot_attempt_artifacts(
                lane="claude",
                attempt=2,
                job_dir=job_dir,
                report_file=report,
                log_file=log,
                exit_file=exit_file,
                stream_file=stream,
            )

            snapshot_dir = job_dir / "attempt-artifacts"
            self.assertEqual((snapshot_dir / "claude.attempt1.report.md").read_text(encoding="utf-8"), "report-v1")
            self.assertEqual((snapshot_dir / "claude.attempt1.log").read_text(encoding="utf-8"), "log-v1")
            self.assertEqual((snapshot_dir / "claude.attempt1.exit").read_text(encoding="utf-8"), "10\n")
            self.assertEqual((snapshot_dir / "claude.attempt1.stream.jsonl").read_text(encoding="utf-8"), "stream-v1")
            self.assertEqual((snapshot_dir / "claude.attempt1.provider_exit").read_text(encoding="utf-8"), "1\n")

    def test_changed_files_markdown_uses_safe_code_span_delimiters(self) -> None:
        rendered = _changed_files_markdown(["plain.py", "needs`tick.py", "two``ticks.py"])
        self.assertIn("- `plain.py`", rendered)
        self.assertIn("- ``needs`tick.py``", rendered)
        self.assertIn("- ```two``ticks.py```", rendered)
        rendered_edge = _changed_files_markdown(["`start.py", "end`.py`"])
        self.assertIn("- `` `start.py ``", rendered_edge)
        self.assertIn("- `` end`.py` ``", rendered_edge)
        rendered_sanitized = _changed_files_markdown(["bad\x07name.py", "weird\u202ehidden.py"])
        self.assertNotIn("\x07", rendered_sanitized)
        self.assertNotIn("\u202e", rendered_sanitized)
        rendered_surrogate = _changed_files_markdown(["bad\udcffname.py"])
        self.assertNotIn("\udcff", rendered_surrogate)
        self.assertIn("bad?name.py", rendered_surrogate)

    def test_read_log_tail_returns_last_lines(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "lane.log"
            log_path.write_text("1\n2\n3\n4\n5\n6\n", encoding="utf-8")
            self.assertEqual(_read_log_tail(log_path, max_lines=3), ["4", "5", "6"])

    def test_read_log_tail_avoids_leading_replacement_character_on_utf8_boundary(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            log_path = Path(td) / "utf8.log"
            log_path.write_text("alpha\n🙂middle\nomega\n", encoding="utf-8")
            tail = _read_log_tail(log_path, max_lines=5, max_bytes=8)
            if tail:
                self.assertFalse(tail[0].startswith("\ufffd"))

    def test_resolve_path_normalizes_absolute_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            raw = Path(td) / "subdir" / ".."
            self.assertEqual(resolve_path(str(raw)), raw.resolve())


class InlineChangedFilesSanitizationTests(KickoffTestMixin, unittest.TestCase):
    """Inline --changed-files entries get the same sanitization as list files.

    The inline list bypasses ``_load_changed_files_input``, so ``run_kickoff``
    sanitizes it at the entry point -- these tests pin that single-chokepoint
    behavior for both the reject and normalize cases.
    """

    def test_inline_absolute_entry_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config = self._config(
                Path(td), "wave-inline-abs", None,
                changed_files_inline=["ok.py", "/etc/passwd"],
            )
            with self.assertRaises(ChangedFilesInputError) as ctx:
                run_kickoff(config)
            message = str(ctx.exception)
            self.assertIn("--changed-files", message)
            self.assertIn("absolute path", message)

    def test_inline_parent_traversal_entry_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config = self._config(
                Path(td), "wave-inline-trav", None,
                changed_files_inline=["pkg/../../escape.py"],
            )
            with self.assertRaises(ChangedFilesInputError) as ctx:
                run_kickoff(config)
            self.assertIn("parent traversal", str(ctx.exception))

    def test_inline_entries_normalized_and_propagated(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config = self._config(
                Path(td), "wave-inline-norm", None,
                changed_files_inline=["./a.py", "pkg//b.py", "pkg/./c.py"],
            )
            with mock.patch(
                "multi_agent_review.workflow._run_kickoff_inner", return_value=0
            ) as inner_mock:
                rc = run_kickoff(config)
            self.assertEqual(rc, 0)
            inner_config = inner_mock.call_args.args[0]
            self.assertEqual(inner_config.changed_files_inline, ["a.py", "pkg/b.py", "pkg/c.py"])


class WorkflowKickoffRetryTests(KickoffTestMixin, unittest.TestCase):
    def test_run_kickoff_no_changed_files_short_circuits(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            job_dir = worktree / "tmp" / "collaborations" / "jobs" / "wave-empty"
            reviews_dir = worktree / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)
            # Seed stale artifacts for a reused wave id.
            (reviews_dir / "wave-empty-codex.md").write_text("stale", encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "merge.log").write_text("stale", encoding="utf-8")
            (job_dir / "metadata.json").write_text("{}", encoding="utf-8")
            (job_dir / "attempts.tsv").write_text("old", encoding="utf-8")
            (job_dir / "decisions.log").write_text("old", encoding="utf-8")
            (job_dir / "preflight-codex.out").write_text("old", encoding="utf-8")
            (job_dir / "preflight-codex.log").write_text("old", encoding="utf-8")
            (job_dir / "preflight-codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "preflight-claude.out").write_text("old", encoding="utf-8")
            (job_dir / "preflight-claude.log").write_text("old", encoding="utf-8")
            (job_dir / "preflight-claude.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "preflight-claude.stream.jsonl").write_text("old", encoding="utf-8")
            attempt_artifacts = job_dir / "attempt-artifacts"
            attempt_artifacts.mkdir(parents=True, exist_ok=True)
            (attempt_artifacts / "old.txt").write_text("old", encoding="utf-8")
            changed = worktree / "changed.txt"
            changed.write_text("", encoding="utf-8")
            config = self._config(worktree, "wave-empty", changed)

            with mock.patch("multi_agent_review.workflow.run_lane") as run_lane_mock:
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            run_lane_mock.assert_not_called()
            self.assertTrue((reviews_dir / "wave-empty-codex.md").exists())
            self.assertFalse((job_dir / "codex.exit").exists())
            self.assertFalse((job_dir / "merge.log").exists())
            self.assertFalse((job_dir / "metadata.json").exists())
            self.assertFalse((job_dir / "attempts.tsv").exists())
            self.assertFalse((job_dir / "decisions.log").exists())
            self.assertFalse((job_dir / "preflight-codex.out").exists())
            self.assertFalse((job_dir / "preflight-codex.log").exists())
            self.assertFalse((job_dir / "preflight-codex.exit").exists())
            self.assertFalse((job_dir / "preflight-claude.out").exists())
            self.assertFalse((job_dir / "preflight-claude.log").exists())
            self.assertFalse((job_dir / "preflight-claude.exit").exists())
            self.assertFalse((job_dir / "preflight-claude.stream.jsonl").exists())
            self.assertFalse((job_dir / "attempt-artifacts").exists())

    def test_run_kickoff_unreadable_changed_files_returns_structured_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            reviews_dir = worktree / "tmp" / "reviews"
            reviews_dir.mkdir(parents=True, exist_ok=True)
            job_dir = worktree / "tmp" / "collaborations" / "jobs" / "wave-bad-changed"
            job_dir.mkdir(parents=True, exist_ok=True)
            (reviews_dir / "wave-bad-changed-codex.md").write_text("stale", encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "merge.log").write_text("stale", encoding="utf-8")
            missing_changed = worktree / "missing.txt"
            config = self._config(worktree, "wave-bad-changed", missing_changed)
            rc = run_kickoff(config)
            self.assertEqual(rc, 1)
            self.assertFalse((worktree / "tmp/collaborations/jobs/wave-bad-changed/attempts.tsv").exists())
            self.assertFalse((reviews_dir / "wave-bad-changed-codex.md").exists())
            self.assertFalse((job_dir / "codex.exit").exists())
            self.assertFalse((job_dir / "merge.log").exists())

    def test_run_kickoff_unsafe_changed_files_path_cleans_up_and_emits_structured_failure(self) -> None:
        """An unsafe --changed-files-path entry clears artifacts, writes a structured
        result.json, and still raises so the CLI maps it to exit 2 (not exit 1)."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            reviews_dir = worktree / "tmp" / "reviews"
            reviews_dir.mkdir(parents=True, exist_ok=True)
            job_dir = worktree / "tmp" / "collaborations" / "jobs" / "wave-unsafe"
            job_dir.mkdir(parents=True, exist_ok=True)
            # Stale artifacts that must be cleared by the failure path.
            (reviews_dir / "wave-unsafe-codex.md").write_text("stale", encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "merge.log").write_text("stale", encoding="utf-8")

            # An absolute path escapes the worktree -> ChangedFilesInputError.
            changed = worktree / "changed.txt"
            changed.write_text("/etc/passwd\n", encoding="utf-8")
            config = self._config(worktree, "wave-unsafe", changed)

            out = io.StringIO()
            with redirect_stdout(out):
                with self.assertRaises(ChangedFilesInputError):
                    run_kickoff(config)

            rendered = out.getvalue()
            self.assertIn("[kickoff] status=failed", rendered)
            self.assertIn("[kickoff] blocker=changed_files_unsafe", rendered)
            # Stale artifacts cleared.
            self.assertFalse((reviews_dir / "wave-unsafe-codex.md").exists())
            self.assertFalse((job_dir / "merge.log").exists())
            # A structured result.json survives the clear.
            result_path = job_dir / "result.json"
            self.assertTrue(result_path.exists())
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["blocker"], "changed_files_unsafe")

    def test_run_kickoff_changed_file_discovery_failure_returns_structured_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            reviews_dir = worktree / "tmp" / "reviews"
            reviews_dir.mkdir(parents=True, exist_ok=True)
            job_dir = worktree / "tmp" / "collaborations" / "jobs" / "wave-discovery-fail"
            job_dir.mkdir(parents=True, exist_ok=True)
            (reviews_dir / "wave-discovery-fail-codex.md").write_text("stale", encoding="utf-8")
            (job_dir / "claude.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "merge.log").write_text("stale", encoding="utf-8")
            config = self._config(worktree, "wave-discovery-fail", None)

            out = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow.discover_changed_files", side_effect=RuntimeError("git diff failed")),
                redirect_stdout(out),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            rendered = out.getvalue()
            self.assertIn("[kickoff] status=failed", rendered)
            self.assertIn("[kickoff] blocker=changed_files_discovery_failed", rendered)
            self.assertIn("git diff failed", rendered)
            self.assertFalse((reviews_dir / "wave-discovery-fail-codex.md").exists())
            self.assertFalse((job_dir / "claude.exit").exists())
            self.assertFalse((job_dir / "merge.log").exists())

    def test_run_kickoff_git_metadata_failure_returns_structured_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-git-meta-fail", changed)

            out = io.StringIO()
            git_error = subprocess.CalledProcessError(returncode=1, cmd=["git", "rev-parse", "HEAD"], stderr="boom")
            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=git_error),
                mock.patch("multi_agent_review.workflow.run_lane") as run_lane_mock,
                redirect_stdout(out),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            run_lane_mock.assert_not_called()
            rendered = out.getvalue()
            self.assertIn("[kickoff] status=failed", rendered)
            self.assertIn("[kickoff] blocker=git_metadata_unavailable", rendered)
            self.assertIn("boom", rendered)

    def test_run_kickoff_unknown_lens_returns_structured_failure(self) -> None:
        """A programmatic KickoffConfig with an unknown lens fails with a
        structured result instead of silently matching zero criteria chunks.

        The CLI validates --lens before dispatch, so this pins the safety net
        for direct KickoffConfig construction.
        """
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("src/module.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-unknown-lens", changed, lens="nope")

            out = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow.run_lane") as run_lane_mock,
                redirect_stdout(out),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            run_lane_mock.assert_not_called()
            rendered = out.getvalue()
            self.assertIn("[kickoff] status=failed", rendered)
            self.assertIn("[kickoff] blocker=unknown_lens", rendered)
            self.assertIn("available lenses:", rendered)
            result_path = (
                worktree / "tmp" / "collaborations" / "jobs" / "wave-unknown-lens" / "result.json"
            )
            self.assertTrue(result_path.exists())
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["blocker"], "unknown_lens")
            self.assertIn("available lenses:", payload["message"])


class ReviewModelRecordTests(KickoffTestMixin, unittest.TestCase):
    """A finished review says which models produced it, from lane artifacts."""

    WAVE = "wave-models"

    def _write_lane_artifacts(self, spec: LaneSpec) -> None:
        selection = selection_log_line(LaneModel("requested", "xhigh", "latest"))
        header = "model: reported-codex\nreasoning effort: xhigh\n" if spec.provider == "codex" else ""
        spec.log_file.write_text(selection + header, encoding="utf-8")
        if spec.stream_file is not None:
            spec.stream_file.write_text(
                '{"type":"system","subtype":"init","model":"reported-claude"}\n',
                encoding="utf-8",
            )

    def _run_kickoff(self, worktree: Path, *, failing_lane: str | None = None) -> tuple[int, dict, str]:
        (worktree / ".git").mkdir(parents=True, exist_ok=True)
        changed = worktree / "changed.txt"
        changed.write_text("src/a.py\n", encoding="utf-8")
        config = self._config(worktree, self.WAVE, changed, max_attempts=1, merge_max_attempts=1)

        def fake_run_lane(spec, **kwargs):
            self._write_lane_artifacts(spec)
            if spec.lane == failing_lane:
                spec.exit_file.write_text("1\n", encoding="utf-8")
                return 1
            self._mark_success(spec.report_file, spec.exit_file, merge=spec.lane == "merge")
            return 0

        with (
            mock.patch("multi_agent_review.workflow.run_lane", side_effect=fake_run_lane),
            mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
            mock.patch("multi_agent_review.workflow.time.sleep", return_value=None),
        ):
            rc = run_kickoff(config)

        result_path = worktree / "tmp" / "collaborations" / "jobs" / self.WAVE / "result.json"
        report_path = worktree / "tmp" / "reviews" / f"{self.WAVE}-integrated.md"
        return rc, json.loads(result_path.read_text(encoding="utf-8")), report_path.read_text(encoding="utf-8")

    def test_dual_lane_review_records_every_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, result, report = self._run_kickoff(Path(td))

        self.assertEqual(rc, 0)
        self.assertEqual(result["agents"]["claude"]["model"], "reported-claude")
        self.assertEqual(result["agents"]["claude"]["effort"], "xhigh")
        self.assertEqual(result["agents"]["codex"]["model"], "reported-codex")
        self.assertEqual(result["agents"]["codex"]["model_source"], "latest")
        self.assertEqual(result["merge"]["model"], "reported-codex")
        self.assertTrue(
            report.endswith(
                "## Review Models\n\n"
                "- claude: reported-claude, effort xhigh (latest)\n"
                "- codex: reported-codex, effort xhigh (latest)\n"
                "- merge: reported-codex, effort xhigh (latest)\n"
            ),
            report[-300:],
        )

    def test_degraded_report_names_only_the_lane_that_contributed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            rc, result, report = self._run_kickoff(Path(td), failing_lane="codex")

        self.assertEqual(rc, 0)
        self.assertTrue(result["degraded"])
        self.assertIn("- claude: reported-claude", report)
        self.assertNotIn("- codex:", report)
        self.assertNotIn("- merge:", report)
        # The failed lane is still attributable in the machine-readable record.
        self.assertEqual(result["agents"]["codex"]["model"], "reported-codex")
        self.assertNotIn("model", result["merge"])

    def test_lane_fallback_reason_reaches_the_record(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td)
            (job_dir / "codex.log").write_text(
                selection_log_line(LaneModel(None, "xhigh", "cli-config", "the catalog is behind")),
                encoding="utf-8",
            )
            result = _build_result_dict(
                status="success",
                wave=self.WAVE,
                worktree=job_dir,
                scope="dirty",
                codex_report=job_dir / "codex.md",
                job_dir=job_dir,
            )
        codex = result["agents"]["codex"]
        self.assertIsNone(codex["model"])
        self.assertEqual(codex["model_source"], "cli-config")
        self.assertEqual(codex["model_note"], "the catalog is behind")

    def test_result_shape_is_unchanged_when_no_lane_ran(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td)
            result = _build_result_dict(
                status="failed",
                wave=self.WAVE,
                worktree=job_dir,
                scope="dirty",
                codex_report=job_dir / "codex.md",
                job_dir=job_dir,
            )
        self.assertNotIn("model", result["agents"]["codex"])

    def test_unwritable_report_does_not_fail_a_finished_review(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td)
            (job_dir / "claude.log").write_text(
                selection_log_line(LaneModel("opus", "xhigh", "latest")),
                encoding="utf-8",
            )
            # A directory in the report's place makes the append raise OSError.
            _append_review_models_section(job_dir, job_dir, ["claude"])

    def test_global_merge_records_its_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            output_report = worktree / "tmp" / "reviews" / "canonical.md"
            output_report.parent.mkdir(parents=True)

            def fake_run_lane(spec, **kwargs):
                self._write_lane_artifacts(spec)
                self._mark_success(spec.report_file, spec.exit_file, merge=True)
                return 0

            with mock.patch("multi_agent_review.workflow.run_lane", side_effect=fake_run_lane):
                rc = run_global_merge(
                    wave="global-models",
                    worktree=worktree,
                    report_paths=[worktree / "a.md", worktree / "b.md"],
                    output_report_path=output_report,
                )
            report = output_report.read_text(encoding="utf-8")

        self.assertEqual(rc, 0)
        self.assertIn("- global-merge: reported-codex, effort xhigh (latest)", report)


class WorkflowScopeDiscoveryTests(unittest.TestCase):
    def test_run_git_lines_handles_null_delimited_filenames(self) -> None:
        proc = mock.Mock(returncode=0, stdout=b"file\nname\0normal.py\0", stderr=b"")
        with mock.patch("multi_agent_review.workflow.subprocess.run", return_value=proc):
            lines = _run_git_lines(Path("."), ["ls-files"])
        self.assertEqual(lines, ["file\nname", "normal.py"])

    def test_run_git_lines_preserves_filename_whitespace(self) -> None:
        proc = mock.Mock(returncode=0, stdout=b" leading.py\0trailing.py \0", stderr=b"")
        with mock.patch("multi_agent_review.workflow.subprocess.run", return_value=proc):
            lines = _run_git_lines(Path("."), ["ls-files"])
        self.assertEqual(lines, [" leading.py", "trailing.py "])

    def test_run_git_lines_inserts_z_before_double_dash(self) -> None:
        proc = mock.Mock(returncode=0, stdout=b"file.py\0", stderr=b"")
        with mock.patch("multi_agent_review.workflow.subprocess.run", return_value=proc) as run_mock:
            _run_git_lines(Path("."), ["diff", "--name-only", "--", "file.py"])
        command = list(run_mock.call_args.args[0])
        self.assertIn("-z", command)
        self.assertIn("--", command)
        self.assertLess(command.index("-z"), command.index("--"))

    def test_discover_changed_files_staged_scope(self) -> None:
        with mock.patch("multi_agent_review.workflow._run_git_lines", return_value=["b.py", "a.py"]) as run_git_lines:
            files = discover_changed_files(Path("."), "staged")
        run_git_lines.assert_called_once()
        self.assertEqual(files, ["a.py", "b.py"])

    def test_discover_changed_files_staged_scope_excludes_deleted_filter(self) -> None:
        with mock.patch("multi_agent_review.workflow._run_git_lines", return_value=[]) as run_git_lines:
            discover_changed_files(Path("."), "staged")
        self.assertEqual(
            run_git_lines.call_args.args[1],
            ["diff", "--cached", "--name-only", "--diff-filter=ACMR"],
        )

    def test_discover_changed_files_dirty_scope_deduplicates_and_sorts(self) -> None:
        with mock.patch(
            "multi_agent_review.workflow._run_git_lines",
            side_effect=[
                ["b.py", "a.py"],  # staged
                ["c.py", "b.py"],  # unstaged
                ["d.py"],  # untracked
            ],
        ):
            files = discover_changed_files(Path("."), "dirty")
        self.assertEqual(files, ["a.py", "b.py", "c.py", "d.py"])

    def test_discover_changed_files_dirty_scope_uses_non_deleted_filters(self) -> None:
        with mock.patch(
            "multi_agent_review.workflow._run_git_lines",
            side_effect=[[], [], []],
        ) as run_git_lines:
            discover_changed_files(Path("."), "dirty")
        staged_args = run_git_lines.call_args_list[0].args[1]
        unstaged_args = run_git_lines.call_args_list[1].args[1]
        self.assertIn("--diff-filter=ACMR", staged_args)
        self.assertIn("--diff-filter=ACMR", unstaged_args)

    def test_discover_changed_files_all_scope_deduplicates_and_sorts(self) -> None:
        with mock.patch(
            "multi_agent_review.workflow._run_git_lines",
            side_effect=[
                ["b.py", "a.py"],  # tracked
                ["d.py", "b.py"],  # untracked
            ],
        ):
            files = discover_changed_files(Path("."), "all")
        self.assertEqual(files, ["a.py", "b.py", "d.py"])

    def test_discover_changed_files_unknown_scope_raises(self) -> None:
        with self.assertRaises(RuntimeError):
            discover_changed_files(Path("."), "unknown")


class WorkflowKickoffTests(KickoffTestMixin, unittest.TestCase):
    def test_run_kickoff_retries_failed_review_lane_then_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/runner.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-retry", changed)

            review_calls = {"codex": 0, "claude": 0, "merge": 0}

            def run_lane_side_effect(spec, **kwargs):
                review_calls[spec.lane] += 1
                if spec.lane == "codex" and review_calls["codex"] == 1:
                    spec.report_file.unlink(missing_ok=True)
                    spec.exit_file.write_text("11\n", encoding="utf-8")
                    return 11
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(review_calls["codex"], 2)
            self.assertEqual(review_calls["claude"], 1)
            self.assertEqual(review_calls["merge"], 1)

            attempts = (worktree / "tmp/collaborations/jobs/wave-retry/attempts.tsv").read_text(encoding="utf-8")
            self.assertIn("provider_exit", attempts.splitlines()[0])
            self.assertIn("\tcodex\t1\tfailed\t11\treport_contract_failed\t", attempts)
            self.assertIn("\tcodex\t2\tsuccess\t0\tsuccess\t", attempts)
            decisions = (worktree / "tmp/collaborations/jobs/wave-retry/decisions.log").read_text(encoding="utf-8")
            self.assertIn("merge_mcp_mode=disable-all", decisions)

    def test_run_kickoff_preserves_changed_files_whitespace_from_input_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text(" leading.py\n   \ntrailing.py \n\t\n", encoding="utf-8")
            config = self._config(worktree, "wave-whitespace", changed, max_attempts=1, merge_max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            resolved_path = (
                worktree / "tmp" / "collaborations" / "jobs" / "wave-whitespace" / "changed-files.txt"
            )
            resolved = json.loads(resolved_path.read_text(encoding="utf-8"))
            self.assertEqual(resolved, [" leading.py", "trailing.py "])

    def test_run_kickoff_round_trips_json_changed_files_with_embedded_newline(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.json"
            changed.write_text(json.dumps(["file\nname.py"]) + "\n", encoding="utf-8")
            config = self._config(worktree, "wave-json-changed", changed, max_attempts=1, merge_max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            resolved_path = (
                worktree / "tmp" / "collaborations" / "jobs" / "wave-json-changed" / "changed-files.txt"
            )
            resolved = json.loads(resolved_path.read_text(encoding="utf-8"))
            self.assertEqual(resolved, ["file\nname.py"])

    def test_run_kickoff_auto_mcp_fallback_forces_disable_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-fallback",
                changed,
                skip_preflight=False,
                max_attempts=1,
                mcp_mode="auto",
            )

            codex_modes: list[str] = []
            preflight_codex_calls = 0

            def run_lane_side_effect(spec, **kwargs):
                nonlocal preflight_codex_calls
                if spec.lane == "codex":
                    codex_modes.append(kwargs["mcp_mode"])
                if spec.report_file.name == "preflight-codex.out":
                    preflight_codex_calls += 1
                    if preflight_codex_calls == 1:
                        spec.report_file.unlink(missing_ok=True)
                        spec.log_file.write_text("mcp startup failed\n", encoding="utf-8")
                        spec.exit_file.write_text("10\n", encoding="utf-8")
                        return 10
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0

                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            # preflight codex first uses auto, retry uses disable-all, review codex also uses disable-all.
            self.assertGreaterEqual(len(codex_modes), 3)
            self.assertEqual(codex_modes[0], "auto")
            self.assertEqual(codex_modes[1], "disable-all")
            self.assertEqual(codex_modes[2], "disable-all")

            decisions = (worktree / "tmp/collaborations/jobs/wave-fallback/decisions.log").read_text(encoding="utf-8")
            self.assertIn("codex_mcp_fallback=force_disable_all_after_preflight", decisions)
            self.assertIn("merge_mcp_mode=disable-all", decisions)

    def test_run_kickoff_auto_preflight_retry_snapshots_first_attempt_artifacts(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-preflight-snapshot",
                changed,
                skip_preflight=False,
                max_attempts=1,
                mcp_mode="auto",
            )

            preflight_codex_calls = 0

            def run_lane_side_effect(spec, **kwargs):
                nonlocal preflight_codex_calls
                if spec.report_file.name == "preflight-codex.out":
                    preflight_codex_calls += 1
                    if preflight_codex_calls == 1:
                        spec.report_file.unlink(missing_ok=True)
                        spec.log_file.write_text("mcp startup failed\n", encoding="utf-8")
                        spec.exit_file.write_text("10\n", encoding="utf-8")
                        return 10
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                    return 0
                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            snapshot_dir = worktree / "tmp/collaborations/jobs/wave-preflight-snapshot/attempt-artifacts"
            self.assertEqual(
                (snapshot_dir / "preflight-codex.attempt1.exit").read_text(encoding="utf-8").strip(),
                "10",
            )
            self.assertIn(
                "mcp startup failed",
                (snapshot_dir / "preflight-codex.attempt1.log").read_text(encoding="utf-8"),
            )

    def test_run_kickoff_non_auto_preflight_future_exception_is_structured_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-preflight-future-exc",
                changed,
                skip_preflight=False,
                max_attempts=1,
                mcp_mode="disable-all",
            )

            def run_lane_side_effect(spec, **kwargs):
                if spec.report_file.name == "preflight-codex.out":
                    raise RuntimeError("boom")
                if spec.report_file.name == "preflight-claude.out":
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0
                self.fail("only preflight lanes should execute in this failure path")

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            job_dir = worktree / "tmp/collaborations/jobs/wave-preflight-future-exc"
            self.assertEqual((job_dir / "preflight-codex.exit").read_text(encoding="utf-8").strip(), "23")
            self.assertIn(
                "[preflight] lane future raised: boom",
                (job_dir / "preflight-codex.log").read_text(encoding="utf-8"),
            )

    def test_run_kickoff_disable_all_mode_fails_on_mcp_discovery_failed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-discovery-fail",
                changed,
                skip_preflight=False,
                max_attempts=1,
                mcp_mode="disable-all",
            )

            codex_preflight_calls = 0
            claude_preflight_calls = 0

            def run_lane_side_effect(spec, **kwargs):
                nonlocal codex_preflight_calls, claude_preflight_calls
                if spec.report_file.name == "preflight-codex.out":
                    codex_preflight_calls += 1
                    spec.report_file.unlink(missing_ok=True)
                    spec.log_file.write_text("[launch_lane] codex mcp list failed\n", encoding="utf-8")
                    spec.exit_file.write_text("20\n", encoding="utf-8")
                    return 20
                if spec.report_file.name == "preflight-claude.out":
                    claude_preflight_calls += 1
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0
                self.fail("Only preflight lanes should run in this failure case")

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            self.assertEqual(codex_preflight_calls, 1)
            self.assertEqual(claude_preflight_calls, 1)
            decisions = (worktree / "tmp/collaborations/jobs/wave-discovery-fail/decisions.log").read_text(encoding="utf-8")
            self.assertNotIn("codex_mcp_fallback=force_disable_all_after_preflight", decisions)

    def test_run_kickoff_auto_mode_fallback_applies_in_retry_loop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-retry-fallback",
                changed,
                skip_preflight=True,
                max_attempts=2,
                mcp_mode="auto",
            )

            codex_modes: list[str] = []
            codex_calls = 0

            def run_lane_side_effect(spec, **kwargs):
                nonlocal codex_calls
                if spec.lane == "codex":
                    codex_calls += 1
                    codex_modes.append(kwargs["mcp_mode"])
                    if codex_calls == 1:
                        spec.report_file.unlink(missing_ok=True)
                        spec.log_file.write_text("mcp startup failed\n", encoding="utf-8")
                        spec.exit_file.write_text("10\n", encoding="utf-8")
                        return 10
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0

                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                    return 0

                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(codex_modes, ["auto", "disable-all"])
            decisions = (worktree / "tmp/collaborations/jobs/wave-retry-fallback/decisions.log").read_text(
                encoding="utf-8"
            )
            self.assertIn("attempt=1 lane=codex reason=mcp_failure action=force_disable_all", decisions)

    def test_run_kickoff_retries_merge_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/contracts.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-merge-retry", changed, max_attempts=1, merge_max_attempts=2)

            merge_calls = 0

            def run_lane_side_effect(spec, **kwargs):
                nonlocal merge_calls
                if spec.lane == "merge":
                    merge_calls += 1
                    if merge_calls == 1:
                        spec.report_file.unlink(missing_ok=True)
                        spec.exit_file.write_text("11\n", encoding="utf-8")
                        return 11
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                    return 0

                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(merge_calls, 2)
            snapshot_exit = worktree / "tmp/collaborations/jobs/wave-merge-retry/attempt-artifacts/merge.attempt1.exit"
            self.assertTrue(snapshot_exit.exists())
            self.assertEqual(snapshot_exit.read_text(encoding="utf-8").strip(), "11")

    def test_run_kickoff_merge_lane_uses_empty_mcp_allow_under_disable_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-merge-mcp-allow",
                changed,
                max_attempts=1,
                merge_max_attempts=1,
                mcp_mode="allowlist",
                mcp_allow="notion",
            )

            merge_kwargs: dict[str, object] = {}

            def run_lane_side_effect(spec, **kwargs):
                nonlocal merge_kwargs
                if spec.lane == "merge":
                    merge_kwargs = kwargs
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                    return 0
                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(merge_kwargs.get("mcp_mode"), "disable-all")
            self.assertEqual(merge_kwargs.get("mcp_allow"), "")

    def test_run_kickoff_merge_lane_honors_merge_mcp_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-merge-mcp-override",
                changed,
                max_attempts=1,
                merge_max_attempts=1,
                mcp_mode="allowlist",
                mcp_allow="notion,computer-use",
                merge_mcp_mode="allowlist",
                merge_mcp_allow="notion,computer-use",
            )

            merge_kwargs: dict[str, object] = {}

            def run_lane_side_effect(spec, **kwargs):
                nonlocal merge_kwargs
                if spec.lane == "merge":
                    merge_kwargs = kwargs
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                    return 0
                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(merge_kwargs.get("mcp_mode"), "allowlist")
            self.assertEqual(merge_kwargs.get("mcp_allow"), "notion,computer-use")
            decisions = (
                worktree / "tmp/collaborations/jobs/wave-merge-mcp-override/decisions.log"
            ).read_text(encoding="utf-8")
            # Header-block request snapshot (written before any lane fires).
            self.assertIn("merge_mcp_mode_requested=allowlist", decisions)
            self.assertRegex(decisions, r"merge_mcp_allow_requested=['\"]notion,computer-use['\"]")
            # Effective merge-lane decision (written when the merge lane launches).
            self.assertIn("merge_mcp_mode=allowlist", decisions)
            self.assertRegex(decisions, r"merge_mcp_allow=['\"]notion,computer-use['\"]")
            metadata = json.loads(
                (worktree / "tmp/collaborations/jobs/wave-merge-mcp-override/metadata.json").read_text(
                    encoding="utf-8"
                )
            )
            self.assertEqual(metadata["merge_mcp_mode"], "allowlist")
            self.assertEqual(metadata["merge_mcp_allow"], "notion,computer-use")

    def test_run_kickoff_uses_configured_template_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("src/a.py\n", encoding="utf-8")
            templates = worktree / "templates.yaml"
            templates.write_text(
                (
                    "preflight_prompt: |\n"
                    "  PREFLIGHT_FROM_YAML\n"
                    "templates:\n"
                    "  review.custom: |\n"
                    "    CUSTOM_REVIEW provider=$provider_name wave=$wave scope=$scope\\n$changed_files_md\n"
                    "  merge.custom: |\n"
                    "    CUSTOM_MERGE codex=$lane_a_report_path claude=$lane_b_report_path integrated=$integrated_report_path\n"
                    "profiles:\n"
                    "  custom:\n"
                    "    review: review.custom\n"
                    "    merge: merge.custom\n"
                    "  default:\n"
                    "    review: review.custom\n"
                    "    merge: merge.custom\n"
                ),
                encoding="utf-8",
            )

            config = self._config(
                worktree,
                "wave-template-profile",
                changed,
                max_attempts=1,
                merge_max_attempts=1,
                template_config_path=templates,
                template_profile="custom",
            )

            seen_prompts: dict[str, str] = {}

            def fake_run_lane(spec, **kwargs):
                seen_prompts[spec.lane] = spec.prompt_file.read_text(encoding="utf-8")
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=fake_run_lane),
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.time.sleep", return_value=None),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertIn("CUSTOM_REVIEW provider=Codex", seen_prompts["codex"])
            self.assertIn("CUSTOM_REVIEW provider=Claude", seen_prompts["claude"])
            self.assertIn("src/a.py", seen_prompts["codex"])
            self.assertIn("CUSTOM_MERGE", seen_prompts["merge"])

    def test_run_kickoff_applies_template_variables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("src/a.py\n", encoding="utf-8")
            templates = worktree / "templates.yaml"
            templates.write_text(
                (
                    "preflight_prompt: ok\n"
                    "templates:\n"
                    "  review.default: 'R $provider_name $custom_note'\n"
                    "  merge.default: 'M $integrated_report_path $custom_note'\n"
                    "profiles:\n"
                    "  default:\n"
                    "    review: review.default\n"
                    "    merge: merge.default\n"
                ),
                encoding="utf-8",
            )
            config = self._config(
                worktree,
                "wave-template-vars",
                changed,
                max_attempts=1,
                merge_max_attempts=1,
                template_config_path=templates,
                template_variables={"custom_note": "NOTE"},
            )

            prompts: dict[str, str] = {}

            def fake_run_lane(spec, **kwargs):
                prompts[spec.lane] = spec.prompt_file.read_text(encoding="utf-8")
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=fake_run_lane),
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.time.sleep", return_value=None),
            ):
                rc = run_kickoff(config)
            self.assertEqual(rc, 0)
            self.assertIn("R Codex NOTE", prompts["codex"])
            self.assertIn("R Claude NOTE", prompts["claude"])
            self.assertIn("NOTE", prompts["merge"])

    _BACKLOG_FIXTURE = (
        "# Backlog\n\n## Correctness\n\n### tracked-entry-one\n\n"
        "- Severity: P2\n- Problem: an already tracked defect.\n"
        "- Risk: r.\n- Fix direction: f.\n"
    )

    def test_run_kickoff_backlog_path_injects_digest_into_all_prompts(self) -> None:
        """--backlog-path digests the durable backlog into lane AND merge prompts.

        The packaged review/merge templates render $known_backlog_md, so the
        digest line must appear in the codex, claude, and merge prompt files.
        A relative backlog path resolves against the kickoff worktree.
        """
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            (worktree / "BACKLOG.md").write_text(self._BACKLOG_FIXTURE, encoding="utf-8")
            changed = worktree / "changed.txt"
            changed.write_text("some/file.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-backlog",
                changed,
                max_attempts=1,
                merge_max_attempts=1,
                backlog_path=Path("BACKLOG.md"),
            )

            prompts: dict[str, str] = {}

            def fake_run_lane(spec, **kwargs):
                prompts[spec.lane] = spec.prompt_file.read_text(encoding="utf-8")
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=fake_run_lane),
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.time.sleep", return_value=None),
            ):
                rc = run_kickoff(config)
            self.assertEqual(rc, 0)
            digest_line = "- tracked-entry-one [P2] -- an already tracked defect."
            for lane in ("codex", "claude", "merge"):
                self.assertIn(digest_line, prompts[lane])

            # Provenance: the resolved backlog path lands in metadata.json.
            metadata = json.loads(
                (worktree / "tmp/collaborations/jobs/wave-backlog/metadata.json").read_text(encoding="utf-8")
            )
            self.assertEqual(metadata["backlog_path"], str((worktree / "BACKLOG.md").resolve()))

    def test_run_kickoff_backlog_path_missing_fails_fast(self) -> None:
        """A missing backlog path raises before any worktree creation or dispatch."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("some/file.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-backlog-missing",
                changed,
                review_worktree="auto",
                backlog_path=Path("ABSENT.md"),
            )
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow.run_lane") as run_lane_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    run_kickoff(config)
            self.assertIn("backlog path not found", str(ctx.exception))
            create_mock.assert_not_called()
            run_lane_mock.assert_not_called()

    def test_run_kickoff_non_utf8_backlog_reports_backlog_unreadable(self) -> None:
        """A non-UTF-8 backlog takes the backlog_unreadable path, not a traceback."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            (worktree / "BACKLOG.md").write_bytes(b"\xff\xfe not utf-8 \xff")
            changed = worktree / "changed.txt"
            changed.write_text("some/file.py\n", encoding="utf-8")
            config = self._config(
                worktree,
                "wave-backlog-decode",
                changed,
                backlog_path=Path("BACKLOG.md"),
            )
            out = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow.run_lane") as run_lane_mock,
                redirect_stdout(out),
            ):
                rc = run_kickoff(config)
            self.assertEqual(rc, 1)
            self.assertIn("blocker=backlog_unreadable", out.getvalue())
            run_lane_mock.assert_not_called()

    def test_run_kickoff_backlog_path_resolves_against_origin_worktree(self) -> None:
        """A relative --backlog-path resolves against the ORIGIN worktree, not the review worktree.

        The review worktree is detached at HEAD and may not contain the (possibly
        dirty) backlog file; the durable backlog lives in the origin repo.
        """
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            (origin / "BACKLOG.md").write_text(self._BACKLOG_FIXTURE, encoding="utf-8")
            changed = origin / "changed.txt"
            changed.write_text("some/file.py\n", encoding="utf-8")
            config = self._config(
                origin,
                "wave-backlog-origin",
                changed,
                review_worktree="auto",
                backlog_path=Path("BACKLOG.md"),
            )

            inner_backlog_path: list[Path | None] = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                # Deliberately NO BACKLOG.md in the review worktree.
                return wt_path

            def fake_inner(cfg):
                inner_backlog_path[0] = cfg.backlog_path
                return 0

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree"),
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            resolved = inner_backlog_path[0]
            assert resolved is not None
            self.assertEqual(resolved, (origin / "BACKLOG.md").resolve())
            self.assertTrue(resolved.is_absolute())

    def test_run_kickoff_single_lane_normalizes_integrated_headings(self) -> None:
        """When only one review lane succeeds the integrated report must use merge headings."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-single-lane", changed, max_attempts=1, merge_max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "codex":
                    # Codex fails — no report produced
                    spec.report_file.unlink(missing_ok=True)
                    spec.exit_file.write_text("11\n", encoding="utf-8")
                    return 11
                if spec.lane == "claude":
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0
                self.fail("merge lane should not execute in single-lane path")

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                out = io.StringIO()
                with redirect_stdout(out):
                    rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertIn("single-lane result (claude only)", out.getvalue())

            integrated = (worktree / "tmp/reviews/wave-single-lane-integrated.md").read_text(encoding="utf-8")
            self.assertIn("## Integrated Findings", integrated)
            self.assertNotIn("\n## Findings\n", integrated)
            self.assertIn("## Explicit Disagreements", integrated)
            self.assertIn("## Cross-lane confidence notes", integrated)
            self.assertIn("claude only", integrated)
            self.assertIn("## Recommended fix order", integrated)
            self.assertIn("## Out-of-Scope Findings (Backlog)", integrated)
            self.assertIn("## Known Backlog Issues", integrated)
            self.assertIn("## Single-Lane Degradation Notice", integrated)

    def test_run_status_reports_merge_skipped_after_degraded_single_lane(self) -> None:
        """run_status must agree with result.json / attempts.tsv: merge is skipped, not succeeded.

        Root cause this guards against: classify_failure_reason used to see
        merge.exit=0 + a ready integrated report and return "success", so
        `bin/multi-agent-review status` would print merge: status=succeeded
        even though the merge lane never ran. A self-describing merge.skipped
        marker file now makes all three surfaces agree.
        """
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("libs/multi_agent_review/workflow.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-status-skip", changed, max_attempts=1, merge_max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "codex":
                    spec.report_file.unlink(missing_ok=True)
                    spec.exit_file.write_text("11\n", encoding="utf-8")
                    return 11
                if spec.lane == "claude":
                    self._mark_success(spec.report_file, spec.exit_file)
                    return 0
                self.fail("merge lane should not execute")

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                self.assertEqual(run_kickoff(config), 0)

                status_out = io.StringIO()
                with redirect_stdout(status_out):
                    from multi_agent_review.workflow import run_status

                    run_status(wave="wave-status-skip", worktree=worktree)

            printed = status_out.getvalue()
            merge_line = next(line for line in printed.splitlines() if line.startswith("merge:"))
            self.assertIn("status=skipped", merge_line)
            self.assertIn("reason=skipped", merge_line)

    def test_normalize_single_lane_report_is_idempotent(self) -> None:
        """Running the normalizer twice must not duplicate sections or double-rename headings."""
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.md"
            report.write_text(REVIEW_OK, encoding="utf-8")
            _normalize_single_lane_report(report, "claude")
            first_pass = report.read_text(encoding="utf-8")
            _normalize_single_lane_report(report, "claude")
            second_pass = report.read_text(encoding="utf-8")
            self.assertEqual(first_pass, second_pass)

    def test_normalize_single_lane_report_validates_merge_contract(self) -> None:
        """After normalization the single-lane report must pass the merge contract."""
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.md"
            report.write_text(REVIEW_OK, encoding="utf-8")
            _normalize_single_lane_report(report, "codex")
            valid, reason = validate_report_contract_with_reason(report, "merge")
            self.assertTrue(valid, msg=f"Normalized report failed merge contract: {reason}")

    def test_normalize_single_lane_report_emits_backlog_heading_and_degradation_notice(self) -> None:
        """A degraded single-lane report must be structurally canonical: it must carry
        the ``## Out-of-Scope Findings (Backlog)`` heading (with the exact ``None``
        sentinel, since no classification pass ran) and an explicit degradation notice
        stating it has no cross-lane dedup and no per-finding scope classification."""
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.md"
            report.write_text(REVIEW_OK, encoding="utf-8")
            _normalize_single_lane_report(report, "claude")
            text = report.read_text(encoding="utf-8")

            # Out-of-scope keeps the canonical empty sentinel; the known
            # section must NOT claim "checked and nothing matched" -- no
            # classification pass ran, so it carries a Not checked sentinel.
            self.assertIn("## Out-of-Scope Findings (Backlog)\nNone\n", text)
            self.assertIn(
                "## Known Backlog Issues\nNot checked (no backlog provided)\n", text
            )

            # Degradation notice present and explicit about the two missing
            # merge-pass properties the finding cares about, and about the
            # backlog sections reflecting construction, not verification.
            self.assertIn("## Single-Lane Degradation Notice", text)
            self.assertIn("no cross-lane deduplication", text)
            self.assertIn("no per-finding", text)
            self.assertIn("empty by construction, not by verification", text)
            self.assertIn("claude only", text)

    def test_normalize_single_lane_report_backlog_provided_sentinel(self) -> None:
        """With a backlog provided, the degraded sentinel must still say Not checked."""
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.md"
            report.write_text(REVIEW_OK, encoding="utf-8")
            _normalize_single_lane_report(report, "codex", backlog_provided=True)
            text = report.read_text(encoding="utf-8")
            self.assertIn(
                "## Known Backlog Issues\n"
                "Not checked (single-lane degradation; backlog matching did not run)\n",
                text,
            )

    def test_normalize_single_lane_report_backlog_and_notice_are_idempotent(self) -> None:
        """Re-running the normalizer must not duplicate the backlog heading or notice."""
        with tempfile.TemporaryDirectory() as td:
            report = Path(td) / "report.md"
            report.write_text(REVIEW_OK, encoding="utf-8")
            _normalize_single_lane_report(report, "codex")
            _normalize_single_lane_report(report, "codex")
            text = report.read_text(encoding="utf-8")
            self.assertEqual(text.count("## Out-of-Scope Findings (Backlog)"), 1)
            self.assertEqual(text.count("## Known Backlog Issues"), 1)
            self.assertEqual(text.count("## Single-Lane Degradation Notice"), 1)


class WorkflowDiagnosticsTests(unittest.TestCase):
    def test_run_status_emits_lane_summaries(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "diag-wave"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (reviews_dir / f"{wave}-codex.md").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "codex.log").write_text("", encoding="utf-8")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_status(wave=wave, worktree=root)
            self.assertEqual(rc, 0)
            rendered = out.getvalue()
            self.assertIn("wave=diag-wave", rendered)
            self.assertIn("codex: status=succeeded", rendered)

    def test_run_status_and_debug_emit_preflight_summaries_when_present(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "diag-preflight"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (job_dir / "preflight-codex.out").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "preflight-codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "preflight-codex.log").write_text("", encoding="utf-8")
            (job_dir / "preflight-claude.out").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "preflight-claude.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "preflight-claude.log").write_text("", encoding="utf-8")
            (job_dir / "preflight-claude.stream.jsonl").write_text('{"type":"result","result":"ok"}\n', encoding="utf-8")

            out_status = io.StringIO()
            with redirect_stdout(out_status):
                rc_status = run_status(wave=wave, worktree=root)
            self.assertEqual(rc_status, 0)
            self.assertIn("preflight-codex: status=succeeded", out_status.getvalue())
            self.assertIn("preflight-claude: status=succeeded", out_status.getvalue())

            out_debug = io.StringIO()
            with redirect_stdout(out_debug):
                rc_debug = run_debug(wave=wave, worktree=root, lane="codex")
            self.assertEqual(rc_debug, 0)
            self.assertIn("lane=preflight-codex", out_debug.getvalue())

    def test_run_debug_missing_exit_with_report_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "debug-wave"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (reviews_dir / f"{wave}-codex.md").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "codex.log").write_text("done but missing marker\n", encoding="utf-8")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_debug(wave=wave, worktree=root, lane="codex")
            self.assertEqual(rc, 0)
            rendered = out.getvalue()
            self.assertIn("reason=missing_exit_marker_with_report", rendered)
            self.assertIn("Report is ready but exit marker is missing", rendered)

    def test_run_debug_unknown_failure_has_explicit_recommendation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "debug-unknown"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (reviews_dir / f"{wave}-codex.md").write_text("placeholder", encoding="utf-8")
            (job_dir / "codex.exit").write_text("99\n", encoding="utf-8")
            (job_dir / "codex.log").write_text("mystery failure\n", encoding="utf-8")

            out = io.StringIO()
            with redirect_stdout(out):
                rc = run_debug(wave=wave, worktree=root, lane="codex")
            self.assertEqual(rc, 0)
            rendered = out.getvalue()
            self.assertIn("reason=unknown_failure", rendered)
            self.assertIn("Failure reason was unknown", rendered)

    def test_status_and_debug_surface_provider_exit_sidecar(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "diag-provider-exit"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (reviews_dir / f"{wave}-codex.md").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "codex.provider_exit").write_text("42\n", encoding="utf-8")
            (job_dir / "codex.log").write_text("", encoding="utf-8")

            out_status = io.StringIO()
            with redirect_stdout(out_status):
                rc_status = run_status(wave=wave, worktree=root)
            self.assertEqual(rc_status, 0)
            self.assertIn("provider_exit=42", out_status.getvalue())

            out_debug = io.StringIO()
            with redirect_stdout(out_debug):
                rc_debug = run_debug(wave=wave, worktree=root, lane="codex")
            self.assertEqual(rc_debug, 0)
            self.assertIn("provider_exit=42", out_debug.getvalue())

    def test_status_and_debug_surface_mutation_guard_state(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            wave = "diag-guard"
            job_dir = root / "tmp" / "collaborations" / "jobs" / wave
            reviews_dir = root / "tmp" / "reviews"
            job_dir.mkdir(parents=True, exist_ok=True)
            reviews_dir.mkdir(parents=True, exist_ok=True)

            (reviews_dir / f"{wave}-codex.md").write_text(REVIEW_OK, encoding="utf-8")
            (job_dir / "codex.exit").write_text("0\n", encoding="utf-8")
            (job_dir / "codex.log").write_text(
                "[launch_lane] worktree fingerprint unavailable; mutation detection guard is disabled for this run\n",
                encoding="utf-8",
            )

            out_status = io.StringIO()
            with redirect_stdout(out_status):
                rc_status = run_status(wave=wave, worktree=root)
            self.assertEqual(rc_status, 0)
            self.assertIn("mutation_guard=disabled", out_status.getvalue())

            out_debug = io.StringIO()
            with redirect_stdout(out_debug):
                rc_debug = run_debug(wave=wave, worktree=root, lane="codex")
            self.assertEqual(rc_debug, 0)
            self.assertIn("mutation_guard=disabled", out_debug.getvalue())

    def test_recommendation_mapping_covers_all_documented_reasons(self) -> None:
        reasons = [
            "success",
            "in_progress",
            "missing_exit_marker_with_report",
            "no_exit_marker",
            "lane_timeout",
            "lane_stalled_no_output",
            "stream_limit_exceeded",
            "mcp_failure",
            "mcp_discovery_failed",
            "lane_config_error",
            "cli_missing_or_bad_path",
            "lane_launch_os_error",
            "lane_runtime_error",
            "no_result_event",
            "result_extraction_failed",
            "missing_report",
            "report_contract_failed",
            "worktree_modified",
            "unknown_failure",
        ]
        default_message = "Inspect lane log tail and rerun with increased diagnostics."
        for reason in reasons:
            self.assertNotEqual(recommendation_for_reason(reason), default_message, msg=reason)


class ResolveWorktreeRootTests(unittest.TestCase):
    """Tests for _resolve_worktree_root config resolution."""

    @staticmethod
    def _write_new_config(origin: Path, data: dict) -> None:
        config_dir = origin / ".multi-agent-review"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")

    @staticmethod
    def _write_legacy_config(origin: Path, data: dict) -> None:
        config_dir = origin / "config"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "review-config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_no_config_returns_default(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())

    def test_new_config_with_worktree_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(origin, {"config_version": 2, "worktree_root": "custom/wt-dir"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / "custom" / "wt-dir").resolve())
            # The new location must not emit the legacy deprecation notice.
            self.assertNotIn("DEPRECATION", stderr.getvalue())

    def test_legacy_config_with_worktree_root_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_legacy_config(origin, {"worktree_root": "custom/wt-dir"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / "custom" / "wt-dir").resolve())
            self.assertIn("DEPRECATION", stderr.getvalue())

    def test_legacy_warning_suppressed_when_warn_legacy_false(self) -> None:
        """warn_legacy=False silences the deprecation notice for a per-kickoff
        resolve that follows the caller's single up-front warning."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_legacy_config(origin, {"worktree_root": "custom/wt-dir"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                result = _resolve_worktree_root(origin, warn_legacy=False)
            self.assertEqual(result, (origin / "custom" / "wt-dir").resolve())
            self.assertNotIn("DEPRECATION", stderr.getvalue())

    def test_new_config_wins_over_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(origin, {"config_version": 2, "worktree_root": "new/wt"})
            self._write_legacy_config(origin, {"worktree_root": "legacy/wt"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / "new" / "wt").resolve())
            # New location wins, so the legacy file is never read or warned about.
            self.assertNotIn("DEPRECATION", stderr.getvalue())

    def test_malformed_json_current_location_propagates(self) -> None:
        """A current-location config that will not parse is a schema error and
        propagates (like a bad config_version) rather than degrading to the
        default root -- so cleanup/enumeration fail loudly instead of quietly
        using the wrong root."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            config_dir = origin / ".multi-agent-review"
            config_dir.mkdir()
            (config_dir / "config.json").write_text("{not valid json", encoding="utf-8")
            with self.assertRaises(ReviewConfigError):
                _resolve_worktree_root(origin)

    def test_malformed_json_legacy_location_falls_back_to_default(self) -> None:
        """The versionless legacy location is degradable: an unparseable legacy
        config warns and falls back to the default root."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            config_dir = origin / "config"
            config_dir.mkdir()
            (config_dir / "review-config.json").write_text("{not valid json", encoding="utf-8")
            with self.assertLogs("multi_agent_review.workflow", level="WARNING") as cm:
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())
            self.assertTrue(any("malformed" in msg for msg in cm.output))

    def test_non_string_worktree_root_falls_back(self) -> None:
        # A hand-edited truthy non-string (e.g. `5`) previously crashed with a
        # TypeError; it must now warn and fall back.
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(origin, {"config_version": 2, "worktree_root": 5})
            with self.assertLogs("multi_agent_review.workflow", level="WARNING") as cm:
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())
            self.assertTrue(any("worktree_root" in msg for msg in cm.output))

    def test_empty_worktree_root_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(origin, {"config_version": 2, "worktree_root": "   "})
            with self.assertLogs("multi_agent_review.workflow", level="WARNING"):
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())

    def test_absolute_worktree_root_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(origin, {"config_version": 2, "worktree_root": "/tmp/evil"})
            with self.assertLogs("multi_agent_review.workflow", level="WARNING") as cm:
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())
            self.assertTrue(any("absolute" in msg for msg in cm.output))

    def test_escaping_worktree_root_falls_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_new_config(
                origin, {"config_version": 2, "worktree_root": "../outside"}
            )
            with self.assertLogs("multi_agent_review.workflow", level="WARNING") as cm:
                result = _resolve_worktree_root(origin)
            self.assertEqual(result, (origin / ".review-worktrees").resolve())
            self.assertTrue(any("escapes" in msg for msg in cm.output))


class ReviewWorktreeHelperTests(unittest.TestCase):
    """Tests for the review-worktree creation, artifact copy-back, and cleanup helpers."""

    def test_create_review_worktree_calls_git_worktree_add(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            with mock.patch("multi_agent_review.workflow.subprocess.run") as run_mock:
                run_mock.return_value = mock.Mock(returncode=0)
                result = _create_review_worktree(origin, "test-wave")

            expected_path = (origin / ".review-worktrees").resolve() / "review-test-wave"
            self.assertEqual(result, expected_path)
            run_mock.assert_called_once_with(
                ["git", "-C", str(origin), "worktree", "add", str(expected_path), "HEAD", "--detach"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
            # Parent directory should have been created
            self.assertTrue(expected_path.parent.exists())

    def test_create_review_worktree_wraps_git_failure_in_runtime_error(self) -> None:
        """A failing ``git worktree add`` becomes a RuntimeError carrying the git
        detail (exit code + streams), so the CLI maps it to the structured
        kickoff-failed path instead of leaking a bare CalledProcessError."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            exc = subprocess.CalledProcessError(
                128, ["git", "worktree", "add"], output=b"", stderr=b"fatal: not a valid ref: HEAD"
            )
            with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=exc):
                with self.assertRaises(RuntimeError) as ctx:
                    _create_review_worktree(origin, "test-wave")
            message = str(ctx.exception)
            self.assertIn("unable to create review worktree at", message)
            self.assertIn("exit 128", message)
            self.assertIn("fatal: not a valid ref: HEAD", message)

    def test_remove_review_worktree_calls_git_worktree_remove(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            wt_path = origin / ".review-worktrees" / "review-w1"
            wt_path.mkdir(parents=True, exist_ok=True)

            with mock.patch("multi_agent_review.workflow.subprocess.run") as run_mock:
                run_mock.return_value = mock.Mock(returncode=0)
                _remove_review_worktree(origin, wt_path)

            run_mock.assert_called_once_with(
                ["git", "-C", str(origin), "worktree", "remove", "--force", str(wt_path)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )

    def test_remove_review_worktree_falls_back_to_rmtree_on_git_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            wt_path = origin / ".review-worktrees" / "review-w2"
            wt_path.mkdir(parents=True, exist_ok=True)
            (wt_path / "marker.txt").write_text("exists", encoding="utf-8")

            call_count = 0

            def side_effect(cmd, **kwargs):
                nonlocal call_count
                call_count += 1
                if call_count == 1:
                    raise subprocess.CalledProcessError(1, cmd)
                return mock.Mock(returncode=0)

            with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=side_effect):
                _remove_review_worktree(origin, wt_path)

            # The fallback rmtree should have removed the directory
            self.assertFalse(wt_path.exists())

    def test_copy_review_artifacts_copies_job_dir_and_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src-wt"
            dst = Path(td) / "dst-wt"
            wave = "wave-copy"

            src_job = src / "tmp" / "collaborations" / "jobs" / wave
            src_job.mkdir(parents=True, exist_ok=True)
            (src_job / "metadata.json").write_text('{"wave":"copy"}', encoding="utf-8")
            (src_job / "attempts.tsv").write_text("header\n", encoding="utf-8")

            src_reviews = src / "tmp" / "reviews"
            src_reviews.mkdir(parents=True, exist_ok=True)
            (src_reviews / f"{wave}-codex.md").write_text("codex report", encoding="utf-8")
            (src_reviews / f"{wave}-claude.md").write_text("claude report", encoding="utf-8")
            (src_reviews / f"{wave}-integrated.md").write_text("integrated", encoding="utf-8")
            # Unrelated file should NOT be copied
            (src_reviews / "other-wave-codex.md").write_text("other", encoding="utf-8")

            copied = _copy_review_artifacts(src_worktree=src, dst_worktree=dst, wave=wave)

            self.assertEqual(len(copied), 4)  # 1 job dir + 3 reports
            dst_job = dst / "tmp" / "collaborations" / "jobs" / wave
            self.assertTrue(dst_job.exists())
            self.assertEqual(
                (dst_job / "metadata.json").read_text(encoding="utf-8"), '{"wave":"copy"}'
            )
            dst_reviews = dst / "tmp" / "reviews"
            self.assertEqual(
                (dst_reviews / f"{wave}-codex.md").read_text(encoding="utf-8"), "codex report"
            )
            self.assertEqual(
                (dst_reviews / f"{wave}-claude.md").read_text(encoding="utf-8"), "claude report"
            )
            self.assertEqual(
                (dst_reviews / f"{wave}-integrated.md").read_text(encoding="utf-8"), "integrated"
            )
            # Unrelated wave report should not exist in dst
            self.assertFalse((dst_reviews / "other-wave-codex.md").exists())

    def test_copy_review_artifacts_handles_no_artifacts_gracefully(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "empty-src"
            dst = Path(td) / "empty-dst"
            src.mkdir()
            dst.mkdir()
            copied = _copy_review_artifacts(src_worktree=src, dst_worktree=dst, wave="no-such")
            self.assertEqual(copied, [])

    def test_copy_review_artifacts_overwrites_existing_job_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            wave = "wave-overwrite"

            src_job = src / "tmp" / "collaborations" / "jobs" / wave
            src_job.mkdir(parents=True, exist_ok=True)
            (src_job / "new.txt").write_text("new", encoding="utf-8")

            dst_job = dst / "tmp" / "collaborations" / "jobs" / wave
            dst_job.mkdir(parents=True, exist_ok=True)
            (dst_job / "old.txt").write_text("old", encoding="utf-8")

            _copy_review_artifacts(src_worktree=src, dst_worktree=dst, wave=wave)

            self.assertTrue((dst_job / "new.txt").exists())
            self.assertFalse((dst_job / "old.txt").exists())

    def test_copy_review_artifacts_copies_wave_directory(self) -> None:
        """The per-wave directory (tmp/reviews/<wave>/) is copied back, replacing stale copies."""
        with tempfile.TemporaryDirectory() as td:
            src = Path(td) / "src"
            dst = Path(td) / "dst"
            wave = "wave-dir"

            src_wave_dir = src / "tmp" / "reviews" / wave
            (src_wave_dir / "nested").mkdir(parents=True, exist_ok=True)
            (src_wave_dir / "context-seed.md").write_text("seed", encoding="utf-8")
            (src_wave_dir / "nested" / "fix-report.md").write_text("fixes", encoding="utf-8")
            # Sibling wave directory must not be copied
            other_wave_dir = src / "tmp" / "reviews" / "other-wave"
            other_wave_dir.mkdir(parents=True, exist_ok=True)
            (other_wave_dir / "context-seed.md").write_text("other", encoding="utf-8")

            dst_wave_dir = dst / "tmp" / "reviews" / wave
            dst_wave_dir.mkdir(parents=True, exist_ok=True)
            (dst_wave_dir / "stale.md").write_text("stale", encoding="utf-8")

            copied = _copy_review_artifacts(src_worktree=src, dst_worktree=dst, wave=wave)

            self.assertIn(dst_wave_dir, copied)
            self.assertEqual((dst_wave_dir / "context-seed.md").read_text(encoding="utf-8"), "seed")
            self.assertEqual(
                (dst_wave_dir / "nested" / "fix-report.md").read_text(encoding="utf-8"), "fixes"
            )
            self.assertFalse((dst_wave_dir / "stale.md").exists())
            self.assertFalse((dst / "tmp" / "reviews" / "other-wave").exists())


class ReviewWorktreeKickoffTests(KickoffTestMixin, unittest.TestCase):
    """Integration-level tests for --review-worktree through run_kickoff."""

    def test_kickoff_auto_worktree_creates_runs_and_cleans_up(self) -> None:
        """auto mode: creates worktree, runs review, copies artifacts back, removes worktree."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("some/file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-auto-wt", changed, review_worktree="auto")

            created_wt_path = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                created_wt_path[0] = wt_path
                return wt_path

            def fake_inner(cfg):
                # Simulate a successful review by writing artifacts in the temp worktree
                wt = cfg.worktree
                job_dir = wt / "tmp" / "collaborations" / "jobs" / cfg.wave
                job_dir.mkdir(parents=True, exist_ok=True)
                (job_dir / "metadata.json").write_text("{}", encoding="utf-8")
                reviews_dir = wt / "tmp" / "reviews"
                reviews_dir.mkdir(parents=True, exist_ok=True)
                (reviews_dir / f"{cfg.wave}-codex.md").write_text("codex", encoding="utf-8")
                (reviews_dir / f"{cfg.wave}-integrated.md").write_text("merged", encoding="utf-8")
                return 0

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create) as create_mock,
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            create_mock.assert_called_once_with(origin, "wave-auto-wt", wt_root=mock.ANY)
            remove_mock.assert_called_once_with(origin, created_wt_path[0])

            # Artifacts should have been copied back to origin
            self.assertTrue(
                (origin / "tmp" / "collaborations" / "jobs" / "wave-auto-wt" / "metadata.json").exists()
            )
            self.assertEqual(
                (origin / "tmp" / "reviews" / "wave-auto-wt-codex.md").read_text(encoding="utf-8"),
                "codex",
            )

    def test_kickoff_auto_worktree_preserved_on_failure(self) -> None:
        """When the inner kickoff fails, the temp worktree is preserved for diagnosis."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-fail-wt", changed, review_worktree="auto")

            created_wt_path = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                created_wt_path[0] = wt_path
                return wt_path

            def fake_inner(cfg):
                # Simulate failure; also write a partial artifact to verify copy-back
                wt = cfg.worktree
                reviews_dir = wt / "tmp" / "reviews"
                reviews_dir.mkdir(parents=True, exist_ok=True)
                (reviews_dir / f"{cfg.wave}-codex.md").write_text("partial", encoding="utf-8")
                return 1

            stdout = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(stdout),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            remove_mock.assert_not_called()
            self.assertIn(
                f"[kickoff] review_worktree_preserved={created_wt_path[0]}", stdout.getvalue()
            )
            # Even on failure, partial artifacts should be copied back
            self.assertEqual(
                (origin / "tmp" / "reviews" / "wave-fail-wt-codex.md").read_text(encoding="utf-8"),
                "partial",
            )

    def test_kickoff_auto_worktree_preserved_on_exception(self) -> None:
        """If the inner kickoff raises, the temp worktree is preserved for diagnosis."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-exc-wt", changed, review_worktree="auto")

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                return wt_path

            stdout = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=RuntimeError("boom")),
                redirect_stdout(stdout),
            ):
                with self.assertRaises(RuntimeError, msg="boom"):
                    run_kickoff(config)

            remove_mock.assert_not_called()
            self.assertIn("[kickoff] review_worktree_preserved=", stdout.getvalue())

    def test_kickoff_auto_worktree_preserved_on_propagation_failure(self) -> None:
        """A snapshot/restore failure preserves the auto worktree and prints its path.

        Propagation now runs inside the preserve/copy try/finally, so a
        RuntimeError from _propagate_uncommitted_state must not leak the
        auto-created worktree without a diagnostic path.
        """
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-prop-fail", changed, review_worktree="auto")

            created_wt_path = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                created_wt_path[0] = wt_path
                return wt_path

            stdout = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch(
                    "multi_agent_review.workflow._propagate_uncommitted_state",
                    side_effect=RuntimeError("snapshot boom"),
                ),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner") as inner_mock,
                redirect_stdout(stdout),
            ):
                with self.assertRaises(RuntimeError):
                    run_kickoff(config)

            # Inner kickoff never ran; the worktree is preserved, not removed.
            inner_mock.assert_not_called()
            remove_mock.assert_not_called()
            self.assertIn(
                f"[kickoff] review_worktree_preserved={created_wt_path[0]}", stdout.getvalue()
            )

    def test_kickoff_explicit_worktree_path_does_not_create_or_remove(self) -> None:
        """When an explicit path is provided, no auto-create or auto-remove occurs."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            origin.mkdir()
            (origin / ".git").mkdir()
            explicit_wt = Path(td) / "explicit-wt"
            explicit_wt.mkdir()
            (explicit_wt / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-explicit", changed, review_worktree=str(explicit_wt))

            def fake_inner(cfg):
                # Verify that the inner config uses the explicit worktree
                self.assertEqual(cfg.worktree, explicit_wt.resolve())
                wt = cfg.worktree
                reviews_dir = wt / "tmp" / "reviews"
                reviews_dir.mkdir(parents=True, exist_ok=True)
                (reviews_dir / f"{cfg.wave}-codex.md").write_text("explicit", encoding="utf-8")
                return 0

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            create_mock.assert_not_called()
            remove_mock.assert_not_called()
            # Artifacts should still be copied back to origin
            self.assertEqual(
                (origin / "tmp" / "reviews" / "wave-explicit-codex.md").read_text(encoding="utf-8"),
                "explicit",
            )

    def test_kickoff_no_review_worktree_runs_directly(self) -> None:
        """Default (None) goes straight to _run_kickoff_inner without worktree management."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir()
            changed = worktree / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-direct", changed)

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", return_value=0) as inner_mock,
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            create_mock.assert_not_called()
            remove_mock.assert_not_called()
            inner_mock.assert_called_once_with(config)

    def test_materialize_files_path_propagates_union(self) -> None:
        """--materialize-files-path widens the propagated set to the union (changed first)."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            materialize = origin / "union.txt"
            materialize.write_text("a.py\nb.py\nc.py\n", encoding="utf-8")
            config = self._config(
                origin,
                "wave-materialize",
                None,
                review_worktree="auto",
                changed_files_inline=["a.py", "b.py"],
                materialize_files_path=materialize,
            )

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                return wt_path

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree"),
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state") as propagate_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", return_value=0),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            propagate_mock.assert_called_once()
            passed_files = propagate_mock.call_args.args[2]
            # Changed files first, then materialize-only files, deduped in order.
            self.assertEqual(passed_files, ["a.py", "b.py", "c.py"])

    def test_materialize_files_path_unset_propagates_changed_only(self) -> None:
        """Without the flag, only the changed files are propagated (byte-identical to before)."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            config = self._config(
                origin,
                "wave-no-materialize",
                None,
                review_worktree="auto",
                changed_files_inline=["a.py", "b.py"],
            )

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                return wt_path

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree"),
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state") as propagate_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", return_value=0),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            propagate_mock.assert_called_once()
            self.assertEqual(propagate_mock.call_args.args[2], ["a.py", "b.py"])

    def test_materialize_files_path_nonexistent_fails_fast(self) -> None:
        """A missing --materialize-files-path fails before any review worktree is created.

        The read happens before _create_review_worktree, so a bad path raises with
        nothing created and nothing to leak (not even a preserved worktree).
        """
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            missing = origin / "does-not-exist.txt"
            config = self._config(
                origin,
                "wave-materialize-missing",
                None,
                review_worktree="auto",
                changed_files_inline=["a.py"],
                materialize_files_path=missing,
            )

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state") as propagate_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", return_value=0) as inner_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    run_kickoff(config)

            self.assertIn("unable to read --materialize-files-path", str(ctx.exception))
            self.assertIn(str(missing), str(ctx.exception))
            # Fail fast: no worktree created, nothing to preserve, no inner run.
            create_mock.assert_not_called()
            remove_mock.assert_not_called()
            propagate_mock.assert_not_called()
            inner_mock.assert_not_called()

    def test_materialize_files_path_unreadable_fails_fast(self) -> None:
        """An unreadable --materialize-files-path fails before any review worktree is created."""
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("chmod 000 does not block reads when running as root")
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            unreadable = origin / "union.txt"
            unreadable.write_text("a.py\n", encoding="utf-8")
            unreadable.chmod(0o000)
            config = self._config(
                origin,
                "wave-materialize-unreadable",
                None,
                review_worktree="auto",
                changed_files_inline=["a.py"],
                materialize_files_path=unreadable,
            )

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._remove_review_worktree") as remove_mock,
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state") as propagate_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", return_value=0) as inner_mock,
            ):
                with self.assertRaises(RuntimeError) as ctx:
                    run_kickoff(config)

            self.assertIn("unable to read --materialize-files-path", str(ctx.exception))
            self.assertIn(str(unreadable), str(ctx.exception))
            # Fail fast: no worktree created, nothing to preserve, no inner run.
            create_mock.assert_not_called()
            remove_mock.assert_not_called()
            propagate_mock.assert_not_called()
            inner_mock.assert_not_called()

    def test_review_worktree_unsafe_changed_files_path_emits_structured_result(self) -> None:
        """In review-worktree mode an unsafe --changed-files-path emits the same
        structured changed_files_unsafe result as the non-worktree path -- to the
        origin job dir, before any worktree is created -- and re-raises for the
        CLI's exit-2 mapping."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("/etc/passwd\n", encoding="utf-8")  # absolute -> unsafe
            config = self._config(origin, "wave-wt-unsafe", changed, review_worktree="auto")

            out = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner") as inner_mock,
                redirect_stdout(out),
            ):
                with self.assertRaises(ChangedFilesInputError):
                    run_kickoff(config)

            self.assertIn("[kickoff] blocker=changed_files_unsafe", out.getvalue())
            # Fail fast before worktree creation / inner run.
            create_mock.assert_not_called()
            inner_mock.assert_not_called()
            result_path = origin / "tmp" / "collaborations" / "jobs" / "wave-wt-unsafe" / "result.json"
            self.assertTrue(result_path.exists())
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["blocker"], "changed_files_unsafe")

    def test_review_worktree_unsafe_materialize_path_emits_structured_result(self) -> None:
        """In review-worktree mode an unsafe --materialize-files-path emits the
        structured changed_files_unsafe result (the inner run never re-reads it,
        so this is the only place the artifact can come from) and re-raises."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            materialize = origin / "union.txt"
            materialize.write_text("../outside.py\n", encoding="utf-8")  # traversal -> unsafe
            config = self._config(
                origin,
                "wave-wt-mat-unsafe",
                None,
                review_worktree="auto",
                changed_files_inline=["a.py"],
                materialize_files_path=materialize,
            )

            out = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree") as create_mock,
                mock.patch("multi_agent_review.workflow._run_kickoff_inner") as inner_mock,
                redirect_stdout(out),
            ):
                with self.assertRaises(ChangedFilesInputError):
                    run_kickoff(config)

            self.assertIn("[kickoff] blocker=changed_files_unsafe", out.getvalue())
            create_mock.assert_not_called()
            inner_mock.assert_not_called()
            result_path = origin / "tmp" / "collaborations" / "jobs" / "wave-wt-mat-unsafe" / "result.json"
            self.assertTrue(result_path.exists())
            payload = json.loads(result_path.read_text(encoding="utf-8"))
            self.assertEqual(payload["status"], "failed")
            self.assertEqual(payload["blocker"], "changed_files_unsafe")

    def test_kickoff_inner_config_has_review_worktree_none(self) -> None:
        """The inner config must have review_worktree=None to prevent recursion."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(origin, "wave-no-recurse", changed, review_worktree="auto")

            captured_config = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                return wt_path

            def fake_inner(cfg):
                captured_config[0] = cfg
                return 0

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree"),
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
            ):
                run_kickoff(config)

            self.assertIsNone(captured_config[0].review_worktree)

    def test_kickoff_inner_config_round_trips_all_fields(self) -> None:
        """Contract: the inner KickoffConfig must equal replace(config, worktree=wt, review_worktree=None).

        Historical bug: _run_kickoff_in_worktree hand-listed every field when
        rebuilding the inner config, which silently dropped changed_files_inline,
        output_root, and mutation_guard_ignores when they were added later. The
        current implementation delegates the round-trip to dataclasses.replace
        and this test encodes that contract.

        If you add a new KickoffConfig field that should NOT round-trip (for
        example, a recursion guard analogous to review_worktree), add it to the
        `skipped` set below and to the explicit overrides in
        _run_kickoff_in_worktree rather than deleting this test.

        Note: changed_files_inline round-trips unchanged whenever the caller
        provided explicit changed-files input (as this test does). It is
        overridden only when neither inline nor path input was given, in which
        case _run_kickoff_in_worktree resolves the scope against the origin
        worktree and hands the result to the inner run (covered by
        ReviewWorktreeStatePropagationTests).
        """
        from dataclasses import fields, replace

        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            (origin / ".git").mkdir()
            changed = origin / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(
                origin,
                "wave-round-trip",
                changed,
                review_worktree="auto",
                mcp_mode="allowlist",
                mcp_allow="notion",
                merge_mcp_mode="allowlist",
                merge_mcp_allow="notion,computer-use",
                output_root=origin / "custom-out",
                mutation_guard_ignores=["generated/", "vendor/"],
                changed_files_inline=["inline_a.py", "inline_b.py"],
            )

            captured_config = [None]

            def fake_create(origin_wt, wave, **kwargs):
                wt_path = origin_wt / ".claude" / "worktrees" / f"review-{wave}"
                wt_path.mkdir(parents=True, exist_ok=True)
                (wt_path / ".git").mkdir()
                return wt_path

            def fake_inner(cfg):
                captured_config[0] = cfg
                return 0

            with (
                mock.patch("multi_agent_review.workflow._create_review_worktree", side_effect=fake_create),
                mock.patch("multi_agent_review.workflow._remove_review_worktree"),
                mock.patch("multi_agent_review.workflow._propagate_uncommitted_state"),
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
            ):
                run_kickoff(config)

            inner = captured_config[0]
            self.assertIsNotNone(inner)
            # Recursion guard
            self.assertIsNone(inner.review_worktree)
            # Worktree swap to the review worktree path
            self.assertNotEqual(inner.worktree, config.worktree)
            # Every other field must round-trip unchanged.
            skipped = {"worktree", "review_worktree"}
            for field in fields(KickoffConfig):
                if field.name in skipped:
                    continue
                self.assertEqual(
                    getattr(inner, field.name),
                    getattr(config, field.name),
                    f"KickoffConfig field {field.name!r} was not preserved by "
                    f"_run_kickoff_in_worktree",
                )
            # Equivalently: replace(config, worktree=inner.worktree, review_worktree=None) == inner
            self.assertEqual(
                inner,
                replace(config, worktree=inner.worktree, review_worktree=None),
            )


class ReviewWorktreeStatePropagationTests(KickoffTestMixin, unittest.TestCase):
    """Real-git tests: origin-side scope discovery + uncommitted-state materialization.

    These use real ``git init`` fixtures in tempdirs (no agents are launched;
    ``_run_kickoff_inner`` is replaced with a recorder). They prove that with
    ``--review-worktree auto`` the changed files are discovered against the
    ORIGIN worktree -- a detached review worktree has no staged/dirty changes
    of its own -- and that the origin's uncommitted content is materialized in
    the review worktree for the lanes to read.
    """

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return proc.stdout

    def _init_repo(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-q", str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        self._git(root, "config", "user.email", "review-test@example.invalid")
        self._git(root, "config", "user.name", "Review Test")
        self._git(root, "config", "commit.gpgsign", "false")

    def test_staged_scope_discovered_from_origin_and_materialized(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            (origin / "other.py").write_text("other base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # Staged edit to a tracked file + a staged NEW file
            (origin / "tracked.py").write_text("staged edit\n", encoding="utf-8")
            (origin / "pkg").mkdir()
            (origin / "pkg" / "new_file.py").write_text("new staged\n", encoding="utf-8")
            self._git(origin, "add", "tracked.py", "pkg/new_file.py")
            # Unstaged-only edit: must NOT appear in staged scope
            (origin / "other.py").write_text("dirty only\n", encoding="utf-8")

            config = self._config(origin, "wave-staged-real", None, scope="staged", review_worktree="auto")

            captured: dict[str, object] = {}

            def fake_inner(cfg):
                captured["inline"] = cfg.changed_files_inline
                captured["worktree"] = cfg.worktree
                captured["tracked"] = (cfg.worktree / "tracked.py").read_text(encoding="utf-8")
                captured["new_file"] = (cfg.worktree / "pkg" / "new_file.py").read_text(encoding="utf-8")
                captured["other"] = (cfg.worktree / "other.py").read_text(encoding="utf-8")
                return 0

            with (
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertEqual(captured["inline"], ["pkg/new_file.py", "tracked.py"])
            # Lanes must see the user's staged content, not stale HEAD content
            self.assertEqual(captured["tracked"], "staged edit\n")
            self.assertEqual(captured["new_file"], "new staged\n")
            # Files outside the staged scope stay at HEAD in the review worktree
            self.assertEqual(captured["other"], "other base\n")
            # Success: the auto worktree was really removed
            worktree_path = captured["worktree"]
            assert isinstance(worktree_path, Path)
            self.assertFalse(worktree_path.exists())
            # The origin worktree is untouched by the snapshot
            self.assertEqual((origin / "tracked.py").read_text(encoding="utf-8"), "staged edit\n")
            self.assertEqual((origin / "other.py").read_text(encoding="utf-8"), "dirty only\n")
            staged = self._git(origin, "diff", "--cached", "--name-only")
            self.assertEqual(sorted(staged.split()), ["pkg/new_file.py", "tracked.py"])

    def test_dirty_scope_materialized_and_worktree_preserved_on_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # Unstaged edit + untracked file: both belong to the dirty scope
            (origin / "tracked.py").write_text("unstaged edit\n", encoding="utf-8")
            (origin / "untracked.py").write_text("untracked content\n", encoding="utf-8")

            config = self._config(origin, "wave-dirty-real", None, scope="dirty", review_worktree="auto")

            captured: dict[str, object] = {}

            def fake_inner(cfg):
                captured["inline"] = cfg.changed_files_inline
                captured["worktree"] = cfg.worktree
                captured["tracked"] = (cfg.worktree / "tracked.py").read_text(encoding="utf-8")
                captured["untracked"] = (cfg.worktree / "untracked.py").read_text(encoding="utf-8")
                return 1

            stdout = io.StringIO()
            with (
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(stdout),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            self.assertEqual(captured["inline"], ["tracked.py", "untracked.py"])
            self.assertEqual(captured["tracked"], "unstaged edit\n")
            self.assertEqual(captured["untracked"], "untracked content\n")
            # Failure: the auto worktree is preserved for diagnosis
            worktree_path = captured["worktree"]
            assert isinstance(worktree_path, Path)
            self.assertTrue(worktree_path.exists())
            self.assertIn(f"[kickoff] review_worktree_preserved={worktree_path}", stdout.getvalue())

    def test_clean_origin_staged_scope_reports_no_changed_files(self) -> None:
        """End-to-end with the real inner: a clean origin yields the no-changed-files success."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            config = self._config(origin, "wave-clean-real", None, scope="staged", review_worktree="auto")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertIn("no changed files detected for scope=staged", stdout.getvalue())
            # Success path: no leftover review worktree
            self.assertFalse((origin / ".review-worktrees" / "review-wave-clean-real").exists())

    def test_propagate_uncommitted_state_is_noop_on_clean_tree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            wt_path = _create_review_worktree(origin, "wave-noop")
            try:
                _propagate_uncommitted_state(origin, wt_path, ["tracked.py"])
                self.assertEqual((wt_path / "tracked.py").read_text(encoding="utf-8"), "base\n")
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_wraps_restore_failure_in_runtime_error(self) -> None:
        """A failing git restore surfaces as RuntimeError (with stderr), not a raw
        CalledProcessError the CLI handler would not map to the structured path."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")
            # A staged edit so a stash snapshot exists and a restore is attempted.
            (origin / "tracked.py").write_text("staged\n", encoding="utf-8")
            self._git(origin, "add", "tracked.py")

            wt_path = _create_review_worktree(origin, "wave-restore-fail")
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "restore" in cmd:
                    raise subprocess.CalledProcessError(
                        1, cmd, output=b"", stderr=b"restore exploded"
                    )
                return real_run(cmd, *args, **kwargs)

            try:
                with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=fake_run):
                    with self.assertRaises(RuntimeError) as cm:
                        _propagate_uncommitted_state(origin, wt_path, ["tracked.py"])
                message = str(cm.exception)
                self.assertIn("restore exploded", message)
                # The wrapper now includes the exit code and stdout too, so a
                # silent (empty-stderr) failure is still diagnosable.
                self.assertIn("exit 1", message)
                self.assertIn("stdout:", message)
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_snapshot_failure_diagnosable_when_stderr_empty(self) -> None:
        """A stash-create failure with EMPTY stderr must still yield a
        diagnosable message (exit code + stdout), not a trailing-colon tail with
        nothing after it. This is the real transient failure the wrapper hid."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")
            (origin / "tracked.py").write_text("staged\n", encoding="utf-8")
            self._git(origin, "add", "tracked.py")

            wt_path = _create_review_worktree(origin, "wave-snap-fail")
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and cmd[-2:] == ["stash", "create"]:
                    raise subprocess.CalledProcessError(128, cmd, output="", stderr="")
                return real_run(cmd, *args, **kwargs)

            try:
                with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=fake_run):
                    with self.assertRaises(RuntimeError) as cm:
                        _propagate_uncommitted_state(origin, wt_path, ["tracked.py"])
                message = str(cm.exception)
                self.assertIn("unable to snapshot uncommitted state", message)
                self.assertIn("exit 128", message)
                self.assertIn("stdout:", message)
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_lstree_failure_includes_exit_code(self) -> None:
        """A failing ls-tree of the snapshot surfaces the exit code and streams."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")
            (origin / "tracked.py").write_text("staged\n", encoding="utf-8")
            self._git(origin, "add", "tracked.py")

            wt_path = _create_review_worktree(origin, "wave-lstree-fail")
            real_run = subprocess.run

            def fake_run(cmd, *args, **kwargs):
                if isinstance(cmd, list) and "ls-tree" in cmd:
                    raise subprocess.CalledProcessError(2, cmd, output=b"", stderr=b"")
                return real_run(cmd, *args, **kwargs)

            try:
                with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=fake_run):
                    with self.assertRaises(RuntimeError) as cm:
                        _propagate_uncommitted_state(origin, wt_path, ["tracked.py"])
                message = str(cm.exception)
                self.assertIn("unable to list origin snapshot", message)
                self.assertIn("exit 2", message)
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_uncommitted_state_removes_deleted_file(self) -> None:
        """A listed file the origin deletes is removed from the review worktree."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "keep.py").write_text("keep\n", encoding="utf-8")
            (origin / "gone.py").write_text("old\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # Delete gone.py in the origin working tree (an uncommitted deletion).
            os.remove(origin / "gone.py")

            wt_path = _create_review_worktree(origin, "wave-del")
            try:
                # The review worktree starts at HEAD, so gone.py exists there.
                self.assertTrue((wt_path / "gone.py").is_file())
                _propagate_uncommitted_state(origin, wt_path, ["gone.py", "keep.py"])
                self.assertFalse((wt_path / "gone.py").exists())
                # Files the change does not delete are left intact.
                self.assertEqual((wt_path / "keep.py").read_text(encoding="utf-8"), "keep\n")
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_rejects_symlink_escape_on_copy(self) -> None:
        """An untracked entry whose parent is a symlink outside is not copied in."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # Secret content living OUTSIDE the worktree, reached via a symlink.
            outside = Path(td) / "outside"
            outside.mkdir()
            (outside / "secret.txt").write_text("SECRET\n", encoding="utf-8")
            # Untracked symlink dir inside the origin pointing at the outside dir.
            (origin / "link").symlink_to(outside, target_is_directory=True)

            wt_path = _create_review_worktree(origin, "wave-copy-escape")
            try:
                with self.assertRaises(ChangedFilesInputError):
                    _propagate_uncommitted_state(origin, wt_path, ["link/secret.txt"])
                # Nothing was written into the review worktree.
                self.assertFalse((wt_path / "link").exists())
                self.assertFalse((wt_path / "secret.txt").exists())
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_propagate_rejects_symlink_escape_on_delete(self) -> None:
        """A deletion entry whose parent is a symlink outside cannot unlink outside."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # A victim file OUTSIDE the worktree.
            outside = Path(td) / "outside"
            outside.mkdir()
            victim = outside / "victim.txt"
            victim.write_text("do not delete\n", encoding="utf-8")

            wt_path = _create_review_worktree(origin, "wave-del-escape")
            # Inside the review worktree, a symlink dir pointing outside so that
            # "link/victim.txt" is a file (hits the deletion branch) whose parent
            # resolves outside the worktree.
            (wt_path / "link").symlink_to(outside, target_is_directory=True)
            try:
                # "link/victim.txt" is absent from the origin (no copy) and the
                # origin tree; it exists only via the escaping symlink in wt.
                with self.assertRaises(ChangedFilesInputError):
                    _propagate_uncommitted_state(origin, wt_path, ["link/victim.txt"])
                # The external victim file was NOT unlinked.
                self.assertTrue(victim.exists())
            finally:
                _remove_review_worktree(origin, wt_path)

    def test_deleted_file_removed_via_changed_files_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            (origin / "gone.py").write_text("old\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # gone.py is deleted; both files are named as the attention scope.
            os.remove(origin / "gone.py")
            changed = origin / "changed.txt"
            changed.write_text("gone.py\ntracked.py\n", encoding="utf-8")

            config = self._config(origin, "wave-del-changed", changed, review_worktree="auto")

            captured: dict[str, object] = {}

            def fake_inner(cfg):
                captured["gone_exists"] = (cfg.worktree / "gone.py").exists()
                captured["tracked"] = (cfg.worktree / "tracked.py").read_text(encoding="utf-8")
                return 0

            with (
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertFalse(captured["gone_exists"])
            self.assertEqual(captured["tracked"], "base\n")

    def test_deleted_file_removed_via_materialize_only(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "changed.py").write_text("base\n", encoding="utf-8")
            (origin / "dep_gone.py").write_text("dep old\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # Staged edit to the attention file; the dependency is deleted and
            # only reaches propagation through the materialization union.
            (origin / "changed.py").write_text("changed edit\n", encoding="utf-8")
            self._git(origin, "add", "changed.py")
            os.remove(origin / "dep_gone.py")

            union = origin / "union.txt"
            union.write_text("changed.py\ndep_gone.py\n", encoding="utf-8")

            config = self._config(
                origin,
                "wave-del-materialize",
                None,
                scope="staged",
                review_worktree="auto",
                materialize_files_path=union,
            )

            captured: dict[str, object] = {}

            def fake_inner(cfg):
                captured["inline"] = cfg.changed_files_inline
                captured["changed"] = (cfg.worktree / "changed.py").read_text(encoding="utf-8")
                captured["dep_exists"] = (cfg.worktree / "dep_gone.py").exists()
                return 0

            with (
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            # Attention scope excludes the deletion (staged scope drops deletes).
            self.assertEqual(captured["inline"], ["changed.py"])
            self.assertEqual(captured["changed"], "changed edit\n")
            # The materialize-only deletion is removed from the review worktree.
            self.assertFalse(captured["dep_exists"])

    def test_absolute_changed_files_path_entry_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "tracked.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            changed = origin / "changed.txt"
            changed.write_text("/etc/passwd\n", encoding="utf-8")
            config = self._config(origin, "wave-abs", changed, review_worktree="auto")

            with self.assertRaises(ChangedFilesInputError):
                run_kickoff(config)

    def test_parent_traversal_materialize_files_path_entry_rejected(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "changed.py").write_text("base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")
            (origin / "changed.py").write_text("edit\n", encoding="utf-8")

            union = origin / "union.txt"
            union.write_text("../escape.py\n", encoding="utf-8")
            config = self._config(
                origin,
                "wave-trav",
                None,
                scope="dirty",
                review_worktree="auto",
                materialize_files_path=union,
            )

            with self.assertRaises(ChangedFilesInputError):
                run_kickoff(config)

    def test_materialize_only_file_visible_but_outside_attention_scope(self) -> None:
        """The union file is materialized without widening the attention scope."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            (origin / "changed.py").write_text("base\n", encoding="utf-8")
            (origin / "dep.py").write_text("dep base\n", encoding="utf-8")
            self._git(origin, "add", "-A")
            self._git(origin, "commit", "-q", "-m", "base")

            # changed.py is the staged attention scope; dep.py is a dirty
            # dependency that belongs to the materialization union but NOT the
            # attention scope.
            (origin / "changed.py").write_text("changed edit\n", encoding="utf-8")
            self._git(origin, "add", "changed.py")
            (origin / "dep.py").write_text("dep post-change\n", encoding="utf-8")

            union = origin / "union.txt"
            union.write_text("changed.py\ndep.py\n", encoding="utf-8")

            config = self._config(
                origin,
                "wave-materialize-real",
                None,
                scope="staged",
                review_worktree="auto",
                materialize_files_path=union,
            )

            captured: dict[str, object] = {}

            def fake_inner(cfg):
                captured["inline"] = cfg.changed_files_inline
                captured["changed"] = (cfg.worktree / "changed.py").read_text(encoding="utf-8")
                captured["dep"] = (cfg.worktree / "dep.py").read_text(encoding="utf-8")
                return 0

            with (
                mock.patch("multi_agent_review.workflow._run_kickoff_inner", side_effect=fake_inner),
                redirect_stdout(io.StringIO()),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            # Attention scope is the staged changed file only -- dep.py excluded.
            self.assertEqual(captured["inline"], ["changed.py"])
            # Both the changed file and the materialize-only dependency are
            # visible at their post-change content in the review worktree.
            self.assertEqual(captured["changed"], "changed edit\n")
            self.assertEqual(captured["dep"], "dep post-change\n")


class MutationGuardIgnoresTests(KickoffTestMixin, unittest.TestCase):
    def test_mutation_guard_ignores_flows_to_lane_specs(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("runner.py\n", encoding="utf-8")
            config = self._config(
                worktree, "wave-guard", changed,
                mutation_guard_ignores=["scratch/", "notes.md"],
            )

            captured_specs: list[object] = []

            def run_lane_side_effect(spec, **kwargs):
                captured_specs.append(spec)
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            self.assertGreater(len(captured_specs), 0)
            expected = (Path("scratch/"), Path("notes.md"))
            for spec in captured_specs:
                self.assertEqual(spec.extra_fingerprint_ignores, expected)


class ResultJsonTests(KickoffTestMixin, unittest.TestCase):
    """Verify result.json is emitted at various exit points."""

    def test_result_json_on_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-rj-ok", changed, max_attempts=1, merge_max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "merge":
                    self._mark_success(spec.report_file, spec.exit_file, merge=True)
                else:
                    self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            result_path = worktree / "tmp/collaborations/jobs/wave-rj-ok/result.json"
            self.assertTrue(result_path.exists())
            result = json.loads(result_path.read_text())
            self.assertEqual(result["status"], "success")
            self.assertEqual(result["wave"], "wave-rj-ok")
            self.assertEqual(result["branch"], "main")
            self.assertFalse(result["degraded"])
            self.assertIn("codex", result["agents"])
            self.assertIn("claude", result["agents"])
            self.assertEqual(result["agents"]["codex"]["status"], "success")
            self.assertEqual(result["agents"]["claude"]["status"], "success")
            self.assertEqual(result["merge"]["status"], "success")
            self.assertIsNotNone(result["integrated_report"])

    def test_result_json_on_all_lanes_failed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-rj-fail", changed, max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                spec.exit_file.write_text("1\n", encoding="utf-8")
                spec.report_file.unlink(missing_ok=True)
                return 1

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            result_path = worktree / "tmp/collaborations/jobs/wave-rj-fail/result.json"
            self.assertTrue(result_path.exists())
            result = json.loads(result_path.read_text())
            self.assertEqual(result["status"], "failed")
            self.assertIsNotNone(result["blocker"])

    def test_result_json_on_degraded_single_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(worktree, "wave-rj-degrade", changed, max_attempts=1)

            def run_lane_side_effect(spec, **kwargs):
                if spec.lane == "codex":
                    spec.exit_file.write_text("1\n", encoding="utf-8")
                    spec.report_file.unlink(missing_ok=True)
                    return 1
                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            result_path = worktree / "tmp/collaborations/jobs/wave-rj-degrade/result.json"
            self.assertTrue(result_path.exists())
            result = json.loads(result_path.read_text())
            self.assertEqual(result["status"], "success")
            self.assertTrue(result["degraded"])
            self.assertEqual(result["agents"]["claude"]["status"], "success")
            # Merge did not actually run in the degraded single-lane path;
            # result.json must reflect that honestly rather than advertising
            # a synthetic copy as a successful merge.
            self.assertEqual(result["merge"]["status"], "skipped")
            # attempts.tsv columns: timestamp, lane, attempt, status, exit,
            # reason, report, log, provider_exit. Assert the status column
            # (index 3) explicitly, not just any substring match, so a stray
            # occurrence of "skipped" in another column does not lull the test
            # into passing.
            attempts = (worktree / "tmp/collaborations/jobs/wave-rj-degrade/attempts.tsv").read_text(encoding="utf-8")
            merge_rows = [row for row in attempts.splitlines() if row.split("\t")[1:2] == ["merge"]]
            self.assertEqual(len(merge_rows), 1)
            columns = merge_rows[0].split("\t")
            self.assertEqual(columns[3], "skipped")  # status column
            self.assertEqual(columns[5], "skipped")  # reason column
            # A self-describing sentinel file makes status/debug tooling agree
            # without re-deriving the outcome from merge.exit=0.
            self.assertTrue(
                (worktree / "tmp/collaborations/jobs/wave-rj-degrade/merge.skipped").exists()
            )

    def test_result_json_on_no_changed_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("\n", encoding="utf-8")
            config = self._config(worktree, "wave-rj-empty", changed)

            with mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)):
                rc = run_kickoff(config)

            self.assertEqual(rc, 0)
            result_path = worktree / "tmp/collaborations/jobs/wave-rj-empty/result.json"
            self.assertTrue(result_path.exists())
            result = json.loads(result_path.read_text())
            self.assertEqual(result["status"], "success")
            self.assertIn("no changed files", result.get("message", ""))

    def test_build_result_dict_schema(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            codex_report = worktree / "codex.md"
            claude_report = worktree / "claude.md"
            integrated = worktree / "integrated.md"
            codex_report.write_text("codex report", encoding="utf-8")
            claude_report.write_text("claude report", encoding="utf-8")
            integrated.write_text("integrated report", encoding="utf-8")

            result = _build_result_dict(
                status="success",
                wave="test-w1",
                worktree=worktree,
                scope="staged",
                codex_report=codex_report,
                claude_report=claude_report,
                integrated_report=integrated,
                codex_ok=True,
                claude_ok=True,
                merge_ok=True,
                job_dir=worktree / "jobs",
                attempts_tsv=worktree / "attempts.tsv",
                decision_log=worktree / "decisions.log",
            )

            # Verify all required top-level keys
            for key in ("status", "wave", "branch", "worktree", "scope", "degraded",
                        "blocker", "message", "agents", "merge", "integrated_report",
                        "job_dir", "attempts_tsv", "decision_log"):
                self.assertIn(key, result)

            # Verify agent entries have correct keys
            for agent_id in ("codex", "claude"):
                agent = result["agents"][agent_id]
                for key in ("id", "status", "report", "reason"):
                    self.assertIn(key, agent)
                self.assertEqual(agent["id"], agent_id)
                self.assertEqual(agent["status"], "success")

            self.assertEqual(result["merge"]["status"], "success")

    def test_result_json_on_preflight_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            (worktree / ".git").mkdir(parents=True, exist_ok=True)
            changed = worktree / "changed.txt"
            changed.write_text("file.py\n", encoding="utf-8")
            config = self._config(
                worktree, "wave-rj-preflight", changed,
                skip_preflight=False, mcp_mode="disable-all", max_attempts=1,
            )

            def run_lane_side_effect(spec, **kwargs):
                if "preflight" in str(spec.report_file):
                    if spec.lane == "claude":
                        spec.exit_file.write_text("1\n", encoding="utf-8")
                        spec.report_file.unlink(missing_ok=True)
                        return 1
                    # codex preflight succeeds
                    spec.report_file.write_text("preflight ok\n", encoding="utf-8")
                    spec.exit_file.write_text("0\n", encoding="utf-8")
                    return 0
                self._mark_success(spec.report_file, spec.exit_file)
                return 0

            with (
                mock.patch("multi_agent_review.workflow.subprocess.run", side_effect=self._git_run_side_effect(worktree)),
                mock.patch("multi_agent_review.workflow.run_lane", side_effect=run_lane_side_effect),
            ):
                rc = run_kickoff(config)

            self.assertEqual(rc, 1)
            result_path = worktree / "tmp/collaborations/jobs/wave-rj-preflight/result.json"
            self.assertTrue(result_path.exists(), "result.json must exist even on preflight failure")
            result = json.loads(result_path.read_text())
            self.assertEqual(result["status"], "failed")
            self.assertEqual(result["blocker"], "preflight_failed")
            self.assertIn("claude", result.get("message", ""))

    def test_emit_result_writes_and_prints(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            job_dir = Path(td) / "jobs"
            job_dir.mkdir()
            result = {"status": "success", "wave": "test"}

            buf = io.StringIO()
            with redirect_stdout(buf):
                _emit_result(result, job_dir)

            result_path = job_dir / "result.json"
            self.assertTrue(result_path.exists())
            written = json.loads(result_path.read_text())
            self.assertEqual(written["status"], "success")

            stdout = buf.getvalue()
            self.assertIn("[kickoff] result_json=", stdout)
            # The printed JSON should be parseable
            json_str = stdout.split("result_json=", 1)[1].strip()
            parsed = json.loads(json_str)
            self.assertEqual(parsed["status"], "success")


class GlobalMergeTests(unittest.TestCase):
    """Tests for the run_global_merge helper."""

    def _reports(self, root: Path) -> list[Path]:
        paths = []
        for name in ("a-integrated.md", "b-integrated.md"):
            path = root / name
            path.write_text(f"# {name}\n", encoding="utf-8")
            paths.append(path)
        return paths

    def test_renders_prompt_with_reports_and_dispatches_merge_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            output_report = root / "canonical.md"
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=output_report,
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.lane, "global-merge")
            self.assertEqual(spec.report_kind, "merge")
            self.assertEqual(spec.report_file, output_report)
            self.assertIsNone(spec.stream_file)
            self.assertIsNone(run_lane_mock.call_args.kwargs["claude_mcp_config"])
            self.assertEqual(run_lane_mock.call_args.kwargs["mcp_mode"], "disable-all")
            prompt = spec.prompt_file.read_text(encoding="utf-8")
            for report in reports:
                self.assertIn(str(report), prompt)
            self.assertIn(str(output_report), prompt)

    def test_claude_provider_builds_stream_and_empty_mcp_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    provider="claude",
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.provider, "claude")
            self.assertIsNotNone(spec.stream_file)
            mcp_config = run_lane_mock.call_args.kwargs["claude_mcp_config"]
            self.assertIsNotNone(mcp_config)
            self.assertEqual(mcp_config.read_text(encoding="utf-8").strip(), '{"mcpServers": {}}')

    def test_rejects_reserved_input_reports_md_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            with (
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
                self.assertRaises(TemplateConfigError) as ctx,
            ):
                run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    template_variables={"input_reports_md": "smuggled"},
                )
            self.assertIn("input_reports_md", str(ctx.exception))
            run_lane_mock.assert_not_called()

    def test_rejects_reserved_output_report_path_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            with (
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
                self.assertRaises(TemplateConfigError) as ctx,
            ):
                run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    template_variables={"output_report_path": "/tmp/smuggled.md"},
                )
            self.assertIn("output_report_path", str(ctx.exception))
            run_lane_mock.assert_not_called()

    def test_normalizes_lane_failure_to_exit_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=127):
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                )
            self.assertEqual(rc, 1)

    _BACKLOG_FIXTURE = (
        "# Backlog\n\n## Correctness\n\n### tracked-entry-one\n\n"
        "- Severity: P2\n- Problem: an already tracked defect.\n"
        "- Risk: r.\n- Fix direction: f.\n"
    )

    def test_backlog_path_injects_digest_into_global_merge_prompt(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            backlog = root / "BACKLOG.md"
            backlog.write_text(self._BACKLOG_FIXTURE, encoding="utf-8")
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    backlog_path=backlog,
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            prompt = spec.prompt_file.read_text(encoding="utf-8")
            self.assertIn("- tracked-entry-one [P2] -- an already tracked defect.", prompt)

    def test_backlog_path_reserves_known_backlog_md(self) -> None:
        """With --backlog-path, template variables cannot smuggle a different digest."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            backlog = root / "BACKLOG.md"
            backlog.write_text(self._BACKLOG_FIXTURE, encoding="utf-8")
            with (
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
                self.assertRaises(TemplateConfigError) as ctx,
            ):
                run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    backlog_path=backlog,
                    template_variables={"known_backlog_md": "smuggled"},
                )
            self.assertIn("known_backlog_md", str(ctx.exception))
            run_lane_mock.assert_not_called()

    def test_known_backlog_md_overridable_without_backlog_path(self) -> None:
        """Without --backlog-path the skill may inject a self-composed digest.

        This is the custom-backend escape hatch (Jira/Notion digests composed
        by the skill).
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    template_variables={"known_backlog_md": "CUSTOM-DIGEST"},
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            prompt = spec.prompt_file.read_text(encoding="utf-8")
            self.assertIn("CUSTOM-DIGEST", prompt)

    def test_backlog_path_relative_resolves_against_worktree(self) -> None:
        """Programmatic callers may pass a relative backlog path; it resolves
        against the worktree, not the process CWD."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            (root / "BACKLOG.md").write_text(self._BACKLOG_FIXTURE, encoding="utf-8")
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    backlog_path=Path("BACKLOG.md"),
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            prompt = spec.prompt_file.read_text(encoding="utf-8")
            self.assertIn("tracked-entry-one", prompt)

    def test_backlog_read_failure_raises_runtime_error(self) -> None:
        """Read/decode failures surface as a stable RuntimeError, not a raw traceback."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            backlog = root / "BACKLOG.md"
            backlog.write_bytes(b"\xff\xfe not utf-8 \xff")
            with (
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
                self.assertRaises(RuntimeError) as ctx,
            ):
                run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    backlog_path=backlog,
                )
            self.assertIn("unable to read backlog", str(ctx.exception))
            run_lane_mock.assert_not_called()

    def test_backlog_with_no_unresolved_entries_uses_placeholder(self) -> None:
        """A provided-but-empty backlog stays distinguishable from no backlog at all."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._reports(root)
            backlog = root / "BACKLOG.md"
            backlog.write_text("# Backlog\n\n## Resolved\n\n### done-item\n\n- Problem: p.\n", encoding="utf-8")
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                rc = run_global_merge(
                    wave="w-gm",
                    worktree=root,
                    report_paths=reports,
                    output_report_path=root / "canonical.md",
                    backlog_path=backlog,
                )
            self.assertEqual(rc, 0)
            spec = run_lane_mock.call_args.args[0]
            prompt = spec.prompt_file.read_text(encoding="utf-8")
            self.assertIn("(backlog provided; no unresolved entries)", prompt)


class _RealGitRepoMixin:
    """Shared real-``git`` fixture helpers for worktree-lifecycle tests."""

    def _git(self, repo: Path, *args: str) -> str:
        proc = subprocess.run(
            ["git", "-C", str(repo), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        return proc.stdout

    def _init_repo(self, root: Path) -> None:
        root.mkdir(parents=True, exist_ok=True)
        subprocess.run(
            ["git", "init", "-q", str(root)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        self._git(root, "config", "user.email", "review-test@example.invalid")
        self._git(root, "config", "user.name", "Review Test")
        self._git(root, "config", "commit.gpgsign", "false")
        (root / "tracked.py").write_text("base\n", encoding="utf-8")
        self._git(root, "add", "-A")
        self._git(root, "commit", "-q", "-m", "base")


class ListAutoReviewWorktreeTests(_RealGitRepoMixin, unittest.TestCase):
    """_list_auto_review_worktrees identifies only the auto-review scheme."""

    def test_lists_detached_review_worktrees_under_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt_a = _create_review_worktree(origin, "wave-a-0101T0101")
            wt_b = _create_review_worktree(origin, "wave-b-0101T0102")

            listed = _list_auto_review_worktrees(origin)

            self.assertEqual(sorted(listed), sorted([wt_a, wt_b]))

    def test_excludes_branch_based_fix_worktrees(self) -> None:
        """A fix worktree on a named branch is not detached, so it is excluded."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            auto_wt = _create_review_worktree(origin, "w1-0101T0101")

            # Fix worktree: created on a branch, under the same review root.
            wt_root = _resolve_worktree_root(origin)
            fix_path = wt_root / "review-fix-w1-0101T0101"
            self._git(origin, "worktree", "add", "-b", "review-fix-w1", str(fix_path))

            listed = _list_auto_review_worktrees(origin)

            self.assertIn(auto_wt, listed)
            self.assertNotIn(fix_path.resolve(), listed)

    def test_excludes_worktrees_outside_review_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            auto_wt = _create_review_worktree(origin, "w1-0101T0101")

            # A detached worktree elsewhere must not be swept up.
            outside = Path(td) / "elsewhere" / "review-decoy"
            outside.parent.mkdir(parents=True, exist_ok=True)
            self._git(origin, "worktree", "add", "--detach", str(outside), "HEAD")

            listed = _list_auto_review_worktrees(origin)

            self.assertEqual(listed, [auto_wt])

    def test_returns_empty_on_git_failure(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)  # not a git repo
            with self.assertLogs("multi_agent_review.workflow", level="WARNING"):
                self.assertEqual(_list_auto_review_worktrees(origin), [])


class RemoveStaleAutoWorktreeTests(_RealGitRepoMixin, unittest.TestCase):
    """_remove_stale_auto_worktree clears a same-wave leak before a fresh run."""

    def test_removes_leftover_same_wave_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wave = "w1-0101T0101"
            stale = _create_review_worktree(origin, wave)
            self.assertTrue(stale.exists())

            stdout = io.StringIO()
            with redirect_stdout(stdout), self.assertLogs(
                "multi_agent_review.workflow", level="WARNING"
            ):
                _remove_stale_auto_worktree(origin, wave)

            self.assertFalse(stale.exists())
            self.assertNotIn(stale, _list_auto_review_worktrees(origin))
            self.assertIn(f"[kickoff] stale_review_worktree_removed={stale}", stdout.getvalue())
            # A fresh create for the same wave now succeeds (no add collision).
            recreated = _create_review_worktree(origin, wave)
            self.assertTrue(recreated.exists())

    def test_noop_when_no_leftover(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                _remove_stale_auto_worktree(origin, "w1-0101T0101")
            self.assertEqual(stdout.getvalue(), "")

    def test_live_same_wave_worktree_is_hard_conflict_not_removed(self) -> None:
        """A same-wave auto worktree whose marker pid is alive is never removed."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wave = "w1-0101T0101"
            live = _create_review_worktree(origin, wave)
            # Marker with the current (alive) pid -> classified live.
            _write_kickoff_marker(live)

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                with self.assertRaises(ReviewWorktreeConflictError):
                    _remove_stale_auto_worktree(origin, wave)

            self.assertTrue(live.exists())
            self.assertIn(live, _list_auto_review_worktrees(origin))
            self.assertNotIn("stale_review_worktree_removed", stdout.getvalue())

    def test_branch_based_worktree_at_path_is_hard_conflict(self) -> None:
        """A registered non-detached worktree at the wave path is not force-removed."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wave = "w1-0101T0101"
            wt_root = _resolve_worktree_root(origin)
            wt_root.mkdir(parents=True, exist_ok=True)
            branch_path = wt_root / f"review-{wave}"
            self._git(origin, "worktree", "add", "-b", "review-fix-w1", str(branch_path))

            with self.assertRaises(ReviewWorktreeConflictError):
                _remove_stale_auto_worktree(origin, wave)
            self.assertTrue(branch_path.exists())

    def test_plain_directory_at_path_is_hard_conflict(self) -> None:
        """A plain (non-worktree) directory at the wave path is not force-removed."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wave = "w1-0101T0101"
            wt_root = _resolve_worktree_root(origin)
            plain = wt_root / f"review-{wave}"
            plain.mkdir(parents=True, exist_ok=True)
            (plain / "keep.txt").write_text("keep", encoding="utf-8")

            with self.assertRaises(ReviewWorktreeConflictError):
                _remove_stale_auto_worktree(origin, wave)
            self.assertTrue((plain / "keep.txt").exists())

    def test_failed_removal_raises_and_does_not_report_success(self) -> None:
        """When removal leaves the path behind, status is not printed and it raises."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wave = "w1-0101T0101"
            leaked = _create_review_worktree(origin, wave)  # no marker -> unknown

            stdout = io.StringIO()
            with mock.patch(
                "multi_agent_review.workflow._remove_review_worktree", return_value=False
            ):
                with redirect_stdout(stdout):
                    with self.assertRaises(ReviewWorktreeConflictError):
                        _remove_stale_auto_worktree(origin, wave)

            # The (mocked, no-op) removal left the path; no phantom success line.
            self.assertNotIn("stale_review_worktree_removed", stdout.getvalue())
            self.assertTrue(leaked.exists())


class LegacyDeprecationNoticeOnceTests(_RealGitRepoMixin, KickoffTestMixin, unittest.TestCase):
    """The legacy-config deprecation notice fires once per auto kickoff.

    An auto-worktree kickoff resolves the review-worktree root several times
    (up-front validation, stale cleanup, enumeration, creation). Each resolve
    used to re-read the legacy config and re-emit the deprecation notice, so a
    single kickoff printed the same warning up to four times.
    """

    def test_auto_kickoff_emits_legacy_notice_once(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            # Legacy config location triggers the deprecation notice on read.
            legacy_dir = origin / "config"
            legacy_dir.mkdir()
            (legacy_dir / "review-config.json").write_text(
                json.dumps({"worktree_root": ".review-worktrees"}), encoding="utf-8"
            )
            config = self._config(
                origin,
                "w-legacy-0101T0101",
                None,
                changed_files_inline=["tracked.py"],
                review_worktree="auto",
            )
            stderr = io.StringIO()
            with mock.patch(
                "multi_agent_review.workflow._run_kickoff_inner", return_value=0
            ), redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = run_kickoff(config)
            self.assertEqual(code, 0)
            self.assertEqual(stderr.getvalue().count("DEPRECATION"), 1)


class CleanupReviewWorktreesCommandTests(_RealGitRepoMixin, unittest.TestCase):
    """run_cleanup_review_worktrees list (dry-run) and remove behaviors."""

    def test_dry_run_lists_without_removing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt_a = _create_review_worktree(origin, "wave-a-0101T0101")
            wt_b = _create_review_worktree(origin, "wave-b-0101T0102")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=False)

            self.assertEqual(rc, 0)
            out = stdout.getvalue()
            self.assertIn("would remove", out)
            self.assertIn("dry run", out)
            # Nothing removed.
            self.assertTrue(wt_a.exists())
            self.assertTrue(wt_b.exists())

    def test_remove_deletes_all_auto_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt_a = _create_review_worktree(origin, "wave-a-0101T0101")
            wt_b = _create_review_worktree(origin, "wave-b-0101T0102")

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)

            self.assertEqual(rc, 0)
            self.assertIn("removed 2 auto review worktree(s)", stdout.getvalue())
            self.assertFalse(wt_a.exists())
            self.assertFalse(wt_b.exists())
            self.assertEqual(_list_auto_review_worktrees(origin), [])

    def test_remove_spares_non_scheme_worktrees(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            auto_wt = _create_review_worktree(origin, "w1-0101T0101")
            wt_root = _resolve_worktree_root(origin)
            fix_path = wt_root / "review-fix-w1-0101T0101"
            self._git(origin, "worktree", "add", "-b", "review-fix-w1", str(fix_path))

            with redirect_stdout(io.StringIO()):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)

            self.assertEqual(rc, 0)
            self.assertFalse(auto_wt.exists())
            # The fix worktree (on a branch) is untouched.
            self.assertTrue(fix_path.exists())

    def test_no_candidates_reports_and_succeeds(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)
            self.assertEqual(rc, 0)
            self.assertIn("no stale auto review worktrees found", stdout.getvalue())

    def test_non_git_worktree_returns_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)  # not a git repo
            rc = run_cleanup_review_worktrees(worktree=origin, remove=False)
            self.assertEqual(rc, 2)

    def test_remove_skips_live_worktree_and_removes_leaked(self) -> None:
        """A live-marked worktree is listed as active and preserved; a leaked one goes."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            live = _create_review_worktree(origin, "wave-live-0101T0101")
            _write_kickoff_marker(live)  # current pid -> live
            leaked = _create_review_worktree(origin, "wave-dead-0101T0102")  # no marker

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)

            out = stdout.getvalue()
            self.assertEqual(rc, 0)
            self.assertIn("active (live kickoff, skipped)", out)
            self.assertIn(str(live), out)
            self.assertIn("removed 1 auto review worktree(s)", out)
            # Live worktree preserved; leaked one removed.
            self.assertTrue(live.exists())
            self.assertFalse(leaked.exists())

    def test_remove_all_live_removes_nothing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            live = _create_review_worktree(origin, "wave-live-0101T0101")
            _write_kickoff_marker(live)

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)

            self.assertEqual(rc, 0)
            self.assertIn("all active -- nothing to remove", stdout.getvalue())
            self.assertTrue(live.exists())

    def test_dead_marker_worktree_is_removed(self) -> None:
        """A marker naming a definitely-dead pid classifies the worktree removable."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            dead = _create_review_worktree(origin, "wave-dead-0101T0101")
            # Write a marker with a pid that is not running.
            (dead / ".mar-kickoff.json").write_text(
                json.dumps({"pid": _unused_pid(), "start_time": 1.0}) + "\n",
                encoding="utf-8",
            )

            stdout = io.StringIO()
            with redirect_stdout(stdout):
                rc = run_cleanup_review_worktrees(worktree=origin, remove=True)

            self.assertEqual(rc, 0)
            self.assertIn("removed 1 auto review worktree(s)", stdout.getvalue())
            self.assertFalse(dead.exists())

    def _seed_custom_root_worktree(self, origin: Path) -> Path:
        """Create an auto worktree under a CUSTOM worktree_root with a valid config.

        Returns the created worktree path. The caller then rewrites the config
        with a broken config_version to exercise cleanup's hard-error path;
        seeding first with a valid config keeps the worktree out of the default
        ``.review-worktrees`` root so a regression that degrades to the default
        would report "nothing to clean" instead of the migration error.
        """
        config_dir = origin / ".multi-agent-review"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text(
            json.dumps({"config_version": 2, "worktree_root": "custom-wt"}), encoding="utf-8"
        )
        return _create_review_worktree(origin, "wave-cfg-0101T0101")

    def _write_config(self, origin: Path, data: dict) -> None:
        config_dir = origin / ".multi-agent-review"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def _assert_config_version_error_exits_2(self, origin: Path, worktree: Path, needle: str) -> None:
        stdout = io.StringIO()
        stderr = io.StringIO()
        with redirect_stdout(stdout), redirect_stderr(stderr):
            rc = run_cleanup_review_worktrees(worktree=origin, remove=True)
        self.assertEqual(rc, 2)
        self.assertIn("cleanup-review-worktrees:", stderr.getvalue())
        self.assertIn(needle, stderr.getvalue())
        # The custom-root worktree must NOT have been swept (or reported gone).
        self.assertTrue(worktree.exists())
        self.assertNotIn("no stale auto review worktrees found", stdout.getvalue())

    def test_missing_config_version_fails_with_migration_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt = self._seed_custom_root_worktree(origin)
            self._write_config(origin, {"worktree_root": "custom-wt"})
            self._assert_config_version_error_exits_2(origin, wt, "config_version")

    def test_stale_config_version_fails_with_migration_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt = self._seed_custom_root_worktree(origin)
            self._write_config(origin, {"config_version": 1, "worktree_root": "custom-wt"})
            self._assert_config_version_error_exits_2(origin, wt, "older than")

    def test_future_config_version_fails_with_update_message(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            wt = self._seed_custom_root_worktree(origin)
            self._write_config(origin, {"config_version": 99, "worktree_root": "custom-wt"})
            self._assert_config_version_error_exits_2(origin, wt, "newer than")


class OriginGitLockTests(_RealGitRepoMixin, unittest.TestCase):
    """_origin_git_lock serializes contending threads without races."""

    def test_lock_path_lives_in_git_common_dir(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            path = _origin_git_lock_path(origin)
            self.assertEqual(path.name, "multi_agent_review_origin_git.lock")
            self.assertEqual(path.parent, (origin / ".git").resolve())

    def test_contending_threads_never_overlap(self) -> None:
        """Many threads enter the critical section strictly one at a time."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)

            inside = [False]
            overlaps: list[str] = []
            entered: list[int] = []
            start = threading.Barrier(8)

            def worker(idx: int) -> None:
                start.wait()
                with _origin_git_lock(origin):
                    if inside[0]:
                        overlaps.append(f"thread {idx} saw concurrent occupant")
                    inside[0] = True
                    entered.append(idx)
                    # Widen the window so any missing exclusion is observed.
                    time.sleep(0.005)
                    inside[0] = False

            threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()

            self.assertEqual(overlaps, [])
            self.assertEqual(sorted(entered), list(range(8)))

    def test_proceeds_unlocked_when_lock_file_unopenable(self) -> None:
        """A lock path that cannot be opened degrades to running unlocked."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)
            bad_path = origin / "nonexistent-dir" / "sub" / "lock"

            with mock.patch(
                "multi_agent_review.workflow._origin_git_lock_path", return_value=bad_path
            ):
                # mkdir of the parent succeeds, so force an open failure instead.
                with mock.patch(
                    "multi_agent_review.workflow.open", side_effect=OSError("boom")
                ):
                    ran = []
                    with self.assertLogs("multi_agent_review.workflow", level="WARNING"):
                        with _origin_git_lock(origin):
                            ran.append(True)
                    self.assertEqual(ran, [True])

    def test_proceeds_unlocked_when_flock_acquire_fails(self) -> None:
        """A lock-hostile filesystem (flock raises ENOLCK) degrades to unlocked."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td) / "origin"
            self._init_repo(origin)

            def _flock_raises(fd, op):
                raise OSError(37, "No locks available")

            ran = []
            with mock.patch(
                "multi_agent_review.workflow.fcntl.flock", side_effect=_flock_raises
            ):
                with self.assertLogs("multi_agent_review.workflow", level="WARNING"):
                    with _origin_git_lock(origin):
                        ran.append(True)
            # The body ran despite the acquire failing, and no LOCK_UN was
            # attempted (locked stayed False) so no second flock error escaped.
            self.assertEqual(ran, [True])


class KickoffMarkerLivenessTests(unittest.TestCase):
    """Liveness marker read/write and pid-based classification."""

    def test_write_then_read_roundtrips_pid_and_start_time(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_kickoff_marker(wt)
            marker = _read_kickoff_marker(wt)
            self.assertIsNotNone(marker)
            assert marker is not None
            self.assertEqual(marker["pid"], os.getpid())
            self.assertIn("start_time", marker)

    def test_read_missing_marker_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(_read_kickoff_marker(Path(td)))

    def test_read_corrupt_marker_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            (wt / ".mar-kickoff.json").write_text("not json", encoding="utf-8")
            self.assertIsNone(_read_kickoff_marker(wt))

    def test_pid_is_alive_for_self_and_dead_for_unused(self) -> None:
        self.assertTrue(_pid_is_alive(os.getpid()))
        self.assertFalse(_pid_is_alive(_unused_pid()))

    def test_liveness_live_dead_and_unknown(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            live = root / "live"
            live.mkdir()
            _write_kickoff_marker(live)
            self.assertEqual(_worktree_liveness(live), "live")

            dead = root / "dead"
            dead.mkdir()
            (dead / ".mar-kickoff.json").write_text(
                json.dumps({"pid": _unused_pid(), "start_time": 1.0}) + "\n",
                encoding="utf-8",
            )
            self.assertEqual(_worktree_liveness(dead), "dead")

            unknown = root / "unknown"
            unknown.mkdir()
            self.assertEqual(_worktree_liveness(unknown), "unknown")

            # A non-int pid is unusable -> unknown, never "dead".
            bad = root / "bad"
            bad.mkdir()
            (bad / ".mar-kickoff.json").write_text(
                json.dumps({"pid": "nope"}) + "\n", encoding="utf-8"
            )
            self.assertEqual(_worktree_liveness(bad), "unknown")


if __name__ == "__main__":
    unittest.main()
