"""Template catalog loading and prompt rendering for review tooling."""

from __future__ import annotations

from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from string import Template
import importlib.resources
import re
import sys

import yaml


WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH = Path(".multi-agent-review/prompt-templates.yaml")
"""Consumer-repo template override location, relative to the review worktree."""

CRITERIA_RELATIVE_DIR = Path(".multi-agent-review/criteria")
"""Consumer-repo directory of additive review-criteria chunks, relative to the worktree."""

LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH = Path("libs/multi_agent_review/prompt-templates.yaml")
"""Historical monorepo template location, still honored during the transition."""

DEFAULT_TEMPLATE_PROFILE = "default"


class TemplateConfigError(RuntimeError):
    """Raised when template catalog configuration is invalid."""


@dataclass(frozen=True)
class TemplateProfile:
    review: str
    merge: str
    fix: str | None = None
    integrate: str | None = None
    wave_seed: str | None = None


@dataclass(frozen=True)
class LensSpec:
    """A named review lens: a reusable review emphasis backed by a catalog template.

    ``review_template`` names the template a lens-selected kickoff renders;
    ``merge_template`` optionally names a lens-specific lane-merge template.
    ``description`` and ``keywords`` exist for discovery and intent matching
    (see the ``list-lenses`` subcommand).
    """

    name: str
    description: str
    review_template: str
    keywords: tuple[str, ...] = ()
    merge_template: str | None = None


@dataclass(frozen=True)
class TemplateCatalog:
    templates: dict[str, str]
    profiles: dict[str, TemplateProfile]
    preflight_prompt: str
    lenses: dict[str, LensSpec] = field(default_factory=dict)
    default_lens: str | None = None


_VAR_KEY_RE = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")

_DIRECTIVE_ALIAS_NAMES = ("lens_directive", "review_focus")
"""The review-directive variable and its deprecated alias.

``lens_directive`` is the name packaged templates render; ``review_focus`` is the
historical name kept for backward compatibility. Callers may supply either; the
shared variable-merge path cross-populates them so a directive passed under only
one name is not silently dropped by templates that render the other.
"""


def _apply_directive_alias(extras: dict[str, str]) -> None:
    """Cross-populate the review-directive alias pair in *extras*, in place.

    If a caller supplies exactly one of ``lens_directive`` / ``review_focus``,
    the other is populated with the same value so a directive passed under the
    legacy name still reaches templates that render only the canonical name (and
    vice versa). If both are supplied with DIFFERENT values it is a caller error
    -- the transition contract is to inject the SAME value under both names -- so
    a :class:`TemplateConfigError` is raised rather than silently picking a
    winner. Equal values pass through unchanged.
    """
    canonical, alias = _DIRECTIVE_ALIAS_NAMES
    has_canonical = canonical in extras
    has_alias = alias in extras
    if has_canonical and has_alias:
        if extras[canonical] != extras[alias]:
            raise TemplateConfigError(
                f"template_variables sets conflicting review directives: "
                f"{alias!r}={extras[alias]!r} but {canonical!r}={extras[canonical]!r}; "
                f"{alias!r} is a deprecated alias of {canonical!r}, so supply only "
                f"one or give both the same value"
            )
    elif has_canonical:
        extras[alias] = extras[canonical]
    elif has_alias:
        extras[canonical] = extras[alias]

_SHARED_BASE_VARIABLES: dict[str, str] = {
    "worktree": "",
    "wave": "",
}
"""Variables injected into every template type (review, merge, fix, integrate, wave-seed)."""

_OPTIONAL_BASE_VARIABLES: dict[str, str] = {
    "context_seed": "",
    "cross_lane_issues_path": "",
    "lens_directive": "",
    "review_focus": "",  # deprecated alias of lens_directive; normalized on merge
    "review_framework_refs": "",
    "fix_instructions": "",
    "additional_instructions": "",
    "output_report_path": "",
    "fix_scope": "",
    "known_backlog_md": "",
}
"""Variables that callers may override via *template_variables*; default to empty string.

Membership here makes a name caller-overridable ONLY while the current render
does not reserve it. When a render passes a name as reserved (see the
``reserved`` argument of :func:`merge_template_variables`), reserved enforcement
wins: a caller-supplied value for that name is a collision error even though the
name also appears here. For example, ``output_report_path`` is caller-overridable
in a fix or integrate render but reserved (and thus locked) in the global merge.
"""


def _require_mapping(value: object, *, field: str) -> dict[str, object]:
    if not isinstance(value, dict):
        raise TemplateConfigError(f"{field} must be a mapping")
    normalized: dict[str, object] = {}
    seen_normalized: set[str] = set()
    for key, item in value.items():
        if not isinstance(key, str) or not key.strip():
            raise TemplateConfigError(f"{field} contains an invalid key: {key!r}")
        normalized_key = key.strip()
        if normalized_key in seen_normalized:
            raise TemplateConfigError(f"{field} contains duplicate key after normalization: {normalized_key!r}")
        seen_normalized.add(normalized_key)
        normalized[normalized_key] = item
    return normalized


