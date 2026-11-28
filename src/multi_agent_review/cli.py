"""CLI entrypoint for dual-lane review tooling."""

from __future__ import annotations

import argparse
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import tomllib
from pathlib import Path

from .backlog import (
    EMPTY_BACKLOG_PLACEHOLDER,
    BacklogFormatError,
    append_entries,
    digest_markdown,
    find_default_backlog,
    parse_backlog,
    parse_items_json,
)
from .config import CONFIG_DIR_NAME, CONFIG_VERSION, ReviewConfigError
from .lane_models import LaneModelError, codex_config_path, describe_lane_model, select_lane_model
from .runner import (
    CLAUDE_PERMISSION_MODES,
    DEFAULT_CLAUDE_PERMISSION_MODE,
    LaneMcpDiscoveryError,
    LaneSpec,
    _build_codex_mcp_overrides,
    _discover_codex_mcp_servers,
    run_lane,
)
from .templates import (
    DEFAULT_TEMPLATE_PROFILE,
    TemplateConfigError,
    load_layered_template_catalog_info,
    render_profile_prompts,
)
from .workflow import (
    ChangedFilesInputError,
    KickoffConfig,
    resolve_path,
    run_cleanup_review_worktrees,
    run_debug,
    run_global_merge,
    run_kickoff,
    run_status,
)


def _positive_int(value: str) -> int:
    parsed = int(value)
    if parsed <= 0:
        raise argparse.ArgumentTypeError("must be a positive integer")
    return parsed


def _non_negative_int(value: str) -> int:
    parsed = int(value)
    if parsed < 0:
        raise argparse.ArgumentTypeError("must be a non-negative integer")
    return parsed


WAVE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]*$")


