# Fix Worktree Pattern

Reference for the review skill agent when fix mode is active.
Covers worktree topology, naming, manifest tracking, integration flows, and failure recovery.

## Default vs Escalation: Read This First

The DEFAULT fix topology is the serial re-validating pipeline on ONE integration
worktree, defined in SKILL.md Section 5 ("Serial Fix Pipeline (default)"). In that
default path there are no separate fixer branches and no merge-back step: a sequence
of fresh fixer agents apply findings one at a time, committing directly onto the single
integration branch, each re-validating its finding against the current worktree state
before changing anything.

The multi-fixer branch topology this document specifies -- one branch and worktree per
fixer lane off the integration branch, with a lane integration agent merging them back --
is the documented ESCALATION VALVE for genuinely huge fix volumes (and the provably
decoupled parallel-fixing case). It is NOT the default. SKILL.md Section 5 points here
for the escalation valve's full topology, naming, manifest schema, and Flow 1 / Flow 2
integration flows. Do not recreate separate fixer branches for an ordinary fix wave; use
the serial default unless SKILL.md Section 5's escalation criteria are met.

Everything below (Flows 1-4, the multi-fixer naming convention, the merge-back and
fixer-worktree-cleanup protocols) describes that escalation valve, except Flow 0
(Review-Only), which is orthogonal and always applies.

## Notation

`<worktree-dir>` is the resolved worktree root directory. Resolution order:
1. `worktree_root` from `.multi-agent-review/config.json` (user/project override)
2. Default: `.review-worktrees/` (project root)

Relative paths resolve against the git root. In git commands, the variable
`$WORKTREE_DIR` is used.

## Core Invariant

**The invoking session never moves to a fix worktree.** Fix worktrees are created and
used exclusively by delegated agents. If agents fail or the session is interrupted,
the user's session remains on their expected branch with no dangling state.

## Worktree Types: Detached HEAD vs Named Branch

Two distinct worktree strategies are used depending on purpose:

- **Review worktrees** use detached HEAD. They are read-only snapshots — no commits are
  made, no branch is needed, and cleanup is clean. Created with `--detach` or by checking
  out a bare commit ref.
- **Fix worktrees** use named branches. Fixers commit to them, and branches are required
  for the merge/integration flow. Every fix worktree has a corresponding branch.

This distinction is intentional. Never commit from a review worktree. Never use a
detached HEAD for a fix worktree.

## Wave Naming Convention

`<wave>` is a compound slug: `<scope>-w<N>-<suffix>`. The suffix is a compact timestamp
(`MMDDTHHmm`) appended by default to prevent collisions with prior artifacts. Examples:
- `auth-w1-0304T1422` — first wave of the auth partition
- `framework-w2-0304T1430` — second wave of the framework partition
- `w1-0304T1500` — first wave with no scope prefix (single-partition reviews)

The scope prefix identifies the partition (what is being reviewed); the wave number
identifies the fix-cycle iteration within that partition; the suffix ensures uniqueness.
(Terminology -- lane, partition, wave -- is defined in SKILL.md "Terminology".) If a collision is detected (same minute), a single
lowercase letter is appended (`a`, `b`, ...).

The CLI's `--wave` flag takes a free-form string; the skill enforces this naming convention.

## Review Phase (Existing Behavior)

- `--review-worktree auto` creates a detached-HEAD worktree in the
  worktree directory (e.g., `review-<wave>`).
- All review lanes read from the same snapshot (read-only).
- After reports are collected, the CLI copies job dirs and `<wave>-*.md` reports
  back to the main worktree's `tmp/` tree.
- The CLI cleans up the review worktree (best-effort: `git worktree remove --force`,
  then `git worktree prune` on error).
- The review worktree is always removed after artifact copy, even on lane failure.

## Fix Phase Topology

### Orchestrator Responsibility

The orchestrator (main session) creates the integration worktree **before** dispatching
any fixer agents. Fixers never create their own top-level worktrees.

### Single Lane

```
main worktree (user's session)
  └── <worktree-dir>/review-fix-<wave>          ← integration worktree (fix target)
        └── <worktree-dir>/review-fix-<wave>-all ← fixer agent commits here
```

- Create integration branch `review-fix-<wave>` off HEAD. (The integration/fix target branch
  has no lane suffix — it is always `review-fix-<wave>`.)

### Multi-Lane