def packaged_template_config_path() -> Path:
    """Return a display-only path for the prompt-templates.yaml shipped with this package.

    The catalog ships as package data, so this is the last-resort default when a
    worktree provides no override. The resource is flattened to a plain
    :class:`~pathlib.Path` purely for PROVENANCE -- persisting it into run
    metadata and reporting it as the base catalog. It is NOT a reliable path to
    read from: under a zipped or zipapp install the resource has no filesystem
    path. The packaged catalog is read via :func:`_read_packaged_catalog_payload`
    (which reads the traversable directly) so loading survives those layouts.
    """
    resource = importlib.resources.files("multi_agent_review") / "prompt-templates.yaml"
    return Path(str(resource)).resolve()


def _resolve_project_template_config_path(worktree: Path) -> Path | None:
    """Return the first existing project-level catalog candidate for *worktree*, or None.

    Cascade, first existing candidate wins:

    1. ``<worktree>/.multi-agent-review/prompt-templates.yaml`` -- the
       consumer-repo override convention.
    2. ``<worktree>/libs/multi_agent_review/prompt-templates.yaml`` -- the
       historical monorepo location, kept for transition support.

    The packaged catalog is intentionally excluded so callers decide whether to
    fall back to it. This single cascade backs both public resolvers so a new
    candidate path is added in exactly one place and the two resolvers cannot
    drift apart.
    """
    for relative in (WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH, LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH):
        candidate = (worktree / relative).resolve()
        if candidate.exists():
            return candidate
    return None


def resolve_default_template_config_path(worktree: Path) -> Path:
    """Resolve the template catalog to use for *worktree* when no explicit path is given.

    Cascade, first existing candidate wins:

    1. ``<worktree>/.multi-agent-review/prompt-templates.yaml`` -- the
       consumer-repo override convention.
    2. ``<worktree>/libs/multi_agent_review/prompt-templates.yaml`` -- the
       historical monorepo location, kept for transition support.
    3. The catalog packaged with :mod:`multi_agent_review`.

    Steps 1-2 share :func:`_resolve_project_template_config_path` with
    :func:`resolve_overlay_template_config_path`; this resolver adds the packaged
    fallback for step 3.

    Callers that accept a ``--template-config`` flag bypass this resolver
    entirely when the flag is provided.
    """
    return _resolve_project_template_config_path(worktree) or packaged_template_config_path()


def resolve_overlay_template_config_path(worktree: Path, explicit_path: Path | None = None) -> Path | None:
    """Resolve the overlay catalog for *worktree*, or None when only the packaged catalog applies.

    Shares the project-level cascade of :func:`resolve_default_template_config_path`
    (via :func:`_resolve_project_template_config_path`) but EXCLUDES the packaged
    fallback: the packaged catalog is always the base layer, so this returns only
    the project-level (or explicitly named) catalog that lays on top of it.
    """
    if explicit_path is not None:
        return Path(explicit_path).expanduser().resolve()
    return _resolve_project_template_config_path(worktree)


_LAYERED_SECTION_KEYS = ("templates", "profiles", "lenses")
"""Mapping sections merged per key across catalog layers (overlay wins on collision)."""

_LAYERED_SCALAR_KEYS = ("preflight_prompt", "default_lens")
"""Scalar keys that the overlay overrides only when it sets them."""


def _catalog_section_field(section: str, layer: str, path: Path | None) -> str:
    """Build the ``field`` label for a catalog section, naming its source layer.

    When *path* is given the label names the layer and its file (e.g.
    ``"overlay templates (/path/to.yaml)"``) so a shape error points at the
    offending catalog -- packaged base vs project overlay. With no path (the
    direct-merge callers and unit tests) the bare section name is used so those
    error messages stay unchanged.
    """
    if path is None:
        return section
    return f"{layer} {section} ({path})"


def _merge_catalog_payloads(
    base: dict[str, object],
    overlay: dict[str, object],
    *,
    base_path: Path | None = None,
    overlay_path: Path | None = None,
) -> dict[str, object]:
    """Merge an overlay catalog payload onto a base payload.

    Mapping sections (``templates``, ``profiles``, ``lenses``) merge per key
    with the overlay winning on name collision; scalar keys
    (``preflight_prompt``, ``default_lens``) override only when the overlay
    sets them. Section keys are normalized (stripped) before comparison so an
    overlay entry replaces its base counterpart even when whitespace differs.

    When *base_path* / *overlay_path* are supplied, a section-shape error names
    the offending layer and its file so a malformed project overlay is not
    reported with a bare ``<section> must be a mapping`` message that hides which
    catalog is at fault.
    """
    merged: dict[str, object] = {}
    for section in _LAYERED_SECTION_KEYS:
        base_value = base.get(section)
        overlay_value = overlay.get(section)
        base_section = (
            _require_mapping(base_value, field=_catalog_section_field(section, "base", base_path))
            if base_value is not None
            else {}
        )
        overlay_section = (
            _require_mapping(overlay_value, field=_catalog_section_field(section, "overlay", overlay_path))
            if overlay_value is not None
            else {}
        )
        combined = {**base_section, **overlay_section}
        if combined:
            merged[section] = combined
    for key in _LAYERED_SCALAR_KEYS:
        value = overlay.get(key)
        if value is None:
            value = base.get(key)
        if value is not None:
            merged[key] = value
    return merged


