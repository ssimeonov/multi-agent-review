"""Full dual-lane kickoff on a scratch repo with a staged defect.

The most expensive test in the suite: two review lanes (claude + codex)
plus the codex merge lane, then the read-only surfaces (status, debug,
review-summarize) against the finished wave.

MCP handling (machine-specific): on hosts where the codex config contains
override-incompatible MCP entries (failure mode A, e.g. a computer-use
entry), the default --mcp-mode disable-all makes codex preflight fail and
the wave degrade to claude-only; the merge lane would hit the same bug
(failure mode B). The fixture discovers the configured server list via
`codex mcp list --json` and applies the documented escape hatch
automatically: --mcp-mode allowlist --mcp-allow <full-list>
--merge-mcp-mode allowlist --merge-mcp-allow <full-list>.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import (
    BIN_DIR,
    CHEAP_CLAUDE_MODEL,
    agent_env,
    codex_mcp_allow_csv,
    require_cli,
    run_cli,
    stage_defect,
    unique_id,
)

pytestmark = pytest.mark.integration

MULTI_AGENT_REVIEW = BIN_DIR / "multi-agent-review"
REVIEW_SUMMARIZE = BIN_DIR / "review-summarize"
LANE_TIMEOUT_SEC = 1200
KICKOFF_TIMEOUT_SEC = 3600


def test_kickoff_dual_lane(fixture_repo):
    require_cli("claude")
    require_cli("codex")
    repo = fixture_repo("kickoff")
    stage_defect(repo)
    wave = unique_id("itest-wave")
    env = agent_env(ANTHROPIC_MODEL=CHEAP_CLAUDE_MODEL)

    args = [
        MULTI_AGENT_REVIEW,
        "kickoff",
        "--wave",
        wave,
        "--worktree",
        repo,
        "--scope",
        "staged",
        "--lane-timeout-sec",
        str(LANE_TIMEOUT_SEC),
        "--codex-sandbox",
        "workspace-write",
    ]
    allow = codex_mcp_allow_csv()
    if allow:
        args += [
            "--mcp-mode",
            "allowlist",
            "--mcp-allow",
            allow,
            "--merge-mcp-mode",
            "allowlist",
            "--merge-mcp-allow",
            allow,
        ]

    proc = run_cli(args, cwd=repo, env=env, timeout=KICKOFF_TIMEOUT_SEC, check=False)
    job_dir = repo / "tmp" / "collaborations" / "jobs" / wave
    assert proc.returncode == 0, (
        f"kickoff rc={proc.returncode}\nstdout tail:\n{proc.stdout[-4000:]}\n"
        f"stderr tail:\n{proc.stderr[-4000:]}"
    )

    # Artifact schema: all four job-dir artifacts must exist.
    for artifact in ("attempts.tsv", "decisions.log", "metadata.json", "result.json"):
        assert (job_dir / artifact).exists(), f"missing job artifact: {job_dir / artifact}"

    result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "success", f"wave status != success: {result}"
    assert result["degraded"] is False, f"wave degraded: {result}"

    # Both review lanes produced ready reports.
    for lane in ("claude", "codex"):
        entry = result["agents"][lane]
        assert entry["status"] == "success", f"{lane} lane not successful: {entry}"
        assert entry["report"], f"{lane} lane has no report: {entry}"
        report_text = (repo / "tmp" / "reviews" / f"{wave}-{lane}.md").read_text(encoding="utf-8")
        assert report_text.strip(), f"{lane} lane report is empty"

    assert result["merge"]["status"] == "success", f"merge lane not successful: {result['merge']}"
    integrated = result["integrated_report"]
    assert integrated, f"no integrated report in result: {result}"
    assert Path(integrated).read_text(encoding="utf-8").strip(), "integrated report is empty"

    # Read-only surfaces exit 0 and mention both lanes coherently.
    status = run_cli(
        [MULTI_AGENT_REVIEW, "status", "--wave", wave, "--worktree", repo],
        cwd=repo,
        env=env,
        timeout=300,
    )
    assert "claude" in status.stdout.lower() and "codex" in status.stdout.lower(), (
        f"status output does not mention both lanes:\n{status.stdout}"
    )

    debug = run_cli(
        [MULTI_AGENT_REVIEW, "debug", "--wave", wave, "--worktree", repo],
        cwd=repo,
        env=env,
        timeout=300,
    )
    assert "claude" in debug.stdout.lower() and "codex" in debug.stdout.lower(), (
        f"debug output does not mention both lanes:\n{debug.stdout}"
    )

    summarize = run_cli(
        [
            REVIEW_SUMMARIZE,
            job_dir / "result.json",
            "--branch",
            "main",
            "--worktree",
            repo,
            "--summary",
            "Integration-test dual-lane wave.",
            "--details",
            "Dual-agent review (claude + codex) of a staged fixture defect.",
        ],
        cwd=repo,
        env=env,
        timeout=300,
    )
    assert "claude" in summarize.stdout.lower() and "codex" in summarize.stdout.lower(), (
        f"review-summarize output does not mention both lanes:\n{summarize.stdout}"
    )
