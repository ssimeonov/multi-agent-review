# Fix Worktree Walkthrough

Concrete two-wave scenario exercising the full fix lifecycle defined in `fix-worktree-pattern.md`.
If behavior here contradicts the operational spec, the operational spec wins.
Update this walkthrough when operational rules change.

## Default vs Escalation: Read This First

This walkthrough illustrates the ESCALATION VALVE, not the default fix path. The DEFAULT
fix topology is the serial re-validating pipeline on ONE integration worktree, defined in
SKILL.md Section 5 ("Serial Fix Pipeline (default)"): a sequence of fresh fixer agents
apply findings one at a time, committing directly onto the single integration branch, with
no separate fixer branches and no merge-back step.

The dual-fixer, per-lane-branch, merge-back flow shown below (`review-fix-<wave>-auth`,
`review-fix-<wave>-api`, and their integration merges) is the multi-fixer branch topology
that SKILL.md Section 5 demotes to an escalation valve for genuinely huge fix volumes (and
the provably decoupled parallel-fixing case). Read it to understand the escalation valve's
concrete mechanics; do not treat the dual-fixer split as the normal shape of a fix wave.
For the default serial flow, findings land as individual commits on the single integration
branch created in Step 7 -- Steps 8-12's separate fixer branches, lane dispatch, and
merge-back collapse away.

## Walkthrough: Two-Wave Dual-Agent Fix Flow (Escalation Valve)

Concrete scenario exercising the full lifecycle: dual-lane review, dual-fixer, two waves.

**Setup:**
- Project root (main worktree): `/home/user/myproject`
- Worktree directory: `/home/user/myproject/.review-worktrees/`
- `MAIN_WT=/home/user/myproject`
- `WORKTREE_DIR=/home/user/myproject/.review-worktrees`
- Dirty (staged) changes touch two modules:
  - `auth/` -- 3 files: `auth/login.py`, `auth/session.py`, `auth/middleware.py`
  - `api/` -- 4 files: `api/routes.py`, `api/serializers.py`, `api/validators.py`, `api/handlers.py`
- Current HEAD commit: `abc1234`
- Wave slug chosen by skill: `w1-0304T1422` (wave 1, full scope)

---

### Wave 1

#### Step 1 -- Scope Assessment

**Action:** The skill counts changed files (7 total, ~400 LOC delta), identifies two independent
modules (`auth/`, `api/`), and decides:
- Review: dual-lane (one reviewer per module) for parallelism
- Fix: dual-fixer (one per module) -- `auth` and `api` scopes are independent, no cross-module imports

**Git commands:** None.

**Manifest state:** No manifest yet.

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |

---

#### Step 2 -- Review Worktree Creation (Detached HEAD)

**Action:** The skill creates a detached-HEAD review worktree so both review lanes read a
consistent snapshot isolated from the user's ongoing edits.

**Why detached HEAD:** Review lanes are read-only. No commits are made, so no branch is needed.
Detached HEAD is cheaper to create and leaves no branch to clean up.

**Git command:**
```bash
git -C /home/user/myproject worktree add --detach /home/user/myproject/.review-worktrees/review-w1-0304T1422
```

**Manifest state:** No fix manifest yet (review worktrees are tracked by the CLI's existing
`--review-worktree auto` mechanism, not the fix manifest).

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-w1-0304T1422` | detached HEAD @ `abc1234` | active -- review |

---

#### Step 3 -- Review Dispatch

**Action:** The skill dispatches two review lane agents in parallel. Both receive the same
worktree path and work read-only on the shared snapshot.

- **Lane A** -- scope: `auth/` (files: `auth/login.py`, `auth/session.py`, `auth/middleware.py`)
- **Lane B** -- scope: `api/` (files: `api/routes.py`, `api/serializers.py`, `api/validators.py`, `api/handlers.py`)

Each lane writes its findings to:
- Lane A: `tmp/reviews/w1-0304T1422/w1-0304T1422-auth.md`
- Lane B: `tmp/reviews/w1-0304T1422/w1-0304T1422-api.md`

(These paths are inside the review worktree during execution.)

**Git commands:** None (review lanes only read, never commit).

**Manifest state:** Unchanged (no fix manifest).

**Worktrees at this point:** Same as Step 2.

---

#### Step 4 -- Review Worktree Cleanup

**Action:** The CLI copies the job dir, the flat `w1-0304T1422-*.md` reports, and the
per-wave `tmp/reviews/w1-0304T1422/` directory from the review worktree back to the main
worktree. Then it removes the review worktree (success only; on failure the worktree is
preserved and the CLI prints `[kickoff] review_worktree_preserved=<path>`).

**Equivalent git commands (the CLI does this itself):**
```bash
# Copy artifacts
cp -r /home/user/myproject/.review-worktrees/review-w1-0304T1422/tmp/reviews/w1-0304T1422/ \
      /home/user/myproject/tmp/reviews/w1-0304T1422/

