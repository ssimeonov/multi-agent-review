"""multi-agent-review global-merge against a real agent CLI.

Feeds two tiny canned per-kickoff integrated reports to the global-merge
subcommand and asserts the cross-kickoff contract: exit code 0, the merged
canonical findings document exists and is non-empty, and it carries the
backlog heading from the merge.global template heading contract.

Provider note: this test is parametrized over both providers global-merge
supports. The claude lane runs against an empty MCP config and is
host-independent, so it never depends on whatever MCP servers the host's codex
config happens to declare. The codex lane exercises the default provider path
(global-merge defaults to codex). It is not host-independent: run_global_merge
defaults to --mcp-mode disable-all, which emits -c
mcp_servers.<name>.enabled=false overrides that a strict codex build can reject
(see docs/claude-code-host-notes.md Section 11). The codex variant therefore
uses the allowlist escape hatch -- it passes --mcp-mode allowlist --mcp-allow
<csv> built from codex_mcp_allow_csv() so codex runs clean against the host's
existing config, and require_cli("codex") skips the variant when the codex CLI
is absent.
"""

from __future__ import annotations

import re

import pytest

from conftest import (
    BIN_DIR,
    CHEAP_CLAUDE_MODEL,
    agent_env,
    codex_mcp_allow_csv,
    require_cli,
    run_cli,
    unique_id,
)

pytestmark = pytest.mark.integration

MULTI_AGENT_REVIEW = BIN_DIR / "multi-agent-review"
MERGE_TIMEOUT_SEC = 600
SUBPROCESS_TIMEOUT_SEC = 900

BACKLOG_HEADING = "## Out-of-Scope Findings (Backlog)"
KNOWN_BACKLOG_HEADING = "## Known Backlog Issues"
INTEGRATED_FINDINGS_HEADING = "## Integrated Findings"

# Two canned per-kickoff integrated reports. Kickoff A and kickoff B share
# one duplicated in-scope finding -- the average()/empty-list bug carrying the
# stable token "ZeroDivisionError" -- so a correct merge collapses it to a
# single occurrence (asserted below). B also carries one pre-existing
# out-of-scope finding -- the first_word()/IndexError bug carrying the stable
# token "first_word" -- which must survive under the backlog heading (also
# asserted below).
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

## Recommended Fix Order

1. Guard average() against empty input.

## Out-of-Scope Findings (Backlog)

- [P2] sample.py:10 -- first_word() IndexError on empty text (pre-existing).

## Residual Risks / Test Gaps

