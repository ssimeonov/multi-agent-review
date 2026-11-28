"""Provider lane execution primitives."""

from __future__ import annotations

import json
import errno
import os
import re
import signal
import subprocess
import time
import tomllib
import traceback
import hashlib
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Sequence

from .contracts import validate_report_contract_with_reason
from .lane_models import (
    LaneModel,
    LaneModelError,
    claude_cli_args,
    codex_cli_args,
    codex_config_path,
    select_lane_model,
    selection_log_line,
)


class LaneConfigError(RuntimeError):
    """Lane setup/configuration error."""


class LaneMcpDiscoveryError(LaneConfigError):
    """MCP discovery/configuration error."""


SERVER_NAME_RE = re.compile(r"^[A-Za-z0-9_-]+$")
INVALID_SERVER_NAME_RE = re.compile(r"[\x00-\x1f\x7f]")
UNSAFE_TOML_SERVER_NAME_RE = re.compile(r"[.=\[\]#]")
MAX_INLINE_PROMPT_BYTES = 120_000

# Codex plugins contribute MCP servers that config.toml does not declare. An
# `mcp_servers.<name>.enabled=false` override for one of those creates a table
# with no transport, and codex refuses to start ("invalid transport"). Turning
# the plugin system off keeps those servers out of a disable-all lane, so it
# never has to name them. This is a -c override and not `--disable plugins`
# because `--disable` exits non-zero on a feature the CLI does not know, while
# -c passes it through, so a codex without this feature still runs.
CODEX_PLUGINS_OFF_ARGS: tuple[str, ...] = ("-c", "features.plugins=false")

# Minimal env allowlist for Codex lane processes, so they do not inherit the
# environment of whichever project or shell launched the review.
_CODEX_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH", "HOME", "USER", "LANG", "TERM", "TMPDIR",
    "CODEX_HOME", "OPENAI_API_KEY",
)

# Denylist for Claude subprocesses.  Claude needs more env context than
# Codex (http_proxy for API access, etc.), so we strip the known-bad vars.
_CLAUDE_ENV_STRIP_KEYS: frozenset[str] = frozenset({
    "CLAUDECODE",
    "SANDBOX_RUNTIME",
    "CLAUDE_CODE_TMPDIR",
    "CLAUDE_CODE_ENTRYPOINT",
    "no_proxy",
})
# How a Claude lane may act. A lane reads code under review, which is untrusted
# content, and nobody is there to answer a permission prompt.
#
# "auto": Claude Code's auto mode. The user's deny rules, hooks and sandbox apply
# as in their own sessions, and a classifier reviews each action they do not
# settle. `--permission-prompts none` denies anything that would still wait on a
# person, so a lane never stalls on a prompt. The lane gets only the tools a
# reviewer needs (built-in tools; MCP tools from an explicit --claude-mcp-config
# stay available). It has no Edit or Write tool, but Bash can still change files:
# auto mode reviews those commands and the mutation guard catches tracked changes.
# The session is saved under a known id, so its transcript can be read afterwards.
# If auto mode is unavailable, Claude Code starts in Manual mode; run_lane reads
# the mode the session entered and fails the lane. Needs Claude Code 2.1.323 or
# later.
#
# Settings: claude -p skips the workspace trust prompt, and the lane runs in the
# reviewed tree, so that tree's .claude/settings*.json would configure its own
# review: run hooks on the Mac, add allow rules, loosen the sandbox. Even its
# deny rules are unsafe to keep: they could hide the tree's own files from the
# reviewer. Auto-mode lanes therefore load user settings only. That also keeps
# the tree's CLAUDE.md and .claude/rules out of the lane's context; the review
# templates tell lanes to read them as reviewed content instead.
# Bypass keeps the earlier user,project launch, hooks included.
#
# "bypass": the launch before auto mode, kept so the two can be compared, and as
# a fallback. Permission checks are skipped: hooks still run, and the session is
# not saved.
CLAUDE_PERMISSION_MODES: tuple[str, ...] = ("auto", "bypass")
DEFAULT_CLAUDE_PERMISSION_MODE = "auto"
CLAUDE_REVIEW_TOOLS = "Read,Grep,Glob,Bash"

WATCHDOG_TIMEOUT_SENTINEL = 9124
WATCHDOG_STREAM_LIMIT_SENTINEL = 9125
WATCHDOG_STALLED_SENTINEL = 9126
WATCHDOG_RUNTIME_ERROR_SENTINEL = 9023


@dataclass(frozen=True)
class LaneSpec:
    lane: str
    provider: str
    worktree: Path
    prompt_file: Path
    report_file: Path
    log_file: Path
    exit_file: Path
    stream_file: Path | None = None
    report_kind: str = "review"
    extra_fingerprint_ignores: tuple[Path, ...] = ()