def _wave_name(value: str) -> str:
    if not WAVE_NAME_RE.fullmatch(value) or ".." in value:
        raise argparse.ArgumentTypeError("wave must match ^[A-Za-z0-9][A-Za-z0-9._-]*$ and not contain '..'")
    return value


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="multi_agent_review")
    subparsers = parser.add_subparsers(dest="command", required=True)

    kickoff = subparsers.add_parser("kickoff", help="Launch codex+claude review lanes and merge")
    kickoff.add_argument("--wave", required=True, type=_wave_name)
    kickoff.add_argument("--worktree", default=".")
    kickoff.add_argument("--scope", choices=("staged", "dirty", "all"), default="dirty")
    kickoff.add_argument(
        "--changed-files",
        help=(
            "Inline comma-separated list of changed files. Entries must be "
            "worktree-relative paths (absolute paths and '..' traversal are "
            "rejected). Mutually exclusive with --changed-files-path."
        ),
    )
    kickoff.add_argument(
        "--changed-files-path",
        help=(
            "Path to a file (newline- or JSON-list) naming the changed files. "
            "Entries must be worktree-relative paths (absolute paths and '..' "
            "traversal are rejected). Mutually exclusive with --changed-files."
        ),
    )
    kickoff.add_argument("--output-root")
    kickoff.add_argument("--max-attempts", type=_positive_int, default=3)
    kickoff.add_argument("--mcp-mode", choices=("disable-all", "allowlist", "auto"), default="disable-all")
    kickoff.add_argument("--mcp-allow", default="")
    kickoff.add_argument(
        "--merge-mcp-mode",
        choices=("disable-all", "allowlist"),
        default="disable-all",
        help=(
            "MCP mode for the merge lane (default: disable-all). "
            "See docs/claude-code-host-notes.md Section 11."
        ),
    )
    kickoff.add_argument(
        "--merge-mcp-allow",
        default="",
        help="Servers to leave enabled in the merge lane under --merge-mcp-mode allowlist.",
    )
    kickoff.add_argument("--lane-timeout-sec", type=_non_negative_int, default=1800)
    kickoff.add_argument("--no-growth-timeout-sec", type=_non_negative_int)
    kickoff.add_argument("--claude-stream-max-bytes", type=_positive_int, default=52_428_800)
    kickoff.add_argument("--skip-preflight", action="store_true")
    kickoff.add_argument(
        "--mutation-guard-ignore",
        default=None,
        help="Comma-separated paths to exclude from worktree mutation detection",
    )
    kickoff.add_argument("--codex-bin", default="codex")
    kickoff.add_argument(
        "--codex-sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default="workspace-write",
    )
    kickoff.add_argument("--claude-bin", default="claude")
    kickoff.add_argument(
        "--claude-permission-mode",
        choices=CLAUDE_PERMISSION_MODES,
        default=DEFAULT_CLAUDE_PERMISSION_MODE,
        help=(
            "How Claude lanes may act. auto (default): Claude Code auto mode reviews "
            "each action, nothing waits on a prompt, lanes get read and shell tools "
            "only, only your user settings load (none from the reviewed tree), and each "
            "lane's transcript is kept. bypass: the earlier launch with no permission "
            "checks and no transcript; it loads the reviewed tree's project settings, "
            "so their hooks run. For comparison or as a fallback on trusted code."
        ),
    )
    kickoff.add_argument("--merge-max-attempts", type=_positive_int, default=2)
    kickoff.add_argument("--template-config")
    kickoff.add_argument("--template-profile", default=DEFAULT_TEMPLATE_PROFILE)
    kickoff.add_argument(
        "--lens",
        default=None,
        help=(
            "Active lens name, used only to scope repo criteria chunks under "
            ".multi-agent-review/criteria (chunks with a matching 'lenses:' "
            "entry, plus unscoped chunks, are appended). Does not itself select "
            "templates; the caller still passes --review-template-name / "
            "--merge-template-name."
        ),
    )
    kickoff.add_argument("--review-template-name")
    kickoff.add_argument("--merge-template-name")
    kickoff.add_argument("--template-vars-json")
    kickoff.add_argument("--template-vars-file")
    kickoff.add_argument(
        "--review-worktree",
        default=None,
        help=(
            "Run review lanes in an isolated worktree. Changed files are resolved "
            "against the origin worktree and their uncommitted content is "
            "materialized in the review worktree before lanes run; files the "
            "origin change deletes are removed from the review worktree so lanes "
            "never reason from deleted code. "
            "'auto' creates a temporary worktree, runs the review, copies artifacts back, "
            "and cleans up on success (on failure the worktree is preserved for "
            "diagnosis). Any other value is treated as a path to an existing worktree."
        ),
    )
    kickoff.add_argument(
        "--backlog-path",
        help=(
            "Path to the project's durable backlog file (e.g. BACKLOG.md). "
            "Resolved against the origin worktree. When set, a compact digest of "
            "unresolved entries is injected into review and merge prompts as the "
            "reserved known_backlog_md variable, enabling the three-way scope "
            "classification (in-scope / out-of-scope / known)."
        ),
    )
    kickoff.add_argument(
        "--materialize-files-path",
        help=(
            "Path to a file (newline- or JSON-list) naming the union of the full "
            "changeset to materialize in the review worktree. Widens what is "
            "VISIBLE to the lanes (so cross-partition dependencies read at their "
            "post-change state) without widening the attention scope in "
            "changed-files.txt. Entries must be worktree-relative paths (absolute "
            "paths and '..' traversal are rejected). Only valid with --review-worktree."
        ),
    )

    template_list = subparsers.add_parser("list-templates", help="List available template names and profiles")
    template_list.add_argument("--worktree", default=".")
    template_list.add_argument("--template-config")
    template_list.add_argument("--output", choices=("text", "json"), default="text")

    lens_list = subparsers.add_parser(
        "list-lenses",
        help="List review lenses from the layered template catalog (packaged + project overlay)",
    )
    lens_list.add_argument("--worktree", default=".")
    lens_list.add_argument("--template-config")
    lens_list.add_argument("--output", choices=("text", "json"), default="text")

    init = subparsers.add_parser(
        "init",
        help="Scaffold .multi-agent-review/ (config + example criteria) in a repo",
    )
    init.add_argument(
        "--worktree",
        default=".",
        help="Repo root to scaffold into (default: current directory).",
    )

    doctor = subparsers.add_parser(
        "doctor",
        help="Check prerequisites for running reviews (claude, codex, uv, git, MCP)",
    )
    doctor.add_argument("--output", choices=("text", "json"), default="text")

    global_merge = subparsers.add_parser(
        "global-merge",
        help="Integrate integrated reports from multiple kickoffs into one canonical findings document",
    )
    global_merge.add_argument("--wave", required=True, type=_wave_name)
    global_merge.add_argument("--worktree", required=True)
    global_merge.add_argument(
        "--reports",
        nargs="+",
        required=True,
        metavar="REPORT",
        help="Two or more per-kickoff integrated report paths to merge.",
    )
    global_merge.add_argument("--output-report", required=True)
    global_merge.add_argument(
        "--provider",
        choices=("codex", "claude"),
        default="codex",
        help="Provider for the merge lane (default: codex, matching the per-kickoff merge lane).",
    )
    global_merge.add_argument("--merge-template-name", default="merge.global")
    global_merge.add_argument("--template-config")
    global_merge.add_argument("--template-vars-json")
    global_merge.add_argument("--template-vars-file")
    global_merge.add_argument("--output-root")
    global_merge.add_argument("--timeout-sec", type=_non_negative_int, default=1800)
    global_merge.add_argument("--no-growth-timeout-sec", type=_non_negative_int)
    global_merge.add_argument("--claude-stream-max-bytes", type=_positive_int, default=52_428_800)
    global_merge.add_argument("--codex-bin", default="codex")
    global_merge.add_argument(
        "--codex-sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default="workspace-write",
    )
    global_merge.add_argument("--claude-bin", default="claude")
    global_merge.add_argument(
        "--claude-permission-mode",
        choices=CLAUDE_PERMISSION_MODES,
        default=DEFAULT_CLAUDE_PERMISSION_MODE,
        help=(
            "How Claude lanes may act. auto (default): Claude Code auto mode reviews "
            "each action, nothing waits on a prompt, lanes get read and shell tools "
            "only, only your user settings load (none from the reviewed tree), and each "
            "lane's transcript is kept. bypass: the earlier launch with no permission "
            "checks and no transcript; it loads the reviewed tree's project settings, "
            "so their hooks run. For comparison or as a fallback on trusted code."
        ),
    )
    # global-merge is a single-lane command with no preflight/fallback
    # machinery, so "auto" (which only means something to the two-lane kickoff
    # path) is intentionally omitted -- offering it would be a trap.
    global_merge.add_argument("--mcp-mode", choices=("disable-all", "allowlist"), default="disable-all")
    global_merge.add_argument("--mcp-allow", default="")
    global_merge.add_argument(
        "--backlog-path",
        help=(
            "Path to the project's durable backlog file (e.g. BACKLOG.md). When "
            "set, a compact digest of unresolved entries is injected into the "
            "global merge prompt as the reserved known_backlog_md variable, "
            "enabling the three-way scope classification (in-scope / "
            "out-of-scope / known)."
        ),
    )

    backlog_digest = subparsers.add_parser(
        "backlog-digest",
        help="Render a durable backlog file as the compact known_backlog_md digest",
    )
    backlog_digest.add_argument("--path", help="Path to the durable backlog file")
    backlog_digest.add_argument(
        "--root",
        help=(
            "Repo root to discover the backlog in (case-insensitive backlog.md "
            "lookup, BACKLOG.md preferred). Mutually exclusive with --path; "
            "exactly one of the two is required. Exit 2 when nothing is found."
        ),
    )
    backlog_digest.add_argument(
        "--include-resolved",
        action="store_true",
        help="Include entries under the Resolved section (excluded by default)",
    )
    backlog_digest.add_argument("--max-entries", type=_positive_int, default=100)
    backlog_digest.add_argument("--output", choices=("text", "json"), default="text")

    backlog_append = subparsers.add_parser(
        "backlog-append",
        help="Append new entries to a durable backlog file (append-only, dedup by slug)",
    )
    backlog_append.add_argument(
        "--path",
        required=True,
        help="Path to the durable backlog file (created with a conventions header if missing)",
    )
    backlog_append.add_argument(
        "--entries-json",
        required=True,
        help="Path to a JSON array of entry objects (title, severity, problem, risk, fix_direction, origin, optional slug)",
    )
    backlog_append.add_argument(
        "--section",
        default="Review findings",
        help="Level-2 section to append under (created before ## Resolved when absent)",
    )
    backlog_append.add_argument("--output", choices=("text", "json"), default="text")

    template_smoke = subparsers.add_parser(
        "smoke-prompts",
        help="Render prompts for configured template profiles and write sample artifacts",
    )
    template_smoke.add_argument("--worktree", default=".")
    template_smoke.add_argument("--template-config")
    template_smoke.add_argument("--template-profile")
    template_smoke.add_argument("--review-template-name")
    template_smoke.add_argument("--merge-template-name")
    template_smoke.add_argument("--template-vars-json")
    template_smoke.add_argument("--template-vars-file")
    template_smoke.add_argument("--output-dir")
    template_smoke.add_argument("--output", choices=("text", "json"), default="text")

    status = subparsers.add_parser("status", help="Summarize lane status for a wave")
    status.add_argument("--wave", required=True, type=_wave_name)
    status.add_argument("--worktree", default=".")
    status.add_argument("--output-root")

    debug = subparsers.add_parser("debug", help="Explain lane failures for a wave")
    debug.add_argument("--wave", required=True, type=_wave_name)
    debug.add_argument("--worktree", default=".")
    debug.add_argument("--output-root")
    debug.add_argument("--lane", choices=("codex", "claude", "merge"))

    cleanup_wts = subparsers.add_parser(
        "cleanup-review-worktrees",
        help="List (default) or remove stale auto-created review worktrees under .review-worktrees",
    )
    cleanup_wts.add_argument("--worktree", default=".")
    cleanup_wts.add_argument(
        "--remove",
        action="store_true",
        help=(
            "Actually remove the stale auto review worktrees. Without this flag "
            "the command runs in dry-run mode and only lists what it would remove."
        ),
    )

    lane = subparsers.add_parser("launch-lane", help="Launch a single lane")
    lane.add_argument("--lane", required=True)
    lane.add_argument("--provider", choices=("codex", "claude"), required=True)
    lane.add_argument("--worktree", required=True)
    lane.add_argument("--prompt-file", required=True)
    lane.add_argument("--report-file", required=True)
    lane.add_argument("--log-file", required=True)
    lane.add_argument("--exit-file", required=True)
    lane.add_argument("--stream-file")
    lane.add_argument("--report-kind", choices=("review", "merge"), default="review")
    lane.add_argument("--codex-bin", default="codex")
    lane.add_argument(
        "--codex-sandbox",
        choices=("read-only", "workspace-write", "danger-full-access"),
        default="read-only",
    )
    lane.add_argument("--claude-bin", default="claude")
    lane.add_argument(
        "--claude-permission-mode",
        choices=CLAUDE_PERMISSION_MODES,
        default=DEFAULT_CLAUDE_PERMISSION_MODE,
        help=(
            "How Claude lanes may act. auto (default): Claude Code auto mode reviews "
            "each action, nothing waits on a prompt, lanes get read and shell tools "
            "only, only your user settings load (none from the reviewed tree), and each "
            "lane's transcript is kept. bypass: the earlier launch with no permission "
            "checks and no transcript; it loads the reviewed tree's project settings, "
            "so their hooks run. For comparison or as a fallback on trusted code."
        ),
    )
    lane.add_argument("--mcp-mode", choices=("disable-all", "allowlist", "auto"), default="disable-all")
    lane.add_argument("--mcp-allow", default="")
    lane.add_argument("--claude-mcp-config")
    lane.add_argument("--timeout-sec", type=_non_negative_int, default=1800)
    lane.add_argument("--no-growth-timeout-sec", type=_non_negative_int)
    lane.add_argument("--claude-stream-max-bytes", type=_positive_int, default=52_428_800)
    lane.add_argument(
        "--mutation-guard-ignore",
        default=None,
        help="Comma-separated paths to exclude from worktree mutation detection",
    )

    return parser