```
main worktree (user's session)
  ├── <worktree-dir>/review-fix-<wave>                 ← integration worktree
  ├── <worktree-dir>/review-fix-<wave>-<lane-scope-1>  ← fixer 1
  └── <worktree-dir>/review-fix-<wave>-<lane-scope-2>  ← fixer 2
```

- Create integration branch `review-fix-<wave>` off HEAD.
- Create integration worktree at `<worktree-dir>/review-fix-<wave>`.
- For each fixer lane, branch off the integration branch:
  - Branch: `review-fix-<wave>-<lane-scope>`
  - Worktree: `<worktree-dir>/review-fix-<wave>-<lane-scope>`
- Each fixer agent receives its own worktree path and commits to its own branch.
- Lane integration agent merges fixer branches back into the integration worktree.
- Fixer worktrees are removed after successful merge.
- The integration worktree survives for user inspection.

## Naming Convention

| Purpose              | Path                                                   | Branch                              |
|----------------------|--------------------------------------------------------|-------------------------------------|
| Review (read-only)   | `<worktree-dir>/review-<wave>`                         | detached HEAD                       |
| Fix target           | `<worktree-dir>/review-fix-<wave>`                     | `review-fix-<wave>`                 |
| Fixer lane           | `<worktree-dir>/review-fix-<wave>-<lane-scope>`        | `review-fix-<wave>-<lane-scope>`    |

`<lane-scope>` is a slug derived from the fixer's scope (e.g., `typing`, `tests`, `perf`).
Sanitize to `[a-z0-9-]` only. When a single fixer covers the entire scope (no
split across fixers), use `all` as the lane scope — e.g., `review-fix-w1-0304T1422-all`. Every fix branch
always carries a lane scope suffix. The fix target (integration) branch is the only branch
without a lane scope suffix.

## Worktree Manifest

Write a manifest to `tmp/reviews/<wave>/worktrees.json` in the **main worktree** (never
inside an ephemeral worktree). This file survives session crashes and enables discovery.

The wave slug must be unique within the project. The skill generates a unique slug by
combining scope + wave number + a short timestamp or random suffix when needed (e.g.,
`auth-w1-0303T1500`). If the skill detects a collision (an existing manifest with the same
wave slug), it appends a disambiguator before proceeding. The CLI validates wave slugs
against `^[A-Za-z0-9][A-Za-z0-9._-]*$`.

```json
{
  "wave": "<wave-name>",
  "created_at": "<ISO 8601 timestamp>",
  "worktrees": [
    {
      "path": "<worktree-dir>/review-fix-<wave>",
      "branch": "review-fix-<wave>",
      "purpose": "fix-target",
      "status": "active",
      "created_at": "<ISO 8601>",
      "removed_at": null
    }
  ]
}
```

**Fields:**
- `purpose`: one of `fix-target`, `fixer-lane`, `review` (for reference)
- `status`: one of `active`, `completed`, `failed`, `merged`
- `removed_at`: set to ISO timestamp when the worktree is removed; null while active

Update the manifest on every lifecycle event: creation, completion, merge, removal, failure.

## Cleanup Protocol

### Default: auto-cleanup on success

1. **Review worktree** -- removed after reports copied back, but only when the kickoff
   succeeded. `multi-agent-review` with `--review-worktree auto` handles this
   automatically: on failure it preserves the worktree for diagnosis and prints
   `[kickoff] review_worktree_preserved=<path>`.
2. **Fixer worktrees** -- removed after the lane integration agent merges their branch into
   the integration worktree. Update manifest status to `merged`, set `removed_at`.
3. **Integration worktree** -- survives until the user decides what to do with the fix branch
   (merge to main, amend, discard). This is the only worktree that persists after a
   successful wave.

### On failure

- Leave the worktree in place for diagnosis. For review worktrees the CLI does this
  itself and prints `[kickoff] review_worktree_preserved=<path>`.
- Set manifest status to `failed`.
- Surface the failed worktree path in BLOCKED status output.

### Artifact preservation

Before removing any worktree, copy meaningful artifacts to `tmp/reviews/<wave>/` in the
main worktree:
- Review reports (`*.md`)
- Diffs (capture via `git diff` before removal)
- Decision logs, if the fixer produced any

This extends the artifact-copy behavior the CLI performs after review lanes complete. The worktree is ephemeral
scaffolding; artifacts are the durable output.

### Critical safety rule

Never remove a worktree from inside it. Always run `git worktree remove` from the main
worktree using `-C`:
```
git -C <main-worktree> worktree remove --force <wt-path>
```

## Integration Flows

