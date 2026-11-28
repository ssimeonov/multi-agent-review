"""Tests for the review-summarize deterministic formatter."""

from __future__ import annotations

import json
import tempfile
from pathlib import Path

from multi_agent_review.summarize import format_tree, main, write_consolidated_md


def _make_agent(agent_id: str, status: str = "success", report: str | None = "/proj/report.md", reason: str | None = None) -> dict:
    return {"id": agent_id, "status": status, "report": report, "reason": reason}


def _make_result(
    *,
    status: str = "success",
    wave: str = "test-w1",
    worktree: str = "/proj/.review-worktrees/test-w1",
    scope: str = "staged",
    degraded: bool = False,
    agents: dict | None = None,
    merge: dict | None = None,
    integrated_report: str | None = "/proj/tmp/reviews/test-w1-integrated.md",
    job_dir: str = "/proj/tmp/collaborations/jobs/test-w1",
) -> dict:
    if agents is None:
        agents = {}
    if merge is None:
        merge = _make_agent("merge", report=integrated_report)
    return {
        "status": status,
        "wave": wave,
        "worktree": worktree,
        "scope": scope,
        "degraded": degraded,
        "agents": agents,
        "merge": merge,
        "integrated_report": integrated_report,
        "job_dir": job_dir,
    }


class TestFormatTreeSingleAgent:
    """Pattern A: single agent, single lane."""

    def test_single_agent_review_only(self):
        result = _make_result(
            agents={"claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md")},
            merge=_make_agent("merge", status="skipped", report=None),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        tree = format_tree(
            [result],
            branch="main",
            worktree="/proj/.review-worktrees/w1",
            consolidated="/proj/tmp/reviews/w1-consolidated.md",
            summary="Found 2 findings across 2 files (0 P0, 0 P1, 1 P2, 1 P3).",
            details="Single-agent review (Claude) of staged changes on main.",
        )
        lines = tree.split("\n")
        assert lines[0] == "Found 2 findings across 2 files (0 P0, 0 P1, 1 P2, 1 P3)."
        assert lines[1] == "Single-agent review (Claude) of staged changes on main."
        assert "Findings: /proj/tmp/reviews/w1-consolidated.md" in tree
        assert "  Branch: main" in tree
        assert "  Worktree: /proj/.review-worktrees/w1" in tree
        assert "  Wave 1: /proj/tmp/reviews/w1-integrated.md" in tree
        assert "    Review by claude: /proj/tmp/reviews/w1-claude.md" in tree
        # No Agents header for single agent
        assert "Agents" not in tree


class TestFormatTreeDualAgent:
    """Pattern B: two agents, single lane."""

    def test_dual_agent_review_only(self):
        result = _make_result(
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md"),
                "codex": _make_agent("codex", report="/proj/tmp/reviews/w1-codex.md"),
            },
            merge=_make_agent("merge", report="/proj/tmp/reviews/w1-integrated.md"),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        tree = format_tree(
            [result],
            branch="main",
            worktree="/proj/.review-worktrees/w1",
            consolidated="/proj/tmp/reviews/w1-consolidated.md",
            summary="Found 4 findings across 3 files (0 P0, 1 P1, 2 P2, 1 P3).",
            details="Dual-agent review (Claude + Codex) of staged changes on main.",
        )
        assert "    Review by merge: /proj/tmp/reviews/w1-integrated.md" in tree
        assert "    Agents" in tree
        assert "      Review by claude: /proj/tmp/reviews/w1-claude.md" in tree
        assert "      Review by codex: /proj/tmp/reviews/w1-codex.md" in tree


class TestFormatTreeMultiWave:
    """Pattern B2: two agents, two waves (fix mode)."""

    def test_multi_wave_fix_mode(self):
        w1 = _make_result(
            wave="test-w1",
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md"),
                "codex": _make_agent("codex", report="/proj/tmp/reviews/w1-codex.md"),
            },
            merge=_make_agent("merge", report="/proj/tmp/reviews/w1-integrated.md"),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        w1["fix"] = _make_agent("fix", report="/proj/tmp/reviews/w1-fixes.md")
        w1["fix_worktree"] = "/proj/.review-worktrees/w1-fix"

        w2 = _make_result(
            wave="test-w2",
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w2-claude.md"),
                "codex": _make_agent("codex", report="/proj/tmp/reviews/w2-codex.md"),
            },
            merge=_make_agent("merge", report="/proj/tmp/reviews/w2-integrated.md"),
            integrated_report="/proj/tmp/reviews/w2-integrated.md",
        )

        tree = format_tree(
            [w1, w2],
            branch="main",
            worktree="/proj/.review-worktrees/test",
            consolidated="/proj/tmp/reviews/consolidated.md",
            summary="Found 4 findings. 3 fixed, 1 remaining.",
            details="Dual-agent review. 2 waves.",
            fix=True,
        )
        assert "  Wave 1:" in tree
        assert "  Wave 2:" in tree
        assert "    Changes by fix: /proj/tmp/reviews/w1-fixes.md" in tree
        assert "    Worktree: /proj/.review-worktrees/w1-fix" in tree
        # Wave 2 should not have Changes (no fix entry)
        w2_section = tree[tree.index("Wave 2:"):]
        assert "Changes" not in w2_section


