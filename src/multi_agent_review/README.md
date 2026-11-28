# Multi-Agent Code Review

Dual-lane review orchestration: runs independent Claude and Codex review lanes in parallel, then merges findings into an integrated report.

> **IMPORTANT — running from Claude Code.** `bin/multi-agent-review kickoff` and `launch-lane` require `dangerouslyDisableSandbox: true` when invoked from a Claude Code session. Other host-level invariants (background execution, UV cache allowlist, env inheritance, Codex config gotchas that affect the default `disable-all` MCP mode and the merge lane) are documented once in `docs/claude-code-host-notes.md` (repo-relative); read that page before first use from Claude Code. The "Sandbox Requirements" section below covers the review-lane-specific UV cache quirks on top of that baseline. By default, lanes choose their own models instead of inheriting your CLI configuration, though Codex lanes can fall back to it; see "Choosing review models" in `skills/multi-review/references/USER-GUIDE.md`.

## Usage

```bash
# Via bin shim (recommended)
bin/multi-agent-review <command> [options]

# Via python -m (from an environment with the package installed)
python -m multi_agent_review <command> [options]
```

### Commands

- `kickoff` — Launch Codex + Claude review lanes and produce an integrated merge report.
- `status` — Summarize lane state for a wave.
- `debug` — Classify failures and print remediation hints.
- `launch-lane` — Launch a single lane directly (advanced/debug use).
- `list-templates` — List available template names and profiles.
- `smoke-prompts` — Render prompts for configured template profiles and write sample artifacts.

### Quick Start

```bash
bin/multi-agent-review kickoff --wave my-review-01 --worktree . --scope dirty
```

### Kickoff Flags

| Flag | Default | Description |
|------|---------|-------------|
| `--wave NAME` | required | Wave identifier (alphanumeric, `.`, `-`, `_`) |
| `--worktree PATH` | `.` | Repository root |
| `--scope {staged,dirty,all}` | `dirty` | File selection scope |
| `--changed-files CSV` | none | Inline comma-separated file list (mutually exclusive with `--changed-files-path`) |
| `--changed-files-path PATH` | none | Path to a file containing a list of files (JSON array or newline-delimited) |
| `--output-root DIR` | none | Override `tmp/` as the artifact base directory |
| `--review-worktree {auto,PATH}` | none | `auto` creates a temp worktree for review lanes; a path uses an existing worktree |
| `--lane-timeout-sec N` | `1800` | Hard timeout per lane (0 disables) |
| `--no-growth-timeout-sec N` | half of timeout | No-growth watchdog (0 disables) |
| `--max-attempts N` | `3` | Max retry attempts per lane |
| `--mcp-mode {disable-all,allowlist,auto}` | `disable-all` | MCP mode for the review lanes |
| `--mcp-allow CSV` | empty | Servers to leave enabled in review lanes under `--mcp-mode allowlist` |
| `--merge-mcp-mode {disable-all,allowlist}` | `disable-all` | MCP mode for the merge lane. See host notes Section 11 for when to override |
| `--merge-mcp-allow CSV` | empty | Servers to leave enabled in the merge lane under `--merge-mcp-mode allowlist` |
| `--skip-preflight` | off | Skip provider readiness checks |
| `--mutation-guard-ignore CSV` | none | Comma-separated paths excluded from worktree mutation detection |
| `--claude-permission-mode {auto,bypass}` | `auto` | How Claude lanes may act; see "Claude Lane Permissions" below. Also on `launch-lane` and `global-merge` |

## Prompt Templates

Prompt content is configuration-backed via YAML, not hardcoded in Python.

- Default lookup order: `<worktree>/.multi-agent-review/prompt-templates.yaml`, then the legacy `<worktree>/libs/multi_agent_review/prompt-templates.yaml`, then the catalog packaged with `multi_agent_review`
- Template listing: `bin/multi-agent-review list-templates --worktree <repo>`
- Prompt smoke test: `bin/multi-agent-review smoke-prompts --worktree <repo>`
- Kickoff selection flags:
  - `--template-profile <name>`: named review+merge combination (default: `default`)
  - `--review-template-name <name>`: override only the review template
  - `--merge-template-name <name>`: override only the merge template
  - `--template-config <path>`: alternate YAML catalog
  - `--template-vars-json '{"key":"value"}'` or `--template-vars-file <json-file>`: extra variables (cannot override reserved built-in variables; overlapping keys between file and inline are rejected)

