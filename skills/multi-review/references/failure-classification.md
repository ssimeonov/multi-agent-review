# Failure Classification Reference

Decision tree for skill agents handling lane failures. The CLI (`multi-agent-review`)
handles mechanical retries. This document covers what the SKILL does — judgment,
adaptation, and escalation — after the CLI has exhausted its own recovery attempts.

---

## Reason Codes

These reason codes appear in the output of `multi-agent-review status` and `debug` subcommands, and in the `attempts.tsv` artifact under `tmp/collaborations/jobs/<wave>/`.

1. **`multi-agent-review status --wave <name>`** — prints per-lane status including the reason code as a human-readable line.
2. **`multi-agent-review debug --wave <name>`** — prints detailed diagnostics per lane: exit code, reason code, remediation hint (from `recommendation_for_reason()`), log tail, stream bytes.
3. **Exit code of `kickoff`** — 0 = all lanes succeeded, 1 = any lane failed.
4. **Artifact files** — `tmp/collaborations/jobs/<wave>/attempts.tsv` logs each attempt with reason code; `decisions.log` records orchestration decisions.

The skill should reference these CLI outputs, not Python internals. The reason codes themselves are stable strings (the table below documents them as the CLI reports them), but the skill discovers them by running `status` or `debug`, or reading `attempts.tsv` — not by calling `classify_failure_reason()` directly.

| Code | Exit code | What it means | Status |
|---|---|---|---|
| `success` | 0 + report present | Lane completed and wrote a valid report | `succeeded` |
| `skipped` | n/a (`<lane>.skipped` sentinel present) | Lane was intentionally not launched (e.g. the merge lane in the degraded single-lane path) | `skipped` |
| `in_progress` | missing (log active or recent) | Lane still running | `running_or_stalled` |
| `no_exit_marker` | missing (no log or empty) | Lane never started | `not_started` |
| `missing_exit_marker_with_report` | missing + report present | Report written but exit marker absent | `incomplete` |
| `mcp_failure` | 10 (MCP pattern in log), or any non-specific exit (MCP pattern in log) | MCP server failed to start, OAuth error, invalid config, mcp list failed | `failed` |
| `result_extraction_failed` | 10 + result event in output stream | Agent emitted a result event but the extraction harness couldn't parse it | `failed` |
| `no_result_event` | 10 + no result event in output stream | Agent exited without producing a result event | `failed` |
| `missing_report` | 10 or non-specific exit + no report | Lane exited but wrote nothing | `incomplete` |
| `report_contract_failed` | 11 | Report was written but failed the format contract check | `failed` |
| `mcp_discovery_failed` | 20 | MCP server discovery step failed before any work began | `failed` |
| `lane_config_error` | 21 | Lane configuration invalid at startup | `failed` |
| `cli_missing_or_bad_path` | 22, or any exit + CLI path error pattern in log | Agent binary not found or not executable | `failed` |
| `lane_launch_os_error` | 24 | OS-level error launching the lane process | `failed` |
| `lane_runtime_error` | 23 | Lane process raised an unhandled exception | `failed` |
| `permission_mode_unavailable` | 28 | A Claude lane asked for auto mode, but its session started in another mode, so checks would have been denied unreviewed | `failed` |
| `lane_timeout` | 124 | Lane hit the wall-clock timeout (`lane_timeout_sec`) | `failed` |
| `stream_limit_exceeded` | 125 | Agent output stream exceeded `stream_max_bytes` | `failed` |
| `lane_stalled_no_output` | 126 | Lane produced no stream growth within `no_growth_timeout_sec` | `failed` |
| `worktree_modified` | 127 | Mutation guard detected the review agent wrote to the worktree | `failed` |
| `unknown_failure` | anything else | Exit code not recognized and no specific pattern matched | `failed` |

---

## Decision Tree

### Not failures — proceed or wait

**`success`**
Both lanes succeeded. Proceed to merge and fix phase.

**`skipped`**
The lane was intentionally not launched (its `<lane>.skipped` sentinel is present),
e.g. the merge lane in the degraded single-lane path. Not a failure: do not retry
or escalate. Proceed with whatever lanes did run.

**`in_progress`**
Lane is still running. Wait. Do not retry yet. Check again after a patience window
(suggest 60s intervals). If still `in_progress` after 15+ minutes, treat as stalled
and escalate to `lane_stalled_no_output` handling.

**`missing_exit_marker_with_report`**
Report exists; exit marker was not written (crash or signal after the report). The
output is likely valid. Treat as success with a warning to the user: "Report found but
no clean exit — verify the output looks complete before acting on findings."

---

### Transient — retry with adjusted parameters

**`lane_timeout` (exit 124)**
The lane ran out of wall-clock time. The CLI already retried up to `max_attempts`.
If the skill is retrying independently, increase `--lane-timeout` by 50-100% and
resubmit. Do not retry with the same timeout — it will fail again.

**`lane_stalled_no_output` (exit 126)**
The lane started but produced no stream growth. Often a hung model call. Retry with
a longer `--no-growth-timeout`. If it stalls again, the model or network is degraded
— surface to user.

**`stream_limit_exceeded` (exit 125)**
The agent's output exceeded `stream_max_bytes`. Retry with a higher cap (double).
If the scope is very large, consider narrowing the file scope first.

