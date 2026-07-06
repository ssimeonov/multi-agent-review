"""Report contract validation for review lanes.

IMPORTANT — Design Decision (2026-03):

The contract validator intentionally checks ONLY that a report file exists and
contains non-empty, non-whitespace content. It does NOT validate structure,
formatting, field presence, severity labels, or any other aspect of report content.

WHY: LLM output is inherently variable. Every attempt to validate report structure
with regex or label matching has failed — the LLM uses different heading styles,
different label names (File vs Location vs Path), multi-line vs inline values,
backtick-wrapped paths, directory-level locations, bold formatting, etc. Each
failure triggered a patch to the validator, creating an ever-growing brittle
regex machine that rejected valid, high-quality reviews over formatting trivia.

The correct place to handle output quality is in the prompts (guidance, not
demands) and in the skill/agent orchestration layer that presents results to
the user. The contract validator is a gate, not a quality filter — its only job
is to confirm the agent produced something.
"""

from __future__ import annotations

from pathlib import Path


def validate_report_contract_with_reason(report_path: Path, report_kind: str = "review") -> tuple[bool, str]:
    """Return (is_valid, reason_code) for contract validation.

    Checks only that the report file exists and contains non-empty,
    non-whitespace content. All structural/formatting validation has been
    intentionally removed — see module docstring for rationale.
    """
    if not report_path.exists():
        return False, "missing_report"
    if report_path.stat().st_size == 0:
        return False, "empty_report"
    text = report_path.read_text(encoding="utf-8", errors="replace")
    if not text.strip():
        return False, "whitespace_only_report"
    return True, "ok"
