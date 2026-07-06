# multi-agent-review

Sophisticated, highly customizable multi-agent code review as a Claude Code plugin.
Dual-lane (Claude + Codex) review orchestration bundled with its CLI engine.
This repository is simultaneously the Python package (`multi_agent_review`),
the Claude Code plugin (the `/multi-review` skill), and its own marketplace --
installing the plugin brings the skill and the CLI together, versioned as one artifact.

Public releases are tagged `vX.Y.Z`; the first public release is `v0.3.1`. Public
`main` is the release stream: every commit on it is a tagged snapshot, and
`plugin.json` and `pyproject.toml` carry the same version as the tag.

## Install

### Plugin (primary)

From a Claude Code session, add the marketplace from GitHub, then install:

```
/plugin marketplace add ssimeonov/multi-agent-review
/plugin install multi-agent-review@multi-agent-review
```

The skill and the CLI arrive together. To pin a specific release, point the
marketplace entry at a `vX.Y.Z` tag.

### CLI (CI, Makefiles, non-Claude terminals)

Where there is no Claude Code session to host the skill, install just the binary:

```bash
uv tool install git+https://github.com/ssimeonov/multi-agent-review@v0.3.1
```

Omit the tag to track the latest release:

```bash
uv tool install git+https://github.com/ssimeonov/multi-agent-review
```

This exposes `multi-agent-review` and `review-summarize` on PATH. Consumer `bin/`
shims (see `examples/consumer-bin-shims/`) resolve to these, so Makefile
`review.*` targets keep working. See the
[User Guide](skills/multi-review/references/USER-GUIDE.md) for the consumption modes.

## User guide

**New here? Read the [User Guide](skills/multi-review/references/USER-GUIDE.md).** It
covers why another code review plugin is necessary, what a review does end to end, and
how to customize behavior in a repository via `.multi-agent-review/`.

For a live, repo-aware answer from inside a session, run `/multi-review help` (or
`/multi-review help lenses`, `/multi-review help backlog`, `/multi-review help config`).

## Prerequisites

