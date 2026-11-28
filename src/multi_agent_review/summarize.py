"""Deterministic formatter for review result.json files.

Reads one or more result.json files produced by workflow.py and renders a
hierarchical console tree with absolute paths at every level.
"""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path


def _indent(level: int) -> str:
    return "  " * level


def _model_suffix(agent: dict) -> str:
    """Render the ' (<model>, <effort>)' a lane ran on, when it is known."""
    model = agent.get("model")
    if not model:
        return ""
    effort = agent.get("effort")
    return f" ({model}, {effort})" if effort else f" ({model})"


def _agent_line(label: str, agent: dict, level: int) -> str | None:
    """Render a single 'Review by <id>: <path>' or failure line."""
    status = agent.get("status", "failed")
    report = agent.get("report")
    agent_id = agent.get("id", "unknown")
    reason = agent.get("reason")
    if status == "skipped":
        return None
    by = f"{label} by {agent_id}{_model_suffix(agent)}"
    if status == "failed":
        reason_msg = reason or "unknown"
        return f"{_indent(level)}{by}: FAILED -- {reason_msg}"
    if report:
        return f"{_indent(level)}{by}: {report}"
    return None


def format_tree(
    results: list[dict],
    *,
    branch: str | None = None,
    worktree: str | None = None,
    consolidated: str | None = None,
    summary: str | None = None,
    details: str | None = None,
    fix: bool = False,
) -> str:
    """Produce the hierarchical tree string from result dicts."""
    lines: list[str] = []

    if summary:
        lines.append(summary)
    if details:
        lines.append(details)

    if consolidated:
        lines.append(f"Findings: {consolidated}")

    # Branch: use explicit arg, or infer from first result
    effective_branch = branch
    if not effective_branch and results:
        effective_branch = results[0].get("branch")
    if effective_branch:
        lines.append(f"{_indent(1)}Branch: {effective_branch}")

    # Worktree: use explicit arg, or infer from first result
    effective_worktree = worktree
    if not effective_worktree and results:
        effective_worktree = results[0].get("worktree")
    if effective_worktree:
        lines.append(f"{_indent(1)}Worktree: {effective_worktree}")

    for i, result in enumerate(results, 1):
        wave_num = i
        status = result.get("status", "unknown")
        integrated = result.get("integrated_report")

        wave_label = f"Wave {wave_num}"
        if integrated:
            lines.append(f"{_indent(1)}{wave_label}: {integrated}")
        else:
            detail = result.get("blocker") or result.get("message") or status
            lines.append(f"{_indent(1)}{wave_label}: {detail}")

        agents = result.get("agents", {})
        merge = result.get("merge", {})
        fix_entry = result.get("fix")

        # Merge line (the integrated review)
        merge_line = _agent_line("Review", merge, level=2)
        if merge_line:
            lines.append(merge_line)

        # Fix line (changes) — only in fix mode
        if fix and fix_entry and fix_entry.get("status") != "not_requested":
            fix_line = _agent_line("Changes", fix_entry, level=2)
            if fix_line:
                lines.append(fix_line)

        # Fix worktree — only in fix mode
        if fix:
            fix_worktree = result.get("fix_worktree")
            if fix_worktree:
                lines.append(f"{_indent(2)}Worktree: {fix_worktree}")

        # Agent details — only if there are review agents to show
        active_agents = {k: v for k, v in agents.items() if v.get("status") != "skipped"}
        if active_agents:
            # Only show Agents section if there's more than one active agent
            # or if there's a merge (meaning agents produced sub-reports)
            show_agents_header = len(active_agents) > 1 or (
                merge.get("status") == "success" and len(active_agents) >= 1
            )
            if show_agents_header and len(active_agents) > 1:
                lines.append(f"{_indent(2)}Agents")
                for agent in active_agents.values():
                    line = _agent_line("Review", agent, level=3)
                    if line:
                        lines.append(line)
            elif len(active_agents) == 1:
                # Single agent, no Agents header
                agent = next(iter(active_agents.values()))
                line = _agent_line("Review", agent, level=2)
                if line:
                    lines.append(line)

    return "\n".join(lines)


def write_consolidated_md(
    tree: str,
    path: str,
) -> None:
    """Write the consolidated Markdown report."""
    p = Path(path)
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_text(f"# Review Summary\n\n```\n{tree}\n```\n", encoding="utf-8")


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="review-summarize",
        description="Format review result.json files into a hierarchical tree.",
    )
    parser.add_argument(
        "result_files",
        nargs="+",
        help="One or more result.json file paths",
    )
    parser.add_argument("--branch", help="Branch name")
    parser.add_argument("--worktree", help="Top-level review worktree path")
    parser.add_argument("--consolidated", help="Path to write consolidated .md report")
    parser.add_argument("--summary", help="One-line summary (first line of output)")
    parser.add_argument("--details", help="Short details (second line of output)")
    parser.add_argument("--fix", action="store_true", help="Include Changes/Worktree for fix mode")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    results: list[dict] = []
    for path_str in args.result_files:
        p = Path(path_str)
        if not p.exists():
            print(f"error: result file not found: {p}", file=sys.stderr)
            return 1
        try:
            results.append(json.loads(p.read_text(encoding="utf-8")))
        except (json.JSONDecodeError, OSError) as exc:
            print(f"error: failed to read {p}: {exc}", file=sys.stderr)
            return 1

    tree = format_tree(
        results,
        branch=args.branch,
        worktree=args.worktree,
        consolidated=args.consolidated,
        summary=args.summary,
        details=args.details,
        fix=args.fix,
    )

    print(tree)

    if args.consolidated:
        write_consolidated_md(tree, args.consolidated)

    return 0


if __name__ == "__main__":
    sys.exit(main())
