# Template Extension Spec

Reference for the `/multi-review` skill agent when injecting context into review and fix prompts.

Source of truth: the template system bundled with `multi-agent-review`.

---

## Available Template Variables

### Reserved (auto-injected by the CLI, cannot be overridden)

**Review templates** (`review.default`, `review.seam`, and lens templates such as `review.security`, `review.data-eng-patterns`):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the worktree being reviewed |
| `$wave` | Wave name passed to `--wave` |
| `$scope` | Scope string (`staged`, `dirty`, or `all`) |
| `$changed_files_md` | Markdown-formatted list of changed files |
| `$provider_name` | Provider name string (injected per lane, e.g., `"Claude"`, `"Codex"`) |

**Merge templates** (`merge.default`):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the worktree being reviewed |
| `$wave` | Wave name passed to `--wave` |
| `$lane_a_report_path` | Absolute path to the first lane's report |
| `$lane_b_report_path` | Absolute path to the second lane's report |
| `$integrated_report_path` | Absolute path for the merged output |
| `$output_report_path` | Alias for `$integrated_report_path` (the merge output destination) |

**Global-merge templates** (`merge.global`, rendered by the `global-merge` subcommand):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the worktree |
| `$wave` | Wave name passed to `--wave` |
| `$input_reports_md` | Markdown bullet list of the per-kickoff integrated report paths passed via `--reports` |
| `$output_report_path` | Absolute path for the canonical findings document (`--output-report`) |

Both `input_reports_md` and `output_report_path` are reserved so a template
author cannot smuggle a different report set or redirect the canonical output
through `--template-vars-json`; the CLI owns the report list and the output
path. Reserved enforcement wins even though `output_report_path` is an optional
variable elsewhere (fix and integrate renders leave it caller-overridable).

`$known_backlog_md` joins the reserved set of review, merge, and global-merge
renders ONLY when `--backlog-path` computed it (see the optional-variables
table below); without the flag it stays skill-injectable.

Attempting to override any reserved variable via `--template-vars-json` causes the CLI to reject the variable and exit with an error.

### Skill-injected / caller-provided (supplied via `--template-vars-json`)

The fix, integrate, and wave-seed renders are driven by the coordinating skill
rather than a CLI subcommand that owns their inputs, so their variables are NOT
CLI-reserved. Only `$worktree` and `$wave` are auto-injected (the base variables
present in every render); every other variable in the tables below must be
supplied by the caller via `--template-vars-json`. A variable the caller does
not supply safe-substitutes to an empty string -- so a fixer prompt missing
`$findings_report_path` or `$fix_scope` renders with no findings report or scope
rather than erroring. The caller owns these; the CLI does not reserve or inject
them.

**Fix templates** (`fix.default`, etc.):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the worktree being fixed |
| `$wave` | Wave name passed to `--wave` |
| `$findings_report_path` | Absolute path to the findings report the fixer should address |
| `$fix_scope` | Scope string describing what the fixer is allowed to touch |
| `$output_report_path` | Absolute path where the fixer should write its output report |

**Integrate templates** (`integrate.default`, etc.):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the integration worktree |
| `$wave` | Wave name passed to `--wave` |
| `$integration_worktree` | Absolute path to the worktree designated for integration |
| `$fixer_branches` | Newline-separated list of branches produced by fix lanes |
| `$findings_report_path` | Absolute path to the findings report being integrated |
| `$output_report_path` | Absolute path where the integrator should write its output report |

**Wave-seed templates** (`wave-seed.default`, etc.):

| Variable | Value |
|---|---|
| `$worktree` | Absolute path to the worktree |
| `$wave` | Wave name passed to `--wave` |
| `$previous_findings_summary` | Summary of findings from the prior wave |
| `$fixes_applied` | Description of fixes applied since the last wave |
| `$unfixed_items` | Items from the prior wave that were not fixed |
| `$regression_watch` | Areas flagged for regression risk |

### Optional (skill-injectable via `--template-vars-json`, default empty string)

All optional variables default to `""` when absent; undefined variables in templates also default to `""` rather than erroring.

| Variable | Used in templates | Purpose |
|---|---|---|
| `$context_seed` | review templates | Project-level awareness injected before review runs; also carries the seam digest in partitioned reviews (see `partitioning-strategy.md`) |
| `$lens_directive` | review templates | User's free-text focus directive (renamed from `$review_focus`) |
| `$review_focus` | project templates not yet migrated | DEPRECATED alias of `$lens_directive`; still accepted. The renderer cross-populates the pair, so injecting the directive under EITHER name is enough for unmigrated project templates to keep receiving it (injecting both is valid but they must match) |
| `$fix_instructions` | merge templates, fix templates | Fix-phase directives injected into the merge/integrator and fixer prompts |
| `$additional_instructions` | all templates | Catch-all for any supplementary instructions |
| `$cross_lane_issues_path` | fix templates | Absolute path to a file listing issues that span both lanes and require coordinated handling |
| `$review_framework_refs` | review templates | Paths or inline text for supplementary review criteria or rubrics (a lens may point this at an external patterns source, as `review.data-eng-patterns` does) |
| `$known_backlog_md` | review and merge templates | Compact digest of the project's durable backlog (one `- <slug> [P2] -- <summary>` line per unresolved entry). CONDITIONALLY RESERVED: when `--backlog-path` is passed (on `kickoff` or `global-merge`) the CLI computes and locks it in every render; without the flag it stays skill-injectable -- the escape hatch for custom (non-file) backlog backends |