@dataclass(frozen=True)
class LayeredTemplateCatalog:
    """A merged template catalog plus provenance for the layers that built it.

    ``lens_sources`` maps each lens name in the merged catalog to the layer
    that supplied (or overrode) it: ``"project"`` when it came from the
    overlay catalog, else ``"packaged"``.
    """

    catalog: TemplateCatalog
    base_path: Path
    overlay_path: Path | None
    lens_sources: dict[str, str]


def load_layered_template_catalog_info(
    worktree: Path, explicit_path: Path | None = None
) -> LayeredTemplateCatalog:
    """Load the packaged catalog overlaid with the project catalog, with provenance.

    The packaged catalog is always the base layer. When *explicit_path* is
    given it is the overlay; otherwise the first existing project-level
    candidate from the default cascade (excluding the packaged fallback) is
    used. With no overlay, the result is exactly the packaged catalog.

    Validation runs on the MERGED payload, so an overlay may reference
    packaged entries (e.g. a project lens pointing at a packaged review
    template) and need not be a complete catalog on its own.
    """
    base_path = packaged_template_config_path()
    overlay_path = resolve_overlay_template_config_path(worktree, explicit_path=explicit_path)
    # Read the packaged base via the traversable, not base_path: base_path is a
    # display-only provenance path that need not exist on disk (zipped installs).
    base_payload = _read_packaged_catalog_payload()

    if overlay_path is None or overlay_path == base_path:
        catalog = _build_template_catalog(base_payload)
        return LayeredTemplateCatalog(
            catalog=catalog,
            base_path=base_path,
            overlay_path=None,
            lens_sources={name: "packaged" for name in catalog.lenses},
        )

    overlay_payload = _read_catalog_payload(overlay_path)
    try:
        merged_payload = _merge_catalog_payloads(
            base_payload, overlay_payload, base_path=base_path, overlay_path=overlay_path
        )
        catalog = _build_template_catalog(merged_payload)
    except TemplateConfigError as exc:
        raise TemplateConfigError(
            f"invalid layered template catalog (base={base_path}, overlay={overlay_path}): {exc}"
        ) from exc

    overlay_lenses_value = overlay_payload.get("lenses")
    overlay_lens_names = (
        set(_require_mapping(overlay_lenses_value, field="lenses"))
        if overlay_lenses_value is not None
        else set()
    )
    lens_sources = {
        name: ("project" if name in overlay_lens_names else "packaged") for name in catalog.lenses
    }
    return LayeredTemplateCatalog(
        catalog=catalog,
        base_path=base_path,
        overlay_path=overlay_path,
        lens_sources=lens_sources,
    )


def load_layered_template_catalog(worktree: Path, explicit_path: Path | None = None) -> TemplateCatalog:
    """Load the effective template catalog for *worktree* with overlay semantics.

    See :func:`load_layered_template_catalog_info` for the layering rules; this
    convenience wrapper returns only the merged catalog.
    """
    return load_layered_template_catalog_info(worktree, explicit_path=explicit_path).catalog


def _parse_catalog_payload(raw: str, source: object) -> dict[str, object]:
    """Parse *raw* as a YAML mapping, tagging errors with *source* for context."""
    try:
        payload = yaml.safe_load(raw)
    except yaml.YAMLError as exc:
        raise TemplateConfigError(f"invalid YAML in template config at {source}: {exc}") from exc

    if not isinstance(payload, dict):
        raise TemplateConfigError(f"template config root must be a mapping at {source}")
    return payload


def _read_catalog_payload(path: Path) -> dict[str, object]:
    """Read *path* and parse it as a YAML mapping, without validating its contents."""
    try:
        raw = path.read_text(encoding="utf-8")
    except OSError as exc:
        raise TemplateConfigError(f"unable to read template config at {path}: {exc}") from exc
    return _parse_catalog_payload(raw, path)


def _read_packaged_catalog_payload() -> dict[str, object]:
    """Read and parse the packaged catalog via ``importlib.resources``.

    Reads the resource text directly from the traversable rather than flattening
    it to a filesystem :class:`~pathlib.Path` first, so packaged loading works
    under zipped or zipapp installs where the resource is never extracted on
    disk. :func:`packaged_template_config_path` still supplies a display-only
    path for provenance in error messages and metadata.
    """
    resource = importlib.resources.files("multi_agent_review") / "prompt-templates.yaml"
    try:
        raw = resource.read_text(encoding="utf-8")
    except (OSError, FileNotFoundError) as exc:
        raise TemplateConfigError(
            f"unable to read packaged template config {packaged_template_config_path()}: {exc}"
        ) from exc
    return _parse_catalog_payload(raw, packaged_template_config_path())


