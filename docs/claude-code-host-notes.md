# Running the Review Stack from Claude Code

**IMPORTANT.** These notes apply whenever the Claude Code CLI is the parent
process launching `bin/multi-agent-review`. They cover operational invariants
that are not visible in the code or in the package README but that determine
whether commands succeed on the first try. Other parent environments (plain
terminals, Codex sessions) are mostly not affected.

The general host mechanics below (sandbox override, write-to-script pattern,
background execution) are not specific to this tool: they apply to any CLI you
launch from Claude Code that in turn spawns AI subprocesses (`claude`, `codex`,
or similar). If you drive other such tools from Claude Code, expect the same
invariants to hold for them.

## 1. Sandbox override is mandatory for outbound AI calls

Every Bash tool call that invokes one of the following MUST set
`dangerouslyDisableSandbox: true`:

- `bin/multi-agent-review kickoff`
- `bin/multi-agent-review launch-lane`
- `bin/multi-agent-review global-merge`

**Why.** The Claude Code sandbox blocks the child `claude --print` subprocess
from reaching `api.anthropic.com` even though the host is on the network
allowlist. The child retries with "unknown" errors and a null HTTP status
until exhaustion. Verified 2026-04-04: sandboxed runs fail 100%, unsandboxed
runs succeed immediately. The same behavior has been observed for Codex
launches.

**Codex-specific panic.** When `codex exec` is spawned from Claude Code
without the sandbox override, Codex panics:

```
thread 'main' panicked at system-configuration-0.6.1/src/dynamic_store.rs:154:1:
Attempted to create a NULL object.
```

This panic is specific to Claude Code as the parent process. Terminal and
Codex-parent sessions do not hit it. The workaround is the same as above: run
the launch with `dangerouslyDisableSandbox: true`.

## 2. Write-to-script-then-execute pattern

Front-load the single sandbox-override approval into one parallel batch at the
start of work, then never prompt again.

1. Write the prompt to `tmp/<task>-prompt-<slug>.md` using the Write tool.
2. Write the launch command to `tmp/run-<task>-<slug>.sh` using the Write
   tool. `chmod +x` the script.
3. Execute the script via Bash with `dangerouslyDisableSandbox: true`.
4. For subsequent runs, update the script contents in place with the Write
   tool and re-execute the same path. No new approval is triggered.

`<slug>` is a short session-unique token (UUID fragment, PID, or timestamp).
`tmp/` is gitignored and shared across worktrees, so fixed names like
`tmp/run-test.sh` will collide between parallel sessions or agents. Use a
unique slug per session.

## 3. Run long tasks in the background

For Claude Code, default `multi-agent-review kickoff` to
`run_in_background: true`. The harness's 600s foreground Bash timeout will
kill long review runs without warning.

Use foreground only when the task is known to finish in under five minutes.

## 4. Lane environment construction

The review lane runner (`src/multi_agent_review/runner.py`) builds its own
minimal environment for Codex lanes and a sanitized environment for Claude
lanes (host vars like `CLAUDECODE` are stripped). It does not inherit the
parent environment wholesale. This is why `bin/multi-agent-review kickoff`
works from any project or CWD. Do not "fix" the review runner to inherit
parent env; cross-project invocations depend on the minimal-env behavior.

Other orchestration tools may instead inherit the parent environment wholesale;
do not assume this tool's minimal-env behavior of them. Check each tool's own
documentation.

## 5. Timeout policy

Do not pass lane timeouts without evidence of a concrete, high-confidence
upper bound. `--lane-timeout-sec 0` disables both the hard timeout and the
no-growth watchdog when you want the review to run to natural completion.

## 6. Parallel runs need unique output paths

When launching multiple lanes or waves in parallel, every writer must have a
unique output path. Shared destinations silently clobber each other.
`multi-agent-review` already follows this convention (`WAVE-claude.md`,
`WAVE-codex.md`, `WAVE-integrated.md`); match it for ad-hoc runs.

## 7. Monitoring honesty

You only see what the tool surface actually exposes.

- A single background script that batches N serial tasks produces ONE
  completion notification, not N. Do not promise per-task granularity to
  the user when the underlying harness cannot provide it.
- Verify background task output within 10-15 seconds of launch. Background
  Bash with `| tail` or `| head` can produce empty output files that look
  identical to long-running tasks. If output is empty after 15 seconds,
  re-run without the pipe or in the foreground.

## 8. Verify agent claims before reporting

Review lanes fabricate. After a review lane completes:

- Read the actual report file (not just a summary).
- Grep specific code, symbol, or API claims against the real codebase.
- Flag anything that cannot be verified rather than passing it on as fact.

This is especially critical for documentation changes, where fabricated
details look plausible.

## 9. Codex execution and MCP-override strictness

