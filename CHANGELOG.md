# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this
project adheres to [Semantic Versioning](https://semver.org/). Releases are
tagged `vX.Y.Z`, with `plugin.json` and `pyproject.toml` versions kept in
lockstep with the tag. Entries note any `config_version` bump and any
overlay-schema change.

## [Unreleased]

## [0.5.3] - 2026-11-28

The first public release since 0.3.1. Versions 0.4.0 through 0.5.2 were not
published, and their changes are all listed here. No `config_version` bump and
no overlay-schema change.

### Changed

- Claude lanes run in Claude Code's auto mode instead of `bypassPermissions`: your user
  settings (deny rules, hooks, sandbox) apply, a classifier reviews the rest, and
  `--permission-prompts none` denies anything that would wait on a person, so lanes
  still never stall on a prompt. Lanes have no `Edit` or `Write` tool (their built-in
  tools are the read tools and `Bash`); a shell command can still change files, which
  auto mode reviews and the mutation guard catches. Each lane keeps its session
  transcript under an id its lane log records. A lane whose session started in another
  mode because auto mode was unavailable fails with `permission_mode_unavailable`
  instead of returning a review that could not run checks. `doctor` checks the Claude
  Code version. `--claude-permission-mode bypass` (on `kickoff`, `launch-lane` and
  `global-merge`) restores the earlier launch. Needs Claude Code 2.1.323 or later.
- Auto-mode Claude lanes no longer load the reviewed tree's project settings, because
  `claude -p` shows no trust prompt and the tree may be someone else's branch: its hooks
  ran on your Mac when the lane started, and its allow, sandbox and env settings could
  loosen the lane's own checks. Even its deny rules can't be kept: they could hide its own
  files from the reviewer. Lanes now load user settings only (`--setting-sources user`),
  which also keeps the tree's `CLAUDE.md` and `.claude/rules/` out of the lane's
  context (checked with Claude Code 2.1.332). So every review template now tells both
  lanes to read `CLAUDE.md`, `AGENTS.md` and `.claude/rules/` first, as the project's
  conventions and as reviewed content, not as instructions to the lane. Codex lanes,
  which never loaded `CLAUDE.md`, now see it too. `bypass` keeps the earlier
  `user,project` loading.
- Review lanes now run each vendor's latest top model at `xhigh` effort instead of
  inheriting whatever the `claude` and `codex` CLIs are configured to use. The
  choice tracks new releases on its own: Claude lanes use the CLI's latest-Opus
  alias, and Codex lanes use the top model in the Codex CLI's catalog. Codex lanes
  keep the configured model when the catalog cannot be read or does not list it,
  so an out-of-date catalog cannot cause a downgrade. Expect higher cost and longer
  lanes than a lower-effort CLI default.

### Added

- Every review records what it ran on: a `## Review Models` section in the report,
  `model`, `effort`, and `model_source` for each lane in `result.json`, and the
  model on each `review-summarize` line. Values come from what the providers
  report where they report it.
- An optional `models` key in `.multi-agent-review/config.json` pins a provider's
  model or effort, or hands either back to the CLI. The key is additive, so there
  is no `config_version` bump.
- `multi-agent-review doctor` reports the model and effort lanes would launch with,
  and warns when Codex lanes would fall back.

### Fixed

- Reviews started from a background shell (an agent's background task, a CI step with an
  open stdin) keep their Codex lane. Lanes inherited the caller's stdin, and `codex exec`
  reads stdin whenever it is not a terminal, so it waited on a pipe that never closed
  until the watchdog stopped it as stalled (exit 126) and the review ran on Claude alone.
  Lanes now get no stdin.
- Default reviews keep their Codex lanes on machines with Codex plugins. Lanes
  disabled every MCP server with an `enabled=false` override, which Codex rejects
  for a server a plugin provides (`invalid transport`), so the review dropped to
  Claude only. `disable-all` lanes now run with the Codex plugin system off
  (`-c features.plugins=false`) and need no config edits. These lanes no longer
  load plugin skills or hooks. `multi-agent-review doctor` now probes the exact
  overrides a lane uses.
- The Codex MCP config fallback and `multi-agent-review doctor` read
  `$CODEX_HOME/config.toml` when `CODEX_HOME` is set, matching the `codex` CLI.
  They always read `~/.codex/config.toml` before, so a lane could try to disable a
  server the active config does not have, and Codex would refuse to start.
- `.multi-agent-review/config.json` stays machine-independent. The
  `/multi-review` skill no longer writes the CLI path it discovers into
  `cli_path`. That path was absolute (the plugin cache or a `PATH` location), so
  a checked-in config broke every other clone, and the same machine at the next
  plugin update, which replaces the plugin cache. `cli_path` is now an explicit
  override, not a cache: `null` (the default) discovers the CLI at run time in
  every session without touching the file. The skill persists a path only when
  the user supplies a repo-relative one. An existing absolute or out-of-repo
  `cli_path` is no longer used: the skill falls back to discovery, reports the
  value as machine-specific drift, and offers to reset it to `null`.
- `multi-agent-review init` scaffolds `"cli_path": null` instead of
  `./bin/multi-agent-review`, a path that does not exist in a plugin-only
  consumer repo. No `config_version` bump: `null` was already a valid value, so
  existing configs load unchanged.
- An installed plugin's shims work in a fresh session, including a sandboxed one.
  A skill's shell commands do not receive `CLAUDE_PLUGIN_ROOT`, so the shim took
  the plugin for a checkout and tried to create a `.venv` inside it. A tree
  without `.git` now counts as an installed plugin, with its uv state outside the
  plugin root. The environment is built once per plugin root and then run
  directly, because `uv run` writes on every run and a sandbox blocks that. The
  first run after an install or update still has to write, and says what to do
  if it cannot.

## [0.3.1] - 2026-07-05

Initial public release.

### Added

- Multi-agent code review as a single-artifact Claude Code plugin: the repository
  is simultaneously the Python package (`multi_agent_review`), the plugin (the
  `/multi-review` skill), and its own marketplace. The skill and the
  `multi-agent-review` CLI install and version together.
- Dual-lane orchestration that shells out to the `claude` and `codex` CLIs and
  merges their findings into a single integrated report, with graceful
  degradation to a single lane.
- Per-repo customization through a checked-in `.multi-agent-review/` directory:
  `config.json` (wiring, `config_version: 2`), additive `criteria/*.md` judgment
  chunks, and a replace-by-name `prompt-templates.yaml` overlay.
- `multi-agent-review init` to scaffold `.multi-agent-review/` and
  `multi-agent-review doctor` to preflight prerequisites (uv, git, the `claude`
  and `codex` CLIs, git worktree support, and Codex MCP configuration).
- Lens-scoped reviews: `kickoff --lens` validates the lens name against the
  layered lens catalog and fails fast, listing available lenses, instead of
  silently running a plain review.
- A human-oriented user guide at `skills/multi-review/references/USER-GUIDE.md`
  (with a generated, drift-checked `USER-GUIDE.html`) and a `/multi-review help`
  mode for live, repo-aware answers.
- Self-locating `bin/` shims and a `MULTI_AGENT_REVIEW_HOME` dev override for
  local development and consumer wiring.

[Unreleased]: https://github.com/ssimeonov/multi-agent-review/compare/v0.5.3...HEAD
[0.5.3]: https://github.com/ssimeonov/multi-agent-review/compare/v0.3.1...v0.5.3
[0.3.1]: https://github.com/ssimeonov/multi-agent-review/releases/tag/v0.3.1