---

## How to Inject Variables

Pass a JSON object to `--template-vars-json`. Keys must match `[A-Za-z_][A-Za-z0-9_]*`.

```bash
multi-agent-review kickoff --wave <name> --scope dirty \
  --template-vars-json '{"context_seed": "Watch for thread safety issues in _run.py", "lens_directive": "auth module changes"}'
```

Multiple variables:

```bash
multi-agent-review kickoff --wave auth-hardening --scope staged \
  --template-vars-json '{
    "context_seed": "Recent refactor split SessionStore into two classes; old callers may still reference the monolith.",
    "lens_directive": "session lifecycle and token expiry handling",
    "fix_instructions": "Each lane owns its own worktree branch. Do not touch files outside the changed set. One commit per fix.",
    "additional_instructions": "Flag any place where error messages could leak PII."
  }'
```

Values must be strings. The CLI validates keys before merging, then rejects any key that overlaps with a reserved variable (optional variables are explicitly allowed to be provided).

---

## Available Profiles and Templates

### `default` profile

| Template | Key features |
|---|---|
| `review.default` | Findings-first P0-P3, evidence scope by dependency edges (no fixed file cap), judgment-based findings budget (report everything clearing the bar; summarize the tail past ~10), Intent/Behavior/Documentation section, Residual Risks section |
| `merge.default` | Deduplicates two lane reports, no findings cap, per-finding scope classification, Explicit Disagreements + Cross-lane confidence + Recommended fix order + Out-of-Scope Findings (Backlog) sections |

Optional variables present in `review.default`: `$context_seed`, `$lens_directive`, `$additional_instructions`, `$review_framework_refs` (the deprecated `$review_focus` is not referenced by any packaged template -- the renderer cross-populates it from `$lens_directive` so unmigrated project templates still receive the directive)
Optional variables present in `merge.default`: `$fix_instructions`, `$fix_scope`, `$additional_instructions`

Select a profile with `--template-profile <name>` (default: `default`). Override individual templates with `--review-template-name` or `--merge-template-name`.

### Templates outside the profile

These packaged templates are not wired into a profile; they are selected
directly:

| Template | Selected via | Purpose |
|---|---|---|
| `review.seam` | `--review-template-name review.seam` on the seam kickoff | Built-in seam lens: reviews only the cross-partition interaction surface, with the seam-manifest digest arriving via `$context_seed` |
| `review.security` | the `security` lens (`--review-template-name review.security`) | Adversarial security lens |
| `review.data-eng-patterns` | the `data-eng-patterns` lens | Data-engineering conformance lens; expects `$review_framework_refs` to point at an external patterns source |
| `merge.global` | the `global-merge` subcommand (its default `--merge-template-name`) | Cross-kickoff merge producing the canonical findings document |

---

## Lens Catalog Schema

The catalog YAML accepts an optional top-level `lenses:` mapping and
`default_lens:` key:

```yaml
lenses:
  security:
    description: >-
      Adversarial security review -- injection, authz, secrets handling, ...
    keywords: [security, cyber, authz, injection, secrets]
    review_template: review.security
    # merge_template: merge.security   # optional lens-specific lane merge
default_lens: security                  # optional catalog-level default
```

Validation rules (violations raise a config error at load time):

- `description` -- required, non-empty. Drives discovery and intent matching.
- `keywords` -- optional list of strings; empty by default.
- `review_template` -- required; must name a template in the (merged) catalog.
- `merge_template` -- optional; must exist in the catalog when present.
- `default_lens` -- optional; must name a defined lens.

## Overlay Semantics

The packaged catalog is ALWAYS the base layer. One project-level catalog
overlays it, resolved in this order: explicit `--template-config <path>`, else
`<worktree>/.multi-agent-review/prompt-templates.yaml`, else the legacy
`<worktree>/libs/multi_agent_review/prompt-templates.yaml`. With no overlay,
the packaged catalog applies unchanged.

Merge rules:

- `templates`, `profiles`, and `lenses` merge per key; the overlay wins on
  name collision.
- `preflight_prompt` and `default_lens` override only when the overlay sets
  them.
- Validation runs on the MERGED result, so an overlay may define only its
  custom entries and reference packaged templates (e.g. a project lens whose
  `review_template` is packaged).

Behavior change note for existing `--template-config` users: before overlay
semantics, an explicitly passed catalog was loaded standalone, so a partial
catalog failed validation. It now loads merged with the packaged base -- a
previously invalid partial catalog becomes valid and inherits every packaged
entry it does not override. Full-copy catalogs are unaffected (they overlay to
an identical result).