class TestFormatTreeModels:
    """Each lane line names the model it ran on, when that is known."""

    def _tree(self, agent: dict) -> str:
        result = {
            "status": "success",
            "integrated_report": "/r/integrated.md",
            "agents": {"codex": {"id": "codex", "report": "/r/codex.md", **agent}},
            "merge": {"status": "skipped"},
        }
        return format_tree([result])

    def test_model_and_effort_on_a_review_line(self):
        tree = self._tree({"status": "success", "model": "a-model", "effort": "xhigh"})
        assert "Review by codex (a-model, xhigh): /r/codex.md" in tree

    def test_model_without_effort(self):
        tree = self._tree({"status": "success", "model": "a-model", "effort": None})
        assert "Review by codex (a-model): /r/codex.md" in tree

    def test_model_on_a_failure_line(self):
        tree = self._tree({"status": "failed", "reason": "lane_timeout", "model": "a-model", "effort": "xhigh"})
        assert "Review by codex (a-model, xhigh): FAILED -- lane_timeout" in tree

    def test_unknown_model_keeps_the_plain_line(self):
        tree = self._tree({"status": "success"})
        assert "Review by codex: /r/codex.md" in tree


class TestFormatTreeFailure:
    """Failure cases."""

    def test_agent_failure(self):
        result = _make_result(
            status="success",
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md"),
                "codex": _make_agent("codex", status="failed", report=None, reason="lane_timeout after 1800s"),
            },
            merge=_make_agent("merge", status="skipped", report=None),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        tree = format_tree([result], branch="main")
        assert "FAILED -- lane_timeout after 1800s" in tree
        assert "Review by claude: /proj/tmp/reviews/w1-claude.md" in tree

    def test_skipped_agent_hidden(self):
        result = _make_result(
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md"),
                "codex": _make_agent("codex", status="skipped", report=None),
            },
            merge=_make_agent("merge", status="skipped", report=None),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        tree = format_tree([result], branch="main")
        assert "codex" not in tree


class TestFormatTreeDegraded:
    """Degraded single-lane output."""

    def test_degraded_single_lane(self):
        result = _make_result(
            degraded=True,
            agents={
                "claude": _make_agent("claude", report="/proj/tmp/reviews/w1-claude.md"),
                "codex": _make_agent("codex", status="skipped", report=None),
            },
            merge=_make_agent("merge", status="skipped", report=None),
            integrated_report="/proj/tmp/reviews/w1-integrated.md",
        )
        tree = format_tree(
            [result],
            branch="main",
            summary="Degraded review.",
        )
        assert "Degraded review." in tree
        assert "Review by claude:" in tree
        # No Agents header (single active agent)
        assert "Agents" not in tree


class TestFormatTreeBlocker:
    """Failed wave shows blocker/message."""

    def test_failed_wave_shows_blocker(self):
        result = _make_result(
            status="failed",
            integrated_report=None,
        )
        result["blocker"] = "preflight_failed"
        result["message"] = "preflight codex failed: lane_timeout"
        tree = format_tree([result], branch="main")
        assert "Wave 1: preflight_failed" in tree

    def test_failed_wave_shows_message_when_no_blocker(self):
        result = _make_result(
            status="failed",
            integrated_report=None,
        )
        result["blocker"] = None
        result["message"] = "something went wrong"
        tree = format_tree([result], branch="main")
        assert "Wave 1: something went wrong" in tree


class TestFormatTreeDefaults:
    """Branch/worktree inferred from result when not explicit."""

    def test_infer_branch_worktree(self):
        result = _make_result(worktree="/proj/.review-worktrees/w1")
        result["branch"] = "feature-x"
        tree = format_tree([result])
        assert "Branch: feature-x" in tree
        assert "Worktree: /proj/.review-worktrees/w1" in tree

    def test_no_fix_lines_without_flag(self):
        result = _make_result()
        result["fix"] = _make_agent("fix", report="/proj/fixes.md")
        tree = format_tree([result], fix=False)
        assert "Changes" not in tree


class TestConsolidatedMd:
    def test_writes_file(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            path = str(Path(tmpdir) / "consolidated.md")
            write_consolidated_md("test tree output", path)
            content = Path(path).read_text()
            assert "test tree output" in content
            assert content.startswith("# Review Summary")


class TestMainCli:
    def test_single_result(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = _make_result(
                agents={"claude": _make_agent("claude", report="/proj/claude.md")},
                merge=_make_agent("merge", status="skipped", report=None),
            )
            result_path = Path(tmpdir) / "result.json"
            result_path.write_text(json.dumps(result))

            rc = main([str(result_path), "--branch", "main", "--summary", "Test."])
            assert rc == 0

    def test_missing_file(self):
        rc = main(["/nonexistent/result.json"])
        assert rc == 1

    def test_with_consolidated(self):
        with tempfile.TemporaryDirectory() as tmpdir:
            result = _make_result()
            result_path = Path(tmpdir) / "result.json"
            result_path.write_text(json.dumps(result))
            consolidated = str(Path(tmpdir) / "out.md")

            rc = main([str(result_path), "--consolidated", consolidated])
            assert rc == 0
            assert Path(consolidated).exists()