def load_template_catalog(path: Path) -> TemplateCatalog:
    """Load and validate a single catalog file, with no layering applied."""
    return _build_template_catalog(_read_catalog_payload(path))


def _build_template_catalog(payload: dict[str, object]) -> TemplateCatalog:
    """Validate a catalog payload (possibly merged from layers) into a TemplateCatalog."""
    templates_raw = _require_mapping(payload.get("templates"), field="templates")
    profiles_raw = _require_mapping(payload.get("profiles"), field="profiles")
    preflight_prompt = payload.get("preflight_prompt")
    if not isinstance(preflight_prompt, str) or not preflight_prompt.strip():
        raise TemplateConfigError("preflight_prompt must be a non-empty string")

    templates: dict[str, str] = {}
    for name, template_text in templates_raw.items():
        if not isinstance(template_text, str) or not template_text.strip():
            raise TemplateConfigError(f"template {name!r} must be a non-empty string")
        templates[name] = template_text

    profiles: dict[str, TemplateProfile] = {}
    for profile_name, profile_value in profiles_raw.items():
        profile_dict = _require_mapping(profile_value, field=f"profiles.{profile_name}")
        review_name = profile_dict.get("review")
        merge_name = profile_dict.get("merge")
        if not isinstance(review_name, str) or not review_name.strip():
            raise TemplateConfigError(f"profiles.{profile_name}.review must be a non-empty string")
        if not isinstance(merge_name, str) or not merge_name.strip():
            raise TemplateConfigError(f"profiles.{profile_name}.merge must be a non-empty string")

        optional_fields: dict[str, str | None] = {}
        for field_name in ("fix", "integrate", "wave_seed"):
            raw_value = profile_dict.get(field_name)
            if raw_value is None:
                optional_fields[field_name] = None
            elif isinstance(raw_value, str) and raw_value.strip():
                optional_fields[field_name] = raw_value.strip()
            else:
                raise TemplateConfigError(
                    f"profiles.{profile_name}.{field_name} must be a non-empty string when present"
                )

        profiles[profile_name] = TemplateProfile(
            review=review_name.strip(),
            merge=merge_name.strip(),
            fix=optional_fields["fix"],
            integrate=optional_fields["integrate"],
            wave_seed=optional_fields["wave_seed"],
        )

    if DEFAULT_TEMPLATE_PROFILE not in profiles:
        raise TemplateConfigError(f"profiles must include {DEFAULT_TEMPLATE_PROFILE!r}")

    for profile_name, profile in profiles.items():
        if profile.review not in templates:
            raise TemplateConfigError(
                f"profiles.{profile_name}.review references missing template {profile.review!r}"
            )
        if profile.merge not in templates:
            raise TemplateConfigError(
                f"profiles.{profile_name}.merge references missing template {profile.merge!r}"
            )
        for field_name, yaml_key in (("fix", "fix"), ("integrate", "integrate"), ("wave_seed", "wave_seed")):
            ref = getattr(profile, field_name)
            if ref is not None and ref not in templates:
                raise TemplateConfigError(
                    f"profiles.{profile_name}.{yaml_key} references missing template {ref!r}"
                )

    lenses: dict[str, LensSpec] = {}
    lenses_value = payload.get("lenses")
    if lenses_value is not None:
        lenses_raw = _require_mapping(lenses_value, field="lenses")
        for lens_name, lens_value in lenses_raw.items():
            lens_dict = _require_mapping(lens_value, field=f"lenses.{lens_name}")

            description = lens_dict.get("description")
            if not isinstance(description, str) or not description.strip():
                raise TemplateConfigError(f"lenses.{lens_name}.description must be a non-empty string")

            review_template = lens_dict.get("review_template")
            if not isinstance(review_template, str) or not review_template.strip():
                raise TemplateConfigError(f"lenses.{lens_name}.review_template must be a non-empty string")

            keywords_value = lens_dict.get("keywords")
            keywords: tuple[str, ...] = ()
            if keywords_value is not None:
                if not isinstance(keywords_value, list) or not all(
                    isinstance(kw, str) and kw.strip() for kw in keywords_value
                ):
                    raise TemplateConfigError(
                        f"lenses.{lens_name}.keywords must be a list of non-empty strings when present"
                    )
                keywords = tuple(kw.strip() for kw in keywords_value)

            merge_template_value = lens_dict.get("merge_template")
            merge_template: str | None = None
            if merge_template_value is not None:
                if not isinstance(merge_template_value, str) or not merge_template_value.strip():
                    raise TemplateConfigError(
                        f"lenses.{lens_name}.merge_template must be a non-empty string when present"
                    )
                merge_template = merge_template_value.strip()

            lenses[lens_name] = LensSpec(
                name=lens_name,
                description=description.strip(),
                review_template=review_template.strip(),
                keywords=keywords,
                merge_template=merge_template,
            )

    for lens_name, lens in lenses.items():
        if lens.review_template not in templates:
            raise TemplateConfigError(
                f"lenses.{lens_name}.review_template references missing template {lens.review_template!r}"
            )
        if lens.merge_template is not None and lens.merge_template not in templates:
            raise TemplateConfigError(
                f"lenses.{lens_name}.merge_template references missing template {lens.merge_template!r}"
            )

    default_lens_value = payload.get("default_lens")
    default_lens: str | None = None
    if default_lens_value is not None:
        if not isinstance(default_lens_value, str) or not default_lens_value.strip():
            raise TemplateConfigError("default_lens must be a non-empty string when present")
        default_lens = default_lens_value.strip()
        if default_lens not in lenses:
            available = ", ".join(sorted(lenses))
            raise TemplateConfigError(
                f"default_lens references missing lens {default_lens!r}; "
                f"available lenses: {available or '(none)'}"
            )

    return TemplateCatalog(
        templates=templates,
        profiles=profiles,
        preflight_prompt=preflight_prompt,
        lenses=lenses,
        default_lens=default_lens,
    )


