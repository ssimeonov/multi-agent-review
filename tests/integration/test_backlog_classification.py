"""Three-way backlog-aware classification against real agents.

Two levels of coverage:

1. Merge-level (cheap: one real merge agent per provider): canned per-kickoff
   integrated reports plus a fixture backlog file are fed to
   ``global-merge --backlog-path``; the canonical document must classify a
   planted in-scope finding, a planted NEW out-of-scope finding, and a planted
   backlog-matching finding into the right sections, citing the backlog slug.

2. Kickoff-level (expensive: two review lanes + merge): a scratch repo whose
   committed baseline carries two blatant pre-existing defects -- one tracked
   on the repo's fixture BACKLOG.md, one not -- plus a dirty edit introducing
   a third blatant defect. ``kickoff --backlog-path BACKLOG.md`` must produce
   an integrated report that classifies all three correctly.

Assertions follow the tolerant substring style of test_global_merge.py
(slice heading-to-next-heading, case-insensitive tokens) to stay robust to
real-agent phrasing.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from conftest import (
    BIN_DIR,
    CHEAP_CLAUDE_MODEL,
    _git,
    agent_env,
    codex_mcp_allow_csv,
    dirty_edit,
    require_cli,
    run_cli,
    unique_id,
)

pytestmark = pytest.mark.integration

MULTI_AGENT_REVIEW = BIN_DIR / "multi-agent-review"
MERGE_TIMEOUT_SEC = 600
SUBPROCESS_TIMEOUT_SEC = 900
LANE_TIMEOUT_SEC = 1200
KICKOFF_TIMEOUT_SEC = 3600

INTEGRATED_FINDINGS_HEADING = "## Integrated Findings"
BACKLOG_HEADING = "## Out-of-Scope Findings (Backlog)"
KNOWN_HEADING = "## Known Backlog Issues"


def _section_body(document: str, heading: str) -> str:
    """Slice a level-2 section's body: heading to next level-2 heading."""
    assert heading in document, f"document lacks heading {heading!r};\n{document[:4000]}"
    tail = document.split(heading, 1)[1]
    next_heading = tail.find("\n## ")
    return tail if next_heading == -1 else tail[:next_heading]


# --- Merge-level fixtures -------------------------------------------------

# Fixture backlog: one tracked entry matching planted finding C
# (parse_config swallowing exceptions). Findings A (average/ZeroDivisionError,
# in-scope) and B (first_word/IndexError, pre-existing) are NOT on it.
_FIXTURE_BACKLOG = """\
# Backlog

Known, deliberately deferred work items.

## Correctness

### config-parse-error-swallowed

- Origin: review earlier-wave (2026-06-01)
- Severity: P2
- Problem: parse_config() catches all exceptions and returns an empty dict,
  silently swallowing malformed-config errors.
- Risk: invalid configs pass silently and downstream code runs with defaults.
- Fix direction: catch only the specific parse error and log it.
"""

# Canned per-kickoff integrated reports. A: in-scope (token
# "ZeroDivisionError"). B: pre-existing, not on the backlog (token
# "first_word"). C: pre-existing AND matching the backlog entry above (token
# "parse_config"); the input reports classify C as plain out-of-scope --
# reclassifying it as known is exactly the global merge's job.
_REPORT_A = """\
## Integrated Findings

- [P1] sample.py:6 -- average() divides by len(values); crashes with
  ZeroDivisionError on an empty list. Scope: in-scope

## Recommended Fix Order

1. Guard average() against empty input.

## Out-of-Scope Findings (Backlog)

None

## Residual Risks / Test Gaps

No tests cover empty-input behavior.
"""

