from __future__ import annotations

import io
import json
import os
import subprocess
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from multi_agent_review.cli import main
from multi_agent_review.lane_models import LaneModelError


class ClaudecodeWarningTests(unittest.TestCase):
    """Tests for CLAUDECODE environment detection warning."""

    def test_warns_when_claudecode_set(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.dict("os.environ", {"CLAUDECODE": "1"}),
            redirect_stderr(stderr),
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0),
        ):
            code = main(["kickoff", "--wave", "w-claudecode"])
        self.assertEqual(code, 0)
        self.assertIn("CLAUDECODE", stderr.getvalue())
        self.assertIn("sanitized environment", stderr.getvalue())

    def test_no_warning_when_claudecode_unset(self) -> None:
        stderr = io.StringIO()
        env = dict(os.environ)
        env.pop("CLAUDECODE", None)
        with (
            mock.patch.dict("os.environ", env, clear=True),
            redirect_stderr(stderr),
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0),
        ):
            code = main(["kickoff", "--wave", "w-no-claudecode"])
        self.assertEqual(code, 0)
        self.assertNotIn("CLAUDECODE", stderr.getvalue())

    def test_no_warning_when_claudecode_empty(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch.dict("os.environ", {"CLAUDECODE": ""}),
            redirect_stderr(stderr),
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0),
        ):
            code = main(["kickoff", "--wave", "w-empty-claudecode"])
        self.assertEqual(code, 0)
        self.assertNotIn("CLAUDECODE", stderr.getvalue())


