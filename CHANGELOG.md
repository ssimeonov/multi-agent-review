# Changelog

All notable changes to this project are documented here.

The format is based on [Keep a Changelog](https://keepachangelog.com/), and this
project adheres to [Semantic Versioning](https://semver.org/). Releases are
tagged `vX.Y.Z`, with `plugin.json` and `pyproject.toml` versions kept in
lockstep with the tag. Entries note any `config_version` bump and any
overlay-schema change.

## [Unreleased]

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

[Unreleased]: https://github.com/ssimeonov/multi-agent-review/compare/v0.3.1...HEAD
[0.3.1]: https://github.com/ssimeonov/multi-agent-review/releases/tag/v0.3.1
