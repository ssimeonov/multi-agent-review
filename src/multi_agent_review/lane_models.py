"""Which model and effort each review lane runs, and the record of what ran.

Reviews should run each vendor's current top model without anyone editing this
repo when a new one ships, so nothing here names a model version:

- Claude lanes ask the CLI for its latest-Opus alias, which the CLI keeps current.
- Codex has no such alias, so Codex lanes ask the CLI for its model catalog and
  take the model the catalog ranks first.

A repo can replace either choice through the ``models`` key of its config.

What a lane asked for is not always what ran: an alias resolves inside the CLI,
and a lane may leave the choice to CLI config. The record of a run therefore
prefers what the provider itself reported over what was requested.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import tomllib
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Literal

from .config import ReviewConfigError, load_review_config

CLAUDE_LATEST_ALIAS = "opus"
"""Claude CLI alias for the latest model of the tier reviews run on."""

LANE_EFFORT = "xhigh"
"""Default effort for every lane: high, but below each CLI's maximum tiers."""

CODEX_CATALOG_TIMEOUT_SEC = 30
"""Bound on the catalog lookup, which runs before the lane watchdog starts."""

SELECTION_LOG_PREFIX = "[launch_lane] model_selection "
"""Marks the log line that records a lane's choice, read back after the run."""

ModelSource = Literal["latest", "override", "cli-config"]

_SOURCE_LABELS: dict[str, str] = {
    "latest": "latest",
    "override": "repo override",
    "cli-config": "CLI config",
}

_OVERRIDE_PROVIDERS = frozenset({"claude", "codex"})
_OVERRIDE_FIELDS = frozenset({"model", "effort"})

# These values reach a CLI as arguments, and effort also lands inside a TOML
# string. The leading character rule stops a value being read as a flag.
_CLI_VALUE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$")

_LOG_HEAD_CHARS = 16384
_CODEX_HEADER_END = "\nuser\n"
_CODEX_MODEL_RE = re.compile(r"^model: (\S+)$", re.MULTILINE)
_CODEX_EFFORT_RE = re.compile(r"^reasoning effort: (\S+)$", re.MULTILINE)


class LaneModelError(RuntimeError):
    """A repo's model configuration cannot be applied."""


@dataclass(frozen=True)
class LaneModel:
    """A lane's model and effort, and how they were chosen.

    ``None`` for ``model`` or ``effort`` means no flag is passed, so the CLI's
    own configuration decides. ``note`` explains a fallback from the latest
    model, for the reader of the review.
    """

    model: str | None
    effort: str | None
    source: ModelSource
    note: str | None = None


def select_lane_model(
    provider: str,
    *,
    worktree: Path,
    codex_bin: str = "codex",
    codex_env: dict[str, str] | None = None,
) -> LaneModel:
    """Return the model and effort a *provider* lane should launch with."""
    override = _repo_override(worktree, provider)
    effort = override.get("effort", LANE_EFFORT)
    if "model" in override:
        model = override["model"]
        return LaneModel(model=model, effort=effort, source="override" if model else "cli-config")
    if provider == "claude":
        return LaneModel(model=CLAUDE_LATEST_ALIAS, effort=effort, source="latest")
    model, note = _latest_codex_model(codex_bin, worktree, codex_env, effort)
    return LaneModel(model=model, effort=effort, source="latest" if model else "cli-config", note=note)


def claude_cli_args(lane_model: LaneModel) -> list[str]:
    """Return the ``claude`` arguments that apply *lane_model*."""
    args: list[str] = []
    if lane_model.model:
        args += ["--model", lane_model.model]
    if lane_model.effort:
        args += ["--effort", lane_model.effort]
    return args


def codex_cli_args(lane_model: LaneModel) -> list[str]:
    """Return the ``codex exec`` arguments that apply *lane_model*."""
    args: list[str] = []
    if lane_model.model:
        args += ["--model", lane_model.model]
    if lane_model.effort:
        args += ["-c", f'model_reasoning_effort="{lane_model.effort}"']
    return args