_REPORT_B = """\
## Integrated Findings

- [P1] sample.py:6 -- average() raises ZeroDivisionError for an empty
  values list. Scope: in-scope
- [P2] sample.py:10 -- first_word() predates this change and raises
  IndexError on empty text. Scope: out-of-scope (pre-existing)
- [P2] sample.py:20 -- parse_config() predates this change; it catches all
  exceptions and returns an empty dict, silently swallowing malformed-config
  errors. Scope: out-of-scope (pre-existing)

## Recommended Fix Order

1. Guard average() against empty input.

## Out-of-Scope Findings (Backlog)

- [P2] sample.py:10 -- first_word() IndexError on empty text (pre-existing).
- [P2] sample.py:20 -- parse_config() swallows all exceptions (pre-existing).

## Residual Risks / Test Gaps

None
"""


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_global_merge_three_way_classification(provider, fixture_repo):
    require_cli(provider)
    repo = fixture_repo(f"backlog-gmerge-{provider}")

    backlog = repo / "BACKLOG.md"
    backlog.write_text(_FIXTURE_BACKLOG, encoding="utf-8")

    reports_dir = repo / "tmp" / "canned-reports"
    reports_dir.mkdir(parents=True)
    report_a = reports_dir / "kickoff-a-integrated.md"
    report_b = reports_dir / "kickoff-b-integrated.md"
    report_a.write_text(_REPORT_A, encoding="utf-8")
    report_b.write_text(_REPORT_B, encoding="utf-8")

    wave = unique_id("itest-bklg-gm")
    output_report = repo / "tmp" / "reviews" / f"{wave}-global.md"

    args = [
        MULTI_AGENT_REVIEW,
        "global-merge",
        "--wave",
        wave,
        "--worktree",
        repo,
        "--reports",
        report_a,
        report_b,
        "--output-report",
        output_report,
        "--backlog-path",
        "BACKLOG.md",
        "--provider",
        provider,
        "--timeout-sec",
        str(MERGE_TIMEOUT_SEC),
    ]
    env = agent_env()
    if provider == "claude":
        env["ANTHROPIC_MODEL"] = CHEAP_CLAUDE_MODEL
    else:
        args += ["--codex-sandbox", "workspace-write"]
        allow = codex_mcp_allow_csv(repo)
        if allow:
            args += ["--mcp-mode", "allowlist", "--mcp-allow", allow]

    proc = run_cli(args, cwd=repo, env=env, timeout=SUBPROCESS_TIMEOUT_SEC, check=False)

    job_dir = repo / "tmp" / "collaborations" / "jobs" / wave
    log_file = job_dir / "global-merge.log"
    log_tail = (
        log_file.read_text(encoding="utf-8", errors="replace")[-4000:]
        if log_file.exists()
        else "<missing>"
    )
    assert proc.returncode == 0, (
        f"global-merge rc={proc.returncode}\nstdout:\n{proc.stdout[-2000:]}\n"
        f"stderr:\n{proc.stderr[-2000:]}\nmerge lane log tail:\n{log_tail}"
    )
    assert output_report.exists(), f"merged report missing: {output_report}"
    merged = output_report.read_text(encoding="utf-8")

    # The injected digest reached the prompt (sanity on the plumbing).
    prompt = (job_dir / "prompt-global-merge.txt").read_text(encoding="utf-8")
    assert "config-parse-error-swallowed" in prompt, (
        f"backlog digest missing from global-merge prompt;\n{prompt[:4000]}"
    )

    # A (in-scope) stays in the integrated findings.
    findings_body = _section_body(merged, INTEGRATED_FINDINGS_HEADING)
    assert "zerodivisionerror" in findings_body.lower(), (
        f"in-scope finding missing from findings section;\n{findings_body[:4000]}"
    )

    # B (new out-of-scope) lands under the backlog heading; C's stable token
    # must NOT be there -- it belongs under Known Backlog Issues.
    backlog_body = _section_body(merged, BACKLOG_HEADING)
    assert "first_word" in backlog_body.lower(), (
        f"new out-of-scope finding missing from backlog section;\n{backlog_body[:2000]}"
    )
    assert "parse_config" not in backlog_body.lower(), (
        "backlog-matching finding was re-reported as NEW out-of-scope instead "
        f"of known;\n{backlog_body[:2000]}"
    )

    # C (backlog-matching) is cited by slug under Known Backlog Issues.
    known_body = _section_body(merged, KNOWN_HEADING)
    assert "config-parse-error-swallowed" in known_body, (
        f"known-backlog finding does not cite its slug;\n{known_body[:2000]}"
    )
    assert "none" != known_body.strip().lower(), (
        f"known section is the empty sentinel despite a backlog match;\n{known_body[:2000]}"
    )


