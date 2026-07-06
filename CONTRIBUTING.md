# Contributing to multi-agent-review

Contributions are welcome. This is an open source project and pull requests,
issues, and discussion are all appreciated. This guide covers how to set up a
development environment, run the tests, and meet the quality gate before you
open a PR.

## Development setup

Prerequisites (the same ones the tool needs at runtime):

- [uv](https://docs.astral.sh/uv/)
- git
- `claude` CLI (Claude Code) on PATH for Claude-backed lanes
- `codex` CLI on PATH for Codex-backed lanes

`multi-agent-review doctor` checks all of these plus Codex MCP config and git
worktree support, and prints a fix for anything missing.

Clone and install:

```bash
git clone https://github.com/ssimeonov/multi-agent-review.git
cd multi-agent-review
uv sync
```

### The self-locating bin/ shims

`bin/multi-agent-review` and `bin/review-summarize` are thin wrappers around the
package's console scripts. They are self-locating: called from anywhere inside
the checkout with no activation, they resolve the repo root from the script's
own location and run the CLI through `uv run` against that checkout.

```bash
bin/multi-agent-review doctor
bin/multi-agent-review list-lenses
```

The shim resolves where to run the CLI from in this order (first match wins):

1. `MULTI_AGENT_REVIEW_HOME` is set -- dev override (see below).
2. `CLAUDE_PLUGIN_ROOT` is set -- the shim is running from an installed plugin;
   it runs the CLI from the plugin's bundled source with its uv state redirected
   outside the plugin root.
3. Neither is set -- self-locating checkout mode, the normal case when you run
   the shim from a clone.

### MULTI_AGENT_REVIEW_HOME dev override

Export `MULTI_AGENT_REVIEW_HOME` pointing at your checkout to force every shim to
run *your* source, even when the shim itself is invoked from an installed plugin
or from another repo. CLI source edits then take effect immediately with no
reinstall:

```bash
export MULTI_AGENT_REVIEW_HOME=/path/to/multi-agent-review
```

This is the fastest loop for iterating on CLI code
(`src/multi_agent_review/**`): edit, rerun the shim, see the change.

### Testing plugin and skill behavior locally

The CLI dev override does not cover the `/multi-review` skill, because Claude
Code serves skill files from a cache copy, not from your working tree. To
exercise the skill locally, add the checkout itself as a local marketplace and
install from it:

```
/plugin marketplace add /path/to/multi-agent-review
/plugin install multi-agent-review@multi-agent-review
```

**Cache-copy gotcha.** Installed plugins are cache copies. Edits to skill files
(`skills/multi-review/**`) do *not* propagate until you refresh that cache.
Force a reinstall (or update the marketplace) after editing skill Markdown:

```
/plugin install multi-agent-review@multi-agent-review --force
```

CLI edits are not subject to this gotcha -- the `MULTI_AGENT_REVIEW_HOME` dev
override (or, in plugin mode, the shim running the bundled source) covers them.
The cache refresh is specifically about skill Markdown.

## Tests

The default test run is the unit tier. It never launches agents and costs
nothing:

```bash
uv run pytest
```

Integration tests are opt-in and **real**: they launch actual `claude` and
`codex` review lanes, so they spend real API money and take real minutes
(budget roughly 30-60 minutes for a full green pass). They are excluded by
default (the project pytest config sets `addopts = "-m 'not integration'"`).
Run them deliberately:

```bash
uv run pytest -m integration
```

See `tests/integration/README.md` for per-test cost and duration expectations,
CLI/auth requirements, and how missing CLIs skip rather than fail.

## Quality gate

Contributions must introduce **no NEW** ruff or mypy findings relative to the
current baselines:

```bash
uv run ruff check src
uv run mypy src
```

There is no separate baseline file. The baseline is the current state of the
tree checked with the dev tools pinned in `pyproject.toml` (ruff, mypy, and
pytest are all version-pinned there so results stay comparable across
machines). Both tools carry a set of pre-existing findings inherited from the
tool's origin; the gate for a change is that it adds none of its own, not that
it drives the counts to zero. If your change happens to clear some pre-existing
findings, that is welcome, but it is not required.

`uv run pytest` also runs a drift check on the generated user-guide HTML
(`USER-GUIDE.html` is a committed artifact). If you edit
`skills/multi-review/references/USER-GUIDE.md`, regenerate and commit the HTML
in the same change:

```bash
scripts/build-user-guide.sh
```

## Pull requests

- PRs are welcome. Open an issue first if you want to discuss a larger change.
- The public repository keeps a **linear history**: it is configured for
  rebase-merge only (no merge commits, no squash-merge). Rebase your branch on
  the latest `main` before requesting a merge, and keep commits focused.
- Make sure `uv run pytest` is green and the quality gate above passes before
  you request review.