# Remove review worktree (from main worktree, never from inside it)
git -C /home/user/myproject worktree remove --force \
      /home/user/myproject/.review-worktrees/review-w1-0304T1422
git -C /home/user/myproject worktree prune
```

**Manifest state:** No fix manifest.

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |

---

#### Step 5 -- Merge (Review Findings)

**Action:** A merge agent reads both review reports (`tmp/reviews/w1-0304T1422/w1-0304T1422-auth.md` and
`tmp/reviews/w1-0304T1422/w1-0304T1422-api.md`), deduplicates cross-cutting findings, assigns priorities, and
writes a merged report to `tmp/reviews/w1-0304T1422/w1-0304T1422-merged.md`.

Merged report identifies:
- P0: SQL injection in `api/validators.py` (critical)
- P1: Session fixation risk in `auth/session.py`
- P1: Missing input validation in `api/handlers.py`
- P2: Inconsistent error format in `api/serializers.py`
- P2: Redundant middleware check in `auth/middleware.py`

**Git commands:** None.

**Manifest state:** No fix manifest yet.

**Worktrees at this point:** Same as Step 4 (main only).

---

#### Step 6 -- Fix Planning

**Action:** The skill reads the merged findings and splits them into fix scopes:
- Scope `auth`: P1 session fixation in `auth/session.py`, P2 redundant check in `auth/middleware.py`
- Scope `api`: P0 SQL injection in `api/validators.py`, P1 missing validation in `api/handlers.py`, P2 error format in `api/serializers.py`

Decision: dual-fixer (both scopes are independent, can run in parallel).

**Git commands:** None.

**Manifest state:** No fix manifest yet (created in the next step).

**Worktrees at this point:** Same as Step 4 (main only).

---

#### Step 7 -- Integration Worktree Creation

**Action:** The skill creates the integration branch and worktree. This is the merge target
for all fixer lanes and the worktree that survives for user inspection.

**Git commands:**
```bash
git -C /home/user/myproject branch review-fix-w1-0304T1422 HEAD
git -C /home/user/myproject worktree add \
      /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422 review-fix-w1-0304T1422
```

**Manifest state:** File created at `/home/user/myproject/tmp/reviews/w1-0304T1422/worktrees.json`:
```json
{
  "wave": "w1-0304T1422",
  "created_at": "2026-03-03T15:00:00Z",
  "worktrees": [
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422",
      "branch": "review-fix-w1-0304T1422",
      "purpose": "fix-target",
      "status": "active",
      "created_at": "2026-03-03T15:00:00Z",
      "removed_at": null
    }
  ]
}
```

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` @ `abc1234` | active -- fix target |

---

#### Step 8 -- Fixer Lane Worktree Creation

**Action:** The skill creates a separate branch and worktree for each fixer lane, branching
off the integration branch.

**Git commands for `auth` fixer:**
```bash
git -C /home/user/myproject branch review-fix-w1-0304T1422-auth review-fix-w1-0304T1422
git -C /home/user/myproject worktree add \
      /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth review-fix-w1-0304T1422-auth
```

**Git commands for `api` fixer:**
```bash
git -C /home/user/myproject branch review-fix-w1-0304T1422-api review-fix-w1-0304T1422
git -C /home/user/myproject worktree add \
      /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api review-fix-w1-0304T1422-api
```