def _ensure_parent(path: Path) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)


def _append_log_best_effort(path: Path, message: str) -> None:
    try:
        _ensure_parent(path)
        with path.open("a", encoding="utf-8") as handle:
            handle.write(message)
    except OSError:
        return


def _write_exit_best_effort(path: Path, exit_code: int) -> None:
    try:
        _ensure_parent(path)
        path.write_text(f"{exit_code}\n", encoding="utf-8")
    except OSError:
        return


def _parse_trailing_json_payload(raw_stdout: str) -> object:
    raw = raw_stdout.strip()
    if not raw:
        raise LaneMcpDiscoveryError("codex mcp list --json did not produce JSON output")

    decoder = json.JSONDecoder()
    candidate_offsets = [idx for idx, ch in enumerate(raw) if ch in "[{"]
    for idx in reversed(candidate_offsets):
        # Ignore embedded JSON snippets that appear mid-log-line.
        line_start = raw.rfind("\n", 0, idx) + 1
        if raw[line_start:idx].strip():
            continue
        try:
            candidate, consumed = decoder.raw_decode(raw[idx:])
        except json.JSONDecodeError:
            continue
        if raw[idx + consumed :].strip():
            continue
        return candidate
    if not candidate_offsets:
        raise LaneMcpDiscoveryError("codex mcp list --json output did not contain JSON object/array markers")
    raise LaneMcpDiscoveryError("codex mcp list --json did not produce a parseable trailing JSON payload")


def _discover_codex_mcp_servers(
    codex_bin: str,
    worktree: Path,
    *,
    config_args: Sequence[str] = (),
    timeout_sec: float | None = None,
) -> list[str]:
    """Ask the codex CLI which MCP servers it can actually load.

    ``config_args`` are global codex flags placed before the ``mcp list``
    subcommand, so a caller can list servers under the config a lane will run
    with; the default lists everything codex loads. ``timeout_sec`` bounds the
    subprocess for callers that must not hang (doctor); the default of
    ``None`` waits indefinitely, preserving lane discovery behavior. Every
    failure mode -- including a timeout -- raises ``LaneMcpDiscoveryError``;
    the timeout message keeps the literal ``mcp list failed`` substring that
    classification's MCP_FAILURE_RE matches.
    """
    try:
        proc = subprocess.run(
            [codex_bin, *config_args, "mcp", "list", "--json"],
            cwd=str(worktree),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            check=False,
            timeout=timeout_sec,
        )
    except subprocess.TimeoutExpired as exc:
        raise LaneMcpDiscoveryError(
            f"codex mcp list failed (timed out after {timeout_sec}s)"
        ) from exc
    if proc.returncode != 0:
        raise LaneMcpDiscoveryError(f"codex mcp list failed (exit={proc.returncode})")

    payload = _parse_trailing_json_payload(proc.stdout)

    if isinstance(payload, dict):
        # Be tolerant of shape changes while requiring server names.
        if isinstance(payload.get("servers"), list):
            payload = payload["servers"]
        elif isinstance(payload.get("mcp_servers"), list):
            payload = payload["mcp_servers"]
        else:
            raise LaneMcpDiscoveryError("unrecognized JSON shape from codex mcp list --json")

    if not isinstance(payload, list):
        raise LaneMcpDiscoveryError("unrecognized JSON shape from codex mcp list --json")

    servers: list[str] = []
    for idx, item in enumerate(payload):
        name: str | None = None
        if isinstance(item, dict):
            raw_name = item.get("name")
            if isinstance(raw_name, str):
                name = raw_name
        elif isinstance(item, str):
            name = item
        else:
            raise LaneMcpDiscoveryError(
                f"unrecognized MCP server entry at index {idx}: expected object or string"
            )

        if not name or not name.strip():
            raise LaneMcpDiscoveryError(f"missing MCP server name at index {idx}")
        servers.append(name.strip())
    return sorted(set(servers))


def _discover_codex_mcp_servers_from_config() -> list[str]:
    # This must be the config codex itself reads: a server named here but absent
    # from the active config gets a transport-less enabled=false override.
    config_path = codex_config_path()
    if not config_path.exists():
        return []
    try:
        with config_path.open("rb") as handle:
            payload = tomllib.load(handle)
    except (OSError, tomllib.TOMLDecodeError):
        return []
    servers = payload.get("mcp_servers")
    if not isinstance(servers, dict):
        return []
    names = [str(name).strip() for name in servers.keys() if str(name).strip()]
    return sorted(set(names))


