# Partitioning Strategy

Reference for the `/multi-review` skill agent when a review scope exceeds the partition
threshold, and for the artifacts that partitioning produces. Partitioning is skill
judgment; the CLI supplies the mechanics (per-kickoff template selection, union
materialization, the seam template, the global merge).

Principle: a partition is an attention boundary, not a visibility boundary.
Reviewers of partition A must be able to read partition B's files at their true
post-change state (union materialization guarantees this), but their findings
scope stays their own partition.

---

## Review Slug

A partitioned review spans several kickoffs, each with its own wave name.
Review-level artifacts -- the seam manifest, the canonical findings document,
the backlog -- are shared across those kickoffs and are named by a **review
slug**: the review's scope prefix plus the shared timestamp, e.g.
`auth-0304T1422`. Kickoff wave names embed partition and lens
(`authcore-w1-0304T1422`, `api-security-w1-0304T1422`, `seam-w1-0304T1422`);
review-level artifacts embed the slug
(`tmp/reviews/auth-0304T1422-seam-manifest.md`).

## Clustering Procedure

1. **Resolve the changed-file list** as usual (SKILL.md Section 2).
2. **Build a lightweight dependency picture** among the changed files: for each
   file, find imports of the other changed files and references to their
   exported symbols, via grep and targeted reads. Record direction (who depends
   on whom). No heavyweight tooling -- grep-and-judgment is the designed
   altitude; do not reach for AST extraction or graph solvers.
3. **Use co-change history as a tiebreaker.** When dependency evidence is thin
   or ambiguous, check `git log --name-only` over recent history: files that
   habitually change together belong together.
4. **Cluster and cut.** Group tightly coupled files; cut the fewest, weakest
   edges. Judge edge weight by: number of call sites across it, whether a
   contract on the edge changed in THIS changeset (a changed-contract edge is
   hot -- avoid cutting it), and shared mutable state.
5. **Directory grouping is a fallback signal**, used when dependency evidence
   is thin -- not the primary criterion.
6. **Size toward 200-400 changed LOC per partition -- a target, not a rule.**
   Never split a cohesive cluster merely to hit the number; a 450-LOC cohesive
   partition beats two 225-LOC fragments that cut a hot edge.
7. **Emit the seam manifest** (below). Partitioning and seam identification are
   the same computation; the manifest is the cut, written down.

## Seam Manifest Schema

A markdown artifact written by the skill to
`<output-root>/reviews/<review-slug>-seam-manifest.md`. It opens with the
partition roster, then records one section per cut edge:

- **Files**: the file pair, each tagged with its partition.
- **Direction**: who depends on whom.
- **Contracts on the edge**: the symbols that span the cut -- function
  signatures, schemas, shared constants, invariants -- stated in POST-change
  terms, with a note when this changeset changed them.

Concrete example:

```markdown
# Seam Manifest: auth-0304T1422

Partitions:
- P1 (authcore): src/auth/session.py, src/auth/tokens.py
- P2 (api): src/api/login.py, src/api/middleware.py

## Edge 1
- Files: src/auth/session.py (P1) <- src/api/login.py (P2)
- Direction: P2 depends on P1 (login.py calls into session.py)
- Contracts on the edge:
  - `SessionStore.create(user_id: str, ttl: int) -> Session` -- signature
    CHANGED in this changeset (added required `ttl`)
  - Invariant: sessions are persisted before the login response is sent

## Edge 2
- Files: src/auth/tokens.py (P1) <- src/api/middleware.py (P2)
- Direction: P2 depends on P1
- Contracts on the edge:
  - `TOKEN_HEADER` shared constant (unchanged)
```

**An empty manifest is a meaningful result.** Still write it, stating that no
cross-partition edges exist -- it is evidence that the partitions are
independent and the record of why the seam kickoff was skipped.

## Seam Digest Format (`context_seed`)

Two consumers read the manifest, in digest form, via the `context_seed`
template variable:

1. **Partition kickoffs** receive a digest of THEIR OWN edges only: per edge
   touching the partition, what the other side changed, in post-change terms.
   This is probabilistic reinforcement -- it tells reviewers what to expect
   when they follow an edge out of their partition.

   ```
   Seam digest (edges touching this partition):
   - src/api/login.py (other partition) calls SessionStore.create in
     src/auth/session.py (this partition). Post-change signature:
     SessionStore.create(user_id: str, ttl: int) -> Session.
   ```

2. **The seam kickoff** receives the digest of the FULL manifest (all edges,
   both sides, contracts, direction). This is the structural guarantee: its
   scope is the edge files and its prompt (`review.seam`) targets only the
   cross-partition interaction surface.