**Manifest state** (two entries appended to `worktrees` array):
```json
{
  "wave": "w1-0304T1422",
  "created_at": "2026-03-03T15:00:00Z",
  "worktrees": [
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422",
      "branch": "review-fix-w1-0304T1422",
      "purpose": "fix-target",
      "status": "active",
      "created_at": "2026-03-03T15:00:00Z",
      "removed_at": null
    },
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth",
      "branch": "review-fix-w1-0304T1422-auth",
      "purpose": "fixer-lane",
      "status": "active",
      "created_at": "2026-03-03T15:00:05Z",
      "removed_at": null
    },
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api",
      "branch": "review-fix-w1-0304T1422-api",
      "purpose": "fixer-lane",
      "status": "active",
      "created_at": "2026-03-03T15:00:05Z",
      "removed_at": null
    }
  ]
}
```

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | active -- fix target |
| `.review-worktrees/review-fix-w1-0304T1422-auth` | `review-fix-w1-0304T1422-auth` | active -- fixer lane |
| `.review-worktrees/review-fix-w1-0304T1422-api` | `review-fix-w1-0304T1422-api` | active -- fixer lane |

---

#### Step 9 -- Fixer Dispatch

**Action:** The skill dispatches two fixer agents in parallel. Each receives:
- Its worktree path (where it `cd`s to and commits in)
- Its file scope (explicit list of files it may modify)
- The relevant findings from the merged report

**Auth fixer receives:**
- Worktree: `/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth`
- Scope: `auth/session.py`, `auth/middleware.py`
- Findings: P1 session fixation, P2 redundant middleware check

**API fixer receives:**
- Worktree: `/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api`
- Scope: `api/validators.py`, `api/handlers.py`, `api/serializers.py`
- Findings: P0 SQL injection, P1 missing validation, P2 error format

**Git commands:** None (the fixer agents themselves will commit within their worktrees).

**Manifest state:** Unchanged from Step 8.

**Worktrees at this point:** Same as Step 8.

---

#### Step 10 -- Fixer Completion

**Action:** Each fixer commits its fixes in its own worktree and writes a lane report.

**Auth fixer produces:**
- 2 commits on branch `review-fix-w1-0304T1422-auth` (one per finding)
- Report: `fix-report-auth.md` in its worktree root

**API fixer produces:**
- 3 commits on branch `review-fix-w1-0304T1422-api` (one per finding)
- Report: `fix-report-api.md` in its worktree root

**Git commands (performed by fixer agents, not the orchestrator):**
```bash
# Auth fixer (inside /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth)
git add auth/session.py
git commit -m "fix: prevent session fixation in auth/session.py"
git add auth/middleware.py
git commit -m "fix: remove redundant middleware check"

# API fixer (inside /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api)
git add api/validators.py
git commit -m "fix: parameterize SQL queries to prevent injection"
git add api/handlers.py
git commit -m "fix: add input validation to handlers"
git add api/serializers.py
git commit -m "fix: standardize error response format"
```

**Manifest state:** Orchestrator updates fixer lane statuses to `completed`:
```json
{
  "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth",
  "branch": "review-fix-w1-0304T1422-auth",
  "purpose": "fixer-lane",
  "status": "completed",
  "created_at": "2026-03-03T15:00:05Z",
  "removed_at": null
}
```
(Same pattern for the `api` lane.)

**Worktrees at this point:** Same as Step 8 (all four still exist).

---

#### Step 11 -- Lane Integration

**Action:** The lane integration agent merges each fixer branch into the integration worktree.
The integration agent works inside the integration worktree (`review-fix-w1-0304T1422`).

Before merging, the integration agent copies fixer reports to the main worktree for artifact
preservation:
```bash
cp /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth/fix-report-auth.md \
   /home/user/myproject/tmp/reviews/w1-0304T1422/
cp /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api/fix-report-api.md \
   /home/user/myproject/tmp/reviews/w1-0304T1422/
```

**Git commands (merge, run inside the integration worktree):**
```bash
cd /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422
git merge --no-ff review-fix-w1-0304T1422-auth -m "integrate fixes from auth lane"
git merge --no-ff review-fix-w1-0304T1422-api -m "integrate fixes from api lane"
```

After merging, capture the combined diff as a durable artifact:
```bash
git -C /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422 \
    diff abc1234..HEAD > /home/user/myproject/tmp/reviews/w1-0304T1422/w1-0304T1422-combined.diff
```

**Manifest state:** Integration worktree status remains `active` (merges landed, but wave
not yet validated by tests).

**Worktrees at this point:** Same as Step 8 (all four still exist).

---

#### Step 12 -- Fixer Worktree Cleanup

**Action:** After successful merge, the fixer worktrees are removed. Their branches are
also deleted since the commits now live on the integration branch via merge commits.