class ChangedFilesTests(unittest.TestCase):
    """Tests for --changed-files dual-mode and --changed-files-path."""

    def test_changed_files_inline_comma_separated(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-inline", "--changed-files", "foo.py,bar.py,baz.py"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.changed_files_path)
        self.assertEqual(config.changed_files_inline, ["foo.py", "bar.py", "baz.py"])

    def test_changed_files_inline_single_file(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-single", "--changed-files", "only.py"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.changed_files_path)
        self.assertEqual(config.changed_files_inline, ["only.py"])

    def test_changed_files_path_flag(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            filelist = Path(td) / "files.txt"
            filelist.write_text("a.py\nb.py\n", encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main(["kickoff", "--wave", "w-path", "--changed-files-path", str(filelist)])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.changed_files_path, filelist.resolve())
        self.assertIsNone(config.changed_files_inline)

    def test_changed_files_inline_even_when_file_exists(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            existing = Path(td) / "real-file.txt"
            existing.write_text("content\n", encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main(["kickoff", "--wave", "w-no-fallback", "--changed-files", str(existing)])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.changed_files_path)
        self.assertEqual(config.changed_files_inline, [str(existing)])

    def test_changed_files_and_changed_files_path_mutually_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            filelist = Path(td) / "files.txt"
            filelist.write_text("a.py\n", encoding="utf-8")
            with self.assertRaises(SystemExit) as ctx:
                main([
                    "kickoff", "--wave", "w-both",
                    "--changed-files", "foo.py",
                    "--changed-files-path", str(filelist),
                ])
            self.assertEqual(ctx.exception.code, 2)

    def test_changed_files_inline_strips_whitespace(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-ws", "--changed-files", " foo.py , bar.py , "])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.changed_files_inline, ["foo.py", "bar.py"])

    def test_inline_absolute_changed_files_entry_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td) / "wt"
            (worktree / ".git").mkdir(parents=True)
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = main([
                    "kickoff", "--wave", "w-inline-abs",
                    "--worktree", str(worktree),
                    "--changed-files", "ok.py,/etc/passwd",
                ])
            self.assertEqual(code, 2)
            self.assertIn("error:", stderr.getvalue())
            self.assertIn("--changed-files", stderr.getvalue())
            self.assertIn("absolute path", stderr.getvalue())

    def test_inline_parent_traversal_changed_files_entry_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td) / "wt"
            (worktree / ".git").mkdir(parents=True)
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = main([
                    "kickoff", "--wave", "w-inline-trav",
                    "--worktree", str(worktree),
                    "--changed-files", "../escape.py",
                ])
            self.assertEqual(code, 2)
            self.assertIn("parent traversal", stderr.getvalue())

    def test_absolute_changed_files_path_entry_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td) / "wt"
            (worktree / ".git").mkdir(parents=True)
            filelist = Path(td) / "files.txt"
            filelist.write_text("ok.py\n/etc/passwd\n", encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = main([
                    "kickoff", "--wave", "w-abs",
                    "--worktree", str(worktree),
                    "--changed-files-path", str(filelist),
                ])
            self.assertEqual(code, 2)
            self.assertIn("error:", stderr.getvalue())
            self.assertIn("absolute path", stderr.getvalue())

    def test_parent_traversal_materialize_files_path_entry_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td) / "wt"
            (worktree / ".git").mkdir(parents=True)
            union = Path(td) / "union.txt"
            union.write_text("../escape.py\n", encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = main([
                    "kickoff", "--wave", "w-trav",
                    "--worktree", str(worktree),
                    "--review-worktree", "auto",
                    "--changed-files", "ok.py",
                    "--materialize-files-path", str(union),
                ])
            self.assertEqual(code, 2)
            self.assertIn("parent traversal", stderr.getvalue())

    def test_bad_review_worktree_handoff_exits_1_no_result_json(self) -> None:
        """A provided --review-worktree that is not a git worktree is a runtime
        setup failure (RuntimeError -> exit 1), distinct from the exit-2
        config/usage class, and it fails before any job directory or
        result.json is written. Pins SKILL.md's handoff-classification rule."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td) / "wt"
            (worktree / ".git").mkdir(parents=True)
            # An explicit review worktree path that is NOT a git worktree.
            bad_wt = Path(td) / "not-a-worktree"
            bad_wt.mkdir()
            stderr = io.StringIO()
            with redirect_stdout(io.StringIO()), redirect_stderr(stderr):
                code = main([
                    "kickoff", "--wave", "w-bad-rwt",
                    "--worktree", str(worktree),
                    "--review-worktree", str(bad_wt),
                    "--changed-files", "ok.py",
                ])
            self.assertEqual(code, 1)
            self.assertIn("kickoff failed", stderr.getvalue())
            # No structured result.json for a pre-dispatch handoff failure.
            result_json = (
                worktree / "tmp" / "collaborations" / "jobs" / "w-bad-rwt" / "result.json"
            )
            self.assertFalse(result_json.exists())


class KickoffConfigVersionTests(unittest.TestCase):
    """Kickoff surfaces config_version violations as a clean exit 2."""

    @staticmethod
    def _write_config(origin: Path, data: dict) -> None:
        config_dir = origin / ".multi-agent-review"
        config_dir.mkdir(parents=True, exist_ok=True)
        (config_dir / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_future_config_version_exits_2_with_message(self) -> None:
        # run_kickoff is NOT mocked: the early config validation must fire and
        # the CLI must translate ReviewConfigError into exit 2 (not a traceback).
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_config(origin, {"config_version": 99})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(["kickoff", "--wave", "w-future", "--worktree", td])
            self.assertEqual(code, 2)
            self.assertIn("config_version", stderr.getvalue())
            self.assertIn("update", stderr.getvalue().lower())

    def test_missing_config_version_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._write_config(origin, {"cli_path": "./bin/multi-agent-review"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(["kickoff", "--wave", "w-noversion", "--worktree", td])
            self.assertEqual(code, 2)
            self.assertIn("config_version", stderr.getvalue())


class BacklogPathFlagTests(unittest.TestCase):
    """Tests for --backlog-path plumbing on kickoff and global-merge."""

    def test_kickoff_backlog_path_passed_to_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text("# Backlog\n", encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main([
                    "kickoff", "--wave", "w-backlog",
                    "--worktree", td,
                    "--backlog-path", "BACKLOG.md",
                ])
            self.assertEqual(code, 0)
            config = kickoff_mock.call_args.args[0]
            # Relative paths resolve against the origin --worktree.
            self.assertEqual(config.backlog_path, backlog.resolve())

    def test_kickoff_backlog_path_defaults_to_none(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-nobacklog"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.backlog_path)

    def test_kickoff_missing_backlog_path_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
            ):
                code = main([
                    "kickoff", "--wave", "w-badbacklog",
                    "--worktree", td,
                    "--backlog-path", "ABSENT.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("backlog path not found", stderr.getvalue())
            kickoff_mock.assert_not_called()

    def test_global_merge_backlog_path_passed_through(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("a-integrated.md", "b-integrated.md"):
                (root / name).write_text("# report\n", encoding="utf-8")
            backlog = root / "BACKLOG.md"
            backlog.write_text("# Backlog\n", encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_global_merge", return_value=0) as gm_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(root / "a-integrated.md"), str(root / "b-integrated.md"),
                    "--output-report", "out.md",
                    "--backlog-path", "BACKLOG.md",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(gm_mock.call_args.kwargs["backlog_path"], backlog.resolve())

    def test_global_merge_undecodable_backlog_exits_2(self) -> None:
        """A backlog that exists but cannot be decoded is a usage/config failure."""
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("a-integrated.md", "b-integrated.md"):
                (root / name).write_text("# report\n", encoding="utf-8")
            (root / "BACKLOG.md").write_bytes(b"\xff\xfe not utf-8 \xff")
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(root / "a-integrated.md"), str(root / "b-integrated.md"),
                    "--output-report", "out.md",
                    "--backlog-path", "BACKLOG.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("unable to read backlog", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_global_merge_missing_backlog_path_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("a-integrated.md", "b-integrated.md"):
                (root / name).write_text("# report\n", encoding="utf-8")
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.cli.run_global_merge", return_value=0) as gm_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(root / "a-integrated.md"), str(root / "b-integrated.md"),
                    "--output-report", "out.md",
                    "--backlog-path", "ABSENT.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("backlog path not found", stderr.getvalue())
            gm_mock.assert_not_called()


class OutputRootTests(unittest.TestCase):
    """Tests for --output-root flag."""

    def test_kickoff_output_root_passed_to_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output_root = Path(td) / "custom-output"
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main([
                    "kickoff", "--wave", "w-outroot",
                    "--output-root", str(output_root),
                ])
            self.assertEqual(code, 0)
            config = kickoff_mock.call_args.args[0]
            self.assertEqual(config.output_root, output_root.resolve())

    def test_kickoff_output_root_defaults_to_none(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-noroot"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.output_root)

    def test_status_accepts_output_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output_root = Path(td) / "custom-output"
            with mock.patch("multi_agent_review.cli.run_status", return_value=0) as status_mock:
                code = main([
                    "status", "--wave", "w-outroot",
                    "--output-root", str(output_root),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(status_mock.call_args.kwargs["output_root"], output_root.resolve())

    def test_debug_accepts_output_root(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            output_root = Path(td) / "custom-output"
            with mock.patch("multi_agent_review.cli.run_debug", return_value=0) as debug_mock:
                code = main([
                    "debug", "--wave", "w-outroot",
                    "--output-root", str(output_root),
                ])
            self.assertEqual(code, 0)
            self.assertEqual(debug_mock.call_args.kwargs["output_root"], output_root.resolve())


class CliValidationTests(unittest.TestCase):
    def test_kickoff_default_lane_timeout_is_bounded(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-default"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.lane_timeout_sec, 1800)

    def test_kickoff_accepts_zero_lane_timeout(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w0", "--lane-timeout-sec", "0"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.lane_timeout_sec, 0)

    def test_kickoff_accepts_explicit_no_growth_timeout(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-ng", "--no-growth-timeout-sec", "2700"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.no_growth_timeout_sec, 2700)

    def test_kickoff_rejects_mcp_allow_without_allowlist_mode(self) -> None:
        """--mcp-allow must not be accepted under the default disable-all mode.

        An allowlist provided under disable-all silently does nothing, which
        lands users in the exact MCP failure the flag is meant to prevent.
        """
        stderr = io.StringIO()
        with (
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
            redirect_stderr(stderr),
        ):
            code = main(["kickoff", "--wave", "w-mcp-mismatch", "--mcp-allow", "notion"])
        self.assertEqual(code, 2)
        kickoff_mock.assert_not_called()
        self.assertIn("--mcp-allow requires --mcp-mode allowlist", stderr.getvalue())

    def test_kickoff_rejects_merge_mcp_allow_without_allowlist_mode(self) -> None:
        """Same coupling must hold for the merge-lane flag pair."""
        stderr = io.StringIO()
        with (
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
            redirect_stderr(stderr),
        ):
            code = main(
                ["kickoff", "--wave", "w-merge-mcp-mismatch", "--merge-mcp-allow", "notion"]
            )
        self.assertEqual(code, 2)
        kickoff_mock.assert_not_called()
        self.assertIn(
            "--merge-mcp-allow requires --merge-mcp-mode allowlist", stderr.getvalue()
        )

    def test_kickoff_accepts_mcp_allow_with_allowlist_mode(self) -> None:
        """Correct pairing passes validation and flows into KickoffConfig."""
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(
                [
                    "kickoff",
                    "--wave",
                    "w-mcp-ok",
                    "--mcp-mode",
                    "allowlist",
                    "--mcp-allow",
                    "notion,computer-use",
                    "--merge-mcp-mode",
                    "allowlist",
                    "--merge-mcp-allow",
                    "notion,computer-use",
                ]
            )
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.mcp_mode, "allowlist")
        self.assertEqual(config.mcp_allow, "notion,computer-use")
        self.assertEqual(config.merge_mcp_mode, "allowlist")
        self.assertEqual(config.merge_mcp_allow, "notion,computer-use")

    def test_kickoff_accepts_default_mcp_mode_with_empty_allow(self) -> None:
        """Default disable-all + empty allow is the documented baseline and must pass."""
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-default-mcp"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.mcp_mode, "disable-all")
        self.assertEqual(config.mcp_allow, "")
        self.assertEqual(config.merge_mcp_mode, "disable-all")
        self.assertEqual(config.merge_mcp_allow, "")

    def test_kickoff_accepts_template_selection_flags(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            templates = worktree / "templates.yaml"
            templates.write_text(
                (
                    "preflight_prompt: ok\n"
                    "templates:\n"
                    "  review.default: 'r'\n"
                    "  merge.default: 'm'\n"
                    "profiles:\n"
                    "  default:\n"
                    "    review: review.default\n"
                    "    merge: merge.default\n"
                ),
                encoding="utf-8",
            )
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main(
                    [
                        "kickoff",
                        "--wave",
                        "w-templates",
                        "--worktree",
                        str(worktree),
                        "--template-config",
                        str(templates),
                        "--template-profile",
                        "default",
                        "--review-template-name",
                        "review.default",
                        "--merge-template-name",
                        "merge.default",
                    ]
                )
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.template_config_path, templates.resolve())
        self.assertEqual(config.template_profile, "default")
        self.assertEqual(config.review_template_name, "review.default")
        self.assertEqual(config.merge_template_name, "merge.default")

    def test_kickoff_accepts_template_vars_json(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(
                [
                    "kickoff",
                    "--wave",
                    "w-vars",
                    "--template-vars-json",
                    '{"custom_note":"note","style":"strict"}',
                ]
            )
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.template_variables, {"custom_note": "note", "style": "strict"})

    def test_kickoff_rejects_invalid_template_vars_json(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "kickoff",
                    "--wave",
                    "w-bad-vars",
                    "--template-vars-json",
                    '{"custom_note": 1}',
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("template_vars_json", stderr.getvalue())

    def test_kickoff_rejects_overlapping_template_vars_sources(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            vars_file = worktree / "vars.json"
            vars_file.write_text('{"custom_note":"from-file"}', encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(
                    [
                        "kickoff",
                        "--wave",
                        "w-overlap",
                        "--worktree",
                        str(worktree),
                        "--template-vars-file",
                        str(vars_file),
                        "--template-vars-json",
                        '{"custom_note":"from-inline"}',
                    ]
                )
        self.assertEqual(code, 2)
        self.assertIn("overlap between file and inline", stderr.getvalue())

    def test_kickoff_rejects_duplicate_normalized_template_var_keys(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "kickoff",
                    "--wave",
                    "w-dupe-vars",
                    "--template-vars-json",
                    '{"key":"v1"," key ":"v2"}',
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("duplicate key after normalization", stderr.getvalue())

    def test_kickoff_runtime_error_is_reported_cleanly(self) -> None:
        stderr = io.StringIO()
        with (
            redirect_stderr(stderr),
            mock.patch("multi_agent_review.cli.run_kickoff", side_effect=RuntimeError("not a git worktree")),
        ):
            code = main(["kickoff", "--wave", "w-runtime"])
        self.assertEqual(code, 1)
        self.assertIn("kickoff failed: not a git worktree", stderr.getvalue())

    def test_kickoff_rejects_wave_path_traversal(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr), self.assertRaises(SystemExit):
            main(["kickoff", "--wave", "../bad"])
        self.assertIn("wave must match", stderr.getvalue())

    def test_list_templates_json_output(self) -> None:
        """--template-config is an OVERLAY: its entries merge onto the packaged catalog."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            templates = worktree / "templates.yaml"
            templates.write_text(
                (
                    "preflight_prompt: ok\n"
                    "templates:\n"
                    "  review.custom: 'r'\n"
                    "  merge.custom: 'm'\n"
                    "profiles:\n"
                    "  default:\n"
                    "    review: review.custom\n"
                    "    merge: merge.custom\n"
                ),
                encoding="utf-8",
            )
            stdout = io.StringIO()
            with mock.patch("sys.stdout", stdout):
                code = main(
                    [
                        "list-templates",
                        "--worktree",
                        str(worktree),
                        "--template-config",
                        str(templates),
                        "--output",
                        "json",
                    ]
                )
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        # Overlay entries are present ...
        self.assertIn("review.custom", payload["templates"])
        self.assertIn("merge.custom", payload["templates"])
        # ... alongside packaged entries (overlay semantics, not replacement).
        self.assertIn("review.default", payload["templates"])
        self.assertIn("fix.default", payload["templates"])
        # The overlay's default profile wins over the packaged one.
        self.assertEqual(payload["profiles"]["default"]["review"], "review.custom")
        self.assertEqual(payload["template_config_path"], str(templates.resolve()))

    def test_smoke_prompts_writes_profile_prompt_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            templates = worktree / "templates.yaml"
            templates.write_text(
                (
                    "preflight_prompt: ok\n"
                    "templates:\n"
                    "  review.default: 'review $provider_name $custom_note'\n"
                    "  merge.default: 'merge $integrated_report_path $custom_note'\n"
                    "profiles:\n"
                    "  default:\n"
                    "    review: review.default\n"
                    "    merge: merge.default\n"
                ),
                encoding="utf-8",
            )
            output_dir = worktree / "smoke"
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(
                    [
                        "smoke-prompts",
                        "--worktree",
                        str(worktree),
                        "--template-config",
                        str(templates),
                        "--template-vars-json",
                        '{"custom_note":"X"}',
                        "--output-dir",
                        str(output_dir),
                        "--output",
                        "json",
                    ]
                )
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            rendered = payload["rendered"][0]
            codex_path = Path(rendered["codex_prompt_path"])
            merge_path = Path(rendered["merge_prompt_path"])
            self.assertTrue(codex_path.exists())
            self.assertTrue(merge_path.exists())
            self.assertIn("Codex X", codex_path.read_text(encoding="utf-8"))
            self.assertIn("X", merge_path.read_text(encoding="utf-8"))

    def test_claude_launch_lane_requires_stream_file(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "launch-lane",
                    "--lane",
                    "claude",
                    "--provider",
                    "claude",
                    "--worktree",
                    "/tmp",
                    "--prompt-file",
                    "/tmp/prompt.txt",
                    "--report-file",
                    "/tmp/report.md",
                    "--log-file",
                    "/tmp/lane.log",
                    "--exit-file",
                    "/tmp/lane.exit",
                    "--claude-mcp-config",
                    "/tmp/mcp.json",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("requires --stream-file", stderr.getvalue())

    def test_claude_launch_lane_requires_mcp_config(self) -> None:
        stderr = io.StringIO()
        with redirect_stderr(stderr):
            code = main(
                [
                    "launch-lane",
                    "--lane",
                    "claude",
                    "--provider",
                    "claude",
                    "--worktree",
                    "/tmp",
                    "--prompt-file",
                    "/tmp/prompt.txt",
                    "--report-file",
                    "/tmp/report.md",
                    "--log-file",
                    "/tmp/lane.log",
                    "--exit-file",
                    "/tmp/lane.exit",
                    "--stream-file",
                    "/tmp/stream.jsonl",
                ]
            )
        self.assertEqual(code, 2)
        self.assertIn("requires --claude-mcp-config", stderr.getvalue())

    def test_launch_lane_resolves_relative_paths_from_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")
            (root / "mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")

            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main(
                    [
                        "launch-lane",
                        "--lane",
                        "claude",
                        "--provider",
                        "claude",
                        "--worktree",
                        str(root),
                        "--prompt-file",
                        "prompt.txt",
                        "--report-file",
                        "report.md",
                        "--log-file",
                        "lane.log",
                        "--exit-file",
                        "lane.exit",
                        "--stream-file",
                        "stream.jsonl",
                        "--claude-mcp-config",
                        "mcp.json",
                    ]
                )
                self.assertEqual(code, 0)
                spec = run_lane_mock.call_args.args[0]
                self.assertEqual(spec.prompt_file, (root / "prompt.txt").resolve())
                self.assertEqual(spec.report_file, (root / "report.md").resolve())
                self.assertEqual(spec.log_file, (root / "lane.log").resolve())
                self.assertEqual(spec.exit_file, (root / "lane.exit").resolve())
                self.assertEqual(spec.stream_file, (root / "stream.jsonl").resolve())

    def test_launch_lane_accepts_zero_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")

            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main(
                    [
                        "launch-lane",
                        "--lane",
                        "codex",
                        "--provider",
                        "codex",
                        "--worktree",
                        str(root),
                        "--prompt-file",
                        "prompt.txt",
                        "--report-file",
                        "report.md",
                        "--log-file",
                        "lane.log",
                        "--exit-file",
                        "lane.exit",
                        "--timeout-sec",
                        "0",
                    ]
                )
                self.assertEqual(code, 0)
                self.assertEqual(run_lane_mock.call_args.kwargs["timeout_sec"], 0)

    def test_launch_lane_accepts_explicit_no_growth_timeout(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")

            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main(
                    [
                        "launch-lane",
                        "--lane",
                        "codex",
                        "--provider",
                        "codex",
                        "--worktree",
                        str(root),
                        "--prompt-file",
                        "prompt.txt",
                        "--report-file",
                        "report.md",
                        "--log-file",
                        "lane.log",
                        "--exit-file",
                        "lane.exit",
                        "--no-growth-timeout-sec",
                        "2700",
                    ]
                )
                self.assertEqual(code, 0)
                self.assertEqual(run_lane_mock.call_args.kwargs["no_growth_timeout_sec"], 2700)

    def test_launch_lane_normalizes_internal_nonzero_exit_to_1(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.cli.run_lane", return_value=127),
            ):
                code = main(
                    [
                        "launch-lane",
                        "--lane",
                        "codex",
                        "--provider",
                        "codex",
                        "--worktree",
                        str(root),
                        "--prompt-file",
                        "prompt.txt",
                        "--report-file",
                        "report.md",
                        "--log-file",
                        "lane.log",
                        "--exit-file",
                        "lane.exit",
                    ]
                )
        self.assertEqual(code, 1)
        self.assertIn("lane_exit=127", stderr.getvalue())
        self.assertIn("lane.exit", stderr.getvalue())

    def test_launch_lane_rejects_when_claude_mcp_flags_are_set(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")
            (root / "mcp.json").write_text('{"mcpServers":{}}', encoding="utf-8")
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.cli.run_lane", return_value=0),
            ):
                code = main(
                    [
                        "launch-lane",
                        "--lane",
                        "claude",
                        "--provider",
                        "claude",
                        "--worktree",
                        str(root),
                        "--prompt-file",
                        "prompt.txt",
                        "--report-file",
                        "report.md",
                        "--log-file",
                        "lane.log",
                        "--exit-file",
                        "lane.exit",
                        "--stream-file",
                        "stream.jsonl",
                        "--claude-mcp-config",
                        "mcp.json",
                        "--mcp-mode",
                        "allowlist",
                            "--mcp-allow",
                            "notion",
                        ]
                    )
        self.assertEqual(code, 2)
        self.assertIn("requires --mcp-mode disable-all", stderr.getvalue())


class ListLensesTests(unittest.TestCase):
    """Tests for the list-lenses subcommand (layered catalog discovery)."""

    OVERLAY_WITH_LENS = (
        "templates:\n"
        "  review.ascii: 'ascii review $wave'\n"
        "lenses:\n"
        "  ascii-hygiene:\n"
        "    description: Flag non-ASCII characters in code and docs\n"
        "    keywords: [ascii, unicode]\n"
        "    review_template: review.ascii\n"
        "default_lens: ascii-hygiene\n"
    )

    def _write_worktree_overlay(self, worktree: Path, text: str) -> Path:
        overlay = worktree / ".multi-agent-review" / "prompt-templates.yaml"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(text, encoding="utf-8")
        return overlay

    def test_list_lenses_json_output_with_project_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            overlay = self._write_worktree_overlay(worktree, self.OVERLAY_WITH_LENS)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["list-lenses", "--worktree", str(worktree), "--output", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["overlay_config_path"], str(overlay.resolve()))
        self.assertEqual(payload["default_lens"], "ascii-hygiene")
        lens = payload["lenses"]["ascii-hygiene"]
        self.assertEqual(lens["description"], "Flag non-ASCII characters in code and docs")
        self.assertEqual(lens["keywords"], ["ascii", "unicode"])
        self.assertEqual(lens["review_template"], "review.ascii")
        self.assertIsNone(lens["merge_template"])
        self.assertEqual(lens["source"], "project")
        # Any lens NOT supplied by the overlay must attribute to the packaged layer.
        for name, entry in payload["lenses"].items():
            if name != "ascii-hygiene":
                self.assertEqual(entry["source"], "packaged")

    def test_list_lenses_text_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, self.OVERLAY_WITH_LENS)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["list-lenses", "--worktree", str(worktree)])
        self.assertEqual(code, 0)
        text = stdout.getvalue()
        self.assertIn("default_lens=ascii-hygiene", text)
        self.assertIn("- ascii-hygiene [project]: Flag non-ASCII characters in code and docs", text)
        self.assertIn("keywords: ascii, unicode", text)
        self.assertIn("review_template: review.ascii", text)

    def test_list_lenses_without_overlay(self) -> None:
        """A bare worktree lists only packaged-layer lenses (possibly none)."""
        with tempfile.TemporaryDirectory() as td:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["list-lenses", "--worktree", td, "--output", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertIsNone(payload["overlay_config_path"])
        for entry in payload["lenses"].values():
            self.assertEqual(entry["source"], "packaged")

    def test_list_lenses_packaged_example_lenses_attributed(self) -> None:
        """The Stage 3 packaged lenses are visible and attributed to the packaged layer."""
        with tempfile.TemporaryDirectory() as td:
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["list-lenses", "--worktree", td, "--output", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        for name in ("security", "data-eng-patterns"):
            self.assertIn(name, payload["lenses"])
            self.assertEqual(payload["lenses"][name]["source"], "packaged")
        self.assertEqual(payload["lenses"]["security"]["review_template"], "review.security")
        self.assertEqual(
            payload["lenses"]["data-eng-patterns"]["review_template"],
            "review.data-eng-patterns",
        )

    def test_list_lenses_overlay_redefines_packaged_lens(self) -> None:
        """An overlay redefining a packaged lens name reports the project layer."""
        overlay_text = (
            "lenses:\n"
            "  security:\n"
            "    description: Project-tuned security review\n"
            "    review_template: review.security\n"
        )
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, overlay_text)
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["list-lenses", "--worktree", str(worktree), "--output", "json"])
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        security = payload["lenses"]["security"]
        self.assertEqual(security["source"], "project")
        self.assertEqual(security["description"], "Project-tuned security review")
        # A packaged lens the overlay does NOT touch still attributes to packaged.
        self.assertEqual(payload["lenses"]["data-eng-patterns"]["source"], "packaged")

    def test_list_lenses_explicit_template_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            explicit = worktree / "explicit-templates.yaml"
            explicit.write_text(self.OVERLAY_WITH_LENS, encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(
                    [
                        "list-lenses",
                        "--worktree",
                        str(worktree),
                        "--template-config",
                        str(explicit),
                        "--output",
                        "json",
                    ]
                )
        self.assertEqual(code, 0)
        payload = json.loads(stdout.getvalue())
        self.assertEqual(payload["overlay_config_path"], str(explicit.resolve()))
        self.assertEqual(payload["lenses"]["ascii-hygiene"]["source"], "project")

    def test_list_lenses_invalid_catalog_fails_cleanly(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(
                worktree,
                (
                    "lenses:\n"
                    "  broken:\n"
                    "    description: Dangling reference\n"
                    "    review_template: review.nonexistent\n"
                ),
            )
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(["list-lenses", "--worktree", str(worktree), "--output", "json"])
        self.assertEqual(code, 2)
        self.assertIn("list-lenses failed", stderr.getvalue())
        self.assertIn("review.nonexistent", stderr.getvalue())


class KickoffLensValidationTests(unittest.TestCase):
    """Kickoff must fail fast on unknown --lens values instead of silently
    producing a plain review with no lens-scoped criteria."""

    OVERLAY_WITH_LENS = (
        "templates:\n"
        "  review.ascii: 'ascii review $wave'\n"
        "lenses:\n"
        "  ascii-hygiene:\n"
        "    description: Flag non-ASCII characters in code and docs\n"
        "    review_template: review.ascii\n"
    )

    BROKEN_OVERLAY = (
        "lenses:\n"
        "  broken:\n"
        "    description: Dangling reference\n"
        "    review_template: review.nonexistent\n"
    )

    def _write_worktree_overlay(self, worktree: Path, text: str) -> None:
        overlay = worktree / ".multi-agent-review" / "prompt-templates.yaml"
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(text, encoding="utf-8")

    def test_kickoff_rejects_unknown_lens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, self.OVERLAY_WITH_LENS)
            stderr = io.StringIO()
            with (
                mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
                redirect_stderr(stderr),
            ):
                code = main(
                    [
                        "kickoff",
                        "--wave",
                        "w-lens-typo",
                        "--worktree",
                        str(worktree),
                        "--lens",
                        "typo-name",
                    ]
                )
            self.assertEqual(code, 2)
            kickoff_mock.assert_not_called()
            message = stderr.getvalue()
            self.assertIn("unknown lens 'typo-name'", message)
            self.assertIn("available lenses:", message)
            self.assertIn("ascii-hygiene", message)
            self.assertIn("list-lenses", message)

    def test_kickoff_accepts_known_lens(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, self.OVERLAY_WITH_LENS)
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main(
                    [
                        "kickoff",
                        "--wave",
                        "w-lens-ok",
                        "--worktree",
                        str(worktree),
                        "--lens",
                        "ascii-hygiene",
                    ]
                )
            self.assertEqual(code, 0)
            config = kickoff_mock.call_args.args[0]
            self.assertEqual(config.lens, "ascii-hygiene")

    def test_kickoff_omitted_lens_skips_validation(self) -> None:
        """Without --lens the catalog must not be loaded at the CLI layer."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, self.BROKEN_OVERLAY)
            with (
                mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
                mock.patch(
                    "multi_agent_review.cli.load_layered_template_catalog_info"
                ) as load_mock,
            ):
                code = main(
                    ["kickoff", "--wave", "w-no-lens", "--worktree", str(worktree)]
                )
            self.assertEqual(code, 0)
            kickoff_mock.assert_called_once()
            load_mock.assert_not_called()

    def test_kickoff_broken_catalog_with_lens_defers_to_run_kickoff(self) -> None:
        """A catalog that fails to load must not be rejected at the CLI layer:
        run_kickoff owns that failure mode (blocker=template_config_invalid)."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_worktree_overlay(worktree, self.BROKEN_OVERLAY)
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main(
                    [
                        "kickoff",
                        "--wave",
                        "w-lens-broken-catalog",
                        "--worktree",
                        str(worktree),
                        "--lens",
                        "x",
                    ]
                )
            self.assertEqual(code, 0)
            kickoff_mock.assert_called_once()
            config = kickoff_mock.call_args.args[0]
            self.assertEqual(config.lens, "x")


class CliReviewWorktreeTests(unittest.TestCase):
    def test_kickoff_default_review_worktree_is_none(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-default-wt"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.review_worktree)

    def test_kickoff_review_worktree_auto(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-auto-wt", "--review-worktree", "auto"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.review_worktree, "auto")

    def test_kickoff_review_worktree_explicit_path(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-explicit-wt", "--review-worktree", "/tmp/my-wt"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.review_worktree, "/tmp/my-wt")

    def test_kickoff_default_materialize_files_path_is_none(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-default-mat", "--review-worktree", "auto"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.materialize_files_path)

    def test_kickoff_materialize_files_path_resolved_against_worktree(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
                code = main([
                    "kickoff", "--wave", "w-mat",
                    "--worktree", str(worktree),
                    "--review-worktree", "auto",
                    "--materialize-files-path", "union.txt",
                ])
            self.assertEqual(code, 0)
            config = kickoff_mock.call_args.args[0]
            self.assertEqual(config.materialize_files_path, (worktree / "union.txt").resolve())

    def test_kickoff_materialize_files_path_requires_review_worktree(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
            redirect_stderr(stderr),
        ):
            code = main(["kickoff", "--wave", "w-mat-bad", "--materialize-files-path", "union.txt"])
        self.assertEqual(code, 2)
        kickoff_mock.assert_not_called()
        self.assertIn("--materialize-files-path requires --review-worktree", stderr.getvalue())


class TestMutationGuardIgnore(unittest.TestCase):
    def test_mutation_guard_ignore_parsed_to_kickoff_config(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main([
                "kickoff", "--wave", "w-guard",
                "--mutation-guard-ignore", "scratch/,notes.md, tmp/extra.txt",
            ])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertEqual(config.mutation_guard_ignores, ["scratch/", "notes.md", "tmp/extra.txt"])

    def test_mutation_guard_ignore_none_when_absent(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-no-guard"])
        self.assertEqual(code, 0)
        config = kickoff_mock.call_args.args[0]
        self.assertIsNone(config.mutation_guard_ignores)

    def test_mutation_guard_ignore_in_launch_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")

            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "launch-lane",
                    "--lane", "codex",
                    "--provider", "codex",
                    "--worktree", str(root),
                    "--prompt-file", "prompt.txt",
                    "--report-file", "report.md",
                    "--log-file", "lane.log",
                    "--exit-file", "lane.exit",
                    "--mutation-guard-ignore", "scratch/,notes.md",
                ])
            self.assertEqual(code, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.extra_fingerprint_ignores, (Path("scratch/"), Path("notes.md")))

    def test_mutation_guard_ignore_empty_in_launch_lane_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")

            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "launch-lane",
                    "--lane", "codex",
                    "--provider", "codex",
                    "--worktree", str(root),
                    "--prompt-file", "prompt.txt",
                    "--report-file", "report.md",
                    "--log-file", "lane.log",
                    "--exit-file", "lane.exit",
                ])
            self.assertEqual(code, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.extra_fingerprint_ignores, ())


class GlobalMergeCliTests(unittest.TestCase):
    """Tests for the global-merge subcommand."""

    def _make_reports(self, root: Path, names: list[str]) -> list[Path]:
        paths: list[Path] = []
        for name in names:
            path = root / name
            path.write_text(f"# report {name}\n", encoding="utf-8")
            paths.append(path)
        return paths

    def test_rejects_fewer_than_two_reports(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("at least 2", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_missing_report_path(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(root / "does-not-exist.md"),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("not found", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_output_report_colliding_with_input(self) -> None:
        """--output-report identical to an input report must be rejected.

        run_lane unlinks report_file during setup, so an output/input collision
        would delete a completed per-kickoff report before the merge consumes
        it. The check runs before dispatch, so run_lane is never called.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", str(reports[0]),
                ])
            self.assertEqual(code, 2)
            self.assertIn("must differ from every --reports path", stderr.getvalue())
            self.assertIn(str(reports[0]), stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_output_report_colliding_via_relative_alias(self) -> None:
        """A relative --output-report that resolves onto an input path is rejected.

        Both sides are resolved before comparison, so a relative spelling of an
        absolute input path still trips the collision guard.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    # worktree-relative spelling of reports[1] (an absolute path)
                    "--output-report", "b-integrated.md",
                ])
            self.assertEqual(code, 2)
            self.assertIn("must differ from every --reports path", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_prompt_includes_all_report_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 0)
            prompt = (
                root / "tmp" / "collaborations" / "jobs" / "w-gm" / "prompt-global-merge.txt"
            ).read_text(encoding="utf-8")
            for report in reports:
                self.assertIn(str(report), prompt)

    def test_dispatches_merge_lane_spec(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.lane, "global-merge")
            self.assertEqual(spec.report_kind, "merge")
            self.assertEqual(spec.provider, "codex")
            self.assertEqual(spec.report_file, _resolve(root, "out.md"))
            self.assertIsNone(spec.stream_file)

    def test_claude_provider_builds_stream_and_mcp_config(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--provider", "claude",
                ])
            self.assertEqual(code, 0)
            spec = run_lane_mock.call_args.args[0]
            self.assertEqual(spec.provider, "claude")
            self.assertIsNotNone(spec.stream_file)
            mcp_config = run_lane_mock.call_args.kwargs["claude_mcp_config"]
            self.assertIsNotNone(mcp_config)
            self.assertTrue(mcp_config.is_file())

    def test_default_mcp_mode_disables_all(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(run_lane_mock.call_args.kwargs["mcp_mode"], "disable-all")
            self.assertEqual(run_lane_mock.call_args.kwargs["mcp_allow"], "")

    def test_mcp_flags_forwarded_to_run_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            with mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--mcp-mode", "allowlist",
                    "--mcp-allow", "computer-use",
                ])
            self.assertEqual(code, 0)
            self.assertEqual(run_lane_mock.call_args.kwargs["mcp_mode"], "allowlist")
            self.assertEqual(run_lane_mock.call_args.kwargs["mcp_allow"], "computer-use")

    def test_claude_provider_rejects_non_default_mcp(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--provider", "claude",
                    "--mcp-mode", "allowlist",
                    "--mcp-allow", "computer-use",
                ])
            self.assertEqual(code, 2)
            self.assertIn("disable-all", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_mcp_allow_without_allowlist_mode(self) -> None:
        """--mcp-allow under a non-allowlist mode must be rejected (codex path).

        Mirrors kickoff's coupling guard: --mcp-allow only takes effect under
        allowlist mode, so a value under the default disable-all mode would be
        silently ignored -- users could believe MCP access is enabled when it
        is not.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--mcp-allow", "notion",
                ])
            self.assertEqual(code, 2)
            self.assertIn("--mcp-allow requires --mcp-mode allowlist", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_auto_mcp_mode(self) -> None:
        """global-merge has no auto choice: it is a single-lane command with no
        preflight/fallback machinery, so auto would be a trap. argparse rejects
        the value before any dispatch.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with redirect_stderr(stderr), self.assertRaises(SystemExit) as ctx:
                main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--mcp-mode", "auto",
                ])
            self.assertEqual(ctx.exception.code, 2)
            self.assertIn("--mcp-mode", stderr.getvalue())

    def test_rejects_reserved_input_reports_md_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--template-vars-json", json.dumps({"input_reports_md": "smuggled"}),
                ])
            self.assertEqual(code, 2)
            self.assertIn("input_reports_md", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_rejects_reserved_output_report_path_override(self) -> None:
        """--template-vars-json cannot redirect the reserved output_report_path.

        Guards the anti-smuggling contract for the canonical output path, which
        was overridable because output_report_path is also an optional variable.
        """
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=0) as run_lane_mock,
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                    "--template-vars-json", json.dumps({"output_report_path": "/tmp/smuggled.md"}),
                ])
            self.assertEqual(code, 2)
            self.assertIn("output_report_path", stderr.getvalue())
            run_lane_mock.assert_not_called()

    def test_exit_code_propagation(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            reports = self._make_reports(root, ["a-integrated.md", "b-integrated.md"])
            stderr = io.StringIO()
            with (
                redirect_stderr(stderr),
                mock.patch("multi_agent_review.workflow.run_lane", return_value=127),
            ):
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(reports[0]), str(reports[1]),
                    "--output-report", "out.md",
                ])
            self.assertEqual(code, 1)
            self.assertIn("lane_exit=127", stderr.getvalue())