def _resolve_for_worktree(path: str, worktree: Path) -> Path:
    candidate = Path(path).expanduser()
    if candidate.is_absolute():
        return candidate.resolve()
    return (worktree / candidate).resolve()


def _parse_template_vars_raw(value: object, *, source: str) -> dict[str, str]:
    if not isinstance(value, dict):
        raise TemplateConfigError(f"{source} must be a JSON object mapping string keys to string values")
    parsed: dict[str, str] = {}
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise TemplateConfigError(f"{source} has an invalid key: {key!r}")
        if not isinstance(item, str):
            raise TemplateConfigError(f"{source}[{key!r}] must be a string")
        normalized_key = key.strip()
        if normalized_key in parsed:
            raise TemplateConfigError(
                f"{source} contains duplicate key after normalization: {normalized_key!r}"
            )
        parsed[normalized_key] = item
    return parsed


def _parse_template_vars(args: argparse.Namespace, worktree: Path) -> dict[str, str] | None:
    file_vars: dict[str, str] = {}
    if getattr(args, "template_vars_file", None):
        vars_path = _resolve_for_worktree(args.template_vars_file, worktree)
        try:
            parsed = json.loads(vars_path.read_text(encoding="utf-8"))
        except OSError as exc:
            raise TemplateConfigError(f"unable to read template vars file at {vars_path}: {exc}") from exc
        except json.JSONDecodeError as exc:
            raise TemplateConfigError(f"invalid JSON in template vars file at {vars_path}: {exc}") from exc
        file_vars = _parse_template_vars_raw(parsed, source=f"template_vars_file:{vars_path}")

    inline_vars: dict[str, str] = {}
    if getattr(args, "template_vars_json", None):
        try:
            parsed = json.loads(args.template_vars_json)
        except json.JSONDecodeError as exc:
            raise TemplateConfigError(f"invalid JSON in --template-vars-json: {exc}") from exc
        inline_vars = _parse_template_vars_raw(parsed, source="template_vars_json")

    merged: dict[str, str] = {}
    merged.update(file_vars)
    overlaps = sorted(set(file_vars) & set(inline_vars))
    if overlaps:
        overlap_joined = ", ".join(overlaps)
        raise TemplateConfigError(
            f"template vars overlap between file and inline JSON: {overlap_joined}"
        )
    merged.update(inline_vars)
    return merged or None


def _run_launch_lane(args: argparse.Namespace) -> int:
    if args.provider == "claude" and not args.stream_file:
        print("launch-lane requires --stream-file when --provider claude", file=sys.stderr)
        return 2
    if args.provider == "claude" and not args.claude_mcp_config:
        print("launch-lane requires --claude-mcp-config when --provider claude", file=sys.stderr)
        return 2
    if args.provider == "claude" and (args.mcp_mode != "disable-all" or args.mcp_allow.strip()):
        print(
            "launch-lane requires --mcp-mode disable-all and empty --mcp-allow when --provider claude",
            file=sys.stderr,
        )
        return 2

    worktree = resolve_path(args.worktree)
    extra_fp_ignores = tuple(
        Path(p.strip()) for p in (args.mutation_guard_ignore or "").split(",") if p.strip()
    )
    spec = LaneSpec(
        lane=args.lane,
        provider=args.provider,
        worktree=worktree,
        prompt_file=_resolve_for_worktree(args.prompt_file, worktree),
        report_file=_resolve_for_worktree(args.report_file, worktree),
        log_file=_resolve_for_worktree(args.log_file, worktree),
        exit_file=_resolve_for_worktree(args.exit_file, worktree),
        stream_file=_resolve_for_worktree(args.stream_file, worktree) if args.stream_file else None,
        report_kind=args.report_kind,
        extra_fingerprint_ignores=extra_fp_ignores,
    )
    lane_exit = run_lane(
        spec,
        codex_bin=args.codex_bin,
        codex_sandbox=args.codex_sandbox,
        claude_bin=args.claude_bin,
        mcp_mode=args.mcp_mode,
        mcp_allow=args.mcp_allow,
        claude_mcp_config=_resolve_for_worktree(args.claude_mcp_config, worktree) if args.claude_mcp_config else None,
        timeout_sec=args.timeout_sec,
        claude_stream_max_bytes=args.claude_stream_max_bytes,
        no_growth_timeout_sec=args.no_growth_timeout_sec,
        claude_permission_mode=args.claude_permission_mode,
    )
    if lane_exit == 0:
        return 0
    print(
        f"launch-lane failed (lane_exit={lane_exit}); inspect {spec.exit_file} and {spec.log_file}",
        file=sys.stderr,
    )
    return 1


