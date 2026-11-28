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
3. Neither is set -- the shim locates itself. A tree with `.git` is a checkout
   and runs from source, the normal case when you run the shim from a clone. Any
   other tree is an installed plugin, handled as in 2, because a skill's shell
   commands do not receive `CLAUDE_PLUGIN_ROOT`.

An installed plugin's environment is built on the first run after an install or
update, then run directly without uv. That first run has to write outside the
plugin root, so a sandboxed session needs the sandbox disabled for it.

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

The CLI dev override does not cover the `/multi-review` skill, which Claude Code
loads from the installed plugin. To exercise the skill in your working tree, run
these from inside the checkout:

```bash
claude plugin marketplace add --scope local /path/to/multi-agent-review
claude plugin install multi-agent-review@multi-agent-review --scope local
```

Keep `--scope local`. Both commands default to user scope, which would point
every repo on the machine at your working tree, uncommitted edits included. Local
scope applies only inside this checkout and writes only to the gitignored
`.claude/settings.local.json`.

If the plugin is also installed from another marketplace, turn that copy off for
this checkout, so that only one `multi-agent-review` is active here:

```bash
claude plugin disable multi-agent-review@<marketplace> --scope local
```

Claude Code reads a local marketplace straight from the folder, so skill edits
(`skills/multi-review/**`) reach the next session with no reinstall. A running
session keeps the skill it loaded.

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

Contributions must introduce **no NEW** ruff or mypy findings:

```bash
uv run ruff check src
uv run python scripts/mypy_baseline.py
```

The dev tools are version-pinned in `pyproject.toml` (ruff, mypy, and pytest)
so results stay comparable across machines. `ruff check src` is clean and must
stay clean. `mypy src` carries a set of pre-existing findings inherited from
the tool's origin, recorded in `scripts/mypy-baseline.txt`;
`scripts/mypy_baseline.py` runs mypy and fails only on findings that are not in
that baseline. Findings are matched by file, error code, and message, ignoring
line numbers, so unrelated edits that shift lines do not trip it. The gate for
a change is that it adds no findings of its own, not that it drives the count
to zero. If your change happens to clear some pre-existing findings, that is
welcome but not required; the script will then ask you to refresh the baseline
in the same change (`uv run python scripts/mypy_baseline.py --update`) so the
fix cannot silently regress. Run mypy on Python 3.11 (the minimum supported
version, which CI uses), since its output depends on the target Python.

`uv run pytest` also runs a drift check on the generated user-guide HTML
(`USER-GUIDE.html` is a committed artifact). If you edit
`skills/multi-review/references/USER-GUIDE.md`, regenerate and commit the HTML
in the same change:

```bash
scripts/build-user-guide.sh
```

## Continuous integration

GitHub Actions (`.github/workflows/ci.yml`) runs on every pull request and on
pushes to `main`. It installs exactly the committed `uv.lock` (`uv sync
--locked`, which also fails if `pyproject.toml` has drifted from the lock) and
runs:

- **Lint and gates** (Linux, Python 3.11): `ruff check src`, the mypy baseline
  gate above, `scripts/release-preflight.sh` (the internal-marker sweep, so a
  leak is caught at PR time rather than at release time), ShellCheck over
  `bin/*`, `scripts/*.sh`, and `examples/consumer-bin-shims/*`, and actionlint
  over the workflow files.
- **Unit tests**: `uv run pytest -m "not integration"` on Linux with Python
  3.11 and 3.14, and on macOS with Python 3.14 (for the shims' portability
  claims).

CI never runs the paid integration tier and needs no secrets. Every step is a
plain command you can copy from the workflow file and run locally. The unit
tests must pass on a machine with no `claude` or `codex` CLI installed; mock
the CLI seams rather than depending on a local install.

## Pull requests

- PRs are welcome. Open an issue first if you want to discuss a larger change.
- The public repository keeps a **linear history**: it is configured for
  rebase-merge only (no merge commits, no squash-merge). Rebase your branch on
  the latest `main` before requesting a merge, and keep commits focused.
- Make sure `uv run pytest` is green and the quality gate above passes before
  you request review.
