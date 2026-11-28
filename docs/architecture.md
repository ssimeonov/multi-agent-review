# Architecture

This document explains what multi-agent-review is, why it is shaped the way it
is, and the invariants that hold across releases. It is the durable companion to
two living documents that carry the detail:

- The [User Guide](../skills/multi-review/references/USER-GUIDE.md) defines the
  vocabulary (lens, partition, seam, lane, wave, backlog, global merge) and walks
  through what a review does end to end. This document does not repeat those
  definitions; it explains the reasoning underneath them.
- The coordinator contract in
  [`SKILL.md`](../skills/multi-review/SKILL.md) and the reference documents beside
  it hold the operational procedure the skill follows.

Read the User Guide first for the concepts. Read this for the "why".

## What the system is

multi-agent-review runs a code change past several independent reviewer agents,
across more than one model family, and hands back a single severity-ranked
findings document -- optionally applying the fixes on an isolated branch. It
exists because the built-in, in-session review path has structural ceilings:

- A single agent reviewing in its own long-running context succumbs to early-exit
  pressure and misses issues as the context ages.
- One model family sees a systematically narrower set of defects than two.
- Review quality falls off sharply as the change grows past what one pass can
  hold in attention.
- Reviews rediscover the same known, deliberately deferred issues on every run.
- Fixes silently introduce new defects.

Each of those ceilings maps to a structural response below. The responses are not
independent features bolted together; they are one coherent design, and the
invariants that follow are what keep it coherent as the code evolves.

## Structural invariants

These are the load-bearing contracts. Implementation may move; these should not,
because the design's value collapses if any of them is quietly abandoned.

### 1. Cross-model diversity is not optional

The unit of review is redundant lanes over the same scope, and the lanes are
deliberately different model families -- a Claude lane and a Codex lane today.
Different models find different defects; running one and calling it a review
throws away a large fraction of the value. A merge lane reconciles their reports
into one. Two lanes of the same model do not satisfy this invariant.

### 2. Fresh context per phase

Every phase -- each review lane, each merge, the global merge, each fix --
executes in its own fresh agent context. Review effectiveness decays within a
single long-running context, so the pipeline never reuses one context across
phases. This is why the system is a sequence of independent dispatches rather
than one agent doing everything.

### 3. Judgment lives in the skill; mechanical execution lives in the CLI

The system splits cleanly into two layers, and the split is load-bearing:

- The **CLI engine** owns everything mechanical and deterministic: launching lane
  subprocesses, building each lane's environment, preflighting providers,
  watchdog and timeout handling, mutation-guarding the review worktree, enforcing
  the report contract, and dispatching the merges. It has no opinions about what
  to review or how to prioritize.
- The **coordinator skill** owns everything that requires judgment: resolving
  scope, clustering the change into partitions, computing the seam, selecting
  lenses, planning the dispatch matrix, classifying findings, and deciding fix
  topology.

A concrete platform constraint forces this shape rather than merely suggesting
it: a Claude CLI process refuses to launch nested inside another Claude session,
while a Codex process has no such restriction. So the Claude-side coordinator
cannot shell out to a Claude review subprocess, but it can drive Codex lanes and
render prompts for Claude lanes through the engine. The durable consequence:
Codex is a natural executor, the coordinating agent is a natural orchestrator,
and the boundary between "what to review" (skill) and "how to run it" (CLI) is
where drift is cheapest to prevent. Keep conversational, repo-aware judgment out
of the CLI and mechanical execution out of the skill; there is then one drift
surface, not two.

### 4. One artifact: package, plugin, and marketplace in a single repo

The repository is simultaneously the Python CLI package, the Claude Code plugin
that bundles it, and its own self-hosted marketplace. The plugin ships the CLI
source; installing the plugin installs the engine. There is no separate CLI
install step and, critically, no way for the skill and the engine it drives to
drift to different versions. A thin plugin with a separately installed CLI was
considered and rejected: this engine is pure Python with a single dependency, so
bundling costs almost nothing and removes an entire class of version-handshake
and bootstrap-fragility failures.

### 5. No per-repo skill material, ever

The skill is a pure generic coordinator. It is never copied into a consumer
repository; it runs from the installed plugin (or, in development, from a
checkout). Everything a repo customizes lives in data and prose the skill reads
at runtime -- never in skill files. This is the invariant that eliminates copy
drift at the root rather than mitigating it: an earlier design copied the skill
and its config into each consumer, and copies silently fell behind the engine.
Because nothing is copied, nothing can fall behind.

### 6. Per-repo customization is data and prose, composed additively