def _run_smoke_prompts(args: argparse.Namespace) -> int:
    worktree = resolve_path(args.worktree)
    explicit_template_config = (
        _resolve_for_worktree(args.template_config, worktree) if args.template_config else None
    )
    default_smoke_root = worktree / "tmp" / "collaborations" / "jobs"
    default_smoke_root.mkdir(parents=True, exist_ok=True)
    output_dir = (
        _resolve_for_worktree(args.output_dir, worktree)
        if args.output_dir
        else Path(tempfile.mkdtemp(prefix="prompt-smoke-", dir=default_smoke_root))
    )

    try:
        layered = load_layered_template_catalog_info(worktree, explicit_path=explicit_template_config)
        template_vars = _parse_template_vars(args, worktree)
    except TemplateConfigError as exc:
        print(f"smoke-prompts failed: {exc}", file=sys.stderr)
        return 2
    catalog = layered.catalog
    template_config = layered.overlay_path or layered.base_path

    changed_files_md = "- `src/example.py`\n- `tests/test_example.py`"
    profiles = [args.template_profile] if args.template_profile else sorted(catalog.profiles)
    rendered: list[dict[str, str]] = []
    output_dir.mkdir(parents=True, exist_ok=True)

    for profile in profiles:
        profile_dir = output_dir / profile
        profile_dir.mkdir(parents=True, exist_ok=True)
        codex_report_path = worktree / "tmp" / "reviews" / f"{profile}-codex.md"
        claude_report_path = worktree / "tmp" / "reviews" / f"{profile}-claude.md"
        integrated_report_path = worktree / "tmp" / "reviews" / f"{profile}-integrated.md"
        try:
            codex_prompt, claude_prompt, merge_prompt, selected_review_template, selected_merge_template = (
                render_profile_prompts(
                    catalog,
                    profile_name=profile,
                    worktree=worktree,
                    wave=f"smoke-{profile}",
                    scope="dirty",
                    changed_files_md=changed_files_md,
                    lane_a_report_path=codex_report_path,
                    lane_b_report_path=claude_report_path,
                    integrated_report_path=integrated_report_path,
                    review_template_name=args.review_template_name,
                    merge_template_name=args.merge_template_name,
                    template_variables=template_vars,
                )
            )
        except TemplateConfigError as exc:
            print(f"smoke-prompts failed for profile {profile!r}: {exc}", file=sys.stderr)
            return 2

        codex_path = profile_dir / "prompt-codex.txt"
        claude_path = profile_dir / "prompt-claude.txt"
        merge_path = profile_dir / "prompt-merge.txt"
        codex_path.write_text(codex_prompt, encoding="utf-8")
        claude_path.write_text(claude_prompt, encoding="utf-8")
        merge_path.write_text(merge_prompt, encoding="utf-8")
        rendered.append(
            {
                "profile": profile,
                "review_template_name": selected_review_template,
                "merge_template_name": selected_merge_template,
                "codex_prompt_path": str(codex_path),
                "claude_prompt_path": str(claude_path),
                "merge_prompt_path": str(merge_path),
            }
        )

    payload = {
        "template_config_path": str(template_config),
        "output_dir": str(output_dir),
        "rendered": rendered,
    }
    if args.output == "json":
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"template_config_path={template_config}")
        print(f"output_dir={output_dir}")
        for row in rendered:
            print(
                f"profile={row['profile']} review={row['review_template_name']} merge={row['merge_template_name']}"
            )
            print(f"- codex={row['codex_prompt_path']}")
            print(f"- claude={row['claude_prompt_path']}")
            print(f"- merge={row['merge_prompt_path']}")
    return 0


def _run_list_lenses(args: argparse.Namespace) -> int:
    worktree = resolve_path(args.worktree)
    explicit_template_config = (
        _resolve_for_worktree(args.template_config, worktree) if args.template_config else None
    )
    try:
        layered = load_layered_template_catalog_info(worktree, explicit_path=explicit_template_config)
    except TemplateConfigError as exc:
        print(f"list-lenses failed: {exc}", file=sys.stderr)
        return 2

    catalog = layered.catalog
    payload = {
        "packaged_config_path": str(layered.base_path),
        "overlay_config_path": str(layered.overlay_path) if layered.overlay_path else None,
        "default_lens": catalog.default_lens,
        "lenses": {
            name: {
                "description": lens.description,
                "keywords": list(lens.keywords),
                "review_template": lens.review_template,
                "merge_template": lens.merge_template,
                "source": layered.lens_sources.get(name, "packaged"),
            }
            for name, lens in sorted(catalog.lenses.items())
        },
    }
    if args.output == "json":
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"packaged_config_path={layered.base_path}")
        print(f"overlay_config_path={layered.overlay_path or '(none)'}")
        print(f"default_lens={catalog.default_lens or '(none)'}")
        print("lenses:")
        for name, lens in sorted(catalog.lenses.items()):
            source = layered.lens_sources.get(name, "packaged")
            print(f"- {name} [{source}]: {lens.description}")
            if lens.keywords:
                print(f"  keywords: {', '.join(lens.keywords)}")
            print(f"  review_template: {lens.review_template}")
            if lens.merge_template:
                print(f"  merge_template: {lens.merge_template}")
    return 0