### Flow 0: Review-Only (Default, No Fix)

This is the default flow when `--fix` is not specified.

1. Create a detached-HEAD review worktree at `<worktree-dir>/review-<wave>` for isolation
   from other sessions working on the main tree.
2. Run review lanes against the review worktree. All lanes read the same snapshot.
3. Collect reports from each lane.
4. Copy all artifacts (`<wave>-*.md`, job dirs) back to `tmp/reviews/<wave>/` in the main
   worktree.
5. Remove the review worktree (`git worktree remove --force`; fall back to
   `git worktree prune` on error).

No fix branches are created. No integration worktree. No manifest beyond the review
worktree entry (if one is written at all). The durable output is the reports in
`tmp/reviews/<wave>/`.

### Flow 1: Single Fixer, Single Lane

1. Create integration branch `review-fix-<wave>` off HEAD.
2. Create integration worktree at `<worktree-dir>/review-fix-<wave>`.
3. Create fixer branch `review-fix-<wave>-all` off `review-fix-<wave>`.
4. Create fixer worktree at `<worktree-dir>/review-fix-<wave>-all`.
5. Write manifest entries (integration: purpose `fix-target`, fixer: purpose `fixer-lane`; both status `active`).
6. Dispatch fixer agent with the fixer worktree path.
7. Fixer commits fixes to `review-fix-<wave>-all`.
8. On success: lane integration agent merges `review-fix-<wave>-all` into the integration
   worktree, removes the fixer worktree, updates manifest.
9. Update integration manifest entry to `completed`.
10. Report fix branch `review-fix-<wave>` to user for review/merge.

### Flow 2: Multi-Fixer, Multi-Lane

1. Create integration branch `review-fix-<wave>` off HEAD.
2. Create integration worktree.
3. For each lane:
   a. Create branch `review-fix-<wave>-<scope>` off `review-fix-<wave>`.
   b. Create fixer worktree.
   c. Write manifest entry (purpose: `fixer-lane`, status: `active`).
   d. Dispatch fixer agent.
4. Fixer agents commit to their own branches in their own worktrees.
5. Lane integration agent (after all fixers complete):
   a. In the integration worktree, merge each fixer branch.
   b. On success: remove fixer worktrees, update manifest.
   c. On conflict: see Failure Recovery below.
6. Update integration worktree manifest entry to `completed`.
7. Report fix branch to user.

### Flow 3: Wave Integration

All flows converge into the fix target branch (`review-fix-<wave>`). This is the single
branch the user inspects. Never merge directly to the user's working branch without
explicit instruction.

### Flow 4: Multi-Wave Iteration

When a wave does not resolve all findings and a subsequent wave is needed, the following
rules govern how worktrees, branches, and reviews chain together.

#### Integration worktree reuse

The integration worktree created in wave 1 is reused across all subsequent waves. Wave 2
does **not** create its own integration worktree. Instead, wave 2 fixer branches are created
off the current tip of the wave 1 integration branch and merged back into it.

Rationale: the integration branch is the accumulating fix state. Creating a separate
integration branch per wave would fragment the fix history and force a multi-branch merge
at the end. A single long-lived integration branch keeps the commit graph linear and gives
the user one branch to inspect.

Concretely, if wave 1's integration branch is `review-fix-w1-0304T1422`, wave 2 fixer branches are:
```bash
git -C "$MAIN_WT" branch review-fix-w2-0304T1422-all review-fix-w1-0304T1422
# Fixer works on review-fix-w2-0304T1422-all, then merges back:
cd "$INTEGRATION_WT"  # still review-fix-w1-0304T1422's worktree
git merge --no-ff review-fix-w2-0304T1422-all -m "integrate fixes from w2-0304T1422 all lane"
```

The integration worktree path and branch name retain the wave 1 slug (`review-fix-w1-0304T1422`).
They are not renamed. The branch name reflects when the integration line was created, not
which wave last touched it.

#### Review worktree base for subsequent waves

Wave N+1's review worktree must be based on the integration branch tip, not the original
HEAD. Reviewing from HEAD would re-discover findings that wave N already fixed.

```bash
# Wave 2 review worktree: detached HEAD at the tip of the integration branch
git -C "$MAIN_WT" worktree add --detach \
      "$WORKTREE_DIR/review-w2-0304T1422" review-fix-w1-0304T1422
```

The `--detach <branch-name>` syntax creates a detached HEAD at the branch tip. This is
standard git behavior (the branch name resolves to a commit ref). The review worktree
remains read-only -- no branch, no commits.