- [uv](https://docs.astral.sh/uv/)
- git
- `claude` CLI (Claude Code) on PATH for Claude-backed lanes
- `codex` CLI on PATH for Codex-backed lanes

`multi-agent-review doctor` checks all of these (plus Codex MCP config and git
worktree support) and prints a fix for anything missing. The `/multi-review` skill runs
it automatically on first use in a repo.

## Architecture

```
.claude-plugin/plugin.json       plugin manifest (name: multi-agent-review)
.claude-plugin/marketplace.json  self-hosted marketplace (name: multi-agent-review)
skills/multi-review/             generic coordinator skill (loaded from the
                                 installed plugin; never copied into a consumer)
bin/multi-agent-review           plugin/checkout shim (see resolution order below)
bin/review-summarize             deterministic result formatter shim
src/multi_agent_review/          dual-lane orchestration: kickoff, lane runner,
                                 prompt templates, merge, status/debug, summarize
pyproject.toml                   package + console scripts (version lockstep target)
```

`multi_agent_review` runs its own lane runner with a deliberately minimal child
environment and shells out to the `claude` / `codex` CLIs directly; it never
talks to provider APIs. It has no dependency on any external agent-delegation or
collaboration framework; the lane runner is self-contained.

Entry points (each is a console script plus a self-locating `bin/` shim):

- `multi-agent-review` -- kickoff / global-merge / status / debug /
  cleanup-review-worktrees / launch-lane / list-templates / list-lenses / init /
  doctor / backlog-digest / backlog-append
- `review-summarize` -- deterministic formatter for kickoff `result.json`

See [docs/architecture.md](docs/architecture.md) for the durable design intent and
invariants.

## Running a review

From inside a Claude Code session with the plugin installed, drive it through the
skill (this is the intended path):

```
/multi-review          # onboarding / help in an unconfigured repo
/multi-review staged   # review staged changes
```

Or drive the CLI directly (from a checkout, or with the binary on PATH):

```bash
multi-agent-review init                                     # scaffold .multi-agent-review/
multi-agent-review kickoff --wave my-wave-01 --scope staged --review-worktree auto
multi-agent-review status --wave my-wave-01
review-summarize tmp/collaborations/jobs/my-wave-01/result.json
```

The integrated report lands at `tmp/reviews/my-wave-01-integrated.md`. Running
from inside a Claude Code session requires the sandbox override documented in
`docs/claude-code-host-notes.md`.

## How updates flow

Updates are a two-step consumer model:

1. **Marketplace refresh** -- `/plugin marketplace update multi-agent-review`
   (or all marketplaces with no name) re-clones the catalog. Claude Code also
   runs background auto-updates at startup.
2. **Plugin update** -- `/plugin update` (and the startup auto-update) compares
   the plugin's resolved version to the installed one and reinstalls if it
   changed. Version resolution precedence: `version` in `plugin.json` ->
   `version` in the marketplace entry -> the git commit SHA of the plugin source.

Because public `main` is the release stream, tracking the marketplace gets the
latest release; pin a specific release by pointing the marketplace entry (or the
CLI install) at a `vX.Y.Z` tag.

## Development

For working on the tool itself.

```bash
git clone https://github.com/ssimeonov/multi-agent-review.git
cd multi-agent-review
uv sync
```

The `bin/` shims are self-locating; call them from anywhere in the checkout with
no activation:

```bash
bin/multi-agent-review list-lenses
bin/multi-agent-review doctor
```

### Live CLI iteration (dev override)

Export `MULTI_AGENT_REVIEW_HOME` pointing at your checkout. Every shim honors it
first, so CLI source edits take effect immediately with no reinstall -- including
when the shim runs from an installed plugin or a consumer repo:

```bash
export MULTI_AGENT_REVIEW_HOME=/path/to/multi-agent-review
```

Shim resolution order is a stable public contract, and there are two shim
flavors with different fallbacks:

- The repository/plugin shim (`bin/multi-agent-review` in this repo, also what
  an installed plugin runs): `MULTI_AGENT_REVIEW_HOME` dev override first, then
  `CLAUDE_PLUGIN_ROOT` (running from an installed plugin), then self-locating
  checkout mode (resolve the repo root from the shim's own location).
- The consumer shim (`examples/consumer-bin-shims/multi-agent-review`, copied
  into other repos' `bin/`): `MULTI_AGENT_REVIEW_HOME` first, then the first
  non-shim `multi-agent-review` on PATH (the `uv tool install` binary), and if
  neither resolves it exits 127 with an install hint.

### Testing plugin/skill behavior locally

Add the checkout itself as a local marketplace, then install from it:

```
/plugin marketplace add /path/to/multi-agent-review
/plugin install multi-agent-review@multi-agent-review
```

**Cache-copy gotcha.** Installed plugins are cache copies. Skill-file edits
(`skills/multi-review/**`) do *not* propagate until you refresh the cache -- force a
reinstall (or update the marketplace):

```
/plugin install multi-agent-review@multi-agent-review --force
```

CLI edits are *not* subject to this: the `MULTI_AGENT_REVIEW_HOME` dev override
(or, in plugin mode, the shim running the bundled source) covers them. The
gotcha is specifically about skill Markdown, which Claude Code serves from the
cache.

### Building the user guide HTML

`USER-GUIDE.html` is a committed, generated artifact. After editing
`USER-GUIDE.md`, regenerate and commit both:

```bash
scripts/build-user-guide.sh
```

The render is deterministic; `uv run pytest` includes a drift check that fails if
the committed HTML is stale.

## Tests

```bash
uv run pytest          # unit suites; never launch agents
uv run ruff check src  # baseline findings carried over from the extraction
uv run mypy src        # baseline errors carried over from the extraction
```

The ruff/mypy baselines were inherited verbatim from the origin project to keep
the extraction behavior-identical; the gate for changes is "no NEW findings", not
zero. Dev tools are version-pinned in `pyproject.toml` so the baselines stay
comparable.

Integration tests launch REAL claude/codex agents and are excluded by default;
opt in with `uv run pytest -m integration`. See `tests/integration/README.md` for
cost expectations.

## Documentation map

- `skills/multi-review/references/USER-GUIDE.md` -- the user guide (start here)
- `docs/architecture.md` -- durable design intent and invariants
- `docs/consumer-setup.md` -- pointer to the workflows above and the user guide
- `docs/claude-code-host-notes.md` -- operational invariants when Claude Code is
  the parent process: sandbox overrides, env inheritance, Codex MCP gotchas
- `src/multi_agent_review/README.md` -- per-package contracts: flags, artifacts,
  exit codes, JSONL schemas
- `skills/multi-review/SKILL.md` -- the coordinator skill's full contract (scope
  resolution, dispatch, fix mode, convergence)
- `CHANGELOG.md` -- release notes

## Contributing

Contributions are welcome -- issues and pull requests both. See
[CONTRIBUTING.md](CONTRIBUTING.md) for setup, tests, the quality gate, and the
linear-history expectation. `BACKLOG.md` tracks known work and is a good place to
find something to pick up.

## About

Created by Simeon Simeonov (https://github.com/ssimeonov) with support from
[Swoop](https://swoop.com).

Licensed under the MIT License. See [LICENSE](LICENSE).