def resolve_template_names(
    catalog: TemplateCatalog,
    *,
    profile_name: str,
    review_template_name: str | None,
    merge_template_name: str | None,
) -> tuple[str, str]:
    profile = catalog.profiles.get(profile_name)
    if profile is None:
        available = ", ".join(sorted(catalog.profiles))
        raise TemplateConfigError(
            f"unknown template profile {profile_name!r}; available profiles: {available or '(none)'}"
        )

    review_name = review_template_name or profile.review
    merge_name = merge_template_name or profile.merge

    if review_name not in catalog.templates:
        available = ", ".join(sorted(catalog.templates))
        raise TemplateConfigError(
            f"unknown review template {review_name!r}; available templates: {available or '(none)'}"
        )
    if merge_name not in catalog.templates:
        available = ", ".join(sorted(catalog.templates))
        raise TemplateConfigError(
            f"unknown merge template {merge_name!r}; available templates: {available or '(none)'}"
        )
    return review_name, merge_name


def resolve_optional_template_name(
    catalog: TemplateCatalog,
    *,
    profile_name: str,
    field: str,
    override: str | None = None,
) -> str | None:
    """Resolve an optional template name (fix, integrate, wave_seed) from profile or explicit override.

    Returns *None* when neither the profile nor the caller specifies a template
    for the given *field*.  Raises :class:`TemplateConfigError` when the resolved
    name does not exist in the catalog.
    """
    profile = catalog.profiles.get(profile_name)
    if profile is None:
        available = ", ".join(sorted(catalog.profiles))
        raise TemplateConfigError(
            f"unknown template profile {profile_name!r}; available profiles: {available or '(none)'}"
        )

    name = override or getattr(profile, field, None)
    if name is None:
        return None

    if name not in catalog.templates:
        available = ", ".join(sorted(catalog.templates))
        raise TemplateConfigError(
            f"unknown {field} template {name!r}; available templates: {available or '(none)'}"
        )
    return name


def render_template(template_text: str, variables: dict[str, str]) -> str:
    """Render a template, defaulting undefined variables to empty string."""
    try:
        tmpl = Template(template_text)
        identifiers = tmpl.get_identifiers()
        filled = {k: variables.get(k, "") for k in identifiers}
        filled.update(variables)
        return tmpl.substitute(filled)
    except ValueError as exc:
        raise TemplateConfigError(f"malformed template syntax: {exc}") from exc


def merge_template_variables(
    base: dict[str, str],
    extras: dict[str, str] | None,
    *,
    reserved: Iterable[str] = (),
) -> dict[str, str]:
    """Overlay caller *extras* onto *base*, enforcing reserved-variable protection.

    A name in *base* that also lives in *_OPTIONAL_BASE_VARIABLES* stays
    caller-overridable, UNLESS it is named in *reserved*: reserved enforcement
    wins over optional-base membership. Every other collision between *base* and
    *extras* -- and every collision on a *reserved* name -- raises
    :class:`TemplateConfigError`.

    This is the anti-smuggling contract: values the CLI/workflow owns for a given
    render (e.g. ``input_reports_md`` and ``output_report_path`` for the global
    merge) cannot be redirected through caller-supplied template variables even
    when the name also appears in the optional base set.

    The review-directive alias pair (``lens_directive`` and its deprecated alias
    ``review_focus``) is normalized here: supplying either name populates the
    other so a directive is not silently dropped by templates that render only
    the canonical name; supplying both with different values raises. See
    :func:`_apply_directive_alias`.
    """
    if not extras:
        return dict(base)

    normalized_extras: dict[str, str] = {}
    for key, value in extras.items():
        if not isinstance(key, str) or not key.strip():
            raise TemplateConfigError(f"template_variables contains invalid key: {key!r}")
        normalized_key = key.strip()
        if not _VAR_KEY_RE.fullmatch(normalized_key):
            raise TemplateConfigError(
                f"template_variables key {normalized_key!r} must match {_VAR_KEY_RE.pattern}"
            )
        if not isinstance(value, str):
            raise TemplateConfigError(f"template_variables[{normalized_key!r}] must be a string")
        if normalized_key in normalized_extras:
            raise TemplateConfigError(
                f"template_variables contains duplicate key after normalization: {normalized_key!r}"
            )
        normalized_extras[normalized_key] = value

    _apply_directive_alias(normalized_extras)

    merged = dict(base)
    overridable = set(_OPTIONAL_BASE_VARIABLES) - set(reserved)
    overlaps = sorted(set(base) & set(normalized_extras) - overridable)
    if overlaps:
        overlap_joined = ", ".join(overlaps)
        raise TemplateConfigError(
            f"template_variables may not override reserved variables: {overlap_joined}"
        )
    for normalized_key, value in normalized_extras.items():
        merged[normalized_key] = value
    return merged