The wave-seed context (see **Context Seed Schema** below) tells the reviewer what was
already fixed, what remains, and what regressions to watch for, so it can focus its review
rather than re-scanning the entire codebase.

#### Wave 1 worktree cleanup before wave 2

Before wave 2 creates any worktrees, the skill verifies that wave 1's fixer worktrees have
been cleaned up. The integration worktree must still exist (it's reused). Expected state:
- Fixer worktrees: removed (status `merged` or `failed` with `removed_at` set)
- Integration worktree: present (status `completed`)
- Review worktree: removed (handled by the CLI after artifact copy)

If stale fixer worktrees from wave 1 are still present (e.g., from a crash), the skill
removes them before proceeding:
```bash
# Check for stale worktrees from the w1-0304T1422 manifest
# For each entry with status != "merged" and removed_at == null:
git -C "$MAIN_WT" worktree remove --force "$STALE_WT_PATH"
git -C "$MAIN_WT" branch -D "$STALE_BRANCH"
# Update w1-0304T1422 manifest: status → "failed", removed_at → now
```

## Manifest Lifecycle Across Waves

Each wave gets its own manifest file (`tmp/reviews/<wave>/worktrees.json`). When wave 2
reuses wave 1's integration worktree, manifests relate as follows:

- **Wave 1 manifest** (`tmp/reviews/w1-0304T1422/worktrees.json`): tracks the integration worktree
  (`fix-target`) and all wave 1 fixer lanes. The integration worktree entry stays in this
  manifest for the entire multi-wave lifecycle. Its status progresses: `active` -> `completed`.
- **Wave 2 manifest** (`tmp/reviews/w2-0304T1422/worktrees.json`): tracks only wave 2's fixer lanes.
  It does **not** duplicate the integration worktree entry. Instead, it includes a
  `integration_ref` field pointing to the canonical manifest:

```json
{
  "wave": "w2-0304T1422",
  "created_at": "2026-03-03T15:20:00Z",
  "integration_ref": {
    "wave": "w1-0304T1422",
    "manifest": "tmp/reviews/w1-0304T1422/worktrees.json",
    "branch": "review-fix-w1-0304T1422"
  },
  "worktrees": [
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all",
      "branch": "review-fix-w2-0304T1422-all",
      "purpose": "fixer-lane",
      "status": "active",
      "created_at": "2026-03-03T15:20:00Z",
      "removed_at": null
    }
  ]
}
```

**Ownership rules:**
- The integration worktree is always owned by the wave that created it (wave 1).
- Only the owning wave's manifest updates the integration worktree's status.
- Subsequent waves reference it via `integration_ref` but never modify the wave 1 manifest.
- Final cleanup (removing the integration worktree after user merge/discard) reads the
  `integration_ref` chain to locate the canonical manifest and update it.

**Discovery:** To find all active worktrees across waves, read all manifest files under
`tmp/reviews/*/worktrees.json`. The `integration_ref` field prevents double-counting the
integration worktree.

## Context Seed Schema

The context seed is the structured handoff from wave N to wave N+1. It is passed to both
the reviewer and the fixer in subsequent waves so they have full context about prior work.

The seed is a markdown document stored at `tmp/reviews/<wave>/context-seed.md`. It uses a
fixed heading structure that agents parse by section.

### Template

```markdown
# Wave Seed: <wave-slug>

## Previous Findings Summary

<Bulleted list of all findings from the previous wave(s), each with:>
- **[P<n>]** <one-line description> — <file path> — Status: Fixed | Unfixed | Partial

## Fixes Applied

<For each fix applied in the previous wave:>
### <finding-id>: <short title>
- **File:** <path>
- **Branch:** <fixer branch name>
- **Commits:** <short SHA list or count>
- **Summary:** <1-2 sentences describing what was changed>

## Unfixed Items

<For each item that remains:>
### <finding-id>: <short title>
- **File:** <path>
- **Reason:** <why it wasn't fixed: test failure, edge case, out of scope, fixer error>
- **Context:** <any relevant detail — test output, reviewer note, error message>

## Regression Watch

<List of specific behaviors or tests to verify have not regressed:>
- <description> — <file or test path>
```

### Field semantics

| Field | Format | Required |
|-------|--------|----------|
| `Previous Findings Summary` | Bulleted list, one line per finding. Priority tag in brackets. Status suffix. | Yes |
| `Fixes Applied` | One H3 per fix. Structured fields (file, branch, commits, summary). | Yes (empty section if no fixes) |
| `Unfixed Items` | One H3 per unfixed item. Must include reason. | Yes (empty section if all fixed) |
| `Regression Watch` | Bulleted list. Each entry names a concrete behavior and the file/test that covers it. | Yes (empty section if no regressions to watch) |

All sections are always present. Empty sections contain `(none)` as body text.

The template variables used in wave-seed template profiles map to these sections:
- `$previous_findings_summary` -> content of **Previous Findings Summary**
- `$fixes_applied` -> content of **Fixes Applied**
- `$unfixed_items` -> content of **Unfixed Items**
- `$regression_watch` -> content of **Regression Watch**

### Example (wave 2 seed from the walkthrough)

```markdown
# Wave Seed: w2-0304T1422

## Previous Findings Summary

- **[P0]** SQL injection in query builder — `api/validators.py` — Status: Fixed
- **[P1]** Session fixation risk — `auth/session.py` — Status: Partial
- **[P1]** Missing input validation — `api/handlers.py` — Status: Unfixed
- **[P2]** Inconsistent error format — `api/serializers.py` — Status: Fixed
- **[P2]** Redundant middleware check — `auth/middleware.py` — Status: Fixed

## Fixes Applied

### P0: SQL injection in query builder
- **File:** `api/validators.py`
- **Branch:** `review-fix-w1-0304T1422-api`
- **Commits:** `def4567`, `def4568`
- **Summary:** Replaced string concatenation with parameterized queries in all SQL builder methods.

### P2: Inconsistent error format
- **File:** `api/serializers.py`
- **Branch:** `review-fix-w1-0304T1422-api`
- **Commits:** `def4569`
- **Summary:** Standardized error responses to use `{"error": {"code": ..., "message": ...}}` format.

### P2: Redundant middleware check
- **File:** `auth/middleware.py`
- **Branch:** `review-fix-w1-0304T1422-auth`
- **Commits:** `abc5678`
- **Summary:** Removed duplicate authorization check that ran after the route-level guard.

## Unfixed Items

### P1: Session fixation risk
- **File:** `auth/session.py`
- **Reason:** Partial fix — token regeneration added on login, but reviewer flagged that the token is not rotated on privilege escalation (e.g., sudo mode).
- **Context:** Reviewer note: "Token rotation covers the login path but not the escalate_privileges() flow. An attacker who captures a pre-escalation token retains post-escalation access."

### P1: Missing input validation
- **File:** `api/handlers.py`
- **Reason:** Fix applied but broke existing test `test_legacy_format_accepted` — the new validation rejected a legacy format that must remain supported.
- **Context:** Test output: `AssertionError: 400 != 200 for payload {"format": "v1", ...}`

## Regression Watch

- SQL injection protection in `api/validators.py` — verify `test_parameterized_queries` still passes
- Error format consistency — verify `test_error_response_shape` still passes
- Middleware authorization flow — verify `test_auth_middleware_single_check` still passes
```

## Failure Recovery

### Fixer worktree stuck

The lane integration agent is the cleanup mechanism. If a fixer times out or errors:
- Mark the fixer's manifest entry as `failed`.
- Leave the worktree for diagnosis.
- Proceed with other lanes if independent.
- The integration agent skips the failed lane's branch during merge.

### Merge conflicts in integration worktree

- Abort the merge (`git merge --abort`).
- Mark conflicting lane as `failed` in manifest.
- Log the conflicting files to `tmp/reviews/<wave>/conflicts-<scope>.txt`.
- Surface to the user as BLOCKED with the conflict file list.
- Do not attempt automatic conflict resolution.

### Session crash mid-fix

The manifest at `tmp/reviews/<wave>/worktrees.json` enables recovery:
1. Read the manifest to discover all worktrees.
2. For each entry with status `active`: check if the worktree path exists.
3. Existing worktrees can be inspected, resumed, or cleaned up.
4. Missing worktrees (deleted externally): update manifest, prune git refs.

Recovery command sequence for manual cleanup:
```
git worktree list                                    # discover
git -C <main> worktree remove --force <wt-path>      # remove each
git branch -D <branch-name>                          # clean up branches
```

### Scope violation (fixer commits wrong files)

Lane discipline: each fixer receives an explicit file scope. Detect violations by
diffing the fixer's commits against the expected scope:
```
git -C <fixer-wt> diff --name-only <base-branch>..HEAD
```

Compare against the fixer's assigned file list. If files outside scope are modified:
- Mark the lane as `failed` in manifest.
- Do not merge the fixer branch.
- Log the violation to `tmp/reviews/<wave>/scope-violation-<scope>.txt`.
- Surface to the user for manual resolution.

## Git Operations Reference

### Create fix target worktree
```bash
git -C "$MAIN_WT" branch "review-fix-$WAVE" HEAD
git -C "$MAIN_WT" worktree add "$WORKTREE_DIR/review-fix-$WAVE" "review-fix-$WAVE"
```

### Create fixer lane worktree
```bash
# Single lane (scope = "all")
git -C "$MAIN_WT" branch "review-fix-$WAVE-all" "review-fix-$WAVE"
git -C "$MAIN_WT" worktree add "$WORKTREE_DIR/review-fix-$WAVE-all" "review-fix-$WAVE-all"

# Named scope
git -C "$MAIN_WT" branch "review-fix-$WAVE-$SCOPE" "review-fix-$WAVE"
git -C "$MAIN_WT" worktree add "$WORKTREE_DIR/review-fix-$WAVE-$SCOPE" "review-fix-$WAVE-$SCOPE"
```

### Remove worktree (from main)
```bash
git -C "$MAIN_WT" worktree remove --force "$WORKTREE_DIR/review-fix-$WAVE-$SCOPE"
git -C "$MAIN_WT" branch -D "review-fix-$WAVE-$SCOPE"
git -C "$MAIN_WT" worktree prune
```

### Create review worktree for subsequent wave (off integration branch)
```bash
# Detached HEAD at the tip of the integration branch — review sees post-fix state
git -C "$MAIN_WT" worktree add --detach "$WORKTREE_DIR/review-$WAVE" "review-fix-$PREV_WAVE"
```

### Create fixer lane worktree for subsequent wave (off integration branch)
```bash
git -C "$MAIN_WT" branch "review-fix-$WAVE-$SCOPE" "review-fix-$PREV_WAVE"
git -C "$MAIN_WT" worktree add "$WORKTREE_DIR/review-fix-$WAVE-$SCOPE" "review-fix-$WAVE-$SCOPE"
```

### Merge fixer branch into integration
```bash
cd "$INTEGRATION_WT"
git merge --no-ff "review-fix-$WAVE-$SCOPE" -m "integrate fixes from $SCOPE lane"
```

For a detailed step-by-step walkthrough with concrete commands, manifests, and artifact snapshots, see `fix-worktree-walkthrough.md`.

## Condensed Flow Summary

### Review-Only Flow
1. Create detached-HEAD worktree at `$WORKTREE_DIR/review-<wave>`
2. Run review lanes (read-only)
3. Copy artifacts to `tmp/reviews/` in main worktree
4. Remove review worktree

### Single-Fixer Flow
1. Create integration branch + worktree: `review-fix-<wave>`
2. Create fixer branch + worktree: `review-fix-<wave>-all`
3. Dispatch fixer; fixer commits to its branch
4. Merge fixer branch into integration worktree (`--no-ff`)
5. Remove fixer worktree; integration survives for user inspection

### Multi-Fixer Flow
1-2. Same as single-fixer for integration branch/worktree
3. Create N fixer branches + worktrees: `review-fix-<wave>-<scope>`
4. Dispatch fixers in parallel; each commits to own branch
5. Lane integration: merge each fixer branch sequentially into integration worktree
6. On conflict: abort merge, mark lane as `failed`, log conflicts, surface as BLOCKED
7. Remove fixer worktrees; integration survives

### Multi-Wave Flow
1. Reuse wave 1's integration worktree (do not create a new one)
2. Wave N+1 review worktree: detached HEAD at **integration branch tip** (not HEAD)
   - Reviewers must see post-fix state
3. Wave N+1 fixer branches: off integration branch tip
4. Merge back into same integration worktree
5. Each wave gets its own manifest; wave N+1 manifest references prior via `integration_ref`

### Key Non-Obvious Behaviors
- Integration worktree is **reused across waves** -- wave 2 fixers branch off the same integration branch that wave 1 merged into
- Review worktrees for wave 2+ use the integration branch as base, not HEAD -- reviewers must see post-fix state
- Fixer worktree cleanup always happens from the **main** worktree, never from inside the worktree being removed
- Each wave gets its own manifest at `tmp/reviews/<wave>/worktrees.json`; wave N+1 links to wave N's integration worktree via `integration_ref`