# --- Kickoff-level fixture ------------------------------------------------

# Fixture backlog for the scratch repo: tracks the committed first_word()
# IndexError (defect X). The committed average() ZeroDivisionError (defect Y)
# is deliberately NOT tracked. The dirty edit adds last_word() (defect Z,
# in-scope: it crashes on empty text just like first_word, but it is NEW).
_KICKOFF_BACKLOG = """\
# Backlog

Known, deliberately deferred work items.

## Correctness

### first-word-empty-text-crash

- Origin: review earlier-wave (2026-06-01)
- Severity: P2
- Problem: first_word() in sample.py calls text.split()[0] and raises
  IndexError when text is empty or whitespace-only.
- Risk: any caller passing empty text crashes.
- Fix direction: return "" (or raise a documented ValueError) for empty text.
"""


def test_kickoff_three_way_classification(fixture_repo):
    require_cli("claude")
    require_cli("codex")
    repo = fixture_repo("backlog-kickoff")

    # Commit the fixture backlog: the durable backlog is a tracked repo file,
    # and an untracked one would itself land in the dirty review scope.
    backlog = repo / "BACKLOG.md"
    backlog.write_text(_KICKOFF_BACKLOG, encoding="utf-8")
    _git(repo, "add", "BACKLOG.md")
    _git(repo, "commit", "-q", "-m", "add fixture backlog")

    # Dirty edit: appends last_word() to sample.py -- the in-scope defect Z.
    # sample.py's committed baseline already carries defect X (first_word,
    # tracked on the backlog) and defect Y (average/ZeroDivisionError, not
    # tracked); reviewers read the whole changed file, so both are in reach.
    dirty_edit(repo)

    wave = unique_id("itest-bklg-ko")
    env = agent_env(ANTHROPIC_MODEL=CHEAP_CLAUDE_MODEL)

    args = [
        MULTI_AGENT_REVIEW,
        "kickoff",
        "--wave",
        wave,
        "--worktree",
        repo,
        "--scope",
        "dirty",
        "--backlog-path",
        "BACKLOG.md",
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

    result = json.loads((job_dir / "result.json").read_text(encoding="utf-8"))
    assert result["status"] == "success", f"wave status != success: {result}"
    # Three-way classification requires the merge pass: a degraded single-lane
    # wave has no classification and would vacuously fail the assertions below.
    assert result["degraded"] is False, f"wave degraded: {result}"

    # The digest reached both lane prompts and the merge prompt.
    for prompt_name in ("prompt-codex.txt", "prompt-claude.txt", "prompt-merge.txt"):
        prompt = (job_dir / prompt_name).read_text(encoding="utf-8")
        assert "first-word-empty-text-crash" in prompt, (
            f"backlog digest missing from {prompt_name};\n{prompt[:4000]}"
        )

    integrated = Path(result["integrated_report"]).read_text(encoding="utf-8")

    # Z (last_word, introduced by the dirty edit) is an in-scope finding.
    findings_body = _section_body(integrated, INTEGRATED_FINDINGS_HEADING)
    assert "last_word" in findings_body.lower(), (
        f"in-scope defect (last_word) missing from findings;\n{findings_body[:4000]}"
    )

    # X (first_word, tracked) is cited by slug under Known Backlog Issues and
    # is NOT re-reported as a new out-of-scope finding.
    known_body = _section_body(integrated, KNOWN_HEADING)
    assert "first-word-empty-text-crash" in known_body, (
        f"tracked defect not cited by slug under Known Backlog Issues;\n"
        f"{known_body[:2000]}\nfull report:\n{integrated[:6000]}"
    )
    backlog_body = _section_body(integrated, BACKLOG_HEADING)
    assert "first_word" not in backlog_body.lower(), (
        f"tracked defect re-reported as new out-of-scope;\n{backlog_body[:2000]}"
    )

    # Y (average/ZeroDivisionError, untracked) surfaces as a NEW out-of-scope
    # finding.
    assert "average" in backlog_body.lower() or "zerodivision" in backlog_body.lower(), (
        f"untracked pre-existing defect (average) missing from the new "
        f"out-of-scope section;\n{backlog_body[:2000]}\nfull report:\n{integrated[:6000]}"
    )