**Git commands (always from the main worktree):**
```bash
# Remove auth fixer worktree and branch
git -C /home/user/myproject worktree remove --force \
      /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth
git -C /home/user/myproject branch -D review-fix-w1-0304T1422-auth

# Remove api fixer worktree and branch
git -C /home/user/myproject worktree remove --force \
      /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api
git -C /home/user/myproject branch -D review-fix-w1-0304T1422-api

# Prune stale worktree references
git -C /home/user/myproject worktree prune
```

**Manifest state:** Fixer lane entries updated:
```json
{
  "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth",
  "branch": "review-fix-w1-0304T1422-auth",
  "purpose": "fixer-lane",
  "status": "merged",
  "created_at": "2026-03-03T15:00:05Z",
  "removed_at": "2026-03-03T15:12:00Z"
}
```
(Same pattern for `api` lane.)

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | active -- fix target (merges landed) |

---

#### Step 13 -- Test Run on Integration Worktree

**Action:** The skill runs tests on the integration worktree to validate the combined fixes.

```bash
cd /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422
python -m pytest auth/ api/ -v
```

Test results: all existing tests pass, but wave 1 outcome reveals two issues (see Step 14).
The skill captures results to `tmp/reviews/w1-0304T1422/w1-0304T1422-test-results.txt` in the main worktree.

**Git commands:** None (test execution only).

**Manifest state:** Integration worktree status updated to `completed`:
```json
{
  "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422",
  "branch": "review-fix-w1-0304T1422",
  "purpose": "fix-target",
  "status": "completed",
  "created_at": "2026-03-03T15:00:00Z",
  "removed_at": null
}
```

**Worktrees at this point:** Same as Step 12 (main + integration).

---

#### Step 14 -- Wave 1 Results

**Action:** The skill reports wave 1 results to the user:

- Fixed: P0 SQL injection (`api/validators.py`), P2 error format (`api/serializers.py`), P2 redundant middleware (`auth/middleware.py`)
- Partially fixed / needs verification: P1 session fixation (`auth/session.py`) -- fix applied but reviewer flagged an edge case not covered
- Unfixed: P1 missing validation (`api/handlers.py`) -- fixer applied a fix, but test run revealed the fix broke an existing test; needs rework

The skill recommends another wave to address the P1 items.

**Manifest state at end of Wave 1:**
```json
{
  "wave": "w1-0304T1422",
  "created_at": "2026-03-03T15:00:00Z",
  "worktrees": [
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422",
      "branch": "review-fix-w1-0304T1422",
      "purpose": "fix-target",
      "status": "completed",
      "created_at": "2026-03-03T15:00:00Z",
      "removed_at": null
    },
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-auth",
      "branch": "review-fix-w1-0304T1422-auth",
      "purpose": "fixer-lane",
      "status": "merged",
      "created_at": "2026-03-03T15:00:05Z",
      "removed_at": "2026-03-03T15:12:00Z"
    },
    {
      "path": "/home/user/myproject/.review-worktrees/review-fix-w1-0304T1422-api",
      "branch": "review-fix-w1-0304T1422-api",
      "purpose": "fixer-lane",
      "status": "merged",
      "created_at": "2026-03-03T15:00:05Z",
      "removed_at": "2026-03-03T15:12:00Z"
    }
  ]
}
```

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | completed -- survives for inspection |

---

### Wave 2

#### Step 15 -- Convergence Check

**Action:** The skill reads wave 1 results and determines another wave is needed:
- P1 session fixation (`auth/session.py`) -- edge case not covered
- P1 missing validation (`api/handlers.py`) -- fix broke existing test, needs rework

Two P1 items remain. The skill decides to proceed with wave 2.

New wave slug: `w2-0304T1422`.

**Git commands:** None.

**Manifest state:** Unchanged from Step 14. A new manifest will be created for `w2-0304T1422`.

**Worktrees at this point:** Same as Step 14.

---

#### Step 16 -- Wave-Seed Construction