## Canonical Findings Document Contract

The single user-facing deliverable of a review and the input contract for
fixing. For multi-kickoff reviews it is the `global-merge` output (recommended
path: `<output-root>/reviews/<review-slug>-canonical.md`); for
single-kickoff reviews the per-kickoff integrated report serves as it.

Exact level-2 headings (from `merge.global`):

- `## Integrated Findings`
- `## Cross-Kickoff Notes`
- `## Recommended Fix Order`
- `## Out-of-Scope Findings (Backlog)` (NEW out-of-scope findings only;
  exactly `None` when empty)
- `## Known Backlog Issues` (findings matching a known backlog entry, cited by
  slug; exactly `None` when a backlog digest was provided and nothing matched;
  exactly `Not checked (no backlog provided)` when no digest was provided)
- `## Residual Risks / Test Gaps`

(Single-kickoff reviews use the `merge.default` heading set instead -- see
SKILL.md Section 4 "Report Format Expectations" -- which carries the same
backlog headings and scope annotations.)

Per-finding fields: severity (P0-P3), file:line, issue, risk, fix direction,
concise evidence, and a scope annotation on its own line -- exactly one of
`Scope: in-scope` (introduced or exposed by the change under review),
`Scope: out-of-scope (pre-existing)` (a pre-existing issue found incidentally,
matching no known backlog entry), or `Scope: known (backlog: <slug>)` (the
same defect as a known backlog entry). Findings are ordered most severe first,
deduplicated across kickoffs, with no cap on count.

## Durable Backlog

For `kind: file` backlogs (see SKILL.md Section 1 "Backlog Discovery"), the
durable backlog file (typically the repo root's `BACKLOG.md`) is the
authoritative record of known deferred issues. Entries are kebab-case slug
headings (level 3 under level-2 sections in the documented layout; the parser
also accepts level-2 slug entries) with Origin / Severity / Problem / Risk /
Fix direction bullets. Resolved entries move under `## Resolved` and their
slugs stay taken forever.

The skill never hand-edits this file. New entries are appended via the CLI:

```bash
./bin/multi-agent-review backlog-append --path BACKLOG.md \
  --entries-json <tmp-entries.json> --output json
```

The CLI is append-only, dedups by slug (skipped duplicates are reported and a
re-run is a no-op), and creates the file with a conventions header when it
does not exist yet. The read-modify-write is serialized by an exclusive lock
kept in the system temp directory, keyed by the resolved backlog path, so two
reviews finishing at once both land their entries instead of one clobbering the
other. The digest injected at review time
comes from the same file (`backlog-digest`, or `--backlog-path` which digests
internally).

The durable backlog -- or a slug subset of it -- is a first-class fix input.

## Ephemeral Backlog Artifact (custom/none kinds only)

For `kind: custom` and `kind: none` backlogs, the skill extracts the
`## Out-of-Scope Findings (Backlog)` section of the canonical findings
document into a standalone artifact at
`<output-root>/reviews/<review-slug>-backlog.md`. For `custom` it is a local
staging record before pushing entries to the external tracker per the stored
instructions; for `none` it is the only record. Keep every per-finding field
intact (severity, file:line, issue, risk, fix direction, evidence) and add
provenance:

```markdown
# Backlog: auth-0304T1422

Source: tmp/reviews/auth-0304T1422-canonical.md (review auth-0304T1422)
Date: 2026-03-04

## Findings

- **[P2]** `src/auth/legacy.py:88` -- retry loop swallows KeyboardInterrupt.
  Risk: unkillable worker on operator interrupt. Fix direction: re-raise
  BaseException subclasses. Evidence: bare `except Exception` added in 2023.
  Scope: out-of-scope (pre-existing)
```

Any out-of-scope P0 is surfaced to the user immediately at review time -- the
backlog is a durable record, not a hiding place. A known-backlog P0 is
surfaced too, flagged `tracked as <slug>`.

## Fix-Partitioning Decision Rule

Fix topology reuses the seam manifest (SKILL.md Section 5):

- Parallel fix groups are permitted ONLY when the groups have disjoint file
  sets AND no seam-manifest edge connects files in different groups.
- Everything else runs on the serial re-validating pipeline. Disjoint files
  alone do not prove safety: a contract change in one group can invalidate a
  fix in another, which is the seam phenomenon applied to fixes.
- When fixing from an artifact with no accompanying seam manifest (e.g. an old
  backlog), default to serial.