None
"""


@pytest.mark.parametrize("provider", ["claude", "codex"])
def test_global_merge_contract(provider, fixture_repo):
    require_cli(provider)
    repo = fixture_repo(f"global-merge-{provider}")

    reports_dir = repo / "tmp" / "canned-reports"
    reports_dir.mkdir(parents=True)
    report_a = reports_dir / "kickoff-a-integrated.md"
    report_b = reports_dir / "kickoff-b-integrated.md"
    report_a.write_text(_REPORT_A, encoding="utf-8")
    report_b.write_text(_REPORT_B, encoding="utf-8")

    wave = unique_id("itest-gmerge")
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
        # Escape hatch for override-incompatible codex MCP config entries.
        # codex_mcp_allow_csv() reuses the runner's config-file fallback, so it
        # enumerates the same servers the merge lane will try to disable. When
        # it returns servers, pass them as the allowlist so the run stays clean;
        # "" means no servers are configured anywhere, in which case default
        # disable-all is a clean no-op (it emits no overrides to reject).
        allow = codex_mcp_allow_csv(repo)
        if allow:
            args += ["--mcp-mode", "allowlist", "--mcp-allow", allow]

    proc = run_cli(
        args,
        cwd=repo,
        env=env,
        timeout=SUBPROCESS_TIMEOUT_SEC,
        check=False,
    )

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
    assert merged.strip(), "merged report is empty"
    assert BACKLOG_HEADING in merged, (
        f"merged report lacks the backlog heading {BACKLOG_HEADING!r};\n"
        f"report:\n{merged[:4000]}"
    )

    # Heading contract: the known-backlog section must exist even with no
    # backlog provided (this test passes no --backlog-path), carrying the
    # 'Not checked (no backlog provided)' sentinel. Match the distinctive
    # phrase "no backlog provided" rather than the full sentinel text: the
    # load-bearing distinction is provided-vs-not (a bare 'None' would falsely
    # claim the backlog was checked), and real agents occasionally rephrase
    # the leading words while preserving that parenthetical.
    assert KNOWN_BACKLOG_HEADING in merged, (
        f"merged report lacks the known-backlog heading {KNOWN_BACKLOG_HEADING!r};\n"
        f"report:\n{merged[:4000]}"
    )
    known_section = merged.split(KNOWN_BACKLOG_HEADING, 1)[1]
    next_known_heading = known_section.find("\n## ")
    known_body = known_section if next_known_heading == -1 else known_section[:next_known_heading]
    assert "no backlog provided" in known_body.lower(), (
        "known-backlog section should carry the 'Not checked (no backlog "
        f"provided)' sentinel when no backlog was passed;\n{known_body[:2000]}"
    )
    assert known_body.strip().lower() != "none", (
        "known-backlog section must not be a bare 'None' when no backlog was "
        f"passed -- that would claim the backlog was checked;\n{known_body[:2000]}"
    )

    # Cross-kickoff dedupe: both canned reports describe the same in-scope
    # average()/empty-list bug, each carrying the token "ZeroDivisionError".
    # A correct merge collapses them to ONE finding in the ## Integrated
    # Findings section. Count FINDINGS mentioning the token, not raw token
    # occurrences: a single merged finding may legitimately repeat the token
    # inside its own body (e.g. an evidence line citing what each kickoff
    # reported), so a raw count flags correct verbose output as a dedupe
    # regression. A finding is a top-level list item ("- " at column zero);
    # the section is sliced heading-to-next-heading, mirroring the backlog
    # slice below, and scoped so restatements in later sections don't count.
    assert INTEGRATED_FINDINGS_HEADING in merged, (
        f"merged report lacks the integrated findings heading "
        f"{INTEGRATED_FINDINGS_HEADING!r};\nreport:\n{merged[:4000]}"
    )
    findings_section = merged.split(INTEGRATED_FINDINGS_HEADING, 1)[1]
    next_findings_heading = findings_section.find("\n## ")
    findings_body = (
        findings_section if next_findings_heading == -1 else findings_section[:next_findings_heading]
    )
    finding_items = re.split(r"\n(?=- )", findings_body.strip())
    dup_findings = [item for item in finding_items if "zerodivisionerror" in item.lower()]
    assert len(dup_findings) == 1, (
        f"expected the duplicated in-scope finding to collapse to a single "
        f"finding mentioning 'ZeroDivisionError' in the integrated findings "
        f"section, found {len(dup_findings)};\nfindings section:\n{findings_body[:4000]}"
    )

    # Backlog preservation: the pre-existing out-of-scope finding from report B
    # (the first_word()/IndexError bug) must survive under the backlog heading,
    # and the backlog section must not be the literal 'None' sentinel. Slice the
    # backlog section from its heading to the next top-level heading (if any).
    backlog_section = merged.split(BACKLOG_HEADING, 1)[1]
    next_heading = backlog_section.find("\n## ")
    backlog_body = backlog_section if next_heading == -1 else backlog_section[:next_heading]
    assert backlog_body.strip().lower() != "none", (
        "backlog section is the empty 'None' sentinel despite an out-of-scope "
        f"input finding;\nbacklog section:\n{backlog_body[:2000]}"
    )
    assert "first_word" in backlog_body.lower(), (
        "backlog section does not preserve the pre-existing out-of-scope "
        f"first_word() finding;\nbacklog section:\n{backlog_body[:2000]}"
    )