def selection_log_line(lane_model: LaneModel) -> str:
    """Render *lane_model* as the log line :func:`read_lane_model` reads back."""
    return f"{SELECTION_LOG_PREFIX}{json.dumps(asdict(lane_model), sort_keys=True)}\n"


def read_lane_model(log_file: Path, stream_file: Path | None = None) -> LaneModel | None:
    """Return what a lane ran on, or ``None`` if the lane never selected a model.

    Claude lanes report through *stream_file*; Codex lanes print a header to
    *log_file*. Claude does not report its effort, so that stays as requested.
    """
    head = _read_head(log_file)
    selected = _selection_from_log(head)
    if selected is None:
        return None
    if stream_file is not None and stream_file.exists():
        observed_model, observed_effort = _claude_reported_model(stream_file), None
    else:
        observed_model, observed_effort = _codex_reported_model(head)
    return LaneModel(
        model=observed_model or selected.model,
        effort=observed_effort or selected.effort,
        source=selected.source,
        note=selected.note,
    )


def describe_lane_model(lane_model: LaneModel) -> str:
    """Render *lane_model* as one human-readable phrase."""
    model = lane_model.model or "CLI-configured model"
    effort = f"effort {lane_model.effort}" if lane_model.effort else "CLI-configured effort"
    text = f"{model}, {effort} ({_SOURCE_LABELS[lane_model.source]})"
    return f"{text}: {lane_model.note}" if lane_model.note else text


def format_models_section(models: dict[str, LaneModel]) -> str:
    """Render the report section naming the model behind each lane in *models*."""
    lines = ["## Review Models", ""]
    lines += [f"- {lane}: {describe_lane_model(lane_model)}" for lane, lane_model in models.items()]
    return "\n".join(lines) + "\n"


def _repo_override(worktree: Path, provider: str) -> dict[str, str | None]:
    """Return the validated ``models.<provider>`` entry of the repo config.

    A key that is present overrides the automatic choice, including with
    ``null``, which hands that setting back to the CLI. Mistakes raise instead
    of being ignored, because a typo would otherwise run the wrong model while
    looking configured.
    """
    try:
        loaded = load_review_config(worktree, on_legacy=None)
    except ReviewConfigError as exc:
        raise LaneModelError(str(exc)) from exc
    models = loaded.data.get("models") if loaded else None
    if models is None:
        return {}
    if not isinstance(models, dict):
        raise LaneModelError("config key 'models' must be an object")
    public = {key: value for key, value in models.items() if not key.startswith("_")}
    unknown = sorted(set(public) - _OVERRIDE_PROVIDERS)
    if unknown:
        raise LaneModelError(f"config key 'models' has unknown providers: {', '.join(unknown)}")
    entry = public.get(provider)
    if entry is None:
        return {}
    if not isinstance(entry, dict):
        raise LaneModelError(f"config key 'models.{provider}' must be an object")
    unknown = sorted(set(entry) - _OVERRIDE_FIELDS)
    if unknown:
        raise LaneModelError(f"config key 'models.{provider}' has unknown fields: {', '.join(unknown)}")
    for field, value in entry.items():
        if value is not None and not (isinstance(value, str) and _CLI_VALUE_RE.match(value)):
            raise LaneModelError(f"config key 'models.{provider}.{field}' has an invalid value: {value!r}")
    return entry


def _latest_codex_model(
    codex_bin: str,
    worktree: Path,
    env: dict[str, str] | None,
    effort: str | None,
) -> tuple[str | None, str | None]:
    """Return ``(model, None)``, or ``(None, why)`` when CLI config should decide.

    A catalog that does not list the configured model is behind that config,
    or the model comes from another provider. Either way the catalog's first
    choice is no improvement, and could be a downgrade, so it is not used.
    """
    catalog = _codex_catalog(codex_bin, worktree, env)
    if catalog is None:
        return None, "the codex model catalog is unavailable"
    configured = _configured_codex_model()
    if configured and not any(entry.get("slug") == configured for entry in catalog):
        return None, (
            f"the codex model catalog does not list the configured model {configured}; "
            "upgrade the codex CLI if the catalog is out of date"
        )
    eligible = [entry for entry in catalog if _is_eligible(entry, effort)]
    if not eligible:
        return None, "the codex model catalog offers no suitable model"
    return min(eligible, key=lambda entry: entry["priority"])["slug"], None


