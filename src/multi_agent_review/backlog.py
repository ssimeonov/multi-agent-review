"""Durable review backlog: parsing, digests, and append-only updates.

The review stack treats a repo-root ``BACKLOG.md`` (or a configured file) as
the DURABLE record of known, deliberately deferred issues. This module is the
deterministic, unit-testable side of that contract:

- :func:`parse_backlog` reads the file into :class:`BacklogEntry` records so a
  review can be told which issues are already tracked.
- :func:`digest_markdown` compresses those entries into the compact
  ``known_backlog_md`` block injected into review and merge prompts.
- :func:`append_entries` is the ONLY sanctioned writer: append-only, dedup by
  slug, never mutating existing entries. Agents shell out to it (via the
  ``backlog-append`` subcommand) instead of hand-editing the durable file.

An "entry" is any level-2 or level-3 heading whose text is a kebab-case slug
(``some-entry-name``). Prose section headings ("## Correctness and hardening")
do not match the slug shape, so the parser tolerates both the documented
layout (slug headings at level 3 under level-2 sections) and flat level-2 slug
entries without configuration.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import re
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from pathlib import Path


SLUG_RE = re.compile(r"^[a-z0-9]+(?:-[a-z0-9]+)+$")
"""Shape of an entry slug: two or more lowercase alphanumeric segments.

Requiring at least one hyphen is what separates entry headings from prose
section headings like ``## Resolved`` or ``## Documentation``.
"""

_HEADING_RE = re.compile(r"^(#{2,3})\s+(.*?)\s*$")
_SEVERITY_RE = re.compile(r"^\s*[-*]\s*Severity:\s*(P[0-3])\b", re.IGNORECASE)
_PROBLEM_RE = re.compile(r"^\s*[-*]\s*Problem:\s*(\S.*)$", re.IGNORECASE)
_ITEM_SEVERITY_RE = re.compile(r"^P[0-3]\b")
_BULLET_PREFIX_RE = re.compile(r"^\s*[-*]\s+")
_FENCE_RE = re.compile(r"^\s*(```|~~~)")
_CONTROL_CHAR_RE = re.compile(r"[\x00-\x1f\x7f]")

_RESOLVED_SECTION = "resolved"
_SUMMARY_MAX_CHARS = 160

EMPTY_BACKLOG_PLACEHOLDER = "(backlog provided; no unresolved entries)"
"""Digest stand-in for a backlog that was checked and has no unresolved entries.

Prompt templates treat an EMPTY ``known_backlog_md`` as "no backlog was
provided" (the ``Not checked`` sentinel), so every injection path -- the
workflow's ``--backlog-path`` digest, the ``backlog-digest`` subcommand, and
skill-composed custom-backend digests -- must substitute this non-empty
placeholder to keep a checked-but-empty backlog distinguishable.
"""

_CREATED_FILE_HEADER = """\
# Backlog

Known, deliberately deferred work items. Each entry carries enough context for
a fresh session to pick it up without archaeology.

Conventions (for sessions adding or resolving items):

- Each item is a kebab-case slug heading, level-3 under a level-2 section.
  Never renumber or reorder existing items; append new items to the end of
  the matching section (or add a new section).
- Reference code by file path plus symbol/function name, not line numbers
  (they rot). Quote a short code or doc fragment when the anchor is prose.
- Each item states: Origin (where it was found, with date), Severity,
  Problem, Risk, and Fix direction. Add a Resolution line and move the item
  to the "Resolved" section at the bottom when done; do not delete items.
- Severity scale matches the review stack's: P0 blocking, P1 serious,
  P2 moderate, P3 minor/polish.