**`mcp_failure` (exit 10 or pattern match)**
MCP server failed: startup error, OAuth expiry, invalid config, or discovery failure.
The CLI (`mcp_mode=auto` preflight) already attempts a `disable-all` fallback
automatically for providers that support it. If that fallback didn't apply or also
failed, retry explicitly with `--mcp-mode disable-all`. Do not retry with the same
MCP config.

**`mcp_discovery_failed` (exit 20)**
Same as `mcp_failure` — retry with `--mcp-mode disable-all`.

---

### Structural — don't retry, report to user

**`cli_missing_or_bad_path` (exit 22 or log pattern)**
The agent binary is not found or not executable. Preflight should have caught this.
This is an installation problem. Report to the user: identify which binary is missing,
provide the expected path, and suggest checking `$PATH`. Do not retry.

**`lane_config_error` (exit 21)**
The lane was misconfigured before launch. Check the prompt files, template rendering,
and `KickoffConfig` parameters. Report the specific configuration that failed. Do not
retry with the same configuration.

**`lane_launch_os_error` (exit 24)**
A system-level error (permissions, resource exhaustion, missing exec). This is
environment-level. Report to the user with the log tail. Do not retry automatically.

---

### Judgment calls — skill decides

**`report_contract_failed` (exit 11)**
The agent produced output but it doesn't conform to the expected report schema. Two
options:

1. If the output is structurally close (e.g., mild formatting deviation): extract the
   raw content from the lane's output file or log and present it to
   the user with a warning. A review with minor formatting issues is still valuable.
2. If the output is completely malformed or empty: retry once with a fresh context and
   a clearer output format instruction in the prompt. Only one retry — if it fails again,
   the issue is structural.

Never silently discard the output. Always show the user what the agent produced.

**`permission_mode_unavailable` (exit 28)**
Auto mode is off for this machine's plan, model or policy, so Claude Code started the lane
in Manual mode. Retrying gives the same result. Tell the user, and rerun with
`--claude-permission-mode bypass` only if they agree to lanes running without permission
checks and with the reviewed tree's project settings, whose hooks then run on their Mac.
Don't suggest it for a branch someone else wrote.

**`worktree_modified` (exit 127)**
A review agent wrote to the worktree — this is a policy violation. The mutation guard
detected and stopped it. **Do not retry the same agent with the same prompt.** It will
do it again. Instead:

- Check the lane log for a "fingerprint unavailable" warning — if present, the mutation
  guard couldn't establish a baseline and the detection may have been a false positive.
  In that case, check the log manually before retrying.
- If the mutation was real: switch the offending lane to a sandboxed execution mode, or
  use `--review-worktree auto` to isolate future runs in a detached HEAD worktree.
- Report to the user what was modified (check `git status` in the worktree).

**`result_extraction_failed` (exit 10, result event present)**
The agent emitted a result event in its output stream but the extraction harness
couldn't parse the report from it. Try to salvage: read the lane's output file
directly, locate the result event, and extract its content manually. If the content
is usable, write it as the report and proceed. If extraction still fails, retry once.

**`no_result_event` (exit 10, no result event)**
The agent exited without producing a result event. The output stream may be partially
useful — read it and check if there is partial review output in earlier events. If
there is substantive partial output, present it to the user as partial findings with
a warning. Otherwise, retry once with no other changes. If it fails again, escalate.

**`missing_report` (non-specific exit, no report)**
The agent exited but wrote nothing. Check the log for a clear error. If the log is
empty or unhelpful, retry once. If it fails twice with no output, the provider may be
degraded — consider running the review as single-lane with the other provider.

**`lane_runtime_error` (exit 23)**
An unhandled exception in the lane runner. Read the log tail. If it's a transient I/O
or subprocess error, retry once. If it's a programming error or invariant violation,
report to the user with the full log.

**`unknown_failure`**
Exit code not recognized and no specific pattern matched. Procedure:

1. Read the log tail (last 20-30 lines).
2. Read the output file if present.
3. Try to classify manually from what you see.
4. If you can determine a cause: apply the corresponding branch above.
5. If you cannot determine a cause: surface to user with the log excerpt. Do not
   silently retry — that wastes time and obscures the real issue.

**`no_exit_marker` (missing marker, no log activity)**
The lane never started. Check: was the prompt file written? Is the binary accessible?
Is the job directory writable? Treat as `cli_missing_or_bad_path` if binary checks fail,
or `lane_config_error` if the setup step failed before launch.

---

## Graceful Degradation

When the full pipeline cannot run, fall back in order:

| Situation | Response |
|---|---|
| Both lanes available | Full dual-lane review + merge + fix |
| One provider only (other unavailable) | Single-lane review with the available provider, skip merge, present findings directly |
| No automation available (no binary, no auth) | Render the review prompt from the template, write it to `tmp/reviews/<wave>-prompt.md`, tell the user to run it manually |

For single-lane runs, tell the user explicitly: "Running single-lane review (<provider>
only) — findings will not be cross-validated by a second model."

---

## Key Principle

The CLI (`multi-agent-review kickoff`) handles the common mechanical failures: retry
loops, MCP auto-fallback via preflight, attempt snapshots, per-lane `mcp_mode` resolution.
By the time the skill is responding to a failure, the CLI has already exhausted its own
recovery.

The skill handles the UNCOMMON cases: agents misbehaving, unexpected output, degraded
environments. The skill has full authority to adapt — custom prompts, independent agent
dispatch, strategy changes, salvaging partial output. Use that authority; don't just
re-run the same command and hope.