def _contains_csv_value(needle: str, csv: str) -> bool:
    values = {part.strip().lower() for part in csv.split(",") if part.strip()}
    return needle.lower() in values


def _codex_override_key(server: str) -> str:
    """Return a TOML-safe key for `codex -c mcp_servers.<key>.enabled=false`.

    Rules:
    - Reject control characters and TOML-structural characters (`.`, `=`, `[`, `]`, `#`).
    - Pass through plain `[A-Za-z0-9_-]+` names unquoted.
    - Otherwise emit a quoted TOML key with backslash/quote escaping.
    """
    if INVALID_SERVER_NAME_RE.search(server):
        raise LaneMcpDiscoveryError(
            f"MCP server name contains unsupported control characters for codex overrides: {server!r}"
        )
    if UNSAFE_TOML_SERVER_NAME_RE.search(server):
        raise LaneMcpDiscoveryError(
            f"MCP server name contains TOML-structural characters that are unsafe for codex -c overrides: {server!r}"
        )
    if SERVER_NAME_RE.fullmatch(server):
        return server
    escaped = server.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _build_codex_mcp_overrides(
    codex_bin: str,
    worktree: Path,
    mcp_mode: str,
    mcp_allow: str,
    *,
    timeout_sec: float | None = None,
) -> list[str]:
    """Return the codex ``-c`` args that apply *mcp_mode* to a lane.

    ``disable-all`` runs with the plugin system off and discovers under that
    same override, so plugin servers never reach an ``enabled=false`` override.
    The plugin override is emitted even when no servers remain: an empty list
    no longer means there are no plugins. ``timeout_sec`` is passed through to
    discovery for callers that must not hang (doctor).
    """
    if mcp_mode == "auto":
        # Auto mode starts permissive; fallback is decided by classifier.
        return []

    disable_all = mcp_mode == "disable-all"
    base_args = CODEX_PLUGINS_OFF_ARGS if disable_all else ()
    try:
        servers = _discover_codex_mcp_servers(
            codex_bin, worktree, config_args=base_args, timeout_sec=timeout_sec
        )
    except LaneMcpDiscoveryError as exc:
        if not disable_all:
            raise
        # config.toml only ever names declared servers, so this list is
        # already correct with plugins off.
        servers = _discover_codex_mcp_servers_from_config()
        if not servers:
            raise LaneMcpDiscoveryError(
                "codex mcp list failed and no mcp_servers fallback was found for disable-all mode"
            ) from exc
    if disable_all and not servers:
        config_servers = _discover_codex_mcp_servers_from_config()
        if config_servers:
            servers = config_servers

    overrides = list(base_args)
    for server in servers:
        key = _codex_override_key(server)
        disable = False
        if disable_all:
            disable = True
        elif mcp_mode == "allowlist":
            disable = not _contains_csv_value(server, mcp_allow)
        if disable:
            overrides.extend(["-c", f"mcp_servers.{key}.enabled=false"])
    return overrides


def _extract_claude_result(stream_file: Path, report_file: Path, *, log_file: Path | None = None) -> bool:
    if not stream_file.exists():
        return False
    result = ""
    saw_empty_result = False
    with stream_file.open("r", encoding="utf-8", errors="replace") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            try:
                obj = json.loads(line)
            except json.JSONDecodeError:
                continue
            if obj.get("type") == "result":
                raw_result = obj.get("result")
                if raw_result is None:
                    continue
                elif isinstance(raw_result, str):
                    if not raw_result:
                        saw_empty_result = True
                        continue
                    result = raw_result
                else:
                    result = json.dumps(raw_result, ensure_ascii=False)
    if not result and saw_empty_result and log_file is not None:
        _append_log_best_effort(
            log_file,
            "[launch_lane] encountered empty Claude result event; no non-empty result payload was emitted\n",
        )
    tmp_path = report_file.with_suffix(report_file.suffix + ".tmp")
    replaced = False
    try:
        tmp_path.write_text(result, encoding="utf-8")
        if tmp_path.stat().st_size > 0:
            tmp_path.replace(report_file)
            replaced = True
            return True
        return False
    finally:
        if not replaced:
            tmp_path.unlink(missing_ok=True)


def _terminate_process_group(proc: subprocess.Popen[bytes]) -> None:
    try:
        os.killpg(proc.pid, signal.SIGTERM)
    except (ProcessLookupError, OSError):
        return
    grace_deadline = time.monotonic() + 2
    while time.monotonic() < grace_deadline:
        if proc.poll() is not None:
            return
        time.sleep(0.1)
    if proc.poll() is not None:
        return
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (ProcessLookupError, OSError):
        return


