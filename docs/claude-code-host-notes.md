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

## 4a. How Claude lanes may act

Claude lanes run in Claude Code's auto mode with `--permission-prompts none` (the
default `--claude-permission-mode auto`): your user settings (deny rules, hooks,
sandbox) apply, a classifier reviews what they do not settle, and anything that would
wait on a person is denied instead, so a lane never stalls on a prompt. Lanes' built-in
tools are the read tools and `Bash`; they have no `Edit` or `Write`, but a shell command
can still change files, which auto mode reviews and the mutation guard catches. Each
lane's session transcript is kept, under the session id its lane log records, so later
analysis can see what the lane did. The log also records the mode the session entered;
if auto mode was unavailable and it started in Manual mode, the lane fails
(`permission_mode_unavailable`).

`claude -p` skips the workspace trust prompt, and a lane runs in the reviewed tree, so
that tree's project settings would configure its own review: its hooks would run on the
Mac as the lane starts, and its allow, sandbox and env settings could loosen the lane's
checks; even its deny rules could hide its own files from the reviewer. Auto-mode lanes
load user settings only, which also keeps the tree's `CLAUDE.md` and `.claude/rules/`
out of their context; the review templates tell lanes to read those files, and
`AGENTS.md`, as reviewed content. `bypass` keeps loading user and project settings, hooks
included.

This is separate from the sandbox override in Section 1: that one is for the Bash
call that starts the CLI, so the lanes can reach their APIs. It does not loosen what
the lanes themselves may do.

`--claude-permission-mode bypass` restores the earlier launch (`--permission-mode
bypassPermissions --no-session-persistence`), for comparison or if auto mode is
unavailable. It skips permission checks and loads the reviewed tree's project settings,
whose hooks run, so keep it for trusted code. History: lanes moved to bypass on
2026-03-04 while a stall was being chased. The stall came from the parent session's
sandbox leaking into the child through its environment, which the env strip in Section 4
fixed that same night; bypass was not part of the fix.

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
valid. Any Codex config entry that Codex accepts on read but rejects on
override-apply time produces this failure.

### Plugin-provided servers are handled

The most common trigger is a server that a Codex plugin provides.
`codex mcp list --json` reports those next to the servers
`~/.codex/config.toml` declares, but the config has no entry for them. An
`enabled=false` override for one creates an `mcp_servers.<name>` table holding
only `enabled`, with no transport, so Codex refuses to start.

`disable-all` lanes avoid this by turning the Codex plugin system off with
`-c features.plugins=false` and discovering servers under that same override.
Plugin servers never appear, so no override names them, and no config edit is
needed. These lanes also do not load plugin skills or hooks. Confirmed on
`codex-cli` 0.167.0.

If Codex renames this feature, the override does nothing and plugin servers
fail as described above. `multi-agent-review doctor` probes the exact overrides
a lane uses, so it warns in that case.

### How this affects `bin/multi-agent-review`

What the kickoff flow emits depends on the MCP mode:

- `--mcp-mode disable-all` (the default): turns the plugin system off, then
  emits `-c mcp_servers.<name>.enabled=false` for every declared server. Codex
  preflight fails on the first declared entry that rejects the override. The
  orchestrator correctly degrades to claude-only and exits success, but the
  Codex review lane is skipped.
- `--mcp-mode allowlist --mcp-allow <csv>`: plugins stay on, so this is the way
  to keep a plugin-provided server inside a lane. Entries on the allowlist skip
  the override; entries off it still fail, including an off-list plugin server.
  An allowlist containing every listed server generates zero overrides and lets
  the review lanes run clean against the user's existing Codex config.
- Merge lane: always Codex. It defaults to `disable-all` with an empty allowlist,
  independent of the review-lane `--mcp-mode`/`--mcp-allow` flags, because the
  merge step only reads local lane artifacts and has no legitimate reason to
  talk to MCP servers. If any declared Codex MCP entry is
  override-incompatible, that default makes the merge lane fail with
  `mcp_failure` even when both review lanes succeed. The merge lane exposes
  its own knobs, `--merge-mcp-mode` and `--merge-mcp-allow`, for users who
  need to opt into an allowlist here too (see Workarounds below).

### Workarounds

In order of preference:

1. **Use the default `--mcp-mode disable-all`.** It handles plugin-provided
   servers with no config edit, so an allowlist kept only to avoid this failure
   can go.
2. **Fix or disable the offending declared entry.** Edit
   `~/.codex/config.toml` to either correct the transport for the offending
   server or set `enabled = false` on its block. This clears the failure for
   every Codex invocation, including the merge lane. It is a change to a global
   install, so apply it yourself rather than asking an agent to do it.
3. **Use `--mcp-mode allowlist` with every listed server on the
   allowlist** to run review lanes. Discover the current list with
   `codex mcp list --json | jq -r '.[].name'`, then pass the full
   comma-separated list via `--mcp-allow`. This is sufficient for the review
   lanes but does not by itself help the merge lane.
4. **Pass the same allowlist to the merge lane** with
   `--merge-mcp-mode allowlist --merge-mcp-allow <same-csv>`. These flags
   mirror `--mcp-mode`/`--mcp-allow` but scope to the merge lane only; they
   default to `disable-all` with an empty allowlist to preserve historical
   behavior. With workarounds 3 and 4 combined, both review lanes and the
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
3. Check whether `<name>` is plugin-provided: it is if
   `codex mcp list --json` reports it but no `config.toml` declares it as
   `[mcp_servers.<name>]`. Do not use `features.plugins=false` to decide this,
   because that flag is what a rename would break. A plugin-provided server
   failing in `disable-all` mode means the flag had no effect, so check that
   `codex features list` still shows `plugins`; if it does not, Codex renamed
   the feature. An off-list plugin server failing in `allowlist` mode needs
   adding to the allowlist.
4. For a declared entry, apply workaround 2, or workarounds 3 and 4 together,
   depending on whether the merge lane needs to run. The full allowlist goes to
   both `--mcp-allow` (review lanes) and `--merge-mcp-allow` (merge lane).

### Scope across other tools

Not every tool that shells out to `codex` emits `.enabled=false` overrides;
the bug class only applies to tools that do. `bin/multi-agent-review` is
affected with a broad surface (it disables every non-allowlisted server). Other
tools that launch `codex` are affected only insofar as they emit the same
override form; a tool that never disables MCP servers never triggers it.

Plugin-provided servers need no config change, because `disable-all` lanes keep
them out. For a declared entry that rejects overrides, the durable fix is still
correcting or disabling that entry in `~/.codex/config.toml`.