All per-repo behavior lives in one checked-in directory with three layers, and
the composition rule is uniform: **additive by default, replace by name.**

- A declarative **wiring layer** (`config.json`) selects and injects: which lens
  is the default, how the backlog is tracked, where review worktrees go, which
  review-standard document to feed reviewers. It carries a `config_version` the
  skill checks on every invocation, so a schema move surfaces as an explicit
  migration offer instead of silent drift. Because every clone reads the same
  checked-in file, it holds only machine-independent values: machine-local
  facts, such as where the CLI lives on this machine, are resolved at run time
  and never written back.
- **Criteria chunks** (Markdown) are the primary customization surface, because
  review customization is judgment-shaped prose, not config values. Their bodies
  append to lane prompts; optional frontmatter scopes a chunk to named lenses or
  templates.
- A **prompt-template overlay** is the rarer "a built-in prompt is wrong for us"
  surface. The packaged catalog is always the base; a repo overlay merges per key
  and a repo entry replaces a packaged entry of the same name. A repo defines only
  what it changes and keeps receiving packaged fixes for everything else.

The customization model is intentionally weighted toward prose (criteria) over
configuration, because judgment does not reduce to key-value pairs.

### 7. Partition is an attention boundary, not a visibility boundary

When a change is too large to review well in one pass, it is split into
partitions by logical cohesion (coupled code reviewed together), not by directory
layout. Partitioning bounds each reviewer's *attention* -- the scope it is
responsible for -- but it must not bound each reviewer's *visibility*. Every
review worktree materializes the post-change state of the whole changeset, so a
reviewer that follows a dependency edge out of its partition sees the true, new
state of the code on the other side, not a stale pre-change version. Collapsing
attention and visibility into the same boundary is a correctness bug -- a reviewer
would see an old signature and wrongly conclude the code is consistent -- so the
two are kept distinct by construction.

### 8. Seam coverage is structural, not probabilistic

A partitioning cut creates a seam: the dependency edges that span the cut, where
integration defects hide precisely because no single partition reviewer owns both
sides. The seam is not left to chance. Partitioning emits a seam manifest
recording every cut edge, and a non-empty manifest triggers a dedicated review
whose entire scope and success criterion is that seam. If a detectable
cross-partition defect exists, an agent exists whose job is to detect it. An empty
manifest is retained as positive evidence that the partitions are independent.
"Hope a shared-attention reviewer allocates attention to the boundary" is
explicitly rejected as the coverage mechanism.

### 9. One canonical findings document is the deliverable and the fix contract

However many lanes, partitions, and lenses a review fans out into, it converges
to exactly one severity-ranked findings document. Lane reports merge per cell; a
global merge then consolidates every cell (partitions x lenses, plus the seam)
into the single document, deduplicating defects surfaced from multiple angles and
unifying severity. That document is both what the user reads and the input
contract for fixing. Fixing consumes a canonical findings document -- from the
review just completed, a prior review, or the backlog -- which is what makes "fix
a set of findings against a scope" a general entry point of the one skill rather
than a separate tool. Finding caps are removed at both merge layers on purpose:
truncating there would discard already-validated work.

### 10. Findings are classified against a durable backlog