_CRITERIA_JOINER = "\n\n"
"""Separator placed between the built-in prompt and appended criteria chunks."""


@dataclass(frozen=True)
class CriteriaChunk:
    """A repo-supplied review-judgment chunk discovered under ``criteria/``.

    ``body`` is the markdown content (frontmatter stripped). ``lenses`` and
    ``templates`` scope where the chunk applies: ``None`` on an axis means the
    chunk is unscoped there and applies to every lens (or template); a tuple
    restricts the chunk to the named lenses (or templates). A chunk unscoped on
    both axes applies to all lanes.
    """

    name: str
    body: str
    lenses: tuple[str, ...] | None = None
    templates: tuple[str, ...] | None = None

    def matches(self, *, lens: str | None, template: str | None) -> bool:
        """Return whether this chunk applies to a lane of *lens* and *template*.

        A scoped axis matches only when the lane's value is named in the scope;
        an unscoped axis (``None``) always matches. A lane with no lens
        (``lens is None``) therefore never satisfies a lens-scoped chunk.
        """
        if self.lenses is not None and (lens is None or lens not in self.lenses):
            return False
        if self.templates is not None and (template is None or template not in self.templates):
            return False
        return True


def _default_criteria_warning(message: str) -> None:
    """Emit a criteria-parsing warning to stderr."""
    print(f"WARNING: {message}", file=sys.stderr)


def _coerce_scope_list(value: object, *, name: str, key: str, warn: Callable[[str], None]) -> tuple[str, ...] | None:
    """Normalize a frontmatter ``lenses``/``templates`` value to a scope tuple.

    ``None`` (absent) leaves the axis unscoped. A string is treated as a single
    entry; a list yields its non-empty string entries. Any other type, or a list
    with no usable entries, degrades to unscoped (``None``) with a warning, so a
    malformed scope never silently drops the chunk from every lane.
    """
    if value is None:
        return None
    if isinstance(value, str):
        items: list[object] = [value]
    elif isinstance(value, list):
        items = list(value)
    else:
        warn(f"criteria chunk {name}: '{key}' must be a string or list of strings; treating as unscoped")
        return None
    result: list[str] = []
    for item in items:
        if not isinstance(item, str) or not item.strip():
            warn(f"criteria chunk {name}: '{key}' has a non-string or empty entry; ignoring that entry")
            continue
        result.append(item.strip())
    return tuple(result) if result else None


def _extract_frontmatter(text: str) -> tuple[str | None, str, bool]:
    """Split leading YAML frontmatter from *text*.

    Returns ``(frontmatter_text, body, malformed)``. ``frontmatter_text`` is
    ``None`` when the file has no ``---`` frontmatter block at all. ``malformed``
    is ``True`` when an opening ``---`` delimiter has no matching closing ``---``;
    the caller then treats the whole file as an unscoped body.
    """
    lines = text.split("\n")
    if not lines or lines[0].strip() != "---":
        return None, text, False
    for index in range(1, len(lines)):
        if lines[index].strip() == "---":
            frontmatter = "\n".join(lines[1:index])
            body = "\n".join(lines[index + 1:])
            return frontmatter, body, False
    return None, text, True


def _parse_criteria_chunk(name: str, text: str, *, warn: Callable[[str], None]) -> CriteriaChunk:
    """Parse one criteria file into a :class:`CriteriaChunk`.

    A file with no frontmatter, or with unparseable/ill-typed frontmatter, is an
    unscoped chunk (applies to all lanes). Malformed frontmatter is warned about,
    never silently dropped, so authoring mistakes surface without losing the
    author's prose.
    """
    frontmatter, body, malformed = _extract_frontmatter(text)
    if malformed:
        warn(f"criteria chunk {name}: frontmatter opened with '---' but never closed; treating file as unscoped")
        return CriteriaChunk(name=name, body=text.strip("\n"))
    lenses: tuple[str, ...] | None = None
    templates: tuple[str, ...] | None = None
    if frontmatter is not None:
        if frontmatter.strip():
            try:
                meta = yaml.safe_load(frontmatter)
            except yaml.YAMLError as exc:
                warn(f"criteria chunk {name}: invalid YAML frontmatter ({exc}); treating as unscoped")
                meta = None
            if meta is not None and not isinstance(meta, dict):
                warn(f"criteria chunk {name}: frontmatter must be a mapping; treating as unscoped")
                meta = None
            if isinstance(meta, dict):
                lenses = _coerce_scope_list(meta.get("lenses"), name=name, key="lenses", warn=warn)
                templates = _coerce_scope_list(meta.get("templates"), name=name, key="templates", warn=warn)
    return CriteriaChunk(name=name, body=body.strip("\n"), lenses=lenses, templates=templates)