## Lens Discovery: `list-lenses`

```bash
multi-agent-review list-lenses [--worktree <path>] [--template-config <path>] [--output {text,json}]
```

Emits, per lens: name, description, keywords, `review_template`,
`merge_template`, and source layer (`packaged` | `project`), plus the
effective `default_lens` and the resolved base/overlay catalog paths.
`list-templates` is unchanged and lists raw template and profile names.

## Lens Authoring Guidance

- **Metadata quality is discoverability.** The skill matches user intent
  against `description` and `keywords`; write descriptions that discriminate
  between lenses, not generic blurbs.
- **Keep the scope tight.** A lens states what to attend to AND what to
  ignore (see the "Stay within the ... lens" requirement in the packaged lens
  templates). Overlapping lenses produce duplicate findings that the global
  merge must dedupe -- tight scope is cheaper than dedup.
- **Reuse the standard output headings** (`## Findings`,
  `## Intent vs Behavior vs Documentation`, `## Residual Risks / Test Gaps`)
  so merge templates can consume the lane reports.
- **Include the standard optional variables** (`$lens_directive`,
  `$context_seed`, `$additional_instructions`, `$review_framework_refs`) so
  injection keeps working; a rubric-driven lens should route its authority
  through `$review_framework_refs` (see `review.data-eng-patterns`).
- Define project lenses in the overlay catalog
  (`.multi-agent-review/prompt-templates.yaml`); they merge onto the packaged
  set and show up in `list-lenses` with source `project`.

---

## When to Use Each Variable

**`$context_seed`**
Populate from project memory, recent review findings stored in `tmp/`, known fragile areas, or recent large refactors that touch shared state. Injected before the review prompt body -- treat as ambient background the reviewer should keep in mind throughout. In partitioned reviews this variable also carries the seam digest (each partition kickoff gets its own edges; the seam kickoff gets the full manifest digest -- format in `partitioning-strategy.md`).

**`$lens_directive`** (formerly `$review_focus`)
Pass through verbatim from the user's free-text invocation argument. If the user said "focus on the auth changes" or passed `--focus "auth module"`, put that here. Does not constrain the reviewer to only look at that area -- it signals priority. Injecting either `$lens_directive` or the deprecated `$review_focus` is enough: the renderer cross-populates the pair, so a project template still referencing the old name receives the directive even when only the new name is supplied. Injecting both remains valid, but they must hold the same value (a mismatch is rejected instead of silently choosing one).

**`$fix_instructions`**
Injected into the merge/integrator prompt and into fix prompts. Populate with lane discipline rules from `fix-worktree-pattern.md`: worktree ownership boundaries, which shared resources require coordination, commit message conventions, and what to do before opening a PR.

**`$additional_instructions`**
Context-dependent catch-all. Examples: security-specific directives ("flag PII leakage"), style enforcement, scope restrictions ("do not review generated files"), or any instruction that does not fit the other variables. Present in all templates.

**`$cross_lane_issues_path`**
Path to a file enumerating findings that span both review lanes -- typically written by the merge step and consumed by fix agents that need to coordinate across lane boundaries. Leave empty if single-lane or if no cross-lane coordination is needed.

**`$known_backlog_md`**
The durable-backlog digest that enables the three-way scope classification (in-scope / out-of-scope / known). For `file` backlogs, never inject this yourself -- pass `--backlog-path` and the CLI computes, injects, and reserves it (substituting the placeholder below when the file has no unresolved entries). For `custom` backlogs, compose the digest from the external tracker (one `- <slug> [P2] -- <summary>` line per open item) and inject it here; when the tracker has ZERO open items, inject the exact placeholder `(backlog provided; no unresolved entries)` -- the same string the CLI and `backlog-digest` emit -- so a checked-but-empty backlog stays distinguishable. Empty means "no backlog provided": merge templates then emit the `Not checked (no backlog provided)` sentinel under `## Known Backlog Issues`.

**`$review_framework_refs`**
Supplementary rubrics or criteria references -- e.g., a security checklist path, a style guide excerpt, or a schema spec. Injected into review prompts (a rubric-driven lens routes its external authority through this variable). Leave empty for standard reviews.

---

## Template Selection Logic

- **`default`** -- Standard reviews, all cases. Evidence scope follows dependency edges with no fixed file cap; findings budget is judgment-based (everything clearing the severity/confidence bar, no numeric cap).
- **Lens selection** -- A lens maps to `--review-template-name <lens.review_template>` (and `--merge-template-name <lens.merge_template>` when set). The seam kickoff selects `review.seam` the same way.
- **Direct agent dispatch (no template)** -- When neither the default profile nor a catalog lens fits: craft the prompt inline in the skill agent and dispatch directly without using the template system. Appropriate for highly specialized one-off review tasks where a custom prompt is more accurate than injecting variables into a general-purpose template. If the discipline will recur, author a durable lens instead (see "Lens Authoring Guidance").