Recent Codex builds apply stricter TOML validation to `mcp_servers.*` entries
when `-c mcp_servers.<name>.enabled=false` overrides are passed on the
command line than when the same config is simply listed via
`codex mcp list --json`. In practice this means a Codex install can pass
discovery but still refuse to start under the exact invocation that
`bin/multi-agent-review` uses to disable MCP servers for review and merge
lanes.

**Observed 2026-04-22 with `codex-cli` 0.123.0** on macOS: when
`~/.codex/config.toml` enables the bundled `computer-use` plugin, any invocation
of the form

```
codex -c 'mcp_servers.computer-use.enabled=false' exec ...
```

fails with

```
Error loading config.toml: invalid transport
in `mcp_servers.computer-use`
```

even though `codex mcp list --json` reports the same `computer-use` entry as
valid. The triggering condition is the `-c mcp_servers.<name>.enabled=false`
override, not the plugin itself. Any Codex config entry that Codex accepts on
read but rejects on override-apply time produces this failure.

### How this affects `bin/multi-agent-review`

The kickoff flow issues `-c mcp_servers.<name>.enabled=false` for every
configured MCP server not on the allowlist:

- `--mcp-mode disable-all` (the default): disables every configured server,
  so Codex preflight fails on the first override-incompatible entry. The
  orchestrator correctly degrades to claude-only and exits success, but the
  Codex review lane is skipped.
- `--mcp-mode allowlist --mcp-allow <csv>`: entries on the allowlist skip the
  override; entries off it still fail. An allowlist containing every
  configured server generates zero overrides and lets the review lanes run
  clean against the user's existing Codex config.
- Merge lane: always Codex. It defaults to `disable-all` with an empty allowlist,
  independent of the review-lane `--mcp-mode`/`--mcp-allow` flags, because the
  merge step only reads local lane artifacts and has no legitimate reason to
  talk to MCP servers. If any configured Codex MCP entry is
  override-incompatible, that default makes the merge lane fail with
  `mcp_failure` even when both review lanes succeed. The merge lane exposes
  its own knobs, `--merge-mcp-mode` and `--merge-mcp-allow`, for users who
  need to opt into an allowlist here too (see Workarounds below).

### Workarounds

In order of preference:

1. **Fix or disable the offending Codex config entry.** Edit
   `~/.codex/config.toml` to either correct the transport for the offending
   server or set `enabled = false` on the plugin/server block. This clears
   the failure for every Codex invocation, including the merge lane. It is a
   change to a global install, so apply it yourself rather than asking an
   agent to do it.
2. **Use `--mcp-mode allowlist` with every configured server on the
   allowlist** to run review lanes. Discover the current list with
   `codex mcp list --json | jq -r '.[].name'`, then pass the full
   comma-separated list via `--mcp-allow`. This is sufficient for the review
   lanes but does not by itself help the merge lane.
3. **Pass the same allowlist to the merge lane** with
   `--merge-mcp-mode allowlist --merge-mcp-allow <same-csv>`. These flags
   mirror `--mcp-mode`/`--mcp-allow` but scope to the merge lane only; they
   default to `disable-all` with an empty allowlist to preserve historical
   behavior. With workarounds 2 and 3 combined, both review lanes and the
   merge lane run clean against the user's existing Codex config without any
   `~/.codex/config.toml` edits. Merge-lane mode intentionally omits `auto`.
   The `auto` mode only exists so the review lane can retry once after an MCP
   preflight failure by falling back to `disable-all`; the merge lane has no
   preflight step and no fallback target, so `auto` is rejected by the CLI.

### Diagnostic recipe

When the kickoff log shows `reason=mcp_failure` for codex preflight or for
the merge lane:

1. Check the lane log under
   `tmp/collaborations/jobs/<wave>/{preflight-codex,merge}.log` for the
   `invalid transport` message and the offending `mcp_servers.<name>` key.
2. Confirm the discrepancy with
   `codex mcp list --json` (accepts the config) vs.
   `codex -c 'mcp_servers.<name>.enabled=false' exec --skip-git-repo-check --sandbox read-only 'say hi'`
   (rejects it). If both succeed, the failure is not this issue.
3. Apply workaround 1, or workarounds 2 and 3 together, depending on whether
   the merge lane needs to run. The full allowlist goes to both
   `--mcp-allow` (review lanes) and `--merge-mcp-allow` (merge lane).

### Scope across other tools

Not every tool that shells out to `codex` emits `.enabled=false` overrides;
the bug class only applies to tools that do. `bin/multi-agent-review` is
affected with a broad surface (it disables every non-allowlisted server). Other
tools that launch `codex` are affected only insofar as they emit the same
override form; a tool that never disables MCP servers never triggers it.

The durable fix is correcting or disabling the offending entry in
`~/.codex/config.toml`.