def discover_criteria_chunks(
    worktree: Path | str,
    *,
    warn: Callable[[str], None] | None = None,
) -> list[CriteriaChunk]:
    """Discover ``.multi-agent-review/criteria/*.md`` chunks under *worktree*.

    Chunks are returned sorted by filename so the append order into prompts is
    deterministic. A missing or empty criteria directory yields an empty list
    (no warning, no behavior change). Files that cannot be read are skipped with
    a warning; only ``*.md`` files are considered, so a disabled example named
    ``*.md.disabled`` never injects content.
    """
    emit = warn or _default_criteria_warning
    criteria_dir = Path(worktree) / CRITERIA_RELATIVE_DIR
    if not criteria_dir.is_dir():
        return []
    chunks: list[CriteriaChunk] = []
    for path in sorted(criteria_dir.glob("*.md")):
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            emit(f"criteria chunk {path.name}: unreadable ({exc}); skipping")
            continue
        chunks.append(_parse_criteria_chunk(path.name, text, warn=emit))
    return chunks


def assemble_criteria(
    chunks: Iterable[CriteriaChunk],
    *,
    lens: str | None,
    template: str | None,
) -> str:
    """Join the bodies of every chunk that matches *lens* and *template*.

    Chunks are appended in the order given (discovery sorts by filename), with a
    blank line between them. Returns ``""`` when nothing matches, which callers
    treat as "no criteria to append".
    """
    matched = [chunk.body for chunk in chunks if chunk.matches(lens=lens, template=template) and chunk.body.strip()]
    return _CRITERIA_JOINER.join(matched)


def _render_with_criteria(
    template_text: str,
    base_variables: dict[str, str],
    extras: dict[str, str] | None,
    *,
    reserved: Iterable[str],
    criteria_md: str,
) -> str:
    """Render *template_text*, appending *criteria_md* after the built-in content.

    Criteria are appended as the reserved ``criteria_md`` variable so a
    caller-supplied ``template_variables`` value cannot smuggle or replace the
    repo criteria. The value is substituted literally (``string.Template`` does
    not rescan substituted text), so a literal ``$`` in criteria prose is safe.
    When *criteria_md* is empty the render is byte-for-byte identical to a plain
    :func:`render_template` of the built-in content.
    """
    reserved_names = tuple(reserved)
    if criteria_md:
        template_text = f"{template_text}{_CRITERIA_JOINER}${{criteria_md}}"
        base_variables = {**base_variables, "criteria_md": criteria_md}
        reserved_names = reserved_names + ("criteria_md",)
    return render_template(
        template_text,
        merge_template_variables(base_variables, extras, reserved=reserved_names),
    )


