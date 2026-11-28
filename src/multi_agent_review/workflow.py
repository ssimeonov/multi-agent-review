"""High-level dual-lane review orchestration workflow."""

from __future__ import annotations

import fcntl
import json
import logging
import os
import posixpath
import re
import shutil
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from contextlib import contextmanager
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Iterable, Iterator

from .artifacts import read_exit_code
from .backlog import EMPTY_BACKLOG_PLACEHOLDER, digest_markdown, parse_backlog
from .classification import classify_failure_reason, mutation_guard_state, status_for_reason
from .config import ReviewConfigError, _default_legacy_warning, find_review_config, load_review_config
from .lane_models import LaneModel, format_models_section, read_lane_model
from .runner import DEFAULT_CLAUDE_PERMISSION_MODE, LaneSpec, run_lane
from .templates import (
    DEFAULT_TEMPLATE_PROFILE,
    TemplateCatalog,
    TemplateConfigError,
    assemble_criteria,
    discover_criteria_chunks,
    load_layered_template_catalog,
    render_profile_prompts,
    render_template_with_defaults,
    resolve_default_template_config_path,
)

log = logging.getLogger(__name__)


CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")
BIDI_CONTROL_RE = re.compile(r"[\u202a-\u202e\u2066-\u2069]")
SURROGATE_RE = re.compile(r"[\ud800-\udfff]")


def resolve_path(path: str) -> Path:
    p = Path(path).expanduser()
    if p.is_absolute():
        return p.resolve()
    return (Path.cwd() / p).resolve()