def _effective_no_growth_timeout(timeout_sec: int, configured_no_growth_timeout_sec: int | None) -> int:
    if timeout_sec <= 0:
        return 0
    if configured_no_growth_timeout_sec is None:
        return max(60, timeout_sec // 2)
    return configured_no_growth_timeout_sec


def _tracked_worktree_fingerprint(worktree: Path, *, ignore_paths: Sequence[Path] | None = None) -> str | None:
    def run_git_bytes(args: Sequence[str]) -> bytes | None:
        proc = subprocess.run(
            ["git", "-C", str(worktree), *args],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=False,
            check=False,
        )
        if proc.returncode != 0:
            return None
        return proc.stdout

    def decode_null_terminated(raw: bytes) -> list[str]:
        decoded = raw.decode("utf-8", errors="surrogateescape")
        return [entry for entry in decoded.split("\0") if entry]

    def file_digest(path: Path) -> str:
        try:
            with path.open("rb") as handle:
                digest = hashlib.sha256()
                for chunk in iter(lambda: handle.read(65536), b""):
                    digest.update(chunk)
            return digest.hexdigest()
        except OSError:
            return "<missing>"

    def normalize_ignored_paths() -> tuple[str, ...]:
        if not ignore_paths:
            return ()
        root = worktree.resolve()
        rels: set[str] = set()
        for path in ignore_paths:
            try:
                rel = path.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
            if rel and rel != ".":
                rels.add(rel)
        return tuple(sorted(rels))

    def is_ignored(path: str, ignored: tuple[str, ...], *, include_tmp_untracked_rule: bool) -> bool:
        if include_tmp_untracked_rule and path.startswith("tmp/"):
            return True
        for rel in ignored:
            if path == rel or path.startswith(rel + "/"):
                return True
        return False

    ignored_paths_rel = normalize_ignored_paths()

    staged_raw = run_git_bytes(["diff", "--cached", "--name-only", "--diff-filter=ACMRD", "-z", "--"])
    unstaged_raw = run_git_bytes(["diff", "--name-only", "--diff-filter=ACMRD", "-z", "--"])
    untracked_raw = run_git_bytes(["ls-files", "--others", "--exclude-standard", "-z"])
    index_raw = run_git_bytes(["ls-files", "--stage", "-z"])
    if staged_raw is None or unstaged_raw is None or untracked_raw is None or index_raw is None:
        return None

    staged_paths = decode_null_terminated(staged_raw)
    unstaged_paths = decode_null_terminated(unstaged_raw)
    untracked_paths = decode_null_terminated(untracked_raw)

    index_identity_by_path: dict[str, str] = {}
    for entry in decode_null_terminated(index_raw):
        if "\t" not in entry:
            continue
        metadata, path = entry.split("\t", 1)
        parts = metadata.split()
        if len(parts) < 3:
            continue
        mode, object_id, stage = parts[0], parts[1], parts[2]
        index_identity_by_path[path] = f"{mode}:{object_id}:{stage}"

    snapshots: list[str] = []
    for path in sorted(staged_paths):
        if is_ignored(path, ignored_paths_rel, include_tmp_untracked_rule=False):
            continue
        snapshots.append(f"staged:{path}:{index_identity_by_path.get(path, '<deleted>')}")

    for path in sorted(unstaged_paths):
        if is_ignored(path, ignored_paths_rel, include_tmp_untracked_rule=False):
            continue
        snapshots.append(f"unstaged:{path}:{file_digest(worktree / path)}")

    for path in sorted(untracked_paths):
        if is_ignored(path, ignored_paths_rel, include_tmp_untracked_rule=True):
            continue
        snapshots.append(f"untracked:{path}:{file_digest(worktree / path)}")

    return "\n".join(snapshots)


def _run_command_with_watchdog(
    cmd: Sequence[str],
    cwd: Path,
    stdout_path: Path,
    stderr_path: Path,
    timeout_sec: int,
    stream_file: Path | None = None,
    stream_max_bytes: int = 0,
    progress_files: Sequence[Path] | None = None,
    no_growth_timeout_sec: int = 0,
    env: dict[str, str] | None = None,
) -> int:
    def safe_size(path: Path) -> int:
        try:
            return path.stat().st_size
        except OSError:
            return 0

    _ensure_parent(stdout_path)
    _ensure_parent(stderr_path)
    with stdout_path.open("ab") as stdout_handle, stderr_path.open("ab") as stderr_handle:
        # Lanes take their prompt as an argument and never read stdin. Inheriting the caller's
        # stdin hangs them when it is an open pipe that never closes (a background shell):
        # `codex exec` then waits for "additional input" until the watchdog stops it.
        proc = subprocess.Popen(
            list(cmd),
            cwd=str(cwd),
            stdin=subprocess.DEVNULL,
            stdout=stdout_handle,
            stderr=stderr_handle,
            start_new_session=True,
            env=env,
        )
        start = time.monotonic()
        last_growth: float | None = None
        timed_out = False
        stream_limited = False
        stalled = False
        size_map = {
            str(path): safe_size(path)
            for path in (progress_files or [])
        }

        try:
            while proc.poll() is None:
                if timeout_sec > 0 and (time.monotonic() - start) >= timeout_sec:
                    timed_out = True
                    break
                if stream_file and stream_max_bytes > 0 and safe_size(stream_file) >= stream_max_bytes:
                    stream_limited = True
                    break
                if progress_files and no_growth_timeout_sec > 0:
                    grew = False
                    for path in progress_files:
                        size = safe_size(path)
                        key = str(path)
                        prev = size_map.get(key, 0)
                        if size > prev:
                            grew = True
                        size_map[key] = size
                    if grew:
                        last_growth = time.monotonic()
                    elif (
                        last_growth is not None
                        and (time.monotonic() - last_growth) >= no_growth_timeout_sec
                    ) or (
                        last_growth is None
                        and (time.monotonic() - start) >= no_growth_timeout_sec
                    ):
                        stalled = True
                        break
                time.sleep(1)
        except Exception as exc:
            err_text = "[watchdog] unexpected runtime error: " + str(exc) + "\n" + traceback.format_exc()
            stderr_handle.write(err_text.encode("utf-8", errors="replace"))
            stderr_handle.flush()
            if proc.poll() is None:
                _terminate_process_group(proc)
                proc.wait()
            return WATCHDOG_RUNTIME_ERROR_SENTINEL

        if timed_out or stream_limited or stalled:
            _terminate_process_group(proc)
            proc.wait()
            if timed_out:
                return WATCHDOG_TIMEOUT_SENTINEL
            if stalled:
                return WATCHDOG_STALLED_SENTINEL
            return WATCHDOG_STREAM_LIMIT_SENTINEL

        return proc.wait()


def _build_codex_env() -> dict[str, str]:
    """Build the minimal allowlist env for Codex."""
    return {k: os.environ[k] for k in _CODEX_ENV_ALLOWLIST if k in os.environ}


def _build_claude_env() -> dict[str, str]:
    """Build env for Claude by stripping sandbox-hostile vars.

    Claude needs more env context than Codex (http_proxy for API access
    through the sandbox proxy, etc.), so we use a denylist approach.
    """
    env = {k: v for k, v in os.environ.items() if k not in _CLAUDE_ENV_STRIP_KEYS}
    env["TMPDIR"] = "/tmp"
    env.pop("TMPPREFIX", None)
    return env


def claude_permission_args(mode: str, session_id: str) -> list[str]:
    """Return the ``claude`` arguments that set how a lane may act (see CLAUDE_PERMISSION_MODES)."""
    if mode == "auto":
        return [
            "--permission-mode",
            "auto",
            "--permission-prompts",
            "none",
            "--tools",
            CLAUDE_REVIEW_TOOLS,
            "--session-id",
            session_id,
        ]
    if mode == "bypass":
        return ["--permission-mode", "bypassPermissions", "--no-session-persistence"]
    raise LaneConfigError(
        f"unknown claude permission mode {mode!r}; expected one of {', '.join(CLAUDE_PERMISSION_MODES)}"
    )


def _claude_settings_args(mode: str, spec: LaneSpec) -> list[str]:
    """Which settings a Claude lane loads; see the note above CLAUDE_PERMISSION_MODES."""
    if mode != "auto":
        return ["--setting-sources", "user,project"]
    _append_log_best_effort(
        spec.log_file,
        "[launch_lane] settings: user only; the reviewed tree's project and local settings "
        "(hooks, permission rules, sandbox, env) and its CLAUDE.md are not loaded\n",
    )
    return ["--setting-sources", "user"]


def _claude_permission_log_line(mode: str, session_id: str) -> str:
    # The requested mode only. The mode the session entered is logged after the run, from the
    # stream's init event, because Claude Code starts in Manual mode when auto mode is
    # unavailable.
    if mode == "auto":
        return (
            f"[launch_lane] claude permission mode requested=auto session_id={session_id} "
            "(transcript saved under this id unless the host turns transcripts off)\n"
        )
    return "[launch_lane] claude permission mode requested=bypass (permission checks skipped, hooks still run, no transcript)\n"


# The lane exit code when auto mode was requested and the session ran in another mode.
CLAUDE_PERMISSION_MODE_UNAVAILABLE_EXIT = 28


def _claude_session_permission_mode(stream_file: Path) -> str | None:
    """The permission mode the stream's init event reports, or None when there is none."""
    try:
        with stream_file.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"init"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "system" and obj.get("subtype") == "init":
                    mode = obj.get("permissionMode")
                    return mode if isinstance(mode, str) else None
    except OSError:
        return None
    return None


def _claude_permission_denials(stream_file: Path) -> int | None:
    """Count the denials the last result event reports, or None when there is no result event."""
    count: int | None = None
    try:
        with stream_file.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"permission_denials"' not in line:
                    continue
                try:
                    obj = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if obj.get("type") == "result" and isinstance(obj.get("permission_denials"), list):
                    count = len(obj["permission_denials"])
    except OSError:
        return None
    return count


def _select_and_log_lane_model(spec: LaneSpec, codex_bin: str) -> LaneModel:
    """Choose the lane's model and record the choice at the top of its log."""
    try:
        lane_model = select_lane_model(
            spec.provider,
            worktree=spec.worktree,
            codex_bin=codex_bin,
            codex_env=_build_codex_env(),
        )
    except LaneModelError as exc:
        raise LaneConfigError(str(exc)) from exc
    _append_log_best_effort(spec.log_file, selection_log_line(lane_model))
    return lane_model


def run_lane(
    spec: LaneSpec,
    *,
    codex_bin: str,
    codex_sandbox: str,
    claude_bin: str,
    mcp_mode: str,
    mcp_allow: str,
    claude_mcp_config: Path | None,
    timeout_sec: int,
    claude_stream_max_bytes: int,
    no_growth_timeout_sec: int | None = None,
    claude_permission_mode: str = DEFAULT_CLAUDE_PERMISSION_MODE,
) -> int:
    """Run one lane and return normalized exit code."""
    provider_exit_sidecar = spec.exit_file.with_suffix(".provider_exit")
    try:
        _ensure_parent(spec.report_file)
        _ensure_parent(spec.log_file)
        _ensure_parent(spec.exit_file)
        spec.report_file.unlink(missing_ok=True)
        spec.report_file.with_suffix(spec.report_file.suffix + ".tmp").unlink(missing_ok=True)
        spec.log_file.unlink(missing_ok=True)
        spec.exit_file.unlink(missing_ok=True)
        provider_exit_sidecar.unlink(missing_ok=True)
        if spec.stream_file:
            _ensure_parent(spec.stream_file)
            spec.stream_file.unlink(missing_ok=True)
    except OSError as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] pre-run artifact setup failed: {exc}\n")
        _write_exit_best_effort(spec.exit_file, 24)
        return 24

    try:
        prompt = spec.prompt_file.read_text(encoding="utf-8")
    except (OSError, UnicodeError) as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] prompt read failed: {exc}\n")
        _write_exit_best_effort(spec.exit_file, 21)
        return 21
    prompt_bytes = len(prompt.encode("utf-8"))
    if prompt_bytes > MAX_INLINE_PROMPT_BYTES:
        with spec.log_file.open("a", encoding="utf-8") as handle:
            handle.write(
                "[launch_lane] prompt is too large for inline CLI argument "
                f"({prompt_bytes} bytes > {MAX_INLINE_PROMPT_BYTES}); reduce scope or changed-files list\n"
            )
        spec.exit_file.write_text("21\n", encoding="utf-8")
        return 21

    fingerprint_ignores = [
        spec.report_file,
        spec.log_file,
        spec.exit_file,
        provider_exit_sidecar,
    ]
    if spec.stream_file is not None:
        fingerprint_ignores.append(spec.stream_file)
    fingerprint_ignores.extend(spec.extra_fingerprint_ignores)
    tracked_state_before = _tracked_worktree_fingerprint(spec.worktree, ignore_paths=fingerprint_ignores)
    if tracked_state_before is None:
        with spec.log_file.open("a", encoding="utf-8") as handle:
            handle.write(
                "[launch_lane] worktree fingerprint unavailable; mutation detection guard is disabled for this run\n"
            )

    claude_result_extracted = False
    watchdog_event = False
    try:
        if spec.provider == "codex":
            lane_model = _select_and_log_lane_model(spec, codex_bin)
            cmd = [
                codex_bin,
                "exec",
                prompt,
                "--sandbox",
                codex_sandbox,
                "--skip-git-repo-check",
                "-C",
                str(spec.worktree),
                "--output-last-message",
                str(spec.report_file),
                *codex_cli_args(lane_model),
            ]
            overrides = _build_codex_mcp_overrides(codex_bin, spec.worktree, mcp_mode, mcp_allow)
            cmd.extend(overrides)
            codex_env = _build_codex_env()
            effective_no_growth_timeout_sec = _effective_no_growth_timeout(timeout_sec, no_growth_timeout_sec)
            exit_code = _run_command_with_watchdog(
                cmd,
                cwd=spec.worktree,
                stdout_path=spec.log_file,
                stderr_path=spec.log_file,
                timeout_sec=timeout_sec,
                progress_files=[spec.log_file],
                no_growth_timeout_sec=effective_no_growth_timeout_sec,
                env=codex_env,
            )
            watchdog_event = exit_code in {
                WATCHDOG_RUNTIME_ERROR_SENTINEL,
                WATCHDOG_TIMEOUT_SENTINEL,
                WATCHDOG_STREAM_LIMIT_SENTINEL,
                WATCHDOG_STALLED_SENTINEL,
            }
            if watchdog_event:
                exit_code = {
                    WATCHDOG_RUNTIME_ERROR_SENTINEL: 23,
                    WATCHDOG_TIMEOUT_SENTINEL: 124,
                    WATCHDOG_STREAM_LIMIT_SENTINEL: 125,
                    WATCHDOG_STALLED_SENTINEL: 126,
                }[exit_code]
        elif spec.provider == "claude":
            if not spec.stream_file:
                raise LaneConfigError("claude provider requires stream_file")
            if claude_mcp_config is None:
                raise LaneConfigError("claude provider requires claude_mcp_config")
            if mcp_mode != "disable-all" or mcp_allow.strip():
                raise LaneConfigError(
                    "claude provider requires mcp_mode=disable-all and empty mcp_allow; "
                    "use claude_mcp_config for MCP control"
                )
            session_id = str(uuid.uuid4())
            permission_args = claude_permission_args(claude_permission_mode, session_id)
            lane_model = _select_and_log_lane_model(spec, codex_bin)
            _append_log_best_effort(spec.log_file, _claude_permission_log_line(claude_permission_mode, session_id))
            cmd = [
                claude_bin,
                "-p",
                prompt,
                *permission_args,
                *_claude_settings_args(claude_permission_mode, spec),
                "--output-format",
                "stream-json",
                "--include-partial-messages",
                "--verbose",
                "--strict-mcp-config",
                "--mcp-config",
                str(claude_mcp_config),
                *claude_cli_args(lane_model),
            ]
            claude_env = _build_claude_env()
            effective_no_growth_timeout_sec = _effective_no_growth_timeout(timeout_sec, no_growth_timeout_sec)
            exit_code = _run_command_with_watchdog(
                cmd,
                cwd=spec.worktree,
                stdout_path=spec.stream_file,
                stderr_path=spec.log_file,
                timeout_sec=timeout_sec,
                stream_file=spec.stream_file,
                stream_max_bytes=claude_stream_max_bytes,
                progress_files=[spec.stream_file, spec.log_file],
                no_growth_timeout_sec=effective_no_growth_timeout_sec,
                env=claude_env,
            )
            watchdog_event = exit_code in {
                WATCHDOG_RUNTIME_ERROR_SENTINEL,
                WATCHDOG_TIMEOUT_SENTINEL,
                WATCHDOG_STREAM_LIMIT_SENTINEL,
                WATCHDOG_STALLED_SENTINEL,
            }
            if watchdog_event:
                exit_code = {
                    WATCHDOG_RUNTIME_ERROR_SENTINEL: 23,
                    WATCHDOG_TIMEOUT_SENTINEL: 124,
                    WATCHDOG_STREAM_LIMIT_SENTINEL: 125,
                    WATCHDOG_STALLED_SENTINEL: 126,
                }[exit_code]
            denials = _claude_permission_denials(spec.stream_file)
            if denials is not None:
                _append_log_best_effort(spec.log_file, f"[launch_lane] claude permission denials: {denials}\n")
            session_mode = _claude_session_permission_mode(spec.stream_file)
            if session_mode is not None:
                _append_log_best_effort(spec.log_file, f"[launch_lane] claude session permission mode={session_mode}\n")
            if claude_permission_mode == "auto" and session_mode is not None and session_mode != "auto":
                # Without auto mode, --permission-prompts none denies every action that would
                # ask, so the lane could read code but not run checks, and its report would
                # look like a full review. Fail it instead.
                _append_log_best_effort(
                    spec.log_file,
                    f"[launch_lane] auto mode was requested but the session ran in {session_mode} mode, "
                    "so actions that need a check were denied unreviewed. Auto mode may be off for this "
                    "plan, model or policy. Rerun with --claude-permission-mode bypass, or make auto "
                    "mode available.\n",
                )
                _write_exit_best_effort(spec.exit_file, CLAUDE_PERMISSION_MODE_UNAVAILABLE_EXIT)
                return CLAUDE_PERMISSION_MODE_UNAVAILABLE_EXIT
            if not (watchdog_event and exit_code == 23):
                claude_result_extracted = _extract_claude_result(
                    spec.stream_file,
                    spec.report_file,
                    log_file=spec.log_file,
                )
                if exit_code not in (124, 125, 126) and not claude_result_extracted:
                    provider_exit_sidecar.write_text(f"{exit_code}\n", encoding="utf-8")
                    exit_code = 10
        else:
            raise LaneConfigError(f"unsupported provider: {spec.provider}")
    except LaneMcpDiscoveryError as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] {exc}\n")
        _write_exit_best_effort(spec.exit_file, 20)
        return 20
    except LaneConfigError as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] {exc}\n")
        _write_exit_best_effort(spec.exit_file, 21)
        return 21
    except OSError as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] subprocess launch failed: {exc}\n")
        if exc.errno == errno.E2BIG:
            _append_log_best_effort(spec.log_file, "[launch_lane] argument list too long; reduce prompt size or file scope\n")
            _write_exit_best_effort(spec.exit_file, 21)
            return 21
        if exc.errno in (errno.ENOENT, errno.EACCES, errno.EPERM):
            _write_exit_best_effort(spec.exit_file, 22)
            return 22
        _write_exit_best_effort(spec.exit_file, 24)
        return 24
    except Exception as exc:
        _append_log_best_effort(spec.log_file, f"[launch_lane] unexpected runtime error: {exc}\n")
        _write_exit_best_effort(spec.exit_file, 23)
        return 23

    if watchdog_event:
        codex_report_available = False
        if spec.provider == "codex" and spec.report_file.exists():
            try:
                codex_report_available = spec.report_file.stat().st_size > 0
            except OSError:
                codex_report_available = False
        salvage_timeout_result = (
            exit_code in (124, 125, 126)
            and (
                (spec.provider == "claude" and claude_result_extracted)
                or codex_report_available
            )
        )
        if salvage_timeout_result:
            with spec.log_file.open("a", encoding="utf-8") as handle:
                if spec.provider == "claude":
                    handle.write(
                        "[launch_lane] watchdog exit had extractable Claude result; validating recovered report\n"
                    )
                else:
                    handle.write(
                        "[launch_lane] watchdog exit had recoverable Codex report; validating recovered report\n"
                    )
        else:
            if exit_code == 23:
                with spec.log_file.open("a", encoding="utf-8") as handle:
                    handle.write("[launch_lane] watchdog/runtime error detected; see prior [watchdog] log lines\n")
            spec.exit_file.write_text(f"{exit_code}\n", encoding="utf-8")
            return exit_code

    if tracked_state_before is not None:
        tracked_state_after = _tracked_worktree_fingerprint(spec.worktree, ignore_paths=fingerprint_ignores)
        if tracked_state_after is None:
            with spec.log_file.open("a", encoding="utf-8") as handle:
                handle.write(
                    "[launch_lane] worktree fingerprint unavailable; mutation detection guard is disabled for this run (post-run snapshot failed)\n"
                )
        elif tracked_state_after != tracked_state_before:
            spec.exit_file.write_text("127\n", encoding="utf-8")
            with spec.log_file.open("a", encoding="utf-8") as handle:
                handle.write("[launch_lane] worktree changes detected during lane execution\n")
            return 127

    if not spec.report_file.exists() or spec.report_file.stat().st_size == 0:
        spec.exit_file.write_text("10\n", encoding="utf-8")
        with spec.log_file.open("a", encoding="utf-8") as handle:
            handle.write(f"Expected report file is missing or empty: {spec.report_file}\n")
        return 10

    valid_report, validation_reason = validate_report_contract_with_reason(spec.report_file, spec.report_kind)
    if not valid_report:
        spec.exit_file.write_text("11\n", encoding="utf-8")
        with spec.log_file.open("a", encoding="utf-8") as handle:
            handle.write(f"Report contract validation failed ({validation_reason}): {spec.report_file}\n")
        return 11

    if exit_code != 0:
        with spec.log_file.open("a", encoding="utf-8") as handle:
            if watchdog_event and spec.provider == "claude":
                handle.write(
                    f"[launch_lane] watchdog terminated lane with code {exit_code}; report was recovered and validated; normalizing to success\n"
                )
                provider_exit_sidecar.write_text(f"watchdog:{exit_code}\n", encoding="utf-8")
            else:
                handle.write(
                    f"[launch_lane] provider exited with code {exit_code} but report validated; normalizing to success\n"
                )
                provider_exit_sidecar.write_text(f"{exit_code}\n", encoding="utf-8")
    spec.exit_file.write_text("0\n", encoding="utf-8")
    return 0
