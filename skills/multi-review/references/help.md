# Help Mode Dispatch Guide

Loaded by SKILL.md Section 0 when the user asks about the skill (`/multi-review help
[topic]`, `/multi-review --help`, "what can the review skill do", ...) or when a bare
`/multi-review` lands in an unconfigured repo. Help NEVER launches or mutates a review:
no `kickoff`, `launch-lane`, `global-merge`, or `backlog-append`. Read-only CLI
is allowed to tailor the answer to the current repo.

This file and the user guide hold the help prose. Keep it out of `SKILL.md`,
whose body loads on every review invocation.

## Always: report the installed user guide path

Every help response ends by telling the user the absolute path of the installed
user guide, in both formats, so they can read it themselves:

- `<skill-root>/references/USER-GUIDE.md` (GitHub-renderable markdown, the edited
  source)
- `<skill-root>/references/USER-GUIDE.html` (generated rendering; best for the
  diagrams)

Resolve `<skill-root>` from the skill's own installed location at runtime:

1. When `${CLAUDE_PLUGIN_ROOT}` is set (running from an installed plugin), the
   skill root is `${CLAUDE_PLUGIN_ROOT}/skills/multi-review`.
2. Otherwise (development checkout), use the directory this `SKILL.md` /
   `references/` lives in -- the `skills/multi-review` directory of the plugin repo.

Emit the resolved absolute paths, not the `<skill-root>` placeholder. If the
guide files are not present yet (a checkout ahead of the docs build), still print
the two paths as their canonical locations and note they render once the docs
build has run.

> Note (worktree state): `USER-GUIDE.md` and `USER-GUIDE.html` are produced by
> the documentation phase and may not exist yet in every checkout. The paths
> above are their canonical, stable locations regardless.

## Topic dispatch

Match the user's topic; when none is given, give the capability overview plus the
guide path. Every branch is repo-aware -- inspect the current repo and tailor.

### No topic / "what can this do" -> capability overview

Summarize from `SKILL.md`, then point at the guide. Structure:

```
## Review Skill -- Capabilities

Phases:      scope -> partition x lens matrix -> review -> merge -> global merge -> (fix) -> (iterate)
Terminology: lane = one agent's path; partition = independent scope split;
             wave = one review->fix iteration; lens = named review discipline;
             seam = cross-partition edges
Profiles:    default
Lenses:      run `list-lenses` for the catalog (packaged + repo overlay)
Scope:       staged, dirty, all, explicit file list, commit range

### Quick examples
- "review staged changes"                  -- review what is staged
- "review last 3 commits"                  -- review recent work
- "review these files: src/a.py src/b.py"  -- explicit scope
- "review and fix"                         -- review + apply fixes in a worktree

User guide: <absolute USER-GUIDE.md path>
            <absolute USER-GUIDE.html path>
```

Adapt the counts/labels to what you actually find. Report purpose (why the skill
exists), the capability summary, a short command cheatsheet, and example prompts.

### `help lenses` -> live lens catalog

Run the resolved CLI:

```bash
multi-agent-review list-lenses --output json
```

Report:

- Each packaged lens: name, description, keywords, review template (and merge
  template when set).
- The effective `default_lens` from the payload.
- Any repo overlay overrides in effect: entries whose `source` is `project` come
  from the repo's `.multi-agent-review/prompt-templates.yaml` and either add a new
  lens or replace a packaged one by name. Call those out explicitly ("`security`
  is overridden by this repo's overlay").
- `overlay_config_path` from the payload if present, so the user knows which file
  supplies the overrides.

### `help backlog` / no backlog configured -> explain the kinds

If `.multi-agent-review/config.json` has `backlog: null` (or the repo is
unconfigured), explain that the backlog is the durable record of known,
deliberately deferred issues, consulted at review time to classify findings as
new vs already-known and used as the destination for new out-of-scope findings.
The three kinds and what each buys:

- `{"kind": "file", "path": "BACKLOG.md"}` -- a repo file. Fully automated: the
  CLI digests it into review/merge prompts (`--backlog-path`) for three-way
  scope classification, and appends new out-of-scope findings for you
  (`backlog-append`, dedup by slug).
- `{"kind": "custom", "instructions": "..."}` -- an external tracker (Jira,
  Notion, ...). You (the skill) query it and push entries per the instructions,
  composing the digest yourself. No dedicated backend; most flexible, least
  automated.
- `{"kind": "none"}` -- no durable backlog. New out-of-scope findings land only in
  the ephemeral per-review artifact. Simplest; nothing persists across reviews.

Offer to set one ("tell me the path and I will wire `kind: file`").

### `help config` / repo state questions

Report what wiring the repo has: presence of `.multi-agent-review/config.json`,
its `config_version`, `cli_path`, `default_lens`, `backlog`, any `models`
override, and whether a legacy `config/review-config.json` is still in place. Use
the repo-state branches below.

Keep the configured `cli_path` and the discovered CLI apart; never present one as
the other:

- **Configured** -- the value in the file. `null` means auto-discovery (the
  normal case). A repo-relative value is an explicit override, valid in every
  clone. An absolute, `~`-prefixed, or out-of-repo value is machine-specific
  drift: say so, explain that the file is checked in and shared, and offer to
  reset it to `null` (SKILL.md "CLI Discovery").
- **Discovered** -- the CLI this session actually resolved, and which discovery
  step found it (configured override, plugin shim, `PATH`, or repo `./bin/`).
  This is session state. Report it; never write it to the config.

## Repo-aware branches (apply in any topic)

### No `.multi-agent-review/` present

Explain the per-repo layout, then offer to scaffold it:

```
.multi-agent-review/
  config.json            # wiring: cli_path, worktree_root,
                         #         review_standard_path, default_lens, backlog,
                         #         models, config_version
  criteria/*.md          # additive repo-specific review judgment (appended to
                         #         lane prompts; frontmatter can scope by lens/template)
  prompt-templates.yaml  # optional replace-by-name overlay of packaged templates/lenses
```

Offer to run `multi-agent-review init`, which writes a commented `config.json`
(`config_version: 2`) and a disabled example criteria chunk without overwriting
anything. If only a legacy `config/review-config.json` exists, offer the
migration instead (see next).

### Stale or missing `config_version`

The skill expects `config_version: 2`.

- Legacy `config/review-config.json` only: explain that config moved to
  `.multi-agent-review/config.json`, and offer to migrate -- copy the legacy
  values into the new path and set `config_version: 2`, carrying `cli_path` over
  only when it is repo-relative (otherwise `null`). The engine still reads the
  legacy path but prints a deprecation notice each run; migrating silences it.
- `config_version` missing or `< 2`: explain what the current schema adds and
  offer to bring the file up to `2`.
- `config_version > 2`: the config came from a newer plugin than this skill. Tell
  the user to update the plugin (`/plugin update`); do not edit the config down.

## After answering

Close every help response with the two absolute user-guide paths (see the top of
this file). That is the minimum-behavior contract: the user always leaves help
knowing where the full guide lives.