def _run_git_lines(worktree: Path, args: list[str]) -> list[str]:
    cmd_args = list(args)
    if "--" in cmd_args:
        cmd_args.insert(cmd_args.index("--"), "-z")
    else:
        cmd_args.append("-z")
    proc = subprocess.run(
        ["git", "-C", str(worktree), *cmd_args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=False,
        check=False,
    )
    if proc.returncode != 0:
        stderr = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git {' '.join(args)} failed: {stderr}")
    decoded = proc.stdout.decode("utf-8", errors="surrogateescape")
    return [line for line in decoded.split("\0") if line]


def discover_changed_files(worktree: Path, scope: str) -> list[str]:
    if scope == "staged":
        return sorted(_run_git_lines(worktree, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"]))
    if scope == "dirty":
        entries = set()
        entries.update(_run_git_lines(worktree, ["diff", "--cached", "--name-only", "--diff-filter=ACMR"]))
        entries.update(_run_git_lines(worktree, ["diff", "--name-only", "--diff-filter=ACMR"]))
        entries.update(_run_git_lines(worktree, ["ls-files", "--others", "--exclude-standard"]))
        return sorted(entries)
    if scope == "all":
        entries = set()
        entries.update(_run_git_lines(worktree, ["ls-files"]))
        entries.update(_run_git_lines(worktree, ["ls-files", "--others", "--exclude-standard"]))
        return sorted(entries)
    raise RuntimeError(f"Unsupported scope: {scope}")


def _changed_files_markdown(files: Iterable[str]) -> str:
    return "\n".join(f"- {_markdown_code_span(_sanitize_markdown_code_content(f))}" for f in files)


def _sanitize_markdown_code_content(value: str) -> str:
    normalized = value.replace("\n", " ").replace("\r", " ")
    normalized = CONTROL_CHAR_RE.sub("", normalized)
    normalized = BIDI_CONTROL_RE.sub("", normalized)
    normalized = SURROGATE_RE.sub("?", normalized)
    return normalized


def _markdown_code_span(value: str) -> str:
    max_backtick_run = max((len(run) for run in re.findall(r"`+", value)), default=0)
    fence = "`" * (max_backtick_run + 1)
    if value.startswith("`") or value.endswith("`"):
        return f"{fence} {value} {fence}"
    return f"{fence}{value}{fence}"


def _lane_succeeded(report_file: Path, exit_file: Path) -> bool:
    return report_file.exists() and report_file.stat().st_size > 0 and read_exit_code(exit_file) == "0"


def _normalize_single_lane_report(report: Path, sole_lane: str, *, backlog_provided: bool = False) -> None:
    """Post-process a single-lane report so its headings match the merge template.

    When only one review lane succeeds, the lane report is copied directly as
    the integrated report.  This function rewrites headings so downstream
    consumers see the same structure they would get from a real merge.

    A degraded single-lane report is only STRUCTURALLY canonical: it carries the
    same level-2 headings a real merge would emit (including the
    ``## Out-of-Scope Findings (Backlog)`` heading downstream backlog extraction
    and fix workflows key on), but it did NOT run the merge/classification pass.
    So it has no cross-lane deduplication and no per-finding ``Scope:``
    annotations, and its backlog is empty by construction rather than by
    verification.  A ``## Single-Lane Degradation Notice`` section is appended to
    make that limitation explicit to every consumer instead of letting them treat
    the report as fully classified.
    """
    text = report.read_text(encoding="utf-8")

    # Rename ``## Findings`` -> ``## Integrated Findings`` (first occurrence
    # only, and only when the heading is not already ``## Integrated Findings``).
    text = re.sub(r"^## Findings$", "## Integrated Findings", text, count=1, flags=re.MULTILINE)

    # Append merge-specific sections that are absent in the review template.
    # ``## Out-of-Scope Findings (Backlog)`` uses the exact ``None`` sentinel the
    # canonical contract requires when empty; because no classification pass ran,
    # the accompanying degradation notice records that ``None`` here means
    # "not classified", not "verified to have no out-of-scope findings".
    stub_sections: list[tuple[str, str]] = [
        (
            "## Explicit Disagreements",
            "Single-lane review - no cross-lane comparison available.",
        ),
        (
            "## Cross-lane confidence notes",
            f"Single-lane review ({sole_lane} only) - confidence notes not applicable.",
        ),
        (
            "## Recommended fix order",
            "See Integrated Findings above.",
        ),
        (
            "## Out-of-Scope Findings (Backlog)",
            "None",
        ),
        (
            "## Known Backlog Issues",
            # No classification pass ran, so "None" (checked, nothing matched)
            # would be untruthful. Both variants are "Not checked" sentinels;
            # the backlog-provided variant records that a digest existed but
            # single-lane degradation skipped the matching pass.
            (
                "Not checked (single-lane degradation; backlog matching did not run)"
                if backlog_provided
                else "Not checked (no backlog provided)"
            ),
        ),
        (
            "## Single-Lane Degradation Notice",
            (
                f"This integrated report was produced from a single review lane "
                f"({sole_lane} only); the merge/classification pass did not run. "
                "It therefore carries no cross-lane deduplication and no per-finding "
                "scope classification (findings have no `Scope:` annotations). The "
                "Out-of-Scope Findings (Backlog) section above is empty by "
                "construction, not by verification, and the Known Backlog Issues "
                "section carries a Not checked sentinel because no backlog matching "
                "ran. Downstream global merge, backlog extraction, and fix workflows "
                "must treat this report as structurally canonical but unclassified."
            ),
        ),
    ]
    for heading, body in stub_sections:
        if heading not in text:
            text = text.rstrip("\n") + f"\n\n{heading}\n{body}\n"

    report.write_text(text, encoding="utf-8")


def _append_attempt(attempts_tsv: Path, lane: str, attempt: int, reason: str, report_file: Path, exit_file: Path, log_file: Path) -> None:
    if reason == "success":
        status = "success"
    elif reason == "skipped":
        status = "skipped"
    else:
        status = "failed"
    exit_code = read_exit_code(exit_file)
    provider_exit_file = exit_file.with_suffix(".provider_exit")
    provider_exit = read_exit_code(provider_exit_file) if provider_exit_file.exists() else exit_code
    with attempts_tsv.open("a", encoding="utf-8") as handle:
        handle.write(
            f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())}\t{lane}\t{attempt}\t{status}\t"
            f"{exit_code}\t{reason}\t{report_file}\t{log_file}\t{provider_exit}\n"
        )


def _summarize_lane(lane: str, report_file: Path, exit_file: Path, log_file: Path) -> str:
    exit_code = read_exit_code(exit_file)
    report_state = "ready" if report_file.exists() and report_file.stat().st_size > 0 else "missing_or_empty"
    return f"lane={lane} exit={exit_code} report={report_state} log={log_file}"


def _write_json(path: Path, payload: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8")


def _job_lane_model(job_dir: Path | None, lane: str) -> LaneModel | None:
    """Return what *lane* ran on, from its artifacts in *job_dir*."""
    if job_dir is None:
        return None
    return read_lane_model(job_dir / f"{lane}.log", job_dir / f"{lane}.stream.jsonl")


def _append_review_models_section(report: Path, job_dir: Path, lanes: list[str]) -> None:
    """Record at the end of *report* which models produced it.

    The workflow writes this rather than the merge prompt asking for it, so the
    record comes from lane artifacts and not from an agent's account of itself.
    A review that succeeded stays successful if this cannot be written.
    """
    models = {lane: lane_model for lane in lanes if (lane_model := _job_lane_model(job_dir, lane))}
    if not models:
        return
    try:
        with report.open("a", encoding="utf-8") as handle:
            handle.write("\n" + format_models_section(models))
    except OSError as exc:
        print(f"[kickoff] could not record review models in {report}: {exc}", file=sys.stderr)


def _agent_entry(
    agent_id: str,
    *,
    status: str,
    report: Path | None,
    reason: str | None = None,
    lane_model: LaneModel | None = None,
) -> dict:
    report_str = None
    if report:
        try:
            if report.stat().st_size > 0:
                report_str = str(report)
        except OSError:
            pass
    entry = {
        "id": agent_id,
        "status": status,
        "report": report_str,
        "reason": reason,
    }
    if lane_model is not None:
        entry["model"] = lane_model.model
        entry["effort"] = lane_model.effort
        entry["model_source"] = lane_model.source
        if lane_model.note:
            entry["model_note"] = lane_model.note
    return entry


def _build_result_dict(
    *,
    status: str,
    wave: str,
    worktree: Path,
    scope: str,
    branch: str | None = None,
    degraded: bool = False,
    blocker: str | None = None,
    message: str | None = None,
    codex_report: Path | None = None,
    claude_report: Path | None = None,
    integrated_report: Path | None = None,
    codex_ok: bool = False,
    claude_ok: bool = False,
    merge_ok: bool = False,
    skip_codex: bool = False,
    codex_reason: str | None = None,
    claude_reason: str | None = None,
    merge_reason: str | None = None,
    job_dir: Path | None = None,
    attempts_tsv: Path | None = None,
    decision_log: Path | None = None,
) -> dict:
    """Build a structured result dict mapping internal lane names to agent terminology."""

    def _agent_status(ok: bool, skipped: bool, reason: str | None) -> str:
        if skipped:
            return "skipped"
        return "success" if ok else "failed"

    agents = {}
    if codex_report is not None:
        agents["codex"] = _agent_entry(
            "codex",
            status=_agent_status(codex_ok, skip_codex, codex_reason),
            report=codex_report,
            reason=codex_reason if not codex_ok and not skip_codex else None,
            lane_model=_job_lane_model(job_dir, "codex"),
        )
    if claude_report is not None:
        agents["claude"] = _agent_entry(
            "claude",
            status=_agent_status(claude_ok, False, claude_reason),
            report=claude_report,
            reason=claude_reason if not claude_ok else None,
            lane_model=_job_lane_model(job_dir, "claude"),
        )

    # merge_ok has exactly one meaning: "the merge lane actually ran to a
    # successful conclusion". Everything else is false. When merge_ok is False
    # the status splits on whether the merge lane had a chance to run at all:
    #   - not enough lanes succeeded (skip_codex or only one review lane OK)
    #     => "skipped" (degraded single-lane path synthesizes an integrated
    #     report by copying the successful lane's output; merge never launches)
    #   - both review lanes succeeded but the merge lane failed
    #     => "failed"
    merge_status = "success" if merge_ok else ("skipped" if skip_codex or not (codex_ok and claude_ok) else "failed")
    merge_entry = _agent_entry(
        "merge",
        status=merge_status,
        report=integrated_report,
        reason=merge_reason if not merge_ok and merge_status != "skipped" else None,
        lane_model=_job_lane_model(job_dir, "merge"),
    )

    result: dict = {
        "status": status,
        "wave": wave,
        "branch": branch,
        "worktree": str(worktree),
        "scope": scope,
        "degraded": degraded,
        "blocker": blocker,
        "message": message,
        "agents": agents,
        "merge": merge_entry,
        "integrated_report": str(integrated_report) if integrated_report and integrated_report.exists() else None,
        "job_dir": str(job_dir) if job_dir else None,
        "attempts_tsv": str(attempts_tsv) if attempts_tsv else None,
        "decision_log": str(decision_log) if decision_log else None,
    }
    return result


def _emit_result(result: dict, job_dir: Path) -> None:
    """Write result.json to job_dir and print as [kickoff] result_json=..."""
    result_path = job_dir / "result.json"
    _write_json(result_path, result)
    print(f"[kickoff] result_json={json.dumps(result, sort_keys=True)}")


def _read_log_tail(path: Path, max_lines: int = 5, max_bytes: int = 65_536) -> list[str]:
    try:
        with path.open("rb") as handle:
            handle.seek(0, 2)
            size = handle.tell()
            read_size = min(size, max_bytes)
            handle.seek(size - read_size)
            raw = handle.read(read_size)
    except OSError:
        return []
    # Avoid leading replacement characters when seeking lands in a UTF-8 continuation byte.
    if read_size < size:
        while raw and (raw[0] & 0b1100_0000) == 0b1000_0000:
            raw = raw[1:]
    text = raw.decode("utf-8", errors="replace")
    return text.splitlines()[-max_lines:]


def _snapshot_attempt_artifacts(
    *,
    lane: str,
    attempt: int,
    job_dir: Path,
    report_file: Path,
    log_file: Path,
    exit_file: Path,
    stream_file: Path | None = None,
) -> None:
    if attempt <= 1:
        return
    snapshot_dir = job_dir / "attempt-artifacts"
    snapshot_dir.mkdir(parents=True, exist_ok=True)
    prev_attempt = attempt - 1
    mappings = [
        (report_file, snapshot_dir / f"{lane}.attempt{prev_attempt}.report.md"),
        (log_file, snapshot_dir / f"{lane}.attempt{prev_attempt}.log"),
        (exit_file, snapshot_dir / f"{lane}.attempt{prev_attempt}.exit"),
    ]
    provider_exit_file = exit_file.with_suffix(".provider_exit")
    mappings.append((provider_exit_file, snapshot_dir / f"{lane}.attempt{prev_attempt}.provider_exit"))
    if stream_file is not None:
        mappings.append((stream_file, snapshot_dir / f"{lane}.attempt{prev_attempt}.stream.jsonl"))
    for source, target in mappings:
        if source.exists():
            shutil.copy2(source, target)


def _is_subpath(path: Path, parent: Path) -> bool:
    try:
        path.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _clear_wave_artifacts(
    *,
    job_dir: Path,
    reviews_dir: Path,
    wave: str,
    preserve_paths: Iterable[Path] = (),
    clear_reports: bool = True,
) -> None:
    if clear_reports:
        codex_report = reviews_dir / f"{wave}-codex.md"
        claude_report = reviews_dir / f"{wave}-claude.md"
        integrated_report = reviews_dir / f"{wave}-integrated.md"
        for report in (codex_report, claude_report, integrated_report):
            report.unlink(missing_ok=True)

    preserved: list[Path] = []
    for path in preserve_paths:
        try:
            preserved.append(path.resolve())
        except OSError:
            continue

    def should_keep(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        for keep in preserved:
            if resolved == keep:
                return True
            try:
                keep.relative_to(resolved)
                return True
            except ValueError:
                continue
        return False

    def is_explicit_keep(path: Path) -> bool:
        try:
            resolved = path.resolve()
        except OSError:
            return False
        return any(resolved == keep for keep in preserved)

    def clear_path(path: Path) -> None:
        keep_path = should_keep(path)
        if path.is_dir():
            if keep_path:
                try:
                    children = list(path.iterdir())
                except OSError:
                    return
                for child in children:
                    clear_path(child)
                if not is_explicit_keep(path):
                    try:
                        path.rmdir()
                    except OSError:
                        pass
                return
            shutil.rmtree(path, ignore_errors=True)
            return
        if not keep_path:
            path.unlink(missing_ok=True)

    for child in job_dir.iterdir():
        clear_path(child)


class ChangedFilesInputError(ValueError):
    """A changed-files / materialize-files entry names a path outside the worktree.

    Raised when an input entry is an absolute path or climbs out of the
    worktree with parent-directory (``..``) traversal. Propagation writes these
    entries into the review worktree, so such a path would let a trusted-but-
    mistaken orchestrator input read or write files outside it. The CLI maps
    this to the exit-2 usage/config error class.
    """


def _sanitize_changed_file_entry(entry: str, *, source: str) -> str:
    """Normalize one input entry to a safe worktree-relative path.

    Absolute paths and parent-directory (``..``) traversal are rejected so an
    entry can only ever name a file inside the worktree. The returned path is
    normalized (redundant separators and ``.`` segments collapsed) and stays
    relative to the worktree root. *source* names the originating flag so the
    rejection message points at the offending input.
    """
    if entry.startswith("/") or posixpath.isabs(entry):
        raise ChangedFilesInputError(
            f"{source} entry must be a worktree-relative path, got absolute path: {entry!r}"
        )
    normalized = posixpath.normpath(entry)
    if normalized == ".." or normalized.startswith("../"):
        raise ChangedFilesInputError(
            f"{source} entry escapes the worktree via parent traversal: {entry!r}"
        )
    return normalized


def _load_changed_files_input(path: Path, *, source: str = "changed-files input") -> list[str]:
    """Read and sanitize a changed-files / materialize-files list.

    Accepts either a JSON array or a newline-delimited file; blank and
    whitespace-only entries are dropped. Every surviving entry is normalized to
    a worktree-relative path -- absolute paths and ``..`` traversal raise
    :class:`ChangedFilesInputError` (see :func:`_sanitize_changed_file_entry`),
    so an untrusted list can never point propagation outside the review
    worktree. *source* labels the originating flag in any rejection message.
    """
    text = path.read_text(encoding="utf-8", errors="surrogateescape")
    stripped = text.lstrip()
    if stripped.startswith("["):
        try:
            payload = json.loads(text)
        except json.JSONDecodeError:
            payload = None
        if isinstance(payload, list):
            raw = [entry for entry in payload if isinstance(entry, str) and entry and not entry.isspace()]
            return [_sanitize_changed_file_entry(entry, source=source) for entry in raw]
    raw = [line for line in text.splitlines() if line and not line.isspace()]
    return [_sanitize_changed_file_entry(entry, source=source) for entry in raw]


def _write_changed_files_resolved(path: Path, changed_files: list[str]) -> None:
    path.write_text(json.dumps(changed_files, ensure_ascii=True) + "\n", encoding="utf-8", errors="surrogateescape")


@dataclass
class KickoffConfig:
    wave: str
    worktree: Path
    scope: str
    changed_files_path: Path | None
    max_attempts: int
    mcp_mode: str
    mcp_allow: str
    lane_timeout_sec: int
    claude_stream_max_bytes: int
    skip_preflight: bool
    codex_bin: str
    codex_sandbox: str
    claude_bin: str
    merge_max_attempts: int = 2
    claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE
    no_growth_timeout_sec: int | None = None
    template_config_path: Path | None = None
    template_profile: str = DEFAULT_TEMPLATE_PROFILE
    review_template_name: str | None = None
    merge_template_name: str | None = None
    template_variables: dict[str, str] | None = None
    template_catalog: TemplateCatalog | None = None
    changed_files_inline: list[str] | None = None
    output_root: Path | None = None
    review_worktree: str | None = None
    materialize_files_path: Path | None = None
    mutation_guard_ignores: list[str] | None = None
    merge_mcp_mode: str = "disable-all"
    merge_mcp_allow: str = ""
    backlog_path: Path | None = None
    lens: str | None = None


_DEFAULT_WORKTREE_DIR = ".review-worktrees"


def _resolve_worktree_root(origin: Path, *, warn_legacy: bool = True) -> Path:
    """Return the directory under which review worktrees should be created.

    Reads the per-repo wiring config for *origin* (the new
    ``.multi-agent-review/config.json`` location, falling back to the legacy
    ``config/review-config.json`` with a deprecation warning) and honors its
    ``worktree_root`` key. ``worktree_root`` is documented as a repo-relative
    path; it is honored only when it is a non-empty relative string that
    resolves to a directory contained within *origin*. Any other type, an
    absolute path, or a value that traverses outside the repo is rejected with
    a warning and the default ``<origin>/.review-worktrees`` is returned. The
    same default is returned when no config exists, it is malformed, or the key
    is unset.

    ``warn_legacy`` controls whether the legacy-location deprecation notice is
    emitted for this read. A single kickoff resolves the root several times
    (stale cleanup, enumeration, creation); the caller emits the notice once up
    front and threads ``warn_legacy=False`` into the per-kickoff resolves so the
    same warning is not repeated up to four times.

    Failure classes are split. A :class:`ReviewConfigError` from the CURRENT
    ``.multi-agent-review/config.json`` location -- a missing, stale, or future
    ``config_version``, or a file that is not parseable JSON / not a JSON object
    -- is a hard schema error and PROPAGATES: kickoff already fails fast on it up
    front, and cleanup/enumeration must fail with the same migration message
    (exit 2) rather than silently degrading to the default root and, for
    example, reporting "no stale auto review worktrees found" against the wrong
    location. Only the recoverable cases keep the warn-plus-default degradation:
    an absent config, a legacy (versionless, on-its-way-out) config that will
    not parse, and malformed ``worktree_root`` values handled below.
    """
    try:
        loaded = load_review_config(origin, on_legacy=_default_legacy_warning if warn_legacy else None)
    except ReviewConfigError as exc:
        found = find_review_config(origin)
        if found is not None and not found[1]:
            # Current-location schema/config_version error -- propagate so the
            # caller fails loudly with the migration message instead of quietly
            # operating on the default root.
            raise
        # Legacy-location parse failure (or a config that vanished between the
        # load and this re-check): degrade with a warning as before.
        log.warning("malformed review config -- falling back to default: %s", exc)
        loaded = None
    default = (origin / _DEFAULT_WORKTREE_DIR).resolve()
    if loaded is None:
        return default
    raw = loaded.data.get("worktree_root")
    if raw is None:
        return default
    if not isinstance(raw, str) or not raw.strip():
        log.warning(
            "ignoring worktree_root %r (must be a non-empty relative path) -- "
            "falling back to default %s",
            raw,
            default,
        )
        return default
    candidate = Path(raw)
    if candidate.is_absolute():
        log.warning(
            "ignoring absolute worktree_root %r (must be repo-relative) -- "
            "falling back to default %s",
            raw,
            default,
        )
        return default
    resolved = (origin / candidate).resolve()
    origin_resolved = origin.resolve()
    if resolved == origin_resolved or not resolved.is_relative_to(origin_resolved):
        log.warning(
            "ignoring worktree_root %r that escapes the repo (%s) -- falling "
            "back to default %s",
            raw,
            resolved,
            default,
        )
        return default
    log.debug("worktree root from config: %s", resolved)
    return resolved


def _create_review_worktree(origin_worktree: Path, wave: str, *, wt_root: Path | None = None) -> Path:
    """Create a temporary git worktree for isolated review.

    The worktree is placed under ``.review-worktrees/review-<wave>`` relative
    to the origin worktree (or a path configured via
    ``.multi-agent-review/config.json``).
    The worktree is created in detached HEAD mode so it does not interfere with
    any active branch.

    ``wt_root``, when provided, is the already-resolved review-worktree root;
    passing it avoids re-reading the config (and re-emitting its deprecation
    warning) within a single kickoff.

    Returns the absolute path to the newly created worktree directory.
    """
    if wt_root is None:
        wt_root = _resolve_worktree_root(origin_worktree)
    wt_path = wt_root / f"review-{wave}"
    wt_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        subprocess.run(
            ["git", "-C", str(origin_worktree), "worktree", "add", str(wt_path), "HEAD", "--detach"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        # Surface setup failures (unborn HEAD, unwritable review root, git lock
        # collision, ...) as a RuntimeError carrying the captured git detail, so
        # the CLI maps them to the structured kickoff-failed path (exit 1) like
        # the propagation failures, instead of an unstructured CalledProcessError
        # traceback that drops git's stderr.
        raise RuntimeError(
            f"unable to create review worktree at {wt_path}: {_git_failure_detail(exc)}"
        ) from exc
    log.info("created review worktree at %s", wt_path)
    return wt_path


def _remove_review_worktree(origin_worktree: Path, wt_path: Path) -> bool:
    """Remove a temporary review worktree, best-effort.

    Logs warnings rather than raising on failure so that cleanup never masks
    the original error from the review run. Returns ``True`` when the path is
    actually gone afterwards and ``False`` when it survived every removal
    attempt, so callers that must confirm removal before reporting success (the
    pre-create stale cleanup, the cleanup-review-worktrees command) can key on
    the real outcome rather than assuming the git call succeeded.
    """
    try:
        subprocess.run(
            ["git", "-C", str(origin_worktree), "worktree", "remove", "--force", str(wt_path)],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=True,
        )
        log.info("removed review worktree at %s", wt_path)
    except (subprocess.CalledProcessError, OSError) as exc:
        log.warning("failed to remove review worktree at %s: %s", wt_path, exc)
        try:
            shutil.rmtree(wt_path)
            subprocess.run(
                ["git", "-C", str(origin_worktree), "worktree", "prune"],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=False,
            )
        except OSError:
            pass
    return not (wt_path.exists() or wt_path.is_symlink())


def _list_auto_review_worktrees(origin_worktree: Path, *, wt_root: Path | None = None) -> list[Path]:
    """Return absolute paths of worktrees belonging to the auto-review scheme.

    A worktree belongs to the scheme when, for the repository rooted at
    *origin_worktree*, it is registered with git AND satisfies the exact
    signature that :func:`_create_review_worktree` produces:

    - it lives directly under the resolved review-worktree root
      (``.review-worktrees`` by default -- see :func:`_resolve_worktree_root`);
    - its directory name starts with ``review-``; and
    - it is checked out in detached HEAD mode.

    The detached-HEAD requirement is the load-bearing discriminator: auto review
    worktrees are always created with ``--detach``, while the skill's fix
    worktrees sit on a named branch. Requiring all three signals keeps this list
    -- and the cleanup that consumes it -- from ever touching a worktree the user
    manages for other purposes. Failures to enumerate worktrees are logged and
    yield an empty list rather than raising.

    ``wt_root``, when provided, is the already-resolved review-worktree root;
    passing it avoids re-reading the config (and re-emitting its deprecation
    warning) within a single kickoff.
    """
    if wt_root is None:
        wt_root = _resolve_worktree_root(origin_worktree)
    try:
        proc = subprocess.run(
            ["git", "-C", str(origin_worktree), "worktree", "list", "--porcelain"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
    except (subprocess.CalledProcessError, OSError) as exc:
        log.warning("unable to list git worktrees under %s: %s", origin_worktree, exc)
        return []

    result: list[Path] = []
    current_path: Path | None = None
    current_detached = False

    def _flush() -> None:
        if (
            current_path is not None
            and current_detached
            and current_path.parent == wt_root
            and current_path.name.startswith("review-")
        ):
            result.append(current_path)

    for line in proc.stdout.splitlines():
        if line.startswith("worktree "):
            _flush()
            current_path = Path(line[len("worktree "):]).resolve()
            current_detached = False
        elif line == "detached":
            current_detached = True
        elif line == "":
            _flush()
            current_path = None
            current_detached = False
    _flush()
    return result


class ReviewWorktreeConflictError(RuntimeError):
    """A path that should hold a leaked auto review worktree holds something else.

    Raised when the pre-create stale-cleanup step finds, at
    ``<review_root>/review-<wave>``, either a LIVE same-wave auto worktree
    (another kickoff is still using it), a registered worktree that does not
    match the auto-review signature (a branch-based/fix worktree), or a plain
    directory git does not track as a worktree. None of these may be
    force-removed, so the situation is surfaced as a structured failure rather
    than silently deleted. Subclasses :class:`RuntimeError` so the CLI maps it
    to the same clean "kickoff failed" exit-1 path as other worktree-setup
    failures instead of crashing unstructured.
    """


_KICKOFF_MARKER_NAME = ".mar-kickoff.json"


def _write_kickoff_marker(wt_path: Path) -> None:
    """Write a liveness marker into a freshly created auto review worktree.

    The marker records the kickoff process id and its start time so a later
    cleanup pass can distinguish a worktree that a live kickoff is still using
    from one leaked by a killed run. It is written right after creation and left
    in place; teardown removes the whole worktree, so the marker never needs
    explicit cleanup.

    The name is dot-prefixed (``.mar-kickoff.json``) so it reads as an internal
    control file. Auto-run scope discovery happens against the ORIGIN worktree,
    not the review worktree, so the marker never enters the attention scope
    regardless; the dot-prefix is defense in depth. A write failure degrades to
    a warning: the worktree is simply treated as unmarked (unknown) liveness
    later, never as an error here.
    """
    marker = wt_path / _KICKOFF_MARKER_NAME
    payload = {"pid": os.getpid(), "start_time": time.time()}
    try:
        marker.write_text(json.dumps(payload, ensure_ascii=True) + "\n", encoding="utf-8")
    except OSError as exc:
        log.warning("unable to write kickoff marker at %s: %s", marker, exc)


def _read_kickoff_marker(wt_path: Path) -> dict | None:
    """Return the parsed liveness marker for *wt_path*, or ``None`` when unusable.

    ``None`` means "no usable marker" -- the file is missing, unreadable, or not
    the expected JSON object. Callers treat that as legacy/unknown liveness (see
    :func:`_worktree_liveness`); it is never read as proof that a worktree is
    dead.
    """
    marker = wt_path / _KICKOFF_MARKER_NAME
    try:
        text = marker.read_text(encoding="utf-8")
    except OSError:
        return None
    try:
        data = json.loads(text)
    except json.JSONDecodeError:
        return None
    return data if isinstance(data, dict) else None


def _pid_is_alive(pid: int) -> bool:
    """Best-effort liveness probe for *pid* via ``os.kill(pid, 0)``.

    ``ProcessLookupError`` (ESRCH) means the process is gone. ``PermissionError``
    (EPERM) means it exists but is owned by another user, so it counts as alive.
    Any other ``OSError`` is treated conservatively as alive so a probe failure
    never green-lights removing a possibly-live worktree.
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return True
    return True


def _worktree_liveness(wt_path: Path) -> str:
    """Classify an auto review worktree as ``"live"``, ``"dead"``, or ``"unknown"``.

    - ``"live"``    -- a marker exists and its pid is still running.
    - ``"dead"``    -- a marker exists and its pid is gone.
    - ``"unknown"`` -- no usable marker (missing/corrupt/legacy). This never
      asserts deadness; callers decide whether an unknown worktree is safe to
      remove in their context.
    """
    marker = _read_kickoff_marker(wt_path)
    if marker is None:
        return "unknown"
    pid = marker.get("pid")
    if not isinstance(pid, int) or isinstance(pid, bool):
        return "unknown"
    return "live" if _pid_is_alive(pid) else "dead"


def _remove_stale_auto_worktree(origin_worktree: Path, wave: str, *, wt_root: Path | None = None) -> None:
    """Remove a *leaked* auto review worktree for *wave* before a fresh run.

    An auto worktree is removed only on successful kickoff completion, so a
    process killed mid-run can leave ``<review_root>/review-<wave>`` behind, and
    a leftover with that exact name makes ``git worktree add`` fail. This clears
    such a leak so the re-run is clean -- but ONLY when the path is genuinely a
    leaked auto worktree, defined conservatively as one that matches the
    auto-review signature (registered + detached + under the review root +
    ``review-*`` name -- see :func:`_list_auto_review_worktrees`) AND is not
    live (its liveness marker's pid is not still running).

    Anything else sharing that path is a hard conflict, surfaced as
    :class:`ReviewWorktreeConflictError` rather than force-removed:

    - a LIVE same-wave auto worktree (marker pid alive) -- another kickoff is
      using it, so removing it would destroy a running lane's tree;
    - a registered worktree that is NOT detached (a branch-based/fix worktree);
    - a plain directory git does not track as a worktree.

    An unmarked (unknown-liveness) auto worktree at this exact same-wave path is
    treated as a leak and removed: wave names embed a timestamp, so a same-name
    leftover is a remnant of an earlier run of this same wave; the marker exists
    precisely to catch the rare concurrent same-wave kickoff. The
    ``stale_review_worktree_removed`` status is printed only after removal is
    verified; a removal that leaves the path behind raises rather than reporting
    a phantom success.

    Callers hold the origin-git lock; this function does not acquire it so it can
    compose inside a larger locked critical section.

    ``wt_root``, when provided, is the already-resolved review-worktree root;
    passing it avoids re-reading the config (and re-emitting its deprecation
    warning) within a single kickoff, and is threaded into the enumeration.
    """
    if wt_root is None:
        wt_root = _resolve_worktree_root(origin_worktree)
    stale = (wt_root / f"review-{wave}").resolve()
    is_auto = stale in set(_list_auto_review_worktrees(origin_worktree, wt_root=wt_root))

    if is_auto:
        if _worktree_liveness(stale) == "live":
            raise ReviewWorktreeConflictError(
                f"review worktree {stale} for wave {wave} is live (its kickoff "
                f"process is still running); refusing to remove it"
            )
        log.warning("removing stale auto review worktree for wave %s at %s", wave, stale)
        if not _remove_review_worktree(origin_worktree, stale):
            raise ReviewWorktreeConflictError(
                f"failed to remove leaked review worktree {stale} for wave {wave}"
            )
        print(f"[kickoff] stale_review_worktree_removed={stale}")
        return

    if not stale.exists() and not stale.is_symlink():
        return

    raise ReviewWorktreeConflictError(
        f"path {stale} exists but is not a leaked auto review worktree "
        f"(it may be a branch-based worktree or an unrelated directory); "
        f"refusing to remove it for wave {wave}"
    )


def _origin_git_lock_path(origin_worktree: Path) -> Path:
    """Return the repo-scoped lock file guarding origin-git mutations.

    The lock lives in the git common dir (``git rev-parse --git-common-dir``) so
    that parallel kickoffs launched from any worktree of the same repository
    serialize against a single lock, not one lock per worktree. When the common
    dir cannot be resolved the function falls back to ``<origin>/.git``.
    """
    try:
        proc = subprocess.run(
            ["git", "-C", str(origin_worktree), "rev-parse", "--git-common-dir"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
        common = proc.stdout.strip()
        if common:
            common_dir = Path(common)
            if not common_dir.is_absolute():
                common_dir = (origin_worktree / common_dir).resolve()
            return common_dir / "multi_agent_review_origin_git.lock"
    except (subprocess.CalledProcessError, OSError) as exc:
        log.debug("unable to resolve git common dir for %s: %s", origin_worktree, exc)
    return (origin_worktree / ".git" / "multi_agent_review_origin_git.lock").resolve()


@contextmanager
def _origin_git_lock(origin_worktree: Path) -> Iterator[None]:
    """Serialize the origin-git phase of kickoff behind a repo-scoped lock.

    Parallel kickoffs dispatched against one origin repository each run
    ``git stash create`` and ``git worktree add``/``remove`` against a shared
    index and worktree registry; concurrent execution can fail with
    'index.lock: File exists' before any lane launches. This fcntl-based
    exclusive lock makes those phases queue briefly and then proceed instead of
    racing.

    The scope is intentionally narrow: callers wrap only the origin-git
    mutations (setup: stale cleanup, worktree add, stash-create propagation;
    teardown: worktree remove), never the long-running lane execution in
    between. If the lock file cannot be created the operation proceeds unlocked
    rather than failing the kickoff outright -- correctness under contention
    degrades to the pre-existing behavior, which is strictly no worse.
    """
    lock_path = _origin_git_lock_path(origin_worktree)
    try:
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        handle = open(lock_path, "w", encoding="utf-8")
    except OSError as exc:
        log.warning("unable to open origin-git lock at %s: %s -- proceeding unlocked", lock_path, exc)
        yield
        return
    try:
        locked = False
        try:
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX)
            locked = True
        except OSError as exc:
            # Lock-hostile filesystems (e.g. some network mounts, ENOLCK) can
            # fail the acquire itself, not just the open. Degrade the same way
            # as an unopenable lock: warn and proceed unlocked rather than
            # crashing the kickoff, as the docstring promises.
            log.warning(
                "unable to acquire origin-git lock at %s: %s -- proceeding unlocked",
                lock_path,
                exc,
            )
        try:
            yield
        finally:
            if locked:
                fcntl.flock(handle.fileno(), fcntl.LOCK_UN)
    finally:
        handle.close()


def _resolved_within(root: Path, candidate: Path) -> bool:
    """Return ``True`` when *candidate* resolves to a path inside *root*.

    Both paths are fully resolved (symlinks followed) before comparison, so an
    entry that traverses a symlinked directory pointing outside *root* is
    rejected even though its lexical form contains no ``..`` and passes
    :func:`_sanitize_changed_file_entry`. ``candidate`` need not exist -- its
    non-existent tail is normalized lexically while any existing symlinked
    prefix is still followed. A resolution error is treated as "not within".
    """
    try:
        root_resolved = root.resolve()
        candidate_resolved = candidate.resolve()
    except OSError:
        return False
    return candidate_resolved == root_resolved or root_resolved in candidate_resolved.parents


def _git_failure_detail(exc: subprocess.CalledProcessError) -> str:
    """Format a git ``CalledProcessError`` into a diagnosable one-line tail.

    Includes the exit code, stdout, and stderr so a silent git failure (for
    example an empty stderr) still yields something actionable rather than an
    empty message. Handles both text and bytes streams (some callers pass
    ``text=True``, others read raw bytes).
    """
    def _text(value: object) -> str:
        if value is None:
            return ""
        if isinstance(value, bytes):
            return value.decode("utf-8", errors="surrogateescape").strip()
        return str(value).strip()

    return f"exit {exc.returncode}; stdout: {_text(exc.stdout)}; stderr: {_text(exc.stderr)}"


def _propagate_uncommitted_state(origin_worktree: Path, wt_path: Path, changed_files: list[str]) -> None:
    """Materialize the origin worktree's uncommitted content in a review worktree.

    A review worktree is created detached at HEAD, so staged and dirty content
    in the origin is invisible there. This snapshots the origin's tracked state
    with ``git stash create`` (which leaves the origin working tree and stash
    list untouched) and restores the listed files from that snapshot inside the
    review worktree. Files absent from the snapshot -- untracked files -- are
    copied directly from the origin working tree.

    The materialized content reflects the combined staged+unstaged state of
    each listed file; staged-only content is not distinguished from dirty
    edits. Deletion semantics: when a listed file is absent from both the
    snapshot and the origin working tree, the origin change deletes it, so its
    HEAD copy is removed from the review worktree -- lanes must not reason from
    code the change deleted. A listed path present in neither tree (including
    every path when the origin tree is clean) is a no-op.
    """
    if not changed_files:
        return
    try:
        created = subprocess.run(
            ["git", "-C", str(origin_worktree), "stash", "create"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        )
    except subprocess.CalledProcessError as exc:
        raise RuntimeError(
            f"unable to snapshot uncommitted state in {origin_worktree}: {_git_failure_detail(exc)}"
        ) from exc
    stash_sha = created.stdout.strip()

    snapshot_paths: set[str] = set()
    if stash_sha:
        try:
            listed = subprocess.run(
                ["git", "-C", str(origin_worktree), "ls-tree", "-r", "--name-only", "-z", stash_sha],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                check=True,
            )
        except subprocess.CalledProcessError as exc:
            raise RuntimeError(
                f"unable to list origin snapshot {stash_sha} in {origin_worktree}: "
                f"{_git_failure_detail(exc)}"
            ) from exc
        decoded = listed.stdout.decode("utf-8", errors="surrogateescape")
        snapshot_paths = {entry for entry in decoded.split("\0") if entry}
        restore_paths = [entry for entry in changed_files if entry in snapshot_paths]
        if restore_paths:
            try:
                subprocess.run(
                    ["git", "-C", str(wt_path), "restore", "--source", stash_sha, "--", *restore_paths],
                    stdout=subprocess.PIPE,
                    stderr=subprocess.PIPE,
                    check=True,
                )
            except subprocess.CalledProcessError as exc:
                raise RuntimeError(
                    f"unable to restore origin snapshot into {wt_path}: {_git_failure_detail(exc)}"
                ) from exc
            log.info("restored %d file(s) from origin snapshot into %s", len(restore_paths), wt_path)

    origin_root = origin_worktree.resolve()
    wt_root = wt_path.resolve()
    for rel in changed_files:
        if rel in snapshot_paths:
            continue
        src = origin_worktree / rel
        dst = wt_path / rel
        # Defense in depth over the lexical sanitizer: an entry like
        # "link/secret.txt" where "link" is a symlink pointing outside the
        # worktree carries no ".." yet would read (copy source) or write/delete
        # (dest) outside the tree once joined and resolved. Verify the resolved
        # source, and the resolved destination parent, both stay under their
        # roots before touching the filesystem. The dest PARENT is checked
        # (not dst itself, which need not exist and is created below) and the
        # check happens BEFORE any mkdir so a symlinked parent can never lead a
        # directory-create outside the worktree.
        if not _resolved_within(origin_root, src):
            raise ChangedFilesInputError(
                f"changed-files entry escapes the origin worktree via symlink: {rel!r}"
            )
        if not _resolved_within(wt_root, dst.parent):
            raise ChangedFilesInputError(
                f"changed-files entry escapes the review worktree via symlink: {rel!r}"
            )
        if src.is_file():
            dst.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dst)
            log.info("copied untracked file %s into %s", rel, wt_path)
        elif dst.is_file() or dst.is_symlink():
            # The file is listed but absent from both the uncommitted snapshot
            # and the origin working tree: the origin change deletes it. It
            # still exists at HEAD in the review worktree, so remove it. (A
            # listed path that exists in neither tree falls through as a no-op.)
            dst.unlink()
            log.info("removed deleted file %s from %s", rel, wt_path)


def _copy_review_artifacts(
    *, src_worktree: Path, dst_worktree: Path, wave: str
) -> list[Path]:
    """Copy review artifacts from a temporary worktree back to the origin.

    Copies the job directory (``tmp/collaborations/jobs/<wave>``), the flat
    review reports (``tmp/reviews/<wave>-*.md``), and the per-wave review
    directory (``tmp/reviews/<wave>/``, used for context seeds and fix/wave
    artifacts) when present.  Returns a list of destination paths that were
    written.
    """
    copied: list[Path] = []

    # Job directory
    src_job = src_worktree / "tmp" / "collaborations" / "jobs" / wave
    dst_job = dst_worktree / "tmp" / "collaborations" / "jobs" / wave
    if src_job.exists():
        dst_job.parent.mkdir(parents=True, exist_ok=True)
        if dst_job.exists():
            shutil.rmtree(dst_job)
        shutil.copytree(src_job, dst_job)
        copied.append(dst_job)

    # Review reports
    src_reviews = src_worktree / "tmp" / "reviews"
    dst_reviews = dst_worktree / "tmp" / "reviews"
    if src_reviews.exists():
        dst_reviews.mkdir(parents=True, exist_ok=True)
        for src_report in src_reviews.iterdir():
            if src_report.name.startswith(f"{wave}-") and src_report.is_file():
                dst_report = dst_reviews / src_report.name
                shutil.copy2(src_report, dst_report)
                copied.append(dst_report)

        # Per-wave review directory (context seeds, wave reports, fix artifacts)
        src_wave_dir = src_reviews / wave
        if src_wave_dir.is_dir():
            dst_wave_dir = dst_reviews / wave
            if dst_wave_dir.exists():
                shutil.rmtree(dst_wave_dir)
            shutil.copytree(src_wave_dir, dst_wave_dir)
            copied.append(dst_wave_dir)

    return copied


def _backlog_digest_for_prompt(backlog_path: Path) -> str:
    """Read and digest a durable backlog for prompt injection.

    A backlog that parses to zero unresolved entries still yields the
    non-empty :data:`~multi_agent_review.backlog.EMPTY_BACKLOG_PLACEHOLDER`:
    templates use "known backlog block is empty" to mean "no backlog was
    provided" (the ``Not checked`` sentinel), so a provided-but-empty backlog
    must remain distinguishable.
    """
    text = backlog_path.read_text(encoding="utf-8")
    digest = digest_markdown(parse_backlog(text))
    return digest or EMPTY_BACKLOG_PLACEHOLDER


def run_kickoff(config: KickoffConfig) -> int:
    # Validate the per-repo wiring config up front so a stale or future
    # config_version fails fast with a clear message (surfaced as exit 2 by the
    # CLI) instead of being silently swallowed by the graceful fallback in
    # _resolve_worktree_root once the review is already under way. Legacy
    # versionless configs and repos with no config are accepted here.
    load_review_config(config.worktree)

    # Inline changed files (--changed-files) bypass _load_changed_files_input,
    # so they get the same worktree-relative sanitization here, at the single
    # entry point every kickoff flows through. This keeps one code path for the
    # rule regardless of whether entries arrive via a list file or inline, and
    # covers programmatic KickoffConfig construction, not just the CLI.
    if config.changed_files_inline is not None:
        sanitized_inline = [
            _sanitize_changed_file_entry(entry, source="--changed-files")
            for entry in config.changed_files_inline
        ]
        config = replace(config, changed_files_inline=sanitized_inline)

    # The durable backlog lives in the ORIGIN repo: resolve --backlog-path
    # against the origin worktree BEFORE any review-worktree delegation, so a
    # relative path never re-resolves against the detached review worktree.
    # Fail fast here -- before scope discovery, worktree creation, or lane
    # dispatch -- when the file does not exist.
    if config.backlog_path is not None:
        backlog_path = config.backlog_path
        if not backlog_path.is_absolute():
            backlog_path = (config.worktree / backlog_path).resolve()
        if not backlog_path.is_file():
            raise RuntimeError(f"backlog path not found: {backlog_path}")
        config = replace(config, backlog_path=backlog_path)

    # --- review-worktree delegation layer ---
    if config.review_worktree is not None:
        return _run_kickoff_in_worktree(config)
    return _run_kickoff_inner(config)


def _emit_changed_files_input_failure(
    config: KickoffConfig, source: str, input_path: Path, exc: ChangedFilesInputError
) -> None:
    """Emit the structured ``changed_files_unsafe`` result for a review-worktree
    pre-read failure, matching what :func:`_run_kickoff_inner` writes in
    non-worktree mode.

    An unsafe ``--changed-files-path`` / ``--materialize-files-path`` entry (an
    absolute path or ``..`` traversal) is detected in
    :func:`_run_kickoff_in_worktree` BEFORE the review worktree exists, so --
    unlike the non-worktree path -- there is no inner run to write result.json.
    Without this, the same invalid input yields the structured failure artifact
    in one mode but an empty job dir in the other. The result is written to the
    ORIGIN worktree's job dir (where :func:`_copy_review_artifacts` would have
    landed it) so a caller reading result.json sees the same status and blocker
    across both modes. The caller re-raises so the CLI's exit-2 mapping for
    :class:`ChangedFilesInputError` is preserved.
    """
    worktree = config.worktree
    base = config.output_root if config.output_root is not None else worktree / "tmp"
    job_dir = base / "collaborations" / "jobs" / config.wave
    reviews_dir = base / "reviews"
    job_dir.mkdir(parents=True, exist_ok=True)
    reviews_dir.mkdir(parents=True, exist_ok=True)
    _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
    message = f"unsafe {source} input: {exc}"
    print("[kickoff] status=failed")
    print("[kickoff] blocker=changed_files_unsafe")
    print(f"[kickoff] message={message}")
    print(f"[kickoff] changed_files={input_path}")
    _emit_result(
        _build_result_dict(
            status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
            blocker="changed_files_unsafe",
            message=message,
            job_dir=job_dir,
        ),
        job_dir,
    )


def _run_kickoff_in_worktree(config: KickoffConfig) -> int:
    """Create or resolve a review worktree, run the review there, copy artifacts back.

    Changed files are resolved against the ORIGIN worktree before the handoff:
    the review worktree is detached at HEAD, so scope discovery run inside it
    would never see the origin's staged or dirty changes. The uncommitted
    content of the resolved files is then materialized in the review worktree
    (see :func:`_propagate_uncommitted_state`) so lanes review the content the
    user asked about. The materialized files reflect the combined
    staged+unstaged state; staged-only content is not distinguished.

    Attention vs visibility: the changed-files list is the kickoff's ATTENTION
    scope -- what the lanes are asked to find findings in, and what is written
    to ``changed-files.txt``. ``config.materialize_files_path``, when set, names
    a broader union of the full changeset that is additionally made VISIBLE
    (materialized) in the review worktree so cross-partition dependencies read
    at their post-change state, without widening the attention scope. The union
    (changed files first, then materialize-only files) is what gets propagated;
    the attention scope is unchanged.

    An auto-created worktree is removed only when the inner kickoff succeeds
    (exit code 0). On failure or exception it is preserved for diagnosis and
    its path is printed as ``[kickoff] review_worktree_preserved=<path>``.
    Artifacts are copied back to the origin in both cases.
    """
    origin_worktree = config.worktree
    auto_mode = config.review_worktree == "auto"

    # Resolve changed files against the origin before the handoff. Explicit
    # inputs (--changed-files / --changed-files-path) are kept as-is; the
    # unreadable-path failure stays with _run_kickoff_inner, which reports it
    # canonically.
    discovered_files: list[str] | None = None
    changed_files: list[str] | None = None
    if config.changed_files_inline is not None:
        changed_files = config.changed_files_inline
    elif config.changed_files_path is not None:
        try:
            changed_files = _load_changed_files_input(
                config.changed_files_path, source="--changed-files-path"
            )
        except ChangedFilesInputError as exc:
            # An unsafe entry (absolute path / ".." traversal) is caught here,
            # before the review worktree exists, so it would otherwise skip the
            # structured result the non-worktree path writes. Emit the same
            # changed_files_unsafe artifact (to the origin job dir) and re-raise
            # for the CLI's exit-2 mapping.
            _emit_changed_files_input_failure(
                config, "--changed-files-path", config.changed_files_path, exc
            )
            raise
        except OSError:
            # An unreadable path is reproduced canonically by _run_kickoff_inner,
            # so defer to it (as before) rather than emitting here.
            changed_files = None
    else:
        discovered_files = discover_changed_files(origin_worktree, config.scope)
        changed_files = discovered_files

    # Materialization set: the changed files (attention scope) always, plus the
    # broader union named by --materialize-files-path when set. This widens only
    # what is VISIBLE in the review worktree, never the attention scope written
    # to changed-files.txt. Union order: changed files first, then
    # materialize-only files; duplicates removed while preserving first-seen
    # order.
    #
    # Read the materialize file list BEFORE creating the review worktree so an
    # unreadable or missing path fails fast with nothing to clean up. If this
    # read were deferred until after _create_review_worktree, the RuntimeError
    # would escape before the cleanup/preserve try/finally below and leak an
    # auto-created worktree without even printing the review_worktree_preserved
    # diagnostic.
    materialize_files: list[str] = list(changed_files or [])
    if config.materialize_files_path is not None:
        try:
            union_files = _load_changed_files_input(
                config.materialize_files_path, source="--materialize-files-path"
            )
        except ChangedFilesInputError as exc:
            # Same normalization as --changed-files-path above: an unsafe entry
            # here would skip the structured result, so emit changed_files_unsafe
            # and re-raise for the CLI's exit-2 mapping. The inner run never
            # re-reads --materialize-files-path, so emitting here is the only
            # place the structured artifact can come from in this mode.
            _emit_changed_files_input_failure(
                config, "--materialize-files-path", config.materialize_files_path, exc
            )
            raise
        except OSError as exc:
            raise RuntimeError(
                f"unable to read --materialize-files-path "
                f"{config.materialize_files_path}: {exc}"
            ) from exc
        seen = set(materialize_files)
        for rel in union_files:
            if rel not in seen:
                seen.add(rel)
                materialize_files.append(rel)

    # The origin-git lock serializes only the origin-side mutations (stale
    # cleanup, worktree add, and the stash-create propagation), so parallel
    # kickoffs from one origin queue briefly instead of colliding on
    # ``.git/index.lock``. It is released before the long-running lanes start.
    if auto_mode:
        if not (origin_worktree / ".git").exists():
            raise RuntimeError(f"Worktree is not a git root/worktree: {origin_worktree}")
        # Resolve the review-worktree root once for the whole auto path and
        # thread it through stale cleanup, enumeration, and creation. run_kickoff
        # already emitted any legacy-config deprecation notice via its up-front
        # load_review_config, so suppress it here (warn_legacy=False) -- otherwise
        # the notice would repeat once per internal resolve (up to four times).
        wt_root = _resolve_worktree_root(origin_worktree, warn_legacy=False)
        with _origin_git_lock(origin_worktree):
            _remove_stale_auto_worktree(origin_worktree, config.wave, wt_root=wt_root)
            wt_path = _create_review_worktree(origin_worktree, config.wave, wt_root=wt_root)
            # Stamp a liveness marker so a concurrent same-wave stale cleanup or
            # a cleanup-review-worktrees pass can tell this in-use worktree from
            # a leaked one and never destroy it mid-run.
            _write_kickoff_marker(wt_path)
        print(f"[kickoff] review_worktree=auto created={wt_path}")
    else:
        wt_path = resolve_path(config.review_worktree)
        if not (wt_path / ".git").exists():
            raise RuntimeError(f"Provided review worktree is not a git root/worktree: {wt_path}")
        print(f"[kickoff] review_worktree={wt_path}")

    # Round-trip every KickoffConfig field by default; override only what the
    # worktree handoff must change. This guards against silent field drops when
    # new fields are added to KickoffConfig (the historical hand-written copy
    # here dropped changed_files_inline, output_root, and mutation_guard_ignores).
    inner_config = replace(
        config,
        worktree=wt_path,
        review_worktree=None,  # prevent recursion
    )
    if discovered_files is not None:
        # Scope discovery inside the detached review worktree would be empty;
        # hand the origin-resolved list to the inner run instead.
        inner_config = replace(inner_config, changed_files_inline=discovered_files)

    succeeded = False
    try:
        # Propagation runs INSIDE the try so a snapshot/restore failure on an
        # auto-created worktree still reaches the finally below -- it prints
        # review_worktree_preserved=<path> and copies artifacts back rather than
        # leaking the worktree with no diagnostic path. _propagate_uncommitted_state
        # raises RuntimeError (never a bare CalledProcessError) so the CLI maps
        # it to the structured kickoff-failed path.
        if materialize_files:
            with _origin_git_lock(origin_worktree):
                _propagate_uncommitted_state(origin_worktree, wt_path, materialize_files)
        exit_code = _run_kickoff_inner(inner_config)
        succeeded = exit_code == 0
    finally:
        copied = _copy_review_artifacts(
            src_worktree=wt_path, dst_worktree=origin_worktree, wave=config.wave
        )
        if copied:
            print(f"[kickoff] copied {len(copied)} artifact(s) back to {origin_worktree}")
        if auto_mode:
            if succeeded:
                # Teardown is an origin-git mutation (worktree remove), so it
                # takes the same repo-scoped lock as the setup phase.
                with _origin_git_lock(origin_worktree):
                    _remove_review_worktree(origin_worktree, wt_path)
            else:
                print(f"[kickoff] review_worktree_preserved={wt_path}")

    return exit_code


def _run_kickoff_inner(config: KickoffConfig) -> int:
    """Core kickoff logic — runs in the given worktree without worktree management."""
    worktree = config.worktree
    extra_fp_ignores = tuple(Path(p) for p in (config.mutation_guard_ignores or []))
    if not (worktree / ".git").exists():
        raise RuntimeError(f"Worktree is not a git root/worktree: {worktree}")

    base = config.output_root if config.output_root is not None else worktree / "tmp"
    job_dir = base / "collaborations" / "jobs" / config.wave
    reviews_dir = base / "reviews"
    job_dir.mkdir(parents=True, exist_ok=True)
    reviews_dir.mkdir(parents=True, exist_ok=True)

    codex_report = reviews_dir / f"{config.wave}-codex.md"
    claude_report = reviews_dir / f"{config.wave}-claude.md"
    integrated_report = reviews_dir / f"{config.wave}-integrated.md"

    preserve_paths: list[Path] = []
    if config.changed_files_path and _is_subpath(config.changed_files_path, job_dir):
        preserve_paths.append(config.changed_files_path)
    _clear_wave_artifacts(
        job_dir=job_dir,
        reviews_dir=reviews_dir,
        wave=config.wave,
        preserve_paths=preserve_paths,
        clear_reports=False,
    )

    changed_files_resolved = job_dir / "changed-files.txt"
    # `is not None` (not truthiness): an explicitly-empty inline list means the
    # caller already resolved the scope (e.g. against the origin worktree
    # before a review-worktree handoff) and found nothing -- rediscovery here
    # would look at the wrong tree.
    if config.changed_files_inline is not None:
        changed_files = config.changed_files_inline
    elif config.changed_files_path:
        try:
            changed_files = _load_changed_files_input(
                config.changed_files_path, source="--changed-files-path"
            )
        except ChangedFilesInputError as exc:
            # An unsafe entry (absolute path / ".." traversal) is a usage/config
            # error the CLI maps to exit 2. job_dir and reviews_dir already
            # exist here, so -- like the OSError branch below -- clear the wave
            # artifacts and emit a structured result.json before surfacing the
            # failure; a caller reading result.json still sees a structured
            # failure instead of an empty job dir. Re-raise (rather than
            # return 1) so the CLI's exit-2 mapping for ChangedFilesInputError
            # is preserved.
            _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
            message = f"unsafe --changed-files input: {exc}"
            print("[kickoff] status=failed")
            print("[kickoff] blocker=changed_files_unsafe")
            print(f"[kickoff] message={message}")
            print(f"[kickoff] changed_files={config.changed_files_path}")
            _emit_result(
                _build_result_dict(
                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                    blocker="changed_files_unsafe",
                    message=message,
                    job_dir=job_dir,
                ),
                job_dir,
            )
            raise
        except OSError as exc:
            _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
            print("[kickoff] status=failed")
            print("[kickoff] blocker=changed_files_unreadable")
            print(f"[kickoff] message=unable to read --changed-files input: {exc}")
            print(f"[kickoff] changed_files={config.changed_files_path}")
            _emit_result(
                _build_result_dict(
                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                    blocker="changed_files_unreadable",
                    message=f"unable to read --changed-files input: {exc}",
                    job_dir=job_dir,
                ),
                job_dir,
            )
            return 1
    else:
        try:
            changed_files = discover_changed_files(worktree, config.scope)
        except RuntimeError as exc:
            _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
            print("[kickoff] status=failed")
            print("[kickoff] blocker=changed_files_discovery_failed")
            print(f"[kickoff] message=unable to discover changed files for scope={config.scope}: {exc}")
            _emit_result(
                _build_result_dict(
                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                    blocker="changed_files_discovery_failed",
                    message=f"unable to discover changed files for scope={config.scope}: {exc}",
                    job_dir=job_dir,
                ),
                job_dir,
            )
            return 1
    _write_changed_files_resolved(changed_files_resolved, changed_files)

    print(f"[kickoff] wave={config.wave}")
    print(f"[kickoff] worktree={worktree}")
    print(f"[kickoff] changed_files={changed_files_resolved}")

    # Empty scope wins over lens validation: nothing would run either way, so
    # an unknown config.lens is not reported here (the CLI still rejects it
    # regardless of scope; only programmatic callers see this precedence).
    if not changed_files:
        print("[kickoff] status=success")
        print("[kickoff] blocker=none")
        print(f"[kickoff] message=no changed files detected for scope={config.scope}")
        print(f"[kickoff] changed_files={changed_files_resolved}")
        _emit_result(
            _build_result_dict(
                status="success", wave=config.wave, worktree=worktree, scope=config.scope,
                message=f"no changed files detected for scope={config.scope}",
                job_dir=job_dir,
            ),
            job_dir,
        )
        return 0

    launch_preserve_paths = [changed_files_resolved]
    if config.changed_files_path and _is_subpath(config.changed_files_path, job_dir):
        launch_preserve_paths.append(config.changed_files_path)
    _clear_wave_artifacts(
        job_dir=job_dir,
        reviews_dir=reviews_dir,
        wave=config.wave,
        preserve_paths=launch_preserve_paths,
        clear_reports=True,
    )
    print("[kickoff] launching codex+claude lanes in parallel")

    codex_prompt = job_dir / "prompt-codex.txt"
    claude_prompt = job_dir / "prompt-claude.txt"
    merge_prompt = job_dir / "prompt-merge.txt"
    preflight_codex_prompt = job_dir / "preflight-codex.prompt.txt"
    preflight_claude_prompt = job_dir / "preflight-claude.prompt.txt"
    claude_empty_mcp_config = job_dir / "claude-empty-mcp.json"
    metadata_json = job_dir / "metadata.json"
    attempts_tsv = job_dir / "attempts.tsv"
    decisions_log = job_dir / "decisions.log"

    # Reported path: the overlay layer when one applies, else the packaged
    # catalog. The effective catalog is the packaged one overlaid with this
    # path (see load_layered_template_catalog).
    template_config_path = (
        config.template_config_path
        if config.template_config_path is not None
        else resolve_default_template_config_path(worktree)
    )
    try:
        catalog = config.template_catalog or load_layered_template_catalog(
            worktree, explicit_path=config.template_config_path
        )
    except TemplateConfigError as exc:
        _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
        print("[kickoff] status=failed")
        print("[kickoff] blocker=template_config_invalid")
        print(f"[kickoff] message={exc}")
        print(f"[kickoff] template_config={template_config_path}")
        _emit_result(
            _build_result_dict(
                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                blocker="template_config_invalid", message=str(exc),
                job_dir=job_dir,
            ),
            job_dir,
        )
        return 1

    # Safety net for programmatic KickoffConfig construction: the CLI
    # validates --lens before dispatch, but a direct caller passing an
    # unknown lens would otherwise get a plain review that silently matches
    # zero lens-scoped criteria chunks.
    if config.lens is not None and config.lens not in catalog.lenses:
        available = ", ".join(sorted(catalog.lenses))
        message = (
            f"unknown lens {config.lens!r}; available lenses: {available or '(none)'}"
        )
        _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
        print("[kickoff] status=failed")
        print("[kickoff] blocker=unknown_lens")
        print(f"[kickoff] message={message}")
        print(f"[kickoff] template_config={template_config_path}")
        _emit_result(
            _build_result_dict(
                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                blocker="unknown_lens", message=message,
                job_dir=job_dir,
            ),
            job_dir,
        )
        return 1

    claude_empty_mcp_config.write_text('{"mcpServers": {}}\n', encoding="utf-8")
    preflight_codex_prompt.write_text(catalog.preflight_prompt, encoding="utf-8")
    preflight_claude_prompt.write_text(catalog.preflight_prompt, encoding="utf-8")

    known_backlog_md: str | None = None
    if config.backlog_path is not None:
        try:
            known_backlog_md = _backlog_digest_for_prompt(config.backlog_path)
        except (OSError, UnicodeDecodeError) as exc:
            _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
            print("[kickoff] status=failed")
            print("[kickoff] blocker=backlog_unreadable")
            print(f"[kickoff] message=unable to read backlog at {config.backlog_path}: {exc}")
            _emit_result(
                _build_result_dict(
                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                    blocker="backlog_unreadable",
                    message=f"unable to read backlog at {config.backlog_path}: {exc}",
                    job_dir=job_dir,
                ),
                job_dir,
            )
            return 1

    try:
        changed_files_md = _changed_files_markdown(changed_files)
        codex_prompt_text, claude_prompt_text, merge_prompt_text, selected_review_template, selected_merge_template = (
            render_profile_prompts(
                catalog,
                profile_name=config.template_profile,
                worktree=worktree,
                wave=config.wave,
                scope=config.scope,
                changed_files_md=changed_files_md,
                lane_a_report_path=codex_report,
                lane_b_report_path=claude_report,
                integrated_report_path=integrated_report,
                review_template_name=config.review_template_name,
                merge_template_name=config.merge_template_name,
                template_variables=config.template_variables,
                known_backlog_md=known_backlog_md,
                lens=config.lens,
            )
        )
        codex_prompt.write_text(codex_prompt_text, encoding="utf-8")
        claude_prompt.write_text(claude_prompt_text, encoding="utf-8")
        merge_prompt.write_text(merge_prompt_text, encoding="utf-8")
    except TemplateConfigError as exc:
        _clear_wave_artifacts(job_dir=job_dir, reviews_dir=reviews_dir, wave=config.wave)
        print("[kickoff] status=failed")
        print("[kickoff] blocker=template_render_failed")
        print(f"[kickoff] message={exc}")
        print(f"[kickoff] template_config={template_config_path}")
        _emit_result(
            _build_result_dict(
                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                blocker="template_render_failed", message=str(exc),
                job_dir=job_dir,
            ),
            job_dir,
        )
        return 1

    try:
        head_commit = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        ).stdout.strip()
        repo_root = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--show-toplevel"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=True,
        ).stdout.strip()
        branch_name = subprocess.run(
            ["git", "-C", str(worktree), "rev-parse", "--abbrev-ref", "HEAD"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
        ).stdout.strip() or None
        # Detached HEAD returns "HEAD" — normalize to None
        if branch_name == "HEAD":
            branch_name = None
    except subprocess.CalledProcessError as exc:
        stderr = (exc.stderr or "").strip()
        print("[kickoff] status=failed")
        print("[kickoff] blocker=git_metadata_unavailable")
        print(f"[kickoff] message=git metadata query failed: {stderr or exc}")
        _emit_result(
            _build_result_dict(
                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                blocker="git_metadata_unavailable",
                message=f"git metadata query failed: {stderr or exc}",
                job_dir=job_dir,
            ),
            job_dir,
        )
        return 1
    _write_json(
        metadata_json,
        {
            "wave": config.wave,
            "worktree": str(worktree),
            "repo_root": repo_root,
            "head_commit": head_commit,
            "branch": branch_name,
            "scope": config.scope,
            "changed_files_path": str(changed_files_resolved),
            "backlog_path": str(config.backlog_path) if config.backlog_path is not None else None,
            "mcp_mode": config.mcp_mode,
            "mcp_allow": config.mcp_allow,
            "merge_mcp_mode": config.merge_mcp_mode,
            "merge_mcp_allow": config.merge_mcp_allow,
            "template_config_path": str(template_config_path),
            "template_profile": config.template_profile,
            "review_template_name": selected_review_template,
            "merge_template_name": selected_merge_template,
            "template_variable_keys": sorted((config.template_variables or {}).keys()),
            "lane_timeout_sec": config.lane_timeout_sec,
            "no_growth_timeout_sec": config.no_growth_timeout_sec,
            "claude_stream_max_bytes": config.claude_stream_max_bytes,
            "skip_preflight": 1 if config.skip_preflight else 0,
            "max_attempts": config.max_attempts,
            "codex_bin": config.codex_bin,
            "codex_sandbox": config.codex_sandbox,
            "claude_bin": config.claude_bin,
            "claude_permission_mode": config.claude_permission_mode,
            "attempts_tsv": str(attempts_tsv),
            "decisions_log": str(decisions_log),
            "reports": {
                "codex": str(codex_report),
                "claude": str(claude_report),
                "integrated": str(integrated_report),
            },
        },
    )

    attempts_tsv.write_text("timestamp\tlane\tattempt\tstatus\texit\treason\treport\tlog\tprovider_exit\n", encoding="utf-8")
    decisions_log.write_text(
        "\n".join(
            [
                f"[decision] wave={config.wave}",
                f"[decision] mcp_mode_requested={config.mcp_mode}",
                f"[decision] mcp_allow_requested={config.mcp_allow!r}",
                f"[decision] merge_mcp_mode_requested={config.merge_mcp_mode}",
                f"[decision] merge_mcp_allow_requested={config.merge_mcp_allow!r}",
                f"[decision] lane_timeout_sec={config.lane_timeout_sec}",
                f"[decision] claude_stream_max_bytes={config.claude_stream_max_bytes}",
                f"[decision] claude_permission_mode={config.claude_permission_mode}",
                f"[decision] template_config={template_config_path}",
                f"[decision] template_profile={config.template_profile}",
                f"[decision] review_template_name={selected_review_template}",
                f"[decision] merge_template_name={selected_merge_template}",
                f"[decision] skip_preflight={1 if config.skip_preflight else 0}",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    force_disable_all = False
    skip_codex = False

    # Codex preflight reasons that mean "codex is unavailable" — safe to degrade
    # to claude-only. All other reasons (worktree_modified, report_contract_failed,
    # lane_runtime_error) indicate real problems and should still block kickoff.
    _CODEX_UNAVAILABLE_REASONS = frozenset({
        "missing_report",
        "no_result_event",
        "mcp_failure",
        "mcp_discovery_failed",
        "cli_missing_or_bad_path",
        "lane_timeout",
        "lane_launch_os_error",
        "lane_stalled_no_output",
    })

    if not config.skip_preflight:
        print("[kickoff] running provider preflight")
        pre_codex = LaneSpec(
            lane="codex",
            provider="codex",
            worktree=worktree,
            prompt_file=preflight_codex_prompt,
            report_file=job_dir / "preflight-codex.out",
            log_file=job_dir / "preflight-codex.log",
            exit_file=job_dir / "preflight-codex.exit",
            report_kind="review",
            extra_fingerprint_ignores=extra_fp_ignores,
        )
        pre_claude = LaneSpec(
            lane="claude",
            provider="claude",
            worktree=worktree,
            prompt_file=preflight_claude_prompt,
            report_file=job_dir / "preflight-claude.out",
            log_file=job_dir / "preflight-claude.log",
            exit_file=job_dir / "preflight-claude.exit",
            stream_file=job_dir / "preflight-claude.stream.jsonl",
            report_kind="review",
            extra_fingerprint_ignores=extra_fp_ignores,
        )

        if config.mcp_mode == "auto":
            run_lane(
                pre_codex,
                codex_bin=config.codex_bin,
                codex_sandbox=config.codex_sandbox,
                claude_bin=config.claude_bin,
                claude_permission_mode=config.claude_permission_mode,
                mcp_mode=config.mcp_mode,
                mcp_allow=config.mcp_allow,
                claude_mcp_config=claude_empty_mcp_config,
                timeout_sec=config.lane_timeout_sec,
                claude_stream_max_bytes=config.claude_stream_max_bytes,
                no_growth_timeout_sec=config.no_growth_timeout_sec,
            )
            reason = classify_failure_reason("codex", pre_codex.report_file, pre_codex.exit_file, pre_codex.log_file)
            if reason != "success":
                print(f"[preflight] codex failed reason={reason}")
                if reason == "mcp_failure":
                    force_disable_all = True
                    print("[preflight] codex auto-fallback enabled: force disable-all MCP for review lanes")
                    _snapshot_attempt_artifacts(
                        lane="preflight-codex",
                        attempt=2,
                        job_dir=job_dir,
                        report_file=pre_codex.report_file,
                        log_file=pre_codex.log_file,
                        exit_file=pre_codex.exit_file,
                    )
                    run_lane(
                        pre_codex,
                        codex_bin=config.codex_bin,
                        codex_sandbox=config.codex_sandbox,
                        claude_bin=config.claude_bin,
                        claude_permission_mode=config.claude_permission_mode,
                        mcp_mode="disable-all",
                        mcp_allow=config.mcp_allow,
                        claude_mcp_config=claude_empty_mcp_config,
                        timeout_sec=config.lane_timeout_sec,
                        claude_stream_max_bytes=config.claude_stream_max_bytes,
                        no_growth_timeout_sec=config.no_growth_timeout_sec,
                    )
                    reason = classify_failure_reason("codex", pre_codex.report_file, pre_codex.exit_file, pre_codex.log_file)
                    if reason != "success":
                        if reason in _CODEX_UNAVAILABLE_REASONS:
                            print(f"[preflight] codex retry still failed reason={reason} — degrading to claude-only")
                            skip_codex = True
                        else:
                            print(f"[preflight] codex retry failed reason={reason} — blocking kickoff")
                            print("[kickoff] status=failed")
                            print("[kickoff] blocker=preflight_failed")
                            print(f"[kickoff] decision_log={decisions_log}")
                            _emit_result(
                                _build_result_dict(
                                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                                    branch=branch_name, blocker="preflight_failed",
                                    message=f"preflight codex retry failed: {reason}",
                                    job_dir=job_dir, decision_log=decisions_log,
                                ),
                                job_dir,
                            )
                            return 1
                else:
                    if reason in _CODEX_UNAVAILABLE_REASONS:
                        print(f"[preflight] codex failed reason={reason} — degrading to claude-only")
                        skip_codex = True
                    else:
                        print(f"[preflight] codex failed reason={reason} — blocking kickoff")
                        print("[kickoff] status=failed")
                        print("[kickoff] blocker=preflight_failed")
                        print(f"[kickoff] decision_log={decisions_log}")
                        _emit_result(
                            _build_result_dict(
                                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                                branch=branch_name, blocker="preflight_failed",
                                message=f"preflight codex failed: {reason}",
                                job_dir=job_dir, decision_log=decisions_log,
                            ),
                            job_dir,
                        )
                        return 1

            run_lane(
                pre_claude,
                codex_bin=config.codex_bin,
                codex_sandbox=config.codex_sandbox,
                claude_bin=config.claude_bin,
                claude_permission_mode=config.claude_permission_mode,
                mcp_mode="disable-all",
                mcp_allow="",
                claude_mcp_config=claude_empty_mcp_config,
                timeout_sec=config.lane_timeout_sec,
                claude_stream_max_bytes=config.claude_stream_max_bytes,
                no_growth_timeout_sec=config.no_growth_timeout_sec,
            )
            reason = classify_failure_reason(
                "claude",
                pre_claude.report_file,
                pre_claude.exit_file,
                pre_claude.log_file,
                pre_claude.stream_file,
            )
            if reason != "success":
                print(f"[preflight] claude failed reason={reason}")
                print("[kickoff] status=failed")
                print("[kickoff] blocker=preflight_failed")
                print(f"[kickoff] decision_log={decisions_log}")
                _emit_result(
                    _build_result_dict(
                        status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                        branch=branch_name, blocker="preflight_failed",
                        message=f"preflight claude failed: {reason}",
                        job_dir=job_dir, decision_log=decisions_log,
                    ),
                    job_dir,
                )
                return 1
        else:
            with ThreadPoolExecutor(max_workers=2) as executor:
                futures = {
                    executor.submit(
                        run_lane,
                        pre_codex,
                        codex_bin=config.codex_bin,
                        codex_sandbox=config.codex_sandbox,
                        claude_bin=config.claude_bin,
                        claude_permission_mode=config.claude_permission_mode,
                        mcp_mode=config.mcp_mode,
                        mcp_allow=config.mcp_allow,
                        claude_mcp_config=claude_empty_mcp_config,
                        timeout_sec=config.lane_timeout_sec,
                        claude_stream_max_bytes=config.claude_stream_max_bytes,
                        no_growth_timeout_sec=config.no_growth_timeout_sec,
                    ): "codex",
                    executor.submit(
                        run_lane,
                        pre_claude,
                        codex_bin=config.codex_bin,
                        codex_sandbox=config.codex_sandbox,
                        claude_bin=config.claude_bin,
                        claude_permission_mode=config.claude_permission_mode,
                        mcp_mode="disable-all",
                        mcp_allow="",
                        claude_mcp_config=claude_empty_mcp_config,
                        timeout_sec=config.lane_timeout_sec,
                        claude_stream_max_bytes=config.claude_stream_max_bytes,
                        no_growth_timeout_sec=config.no_growth_timeout_sec,
                    ): "claude",
                }
                for future in as_completed(futures):
                    lane = futures[future]
                    spec = pre_codex if lane == "codex" else pre_claude
                    try:
                        future.result()
                    except Exception as exc:  # pragma: no cover - defensive guard
                        spec.exit_file.write_text("23\n", encoding="utf-8")
                        with spec.log_file.open("a", encoding="utf-8") as handle:
                            handle.write(f"[preflight] lane future raised: {exc}\n")
            codex_reason = classify_failure_reason("codex", pre_codex.report_file, pre_codex.exit_file, pre_codex.log_file)
            if codex_reason != "success":
                if codex_reason in _CODEX_UNAVAILABLE_REASONS:
                    print(f"[preflight] codex failed reason={codex_reason} — degrading to claude-only")
                    skip_codex = True
                else:
                    print(f"[preflight] codex failed reason={codex_reason} — blocking kickoff")
                    print("[kickoff] status=failed")
                    print("[kickoff] blocker=preflight_failed")
                    print(f"[kickoff] decision_log={decisions_log}")
                    _emit_result(
                        _build_result_dict(
                            status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                            branch=branch_name, blocker="preflight_failed",
                            message=f"preflight codex failed: {codex_reason}",
                            job_dir=job_dir, decision_log=decisions_log,
                        ),
                        job_dir,
                    )
                    return 1
            claude_reason = classify_failure_reason(
                "claude",
                pre_claude.report_file,
                pre_claude.exit_file,
                pre_claude.log_file,
                pre_claude.stream_file,
            )
            if claude_reason != "success":
                print(f"[preflight] claude failed reason={claude_reason}")
                print("[kickoff] status=failed")
                print("[kickoff] blocker=preflight_failed")
                print(f"[kickoff] decision_log={decisions_log}")
                _emit_result(
                    _build_result_dict(
                        status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                        branch=branch_name, blocker="preflight_failed",
                        message=f"preflight claude failed: {claude_reason}",
                        job_dir=job_dir, decision_log=decisions_log,
                    ),
                    job_dir,
                )
                return 1

        if force_disable_all:
            with decisions_log.open("a", encoding="utf-8") as handle:
                handle.write("[decision] codex_mcp_fallback=force_disable_all_after_preflight\n")

    codex_ok = False
    claude_ok = False

    for attempt in range(1, config.max_attempts + 1):
        to_run: list[str] = []
        if not codex_ok and not skip_codex:
            to_run.append("codex")
        if not claude_ok:
            to_run.append("claude")
        if not to_run:
            break

        print(f"[kickoff] attempt={attempt} lanes={' '.join(to_run)}")
        specs: dict[str, LaneSpec] = {}
        lane_mcp_mode: dict[str, str] = {}
        lane_mcp_allow: dict[str, str] = {}
        for lane in to_run:
            if lane == "codex":
                _snapshot_attempt_artifacts(
                    lane="codex",
                    attempt=attempt,
                    job_dir=job_dir,
                    report_file=codex_report,
                    log_file=job_dir / "codex.log",
                    exit_file=job_dir / "codex.exit",
                )
                mcp_mode = "disable-all" if force_disable_all else config.mcp_mode
                specs[lane] = LaneSpec(
                    lane="codex",
                    provider="codex",
                    worktree=worktree,
                    prompt_file=codex_prompt,
                    report_file=codex_report,
                    log_file=job_dir / "codex.log",
                    exit_file=job_dir / "codex.exit",
                    report_kind="review",
                    extra_fingerprint_ignores=extra_fp_ignores,
                )
                lane_mcp_allow[lane] = config.mcp_allow
            else:
                _snapshot_attempt_artifacts(
                    lane="claude",
                    attempt=attempt,
                    job_dir=job_dir,
                    report_file=claude_report,
                    log_file=job_dir / "claude.log",
                    exit_file=job_dir / "claude.exit",
                    stream_file=job_dir / "claude.stream.jsonl",
                )
                mcp_mode = "disable-all"
                specs[lane] = LaneSpec(
                    lane="claude",
                    provider="claude",
                    worktree=worktree,
                    prompt_file=claude_prompt,
                    report_file=claude_report,
                    log_file=job_dir / "claude.log",
                    exit_file=job_dir / "claude.exit",
                    stream_file=job_dir / "claude.stream.jsonl",
                    report_kind="review",
                    extra_fingerprint_ignores=extra_fp_ignores,
                )
                lane_mcp_allow[lane] = ""
            lane_mcp_mode[lane] = mcp_mode

        with ThreadPoolExecutor(max_workers=len(specs)) as executor:
            futures = {
                executor.submit(
                    run_lane,
                    spec,
                    codex_bin=config.codex_bin,
                    codex_sandbox=config.codex_sandbox,
                    claude_bin=config.claude_bin,
                    claude_permission_mode=config.claude_permission_mode,
                    mcp_mode=lane_mcp_mode[lane],
                    mcp_allow=lane_mcp_allow[lane],
                    claude_mcp_config=claude_empty_mcp_config,
                    timeout_sec=config.lane_timeout_sec,
                    claude_stream_max_bytes=config.claude_stream_max_bytes,
                    no_growth_timeout_sec=config.no_growth_timeout_sec,
                ): lane
                for lane, spec in specs.items()
            }
            for future in as_completed(futures):
                lane = futures[future]
                spec = specs[lane]
                try:
                    future.result()
                except Exception as exc:  # pragma: no cover - defensive guard
                    spec.exit_file.write_text("23\n", encoding="utf-8")
                    with spec.log_file.open("a", encoding="utf-8") as handle:
                        handle.write(f"[kickoff] lane future raised: {exc}\n")

        if _lane_succeeded(codex_report, job_dir / "codex.exit"):
            codex_ok = True
        if _lane_succeeded(claude_report, job_dir / "claude.exit"):
            claude_ok = True

        for lane in to_run:
            report_file = codex_report if lane == "codex" else claude_report
            exit_file = job_dir / f"{lane}.exit"
            log_file = job_dir / f"{lane}.log"
            stream_file = (job_dir / "claude.stream.jsonl") if lane == "claude" else None
            reason = classify_failure_reason(lane, report_file, exit_file, log_file, stream_file)
            _append_attempt(attempts_tsv, lane, attempt, reason, report_file, exit_file, log_file)
            if lane == "codex" and not codex_ok and config.mcp_mode == "auto" and reason == "mcp_failure":
                force_disable_all = True
                with decisions_log.open("a", encoding="utf-8") as handle:
                    handle.write(f"[decision] attempt={attempt} lane=codex reason={reason} action=force_disable_all\n")

        print(_summarize_lane("codex", codex_report, job_dir / "codex.exit", job_dir / "codex.log"))
        print(_summarize_lane("claude", claude_report, job_dir / "claude.exit", job_dir / "claude.log"))

        if codex_ok and claude_ok:
            break
        if attempt < config.max_attempts:
            time.sleep(attempt * 2)

    if not (codex_ok or claude_ok):
        print("[kickoff] status=failed")
        print("[kickoff] blocker=unrecoverable lane launch/report generation failure after retries")
        print(f"[kickoff] attempts_tsv={attempts_tsv}")
        print(f"[kickoff] decision_log={decisions_log}")
        print(f"[kickoff] codex_report={codex_report}")
        print(f"[kickoff] claude_report={claude_report}")
        print(f"[kickoff] integrated_report={integrated_report}")
        _emit_result(
            _build_result_dict(
                status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                branch=branch_name,
                blocker="unrecoverable lane launch/report generation failure after retries",
                codex_report=codex_report, claude_report=claude_report,
                integrated_report=integrated_report,
                codex_ok=False, claude_ok=False, skip_codex=skip_codex,
                job_dir=job_dir, attempts_tsv=attempts_tsv, decision_log=decisions_log,
            ),
            job_dir,
        )
        return 1

    if codex_ok and claude_ok:
        print("[kickoff] both review lanes succeeded; launching merge lane")
        # Merge only reads local lane artifacts; the default keeps MCP disabled to avoid
        # unrelated auth/startup failures. The kickoff flags --merge-mcp-mode and
        # --merge-mcp-allow exist so a user whose ~/.codex/config.toml has an
        # override-incompatible MCP entry can opt into an allowlist for the merge lane too.
        merge_mcp_mode = config.merge_mcp_mode
        merge_mcp_allow = config.merge_mcp_allow
        with decisions_log.open("a", encoding="utf-8") as handle:
            handle.write(f"[decision] merge_mcp_mode={merge_mcp_mode}\n")
            handle.write(f"[decision] merge_mcp_allow={merge_mcp_allow!r}\n")
            handle.write(f"[decision] force_disable_all={1 if force_disable_all else 0}\n")

        merge_ok = False
        merge_reason = "unknown_failure"
        for merge_attempt in range(1, config.merge_max_attempts + 1):
            _snapshot_attempt_artifacts(
                lane="merge",
                attempt=merge_attempt,
                job_dir=job_dir,
                report_file=integrated_report,
                log_file=job_dir / "merge.log",
                exit_file=job_dir / "merge.exit",
            )
            (job_dir / "merge.log").unlink(missing_ok=True)
            (job_dir / "merge.exit").unlink(missing_ok=True)
            merge_spec = LaneSpec(
                lane="merge",
                provider="codex",
                worktree=worktree,
                prompt_file=merge_prompt,
                report_file=integrated_report,
                log_file=job_dir / "merge.log",
                exit_file=job_dir / "merge.exit",
                report_kind="merge",
                extra_fingerprint_ignores=extra_fp_ignores,
            )
            run_lane(
                merge_spec,
                codex_bin=config.codex_bin,
                codex_sandbox=config.codex_sandbox,
                claude_bin=config.claude_bin,
                claude_permission_mode=config.claude_permission_mode,
                mcp_mode=merge_mcp_mode,
                mcp_allow=merge_mcp_allow,
                claude_mcp_config=claude_empty_mcp_config,
                timeout_sec=config.lane_timeout_sec,
                claude_stream_max_bytes=config.claude_stream_max_bytes,
                no_growth_timeout_sec=config.no_growth_timeout_sec,
            )
            merge_reason = classify_failure_reason(
                "merge", integrated_report, job_dir / "merge.exit", job_dir / "merge.log"
            )
            _append_attempt(
                attempts_tsv,
                "merge",
                merge_attempt,
                merge_reason,
                integrated_report,
                job_dir / "merge.exit",
                job_dir / "merge.log",
            )
            if _lane_succeeded(integrated_report, job_dir / "merge.exit"):
                merge_ok = True
                break
            if merge_attempt < config.merge_max_attempts:
                time.sleep(merge_attempt * 2)

        if merge_ok:
            print("[kickoff] status=success")
        else:
            print("[kickoff] status=failed")
            if merge_reason in {"lane_timeout", "lane_stalled_no_output"}:
                if config.lane_timeout_sec > 0:
                    print(f"[kickoff] blocker=merge lane timed out after {config.lane_timeout_sec}s")
                else:
                    print("[kickoff] blocker=merge lane stalled without timeout budget")
            else:
                print("[kickoff] blocker=merge lane failed or integrated report missing")
            print(f"[kickoff] merge_reason={merge_reason}")
            print(f"[kickoff] attempts_tsv={attempts_tsv}")
            print(f"[kickoff] decision_log={decisions_log}")
            _emit_result(
                _build_result_dict(
                    status="failed", wave=config.wave, worktree=worktree, scope=config.scope,
                    branch=branch_name,
                    blocker="merge lane failed or integrated report missing",
                    codex_report=codex_report, claude_report=claude_report,
                    integrated_report=integrated_report,
                    codex_ok=True, claude_ok=True, merge_ok=False,
                    merge_reason=merge_reason,
                    job_dir=job_dir, attempts_tsv=attempts_tsv, decision_log=decisions_log,
                ),
                job_dir,
            )
            return 1
    else:
        # Single-lane result — copy the successful lane report as integrated
        sole_lane = "codex" if codex_ok else "claude"
        sole_report = codex_report if codex_ok else claude_report
        shutil.copy2(sole_report, integrated_report)
        _normalize_single_lane_report(
            integrated_report, sole_lane, backlog_provided=config.backlog_path is not None
        )
        # Write synthetic merge artifacts so status/debug tooling sees a complete wave.
        # The merge.skipped marker file (self-describing sentinel) is the single
        # source of truth for "merge did not run" — classify_failure_reason reads
        # it and returns "skipped" so status/debug/result.json/attempts.tsv all
        # agree instead of each re-deriving the outcome from merge.exit=0.
        (job_dir / "merge.exit").write_text("0\n", encoding="utf-8")
        (job_dir / "merge.log").write_text(
            f"[merge] skipped - single-lane result ({sole_lane} only)\n",
            encoding="utf-8",
        )
        (job_dir / "merge.skipped").write_text(
            f"single-lane result ({sole_lane} only)\n",
            encoding="utf-8",
        )
        _append_attempt(attempts_tsv, "merge", 1, "skipped", integrated_report, job_dir / "merge.exit", job_dir / "merge.log")
        print(f"[kickoff] single-lane result ({sole_lane} only); skipping merge")
        print("[kickoff] status=success")

    # Only lanes whose output reached the integrated report belong in its record.
    contributing_lanes = [lane for lane, ok in (("claude", claude_ok), ("codex", codex_ok)) if ok]
    if codex_ok and claude_ok:
        contributing_lanes.append("merge")
    _append_review_models_section(integrated_report, job_dir, contributing_lanes)

    print(f"[kickoff] codex_report={codex_report}")
    print(f"[kickoff] claude_report={claude_report}")
    print(f"[kickoff] integrated_report={integrated_report}")
    print(f"[kickoff] job_dir={job_dir}")
    print(f"[kickoff] attempts_tsv={attempts_tsv}")
    print(f"[kickoff] decision_log={decisions_log}")

    is_degraded = not (codex_ok and claude_ok)
    # merge_ok reflects whether the merge lane actually ran and succeeded.
    # In the degraded single-lane path the merge lane did not run; let
    # _build_result_dict map that to merge.status="skipped" rather than
    # misreporting a synthetic copy as a successful merge.
    merge_ran = codex_ok and claude_ok
    _emit_result(
        _build_result_dict(
            status="success", wave=config.wave, worktree=worktree, scope=config.scope,
            branch=branch_name,
            degraded=is_degraded,
            codex_report=codex_report, claude_report=claude_report,
            integrated_report=integrated_report,
            codex_ok=codex_ok, claude_ok=claude_ok, merge_ok=merge_ran,
            skip_codex=skip_codex,
            job_dir=job_dir, attempts_tsv=attempts_tsv, decision_log=decisions_log,
        ),
        job_dir,
    )
    return 0


def run_global_merge(
    *,
    wave: str,
    worktree: Path,
    report_paths: list[Path],
    output_report_path: Path,
    provider: str = "codex",
    merge_template_name: str = "merge.global",
    template_config_path: Path | None = None,
    template_variables: dict[str, str] | None = None,
    timeout_sec: int = 1800,
    no_growth_timeout_sec: int | None = None,
    claude_stream_max_bytes: int = 52_428_800,
    codex_bin: str = "codex",
    codex_sandbox: str = "workspace-write",
    claude_bin: str = "claude",
    mcp_mode: str = "disable-all",
    mcp_allow: str = "",
    output_root: Path | None = None,
    backlog_path: Path | None = None,
    claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
) -> int:
    """Integrate several per-kickoff reports into one canonical findings document.

    This is the cross-kickoff global merge: it renders *merge_template_name*
    (``merge.global`` by default) with the list of input reports and dispatches
    it through the same :func:`~multi_agent_review.runner.run_lane` machinery the
    per-kickoff lane merge uses, so it inherits logging, watchdog, mutation-guard,
    and report-contract handling. Report caps and in/out-of-scope classification
    are the template's responsibility, not this function's.

    The input report list is owned by the caller and injected as the reserved
    ``input_reports_md`` variable, so a template author cannot smuggle a
    different report set in through *template_variables*. When *backlog_path*
    is given, the durable backlog is read and digested here and injected as the
    reserved ``known_backlog_md`` variable under the same anti-smuggling
    contract; without it, the name stays caller-overridable so custom (non-file)
    backlog backends can inject a digest they composed themselves.

    Returns 0 on success and 1 on lane failure (normalized like ``launch-lane``).
    Raises :class:`~multi_agent_review.templates.TemplateConfigError` when the
    catalog or template variables are invalid.
    """
    base = output_root if output_root is not None else worktree / "tmp"
    job_dir = base / "collaborations" / "jobs" / wave
    job_dir.mkdir(parents=True, exist_ok=True)

    catalog = load_layered_template_catalog(worktree, explicit_path=template_config_path)

    input_reports_md = "\n".join(f"- `{path}`" for path in report_paths)
    reserved_variables = {
        "input_reports_md": input_reports_md,
        "output_report_path": str(output_report_path),
    }
    if backlog_path is not None:
        # Mirror kickoff's origin resolution for programmatic callers: the
        # durable backlog is a worktree file, so a relative path resolves
        # against the worktree, and read/decode failures surface as a stable
        # RuntimeError instead of a raw traceback.
        if not backlog_path.is_absolute():
            backlog_path = (worktree / backlog_path).resolve()
        try:
            reserved_variables["known_backlog_md"] = _backlog_digest_for_prompt(backlog_path)
        except (OSError, UnicodeDecodeError) as exc:
            raise RuntimeError(f"unable to read backlog at {backlog_path}: {exc}") from exc
    # The global merge is a cross-lane step with no single lens, so criteria
    # chunks are matched by the merge template alone (lens=None); lens-scoped
    # chunks stay out of it while unscoped and merge-template-scoped chunks
    # append after the built-in merge content.
    criteria_md = assemble_criteria(
        discover_criteria_chunks(worktree),
        lens=None,
        template=merge_template_name,
    )
    prompt_text = render_template_with_defaults(
        catalog,
        merge_template_name,
        worktree=worktree,
        wave=wave,
        template_variables=template_variables,
        reserved_variables=reserved_variables,
        criteria=criteria_md,
    )
    prompt_file = job_dir / "prompt-global-merge.txt"
    prompt_file.write_text(prompt_text, encoding="utf-8")

    # The claude provider needs a stream sink and an explicit (empty) MCP config;
    # the codex provider needs neither. MCP is disabled by default (mcp_mode
    # "disable-all"), mirroring the per-kickoff merge lane so an unrelated MCP
    # entry cannot fail the merge; callers can pass mcp_mode/mcp_allow to open
    # the codex MCP allowlist escape hatch on machines that require it.
    stream_file = job_dir / "global-merge.stream.jsonl" if provider == "claude" else None
    claude_mcp_config: Path | None = None
    if provider == "claude":
        claude_mcp_config = job_dir / "global-merge-claude-empty-mcp.json"
        claude_mcp_config.write_text('{"mcpServers": {}}\n', encoding="utf-8")

    exit_file = job_dir / "global-merge.exit"
    log_file = job_dir / "global-merge.log"
    spec = LaneSpec(
        lane="global-merge",
        provider=provider,
        worktree=worktree,
        prompt_file=prompt_file,
        report_file=output_report_path,
        log_file=log_file,
        exit_file=exit_file,
        stream_file=stream_file,
        report_kind="merge",
    )
    lane_exit = run_lane(
        spec,
        codex_bin=codex_bin,
        codex_sandbox=codex_sandbox,
        claude_bin=claude_bin,
        mcp_mode=mcp_mode,
        mcp_allow=mcp_allow,
        claude_mcp_config=claude_mcp_config,
        timeout_sec=timeout_sec,
        claude_stream_max_bytes=claude_stream_max_bytes,
        no_growth_timeout_sec=no_growth_timeout_sec,
        claude_permission_mode=claude_permission_mode,
    )
    if lane_exit == 0:
        _append_review_models_section(output_report_path, job_dir, ["global-merge"])
        return 0
    print(
        f"global-merge failed (lane_exit={lane_exit}); inspect {exit_file} and {log_file}",
        file=sys.stderr,
    )
    return 1


def run_cleanup_review_worktrees(*, worktree: Path, remove: bool) -> int:
    """List, and optionally remove, stale auto-created review worktrees.

    Enumerates the worktrees that match the auto-review signature
    (:func:`_list_auto_review_worktrees`) and partitions them by liveness: a
    worktree whose liveness marker names a still-running process is ACTIVE -- a
    kickoff is using it right now -- and is always skipped (listed as active),
    never removed, so cleanup can never destroy a live lane's tree mid-run.
    Everything else (marker present but pid gone, or no/legacy marker) is a
    removal candidate: cleanup is an explicit maintenance command whose whole
    purpose is to clear leaked worktrees, and unmarked worktrees predate the
    marker scheme.

    In the default dry-run mode nothing is removed -- the caller sees exactly
    what would be affected. With ``remove=True`` each removal candidate is
    removed under the repo-scoped origin-git lock (so a concurrent kickoff's
    worktree add/remove cannot race the cleanup). Worktrees outside the
    auto-review scheme are never listed and never touched.

    Returns 0 on success (including the no-candidates and all-active cases). A
    successful run that leaves a candidate behind because git refused to remove
    it is reported and returns 1.
    """
    origin = worktree
    if not (origin / ".git").exists():
        print(f"cleanup-review-worktrees: not a git root/worktree: {origin}", file=sys.stderr)
        return 2

    try:
        wt_root = _resolve_worktree_root(origin)
    except ReviewConfigError as exc:
        # A stale/missing/future config_version (or otherwise unloadable current
        # config) is a hard error: fail with the migration message and exit 2
        # (matching kickoff) instead of enumerating the default root and
        # reporting "no stale auto review worktrees found" against the wrong
        # location.
        print(f"cleanup-review-worktrees: {exc}", file=sys.stderr)
        return 2

    candidates = _list_auto_review_worktrees(origin, wt_root=wt_root)
    if not candidates:
        print("no stale auto review worktrees found")
        return 0

    active: list[Path] = []
    removable: list[Path] = []
    for wt in candidates:
        if _worktree_liveness(wt) == "live":
            active.append(wt)
        else:
            removable.append(wt)

    for wt in active:
        print(f"- active (live kickoff, skipped): {wt}")

    if not removable:
        print(f"found {len(active)} auto review worktree(s), all active -- nothing to remove")
        return 0

    verb = "removing" if remove else "would remove"
    print(f"found {len(removable)} stale auto review worktree(s):")
    for wt in removable:
        print(f"- {verb}: {wt}")

    if not remove:
        print("(dry run -- pass --remove to delete these worktrees)")
        return 0

    leftover: list[Path] = []
    with _origin_git_lock(origin):
        for wt in removable:
            if not _remove_review_worktree(origin, wt):
                leftover.append(wt)

    removed_count = len(removable) - len(leftover)
    print(f"removed {removed_count} auto review worktree(s)")
    if leftover:
        for wt in leftover:
            print(f"failed to remove: {wt}", file=sys.stderr)
        return 1
    return 0


def run_status(*, wave: str, worktree: Path, output_root: Path | None = None) -> int:
    base = output_root if output_root is not None else worktree / "tmp"
    job_dir = base / "collaborations" / "jobs" / wave
    reviews_dir = base / "reviews"
    print(f"wave={wave}")
    print(f"worktree={worktree}")
    print(f"job_dir={job_dir}")
    for lane in ("codex", "claude", "merge"):
        report = reviews_dir / f"{wave}-{lane if lane != 'merge' else 'integrated'}.md"
        exit_file = job_dir / f"{lane}.exit"
        provider_exit_file = exit_file.with_suffix(".provider_exit")
        log_file = job_dir / f"{lane}.log"
        stream_file = job_dir / "claude.stream.jsonl" if lane == "claude" else None
        reason = classify_failure_reason(lane, report, exit_file, log_file, stream_file)
        status = status_for_reason(reason)
        exit_code = read_exit_code(exit_file)
        provider_exit = read_exit_code(provider_exit_file) if provider_exit_file.exists() else exit_code
        exit_display = "pending" if exit_code == "missing" else exit_code
        report_state = "ready" if report.exists() and report.stat().st_size > 0 else "missing_or_empty"
        log_bytes = log_file.stat().st_size if log_file.exists() else 0
        guard_state = mutation_guard_state(log_file)
        print(
            f"{lane}: status={status} exit={exit_display} report={report_state} "
            f"log_bytes={log_bytes} reason={reason} provider_exit={provider_exit} mutation_guard={guard_state}"
        )
    for provider in ("codex", "claude"):
        preflight_prefix = f"preflight-{provider}"
        report = job_dir / f"{preflight_prefix}.out"
        exit_file = job_dir / f"{preflight_prefix}.exit"
        provider_exit_file = exit_file.with_suffix(".provider_exit")
        log_file = job_dir / f"{preflight_prefix}.log"
        stream_file = (job_dir / f"{preflight_prefix}.stream.jsonl") if provider == "claude" else None
        if not any(path.exists() for path in (report, exit_file, log_file)):
            continue
        reason = classify_failure_reason(provider, report, exit_file, log_file, stream_file)
        status = status_for_reason(reason)
        exit_code = read_exit_code(exit_file)
        provider_exit = read_exit_code(provider_exit_file) if provider_exit_file.exists() else exit_code
        exit_display = "pending" if exit_code == "missing" else exit_code
        report_state = "ready" if report.exists() and report.stat().st_size > 0 else "missing_or_empty"
        log_bytes = log_file.stat().st_size if log_file.exists() else 0
        guard_state = mutation_guard_state(log_file)
        print(
            f"{preflight_prefix}: status={status} exit={exit_display} report={report_state} "
            f"log_bytes={log_bytes} reason={reason} provider_exit={provider_exit} mutation_guard={guard_state}"
        )
    return 0


def recommendation_for_reason(reason: str) -> str:
    mapping = {
        "success": "No action required.",
        "skipped": "Lane intentionally did not run (e.g., merge lane skipped in degraded single-lane path). No action required.",
        "in_progress": "Lane appears active; wait for exit marker and report artifact before diagnosing failure.",
        "missing_exit_marker_with_report": "Report is ready but exit marker is missing. Treat as incomplete run metadata and verify launcher/write permissions.",
        "no_exit_marker": "Lane likely did not launch correctly. Relaunch lane with explicit absolute paths and simple quoting.",
        "lane_timeout": "Lane exceeded configured timeout. Increase '--lane-timeout-sec' or narrow review scope.",
        "lane_stalled_no_output": "Lane stopped producing output. Narrow scope or increase timeout before retrying.",
        "stream_limit_exceeded": "Claude stream exceeded cap. Increase '--claude-stream-max-bytes' or reduce stream verbosity/scope.",
        "mcp_failure": "Retry with MCP disabled ('--mcp-mode disable-all') and verify auth/config health.",
        "mcp_discovery_failed": "MCP server discovery failed in constrained mode; verify codex MCP config/listing and retry.",
        "lane_config_error": "Lane configuration failed before execution. Inspect launch arguments and generated artifact paths.",
        "cli_missing_or_bad_path": "Verify 'codex'/'claude' binary path and executable permissions.",
        "lane_launch_os_error": "Lane launch hit an OS-level error (not missing CLI). Check permissions, cwd, and artifact paths.",
        "permission_mode_unavailable": "Auto mode was requested but the Claude session ran in another mode. Rerun with '--claude-permission-mode bypass', or make auto mode available for this plan, model or policy.",
        "lane_runtime_error": "Lane hit an unexpected runtime error. Inspect lane log tail and rerun.",
        "no_result_event": "Claude stream did not emit result. Inspect stream tail and rerun with bounded scope.",
        "result_extraction_failed": "Result event exists but extraction failed. Inspect stream JSON validity.",
        "missing_report": "Lane exited but no report. Inspect final log lines and provider output capture settings.",
        "report_contract_failed": "Lane report failed contract validation. Inspect headings/required fields.",
        "worktree_modified": "Worktree state changed during lane run. Re-run in isolated worktree and inspect git diff.",
        "unknown_failure": "Failure reason was unknown. Inspect lane log tail, stream artifacts, and retry with narrower scope.",
    }
    return mapping.get(reason, "Inspect lane log tail and rerun with increased diagnostics.")


def run_debug(*, wave: str, worktree: Path, lane: str | None, output_root: Path | None = None) -> int:
    base = output_root if output_root is not None else worktree / "tmp"
    job_dir = base / "collaborations" / "jobs" / wave
    reviews_dir = base / "reviews"

    def emit_lane(target_lane: str) -> None:
        report = reviews_dir / f"{wave}-{target_lane if target_lane != 'merge' else 'integrated'}.md"
        exit_file = job_dir / f"{target_lane}.exit"
        provider_exit_file = exit_file.with_suffix(".provider_exit")
        log_file = job_dir / f"{target_lane}.log"
        stream_file = job_dir / "claude.stream.jsonl" if target_lane == "claude" else None
        reason = classify_failure_reason(target_lane, report, exit_file, log_file, stream_file)
        exit_code = read_exit_code(exit_file)
        provider_exit = read_exit_code(provider_exit_file) if provider_exit_file.exists() else exit_code
        report_state = "ready" if report.exists() and report.stat().st_size > 0 else "missing_or_empty"
        log_bytes = log_file.stat().st_size if log_file.exists() else 0
        guard_state = mutation_guard_state(log_file)
        print(
            f"lane={target_lane} exit={exit_code} provider_exit={provider_exit} "
            f"report={report_state} log_bytes={log_bytes} reason={reason} mutation_guard={guard_state}"
        )
        print(f"recommendation={recommendation_for_reason(reason)}")
        if log_file.exists():
            print("log_tail:")
            tail = _read_log_tail(log_file, max_lines=5)
            for line in tail:
                print(f"  {line}")
        if stream_file and stream_file.exists():
            print(f"claude_stream_bytes={stream_file.stat().st_size}")

        preflight_prefix = f"preflight-{target_lane}"
        pre_report = job_dir / f"{preflight_prefix}.out"
        pre_exit_file = job_dir / f"{preflight_prefix}.exit"
        pre_provider_exit_file = pre_exit_file.with_suffix(".provider_exit")
        pre_log_file = job_dir / f"{preflight_prefix}.log"
        pre_stream_file = (job_dir / f"{preflight_prefix}.stream.jsonl") if target_lane == "claude" else None
        if any(path.exists() for path in (pre_report, pre_exit_file, pre_log_file)):
            pre_reason = classify_failure_reason(target_lane, pre_report, pre_exit_file, pre_log_file, pre_stream_file)
            pre_exit_code = read_exit_code(pre_exit_file)
            pre_provider_exit = (
                read_exit_code(pre_provider_exit_file) if pre_provider_exit_file.exists() else pre_exit_code
            )
            pre_report_state = "ready" if pre_report.exists() and pre_report.stat().st_size > 0 else "missing_or_empty"
            pre_log_bytes = pre_log_file.stat().st_size if pre_log_file.exists() else 0
            pre_guard_state = mutation_guard_state(pre_log_file)
            print(
                f"lane={preflight_prefix} exit={pre_exit_code} provider_exit={pre_provider_exit} "
                f"report={pre_report_state} log_bytes={pre_log_bytes} reason={pre_reason} "
                f"mutation_guard={pre_guard_state}"
            )
            print(f"recommendation={recommendation_for_reason(pre_reason)}")
            if pre_log_file.exists():
                print("preflight_log_tail:")
                pre_tail = _read_log_tail(pre_log_file, max_lines=5)
                for line in pre_tail:
                    print(f"  {line}")
            if pre_stream_file and pre_stream_file.exists():
                print(f"preflight_claude_stream_bytes={pre_stream_file.stat().st_size}")

    if lane:
        emit_lane(lane)
    else:
        for target in ("codex", "claude", "merge"):
            emit_lane(target)
    return 0
