# Integration Tests

Opt-in, end-to-end tests that launch REAL agent CLIs (`claude` and `codex`).
They spend real API money and real minutes. Nothing in this directory runs
by default: the project pytest config excludes the `integration` marker
(`addopts = "-m 'not integration'"`), and unit tests never launch agents.

## How to run

```bash
# Whole suite (the -m flag on the command line overrides the default exclusion)
uv run pytest -m integration

# One module
uv run pytest -m integration tests/integration/test_launch_lane.py

# List what would run without launching anything
uv run pytest -m integration --collect-only
```

Requirements:

- `claude` and/or `codex` CLIs on `$PATH`, authenticated. Tests that need a
  missing CLI skip with a clear reason instead of failing.
- Network access to the providers' APIs. When running from a Claude Code
  host, the launching Bash call needs `dangerouslyDisableSandbox: true`
  (see `docs/claude-code-host-notes.md`).

## Cost and duration expectations

Claude lanes are pinned to a cheap model (haiku via `ANTHROPIC_MODEL`);
codex lanes use the codex CLI's configured default. Rough per-test figures
when both CLIs are available:

| Test | Agent runs | Typical wall clock |
|------|------------|--------------------|
| launch-lane (x2 providers) | 1 each | 2-10 min each |
| full dual-lane kickoff | 5+ (2 preflights, 2 review lanes, 1 merge) | 10-30 min |

Budget roughly 30-60 minutes and a handful of cheap-model agent runs for a
full green pass. The kickoff test dominates.

## Design notes

- Every wave/agent/collab id embeds a timestamp plus a random suffix, so
  reruns never collide.
- All artifacts (scratch git repos, job dirs, reports) live under this
  repo's gitignored `tmp/integration-tests/`. Artifacts are intentionally
  left behind for post-run debugging; delete the directory freely.
- The environment passed to agent CLIs is sanitized in
  `conftest.agent_env()`: host vars like `CLAUDECODE`,
  `AGENT_DELEGATION_CONFIG`, and `COLLAB_SESSION_ID` are stripped so
  fixture-repo resolution and nested CLI launches behave the same on every
  host.
- On machines whose codex config contains override-incompatible MCP entries
  (failure mode A in `docs/claude-code-host-notes.md` Section 11), the
  launch-lane and kickoff tests discover the configured server list via
  `codex mcp list --json` and automatically apply the documented allowlist
  escape hatch (`--mcp-mode allowlist --mcp-allow <list>` plus the
  `--merge-*` twins for kickoff). This is harmless on healthy hosts; when
  no servers are configured at all, discovery returns an empty list and the
  default `disable-all` behavior is left in place.