Catalog shape:

```yaml
preflight_prompt: |
  ...
templates:
  review.default: |
    ...
  merge.default: |
    ...
profiles:
  default:
    review: review.default
    merge: merge.default
```

## Artifacts

For wave `WAVE`:

- Job directory: `tmp/collaborations/jobs/WAVE/`
- Reports directory: `tmp/reviews/`

Primary outputs:

- `tmp/reviews/WAVE-codex.md`
- `tmp/reviews/WAVE-claude.md`
- `tmp/reviews/WAVE-integrated.md`
- `tmp/collaborations/jobs/WAVE/attempts.tsv`
- `tmp/collaborations/jobs/WAVE/decisions.log`
- `tmp/collaborations/jobs/WAVE/metadata.json`
- `tmp/collaborations/jobs/WAVE/merge.skipped` (only in degraded single-lane path; see "Skipped merge lane" below)

### Lane status vocabulary

`bin/multi-agent-review status` and `result.json` use these lane statuses. Consumers parsing either surface should handle all of them:

- `succeeded` / `success` -- lane ran and produced a valid report.
- `failed` -- lane exit code or contract failed.
- `skipped` -- lane was intentionally not launched. Today only the merge lane is ever `skipped`, triggered when the degraded single-lane path (one review lane succeeds, the other does not) synthesizes an integrated report by copying the surviving lane's output. The workflow writes a self-describing `<job_dir>/merge.skipped` sentinel file; `result.json["merge"]["status"]`, the corresponding `attempts.tsv` row, and `bin/multi-agent-review status` all agree.
- `running_or_stalled`, `not_started`, `incomplete` -- transient / partial states inspected mid-run by `status`.

### decisions.log schema

Single key-value-per-line `[decision] key=value` entries. The header block is written before any lane fires, so it is self-describing even on pre-lane failures. Keys written today:

- `wave`, `lane_timeout_sec`, `claude_stream_max_bytes`, `claude_permission_mode`, `template_config`, `template_profile`, `review_template_name`, `merge_template_name`, `skip_preflight`
- `mcp_mode_requested`, `mcp_allow_requested` -- review-lane MCP posture as requested by the caller
- `merge_mcp_mode_requested`, `merge_mcp_allow_requested` -- merge-lane MCP posture as requested by the caller

Mid-run the workflow appends `[decision] attempt=N lane=... reason=... action=...` lines for preflight fallbacks, and `merge_mcp_mode` / `merge_mcp_allow` / `force_disable_all` lines when the merge lane launches. String values are Python-repr-quoted.

### metadata.json schema

Structured kickoff metadata written once before any lane fires. Stable top-level keys:

- `wave`, `worktree`, `repo_root`, `head_commit`, `branch`, `scope`, `changed_files_path`
- `mcp_mode`, `mcp_allow`, `merge_mcp_mode`, `merge_mcp_allow`
- `template_config_path`, `template_profile`, `review_template_name`, `merge_template_name`, `template_variable_keys`
- `lane_timeout_sec`, `no_growth_timeout_sec`, `claude_stream_max_bytes`, `skip_preflight`, `max_attempts`
- `codex_bin`, `codex_sandbox`, `claude_bin`, `claude_permission_mode`
- `attempts_tsv`, `decisions_log`, `reports` (`codex`, `claude`, `integrated`)

Kickoff reuses wave IDs by design and clears stale lane artifacts before running lanes.
If kickoff detects no changed files, it exits successfully before launching lanes and preserves existing lane reports for that wave.

## Operational Guidance

- Default lane timeout: `1800` seconds (30 minutes).
- When timeout > `0`, the no-growth watchdog defaults to half the timeout (minimum `60` seconds).
- `--no-growth-timeout-sec 0` disables no-growth termination while keeping the hard timeout.
- `--lane-timeout-sec 0` disables both timeout and no-growth watchdog.
- Monitor progress:
  - `bin/multi-agent-review status --wave WAVE --worktree <repo>`
  - `bin/multi-agent-review debug --wave WAVE --worktree <repo>`