**Action:** The skill builds the context seed for wave 2 following the **Context Seed Schema**
defined earlier. The seed is written to `tmp/reviews/w2-0304T1422/context-seed.md` and includes:
- **Previous Findings Summary:** all 5 findings from wave 1 with status (Fixed/Partial/Unfixed)
- **Fixes Applied:** the 3 completed fixes with file, branch, commit, and summary details
- **Unfixed Items:** the 2 remaining P1 items with reasons (edge case not covered; test broken)
- **Regression Watch:** the 3 behaviors that must not regress (SQL parameterization, error format, middleware flow)
- Pointer to the integration branch `review-fix-w1-0304T1422` as the base (wave 2 reviews the
  already-fixed code, not the original HEAD)

See the **Context Seed Schema** section for the full example seed matching this walkthrough.

**Git commands:** None.

**Manifest state:** Unchanged.

**Worktrees at this point:** Same as Step 14.

---

#### Step 17 -- Review Worktree Creation for Wave 2

**Action:** The skill creates a review worktree for wave 2. Critically, this worktree is
based on the fix branch (`review-fix-w1-0304T1422`), not the original HEAD. Wave 2 reviews the
fixed code to verify wave 1 fixes and catch regressions.

**Why the fix branch:** The review must see the state of the code after wave 1 fixes,
not the original unfixed code. Reviewing from HEAD would re-discover already-fixed issues.

**Git command:**
```bash
git -C /home/user/myproject worktree add --detach \
      /home/user/myproject/.review-worktrees/review-w2-0304T1422 review-fix-w1-0304T1422
```

This creates a detached-HEAD worktree at the tip of `review-fix-w1-0304T1422`.

**Manifest state:** No change to the `w1-0304T1422` manifest. The review worktree is tracked by the
CLI's review mechanism, not the fix manifest.

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | completed -- wave 1 fix target |
| `.review-worktrees/review-w2-0304T1422` | detached HEAD @ tip of `review-fix-w1-0304T1422` | active -- review |

---

#### Step 18 -- Review Dispatch for Wave 2

**Action:** The skill dispatches a review with a narrowed scope: only files changed in wave 1
plus unfixed items. Since the remaining items span only a few files, a single review lane
is sufficient.

- **Single lane** -- scope: `auth/session.py`, `api/handlers.py`, `api/validators.py`
- Context seed from Step 16 is passed to the reviewer
- Reviewer focuses on: (1) verifying the session fixation edge case, (2) understanding why
  the validation fix broke tests

Lane writes findings to `tmp/reviews/w2-0304T1422/w2-0304T1422-all.md`.

**Git commands:** None (read-only).

**Manifest state:** Unchanged.

**Worktrees at this point:** Same as Step 17.

---

#### Step 19 -- Review Cleanup

**Action:** Copy review artifacts back to the main worktree, then remove the review worktree.

**Git commands:**
```bash
cp -r /home/user/myproject/.review-worktrees/review-w2-0304T1422/tmp/reviews/w2-0304T1422/ \
      /home/user/myproject/tmp/reviews/w2-0304T1422/

git -C /home/user/myproject worktree remove --force \
      /home/user/myproject/.review-worktrees/review-w2-0304T1422
git -C /home/user/myproject worktree prune
```

**Manifest state:** Unchanged.

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | completed -- wave 1 fix target |

---

#### Step 20 -- Fix Assessment

**Action:** The skill reads the wave 2 review (`tmp/reviews/w2-0304T1422/w2-0304T1422-all.md`). Only two
targeted fixes are needed, both small. Decision: single fixer is sufficient. Scope
covers both `auth/session.py` and `api/handlers.py`.

Lane scope slug: `all` (single fixer covering everything, per the naming convention).

**Git commands:** None.

**Manifest state:** Unchanged.

**Worktrees at this point:** Same as Step 19.

---

#### Step 21 -- Single Fixer on Integration Worktree (Wave 2)

**Action:** The skill creates a new fixer branch for wave 2 off the current integration branch
tip, and a new fixer worktree. The existing integration worktree (`review-fix-w1-0304T1422`) remains
as the merge target.

**Strategy:** Per **Flow 4: Multi-Wave Iteration** above, wave 2 reuses the wave 1
integration worktree. A new fixer branch is created off the integration branch tip for
wave 2 work, then merged back into the integration branch after.

**Git commands:**
```bash
# Create wave 2 fixer branch off the current integration branch
git -C /home/user/myproject branch review-fix-w2-0304T1422-all review-fix-w1-0304T1422

# Create fixer worktree
git -C /home/user/myproject worktree add \
      /home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all review-fix-w2-0304T1422-all
```

