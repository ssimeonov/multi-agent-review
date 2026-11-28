"""Shared fixtures and helpers for the opt-in integration suite.

These tests launch REAL agent CLIs (claude / codex): they cost real money
and real minutes. They are excluded by default via the project addopts
(-m 'not integration'); opt in with:

    uv run pytest -m integration

Every test skips with a clear reason when the CLI it needs is absent, so
the suite is safe to invoke on any machine. See tests/integration/README.md
for cost expectations and troubleshooting.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
import time
import uuid
from pathlib import Path

import pytest

from multi_agent_review.config import CONFIG_RELATIVE_PATH, CONFIG_VERSION
from multi_agent_review.runner import (
    LaneMcpDiscoveryError,
    _discover_codex_mcp_servers,
    _discover_codex_mcp_servers_from_config,
)

REPO_ROOT = Path(__file__).resolve().parents[2]
BIN_DIR = REPO_ROOT / "bin"
EXAMPLES_DIR = REPO_ROOT / "examples"
INTEGRATION_TMP = REPO_ROOT / "tmp" / "integration-tests"

# Cheap models keep the suite affordable. Reviews otherwise run the latest top
# models at high effort, so fixture repos hand both choices back to the CLIs:
# Claude lanes then honor ANTHROPIC_MODEL, and codex lanes use the codex CLI's
# configured default model.
CHEAP_CLAUDE_MODEL = "claude-haiku-4-5-20251001"
_CLI_CHOOSES_MODEL = {"model": None, "effort": None}
_FIXTURE_REVIEW_CONFIG = {
    "config_version": CONFIG_VERSION,
    "models": {"claude": _CLI_CHOOSES_MODEL, "codex": _CLI_CHOOSES_MODEL},
}

# Host context that leaks into child agent processes and breaks or misroutes
# them: CLAUDECODE makes the claude CLI refuse nested launches (the review
# runner strips it itself).
_STRIP_ENV_VARS = (
    "CLAUDECODE",
    "CLAUDE_CODE_ENTRYPOINT",
    "SANDBOX_RUNTIME",
    "VIRTUAL_ENV",
    "CODEX_THREAD_ID",
    "UV_CACHE_DIR",
    "MULTI_AGENT_REVIEW_HOME",
    "ANTHROPIC_MODEL",
)

_SAMPLE_PY = '''\
"""Small module used as review material by integration tests."""


def average(values):
    total = 0
    for value in values:
        total += value
    return total / len(values)


def first_word(text):
    return text.split()[0]
'''

# An obvious defect for review lanes to find: crashes on empty input and
# the docstring contradicts the behavior.
_DEFECT_PY = '''\
"""Return the largest value in a list, or 0 for an empty list."""


def largest(values):
    result = values[0]
    for value in values:
        if value > result:
            result = value
    return result
'''


def unique_id(prefix: str) -> str:
    """Timestamped unique id so test reruns never collide.

    Kept lowercase so ids are safe to embed in filesystem paths.
    """
    return f"{prefix}-{time.strftime('%Y%m%dt%H%M%S')}-{uuid.uuid4().hex[:6]}"


def agent_env(**overrides: str) -> dict[str, str]:
    """Sanitized copy of the host environment for launching agent CLIs."""
    env = {k: v for k, v in os.environ.items() if k not in _STRIP_ENV_VARS}
    env.update(overrides)
    return env


def require_cli(name: str) -> None:
    if shutil.which(name) is None:
        pytest.skip(f"{name} CLI not found on PATH; this integration test needs it")


def run_cli(
    args,
    *,
    cwd: Path,
    env: dict[str, str],
    timeout: float,
    check: bool = True,
) -> subprocess.CompletedProcess:
    """Run a CLI command, failing the test with full output on nonzero exit."""
    cmd = [str(a) for a in args]
    proc = subprocess.run(
        cmd,
        cwd=str(cwd),
        env=env,
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    if check and proc.returncode != 0:
        pytest.fail(
            f"command failed rc={proc.returncode}: {' '.join(cmd)}\n"
            f"--- stdout (tail) ---\n{proc.stdout[-4000:]}\n"
            f"--- stderr (tail) ---\n{proc.stderr[-4000:]}"
        )
    return proc


def jsonl_records(text: str) -> list[dict]:
    """Parse JSONL records from CLI stdout, skipping non-JSON noise lines."""
    records = []
    for line in text.splitlines():
        line = line.strip()
        if not line.startswith("{"):
            continue
        try:
            records.append(json.loads(line))
        except ValueError:
            continue
    return records


# MCP servers that write project state into the lane's cwd on startup and
# therefore trip the lane worktree-integrity guard (worktree_modified). Kept
# out of the integration-test allowlist; see codex_mcp_allow_csv docstring.
_CWD_STATE_WRITING_MCP_SERVERS = {"serena"}


def codex_mcp_allow_csv(worktree: Path | None = None) -> str:
    """Discover every MCP server configured for codex, as a CSV allowlist.

    This automates the documented escape hatch for override-incompatible
    Codex MCP config entries (failure modes A/B in
    docs/claude-code-host-notes.md Section 11): passing the full configured
    list via --mcp-mode allowlist --mcp-allow (and the --merge-* twins)
    makes the CLI emit zero -c mcp_servers.<name>.enabled=false overrides,
    which keeps kickoff green on hosts where any entry rejects overrides.

    Enumeration mirrors the runner's own discovery (see
    ``_build_codex_mcp_overrides``): try ``codex mcp list --json`` first, then
    fall back to the ``~/.codex/config.toml`` ``mcp_servers`` table. Reusing
    the config fallback matters -- without it, a host where ``codex mcp list``
    fails but config.toml declares servers would yield "" here, silently drop
    the caller back to disable-all, and then fail the merge on exactly the
    override-incompatible entries this escape hatch exists to avoid.

    Returns "" only when codex is absent AND no config servers can be found;
    callers then use the default disable-all mode, which is a clean no-op when
    there are genuinely no configured servers.

    Servers named in ``_CWD_STATE_WRITING_MCP_SERVERS`` are excluded: they
    write project state into the lane's working directory on startup (e.g.
    serena creates ``.serena/``), which the lane worktree-integrity guard
    correctly reports as ``worktree_modified``. A review lane has no use for
    them, and allowlisting them makes the kickoff fail on any fixture repo
    that does not gitignore their state dirs. The principled runner-side
    answer is tracked in BACKLOG.md (lane-guard-vs-cwd-writing-mcp-servers).
    """
    codex_bin = shutil.which("codex")
    servers: list[str] = []
    if codex_bin is not None:
        try:
            servers = _discover_codex_mcp_servers(codex_bin, worktree or Path.cwd())
        except LaneMcpDiscoveryError:
            servers = []
    if not servers:
        servers = _discover_codex_mcp_servers_from_config()
    return ",".join(sorted(set(servers) - _CWD_STATE_WRITING_MCP_SERVERS))


def _git(repo: Path, *args: str) -> None:
    subprocess.run(
        [
            "git",
            "-c",
            "user.name=integration-test",
            "-c",
            "user.email=integration-test@example.invalid",
            *args,
        ],
        cwd=str(repo),
        check=True,
        capture_output=True,
    )


@pytest.fixture(scope="session")
def integration_tmp() -> Path:
    INTEGRATION_TMP.mkdir(parents=True, exist_ok=True)
    return INTEGRATION_TMP


@pytest.fixture
def fixture_repo(integration_tmp):
    """Factory for scratch git repos: committed baseline, gitignored tmp/."""

    def _make(slug: str) -> Path:
        repo = integration_tmp / unique_id(slug)
        (repo / "tmp").mkdir(parents=True)
        # __pycache__/ is real-world Python hygiene: review lane agents may
        # legitimately execute fixture code while verifying findings, and the
        # resulting bytecode cache must not read as a lane worktree mutation.
        (repo / ".gitignore").write_text(
            "tmp/\n.review-worktrees/\n__pycache__/\n", encoding="utf-8"
        )
        (repo / "sample.py").write_text(_SAMPLE_PY, encoding="utf-8")
        (repo / "README.md").write_text(
            "Scratch fixture repo created by multi-agent-review integration tests.\n",
            encoding="utf-8",
        )
        # Committed, because lanes read the config from a worktree at HEAD.
        config_path = repo / CONFIG_RELATIVE_PATH
        config_path.parent.mkdir()
        config_path.write_text(json.dumps(_FIXTURE_REVIEW_CONFIG) + "\n", encoding="utf-8")
        _git(repo, "init", "-q", "-b", "main")
        _git(repo, "add", ".")
        _git(repo, "commit", "-q", "-m", "baseline")
        return repo

    return _make


def stage_defect(repo: Path) -> Path:
    """Stage a new file with an obvious defect (crash on empty input)."""
    defect = repo / "defect.py"
    defect.write_text(_DEFECT_PY, encoding="utf-8")
    _git(repo, "add", "defect.py")
    return defect


def dirty_edit(repo: Path) -> Path:
    """Make an unstaged edit so the worktree has a reviewable diff."""
    sample = repo / "sample.py"
    sample.write_text(
        sample.read_text(encoding="utf-8")
        + "\n\ndef last_word(text):\n    return text.split()[-1]\n",
        encoding="utf-8",
    )
    return sample