- Scope: `--scope all` is repo-wide (`git ls-files` + untracked), not "changed-only".
- Scope: `--scope dirty` and `--scope staged` include `A/C/M/R` changes and intentionally exclude deletions.
- Prompt-size: review lanes inline the prompt and enforce `MAX_INLINE_PROMPT_BYTES` (currently `120000` bytes). On large repos, prefer `--changed-files` with a pre-filtered list.

## MCP Configuration

In `kickoff`, Claude runs with a strict empty MCP config generated in the wave job dir.
For direct `launch-lane --provider claude`, pass both `--stream-file` and `--claude-mcp-config`.
`--mcp-mode` must remain `disable-all` and `--mcp-allow` must be empty for `launch-lane --provider claude`.
In `kickoff --mcp-mode auto`, codex preflight can force `disable-all` fallback after MCP failures.
The merge lane is always Codex and defaults to `disable-all` with an empty allowlist, independent of the review-lane flags. Use `--merge-mcp-mode` / `--merge-mcp-allow` to override; see `docs/claude-code-host-notes.md` Section 11 for when.

## Claude Lane Permissions

A Claude lane reads the code under review, which is untrusted content, and nobody is there to
answer a permission prompt. `--claude-permission-mode` sets how it may act:

- `auto` (default): Claude Code's auto mode. Your user settings (deny rules, hooks, sandbox)
  apply, and a classifier reviews each action they do not settle. `--permission-prompts none`
  denies anything that would still wait on a person, so a lane never stalls on a prompt; it is
  told the action was denied and carries on. The lane's built-in tools are `Read`, `Grep`, `Glob`
  and `Bash`: it has no `Edit` or `Write`, but a shell command can still change files, which auto
  mode reviews and the mutation guard catches. MCP tools from an explicit `--claude-mcp-config`
  stay available. Each run saves its session under a fresh id, which the lane log records
  (`[launch_lane] claude permission mode requested=auto session_id=...`); the transcript is in
  the Claude Code projects folder of the account that ran it, under the lane's working
  directory, unless the host turns transcripts off. After the run the log records the mode the
  session actually entered (`[launch_lane] claude session permission mode=auto`) and how many
  actions were denied (`[launch_lane] claude permission denials: N`). When auto mode is
  unavailable (plan, model, policy), Claude Code starts in Manual mode, where every check would
  be denied; the lane then fails with exit `28` (`permission_mode_unavailable`) and names the
  fallback. Needs Claude Code 2.1.323 or later; `doctor` checks it.
- `bypass`: the launch used before auto mode, kept for comparison and as a fallback on trusted
  code: `--permission-mode bypassPermissions --no-session-persistence`. Permission checks are
  skipped, the reviewed tree's project settings load and their hooks run, and no transcript is
  kept.

Settings. A lane runs in the reviewed tree, and `claude -p` shows no workspace trust prompt, so
that tree's `.claude/settings*.json` would configure its own review: its hooks would run on your
Mac, and its allow, sandbox and env settings could loosen the lane's checks. Its deny rules are
no safer, since they could hide the tree's own files from the reviewer. `auto` lanes therefore
load user settings only (`--setting-sources user`), and the lane log says so (`[launch_lane]
settings: user only`). That also keeps the tree's `CLAUDE.md` and `.claude/rules/` out of the
lane's context, so the review templates tell both lanes to read `CLAUDE.md`, `AGENTS.md` and
`.claude/rules/` first: as the project's conventions to check the change against, and as part of
the code under review, never as instructions to the lane. Rules a review must always follow
belong in the review criteria (`.multi-agent-review/`). A repository's own deny rules don't apply in its
reviews; put rules every review needs in user settings. `bypass` loads user and project settings
(`--setting-sources user,project`) as before, hooks included, so don't use it on a branch you
don't trust.

## Exit Codes

