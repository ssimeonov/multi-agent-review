# Agent Adapters — Operational Reference

Operational reference for the review skill to understand agent behavioral characteristics, failure modes, and discovery paths. The skill never launches agents directly — it calls `multi-agent-review kickoff`.

### Supported agents

- **`claude-cli`** — Claude Code CLI. See [Claude section](#claude-claude-cli) below.
- **`codex-cli`** — OpenAI Codex CLI. See [Codex section](#codex-codex-cli) below.

### Self-discovery

The agent reading this document should identify which agent type it is during the capabilities discovery phase. Check your own environment: CLI name, launch method, available tools, or environment variables (`CLAUDECODE`, `CODEX_HOME`). Capture the result as your agent identity — the skill uses this to select the right adapter and configuration path.

### Section structure

Each agent section follows: Strengths → Behavioral quirks → Failure recovery → Diagnostic notes → Discovery.

### Tooling background

- `multi-agent-review` CLI
  - is a required tool you will get access to during capability discovery.
  - implemented by the `multi_agent_review` Python library, which shells out
    to the `claude`/`codex` CLIs directly (no `agent_framework` dependency).
- `agent-delegation` CLI
  - DO NOT use it directly unless you are diagnosing problems with `multi-agent-review`.
  - This is the CLI for the `agent_framework` library, which lives in the
    separate agent-framework repo.

---

## Claude (`claude-cli`)

### Strengths

- Code review requiring intent and behavior analysis — strong at "why" questions
- Complex reasoning about architecture, design, and cross-cutting concerns
- Fix mode: making judgment calls about which findings to address and how
- Merge/integration: synthesizing reports from multiple lanes into a coherent whole

### Behavioral quirks

- **Empty result events on success:** The result event may have an empty `result` string even on success. The runner treats empty-only as a failure (exit code 10).
- **Stream size cap:** The review CLI imposes `--claude-stream-max-bytes` (default 50 MB). Watchdog kills the process if exceeded.

### Failure recovery

- **Partial stream salvage:** On failure, scan the stream for non-empty result events. If a report can be extracted and validates against the report contract, the run is salvageable.

### Diagnostic notes

- **Silent reasoning periods:** Claude can go silent for extended periods (many minutes) during deep reasoning — this is normal behavior, not a stall. The CLI's watchdog distinguishes this from true stalls via tool-activity heartbeats. If the skill sees a stall warning in status output, check whether tool activity was still happening before escalating.

### Discovery

- **Project root:** `cwd`. Claude Code sets cwd to the target repo root when loading the skill. For sub-agents dispatched via `Agent` tool, cwd is inherited.
- **Skill directory:** the skill loads from the installed plugin, not from the target repo. Prefer `${CLAUDE_PLUGIN_ROOT}/skills/multi-review/` when that env var is set; otherwise the directory this `SKILL.md` was loaded from. The target repo carries no skill files.
- **Worktree note:** In a worktree, cwd is the worktree root. `git rev-parse --show-toplevel` returns the worktree root (not the main repo).

---

## Codex (`codex-cli`)

### Strengths

- Parallel breadth review lanes with deterministic CLI control
- Different model perspective — catches issues Claude's reasoning style may miss
- Mechanical validation and command-heavy coverage workflows

### Behavioral quirks

- **Non-JSON lines in JSONL stream:** Even with `--json`, non-JSON lines may appear (warnings, runtime logs, panic traces). Parsers should ignore non-JSON lines safely.
- **`workspace-write` required:** `read-only` sandbox prevents report files from being written, causing nondeterministic agent behavior (stall or diverge). Always use `workspace-write`.
- **Environment-specific panic traces:** In headless macOS, `codex exec --json` can produce `system-configuration` panic traces after `thread.started`. Orchestrators should watchdog and recover from partial streams (back off and retry).

### Failure recovery

- **`--output-last-message` is the canonical source:** Check the output file's existence and size. Prefer this over stream parsing for final report extraction.

### Diagnostic notes

- **Aggressive turn timeouts:** Codex's default turn timeouts can kill Claude sub-processes prematurely during long reasoning chains. When Codex is orchestrating Claude (nested invocation), short timeouts cause truncated output, not failures. The CLI's `--lane-timeout-sec` should be generous for complex reviews.

### Discovery

- **Project root:** Received from orchestrator via `-C/--cd <DIR>`, or `git rev-parse --show-toplevel` from cwd.
- **Skill directory:** the skill loads from the installed plugin, not from a per-agent copy. Prefer `${CLAUDE_PLUGIN_ROOT}/skills/multi-review/` when that env var is set; otherwise the directory this `SKILL.md` was loaded from. There is no `~/.codex/skills/multi-review/` copy under the plugin model.

---

## How the Skill Uses This

1. **Agent selection:** Claude for depth (intent, behavior, architecture), Codex for breadth (different model perspective, mechanical coverage). The dual-lane pattern runs both in parallel.
2. **Worktree mutation guard:** The runner fingerprints tracked files before and after lane execution. If a review lane mutates the worktree (exit code 127), the run is rejected regardless of report quality.
3. **Watchdog tuning:** Both agents support timeout (`--lane-timeout-sec`), stream size limits (Claude only), and no-growth stall detection. The skill adjusts these based on task complexity.