def _is_eligible(entry: dict, effort: str | None) -> bool:
    """Return whether a catalog *entry* is a listed, usable model at *effort*."""
    slug = entry.get("slug")
    priority = entry.get("priority")
    if entry.get("visibility") != "list" or not isinstance(slug, str) or not _CLI_VALUE_RE.match(slug):
        return False
    if not isinstance(priority, int) or isinstance(priority, bool):
        return False
    if effort is None:
        return True
    levels = entry.get("supported_reasoning_levels")
    return isinstance(levels, list) and any(
        isinstance(level, dict) and level.get("effort") == effort for level in levels
    )


def _codex_catalog(codex_bin: str, worktree: Path, env: dict[str, str] | None) -> list[dict] | None:
    """Return the CLI's model catalog entries, or ``None`` if unreadable."""
    try:
        proc = subprocess.run(
            [codex_bin, "debug", "models"],
            cwd=str(worktree),
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
            check=False,
            timeout=CODEX_CATALOG_TIMEOUT_SEC,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    try:
        payload = json.loads(proc.stdout)
    except ValueError:
        return None
    entries = payload.get("models") if isinstance(payload, dict) else None
    if not isinstance(entries, list):
        return None
    return [entry for entry in entries if isinstance(entry, dict)]


def codex_config_path() -> Path:
    """Return the ``config.toml`` the Codex CLI reads, honoring ``CODEX_HOME``."""
    codex_home = os.environ.get("CODEX_HOME")
    config_dir = Path(codex_home) if codex_home else Path.home() / ".codex"
    return config_dir / "config.toml"


def _configured_codex_model() -> str | None:
    """Return the ``model`` set in the user's Codex config, if any."""
    try:
        with codex_config_path().open("rb") as handle:
            model = tomllib.load(handle).get("model")
    except (OSError, tomllib.TOMLDecodeError):
        return None
    return model if isinstance(model, str) and model else None


def _read_head(log_file: Path) -> str:
    """Return the start of *log_file*, where the selection and header are."""
    try:
        with log_file.open("r", encoding="utf-8", errors="replace") as handle:
            return handle.read(_LOG_HEAD_CHARS)
    except OSError:
        return ""


def _selection_from_log(head: str) -> LaneModel | None:
    """Parse the selection line out of a lane log's *head*."""
    for line in head.splitlines():
        if not line.startswith(SELECTION_LOG_PREFIX):
            continue
        try:
            payload = json.loads(line[len(SELECTION_LOG_PREFIX):])
            lane_model = LaneModel(**payload)
        except (ValueError, TypeError):
            return None
        return lane_model if lane_model.source in _SOURCE_LABELS else None
    return None


def _codex_reported_model(head: str) -> tuple[str | None, str | None]:
    """Return the model and effort from a Codex log header.

    The header ends where the echoed prompt begins, and prompt text must not be
    mistaken for it.
    """
    header = head.split(_CODEX_HEADER_END, 1)[0]
    model = _CODEX_MODEL_RE.search(header)
    effort = _CODEX_EFFORT_RE.search(header)
    return (model.group(1) if model else None, effort.group(1) if effort else None)


def _claude_reported_model(stream_file: Path) -> str | None:
    """Return the model from a Claude stream's ``init`` event, if present."""
    try:
        with stream_file.open("r", encoding="utf-8", errors="replace") as handle:
            for line in handle:
                if '"init"' not in line:
                    continue
                try:
                    event = json.loads(line)
                except ValueError:
                    continue
                if isinstance(event, dict) and event.get("subtype") == "init":
                    model = event.get("model")
                    return model if isinstance(model, str) and model else None
    except OSError:
        return None
    return None
