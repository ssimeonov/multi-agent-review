# Multi-Agent Review -- User Guide

This is the single-source-of-truth guide for the multi-agent code review tool:
what a review does, the words it uses, and how to wire a repository to it. It
lives inside the plugin so `/multi-review help` can point you here at any time.

A generated HTML rendering (`USER-GUIDE.html`) sits beside this file for
comfortable reading and is where the diagrams render best. The Markdown you are
reading is the only edited source; the HTML is regenerated from it by
`scripts/build-user-guide.sh`.

Contents:

- [Why another code review plugin?](#why-another-code-review-plugin)
- [Using a review](#using-a-review)
- [Terminology](#terminology)
- [What a review does](#what-a-review-does)
- [Consumption modes](#consumption-modes)
- [Customization](#customization)
  - [Lenses](#lenses)
  - [Backlog kinds](#backlog-kinds)
  - [Criteria chunks](#criteria-chunks)
  - [Prompt-template overlay](#prompt-template-overlay)
- [Lifecycle commands: init and doctor](#lifecycle-commands-init-and-doctor)
- [Template resolution](#template-resolution)
- [Where to go next](#where-to-go-next)

## Why another code review plugin?

- In-session code review subagents are lazy: they succumb to early exit pressure. 
  This plugin supports executing reviews in independent sessions.

- Built-in code review agents lack customization. This plugin supports executing a 
  review across multiple customizable lenses: general correctness, security, and 
  even custom lenses you define, e.g., implementation consistency with code in 
  different repositories.

- Code review quality drops sharply as the change scope increases. This plugin
  automatically partitions large change scopes into independent reviews and
  integrates the findings.

- Different agents, e.g., Claude & Codex, find different issues. This plugin 
  automatically launches reviews across both Claude and Codex on each vendor's
  latest top model at high effort, integrates their findings, and records which
  models ran. See [Choosing review models](#choosing-review-models).

- Code reviews tend to report the same issues over and over again. This plugin can 
  access a durable issue backlog, which you can customize to tie into your 
  projects' issue tracking system, so that you are not distracted by known issues.

- Fixes can introduce issues. This plugin optionally manages fixes on a separate
  branch, one commit per fix, and then automatically reviews the updated codebase.
  The cycle can repeat automatically until no high-priority in-scope issues remain
  (bounded by a three-wave hard cap, since review effectiveness decays).

## Using a review

Ask for a review; get back one severity-ranked findings document -- and, when
you ask for it, applied fixes on a branch.

From a Claude Code session with the plugin installed:

```
/multi-review staged                              # review staged changes
/multi-review                                     # onboarding help in an unconfigured repo
"review my last 3 commits"
"review these files: src/a.py src/b.py"
"review and fix"                                  # also apply the findings in an isolated worktree
```

What you get back:

- **A canonical findings document** -- deduplicated findings ranked P0-P3, each
  classified as in-scope, pre-existing (out of scope), or already tracked in
  your backlog, plus a recommended fix order and residual-risk notes.
- **A backlog that stays current** -- newly discovered out-of-scope issues are
  appended to your durable backlog automatically when one is wired (see
  [Backlog kinds](#backlog-kinds)).
- **Fixes, when requested** -- fixer agents apply findings on an isolated
  branch, one commit per fix, re-validating each finding first, and report what
  was fixed, what was not, and why.

Independent reviewer agents cover the same change and their reports are merged,
so you read one document, not N. The rest of this guide defines the words that
document uses and explains how the pipeline behind it works.

## Terminology

These are the words the reports, prompts, and help output use. They are precise
and not interchangeable. The order below follows how a review naturally
unfolds, so the glossary reads as a story.

- **Lens** -- a named review discipline: what reviewers should attend to,
  rendered as a review template plus optional rubric references. Given a set of
  changes, a review examines them through one or more lenses: general
  correctness (the default), security, data-engineering pattern conformance,
  and so on. You can create new lenses that fit your repository needs.
- **Partition** -- one unit of the scope split when a change is too large to
  review well in one pass: the scope is broken into separate, independent
  reviews, split by logical cohesion rather than directory layout. Partitions
  run in parallel and do not feed each other; each gets its own scope prefix.
- **Seam** -- the cross-partition dependency edges a partitioning cut creates:
  caller/callee pairs, shared data structures, schemas, contracts, and imports
  that span two partitions. Partition boundaries are exactly where integration
  issues hide, so a dedicated seam review covers these edges (a built-in lens
  applied to a computed scope). The seam manifest records every edge; an empty
  manifest is meaningful evidence that the partitions are independent.
- **Lane** -- one agent's path within a single review execution. Different
  agents find different issues, so the same (partition x lens) scope can be
  covered redundantly by provider-backed lanes -- a Claude lane and a Codex
  lane today -- plus a merge lane that reconciles their reports.
- **Template** -- the concrete prompt text that drives a lane, selected by name
  (for example `review.security`, `merge.default`, `merge.global`). Lenses
  point at templates; you rarely name a template directly.
- **Profile** -- a named bundle of template defaults. Only the `default`
  profile ships today; it applies to every review.
- **Global merge** -- for readability, the separate review outputs converge:
  each cell's lanes merge into one integrated report (the lane merge), and when
  a review spans more than one cell (lens x partition x lane), the global merge
  consolidates every integrated report -- partitions x lenses, plus the seam 
  review -- into one canonical findings document.
- **Backlog** -- findings are classified relative to the change under
  review (in scope versus pre-existing/out of scope) and matched against the
  repo's durable record of known, deliberately deferred issues, so the same
  issue is not re-reported review after review. The backlog is how a repo
  keeps that record: a repo file, an external tracker, or none. New
  out-of-scope findings are appended there. See [Backlog kinds](#backlog-kinds).
- **Wave** -- one iteration of the review -> fix -> re-review cycle within a
  partition. Fixes can introduce issues of their own, so a follow-up review
  runs as a new wave, seeded with what the previous wave found and fixed. Waves
  run sequentially; the CLI's `--wave` flag names a single kickoff invocation
  -- one wave of one matrix cell.
- **Criteria chunk** -- a repo-specific Markdown file of review judgment
  (severity norms, "this pattern is intentional here", extra criteria) that is
  appended to lane prompts. Frontmatter can scope a chunk to named lenses
  and/or templates; unscoped chunks apply everywhere. See
  [Criteria chunks](#criteria-chunks).

## What a review does

A review is a pipeline. Small reviews collapse most of it; large ones use all of
it. End to end:

1. **Scope** -- decide what to review (staged changes, dirty tree, a commit
   range, an explicit file list, or the whole repo).
2. **Partition x lens matrix** -- the change is split into cohesive partitions
   when its parts are better reviewed independently; each partition is reviewed
   under one or more lenses. One review unit is dispatched per (partition x
   applicable lens) cell, plus a seam review when partitions share edges.
   Partitioning typically triggers above ~1000 changed LOC, but that figure is a
   heuristic, not a floor: cohesion decides, and a smaller change with clearly
   independent parts can partition too. A small cohesive change stays one cell.
3. **Review** -- each cell is reviewed by one or more provider-backed lanes (a
   Claude lane and a Codex lane today). When both providers are available the
   lanes run redundantly, covering the same scope from independent perspectives;
   when one is missing or fails its preflight, the review degrades to a single
   lane automatically.
4. **Lane merge** -- when more than one lane ran, their reports are merged into
   one integrated report, with cross-lane deduplication and per-finding scope
   classification. A single-lane run skips this merge; its report is marked
   degraded (structurally canonical, but without cross-lane classification).
5. **Global merge** -- when a review spans more than one cell, every integrated
   report is consolidated into a single canonical findings document. Single-cell
   reviews skip this; their integrated report is already canonical.
6. **Fix** (optional, on explicit request) -- fixer agents apply the findings in
   an isolated worktree, one fix per commit, re-validating each finding against
   the current state before touching it.
7. **Iterate** (optional) -- re-review the changed files in a fresh wave, seeded
   with what the previous wave found and fixed, until findings converge or a hard
   cap is reached.

Each phase runs in a fresh agent context. Review quality decays within a single
long-running context, so a new context per phase keeps detection high.

### Diagram: how the concepts relate

Structure and cardinality, not execution order: how partitions, seams, lenses,
templates, profiles, lanes, waves, the global merge, and the backlog relate.

```mermaid
%%{init: {"flowchart": {"rankSpacing": 65, "nodeSpacing": 45}} }%%
flowchart TD
    R["Review scope"]
    P["Partition"]
    SM["Seam"]
    W["Wave"]
    C["Cell: partition x lens"]
    L["Lens"]
    LN["Lane: claude, codex, merge"]
    T["Template"]
    PR["Profile"]
    CC["Criteria chunk"]
    GM["Global merge"]
    CF["Canonical findings document"]
    BL["Backlog"]

    R -->|"splits into 1..N"| P
    P -->|"cut creates"| SM
    P -->|"iterates over 1..3 waves"| W
    W -->|"each dispatches cells"| C
    L -->|"1..N apply per partition"| C
    SM -->|"reviewed as its own cell"| C
    C -->|"covered redundantly by"| LN
    L -->|"points at"| T
    PR -->|"bundles default"| T
    T -->|"drives"| LN
    CC -->|"scoped, appended to"| LN
    LN -->|"lane merge, then"| GM
    GM -->|"consolidates cells into"| CF
    BL -->|"consulted to classify"| GM
    CF -->|"appends new out-of-scope"| BL
    CF -.->|"after fixes, seeds re-review"| W
```

### Diagram: kickoff to merge

The execution flow of one review, top to bottom; the dashed bypass is the
single-cell collapse and the tail is the optional fix-and-iterate cycle.

```mermaid
flowchart TB
    scope["Scope<br>staged, dirty, commit range,<br>file list, or whole repo"]
    matrix{{"Partition x lens matrix<br>split into cohesive partitions,<br>one cell per partition x applicable lens"}}
    scope --> matrix

    subgraph cell["Each partition x lens cell"]
        direction TB
        claude["Claude lane"]
        codex["Codex lane"]
        lanemerge["Lane merge<br>integrated report"]
        claude --> lanemerge
        codex --> lanemerge
    end

    seam["Seam cell<br>dispatched when the seam manifest<br>is non-empty; own lanes + lane merge"]

    matrix -->|"per partition x lens"| claude
    matrix --> codex
    matrix -->|"cross-partition edges"| seam

    global["Global merge<br>consolidate every integrated report"]
    lanemerge --> global
    seam --> global

    canonical["Canonical findings document<br>findings ranked P0-P3, scope-classified"]
    global --> canonical
    lanemerge -.->|"single-cell review:<br>skip global merge"| canonical

    backlog["Backlog<br>append new out-of-scope findings<br>to the durable record"]
    canonical --> backlog

    fix["Fix, optional<br>fixer agents apply findings,<br>one commit per fix"]
    canonical --> fix

    nextwave["Iterate, optional: a NEW WAVE<br>re-runs this whole flow<br>over the files the fixes changed"]
    fix -.-> nextwave
```

## Consumption modes

The same codebase is delivered three ways. Pick by where you are running from.

- **Plugin (primary).** Install the Claude Code plugin from the marketplace. The
  `/multi-review` skill and the `multi-agent-review` CLI arrive together and are
  versioned atomically -- no separate CLI install, no version skew between the
  skill and the engine it drives. This is what most users want.
- **CLI-only (CI, Makefiles, non-Claude terminals).** Install just the binary
  with `uv tool install`. You get `multi-agent-review` and `review-summarize` on
  `PATH`; you do not get the coordinating skill. Use this where there is no
  Claude Code session to host the skill.
- **Development.** Point `MULTI_AGENT_REVIEW_HOME` at a checkout of this repo.
  Every shim honors that override first, so CLI edits in the checkout take effect
  immediately with no reinstall.

The repo README covers the exact install, update, and development commands for
each mode; this guide stays focused on concepts and customization.

## Customization

All per-repo behavior lives in one directory, checked into the repo being
reviewed. The skill and CLI read it at runtime; nothing is copied into the repo
by an installer.

```
.multi-agent-review/
  config.json            # wiring layer (declarative values)
  criteria/*.md          # additive repo-specific review judgment (new)
  prompt-templates.yaml  # optional replace-by-name overlay of packaged prompts
```

### config.json (the wiring layer)

Declarative values with unambiguous right answers. The file is checked in and
shared by every clone, so every value in it must be machine-independent:
repo-relative paths, names, and settings, never absolute paths. A ready-to-copy
example lives at `examples/multi-agent-review-config.example.json`; copy it to
`.multi-agent-review/config.json` (or run `multi-agent-review init` to scaffold
the same schema in place). The full schema:

```json
{
  "config_version": 2,
  "cli_path": null,
  "worktree_root": ".review-worktrees",
  "review_standard_path": null,
  "default_lens": null,
  "backlog": null
}
```

- `config_version` -- schema version, currently `2`. The skill checks it on every
  invocation. If it is missing or lower than `2`, the skill offers to migrate the
  file forward. If it is higher than `2`, the config came from a newer plugin
  than the installed skill; update the plugin (`/plugin update`) rather than
  editing the version down. This check replaces the silent config drift the older
  copy-based distribution suffered.
- `cli_path` -- optional override for the `multi-agent-review` binary, as a path
  relative to the repo root. Default `null`: the skill discovers the CLI at run
  time in every session -- the installed plugin's bundled shim, then `PATH`, then
  a consumer `./bin/` shim -- and never writes what it finds back to this file.
  Set it only when the repo carries its own shim that the skill should use, such
  as `./bin/multi-agent-review`. Do not put an absolute path here: a path such as
  a plugin-cache directory is bound to one machine and one plugin version (the
  cache is replaced on every plugin update), so it breaks every other clone. For
  a machine-local CLI, set `MULTI_AGENT_REVIEW_HOME` or `uv tool install` the
  package instead. If the skill finds an absolute or out-of-repo value, it does
  not use it: it falls back to discovery, reports the value as machine-specific
  drift, and offers to reset it to `null`.
- `worktree_root` -- directory under which both the engine's isolated review
  worktrees AND the skill's fix worktrees are created, plus the cleanup that
  manages them (default `.review-worktrees`, relative to the repo root).
- `review_standard_path` -- path to a project review-standard document (coding
  standards, review checklists) fed to reviewers. Default `null`.
- `default_lens` -- the lens applied when the user does not name one. Default
  `null` (fall through to the catalog default, then the packaged default). See
  [Lenses](#lenses).
- `backlog` -- how the project tracks its durable backlog. Default `null` (not yet
  resolved). See [Backlog kinds](#backlog-kinds).
- `models` -- per-provider model and effort overrides. Omit it to track the latest
  models automatically. See [Choosing review models](#choosing-review-models).

Every key except `config_version` is optional with a sensible default. Keys whose
name begins with `_` are inline documentation written by `init` and are ignored.

#### Choosing review models

Reviews follow each vendor's latest top model on their own, so a new release
needs no change here. Claude lanes use the CLI's latest-Opus alias. Codex lanes
use the model the Codex CLI's catalog ranks first. Keeping the CLIs up to date is
what keeps reviews current, because a CLI only knows the models of its own era.

If the Codex catalog cannot be read, or it does not list the model in your Codex
config, Codex lanes keep your configured model instead of risking a downgrade,
and the review says so. `multi-agent-review doctor` shows what lanes would run
right now.

To override the automatic choice in a repo, set `models` in `config.json`:

```json
{
  "models": {
    "codex": {"model": "<model id>", "effort": "high"},
    "claude": {"model": null, "effort": null}
  }
}
```

Each provider and field is optional. A value pins that setting, `null` hands it
back to the CLI's own configuration, and leaving it out keeps the automatic
choice. A pin stops tracking new releases, so prefer the automatic choice unless
a repo needs a specific model. Lanes read this from the review worktree, so commit
the change before it takes effect.

Every review records what it ran on: the `## Review Models` section of the report,
the `model` and `effort` of each lane in `result.json`, and the summary tree. These
come from what the providers reported where they report it, so an alias shows as
the model it resolved to.

Composition is **additive by default, replace by name**: repo judgment chunks
append to the built-in prompts, and a repo overlay entry whose name matches a
packaged entry replaces it.

#### Diagram: how customization layers

Thick edge = replace by name; dashed edge = additive append. The config.json
wiring layer neither replaces nor appends prompt text -- it selects and injects.

```mermaid
flowchart TB
    PKG["Packaged catalog<br>(prompt-templates.yaml in the package)"]
    OVR["Repo overlay<br>(.multi-agent-review/prompt-templates.yaml)"]
    CAT["Effective catalog<br>(templates, profiles, lenses)"]
    CFG["config.json<br>(wiring layer)"]
    TPL["Selected lens template<br>(built-in content)"]
    CRIT["Criteria chunks<br>(.multi-agent-review/criteria/*.md)"]
    BLG["Backlog digest"]
    PROMPT["Lane prompt"]

    PKG -->|"base"| CAT
    OVR ==>|"replaces by name"| CAT
    CAT -->|"lens template"| TPL
    CFG -->|"default_lens selects"| TPL
    TPL --> PROMPT
    CRIT -.->|"appends (additive)<br>frontmatter scoping"| PROMPT
    CFG -->|"backlog"| BLG
    BLG -->|"injects digest"| PROMPT

    classDef base fill:#eef2ff,stroke:#5566aa,color:#111;
    classDef repo fill:#e8f7ec,stroke:#4a8a5a,color:#111;
    classDef wire fill:#fff6da,stroke:#997711,color:#111;
    class PKG,CAT,TPL base;
    class OVR,CRIT repo;
    class CFG,BLG wire;
```

### Lenses

A lens is a named review discipline. The catalog ships packaged lenses (general
correctness is the default; security and others may be present) and any repo can
add or replace lenses through the overlay. Enumerate the effective catalog:

```bash
multi-agent-review list-lenses --output json
```

Each entry reports its name, description, keywords, review template, an optional
merge template, and its source layer (`packaged` or `project`). Project lenses --
those you define in `.multi-agent-review/prompt-templates.yaml` -- show
`source: project` and either add a new lens or replace a packaged one by name.

`config.json`'s `default_lens` names the lens applied when the user does not
request one. It is read by the review skill (the coordinating agent), not by the
CLI: at dispatch the skill selects the matching lens templates and passes
`--lens <name>` so any lens-scoped criteria chunks apply. When the config key is
`null`, the skill falls through to the catalog-level `default_lens`, then to the
packaged default template.

When you ask for a lens that matches no catalog entry, the skill never silently
picks a near miss. It offers two paths: a one-off (inject your request verbatim
as a free-text directive into the default lens) or a durable one (draft a new
lens into the repo overlay so it becomes a version-controlled team artifact).
The CLI enforces the same discipline: `kickoff --lens <name>` rejects a name
missing from the catalog with exit 2 and the list of available lenses, instead
of silently running a plain review with no lens-scoped criteria.

### Backlog kinds

The backlog is the durable record of known, deliberately deferred issues. It is
consulted at review time so findings can be classified three ways -- in-scope,
out-of-scope (new pre-existing issues), and known (already tracked) -- and it is
where new out-of-scope findings are recorded so they land somewhere durable
instead of an ephemeral per-review file.

`config.json`'s `backlog` key chooses one of three kinds. Like `default_lens`, it
is read by the skill, not the CLI.

- `{"kind": "file", "path": "BACKLOG.md"}` -- a backlog file at the repo root.
  **Fully automated.** The CLI digests the file into review and merge prompts via
  `--backlog-path`, enabling the three-way classification, and the skill appends
  new out-of-scope findings via `multi-agent-review backlog-append` (append-only,
  deduplicated by slug, safe to re-run). Choose this when your backlog is a file
  in the repo.
- `{"kind": "custom", "instructions": "..."}` -- an external tracker (Jira,
  Notion, ...). **Most flexible, least automated.** The skill follows your
  free-form instructions to query the tracker, composes the digest itself and
  injects it via the `known_backlog_md` template variable, and pushes new entries
  per your instructions. Choose this when the source of truth lives outside the
  repo.
- `{"kind": "none"}` -- no durable backlog. New out-of-scope findings land only in
  the ephemeral per-review artifact and nothing persists across reviews.
  **Simplest.** Choose this when you do not want a durable backlog; the skill
  never re-asks.

When `backlog` is `null`, the skill looks for a root `backlog.md`
(case-insensitive; `BACKLOG.md` is the common spelling) via
`multi-agent-review backlog-digest`, persists `kind: file` if it finds one, and
otherwise asks you once.

### Criteria chunks

Criteria chunks are the primary customization surface, because review
customization is judgment-shaped prose, not config values. Drop Markdown files
into `.multi-agent-review/criteria/`; their bodies are appended to lane prompts
after the built-in template content. Use them for domain severity norms,
"this pattern is intentional here, do not flag it" guidance, and extra criteria.

- Files are discovered as `criteria/*.md`, sorted by filename, and appended in
  that order (name them `10-...`, `20-...` to control ordering). A file whose
  name does not end in `.md` -- for example the `example.md.disabled` that `init`
  writes -- is never discovered, so it injects nothing until you rename it.
- Optional leading YAML frontmatter scopes a chunk:

  ```markdown
  ---
  lenses: [security]
  templates: [review.security]
  ---
  Treat any string interpolation into a shell command as P0 here.
  ```

  A scoped axis matches only when the lane's value is named; an unscoped axis
  (omitted) always matches. A chunk with no frontmatter applies to every lane. A
  lens-scoped chunk requires the skill to pass `--lens` at dispatch (it does),
  and never applies to a lane that has no lens.
- Malformed frontmatter is never silently dropped: the chunk degrades to unscoped
  (applies everywhere) and a warning is printed, so your prose still reaches the
  reviewers.

### Prompt-template overlay

`.multi-agent-review/prompt-templates.yaml` is the rarer "a built-in prompt is
wrong for us" surface. The packaged catalog is the base; your overlay merges per
key over `templates`, `profiles`, and `lenses`, and a repo key that matches a
packaged key replaces it. Define only the entries you are adding or changing --
everything else is inherited, so packaged fixes keep flowing.

Every packaged review, merge, fix, and integrate template carries a
report-hygiene instruction telling the agent to write plain ASCII punctuation
only. An overlay that fully replaces one of these templates should keep that
instruction.

## Lifecycle commands: init and doctor

- `multi-agent-review init` scaffolds `.multi-agent-review/` in the current repo:
  a commented `config.json` (with `config_version: 2` and all keys documented
  inline) and a disabled example criteria chunk (`criteria/example.md.disabled`).
  It never overwrites existing files, prints one `created`/`skipped` line per
  file, and is safe to re-run. `--worktree <dir>` targets a repo other than the
  current directory.

  ```bash
  multi-agent-review init
  ```

- `multi-agent-review doctor` preflights the prerequisites no marketplace can
  install: the `claude` and `codex` CLIs on `PATH`, Codex MCP configuration in
  `~/.codex/config.toml` (or `$CODEX_HOME/config.toml` when `CODEX_HOME` is set),
  `uv`, and git worktree support; it also warns when the
  `CLAUDECODE` sandbox override will be needed. The skill runs it on first use in
  a repo and surfaces any failure with fix instructions instead of failing
  mid-review.

  The MCP check validates that Codex can actually use its config, not merely
  that one exists. When the `codex` CLI is on `PATH`, doctor runs two checks
  using up to three `codex` calls, each bounded by a 10-second timeout, so this
  check alone can take 30 seconds. They match the two states that degrade a
  real kickoff's codex lane to claude-only (`mcp_failure`):

  - **Load** (one call): `codex mcp list --json`. A failure here warns with
    repair guidance -- no `--mcp-mode` setting can bypass a config Codex cannot
    load, because kickoff's own MCP discovery runs this listing too, with
    `-c features.plugins=false` added in default (disable-all) mode. Doctor
    stops at this failure, so it does not predict what kickoff's fallback to
    the server names in `config.toml` would do.
  - **Override-apply** (two calls): the discovery a default (disable-all)
    kickoff runs, then the listing again under the exact overrides that kickoff
    emits: `-c features.plugins=false`, then
    `-c mcp_servers.<name>.enabled=false` for every server still listed. Turning
    the Codex plugin system off keeps plugin-provided servers out of the lane,
    so they need no config edit; the lane also skips plugin skills and hooks.
    Codex validates config more strictly at override-apply time, so a config
    that lists fine (for example one carrying an invalid server transport) can
    still refuse to start under kickoff's overrides. This failure warns with
    the allowlist escape hatch --
    `--mcp-mode allowlist --mcp-allow <every server codex mcp list reports>`
    plus the matching merge-lane flags -- which works precisely because a full
    allowlist emits zero overrides. The list must include plugin servers:
    allowlist mode keeps plugins on, so an off-list one fails the same way.

  Without `codex` on `PATH` the check falls back to a static parse of
  `config.toml`.

  ```bash
  multi-agent-review doctor --output json
  ```

  JSON output is `{"ok": <bool>, "checks": [{"name", "status", "detail", "fix"}]}`
  with each `status` one of `ok`, `warn`, or `fail`. The exit code is non-zero
  only when a check fails; a warning (for example the sandbox advisory) does not
  block.

## Template resolution

The prompt-template catalog for a review resolves as a layered overlay: the
catalog packaged with `multi_agent_review` is always the base, and one
project-level catalog overlays it (overlay entries win on name collision;
`templates`, `profiles`, and `lenses` merge per key, while single-valued keys
override only when the overlay sets them). The overlay is resolved in this order,
first hit wins:

1. `--template-config <path>` (explicit CLI override).
2. `<worktree>/.multi-agent-review/prompt-templates.yaml` (the repo overlay
   above).
3. `<worktree>/libs/multi_agent_review/prompt-templates.yaml` (legacy monorepo
   location, kept for compatibility).

With no overlay, the packaged catalog applies unchanged.

## Where to go next

- **Repo README** -- install, update, development, and deployment workflows for
  all three consumption modes.
- **`SKILL.md`** (this file's neighbor, `skills/multi-review/SKILL.md`) -- the full
  coordinator contract the skill follows: scope resolution, dispatch matrix, fix
  coordination, convergence.
- **`references/help.md`** -- the help-mode dispatch guide the skill loads for
  `/multi-review help`.
- **`references/partitioning-strategy.md`** -- the logical clustering procedure,
  seam manifest schema, canonical findings document contract, and backlog format.
- **`references/template-extension-spec.md`** -- the template variable interface,
  injection patterns, and lens catalog schema.
- **`references/fix-worktree-pattern.md`**,
  **`references/fix-discipline.md`** -- the fix lifecycle: worktree topology,
  lane isolation, commit discipline.
- **`references/convergence-evidence.md`** -- the empirical thresholds behind the
  convergence rules.

You can always ask the skill for a live, repo-aware answer with `/multi-review help`
(or `/multi-review help lenses`, `/multi-review help backlog`, `/multi-review help config`).