def _run_backlog_digest(args: argparse.Namespace) -> int:
    if bool(args.path) == bool(args.root):
        print("backlog-digest: exactly one of --path or --root is required", file=sys.stderr)
        return 2
    if args.path:
        path = resolve_path(args.path)
    else:
        root = resolve_path(args.root)
        discovered = find_default_backlog(root)
        if discovered is None:
            print(f"backlog-digest: no backlog.md (any case) found at {root}", file=sys.stderr)
            return 2
        path = discovered
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        print(f"backlog-digest: unable to read backlog at {path}: {exc}", file=sys.stderr)
        return 2
    entries = parse_backlog(text)
    # The digest is what callers inject as known_backlog_md; an empty digest
    # would read as "no backlog provided" downstream, so a checked-but-empty
    # backlog yields the explicit placeholder instead.
    digest = digest_markdown(
        entries, include_resolved=args.include_resolved, max_entries=args.max_entries
    ) or EMPTY_BACKLOG_PLACEHOLDER
    if args.output == "json":
        payload = {
            "path": str(path),
            "digest": digest,
            "entries": [
                {
                    "slug": entry.slug,
                    "severity": entry.severity,
                    "summary": entry.summary,
                    "section": entry.section,
                    "resolved": entry.resolved,
                }
                for entry in entries
            ],
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(digest)
    return 0


def _run_backlog_append(args: argparse.Namespace) -> int:
    path = resolve_path(args.path)
    entries_json_path = resolve_path(args.entries_json)
    try:
        entries_text = entries_json_path.read_text(encoding="utf-8")
    except OSError as exc:
        print(
            f"backlog-append: unable to read --entries-json at {entries_json_path}: {exc}",
            file=sys.stderr,
        )
        return 2
    try:
        items = parse_items_json(entries_text)
    except BacklogFormatError as exc:
        print(f"backlog-append: {exc}", file=sys.stderr)
        return 2
    try:
        result = append_entries(path, items, section=args.section)
    except (BacklogFormatError, OSError) as exc:
        print(f"backlog-append: unable to update backlog at {path}: {exc}", file=sys.stderr)
        return 2
    if args.output == "json":
        payload = {
            "path": str(path),
            "appended": result.appended,
            "skipped_duplicates": result.skipped_duplicates,
        }
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        print(f"path={path}")
        print(f"appended={len(result.appended)} skipped_duplicates={len(result.skipped_duplicates)}")
        for slug in result.appended:
            print(f"- appended: {slug}")
        for slug in result.skipped_duplicates:
            print(f"- skipped duplicate: {slug}")
    return 0


def _run_global_merge(args: argparse.Namespace) -> int:
    worktree = resolve_path(args.worktree)
    if len(args.reports) < 2:
        print(
            f"global-merge requires at least 2 --reports paths (got {len(args.reports)})",
            file=sys.stderr,
        )
        return 2
    report_paths = [_resolve_for_worktree(report, worktree) for report in args.reports]
    missing = [str(path) for path in report_paths if not path.is_file()]
    if missing:
        print(
            f"global-merge: report path(s) not found: {', '.join(missing)}",
            file=sys.stderr,
        )
        return 2
    if args.provider == "claude" and (args.mcp_mode != "disable-all" or args.mcp_allow.strip()):
        print(
            "global-merge requires --mcp-mode disable-all and empty --mcp-allow when --provider claude",
            file=sys.stderr,
        )
        return 2
    # Mirror kickoff's allowlist coupling (cli.main): --mcp-allow only takes
    # effect under allowlist mode, so a non-empty value under any other mode is
    # silently ignored -- the exact trap the flag exists to avoid. Reject it.
    if args.mcp_allow.strip() and args.mcp_mode != "allowlist":
        print(
            f"error: --mcp-allow requires --mcp-mode allowlist (got --mcp-mode {args.mcp_mode})",
            file=sys.stderr,
        )
        return 2

    backlog_path = _resolve_for_worktree(args.backlog_path, worktree) if args.backlog_path else None
    if backlog_path is not None and not backlog_path.is_file():
        print(f"global-merge: backlog path not found: {backlog_path}", file=sys.stderr)
        return 2
    output_report_path = _resolve_for_worktree(args.output_report, worktree)
    # The output report path feeds LaneSpec.report_file, which run_lane unlinks
    # during setup. If it collides with an input report, that unlink destroys a
    # completed per-kickoff report before the merge prompt can consume it. Both
    # sides are already resolved (_resolve_for_worktree calls Path.resolve), so
    # equality here catches symlink- and relative-path aliases too.
    colliding = [str(path) for path in report_paths if path == output_report_path]
    if colliding:
        print(
            "global-merge: --output-report must differ from every --reports path "
            f"(collides with: {', '.join(colliding)})",
            file=sys.stderr,
        )
        return 2
    output_root = _resolve_for_worktree(args.output_root, worktree) if args.output_root else None
    template_config = (
        _resolve_for_worktree(args.template_config, worktree) if args.template_config else None
    )
    try:
        template_vars = _parse_template_vars(args, worktree)
    except TemplateConfigError as exc:
        print(f"global-merge failed: {exc}", file=sys.stderr)
        return 2

    try:
        return run_global_merge(
            wave=args.wave,
            worktree=worktree,
            report_paths=report_paths,
            output_report_path=output_report_path,
            provider=args.provider,
            merge_template_name=args.merge_template_name,
            template_config_path=template_config,
            template_variables=template_vars,
            timeout_sec=args.timeout_sec,
            no_growth_timeout_sec=args.no_growth_timeout_sec,
            claude_stream_max_bytes=args.claude_stream_max_bytes,
            codex_bin=args.codex_bin,
            codex_sandbox=args.codex_sandbox,
            claude_bin=args.claude_bin,
            mcp_mode=args.mcp_mode,
            mcp_allow=args.mcp_allow,
            output_root=output_root,
            backlog_path=backlog_path,
            claude_permission_mode=args.claude_permission_mode,
        )
    except TemplateConfigError as exc:
        # Must precede the RuntimeError handler: TemplateConfigError IS a
        # RuntimeError. All TemplateConfigError failures -- parse-time and
        # render-time alike -- exit 2, the CLI-wide code for config/usage
        # errors; only plain RuntimeErrors fall through to the handler below.
        print(f"global-merge failed: {exc}", file=sys.stderr)
        return 2
    except RuntimeError as exc:
        # Backlog read/decode failures surface as RuntimeError before any
        # lane dispatch; treat them as usage/config failures like the
        # pre-dispatch --backlog-path existence check.
        print(f"global-merge failed: {exc}", file=sys.stderr)
        return 2


_CLAUDECODE_WARNING = (
    "WARNING: CLAUDECODE env var is set -- you are running inside a Claude Code session.\n"
    "The review runner launches lane agents with a sanitized environment (CLAUDECODE is\n"
    "stripped). This avoids session nesting issues.\n"
    "The review will proceed normally."
)


def _warn_if_claudecode() -> None:
    """Print an informational warning when running inside a Claude Code session."""
    if os.environ.get("CLAUDECODE"):
        print(_CLAUDECODE_WARNING, file=sys.stderr)


_CLAUDECODE_SANDBOX_HINT = (
    "running inside a Claude Code session (CLAUDECODE set); lane subprocesses "
    "need the sandbox override so claude/codex can run -- launch reviews with "
    "the sandbox disabled per docs/claude-code-host-notes.md"
)

_INIT_CONFIG_COMMENT = [
    "multi-agent-review per-repo configuration.",
    "Keys beginning with '_' are ignored by the loader.",
    "config_version distinguishes this schema from versionless legacy files.",
    "cli_path: null (the default) means the skill auto-discovers the CLI on every "
    "run (installed plugin, then PATH, then ./bin/). Set it only to a "
    "repo-relative override such as ./bin/multi-agent-review; absolute paths are "
    "machine-specific and do not belong in this checked-in file.",
    "worktree_root: directory under which both the engine's isolated review "
    "worktrees and the skill's fix worktrees are created.",
    "review_standard_path: optional path to a repo review-standard document.",
    "default_lens: optional lens name selected when the caller names none.",
    "backlog: optional {kind, path} wiring for durable-backlog integration.",
    "models: optional per-provider {model, effort} overrides; omit it to track "
    "the latest models automatically.",
]

_INIT_EXAMPLE_CRITERIA = """---
# This example applies only to the 'security' lens and the 'review.security'
# template it dispatches. Delete this frontmatter block to make the chunk apply
# to every review lane, or edit the lists to scope it differently.
lenses:
  - security
templates:
  - review.security
---

## Repo-specific review guidance (example)

Rename this file to a plain `.md` name (e.g. `criteria/security.md`) to
activate it. Files ending in `.md.disabled` are ignored by discovery, so this
example never injects content until you opt in.

- The `legacy/` directory is intentionally untyped; do not flag missing type
  hints there.
- Treat raw SQL string interpolation in `scripts/analytics/` as a
  high-severity finding: those queries run against production.
"""


def _run_init(args: argparse.Namespace) -> int:
    """Scaffold ``.multi-agent-review/`` in the target repo without overwriting.

    Creates the config directory, a commented ``config.json``, a ``criteria/``
    directory, and a disabled example criteria chunk. Existing files are left
    untouched; the command reports what it created and what it skipped and
    always exits 0 (idempotent by design).
    """
    worktree = resolve_path(args.worktree)
    config_dir = worktree / CONFIG_DIR_NAME
    criteria_dir = config_dir / "criteria"

    created: list[str] = []
    skipped: list[str] = []

    config_dir.mkdir(parents=True, exist_ok=True)
    criteria_dir.mkdir(parents=True, exist_ok=True)

    config_path = config_dir / "config.json"
    config_payload = {
        "_comment": _INIT_CONFIG_COMMENT,
        "config_version": CONFIG_VERSION,
        "cli_path": None,
        "worktree_root": ".review-worktrees",
        "review_standard_path": None,
        "default_lens": None,
        "backlog": None,
    }
    if config_path.exists():
        skipped.append(str(config_path))
    else:
        config_path.write_text(json.dumps(config_payload, indent=2) + "\n", encoding="utf-8")
        created.append(str(config_path))

    example_path = criteria_dir / "example.md.disabled"
    if example_path.exists():
        skipped.append(str(example_path))
    else:
        example_path.write_text(_INIT_EXAMPLE_CRITERIA, encoding="utf-8")
        created.append(str(example_path))

    for path in created:
        print(f"created {path}")
    for path in skipped:
        print(f"skipped {path} (already exists)")
    if not created:
        print("nothing to do: .multi-agent-review/ already scaffolded")
    return 0


def _doctor_tool_check(name: str, *, fix: str) -> dict:
    """Build a PATH-presence check result for an executable *name*."""
    path = shutil.which(name)
    if path:
        return {"name": name, "status": "ok", "detail": f"found at {path}", "fix": None}
    return {"name": name, "status": "fail", "detail": "not found on PATH", "fix": fix}


# Claude lanes default to auto mode with --permission-prompts none. 2.1.323 is the
# first release where an unavailable auto mode starts the session in Manual mode
# (earlier ones could start in a mode that allows more), after the --tools fix
# (2.1.295) and the -p exit-code fix (2.1.319).
CLAUDE_MIN_VERSION = (2, 1, 323)
_DOCTOR_CLAUDE_VERSION_TIMEOUT_SEC = 10


def _doctor_claude_version_check() -> dict | None:
    """Check that the Claude Code CLI is new enough for auto-mode lanes; None when it is missing."""
    path = shutil.which("claude")
    if not path:
        return None
    name = "claude-version"
    floor = ".".join(str(part) for part in CLAUDE_MIN_VERSION)
    fix = f"update Claude Code to {floor} or later ('claude update'), or run reviews with --claude-permission-mode bypass"
    try:
        proc = subprocess.run(
            [path, "--version"],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=_DOCTOR_CLAUDE_VERSION_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {"name": name, "status": "warn", "detail": f"could not run 'claude --version': {exc}", "fix": fix}
    match = re.search(r"(\d+)\.(\d+)\.(\d+)", proc.stdout or "")
    if not match:
        return {"name": name, "status": "warn", "detail": "could not read a version from 'claude --version'", "fix": fix}
    version = tuple(int(part) for part in match.groups())
    shown = ".".join(match.groups())
    if version < CLAUDE_MIN_VERSION:
        return {
            "name": name,
            "status": "fail",
            "detail": f"Claude Code {shown} is older than {floor}, which auto-mode Claude lanes need",
            "fix": fix,
        }
    return {"name": name, "status": "ok", "detail": f"Claude Code {shown}", "fix": None}


_DOCTOR_CODEX_MCP_TIMEOUT_SEC = 10

# Load failures have no CLI escape hatch: allowlist mode re-raises the same
# failing discovery (runner._build_codex_mcp_overrides), and no override can
# rescue a config codex cannot read. Repair is the only remedy.
_CODEX_MCP_LOAD_FIX = (
    "codex cannot load its MCP config; a kickoff's codex lane will degrade to "
    "claude-only (mcp_failure). Repair your Codex config.toml -- no --mcp-mode "
    "setting can bypass a config codex cannot load (see "
    "docs/claude-code-host-notes.md)."
)

# Override-apply failures DO have an escape hatch: an allowlist naming every
# server `codex mcp list` reports makes kickoff emit zero enabled=false
# overrides, so the strict override-time config validation never runs. Plugin
# servers must be named too: allowlist mode keeps plugins on, so an off-list one
# gets an override, and config.toml has no entry to back it.
_CODEX_MCP_OVERRIDE_FIX = (
    "a default (disable-all) kickoff emits -c mcp_servers.<name>.enabled=false "
    "overrides, which this codex config rejects, so the codex lane will degrade "
    "to claude-only (mcp_failure). Repair the offending server entry, or run "
    "kickoff with --mcp-mode allowlist --mcp-allow <every server codex mcp list "
    "reports, plugin servers included> (plus --merge-mcp-mode allowlist "
    "--merge-mcp-allow <same>) so no overrides are emitted (see "
    "docs/claude-code-host-notes.md)."
)


def _flatten_probe_stderr(stderr: str, *, max_len: int = 240) -> str:
    """Collapse a codex error dump to a single doctor-detail-sized line."""
    flat = " ".join(line.strip() for line in stderr.splitlines() if line.strip())
    if len(flat) > max_len:
        flat = flat[: max_len - 3] + "..."
    return flat


def _doctor_codex_mcp_check() -> dict:
    """Check that Codex can actually use its MCP config, not merely that one exists.

    Doctor green must predict a two-lane kickoff, and there are two distinct
    codex-side failure states that would degrade the codex lane to claude-only
    (mcp_failure). When the codex CLI is on PATH, both are probed live:

    1. Load failure: ``codex mcp list --json`` fails, so lane MCP discovery
       fails. Only repairing the config helps (allowlist mode re-runs the same
       failing discovery).
    2. Override-apply failure: the config loads, but codex rejects the
       overrides a default (disable-all) kickoff emits. The probe takes them
       from ``_build_codex_mcp_overrides``, so it runs what a lane runs: the
       plugin system off, plus ``-c mcp_servers.<name>.enabled=false`` for each
       server still listed. Codex validates config more strictly at
       override-apply time (see docs/claude-code-host-notes.md). The allowlist
       escape hatch works here because a full allowlist emits no overrides.

    Without codex on PATH the check degrades to a static TOML parse; the
    separate ``codex`` tool check already fails the run in that case. All
    config problems warn rather than fail because a kickoff still completes
    (claude-only) and warns carry actionable fix guidance; an unreadable
    config file stays a hard fail deliberately -- it means even the static
    baseline cannot be established.
    """
    config_path = codex_config_path()
    name = "codex-mcp-config"
    if not config_path.is_file():
        return {
            "name": name,
            "status": "fail",
            "detail": f"{config_path} not found",
            "fix": f"create {config_path} with an [mcp_servers.*] entry for Codex MCP",
        }
    try:
        config_path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {
            "name": name,
            "status": "fail",
            "detail": f"{config_path} unreadable ({exc})",
            "fix": f"ensure {config_path} is readable UTF-8",
        }

    if shutil.which("codex") is None:
        # Static fallback: parse the TOML ourselves. This cannot prove codex
        # will accept the config, so results carry an explicit static-check note.
        try:
            with config_path.open("rb") as handle:
                payload = tomllib.load(handle)
        except (OSError, tomllib.TOMLDecodeError) as exc:
            return {
                "name": name,
                "status": "warn",
                "detail": (
                    f"{config_path} is not valid TOML ({exc}) "
                    "(static check; codex CLI not on PATH)"
                ),
                "fix": _CODEX_MCP_LOAD_FIX,
            }
        servers = payload.get("mcp_servers")
        if not isinstance(servers, dict) or not servers:
            return {
                "name": name,
                "status": "warn",
                "detail": (
                    f"{config_path} present but names no MCP server "
                    "(static check; codex CLI not on PATH)"
                ),
                "fix": f"add an [mcp_servers.*] entry to {config_path}",
            }
        listed = ", ".join(sorted(str(key) for key in servers))
        return {
            "name": name,
            "status": "ok",
            "detail": (
                f"MCP config names {len(servers)} server(s): {listed} "
                "(static check; codex CLI not on PATH)"
            ),
            "fix": None,
        }

    try:
        servers_live = _discover_codex_mcp_servers(
            "codex", Path.cwd(), timeout_sec=_DOCTOR_CODEX_MCP_TIMEOUT_SEC
        )
    except (LaneMcpDiscoveryError, OSError) as exc:
        return {
            "name": name,
            "status": "warn",
            "detail": f"codex cannot load its MCP config ({exc})",
            "fix": _CODEX_MCP_LOAD_FIX,
        }
    if not servers_live:
        return {
            "name": name,
            "status": "warn",
            "detail": "codex mcp list reports no MCP servers",
            "fix": f"add an [mcp_servers.*] entry to {config_path}",
        }

    # Override-apply probe: list again under the exact overrides a default
    # (disable-all) kickoff emits. Codex validates config more strictly at
    # override-apply time, so a config that lists fine can still refuse to
    # start under these overrides.
    try:
        overrides = _build_codex_mcp_overrides(
            "codex",
            Path.cwd(),
            "disable-all",
            "",
            timeout_sec=_DOCTOR_CODEX_MCP_TIMEOUT_SEC,
        )
    except (LaneMcpDiscoveryError, OSError) as exc:
        # Overrides kickoff itself could not build -- an unsafe server name, or
        # discovery failing under lane config with no fallback. The lane would
        # fail the same way, so report it rather than skip.
        return {
            "name": name,
            "status": "warn",
            "detail": f"could not build the overrides a default kickoff uses ({exc})",
            "fix": _CODEX_MCP_OVERRIDE_FIX,
        }
    try:
        probe = subprocess.run(
            ["codex", *overrides, "mcp", "list", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=_DOCTOR_CODEX_MCP_TIMEOUT_SEC,
        )
    except (subprocess.TimeoutExpired, OSError) as exc:
        return {
            "name": name,
            "status": "warn",
            "detail": f"codex enabled=false override probe did not complete ({exc})",
            "fix": _CODEX_MCP_OVERRIDE_FIX,
        }
    if probe.returncode != 0:
        reason = _flatten_probe_stderr(probe.stderr) or f"exit={probe.returncode}"
        return {
            "name": name,
            "status": "warn",
            "detail": (
                "codex loads its MCP config but rejects the enabled=false "
                f"override a default kickoff uses to disable servers ({reason})"
            ),
            "fix": _CODEX_MCP_OVERRIDE_FIX,
        }
    return {
        "name": name,
        "status": "ok",
        "detail": f"codex mcp list reports {len(servers_live)} server(s): {', '.join(servers_live)}",
        "fix": None,
    }


def _doctor_git_worktree_check() -> dict:
    """Check that git is present and its ``worktree`` subcommand is available."""
    name = "git-worktree"
    git_path = shutil.which("git")
    if not git_path:
        return {
            "name": name,
            "status": "fail",
            "detail": "git not found on PATH",
            "fix": "install git (>= 2.15 for worktree support)",
        }
    try:
        result = subprocess.run(
            ["git", "worktree", "-h"],
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            check=False,
        )
    except OSError as exc:
        return {
            "name": name,
            "status": "fail",
            "detail": f"could not run git worktree ({exc})",
            "fix": "ensure git is executable",
        }
    if "is not a git command" in result.stdout.lower():
        return {
            "name": name,
            "status": "fail",
            "detail": "this git build lacks the worktree subcommand",
            "fix": "upgrade git to >= 2.15",
        }
    return {"name": name, "status": "ok", "detail": f"git worktree available ({git_path})", "fix": None}


def _doctor_claudecode_check() -> dict:
    """Report the sandbox-override advisory when running inside Claude Code."""
    name = "claudecode-sandbox"
    if os.environ.get("CLAUDECODE"):
        return {"name": name, "status": "warn", "detail": _CLAUDECODE_SANDBOX_HINT, "fix": None}
    return {"name": name, "status": "ok", "detail": "not running inside a Claude Code session", "fix": None}


def _doctor_lane_models_check() -> dict:
    """Report the model and effort each provider's lanes would launch with here."""
    name = "lane-models"
    try:
        choices = {provider: select_lane_model(provider, worktree=Path.cwd()) for provider in ("claude", "codex")}
    except LaneModelError as exc:
        return {
            "name": name,
            "status": "fail",
            "detail": str(exc),
            "fix": f"correct {CONFIG_DIR_NAME}/config.json",
        }
    detail = "; ".join(f"{provider}: {describe_lane_model(choice)}" for provider, choice in choices.items())
    has_fallback = any(choice.note for choice in choices.values())
    return {"name": name, "status": "warn" if has_fallback else "ok", "detail": detail, "fix": None}


def _doctor_checks() -> list[dict]:
    """Run every preflight check and return their structured results."""
    return [
        _doctor_tool_check(
            "claude",
            fix="install the Claude Code CLI and ensure 'claude' is on PATH",
        ),
        *([check] if (check := _doctor_claude_version_check()) else []),
        _doctor_tool_check(
            "codex",
            fix="install the Codex CLI and ensure 'codex' is on PATH",
        ),
        _doctor_codex_mcp_check(),
        _doctor_lane_models_check(),
        _doctor_tool_check(
            "uv",
            fix="install uv (https://docs.astral.sh/uv/) and ensure 'uv' is on PATH",
        ),
        _doctor_git_worktree_check(),
        _doctor_claudecode_check(),
    ]


def _run_doctor(args: argparse.Namespace) -> int:
    """Preflight the prerequisites no marketplace can install.

    Emits one line per check (text mode) or a machine-readable result list
    (``--output json``) the skill consumes. Each check is ``ok``, ``warn``, or
    ``fail``; only ``fail`` results affect the exit code (1 when any check
    fails, 0 otherwise), so an informational warning such as the Claude Code
    sandbox advisory does not mark the environment unhealthy.
    """
    checks = _doctor_checks()
    ok = not any(check["status"] == "fail" for check in checks)
    if args.output == "json":
        print(json.dumps({"ok": ok, "checks": checks}, indent=2))
    else:
        labels = {"ok": "ok", "warn": "WARN", "fail": "FAIL"}
        for check in checks:
            line = f"[{labels[check['status']]}] {check['name']}: {check['detail']}"
            # Warnings carry actionable guidance too (e.g. the MCP allowlist
            # escape hatch), so print fixes for both warn and fail.
            if check["status"] in ("warn", "fail") and check["fix"]:
                line += f" -> {check['fix']}"
            print(line)
    return 0 if ok else 1


def _resolve_changed_files(
    args: argparse.Namespace, worktree: Path
) -> tuple[Path | None, list[str] | None]:
    """Resolve ``--changed-files`` / ``--changed-files-path`` into a file path or inline list.

    Returns ``(changed_files_path, changed_files_inline)`` — exactly one will be
    non-None when the user provides input, or both None otherwise.
    """
    if args.changed_files_path and args.changed_files:
        print(
            "error: --changed-files and --changed-files-path are mutually exclusive",
            file=sys.stderr,
        )
        raise SystemExit(2)

    if args.changed_files_path:
        return _resolve_for_worktree(args.changed_files_path, worktree), None

    if args.changed_files:
        return None, [f.strip() for f in args.changed_files.split(",") if f.strip()]

    return None, None


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)

    _warn_if_claudecode()

    if args.command == "kickoff":
        worktree = resolve_path(args.worktree)
        output_root = _resolve_for_worktree(args.output_root, worktree) if args.output_root else None
        materialize_files_path = (
            _resolve_for_worktree(args.materialize_files_path, worktree)
            if args.materialize_files_path else None
        )
        # The durable backlog lives in the origin repo, so --backlog-path is
        # resolved against --worktree (the origin) here, before any
        # review-worktree handoff can change what "relative" means.
        backlog_path = _resolve_for_worktree(args.backlog_path, worktree) if args.backlog_path else None
        if backlog_path is not None and not backlog_path.is_file():
            print(f"kickoff: backlog path not found: {backlog_path}", file=sys.stderr)
            return 2
        changed_files_path, changed_files_inline = _resolve_changed_files(args, worktree)
        template_config = _resolve_for_worktree(args.template_config, worktree) if args.template_config else None
        try:
            template_vars = _parse_template_vars(args, worktree)
        except TemplateConfigError as exc:
            print(f"kickoff failed: {exc}", file=sys.stderr)
            return 2
        # Reject --*-allow values that silently do nothing because the paired
        # --*-mode is not "allowlist". Argparse has no native way to express
        # this coupling, so a one-flag mistake would otherwise land users in
        # the exact failure mode the flags exist to avoid.
        if args.mcp_allow and args.mcp_mode != "allowlist":
            print(
                f"error: --mcp-allow requires --mcp-mode allowlist (got --mcp-mode {args.mcp_mode})",
                file=sys.stderr,
            )
            return 2
        if args.merge_mcp_allow and args.merge_mcp_mode != "allowlist":
            print(
                "error: --merge-mcp-allow requires --merge-mcp-mode allowlist "
                f"(got --merge-mcp-mode {args.merge_mcp_mode})",
                file=sys.stderr,
            )
            return 2
        # --materialize-files-path only affects the review-worktree handoff; it
        # is meaningless (and would silently do nothing) without a review
        # worktree, so reject the combination rather than ignore the flag.
        if materialize_files_path is not None and args.review_worktree is None:
            print(
                "error: --materialize-files-path requires --review-worktree "
                "(it only affects the review-worktree handoff)",
                file=sys.stderr,
            )
            return 2
        # Validate --lens against the layered lens catalog so a typo fails
        # fast instead of silently producing a plain review with none of the
        # intended lens-scoped criteria. A catalog that fails to load is
        # deliberately NOT rejected here: run_kickoff owns that failure mode
        # (structured blocker=template_config_invalid), so the load error is
        # swallowed and the lens flows through untouched. Note: this validates
        # against the origin worktree's catalog (uncommitted overlay edits
        # included); a --review-worktree run re-validates inside run_kickoff
        # against the detached-at-HEAD copy, which can diverge when overlay
        # edits are uncommitted.
        if args.lens is not None:
            try:
                layered = load_layered_template_catalog_info(
                    worktree, explicit_path=template_config
                )
            except TemplateConfigError:
                layered = None
            if layered is not None and args.lens not in layered.catalog.lenses:
                available = ", ".join(sorted(layered.catalog.lenses))
                print(
                    f"error: unknown lens {args.lens!r}; available lenses: "
                    f"{available or '(none)'} (run 'multi-agent-review list-lenses')",
                    file=sys.stderr,
                )
                return 2
        mutation_guard_ignores = (
            [p.strip() for p in args.mutation_guard_ignore.split(",") if p.strip()]
            if args.mutation_guard_ignore else None
        )
        config = KickoffConfig(
            wave=args.wave,
            worktree=worktree,
            scope=args.scope,
            changed_files_path=changed_files_path,
            changed_files_inline=changed_files_inline,
            max_attempts=args.max_attempts,
            mcp_mode=args.mcp_mode,
            mcp_allow=args.mcp_allow,
            merge_mcp_mode=args.merge_mcp_mode,
            merge_mcp_allow=args.merge_mcp_allow,
            lane_timeout_sec=args.lane_timeout_sec,
            no_growth_timeout_sec=args.no_growth_timeout_sec,
            claude_stream_max_bytes=args.claude_stream_max_bytes,
            skip_preflight=args.skip_preflight,
            codex_bin=args.codex_bin,
            codex_sandbox=args.codex_sandbox,
            claude_bin=args.claude_bin,
            claude_permission_mode=args.claude_permission_mode,
            merge_max_attempts=args.merge_max_attempts,
            template_config_path=template_config,
            template_profile=args.template_profile,
            review_template_name=args.review_template_name,
            merge_template_name=args.merge_template_name,
            template_variables=template_vars,
            output_root=output_root,
            review_worktree=args.review_worktree,
            materialize_files_path=materialize_files_path,
            mutation_guard_ignores=mutation_guard_ignores,
            backlog_path=backlog_path,
            lens=args.lens,
        )
        try:
            return run_kickoff(config)
        except ReviewConfigError as exc:
            # A missing/stale/future config_version (or otherwise unloadable
            # per-repo config) is a usage/config error, so it joins the exit-2
            # class with a clean message rather than an exit-1 traceback.
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except ChangedFilesInputError as exc:
            # An unsafe --changed-files-path / --materialize-files-path entry
            # (absolute path or ".." traversal) is a usage/config error, so it
            # joins the exit-2 class rather than the exit-1 run-failure class.
            print(f"error: {exc}", file=sys.stderr)
            return 2
        except RuntimeError as exc:
            print(f"kickoff failed: {exc}", file=sys.stderr)
            return 1

    if args.command == "list-templates":
        worktree = resolve_path(args.worktree)
        explicit_template_config = (
            _resolve_for_worktree(args.template_config, worktree) if args.template_config else None
        )
        try:
            layered = load_layered_template_catalog_info(worktree, explicit_path=explicit_template_config)
        except TemplateConfigError as exc:
            print(f"list-templates failed: {exc}", file=sys.stderr)
            return 2
        catalog = layered.catalog
        template_config = layered.overlay_path or layered.base_path
        payload = {
            "template_config_path": str(template_config),
            "templates": sorted(catalog.templates),
            "profiles": {
                name: {
                    "review": profile.review,
                    "merge": profile.merge,
                    **({"fix": profile.fix} if profile.fix else {}),
                    **({"integrate": profile.integrate} if profile.integrate else {}),
                    **({"wave_seed": profile.wave_seed} if profile.wave_seed else {}),
                }
                for name, profile in sorted(catalog.profiles.items())
            },
        }
        if args.output == "json":
            print(json.dumps(payload, indent=2, sort_keys=True))
        else:
            print(f"template_config_path={template_config}")
            print("templates:")
            for name in payload["templates"]:
                print(f"- {name}")
            print("profiles:")
            for profile_name, profile in payload["profiles"].items():
                parts = [f"review={profile['review']}", f"merge={profile['merge']}"]
                if "fix" in profile:
                    parts.append(f"fix={profile['fix']}")
                if "integrate" in profile:
                    parts.append(f"integrate={profile['integrate']}")
                if "wave_seed" in profile:
                    parts.append(f"wave_seed={profile['wave_seed']}")
                print(f"- {profile_name}: {' '.join(parts)}")
        return 0

    if args.command == "list-lenses":
        return _run_list_lenses(args)

    if args.command == "init":
        return _run_init(args)

    if args.command == "doctor":
        return _run_doctor(args)

    if args.command == "backlog-digest":
        return _run_backlog_digest(args)

    if args.command == "backlog-append":
        return _run_backlog_append(args)

    if args.command == "global-merge":
        return _run_global_merge(args)

    if args.command == "smoke-prompts":
        return _run_smoke_prompts(args)

    if args.command == "status":
        worktree = resolve_path(args.worktree)
        output_root = _resolve_for_worktree(args.output_root, worktree) if args.output_root else None
        return run_status(wave=args.wave, worktree=worktree, output_root=output_root)

    if args.command == "debug":
        worktree = resolve_path(args.worktree)
        output_root = _resolve_for_worktree(args.output_root, worktree) if args.output_root else None
        return run_debug(wave=args.wave, worktree=worktree, lane=args.lane, output_root=output_root)

    if args.command == "cleanup-review-worktrees":
        worktree = resolve_path(args.worktree)
        return run_cleanup_review_worktrees(worktree=worktree, remove=args.remove)

    return _run_launch_lane(args)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