def render_profile_prompts(
    catalog: TemplateCatalog,
    *,
    profile_name: str,
    worktree: Path,
    wave: str,
    scope: str,
    changed_files_md: str,
    lane_a_report_path: Path,
    lane_b_report_path: Path,
    integrated_report_path: Path,
    review_template_name: str | None = None,
    merge_template_name: str | None = None,
    template_variables: dict[str, str] | None = None,
    known_backlog_md: str | None = None,
    lens: str | None = None,
) -> tuple[str, str, str, str, str]:
    """Render the review lane pair and the lane-merge prompt for a kickoff.

    ``known_backlog_md`` is the durable-backlog digest. When the workflow
    computed it (``--backlog-path``), it is injected into BOTH review and merge
    renders and RESERVED, so a caller-supplied ``template_variables`` value
    cannot smuggle a different digest in. When it is None the name stays an
    ordinary optional base variable (default ``""``) that callers may set via
    template variables -- the escape hatch custom (non-file) backlog backends
    use to inject a digest they composed themselves.

    Repo criteria chunks under ``worktree/.multi-agent-review/criteria`` are
    discovered and appended after the built-in template content. Review lanes
    receive chunks matching (``lens``, resolved review template); the merge lane
    receives chunks matching (``lens``, resolved merge template). ``lens`` is the
    active lens name for scoping; unscoped chunks apply regardless. A missing or
    empty criteria directory is a no-op.
    """
    selected_review_template, selected_merge_template = resolve_template_names(
        catalog,
        profile_name=profile_name,
        review_template_name=review_template_name,
        merge_template_name=merge_template_name,
    )
    review_template = catalog.templates[selected_review_template]
    merge_template = catalog.templates[selected_merge_template]

    review_base_variables = {
        **_SHARED_BASE_VARIABLES,
        **_OPTIONAL_BASE_VARIABLES,
        "worktree": str(worktree),
        "wave": wave,
        "scope": scope,
        "changed_files_md": changed_files_md,
    }
    merge_base_variables = {
        **_SHARED_BASE_VARIABLES,
        **_OPTIONAL_BASE_VARIABLES,
        "worktree": str(worktree),
        "wave": wave,
        "lane_a_report_path": str(lane_a_report_path),
        "lane_b_report_path": str(lane_b_report_path),
        "integrated_report_path": str(integrated_report_path),
        "output_report_path": str(integrated_report_path),
    }
    review_reserved: tuple[str, ...] = ()
    merge_reserved: tuple[str, ...] = ("output_report_path",)
    if known_backlog_md is not None:
        # The workflow computed the digest from --backlog-path; reserve it in
        # every render so template variables cannot replace it.
        review_base_variables["known_backlog_md"] = known_backlog_md
        merge_base_variables["known_backlog_md"] = known_backlog_md
        review_reserved = ("known_backlog_md",)
        merge_reserved = ("output_report_path", "known_backlog_md")

    criteria_chunks = discover_criteria_chunks(worktree)
    review_criteria = assemble_criteria(criteria_chunks, lens=lens, template=selected_review_template)
    merge_criteria = assemble_criteria(criteria_chunks, lens=lens, template=selected_merge_template)

    codex_prompt = _render_with_criteria(
        review_template,
        {**review_base_variables, "provider_name": "Codex"},
        template_variables,
        reserved=review_reserved,
        criteria_md=review_criteria,
    )
    claude_prompt = _render_with_criteria(
        review_template,
        {**review_base_variables, "provider_name": "Claude"},
        template_variables,
        reserved=review_reserved,
        criteria_md=review_criteria,
    )
    merge_prompt = _render_with_criteria(
        merge_template,
        # The workflow owns the merge output path (the canonical integrated
        # report). Reserve it so a kickoff --template-vars-json cannot redirect
        # the merge prompt to a caller-chosen stray path, mirroring
        # run_global_merge's reserved handling of output_report_path.
        merge_base_variables,
        template_variables,
        reserved=merge_reserved,
        criteria_md=merge_criteria,
    )
    return codex_prompt, claude_prompt, merge_prompt, selected_review_template, selected_merge_template


def render_template_with_defaults(
    catalog: TemplateCatalog,
    template_name: str,
    *,
    worktree: Path | str = "",
    wave: str = "",
    template_variables: dict[str, str] | None = None,
    reserved_variables: dict[str, str] | None = None,
    criteria: str | None = None,
) -> str:
    """Render any template by name with shared base variables and optional extras.

    Unlike :func:`render_profile_prompts` (which renders the review+merge pair),
    this function renders a single template of any type — fix, integrate,
    wave-seed, global-merge, or even review/merge when needed standalone.

    All templates receive *_SHARED_BASE_VARIABLES* (``worktree``, ``wave``) and
    *_OPTIONAL_BASE_VARIABLES* (``context_seed``, ``lens_directive``, etc.) as
    defaults.  Callers supply type-specific variables (e.g. ``findings_report_path``,
    ``fixer_branches``) via *template_variables*.

    *reserved_variables* are caller-computed values that the template author must
    not be able to override from *template_variables* (e.g. ``input_reports_md``
    and ``output_report_path`` for the global merge, where the CLI -- not the
    user -- owns both the report list and the canonical output path). They are
    folded into the base before the reserved-variable enforcement in
    :func:`merge_template_variables` runs, and their names are passed through as
    that function's *reserved* set so a colliding *template_variables* key is
    rejected even when the name also appears in *_OPTIONAL_BASE_VARIABLES*
    (reserved enforcement wins over optional-base membership). A name in
    *_OPTIONAL_BASE_VARIABLES* stays caller-overridable only while it is not
    reserved for the current render -- e.g. ``output_report_path`` remains
    overridable in a fix or integrate render that does not reserve it.

    *criteria* is optional pre-assembled repo-criteria markdown (see
    :func:`assemble_criteria`). When provided it is appended after the built-in
    template content as the reserved ``criteria_md`` variable, mirroring the
    review/merge lanes; passing ``None`` (the default) or ``""`` renders exactly
    the built-in template, so existing non-criteria callers are unaffected.
    """
    if template_name not in catalog.templates:
        available = ", ".join(sorted(catalog.templates))
        raise TemplateConfigError(
            f"unknown template {template_name!r}; available templates: {available or '(none)'}"
        )

    base_variables = {
        **_SHARED_BASE_VARIABLES,
        **_OPTIONAL_BASE_VARIABLES,
        "worktree": str(worktree),
        "wave": wave,
    }
    reserved_keys: tuple[str, ...] = ()
    if reserved_variables:
        base_variables.update(reserved_variables)
        reserved_keys = tuple(reserved_variables)
    return _render_with_criteria(
        catalog.templates[template_name],
        base_variables,
        template_variables,
        reserved=reserved_keys,
        criteria_md=criteria or "",
    )