**Manifest state:** New manifest created at `/home/user/myproject/tmp/reviews/w2-0304T1422/worktrees.json`.
Per **Manifest Lifecycle Across Waves**, wave 2's manifest includes `integration_ref` pointing
to the `w1-0304T1422` manifest that owns the integration worktree:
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

The fixer is dispatched with:
- Worktree: `/home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all`
- Scope: `auth/session.py`, `api/handlers.py`
- Findings: wave 2 review notes + wave 1 context seed

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | completed -- integration target |
| `.review-worktrees/review-fix-w2-0304T1422-all` | `review-fix-w2-0304T1422-all` | active -- fixer lane |

---

#### Step 22 -- Fixer Completion

**Action:** The single fixer commits two fixes and writes a report.

**Git commands (performed by the fixer agent):**
```bash
# Inside /home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all
git add auth/session.py
git commit -m "fix: handle session fixation edge case with token rotation"
git add api/handlers.py
git commit -m "fix: rework input validation to preserve backward compat"
```

After fixer completes, the orchestrator copies the report, merges into the integration
branch, then cleans up:
```bash
# Copy report artifact
cp /home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all/fix-report-all.md \
   /home/user/myproject/tmp/reviews/w2-0304T1422/

# Merge wave 2 fixes into integration worktree
cd /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422
git merge --no-ff review-fix-w2-0304T1422-all -m "integrate fixes from w2-0304T1422 all lane"

# Remove fixer worktree and branch (from main worktree)
git -C /home/user/myproject worktree remove --force \
      /home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all
git -C /home/user/myproject branch -D review-fix-w2-0304T1422-all
git -C /home/user/myproject worktree prune
```

Tests run on the integration worktree:
```bash
cd /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422
python -m pytest auth/ api/ -v
```
All tests pass.

**Manifest state:** `w2-0304T1422` manifest updated:
```json
{
  "path": "/home/user/myproject/.review-worktrees/review-fix-w2-0304T1422-all",
  "branch": "review-fix-w2-0304T1422-all",
  "purpose": "fixer-lane",
  "status": "merged",
  "created_at": "2026-03-03T15:20:00Z",
  "removed_at": "2026-03-03T15:25:00Z"
}
```

**Worktrees at this point:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | active -- updated with w2-0304T1422 fixes |

---

#### Step 23 -- Convergence Check

**Action:** The skill evaluates wave 2 results:
- P1 session fixation -- fixed (edge case now covered with token rotation)
- P1 missing validation -- fixed (reworked to preserve backward compatibility, tests pass)

No P0 or P1 items remain. Only the original P2 items from wave 1, which were already fixed.
The skill recommends stopping.

**Git commands:** None.

**Manifest state:** `w1-0304T1422` integration worktree status updated to `completed` (final). `w2-0304T1422`
manifest reflects all lanes merged.

**Worktrees at this point:** Same as Step 22.

---

#### Step 24 -- Final Cleanup

**Action:** The skill determines which worktrees survive and which are removed:

- **Fixer worktrees** (wave 1 `auth` and `api`, wave 2 `all`): already removed in Steps 12
  and 22. Branches deleted.
- **Review worktrees** (`review-w1-0304T1422`, `review-w2-0304T1422`): already removed in Steps 4 and 19.
- **Integration worktree** (`review-fix-w1-0304T1422`): **survives**. This is the only worktree that
  persists after a successful flow. The user inspects it and decides whether to merge the
  `review-fix-w1-0304T1422` branch into their working branch.

No additional git commands needed -- cleanup was performed incrementally at each stage.

**Final worktrees:**
| Path | Branch | Status |
|------|--------|--------|
| `/home/user/myproject` (main) | user's branch | user's session |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | completed -- ready for user review |

---

#### Step 25 -- Final Report to User

**Action:** The skill presents the final report:

```
Review + Fix complete (2 waves).

Fix branch: review-fix-w1-0304T1422
Integration worktree: /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422

Wave 1: Fixed 3/5 findings (P0 SQL injection, P2 error format, P2 redundant middleware).
Wave 2: Fixed 2/2 remaining P1 findings (session fixation edge case, input validation rework).

All 5 findings resolved. Tests pass.

Artifacts:
  /home/user/myproject/tmp/reviews/w1-0304T1422/w1-0304T1422-merged.md        -- merged review (wave 1)
  /home/user/myproject/tmp/reviews/w1-0304T1422/fix-report-auth.md   -- auth fixer report (wave 1)
  /home/user/myproject/tmp/reviews/w1-0304T1422/fix-report-api.md    -- api fixer report (wave 1)
  /home/user/myproject/tmp/reviews/w1-0304T1422/w1-0304T1422-combined.diff     -- combined diff (wave 1)
  /home/user/myproject/tmp/reviews/w2-0304T1422/w2-0304T1422-all.md            -- review report (wave 2)
  /home/user/myproject/tmp/reviews/w2-0304T1422/fix-report-all.md    -- fixer report (wave 2)

Verdict: PASS -- all P0/P1/P2 findings addressed.

To inspect: cd /home/user/myproject/.review-worktrees/review-fix-w1-0304T1422
To merge:   git -C /home/user/myproject merge review-fix-w1-0304T1422
To discard: git -C /home/user/myproject worktree remove --force \
              .review-worktrees/review-fix-w1-0304T1422 && git branch -D review-fix-w1-0304T1422
```

---

### Worktree and Branch Lifecycle Summary

**Worktree lifecycle:**

| Worktree Path | Branch | Created | Purpose | Removed | Final State |
|---|---|---|---|---|---|
| `.review-worktrees/review-w1-0304T1422` | detached HEAD | Step 2 | Wave 1 review snapshot | Step 4 | Removed after artifact copy |
| `.review-worktrees/review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` | Step 7 | Integration target (waves 1+2) | -- | **Survives** for user inspection |
| `.review-worktrees/review-fix-w1-0304T1422-auth` | `review-fix-w1-0304T1422-auth` | Step 8 | Wave 1 auth fixer lane | Step 12 | Merged, removed |
| `.review-worktrees/review-fix-w1-0304T1422-api` | `review-fix-w1-0304T1422-api` | Step 8 | Wave 1 api fixer lane | Step 12 | Merged, removed |
| `.review-worktrees/review-w2-0304T1422` | detached HEAD | Step 17 | Wave 2 review snapshot (off fix branch) | Step 19 | Removed after artifact copy |
| `.review-worktrees/review-fix-w2-0304T1422-all` | `review-fix-w2-0304T1422-all` | Step 21 | Wave 2 single fixer lane | Step 22 | Merged, removed |

**Branch lifecycle:**

| Branch | Created | Based On | Merged Into | Deleted | Notes |
|---|---|---|---|---|---|
| `review-fix-w1-0304T1422` | Step 7 | `HEAD` (`abc1234`) | -- | -- | **Survives** -- user decides |
| `review-fix-w1-0304T1422-auth` | Step 8 | `review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` (Step 11) | Step 12 | Ephemeral fixer branch |
| `review-fix-w1-0304T1422-api` | Step 8 | `review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` (Step 11) | Step 12 | Ephemeral fixer branch |
| `review-fix-w2-0304T1422-all` | Step 21 | `review-fix-w1-0304T1422` | `review-fix-w1-0304T1422` (Step 22) | Step 22 | Ephemeral fixer branch |

---

### Gaps Identified (Resolved)

The following items were identified during the initial walkthrough and have been resolved
with dedicated sections in the document:

1. **Multi-wave integration worktree reuse.** Resolved in **Flow 4: Multi-Wave Iteration**
   -- integration worktree reuse subsection. Strategy: wave 1's integration worktree is
   reused across all subsequent waves. No per-wave integration worktrees.

2. **Review worktree base for subsequent waves.** Resolved in **Flow 4: Multi-Wave Iteration**
   -- review worktree base subsection. Strategy: wave N+1's review worktree uses
   `--detach <integration-branch>` to snapshot the post-fix state. Prevents re-discovery of
   already-fixed issues.

3. **Wave 2 manifest ownership.** Resolved in **Manifest Lifecycle Across Waves**. Strategy:
   each wave has its own manifest. The integration worktree is owned by the wave that created
   it. Subsequent waves reference it via `integration_ref` but never modify the original
   wave's manifest.

4. **Context seed format.** Resolved in **Context Seed Schema**. The seed is a markdown
   document with four fixed sections: Previous Findings Summary, Fixes Applied, Unfixed
   Items, Regression Watch. Template variables (`$previous_findings_summary`, etc.) map
   directly to these sections.