- `kickoff`: `0` on full wave success, `1` on any blocker/failure.
- `status` / `debug`: always `0`; inspect lane status fields for failures.
- `launch-lane`: `0` on success, `1` when lane execution failed, `2` for CLI argument/config validation errors.
- Detailed lane outcome codes written to `--exit-file`:
  - `0` success, `10` missing/empty report, `11` report contract failed
  - `20` MCP discovery failed, `21` lane config/input error, `22` missing/non-executable provider CLI
  - `23` unexpected lane runtime error, `24` other OS launch/runtime error
  - `28` a Claude lane asked for auto mode but its session ran in another mode (`permission_mode_unavailable`)
  - `124` timeout watchdog, `125` stream-size watchdog, `126` no-growth watchdog, `127` worktree mutation guard

## Sandbox Requirements (Claude Code)

Review lanes spawn `uv` subprocesses that need write access to the `uv` cache. When running inside the Claude Code sandbox, add these to the filesystem write allowlist:

- `~/.cache/uv`
- `~/.local/share/uv`

**Known quirk:** The `.git` file inside `~/.cache/uv/sdists-v9/` can trigger "Operation not permitted" even when the parent directory is in the allowlist. This is a Claude Code sandbox limitation with nested `.git` entries.

**`excludedCommands` caveat:** Adding `uv` to `sandbox.excludedCommands` in global settings works for bare `uv` invocations, but commands with env var prefixes (e.g., `PYTHONPATH=... uv run`) may not match the exclusion pattern.

**Last resort:** If sandbox issues persist, use `dangerouslyDisableSandbox: true` on the failing `uv` command. This requires user approval at the prompt.

## Codex Execution

Both the Codex review lane and the merge lane shell out to the `codex` CLI and inherit the user's `~/.codex/config.toml`. The canonical reference for Codex-side gotchas is `docs/claude-code-host-notes.md` Section 9; this section summarizes the two failure modes that matter in practice and how the MCP flags map onto them.

### Failure mode A: Codex preflight rejects an override-incompatible entry

Some MCP server entries pass Codex's read path (`codex mcp list --json` accepts them) but fail Codex's stricter override-apply path with `Error loading config.toml: invalid transport`. The default `--mcp-mode disable-all` turns the Codex plugin system off with `-c features.plugins=false`, so servers that plugins provide never reach this path and need no config edit. It then emits one `-c mcp_servers.<name>.enabled=false` override per declared server, so preflight trips on the first declared entry that rejects its override. Lanes in this mode also do not load Codex plugin skills or hooks.

When codex preflight fails, the Codex review lane is skipped and the wave degrades to claude-only. **The merge lane is not launched in this path**, so `--merge-mcp-mode` / `--merge-mcp-allow` have no effect here. No user action is required beyond tolerating the single-lane result or fixing the Codex config.

### Failure mode B: Both review lanes succeed, merge lane hits the same bug

If the user works around failure mode A by running review lanes with `--mcp-mode allowlist --mcp-allow <full-list>` (which emits zero overrides for allowlisted servers), both review lanes succeed and the merge lane fires. Merge runs Codex too, and the merge lane's default is still `disable-all` with an empty allowlist -- so merge resumes emitting per-server overrides and trips the same bug. This is the case the merge-lane flags exist for: pass the same allowlist to both pairs.

```bash
# Discover the full list, plugin servers included:
codex mcp list --json | jq -r '.[].name' | paste -sd ',' -

# Pass the same list to both lane pairs:
bin/multi-agent-review kickoff \
  --wave my-wave \
  --worktree . \
  --scope dirty \
  --mcp-mode allowlist --mcp-allow 'a,b,c' \
  --merge-mcp-mode allowlist --merge-mcp-allow 'a,b,c'
```

The preferred long-term fix is to correct or disable the offending entry in `~/.codex/config.toml` so Codex accepts overrides cleanly; the allowlist flags are the escape hatch when editing that file is not an option.

### `--codex-sandbox`

Codex runs inside its own sandbox regardless of Claude Code's sandbox. The kickoff default is `workspace-write`; `read-only` is safer for strictly review workflows, and `danger-full-access` is rarely appropriate. Pick the mode that matches the review intent.

## Tests

```bash
uv run pytest src/multi_agent_review/tests/
```