"""


class BacklogFormatError(ValueError):
    """Raised when backlog input (entries JSON) is malformed."""


@dataclass(frozen=True)
class BacklogEntry:
    """One tracked issue parsed from a durable backlog file."""

    slug: str
    severity: str  # "P0".."P3" or "" when no Severity line was found
    summary: str  # one line, truncated
    section: str  # enclosing prose level-2 section heading, "" if none
    resolved: bool
    heading_level: int  # 2 or 3
    body: str  # raw lines under the heading, excluding the heading itself


@dataclass(frozen=True)
class NewBacklogItem:
    """A finding to be appended to the durable backlog.

    ``slug`` may be omitted; :func:`append_entries` derives one from ``title``.
    The remaining fields map one-to-one onto the documented entry convention
    (Origin/Severity/Problem/Risk/Fix direction bullets).
    """

    title: str
    severity: str
    problem: str
    risk: str
    fix_direction: str
    origin: str
    slug: str | None = None


@dataclass(frozen=True)
class AppendResult:
    """Outcome of :func:`append_entries`: slugs written vs slugs already taken."""

    appended: list[str] = field(default_factory=list)
    skipped_duplicates: list[str] = field(default_factory=list)


def _truncate(text: str, limit: int = _SUMMARY_MAX_CHARS) -> str:
    if len(text) <= limit:
        return text
    return text[: limit - 3].rstrip() + "..."


def _extract_summary(body_lines: list[str]) -> str:
    """Derive a one-line summary from an entry body.

    Prefers the first ``- Problem:`` bullet (any case), joined with its
    indented continuation lines so wrapped problem statements keep the clause
    that actually identifies the defect. Falls back to the first non-empty
    body line with any markdown bullet prefix stripped.
    """
    for index, line in enumerate(body_lines):
        problem_match = _PROBLEM_RE.match(line)
        if problem_match:
            parts = [problem_match.group(1).strip()]
            for continuation in body_lines[index + 1 :]:
                if (
                    not continuation.strip()
                    or _BULLET_PREFIX_RE.match(continuation)
                    or _HEADING_RE.match(continuation)
                    or _FENCE_RE.match(continuation)
                ):
                    break
                parts.append(continuation.strip())
            return " ".join(parts)
    for line in body_lines:
        if line.strip():
            return _BULLET_PREFIX_RE.sub("", line).strip()
    return ""


def parse_backlog(text: str) -> list[BacklogEntry]:
    """Parse backlog markdown into entries, tolerating both documented layouts.

    An entry is any level-2 or level-3 heading matching :data:`SLUG_RE`; every
    other level-2 heading is a prose section. An entry's body runs to the next
    level-2/level-3 heading. Heading-shaped lines inside fenced code blocks
    (``` or ~~~) are body text, never entries or terminators -- quoted
    markdown fragments cannot fabricate backlog slugs. Entries whose enclosing
    section is ``Resolved`` (case-insensitive) are flagged resolved. Severity
    comes from the first ``- Severity: P<n>`` bullet (suffixes like ``P3
    (cosmetic)`` are fine); the summary from the first ``- Problem:`` bullet
    including wrapped continuation lines, falling back to the first non-empty
    body line.
    """
    lines = text.splitlines()
    entries: list[BacklogEntry] = []
    current_section = ""
    in_fence = False
    i = 0
    while i < len(lines):
        if _FENCE_RE.match(lines[i]):
            in_fence = not in_fence
            i += 1
            continue
        match = None if in_fence else _HEADING_RE.match(lines[i])
        if match is None:
            i += 1
            continue
        level = len(match.group(1))
        heading_text = match.group(2)
        if not SLUG_RE.fullmatch(heading_text):
            if level == 2:
                current_section = heading_text
            i += 1
            continue

        body_lines: list[str] = []
        body_fence = False
        j = i + 1
        while j < len(lines):
            if _FENCE_RE.match(lines[j]):
                body_fence = not body_fence
                body_lines.append(lines[j])
                j += 1
                continue
            if not body_fence and _HEADING_RE.match(lines[j]):
                break
            body_lines.append(lines[j])
            j += 1
        body = "\n".join(body_lines)

        severity = ""
        fence_open = False
        for line in body_lines:
            if _FENCE_RE.match(line):
                fence_open = not fence_open
                continue
            if fence_open:
                continue
            sev_match = _SEVERITY_RE.match(line)
            if sev_match:
                severity = sev_match.group(1).upper()
                break

        entries.append(
            BacklogEntry(
                slug=heading_text,
                severity=severity,
                summary=_truncate(_extract_summary(body_lines)),
                section=current_section,
                resolved=current_section.strip().lower() == _RESOLVED_SECTION,
                heading_level=level,
                body=body,
            )
        )
        i = j
    return entries


def known_slugs(entries: list[BacklogEntry], *, include_resolved: bool = True) -> set[str]:
    """Return the set of slugs in *entries*.

    Resolved slugs count as taken by default: a resolved entry's slug must
    never be reused for a different issue, so dedup checks include them.
    """
    return {e.slug for e in entries if include_resolved or not e.resolved}


def digest_markdown(
    entries: list[BacklogEntry],
    *,
    include_resolved: bool = False,
    max_entries: int = 100,
) -> str:
    """Render entries as the compact digest injected into review/merge prompts.

    One ``- <slug> [P2] -- <summary>`` line per entry, in file order,
    unresolved entries only by default. Returns ``""`` for no entries. When
    more than *max_entries* remain, the tail is replaced with a single
    ``- ... (<n> more entries omitted)`` marker so the digest size stays
    bounded no matter how large the backlog grows.
    """
    selected = [e for e in entries if include_resolved or not e.resolved]
    if not selected:
        return ""
    shown = selected[:max_entries]
    lines = []
    for entry in shown:
        severity_part = f" [{entry.severity}]" if entry.severity else ""
        summary_part = f" -- {entry.summary}" if entry.summary else ""
        lines.append(f"- {entry.slug}{severity_part}{summary_part}")
    omitted = len(selected) - len(shown)
    if omitted > 0:
        lines.append(f"- ... ({omitted} more entries omitted)")
    return "\n".join(lines)


def slugify(title: str) -> str:
    """Derive an entry slug from a free-form title.

    The result always matches :data:`SLUG_RE` (single-word titles get an
    ``-issue`` suffix so the parser recognizes the heading as an entry);
    a title with no usable characters raises :class:`BacklogFormatError`.
    """
    slug = re.sub(r"[^a-z0-9]+", "-", title.lower()).strip("-")
    if not slug:
        raise BacklogFormatError(f"cannot derive a slug from title: {title!r}")
    if "-" not in slug:
        slug = f"{slug}-issue"
    return slug


def ensure_unique_slug(slug: str, existing: set[str]) -> str:
    """Return *slug* or the first ``<slug>-2``, ``<slug>-3``, ... not in *existing*."""
    if slug not in existing:
        return slug
    counter = 2
    while f"{slug}-{counter}" in existing:
        counter += 1
    return f"{slug}-{counter}"


def parse_items_json(text: str) -> list[NewBacklogItem]:
    """Validate entries JSON into :class:`NewBacklogItem` records.

    Expects a JSON array of objects with required string fields ``title``,
    ``severity`` (``P0``-``P3``, suffixes tolerated), ``problem``, ``risk``,
    ``fix_direction``, ``origin`` and an optional ``slug``. Every field must
    be a single line free of control characters: values are interpolated into
    one-line markdown bullets, so an embedded newline could otherwise
    fabricate headings (including slug-shaped phantom entries) inside the
    durable file. Raises :class:`BacklogFormatError` with a field-precise
    message on any shape violation so CLI callers can surface it verbatim.
    """
    try:
        payload = json.loads(text)
    except json.JSONDecodeError as exc:
        raise BacklogFormatError(f"entries JSON is not valid JSON: {exc}") from exc
    if not isinstance(payload, list):
        raise BacklogFormatError("entries JSON must be an array of entry objects")

    required = ("title", "severity", "problem", "risk", "fix_direction", "origin")
    items: list[NewBacklogItem] = []
    for index, raw in enumerate(payload):
        if not isinstance(raw, dict):
            raise BacklogFormatError(f"entries[{index}] must be an object")
        for key in required:
            value = raw.get(key)
            if not isinstance(value, str) or not value.strip():
                raise BacklogFormatError(
                    f"entries[{index}].{key} must be a non-empty string"
                )
            if _CONTROL_CHAR_RE.search(value):
                raise BacklogFormatError(
                    f"entries[{index}].{key} must be a single line without "
                    "control characters (values are written into one-line "
                    "markdown bullets)"
                )
        severity = raw["severity"].strip()
        if not _ITEM_SEVERITY_RE.match(severity):
            raise BacklogFormatError(
                f"entries[{index}].severity must start with P0-P3, got {severity!r}"
            )
        slug_value = raw.get("slug")
        slug: str | None = None
        if slug_value is not None:
            if not isinstance(slug_value, str) or not SLUG_RE.fullmatch(slug_value):
                raise BacklogFormatError(
                    f"entries[{index}].slug must be a kebab-case slug "
                    f"(two or more segments), got {slug_value!r}"
                )
            slug = slug_value
        items.append(
            NewBacklogItem(
                title=raw["title"].strip(),
                severity=severity,
                problem=raw["problem"].strip(),
                risk=raw["risk"].strip(),
                fix_direction=raw["fix_direction"].strip(),
                origin=raw["origin"].strip(),
                slug=slug,
            )
        )
    return items


def _entry_markdown(item: NewBacklogItem, slug: str, heading_level: int) -> str:
    heading = "#" * heading_level
    return (
        f"{heading} {slug}\n"
        "\n"
        f"- Origin: {item.origin}\n"
        f"- Severity: {item.severity}\n"
        f"- Problem: {item.problem}\n"
        f"- Risk: {item.risk}\n"
        f"- Fix direction: {item.fix_direction}\n"
    )


def _dominant_heading_level(entries: list[BacklogEntry]) -> int:
    """Heading level new entries should use: the level existing entries use.

    Defaults to 3 (the documented layout) for an empty or entry-less file;
    on a mix, the more common level wins with ties going to 3.
    """
    levels = [e.heading_level for e in entries]
    if not levels:
        return 3
    count2 = levels.count(2)
    count3 = levels.count(3)
    return 2 if count2 > count3 else 3


def _find_insert_line(lines: list[str], *, section: str, heading_level: int) -> tuple[int, list[str]]:
    """Locate the insertion line for new entries; return (index, prefix_lines).

    *prefix_lines* is the section scaffolding (a ``## <section>`` heading) to
    write before the entries when the target section does not exist yet. For
    level-3 entries the target is the end of the ``## <section>`` block
    (matched case-insensitively so a case-variant request cannot create a
    duplicate section), creating the section immediately before ``## Resolved``
    when present, else at EOF. Level-2 entries have no enclosing section; the
    requested section is not applicable to that layout and entries go straight
    before ``## Resolved`` / at EOF. Heading-shaped lines inside fenced code
    blocks are ignored.
    """
    resolved_index: int | None = None
    section_start: int | None = None
    section_key = section.strip().casefold()
    in_fence = False
    for index, line in enumerate(lines):
        if _FENCE_RE.match(line):
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        match = _HEADING_RE.match(line)
        if match is None or len(match.group(1)) != 2:
            continue
        heading_text = match.group(2)
        if heading_text.strip().lower() == _RESOLVED_SECTION and resolved_index is None:
            resolved_index = index
        if heading_level == 3 and heading_text.strip().casefold() == section_key and section_start is None:
            section_start = index

    if heading_level == 3 and section_start is not None:
        end = len(lines)
        in_fence = False
        for index in range(section_start + 1, len(lines)):
            if _FENCE_RE.match(lines[index]):
                in_fence = not in_fence
                continue
            if in_fence:
                continue
            match = _HEADING_RE.match(lines[index])
            if match is not None and len(match.group(1)) == 2:
                end = index
                break
        return end, []

    insert_at = resolved_index if resolved_index is not None else len(lines)
    prefix = [f"## {section}", ""] if heading_level == 3 else []
    return insert_at, prefix


def _lock_path_for(path: Path) -> Path:
    """Lock-file path guarding writer serialization for the backlog at *path*.

    The lock lives under the system temp directory, in a dedicated
    ``multi-agent-review-locks`` folder, keyed by a SHA-256 of the RESOLVED
    backlog path -- never the backlog file itself, and never beside it. Two
    reasons it lives outside the consumer repo:

    - A lock beside the backlog would not serialize writers reliably anyway:
      :func:`append_entries` publishes each rewrite with :func:`os.replace` (a
      rename onto the target), so the backlog inode changes and a lock held on
      the old target would not guard the next writer.
    - A persistent sidecar file in the repo root is untracked clutter a blanket
      ``git add -A`` could accidentally commit.

    The path is resolved before hashing so every writer agrees on the same lock
    regardless of cwd or how the path was spelled (relative vs absolute). The
    lock directory is created if absent; the lock file is only ever locked,
    never truncated, rewritten, or removed, so it is a stable rendezvous object.
    """
    digest = hashlib.sha256(str(path.resolve()).encode("utf-8")).hexdigest()
    lock_dir = Path(tempfile.gettempdir()) / "multi-agent-review-locks"
    lock_dir.mkdir(parents=True, exist_ok=True)
    return lock_dir / f"{digest}.lock"


def _atomic_write_text(path: Path, text: str) -> None:
    """Publish *text* to *path* via a temp file and :func:`os.replace`.

    The rename is atomic on a POSIX filesystem, so an unlocked reader
    (``backlog-digest``, kickoff digest injection) always observes either the
    old file or the fully written new one -- never a truncated or half-written
    backlog. This is purely reader safety; concurrent WRITERS are serialized
    separately by :func:`_backlog_write_lock`. The temp file is created in the
    target's own directory so the rename stays on a single filesystem, and is
    removed if publication fails. Encoding is UTF-8 and *text* is written
    verbatim, so any trailing-newline convention the caller chose is preserved.
    """
    fd, tmp_name = tempfile.mkstemp(dir=path.parent, prefix=path.name + ".", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


@contextmanager
def _backlog_write_lock(path: Path) -> Iterator[None]:
    """Hold an exclusive advisory lock guarding a backlog read-modify-write.

    Acquisition is blocking (``flock(LOCK_EX)``): appends are fast, so
    serializing concurrent writers is preferable to failing them. The lock file
    (see :func:`_lock_path_for`: a hashed path under the system temp directory)
    is opened with ``O_CREAT`` and never truncated, so a pre-existing lock file
    (the common case after the first append) is reused rather than clobbered.
    Errors from opening the lock file propagate as :class:`OSError`.
    """
    lock_path = _lock_path_for(path)
    fd = os.open(lock_path, os.O_RDWR | os.O_CREAT, 0o644)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(fd, fcntl.LOCK_UN)
    finally:
        os.close(fd)


def append_entries(
    path: Path,
    items: list[NewBacklogItem],
    *,
    section: str = "Review findings",
) -> AppendResult:
    """Append new items to the durable backlog at *path*, append-only.

    Existing content is never rewritten: items whose slug is already taken by
    the FILE -- including by resolved entries -- are skipped and reported, so
    re-running the same append is a no-op. Within one batch, two items whose
    titles derive the same slug are distinct findings, not duplicates: the
    later one gets a ``-2``/``-3`` suffix instead of being dropped. An
    explicit ``slug`` is an identity claim and is never suffixed. A missing
    file is created with the documented conventions header. New entries match
    the heading level the file already uses (level 3 under a ``## <section>``
    section by default) and land at the end of the target section, which is
    created before ``## Resolved`` when absent; for flat level-2 entry files
    *section* is not applicable and entries land before ``## Resolved`` / at
    EOF. Appending under the ``Resolved`` section is rejected -- entries there
    would silently vanish from default digests.

    Concurrency guarantee: the read-modify-write is serialized by an exclusive
    advisory lock (:func:`_lock_path_for`: a hashed path under the system temp
    directory, not a sidecar in the repo), and the resulting file is published
    with an atomic :func:`os.replace` rename. Two processes appending at once
    (for example two reviews finishing together) therefore interleave safely --
    every writer's entries survive -- instead of the later writer clobbering the
    earlier one's additions, and an unlocked reader never sees a truncated or
    half-written backlog mid-append. Acquisition blocks until the lock is free;
    appends are fast, so contention is brief.
    """
    if section.strip().casefold() == _RESOLVED_SECTION:
        raise BacklogFormatError(
            "cannot append new entries under the Resolved section: they would "
            "parse as resolved and vanish from default backlog digests"
        )
    with _backlog_write_lock(path):
        if path.exists():
            text = path.read_text(encoding="utf-8")
        else:
            text = _CREATED_FILE_HEADER

        entries = parse_backlog(text)
        preexisting = known_slugs(entries, include_resolved=True)
        heading_level = _dominant_heading_level(entries)

        result = AppendResult()
        blocks: list[str] = []
        appended_now: set[str] = set()
        for item in items:
            slug = item.slug or slugify(item.title)
            if slug in preexisting:
                result.skipped_duplicates.append(slug)
                continue
            if slug in appended_now:
                if item.slug is not None:
                    # An explicit slug repeated within the batch IS a duplicate.
                    result.skipped_duplicates.append(slug)
                    continue
                # Two distinct findings whose titles collide: uniquify the later.
                slug = ensure_unique_slug(slug, preexisting | appended_now)
            appended_now.add(slug)
            result.appended.append(slug)
            blocks.append(_entry_markdown(item, slug, heading_level))

        if not blocks:
            if not path.exists():
                _atomic_write_text(path, text)
            return result

        lines = text.splitlines()
        insert_at, prefix = _find_insert_line(lines, section=section, heading_level=heading_level)

        new_lines: list[str] = []
        for block in blocks:
            new_lines.extend(["", *prefix, *block.splitlines()])
            prefix = []
        # Trim the leading blank when the insertion point already follows a blank
        # line (or file start), so the output has single blank-line separation.
        if new_lines and new_lines[0] == "" and (insert_at == 0 or (insert_at > 0 and not lines[insert_at - 1].strip())):
            new_lines = new_lines[1:]
        if insert_at < len(lines) and lines[insert_at].strip():
            new_lines.append("")

        updated = lines[:insert_at] + new_lines + lines[insert_at:]
        _atomic_write_text(path, "\n".join(updated).rstrip("\n") + "\n")
        return result


def find_default_backlog(root: Path) -> Path | None:
    """Find ``backlog.md`` (any case) at *root*; prefer ``BACKLOG.md`` on ties."""
    try:
        candidates = [
            child
            for child in root.iterdir()
            if child.is_file() and child.name.lower() == "backlog.md"
        ]
    except OSError:
        return None
    if not candidates:
        return None
    candidates.sort(key=lambda p: (p.name != "BACKLOG.md", p.name))
    return candidates[0]
