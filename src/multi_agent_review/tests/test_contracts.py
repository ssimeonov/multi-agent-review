from __future__ import annotations

import tempfile
import unittest
from pathlib import Path

from multi_agent_review.contracts import validate_report_contract_with_reason


def validate_report_contract(report_path: Path, report_kind: str = "review") -> bool:
    ok, _ = validate_report_contract_with_reason(report_path, report_kind)
    return ok


class ReportContractTests(unittest.TestCase):
    def _write(self, text: str) -> Path:
        tmp = tempfile.NamedTemporaryFile(delete=False)
        tmp.close()
        path = Path(tmp.name)
        path.write_text(text, encoding="utf-8")
        self.addCleanup(path.unlink, missing_ok=True)
        return path

    def test_no_findings_review_is_valid(self) -> None:
        report = self._write(
            """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_with_trailing_period_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
No findings.

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_with_case_variation_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
no findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_with_integrated_findings_heading_is_accepted_for_review(self) -> None:
        report = self._write(
            """
## Integrated Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_with_severity_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
No findings
Severity: P1

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_with_additional_content_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
No findings
- Issue: contradictory finding detail

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_no_findings_allows_severity_text_outside_findings(self) -> None:
        report = self._write(
            """
## Findings
No findings

## Intent vs Behavior vs Documentation
Aligned

## Residual Risks / Test Gaps
Historical context referenced Severity: P2 from a prior wave.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_review_is_valid(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_fix_label(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_sources_label(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix: preserve per-lane mcp mode
- Sources: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_concise_evidence_label(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix: preserve per-lane mcp mode
- Concise evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_lane_coverage_as_evidence(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix: preserve per-lane mcp mode
- Lane coverage: Codex + Claude

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_markdown_labels(self) -> None:
        report = self._write(
            """
## Findings
* Severity: P1
* Location: libs/multi_agent_review/runner.py:42
* **Issue:** fallback logic loses codex mode override
* **Risk:** retries never trigger fallback
* **Fix recommendation:** preserve per-lane mcp mode
* **Evidence:** codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_structured_finding_accepts_missing_severity_value(self) -> None:
        report = self._write(
            """
## Findings
- Severity:
- Issue: fallback logic loses codex mode override
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Intent is retry fallback; behavior dropped mode state.

## Residual Risks / Test Gaps
No regression test exists for lane-specific mcp mode.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_multiple_findings_accept_incomplete_fields(self) -> None:
        report = self._write(
            """
## Findings
1. **Severity:** P1 | **Issue:** first issue | **Location:** libs/multi_agent_review/runner.py:10 | **Risk:** high risk | **Fix direction:** do x | **Evidence:** lane output
2. **Severity:** P2 | **Issue:** second issue | **Location:** libs/multi_agent_review/workflow.py:20 | **Fix direction:** do y | **Evidence:** lane output

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_single_line_pipe_delimited_finding_is_valid(self) -> None:
        report = self._write(
            """
## Findings
1. Severity: P1 | File:line: libs/multi_agent_review/runner.py:10 | Issue: first issue | Risk: high risk | Fix direction: do x | Evidence: lane output

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_multiple_findings_accept_any_severity_order(self) -> None:
        report = self._write(
            """
## Findings
1. **Severity:** P2 | **Issue:** first issue | **Location:** libs/multi_agent_review/runner.py:10 | **Risk:** medium risk | **Fix direction:** do x | **Evidence:** lane output
2. **Severity:** P1 | **Issue:** second issue | **Location:** libs/multi_agent_review/workflow.py:20 | **Risk:** high risk | **Fix direction:** do y | **Evidence:** lane output

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_heading_style_findings_are_valid(self) -> None:
        report = self._write(
            """
## Findings
### 1. P1 - mcp parsing bug
- Severity: P1
- Location: libs/multi_agent_review/runner.py:60
- Issue: JSON prefix parsing can misread output.
- Risk: MCP fallback can be applied incorrectly.
- Fix direction: parse only trailing JSON payload.
- Evidence: prefixed log lines break raw.find('[') approach.

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_mixed_heading_and_list_findings_are_valid(self) -> None:
        report = self._write(
            """
## Findings
### 1. P1 - mcp parsing bug
- Severity: P1
- Location: libs/multi_agent_review/runner.py:60
- Issue: JSON prefix parsing can misread output.
- Risk: MCP fallback can be applied incorrectly.
- Fix direction: parse only trailing JSON payload.
- Evidence: prefixed log lines break raw.find('[') approach.

- Severity: P2
- Location: libs/multi_agent_review/workflow.py:88
- Issue: changed-files parser accepts whitespace-only rows.
- Risk: review scope can include empty paths.
- Fix direction: strip and drop all-whitespace entries.
- Evidence: malformed changed-files inputs include blank lines.

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_explicit_severity_label_wins_over_issue_text_match(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Issue: legacy note mentions severity: P0 in historical context
- Location: libs/multi_agent_review/contracts.py:130
- Risk: parser may misclassify findings
- Fix direction: prioritize explicit Severity labels
- Evidence: issue text can include severity tokens

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_non_standard_severity_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
- Severity: high
- Issue: historical context references severity: P0
- Location: libs/multi_agent_review/contracts.py:130
- Risk: parser may misclassify findings
- Fix direction: require P0-P3 in Severity field
- Evidence: issue text can include severity tokens

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_plain_label_finding_block_is_valid(self) -> None:
        report = self._write(
            """
## Findings
Severity: P1
Issue: fallback logic loses codex mode override
File:line: [runner.py](/tmp/runner.py):42
Risk: retries never trigger fallback
Fix direction: preserve per-lane mcp mode
Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_risk_line_with_embedded_p_token_does_not_split_finding(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Location: libs/multi_agent_review/runner.py:42
- Issue: fallback logic loses codex mode override
- Risk: impact can reach P2-level blast radius
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_location_accepts_markdown_line_anchor_form(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Location: [runner.py](/tmp/runner.py#L42)
- Issue: fallback logic loses codex mode override
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_location_accepts_standalone_line_anchor(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Location: #L42
- Issue: fallback logic loses codex mode override
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_location_accepts_non_path_token(self) -> None:
        report = self._write(
            """
## Findings
- Severity: P1
- Location: Risk:42
- Issue: fallback logic loses codex mode override
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_list_finding_accepts_bolded_severity_value(self) -> None:
        report = self._write(
            """
## Findings
1. Severity: **P1**
File:line: [contracts.py:135](/tmp/contracts.py:135)
Issue: validator only checks label presence.
Risk: malformed findings can pass.
Fix direction: parse concrete values per required field.
Evidence: location label currently allows non-concrete references.

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_more_than_eight_findings_is_accepted(self) -> None:
        findings = "\n".join(
            [
                (
                    f"{idx}. Severity: P3 | "
                    f"Location: libs/multi_agent_review/workflow.py:{idx} | "
                    f"Issue: issue {idx} | "
                    f"Risk: risk {idx} | "
                    f"Fix direction: fix {idx} | "
                    f"Evidence: evidence {idx}"
                )
                for idx in range(1, 10)
            ]
        )
        report = self._write(
            f"""
## Findings
{findings}

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_missing_required_section_is_accepted(self) -> None:
        report = self._write(
            """
## Findings
No findings

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "review"))

    def test_merge_requires_cross_lane_sections(self) -> None:
        report = self._write(
            """
## Integrated Findings
No findings

## Explicit Disagreements
None

## Cross-lane confidence notes
Both lanes converged.

## Recommended fix order
1. None

## Intent vs Behavior vs Documentation
Aligned.

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "merge"))

    def test_merge_missing_explicit_disagreements_is_accepted(self) -> None:
        report = self._write(
            """
## Integrated Findings
No findings

## Cross-lane confidence notes
Both lanes converged.

## Recommended fix order
1. None

## Intent vs Behavior vs Documentation
Aligned.

## Residual Risks / Test Gaps
None
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "merge"))

    def test_merge_with_findings_accepts_missing_issue_fields(self) -> None:
        report = self._write(
            """
## Integrated Findings
- Severity: P1
- Location: libs/multi_agent_review/runner.py:42
- Risk: retries never trigger fallback
- Fix direction: preserve per-lane mcp mode
- Evidence: codex lane always receives auto mode

## Explicit Disagreements
None

## Cross-lane confidence notes
Both lanes converged.

## Recommended fix order
1. Fix retry logic.

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "merge"))

    def test_merge_with_findings_accepts_lane_support_as_evidence(self) -> None:
        report = self._write(
            """
## Integrated Findings
1. Severity: P1
Location: [runner.py:42](/tmp/runner.py:42)
Lane support: Codex only
Issue: retry path is ineffective for discovery failures.
Risk: fallback can repeat same failure.
Fix direction: do not fallback on mcp_discovery_failed.

## Explicit Disagreements
None

## Cross-lane confidence notes
Medium confidence.

## Recommended fix order
1. Fix fallback condition.

## Intent vs Behavior vs Documentation
Mismatch.

## Residual Risks / Test Gaps
No regression tests.
""".strip()
        )
        self.assertTrue(validate_report_contract(report, "merge"))


if __name__ == "__main__":
    unittest.main()