Every finding is classified relative to the change under review: in-scope
(introduced or exposed by the change), out-of-scope (pre-existing, found
incidentally), or already-known (tracked in the repo's durable backlog). The
backlog is consulted at review time so known, deliberately deferred issues are
not re-reported every run, and newly found out-of-scope issues are appended to it
so they land somewhere durable instead of an ephemeral per-review file. A repo
chooses how its backlog is tracked (a repo file, an external tracker, or none);
the classification discipline is the same regardless. Out-of-scope issues at the
highest severity are surfaced immediately rather than quietly filed.

### 11. Fixing is safe by default: serial and re-validating

Fix mode runs only on explicit request, never as a side effect of a review. Its
default topology is a serial pipeline over the priority-ordered findings, applied
on one integration worktree as a sequence of fresh fixer dispatches, one commit
per fix. Two properties make it safe:

- **Re-validation.** Each fix step re-checks its finding against the current
  worktree state before acting, because earlier fixes may have mooted, moved, or
  aggravated it. Findings were produced against the pre-fix snapshot; fixes change
  that snapshot.
- **Provable decoupling for any parallelism.** Fixes run in parallel only for
  groups that are provably independent -- disjoint files *and* no seam-manifest
  edge between them. Semantic fix conflicts are the seam phenomenon again, so the
  seam manifest already in hand is the decision input. Disjoint file scopes alone
  are not sufficient evidence of independence.

The review-fix-re-review loop can iterate in bounded waves (a hard cap, because
review effectiveness decays), each wave seeded with what the prior wave found and
fixed.

### 12. Judgment over fixed numeric knobs

The goal is high-detection reviews, not small ones. Evidence gathering follows
every dependency edge until each hypothesis is confirmed or refuted, rather than
stopping at a fixed file count; findings reporting includes everything that clears
a severity/confidence bar, rather than truncating at a fixed number; partition
sizing targets a LOC band but never splits a cohesive cluster to hit it. Fixed
caps conflate distinct resources (attention, evidence, report size) and truncate
silently, so they are replaced by principles the coordinating judgment applies.

### 13. Graceful degradation, never silent substitution

The provider lanes degrade along an explicit ladder rather than failing outright:
both providers (normal), a single lane when one provider is unavailable or fails
preflight, and -- when the CLI path is blocked entirely -- a directly dispatched
review agent or a rendered manual prompt. Any review is better than no review, and
a cross-model single lane still preserves a large fraction of the dual-lane value.
The rule is that degradation is always reported as such; the system never silently
downgrades to a lesser review while presenting it as the full one.

The same rule covers models. Lanes follow each vendor's latest top model without
naming a version, and every review records what actually ran, so a lane that could
not get the latest model is visible rather than assumed away.

## Component roles

Four durable roles, independent of how the code is currently factored:

- **Coordinator skill** -- the judgment layer (invariant 3). Scope, partitioning,
  seam computation, lens selection, matrix planning, classification, fix topology,
  and all repo-aware, conversational behavior. Runs from the installed plugin;
  never copied into a consumer.
- **CLI engine** -- the mechanical execution layer. Lane launch and environment
  construction, provider preflight, watchdog/timeout, review-worktree mutation
  guard, report-contract enforcement, and merge dispatch. Usable on its own from
  CI, Makefiles, and non-Claude terminals, where no coordinating skill is present.
- **Packaged prompt catalog** -- the built-in review, merge, seam, and lens
  templates plus the profile and lens metadata. The base that repo overlays extend
  by name (invariant 6).
- **Per-repo customization directory** -- the wiring config, criteria chunks, and
  optional overlay a consumer checks in. The only per-repo state the system reads,
  and never skill material (invariant 5).

## Consumption modes

The single codebase is delivered three ways, chosen by where the review runs
from: the Claude Code plugin (primary; skill and CLI arrive and version together),
the CLI alone via a git-based tool install (for CI and terminals with no Claude
session), and a development mode that points an environment override at a local
checkout so engine edits take effect without reinstalling. The three modes are a
direct consequence of invariant 4 -- one artifact serving every context. The repo
README carries the exact commands.

## Why this shape (rejected alternatives)

The design record settled several forks; recording them keeps the shape from
being re-litigated by accident:

- **Thin plugin plus a separately installed CLI** -- rejected. For a pure-Python
  engine with one dependency, bundling is nearly free and removes the version
  handshake and an offline-fragile bootstrap (invariant 4).
- **An MCP-server wrapper around the engine** -- rejected. It adds RPC lifecycle
  complexity and hides the process-level control the coordinator needs over
  long-running lane subprocesses.
- **A scaffolded, editable per-repo skill layer** -- rejected. Maximum
  hackability, but it recreates exactly the copy-drift failure that invariant 5
  exists to kill.
- **Overlap-at-the-boundary partitioning** (duplicating boundary files into
  adjacent partitions instead of a dedicated seam review) -- rejected. It inflates
  partition size and duplicates findings without reviewing the interaction, which
  is what the seam review does directly (invariant 8).
- **A separate fix skill** -- rejected. The canonical-findings-document contract
  already makes fixing a general entry point of the one skill (invariant 9); a
  second skill adds recurring cross-skill coordination cost for no new capability.
- **Real graph algorithms for partitioning** (min-cut solvers, AST-level
  dependency extraction) -- rejected. Grep-and-judgment is the designed altitude;
  heavier machinery buys precision the review does not need.

## Where the detail lives

- Concepts, vocabulary, the end-to-end pipeline, and customization mechanics:
  the [User Guide](../skills/multi-review/references/USER-GUIDE.md).
- The coordinator's operational procedure: `SKILL.md` and its reference documents
  (partitioning strategy, template extension, fix discipline, convergence
  evidence).
- Install, update, and development commands: the repo README.
- Host-specific operational invariants when a review is launched from Claude Code
  (sandbox override, background execution, Codex MCP config strictness):
  [`claude-code-host-notes.md`](./claude-code-host-notes.md).
