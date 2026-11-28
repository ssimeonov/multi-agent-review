"""Per-repo review configuration discovery and loading.

A consumer repo customizes review behavior through a small declarative wiring
file. The supported location is ``.multi-agent-review/config.json`` at the repo
root; the historical ``config/review-config.json`` is still read for one
release cycle with a deprecation warning so existing repos keep working while
they migrate.

The schema is the long-standing wiring keys (``cli_path``, ``worktree_root``,
``review_standard_path``, ``default_lens``, ``backlog``), the optional
``models`` override, and a mandatory ``config_version`` integer. The version
starts at ``2`` to distinguish the
current schema from the versionless legacy files, giving the skill a signal it
can act on when the schema moves again.

The version is enforced centrally when the current
``.multi-agent-review/config.json`` location is loaded: a missing or
older-than-current version is rejected with migration guidance, and a
newer-than-current version is rejected with an update-the-plugin message so a
config written for a future schema never runs against this loader silently. The
legacy ``config/review-config.json`` location is versionless by definition and
is exempt from the check (it already emits a deprecation warning).

Only the loading and location precedence live here. Interpretation of
individual keys stays with the callers that own them (the workflow reads
``worktree_root``, ``lane_models`` reads ``models``, and the skill reads the
rest), so this module deliberately does
not validate or coerce values beyond confirming the file is a JSON object.
"""

from __future__ import annotations

import json
import sys
from dataclasses import dataclass
from pathlib import Path


CONFIG_DIR_NAME = ".multi-agent-review"
"""Per-repo customization directory, relative to a consumer repo root."""

CONFIG_RELATIVE_PATH = Path(CONFIG_DIR_NAME) / "config.json"
"""Current wiring-config location, relative to a consumer repo root."""

LEGACY_CONFIG_RELATIVE_PATH = Path("config") / "review-config.json"
"""Historical wiring-config location, honored during the migration window."""

CONFIG_VERSION = 2
"""Schema version written by ``init`` and expected by the current loader."""


class ReviewConfigError(RuntimeError):
    """Raised when a review config file exists but cannot be accepted.

    Covers a file that is not valid JSON, is not a JSON object, or (on the
    current ``.multi-agent-review/config.json`` location) declares a
    ``config_version`` that is missing, older than the current schema, or newer
    than this plugin understands.
    """


@dataclass(frozen=True)
class LoadedReviewConfig:
    """A parsed wiring config plus where it came from.

    ``is_legacy`` records that the values were read from the deprecated
    ``config/review-config.json`` location, so callers can surface a migration
    hint without re-deriving the source.
    """

    data: dict
    path: Path
    is_legacy: bool


def _default_legacy_warning(path: Path) -> None:
    """Emit the standard legacy-location deprecation notice to stderr."""
    print(
        "DEPRECATION: reading review config from the legacy location "
        f"{path}; move it to {CONFIG_RELATIVE_PATH} "
        "(run 'multi-agent-review init' to scaffold the new layout). "
        "The legacy location will stop being read in a future release.",
        file=sys.stderr,
    )


def find_review_config(origin: Path) -> tuple[Path, bool] | None:
    """Return ``(path, is_legacy)`` for the config to use, or ``None``.

    The current location wins over the legacy one when both are present, so a
    repo that has migrated is never pulled back to the deprecated file.
    """
    new_path = origin / CONFIG_RELATIVE_PATH
    if new_path.is_file():
        return new_path, False
    legacy_path = origin / LEGACY_CONFIG_RELATIVE_PATH
    if legacy_path.is_file():
        return legacy_path, True
    return None


def load_review_config(origin: Path, *, on_legacy=_default_legacy_warning) -> LoadedReviewConfig | None:
    """Load the per-repo wiring config for *origin*, or ``None`` if absent.

    Precedence is ``.multi-agent-review/config.json`` first, then the legacy
    ``config/review-config.json``. When the legacy file is used, *on_legacy* is
    invoked with its path (defaulting to a stderr deprecation warning); pass a
    no-op to suppress the notice.

    Raises :class:`ReviewConfigError` when the chosen file is not valid JSON, is
    not a JSON object, or (on the current location only) fails the
    ``config_version`` check. Callers should catch :class:`ReviewConfigError`;
    the underlying :class:`json.JSONDecodeError` is wrapped and does not surface.

    Keys whose names begin with ``_`` are inline documentation (``init`` writes
    a ``_comment`` block) and are stripped from ``LoadedReviewConfig.data`` so
    they never reach callers as real config, matching the documented contract.
    """
    found = find_review_config(origin)
    if found is None:
        return None
    path, is_legacy = found
    if is_legacy and on_legacy is not None:
        on_legacy(path)
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as exc:
        raise ReviewConfigError(f"invalid JSON in review config {path}: {exc}") from exc
    if not isinstance(data, dict):
        raise ReviewConfigError(f"review config {path} must be a JSON object")
    if not is_legacy:
        _validate_config_version(data, path)
    # Keys beginning with '_' are inline documentation (init writes a
    # `_comment` block) that the docs promise the loader ignores. Filter them
    # out of the exposed data -- after the version check, which reads only
    # `config_version` -- so callers that iterate keys never treat a comment as
    # real config.
    public = {key: value for key, value in data.items() if not key.startswith("_")}
    return LoadedReviewConfig(data=public, path=path, is_legacy=is_legacy)


def _validate_config_version(data: dict, path: Path) -> None:
    """Enforce ``config_version`` on the current config location.

    The legacy ``config/review-config.json`` location is versionless by
    definition and never reaches this check. For the current location a missing
    or older-than-current version is rejected with migration guidance, and a
    newer-than-current version is rejected with an update-the-plugin message.
    """
    raw = data.get("config_version")
    if raw is None:
        raise ReviewConfigError(
            f"review config {path} is missing required key 'config_version'; the "
            f"current schema is version {CONFIG_VERSION}. Run "
            "'multi-agent-review init' to scaffold a current config, or add "
            f'"config_version": {CONFIG_VERSION} once its keys are migrated.'
        )
    # bool is an int subclass; reject it explicitly so `true` is not read as 1.
    if isinstance(raw, bool) or not isinstance(raw, int):
        raise ReviewConfigError(
            f"review config {path} has a non-integer 'config_version' ({raw!r}); "
            f"the current schema is version {CONFIG_VERSION}."
        )
    if raw < CONFIG_VERSION:
        raise ReviewConfigError(
            f"review config {path} declares config_version {raw}, older than the "
            f"current schema version {CONFIG_VERSION}; migrate it (run "
            "'multi-agent-review init' to see the current layout) and set "
            f'"config_version": {CONFIG_VERSION}.'
        )
    if raw > CONFIG_VERSION:
        raise ReviewConfigError(
            f"review config {path} declares config_version {raw}, newer than this "
            f"plugin supports (version {CONFIG_VERSION}); update the "
            "multi-agent-review plugin to a build that understands it."
        )
