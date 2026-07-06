"""multi-agent-review launch-lane against real claude and codex CLIs.

Runs a single review lane directly on a fixture repo with a dirty diff and
asserts the lane contract from the package README: exit code 0, the
--exit-file contains lane outcome code 0, and the report file is non-empty
(the contract validator intentionally checks only non-empty content).
"""

from __future__ import annotations

import json

import pytest

from conftest import (
    BIN_DIR,
    CHEAP_CLAUDE_MODEL,
    agent_env,
    codex_mcp_allow_csv,
    dirty_edit,
    require_cli,
    run_cli,
    unique_id,
)

pytestmark = pytest.mark.integration

MULTI_AGENT_REVIEW = BIN_DIR / "multi-agent-review"
LANE_TIMEOUT_SEC = 600
SUBPROCESS_TIMEOUT_SEC = 900


def _review_prompt(repo, report_file):
    prompt = repo / "tmp" / "lane-prompt.md"
    prompt.write_text(
        "You are an automated integration-test review lane. Work fully\n"
        "non-interactively and do not ask questions.\n"
        "Review the uncommitted changes to sample.py in the current working\n"
        "directory (git diff shows them).\n"
        "Write a short Markdown review to this exact absolute path:\n"
        f"{report_file}\n"
        "The review must contain a '## Findings' heading, followed by any\n"
        "defects you found or the exact line 'No findings'. Keep the whole\n"
        "report under 40 lines. Do not modify any other file. Once the\n"
        "report is written you are finished.\n",
        encoding="utf-8",
    )
    return prompt


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_launch_lane_contract(provider, fixture_repo):
    require_cli(provider)
    repo = fixture_repo(f"lane-{provider}")
    dirty_edit(repo)

    lane = f"{provider}-review"
    job_dir = repo / "tmp" / "lane-artifacts"
    job_dir.mkdir(parents=True)
    report_file = job_dir / f"{lane}-report.md"
    log_file = job_dir / f"{lane}.log"
    exit_file = job_dir / f"{lane}.exit"
    prompt = _review_prompt(repo, report_file)

    args = [
        MULTI_AGENT_REVIEW,
        "launch-lane",
        "--lane",
        unique_id(lane),
        "--provider",
        provider,
        "--worktree",
        repo,
        "--prompt-file",
        prompt,
        "--report-file",
        report_file,
        "--log-file",
        log_file,
        "--exit-file",
        exit_file,
        "--report-kind",
        "review",
        "--timeout-sec",
        str(LANE_TIMEOUT_SEC),
    ]
    env = agent_env()
    if provider == "claude":
        # Claude lanes require an explicit stream file and a strict MCP
        # config; --mcp-mode must stay disable-all with an empty allowlist.
        stream_file = job_dir / f"{lane}.stream"
        mcp_config = job_dir / "claude-mcp.json"
        mcp_config.write_text(json.dumps({"mcpServers": {}}), encoding="utf-8")
        args += ["--stream-file", stream_file, "--claude-mcp-config", mcp_config]
        env["ANTHROPIC_MODEL"] = CHEAP_CLAUDE_MODEL
    else:
        args += ["--codex-sandbox", "workspace-write"]
        # Escape hatch for override-incompatible Codex MCP config entries
        # (failure mode A); no-op ("" -> default disable-all) on clean hosts.
        allow = codex_mcp_allow_csv()
        if allow:
            args += ["--mcp-mode", "allowlist", "--mcp-allow", allow]

    proc = run_cli(args, cwd=repo, env=env, timeout=SUBPROCESS_TIMEOUT_SEC, check=False)
    log_tail = log_file.read_text(encoding="utf-8", errors="replace")[-4000:] if log_file.exists() else "<missing>"
    assert proc.returncode == 0, (
        f"launch-lane rc={proc.returncode}\nstdout:\n{proc.stdout[-2000:]}\n"
        f"stderr:\n{proc.stderr[-2000:]}\nlane log tail:\n{log_tail}"
    )

    assert exit_file.exists(), f"exit file missing: {exit_file}"
    assert exit_file.read_text(encoding="utf-8").strip() == "0", (
        f"lane outcome code != 0; lane log tail:\n{log_tail}"
    )
    assert report_file.exists(), f"report missing: {report_file}"
    assert report_file.read_text(encoding="utf-8").strip(), "report is empty"
