# Fix Discipline Reference

Reference for the `/multi-review` skill agent when fix mode is active. All instructions are
prescriptive — follow them unless the skill's runtime context overrides a specific point.

---

## Merge Before Fix

When multiple review lanes are involved, always merge findings before applying any fixes.
Independent fixers working from separate lane reports produce incompatible commits and
duplicate or conflicting changes.

The merge agent is the natural candidate to also drive fixes:

1. Review lanes produce findings and nothing else. The CLI enforces a mutation guard via
   worktree fingerprinting — any file change during a review lane causes exit code 127
   and the run is aborted.
2. The merge agent reads both lane reports, loads the relevant files to assess duplicates,
   and integrates the findings into a single ordered list. It has the fullest picture of
   what needs to change.
3. Apply fixes from the merged list. Fixes that are out-of-lane scope, too architectural,
   or high-risk get collected as unfixed items (see below) rather than forced through.

Never apply fixes from an unmerged lane report when a peer lane also ran.

---

## Lane Discipline

When parallel fixers operate (e.g., two fixers working different modules simultaneously):

- Receive a bounded scope: a specific set of files and the subset of findings that touch
  those files.
- Fix only within your assigned scope. Do not touch files outside your lane boundary, even
  if you notice an issue there.
- When you discover a cross-lane issue during fix work, write it to the cross-lane issues
  file (path provided by the coordinator) rather than fixing it inline. Include file, line,
  finding, and recommended fix direction.
- The skill aggregates cross-lane issues and unfixed items after all fixers complete, then
  decides: dispatch another fixer, queue for the next wave, or surface to the user.

---

## Shared Resources

Shared resources require separate commits from lane-specific code changes. Shared resources
include: lock files (`uv.lock`, `package-lock.json`), top-level README, CI config
(`.github/workflows/*`), `pyproject.toml`, `build.sbt`, `CLAUDE.md`.

Commit sequence:
1. Fix lane-specific code files.
2. Commit the lane-specific changes.
3. Fix shared resources (one commit per logical resource group, or one commit if small).
4. Commit the shared resource changes separately.

If multiple lane fixers each need to touch the same shared resource, do not merge the
changes inline — write the intended changes to a shared-resource patch file and let the
lane integration agent resolve conflicts after all fixers complete.

---

## Commit Patterns

- Prefer one logical fix per commit. Do not batch unrelated fixes into a single commit.
- Commit message format:
  ```
  fix(<scope>): <what was fixed> [review-<wave>]
  ```
  Examples:
  ```
  fix(runner): guard against None worktree in fingerprint path [review-wave1]
  fix(shared): update uv.lock after dependency pin [review-wave1]
  ```
- Shared resource changes use scope `shared`:
  ```
  fix(shared): <what> [review-<wave>]
  ```
- Each commit must be independently revertable. Avoid commits that would leave the
  codebase in a broken state if cherry-picked or reverted individually.

---

## Fix is Opt-in

Fix mode is not the default. The skill's baseline behavior is review-only: produce
findings, emit a report, make no code changes.

Fix becomes active when:
- The user passes `--fix` explicitly at invocation.
- The skill's goal definition includes fixing (e.g., post-implementation review with
  auto-fix policy enabled).
- The dispatching agent passes a fix directive in the prompt template via `$fix_instructions`.

Even when fix mode is requested, the skill may decide mid-run to skip applying fixes:
- All findings are architectural — no safe local fix exists.
- Applying a fix would require changes across too many files (high blast radius).
- The fixer has low confidence and the finding is severity P2 or higher.

Document the reason when skipping requested fixes. Skipping is a legitimate outcome,
not a failure.

---

## Unfixed Items

Unfixed items are first-class output — treat them with the same rigor as applied fixes.

The fix output must include:

**Applied fixes**
- What was changed (file, line, description).
- Test result confirming the fix did not break anything (run tests where applicable).

**Unfixed items**
- What was not fixed.
- Why (one of the canonical reasons, matching SKILL.md's `## Unfixed` set): out of lane scope | too architectural | low confidence | security-sensitive | risky blast radius | would break tests.
- Recommendation: another wave | manual fix | dedicated cleanup session | punt to user.

Do not silently drop findings that could not be fixed. A finding that goes unfixed without
a documented reason is a gap, not a resolution.

---

## Commit Capability Preflight

Before attempting any fix commit, verify the agent can commit in the fix worktree.

Some agent runtimes require explicit configuration to commit without interactive prompts
(e.g., permission flags, non-interactive mode). The skill should verify that test commits
succeed without blocking on user approval before proceeding with fixes.

If the agent cannot commit non-interactively: degrade gracefully to review-only mode and
explain why in the output. Do not attempt fixes that cannot be committed — uncommitted
changes in a fix worktree will block the next wave and confuse the merge step.

Commit capability is verified at the start of every fix run via the preflight check. Results
are not persisted — agent permissions can vary between sessions and between agent types.

---

## Template Variable

The merge prompt template (in the template catalog) includes `$fix_instructions`. When fix
mode is active, inject the core constraints from this document as the value of that
variable. When fix mode is inactive, set `$fix_instructions` to an empty string or omit
it — do not inject fix instructions into a review-only prompt.