_BACKLOG_SAMPLE = """\
# Backlog

## Correctness

### tracked-entry-one

- Severity: P2
- Problem: an already tracked defect.
- Risk: r.
- Fix direction: f.

## Resolved

### resolved-entry-one

- Severity: P3
- Problem: fixed long ago.
- Resolution: done.
"""


def _backlog_item(title: str = "New finding one", slug: str | None = None) -> dict:
    item = {
        "title": title,
        "severity": "P2",
        "problem": "p.",
        "risk": "r.",
        "fix_direction": "f.",
        "origin": "review w-test (2026-07-03)",
    }
    if slug is not None:
        item["slug"] = slug
    return item


class BacklogDigestCliTests(unittest.TestCase):
    def test_text_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["backlog-digest", "--path", str(backlog)])
            self.assertEqual(code, 0)
            output = stdout.getvalue()
            self.assertIn("- tracked-entry-one [P2] -- an already tracked defect.", output)
            self.assertNotIn("resolved-entry-one", output)

    def test_include_resolved(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["backlog-digest", "--path", str(backlog), "--include-resolved"])
            self.assertEqual(code, 0)
            self.assertIn("resolved-entry-one", stdout.getvalue())

    def test_json_output_shape(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["backlog-digest", "--path", str(backlog), "--output", "json"])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["path"], str(backlog.resolve()))
            self.assertIn("tracked-entry-one", payload["digest"])
            slugs = [entry["slug"] for entry in payload["entries"]]
            self.assertEqual(slugs, ["tracked-entry-one", "resolved-entry-one"])
            self.assertTrue(payload["entries"][1]["resolved"])

    def test_missing_path_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(["backlog-digest", "--path", str(Path(td) / "absent.md")])
            self.assertEqual(code, 2)
            self.assertIn("unable to read backlog", stderr.getvalue())

    def test_root_discovery(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["backlog-digest", "--root", td, "--output", "json"])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["path"], str(backlog.resolve()))
            self.assertIn("tracked-entry-one", payload["digest"])

    def test_root_discovery_miss_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main(["backlog-digest", "--root", td])
            self.assertEqual(code, 2)
            self.assertIn("no backlog.md", stderr.getvalue())

    def test_path_and_root_are_mutually_exclusive(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "backlog-digest",
                    "--path", str(Path(td) / "BACKLOG.md"),
                    "--root", td,
                ])
            self.assertEqual(code, 2)
            self.assertIn("exactly one of --path or --root", stderr.getvalue())

    def test_empty_backlog_emits_placeholder(self) -> None:
        """A checked-but-empty backlog must not inject an empty digest: empty
        reads downstream as 'no backlog provided'."""
        with tempfile.TemporaryDirectory() as td:
            backlog = Path(td) / "BACKLOG.md"
            backlog.write_text("# Backlog\n\n## Resolved\n\n### done-item\n\n- Problem: p.\n", encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main(["backlog-digest", "--path", str(backlog)])
            self.assertEqual(code, 0)
            self.assertIn("(backlog provided; no unresolved entries)", stdout.getvalue())


class BacklogAppendCliTests(unittest.TestCase):
    def _write_entries(self, root: Path, items: list[dict]) -> Path:
        entries_path = root / "entries.json"
        entries_path.write_text(json.dumps(items), encoding="utf-8")
        return entries_path

    def test_append_happy_path_json_output(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backlog = root / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            entries_path = self._write_entries(root, [_backlog_item()])
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "backlog-append",
                    "--path", str(backlog),
                    "--entries-json", str(entries_path),
                    "--output", "json",
                ])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["appended"], ["new-finding-one"])
            self.assertEqual(payload["skipped_duplicates"], [])
            text = backlog.read_text(encoding="utf-8")
            self.assertIn("### new-finding-one", text)
            self.assertLess(text.index("### new-finding-one"), text.index("## Resolved"))

    def test_all_duplicates_is_success(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backlog = root / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            entries_path = self._write_entries(root, [_backlog_item(slug="tracked-entry-one")])
            before = backlog.read_text(encoding="utf-8")
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "backlog-append",
                    "--path", str(backlog),
                    "--entries-json", str(entries_path),
                    "--output", "json",
                ])
            self.assertEqual(code, 0)
            payload = json.loads(stdout.getvalue())
            self.assertEqual(payload["appended"], [])
            self.assertEqual(payload["skipped_duplicates"], ["tracked-entry-one"])
            self.assertEqual(backlog.read_text(encoding="utf-8"), before)

    def test_creates_missing_backlog_file(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backlog = root / "BACKLOG.md"
            entries_path = self._write_entries(root, [_backlog_item()])
            stdout = io.StringIO()
            with redirect_stdout(stdout):
                code = main([
                    "backlog-append",
                    "--path", str(backlog),
                    "--entries-json", str(entries_path),
                ])
            self.assertEqual(code, 0)
            text = backlog.read_text(encoding="utf-8")
            self.assertTrue(text.startswith("# Backlog"))
            self.assertIn("### new-finding-one", text)
            self.assertIn("appended=1", stdout.getvalue())

    def test_missing_entries_json_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "backlog-append",
                    "--path", str(root / "BACKLOG.md"),
                    "--entries-json", str(root / "absent.json"),
                ])
            self.assertEqual(code, 2)
            self.assertIn("unable to read --entries-json", stderr.getvalue())

    def test_malformed_entries_json_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            entries_path = root / "entries.json"
            entries_path.write_text('[{"title": "T"}]', encoding="utf-8")
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "backlog-append",
                    "--path", str(root / "BACKLOG.md"),
                    "--entries-json", str(entries_path),
                ])
            self.assertEqual(code, 2)
            self.assertIn("severity", stderr.getvalue())
            self.assertFalse((root / "BACKLOG.md").exists())

    def test_resolved_section_exits_2(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            backlog = root / "BACKLOG.md"
            backlog.write_text(_BACKLOG_SAMPLE, encoding="utf-8")
            before = backlog.read_text(encoding="utf-8")
            entries_path = self._write_entries(root, [_backlog_item()])
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                code = main([
                    "backlog-append",
                    "--path", str(backlog),
                    "--entries-json", str(entries_path),
                    "--section", "Resolved",
                ])
            self.assertEqual(code, 2)
            self.assertIn("Resolved", stderr.getvalue())
            self.assertEqual(backlog.read_text(encoding="utf-8"), before)


def _resolve(worktree: Path, relative: str) -> Path:
    return (worktree / relative).resolve()


class CleanupReviewWorktreesCliTests(unittest.TestCase):
    """CLI wiring for the cleanup-review-worktrees maintenance subcommand."""

    def test_default_is_dry_run(self) -> None:
        with mock.patch(
            "multi_agent_review.cli.run_cleanup_review_worktrees", return_value=0
        ) as cleanup_mock:
            code = main(["cleanup-review-worktrees", "--worktree", "."])
        self.assertEqual(code, 0)
        self.assertFalse(cleanup_mock.call_args.kwargs["remove"])

    def test_remove_flag_forwarded(self) -> None:
        with mock.patch(
            "multi_agent_review.cli.run_cleanup_review_worktrees", return_value=0
        ) as cleanup_mock:
            code = main(["cleanup-review-worktrees", "--worktree", ".", "--remove"])
        self.assertEqual(code, 0)
        self.assertTrue(cleanup_mock.call_args.kwargs["remove"])

    def test_exit_code_propagates(self) -> None:
        with mock.patch(
            "multi_agent_review.cli.run_cleanup_review_worktrees", return_value=1
        ):
            code = main(["cleanup-review-worktrees", "--remove"])
        self.assertEqual(code, 1)


class InitCommandTests(unittest.TestCase):
    """Tests for the `init` scaffolding subcommand."""

    def _capture_main(self, argv: list[str]) -> tuple[int, str]:
        out = io.StringIO()
        with redirect_stdout(out):
            code = main(argv)
        return code, out.getvalue()

    def test_scaffolds_config_and_example(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            code, out = self._capture_main(["init", "--worktree", td])
            self.assertEqual(code, 0)
            config_path = Path(td) / ".multi-agent-review" / "config.json"
            example_path = Path(td) / ".multi-agent-review" / "criteria" / "example.md.disabled"
            self.assertTrue(config_path.is_file())
            self.assertTrue(example_path.is_file())
            self.assertIn("created", out)

    def test_config_is_valid_json_with_version(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._capture_main(["init", "--worktree", td])
            config_path = Path(td) / ".multi-agent-review" / "config.json"
            data = json.loads(config_path.read_text(encoding="utf-8"))
            self.assertEqual(data["config_version"], 2)
            for key in (
                "cli_path", "worktree_root",
                "review_standard_path", "default_lens", "backlog",
            ):
                self.assertIn(key, data)
            # null means run-time CLI discovery. The config is checked in, so the
            # scaffold must not name a path that only exists in some clones.
            self.assertIsNone(data["cli_path"])
            # artifact_root was removed: it was documented/scaffolded but no
            # engine code ever consumed it (see BACKLOG artifact-root-config).
            self.assertNotIn("artifact_root", data)

    def test_example_is_discovery_inert(self) -> None:
        """The scaffolded example must not be picked up until renamed to .md."""
        with tempfile.TemporaryDirectory() as td:
            self._capture_main(["init", "--worktree", td])
            from multi_agent_review.templates import discover_criteria_chunks

            self.assertEqual(discover_criteria_chunks(Path(td)), [])

    def test_activated_example_applies_to_packaged_security_lens(self) -> None:
        """Renaming the scaffolded example to a plain .md activates it against the
        packaged security lens, which dispatches review.security -- not
        review.default. Pins the scaffold's `templates:` scope to the lens it
        claims to apply to."""
        with tempfile.TemporaryDirectory() as td:
            self._capture_main(["init", "--worktree", td])
            criteria_dir = Path(td) / ".multi-agent-review" / "criteria"
            (criteria_dir / "example.md.disabled").rename(criteria_dir / "security.md")

            from multi_agent_review.templates import (
                assemble_criteria,
                discover_criteria_chunks,
                load_layered_template_catalog,
            )

            chunks = discover_criteria_chunks(Path(td))
            self.assertEqual(len(chunks), 1)

            # The packaged security lens dispatches review.security; the scaffold
            # example scopes `templates: [review.security]` to match it.
            catalog = load_layered_template_catalog(Path(td))
            self.assertEqual(catalog.lenses["security"].review_template, "review.security")

            security_template = catalog.lenses["security"].review_template
            self.assertTrue(
                assemble_criteria(chunks, lens="security", template=security_template),
                "activated example must inject on the security lane",
            )
            # It must NOT leak onto the default correctness lane.
            self.assertFalse(
                assemble_criteria(chunks, lens=None, template="review.default"),
                "example scoped to review.security must not inject on review.default",
            )

    def test_example_config_matches_init_scaffold(self) -> None:
        """The standalone example config must not drift from the init scaffold.

        The scaffold may carry `_`-prefixed helper keys (ignored by the loader);
        the example omits those. Every other key and its value must match
        exactly so a consumer copying the example gets the same config init
        would produce.
        """
        # tests/ -> multi_agent_review/ -> src/ -> repo root
        repo_root = Path(__file__).resolve().parents[3]
        example_path = repo_root / "examples" / "multi-agent-review-config.example.json"
        example = json.loads(example_path.read_text(encoding="utf-8"))
        with tempfile.TemporaryDirectory() as td:
            self._capture_main(["init", "--worktree", td])
            scaffold = json.loads(
                (Path(td) / ".multi-agent-review" / "config.json").read_text(encoding="utf-8")
            )
        scaffold_values = {k: v for k, v in scaffold.items() if not k.startswith("_")}
        self.assertEqual(example, scaffold_values)

    def test_never_overwrites_existing_files(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            config_path = Path(td) / ".multi-agent-review" / "config.json"
            config_path.parent.mkdir(parents=True)
            config_path.write_text('{"custom": true}', encoding="utf-8")
            code, out = self._capture_main(["init", "--worktree", td])
            self.assertEqual(code, 0)
            self.assertIn("skipped", out)
            # Existing content is preserved untouched.
            self.assertEqual(json.loads(config_path.read_text(encoding="utf-8")), {"custom": True})

    def test_idempotent_second_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self._capture_main(["init", "--worktree", td])
            code, out = self._capture_main(["init", "--worktree", td])
            self.assertEqual(code, 0)
            self.assertIn("skipped", out)


class CliPathDocsContractTests(unittest.TestCase):
    """Pin the machine-independent `cli_path` contract in the skill and guide.

    `.multi-agent-review/config.json` is checked in and shared. The skill used
    to persist whatever CLI path it discovered (an absolute plugin-cache or PATH
    location) into `cli_path`, which broke every other clone and the same clone
    after the next plugin update. The skill's behavior is its Markdown, so these
    assertions guard the text against a regression to that instruction.
    """

    # tests/ -> multi_agent_review/ -> src/ -> repo root
    REPO_ROOT = Path(__file__).resolve().parents[3]
    SKILL_MD = REPO_ROOT / "skills" / "multi-review" / "SKILL.md"
    USER_GUIDE = REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.md"

    def test_skill_md_never_persists_discovered_cli_path(self) -> None:
        text = self.SKILL_MD.read_text(encoding="utf-8")
        # The retired persist-on-discovery instructions must not reappear.
        self.assertNotIn("persist the resolved value to `cli_path`", text)
        self.assertNotIn("writes this file incrementally", text)
        self.assertIn("override, not a cache", text)
        self.assertIn("Never write a discovered path to `cli_path`", text)

    def test_documented_schemas_default_cli_path_to_null(self) -> None:
        for doc in (self.SKILL_MD, self.USER_GUIDE):
            text = doc.read_text(encoding="utf-8")
            with self.subTest(doc=doc.name):
                self.assertIn('"cli_path": null,', text)
                self.assertNotIn('"cli_path": "./bin/multi-agent-review"', text)


_HEALTHY_CODEX_CATALOG = json.dumps(
    {
        "models": [
            {
                "slug": "top-model",
                "priority": 1,
                "visibility": "list",
                "supported_reasoning_levels": [{"effort": "xhigh"}],
            }
        ]
    }
)


def _override_probes(calls: list[list[str]]) -> list[list[str]]:
    """Return the recorded ``codex mcp list`` calls that carry enabled=false."""
    return [
        args for args in calls
        if args[-3:] == ["mcp", "list", "--json"]
        and any("enabled=false" in arg for arg in args)
    ]


class DoctorCommandTests(unittest.TestCase):
    """Tests for the `doctor` preflight subcommand with a controlled environment."""

    def _run_doctor(
        self,
        argv,
        *,
        present,
        codex_home,
        claudecode,
        git_worktree_ok=True,
        codex_mcp_stdout='[{"name": "notion"}]',
        codex_mcp_returncode=0,
        codex_mcp_raises=None,
        codex_probe_returncode=0,
        codex_probe_stderr="",
        codex_probe_raises=None,
        codex_plugin_servers=(),
        codex_plugins_flag_ignored=False,
        codex_plugins_off_raises=None,
        codex_catalog_stdout=_HEALTHY_CODEX_CATALOG,
        claude_version_stdout="2.1.332 (Claude Code)\n",
        calls=None,
        extra_env=None,
    ):
        """Run doctor with a fully faked PATH / home / env / subprocess layer.

        *present* is the set of executables that resolve on the fake PATH.
        *codex_home* is a Path used as HOME (its ~/.codex/config.toml decides the
        MCP check). *git_worktree_ok* controls the faked `git worktree -h` output.
        The codex_mcp_* knobs control the faked plain `codex mcp list --json`
        call (default: one healthy server) and the codex_probe_* knobs control
        the faked override-apply probe (the `-c mcp_servers.*.enabled=false`
        variant); the *_raises knobs, when set, are raised instead of returning.
        *codex_plugin_servers* behave like real plugin servers: they are listed
        only while plugins are on, and naming one in an enabled=false override
        fails with `invalid transport`. *codex_plugins_flag_ignored* makes the
        plugin flag do nothing, as if Codex had renamed the feature.
        *codex_plugins_off_raises* is raised by a listing that has plugins off
        but no enabled=false override, which is lane discovery. *calls*, when
        provided, records every fake subprocess argv. *extra_env* adds to the
        faked environment.

        The fake subprocess.run dispatches on argv and is patched into BOTH the
        cli and runner modules -- the live MCP check runs through
        runner._discover_codex_mcp_servers, so patching only cli's would leave
        these tests exercising nothing.
        """
        def fake_which(name: str):
            return f"/fake/bin/{name}" if name in present else None

        def fake_run(cmd, **kwargs):
            args = list(cmd)
            if calls is not None:
                calls.append(args)
            if args[-3:] == ["mcp", "list", "--json"]:
                plugins_off = (
                    "features.plugins=false" in args and not codex_plugins_flag_ignored
                )
                for server in codex_plugin_servers:
                    if f"mcp_servers.{server}.enabled=false" in args:
                        return mock.Mock(
                            returncode=1,
                            stdout="",
                            stderr=f"invalid transport in `mcp_servers.{server}`",
                        )
                if any("enabled=false" in arg for arg in args):  # override-apply probe
                    if codex_probe_raises is not None:
                        raise codex_probe_raises
                    return mock.Mock(
                        returncode=codex_probe_returncode,
                        stdout="[]" if codex_probe_returncode else codex_mcp_stdout,
                        stderr=codex_probe_stderr,
                    )
                if plugins_off and codex_plugins_off_raises is not None:
                    raise codex_plugins_off_raises
                if codex_mcp_raises is not None:
                    raise codex_mcp_raises
                stdout = codex_mcp_stdout
                if codex_plugin_servers and not plugins_off:
                    listed = json.loads(codex_mcp_stdout)
                    listed += [{"name": server} for server in codex_plugin_servers]
                    stdout = json.dumps(listed)
                return mock.Mock(returncode=codex_mcp_returncode, stdout=stdout, stderr="")
            if args[-2:] == ["debug", "models"]:
                return mock.Mock(returncode=0, stdout=codex_catalog_stdout)
            if args[-1:] == ["--version"]:
                return mock.Mock(returncode=0, stdout=claude_version_stdout)
            stdout = "" if git_worktree_ok else "git: 'worktree' is not a git command"
            return mock.Mock(returncode=0, stdout=stdout)

        env = {"HOME": str(codex_home), **(extra_env or {})}
        if claudecode:
            env["CLAUDECODE"] = "1"
        out = io.StringIO()
        with (
            mock.patch("multi_agent_review.cli.shutil.which", side_effect=fake_which),
            mock.patch("multi_agent_review.cli.subprocess.run", side_effect=fake_run),
            mock.patch("multi_agent_review.runner.subprocess.run", side_effect=fake_run),
            mock.patch.dict("os.environ", env, clear=True),
            redirect_stdout(out),
        ):
            code = main(argv)
        return code, out.getvalue()

    def _write_codex_config(self, home: Path, text: str) -> None:
        codex_dir = home / ".codex"
        codex_dir.mkdir(parents=True, exist_ok=True)
        (codex_dir / "config.toml").write_text(text, encoding="utf-8")

    def test_all_pass_exits_zero(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\ncommand = 'codex'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 0)
            self.assertIn("claude", out)
            self.assertNotIn("FAIL", out)

    def test_missing_tool_fails_with_fix(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "uv", "git"},  # codex missing
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 1)
            self.assertIn("FAIL", out)
            self.assertIn("codex", out)
            self.assertIn("install the Codex CLI", out)

    def test_missing_codex_config_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)  # no ~/.codex/config.toml
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 1)
            self.assertIn("codex-mcp-config", out)

    def test_codex_config_without_mcp_warns_not_fails(self) -> None:
        """A config with no usable MCP servers (codex lists none) warns."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[some_other_table]\nkey = 'value'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_stdout="[]",
            )
            self.assertEqual(code, 0)  # warn does not fail the run
            self.assertIn("WARN", out)

    def test_codex_mcp_list_success_reports_ok(self) -> None:
        """A healthy `codex mcp list` marks the MCP check ok and names servers."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("[ok]", mcp_line)
            self.assertIn("notion", mcp_line)

    def test_codex_mcp_load_error_warns_with_repair_guidance(self) -> None:
        """A config codex itself cannot load warns -- not fails -- and prints
        repair guidance. Allowlist mode is NOT advertised here: kickoff's
        allowlist discovery is the same failing command, so no --mcp-mode
        setting can bypass a config codex cannot load."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.computer-use]\nbroken = true\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_returncode=1,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("mcp list failed (exit=1)", mcp_line)
            self.assertIn("Repair your Codex config.toml", out)
            self.assertIn("no --mcp-mode setting can bypass", out)

    def test_codex_mcp_override_probe_failure_warns_with_allowlist_guidance(self) -> None:
        """A config that lists fine but rejects the enabled=false override a
        default kickoff emits warns with the allowlist escape hatch (which
        works in this state: a full allowlist emits zero overrides)."""
        probe_stderr = (
            "Error: failed to load configuration\n\n"
            "Caused by:\n    invalid transport\n    in `mcp_servers.computer-use`\n"
        )
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.computer-use]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_probe_returncode=1,
                codex_probe_stderr=probe_stderr,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("rejects the enabled=false override", mcp_line)
            self.assertIn("invalid transport", mcp_line)
            self.assertIn("--mcp-mode allowlist", out)
            self.assertIn("every server codex mcp list reports", out)
            self.assertIn("plugin servers included", out)

    def test_codex_mcp_override_probe_covers_every_discovered_server(self) -> None:
        """The probe must disable every discovered server, mirroring what a
        default (disable-all) kickoff emits."""
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\n[mcp_servers.github]\n")
            code, _ = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_stdout='[{"name": "notion"}, {"name": "github"}]',
                calls=calls,
            )
            self.assertEqual(code, 0)
            probe_calls = _override_probes(calls)
            self.assertEqual(len(probe_calls), 1)
            self.assertIn("mcp_servers.github.enabled=false", probe_calls[0])
            self.assertIn("mcp_servers.notion.enabled=false", probe_calls[0])

    def test_codex_mcp_plugin_server_rejecting_override_reports_ok(self) -> None:
        """Regression: a server only a plugin provides is listed with plugins
        on and refuses enabled=false. A lane runs with plugins off and never
        names it, so doctor, probing what the lane runs, must stay ok."""
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_plugin_servers=("code-review",),
                calls=calls,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("[ok]", mcp_line)
            self.assertEqual(
                _override_probes(calls),
                [
                    [
                        "codex",
                        "-c",
                        "features.plugins=false",
                        "-c",
                        "mcp_servers.notion.enabled=false",
                        "mcp",
                        "list",
                        "--json",
                    ]
                ],
            )

    def test_codex_mcp_warns_when_the_plugin_flag_has_no_effect(self) -> None:
        """If Codex renames the feature, -c passes the old name through and
        plugin servers stay listed. A lane would then fail, so doctor must warn
        rather than report ok."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_plugin_servers=("code-review",),
                codex_plugins_flag_ignored=True,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("invalid transport in `mcp_servers.code-review`", mcp_line)

    def test_codex_mcp_check_reads_the_codex_home_config(self) -> None:
        """Doctor must inspect the config the codex CLI reads. With CODEX_HOME
        set, a missing ~/.codex/config.toml is not a problem."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td) / "home"
            active = Path(td) / "active"
            home.mkdir()
            active.mkdir()
            (active / "config.toml").write_text(
                "[mcp_servers.notion]\ncommand = 'notion'\n", encoding="utf-8"
            )
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                extra_env={"CODEX_HOME": str(active)},
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("[ok]", mcp_line)

    def test_codex_mcp_only_plugin_servers_reports_ok(self) -> None:
        """With no declared server left, the lane still runs with plugins off,
        so doctor must still probe that shape and report ok."""
        calls: list[list[str]] = []
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[some_other_table]\nkey = 'value'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_stdout="[]",
                codex_plugin_servers=("code-review",),
                calls=calls,
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("[ok]", mcp_line)
            self.assertEqual(
                calls.count(["codex", "-c", "features.plugins=false", "mcp", "list", "--json"]),
                2,  # lane-shaped discovery, then the probe
            )

    def test_codex_mcp_probe_runs_the_lane_override_builder_output(self) -> None:
        """The probe must take its args from the builder a lane uses, not a
        copy of the logic that can drift."""
        calls: list[list[str]] = []
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch(
                "multi_agent_review.cli._build_codex_mcp_overrides",
                return_value=["-c", "lane.shape=true"],
            ) as build,
        ):
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, _ = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                calls=calls,
            )
            self.assertEqual(code, 0)
            build.assert_called_once_with(
                "codex", Path.cwd(), "disable-all", "", timeout_sec=10
            )
            self.assertIn(["codex", "-c", "lane.shape=true", "mcp", "list", "--json"], calls)

    def test_codex_mcp_unsafe_server_name_warns_with_allowlist_guidance(self) -> None:
        """A name kickoff cannot build an override for fails the lane the same
        way, so doctor reports it rather than skipping the probe."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_stdout='[{"name": "my.server"}]',
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("could not build the overrides", mcp_line)
            self.assertIn("--mcp-mode allowlist", out)

    def test_codex_mcp_override_build_oserror_warns(self) -> None:
        """Building overrides now runs codex, so a launch failure there must
        warn like every other probe failure instead of crashing doctor."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.notion]\ncommand = 'notion'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_plugins_off_raises=OSError("codex vanished"),
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("codex vanished", mcp_line)

    def test_codex_mcp_list_empty_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_stdout="[]",
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)

    def test_codex_mcp_list_timeout_warns(self) -> None:
        """A hung `codex mcp list` is bounded by the doctor timeout and warns."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_raises=subprocess.TimeoutExpired(
                    cmd=["codex", "mcp", "list", "--json"], timeout=10
                ),
            )
            self.assertEqual(code, 0)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("mcp list failed (timed out", mcp_line)
            self.assertIn("Repair your Codex config.toml", out)

    def test_codex_missing_falls_back_to_static_toml_check(self) -> None:
        """Without the codex CLI the check degrades to a static TOML parse
        (the separate codex tool check already fails the run)."""
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\ncommand = 'codex'\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "uv", "git"},  # codex missing
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 1)  # codex tool check fails, not the MCP check
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("[ok]", mcp_line)
            self.assertIn("static check; codex CLI not on PATH", mcp_line)

        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "not valid = [toml\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "uv", "git"},
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 1)
            mcp_line = next(line for line in out.splitlines() if "codex-mcp-config" in line)
            self.assertIn("WARN", mcp_line)
            self.assertIn("not valid TOML", mcp_line)

    def test_codex_mcp_warn_json_carries_fix_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.computer-use]\n")
            code, out = self._run_doctor(
                ["doctor", "--output", "json"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_mcp_returncode=1,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out)
            check = next(c for c in payload["checks"] if c["name"] == "codex-mcp-config")
            self.assertEqual(check["status"], "warn")
            self.assertIn("Repair your Codex config.toml", check["fix"])
            self.assertIn("mcp_failure", check["fix"])

    def test_claudecode_warns_without_failing(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=True,
            )
            self.assertEqual(code, 0)
            self.assertIn("claudecode-sandbox", out)
            self.assertIn("WARN", out)

    def test_ancient_git_without_worktree_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                git_worktree_ok=False,
            )
            self.assertEqual(code, 1)
            self.assertIn("git-worktree", out)

    def _claude_version_check(self, home: Path, version_stdout: str) -> tuple[int, dict]:
        self._write_codex_config(home, "[mcp_servers.codex]\n")
        code, out = self._run_doctor(
            ["doctor", "--output", "json"],
            present={"claude", "codex", "uv", "git"},
            codex_home=home,
            claudecode=False,
            claude_version_stdout=version_stdout,
        )
        checks = {check["name"]: check for check in json.loads(out)["checks"]}
        return code, checks["claude-version"]

    def test_claude_older_than_the_auto_mode_floor_fails(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            code, check = self._claude_version_check(Path(td), "2.1.322 (Claude Code)\n")
        self.assertEqual(code, 1)
        self.assertEqual(check["status"], "fail")
        self.assertIn("2.1.323", check["detail"])
        self.assertIn("--claude-permission-mode bypass", check["fix"])

    def test_claude_at_the_floor_passes(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            code, check = self._claude_version_check(Path(td), "2.1.323 (Claude Code)\n")
        self.assertEqual(code, 0)
        self.assertEqual(check["status"], "ok")

    def test_unreadable_claude_version_warns(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            code, check = self._claude_version_check(Path(td), "")
        self.assertEqual(code, 0)
        self.assertEqual(check["status"], "warn")

    def test_json_output_is_machine_readable(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\n")
            code, out = self._run_doctor(
                ["doctor", "--output", "json"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
            )
            self.assertEqual(code, 0)
            payload = json.loads(out)
            self.assertTrue(payload["ok"])
            names = {check["name"] for check in payload["checks"]}
            self.assertEqual(
                names,
                {
                    "claude",
                    "claude-version",
                    "codex",
                    "codex-mcp-config",
                    "lane-models",
                    "uv",
                    "git-worktree",
                    "claudecode-sandbox",
                },
            )

    def _lane_models_check(self, home: Path, **run_doctor_kwargs) -> dict:
        _, out = self._run_doctor(
            ["doctor", "--output", "json"],
            present={"claude", "codex", "uv", "git"},
            codex_home=home,
            claudecode=False,
            **run_doctor_kwargs,
        )
        checks = {check["name"]: check for check in json.loads(out)["checks"]}
        return checks["lane-models"]

    def test_lane_models_reports_what_lanes_would_run(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            check = self._lane_models_check(Path(td))
        self.assertEqual(check["status"], "ok")
        self.assertEqual(
            check["detail"],
            "claude: opus, effort xhigh (latest); codex: top-model, effort xhigh (latest)",
        )

    def test_lane_models_warns_when_codex_would_fall_back(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, 'model = "newer-than-catalog"\n')
            check = self._lane_models_check(home)
        self.assertEqual(check["status"], "warn")
        self.assertIn("newer-than-catalog", check["detail"])
        self.assertIn("upgrade the codex CLI", check["detail"])

    def test_lane_models_warning_does_not_fail_doctor(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            home = Path(td)
            self._write_codex_config(home, "[mcp_servers.codex]\ncommand = 'codex'\n")
            code, out = self._run_doctor(
                ["doctor", "--output", "json"],
                present={"claude", "codex", "uv", "git"},
                codex_home=home,
                claudecode=False,
                codex_catalog_stdout="not json",
            )
        checks = {check["name"]: check for check in json.loads(out)["checks"]}
        self.assertEqual(checks["lane-models"]["status"], "warn")
        self.assertEqual(code, 0)

    def test_lane_models_fails_on_a_bad_models_config(self) -> None:
        with (
            tempfile.TemporaryDirectory() as td,
            mock.patch("multi_agent_review.cli.select_lane_model", side_effect=LaneModelError("bad models key")),
        ):
            check = self._lane_models_check(Path(td))
        self.assertEqual(check["status"], "fail")
        self.assertEqual(check["detail"], "bad models key")
        self.assertIn("config.json", check["fix"])



class ClaudePermissionModeFlagTests(unittest.TestCase):
    """--claude-permission-mode reaches every place a Claude lane is launched from."""

    def test_kickoff_defaults_to_auto(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(["kickoff", "--wave", "w-mode", "--changed-files", "a.py"])
        self.assertEqual(code, 0)
        self.assertEqual(kickoff_mock.call_args.args[0].claude_permission_mode, "auto")

    def test_kickoff_passes_bypass_through(self) -> None:
        with mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock:
            code = main(
                ["kickoff", "--wave", "w-mode", "--changed-files", "a.py", "--claude-permission-mode", "bypass"]
            )
        self.assertEqual(code, 0)
        self.assertEqual(kickoff_mock.call_args.args[0].claude_permission_mode, "bypass")

    def test_kickoff_rejects_an_unknown_mode(self) -> None:
        stderr = io.StringIO()
        with (
            mock.patch("multi_agent_review.cli.run_kickoff", return_value=0) as kickoff_mock,
            redirect_stderr(stderr),
            self.assertRaises(SystemExit) as raised,
        ):
            main(["kickoff", "--wave", "w-mode", "--claude-permission-mode", "dontAsk"])
        self.assertEqual(raised.exception.code, 2)
        kickoff_mock.assert_not_called()

    def test_launch_lane_passes_the_mode_to_run_lane(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            (root / "prompt.txt").write_text("prompt", encoding="utf-8")
            (root / "mcp.json").write_text('{"mcpServers": {}}\n', encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_lane", return_value=0) as run_lane_mock:
                code = main(
                    [
                        "launch-lane", "--lane", "claude", "--provider", "claude",
                        "--worktree", str(root), "--prompt-file", "prompt.txt",
                        "--report-file", "report.md", "--log-file", "lane.log",
                        "--exit-file", "lane.exit", "--stream-file", "stream.jsonl",
                        "--claude-mcp-config", "mcp.json", "--claude-permission-mode", "bypass",
                    ]
                )
        self.assertEqual(code, 0)
        self.assertEqual(run_lane_mock.call_args.kwargs["claude_permission_mode"], "bypass")

    def test_global_merge_passes_the_mode_through(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            root = Path(td)
            for name in ("a-integrated.md", "b-integrated.md"):
                (root / name).write_text("# report\n", encoding="utf-8")
            with mock.patch("multi_agent_review.cli.run_global_merge", return_value=0) as gm_mock:
                code = main([
                    "global-merge",
                    "--wave", "w-gm",
                    "--worktree", str(root),
                    "--reports", str(root / "a-integrated.md"), str(root / "b-integrated.md"),
                    "--output-report", "out.md",
                ])
        self.assertEqual(code, 0)
        self.assertEqual(gm_mock.call_args.kwargs["claude_permission_mode"], "auto")


if __name__ == "__main__":
    unittest.main()
