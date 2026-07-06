# Backlog

Known, deliberately deferred work items. Each entry carries enough context for
a fresh session to pick it up without archaeology.

Conventions (for sessions adding or resolving items):

- Each item is a stable kebab-case slug heading, level-3 under a level-2
  section. Never renumber or reorder existing items; append new items to the
  end of the matching section (or add a new section).
- Reference code by file path plus symbol/function name, not line numbers
  (they rot). Quote a short code or doc fragment when the anchor is prose.
- Each item states: Origin (where it was found, with date), Severity,
  Problem, Risk, and Fix direction. Add a Resolution line and move the item
  to the "Resolved" section at the bottom when done; do not delete items unless
  the user specifically requests it.
- Severity scale matches the review stack's: P0 blocking, P1 serious,
  P2 moderate, P3 minor/polish.

## Review findings

### artifact-root-config

- Origin: self-review wave w1-p6 (2026-07-05), finding P2 USER-GUIDE.md:318; the artifact_root config key was removed as unconsumed
- Severity: P3
- Problem: artifact_root was documented and scaffolded as the review report/log destination but no engine code ever consumed it; kickoff/status/debug/global-merge always default to <worktree>/tmp (or --output-root). The key was removed from the scaffold, docs, and the dogfood config rather than shipping an unconsumed customization surface.
- Risk: Users who wanted a custom artifact directory have no config-level knob; only the per-invocation --output-root flag exists. Reintroducing the key later must wire it through every artifact-writing path, not just document it.
- Fix direction: If desired, read artifact_root from config in load_review_config consumers and use it as the default output root for kickoff, status, debug, and global-merge (the value --output-root overrides), then restore the key to the init scaffold, USER-GUIDE, SKILL.md schema, and example config with a drift test tying them together.

### smoke-prompts-lens-passthrough

- Origin: self-review wave w2-p6 (2026-07-05), dispatcher addition
- Severity: P3
- Problem: smoke-prompts renders profile prompts with lens=None (it calls render_profile_prompts in cli.py without threading a --lens), so any criteria chunk scoped with `lenses:` (rather than `templates:`) never appears in smoke output and cannot be validated with the repo's own render/smoke facility.
- Risk: Lens-scoped criteria customization has no smoke-verification path; authors must fall back to a real `kickoff --lens <name>` and inspect emitted prompt files, which is slower and easy to skip.
- Fix direction: Add a `--lens` passthrough to the smoke-prompts subcommand (cli.py) and thread it into render_profile_prompts so lens-scoped chunks render; cover with a smoke test that asserts a lens-scoped chunk injects under the named lens.

### backlog-append-inline-entry

- Origin: self-review wave w2-p6 (2026-07-05), dispatcher addition
- Severity: P3
- Problem: backlog-append accepts entries only via --entries-json, which must be a path to a JSON array file (cli.py). There is no inline flag for a single entry, so a one-off append requires writing a temporary JSON file first.
- Risk: Extra ceremony for the common single-entry case; scripts and agents must create and clean up a temp file for one backlog note.
- Fix direction: Add an inline single-entry form to backlog-append (e.g. repeated --entry key=value pairs or a --entry-json '<object>' flag) that composes the same NewBacklogItem as the file path, sharing validation with append_entries; keep --entries-json for batches.

### claudecode-advisory-stdout-capture

- Origin: self-review wave w2-p6 (2026-07-05), dispatcher addition
- Severity: P3
- Problem: _warn_if_claudecode() prints the multi-line CLAUDECODE sandbox advisory to stderr on every subcommand (smoke-prompts, backlog-append, doctor, ...). It is correctly on stderr, but any programmatic driver that captures with 2>&1 (natural when scripting) mixes the warning into JSON stdout and breaks parsing.
- Risk: Driving the CLI programmatically inside a Claude Code session with combined-stream capture yields unparseable JSON; callers must know to redirect stderr separately.
- Fix direction: Offer a suppression path -- a `MULTI_AGENT_REVIEW_QUIET`-style env var and/or once-per-process emission (emit the advisory at most once per process instead of per subcommand) -- so JSON consumers can silence it without losing the warning for interactive users.

### mcp-allow-whitespace-validation-asymmetry

- Origin: self-review wave w2-p6 (2026-07-05), Claude-lane tail observation
- Severity: P3
- Problem: A whitespace-only --mcp-allow value is handled differently between the kickoff path and the global-merge path; one accepts/normalizes it while the other rejects or treats it differently, so the same input is not validated identically across the two entry points.
- Risk: Operators cannot rely on one --mcp-allow validation rule; a value accepted by kickoff may behave differently under global-merge, an inconsistency that is easy to trip over and hard to notice.
- Fix direction: Confirm the intended contract for empty/whitespace-only --mcp-allow, then converge kickoff and global-merge on one shared normalization/validation helper and pin it with tests for both entry points.

### smoke-prompts-jobs-dir-ignores-output-dir

- Origin: self-review wave w2-p6 (2026-07-05), Claude-lane tail observation
- Severity: P3
- Problem: smoke-prompts still creates tmp/collaborations/jobs under the worktree even when --output-dir redirects its sample artifacts elsewhere, so the default location is populated despite the redirect.
- Risk: Running smoke-prompts with --output-dir leaves stray tmp/collaborations/jobs directories in the worktree, contradicting the redirect and adding cleanup noise.
- Fix direction: Route all smoke-prompts filesystem writes (including the jobs directory) through the resolved --output-dir base so nothing lands under the default tmp path when a redirect is given; add a test asserting no default-path artifacts appear.

### kickoff-snapshot-stash-flaky-retry

- Origin: self-review wave w3-p6 (2026-07-05), dispatcher addition; observed during Phase 6 dogfooding (macOS, git 2.53.0)
- Severity: P3
- Problem: During Phase 6 dogfooding, `git stash create` inside kickoff propagation (_propagate_uncommitted_state in workflow.py) intermittently exited 1 with EMPTY stdout+stderr on roughly 2 of 4 kickoff launches on this machine (macOS, git 2.53.0, clean tree). It is not reproducible outside a live kickoff -- 15 mimic iterations passed.
- Risk: A single transient snapshot failure kills an otherwise healthy kickoff. The kickoff does the right thing structurally (fails with a structured message and preserves the worktree), but the run is lost to a flaky, non-deterministic git error rather than a real problem, and the empty streams make it hard to diagnose.
- Fix direction: Retry the snapshot once (short backoff) before failing, and capture GIT_TRACE output for the failing attempt when retries are exhausted so a genuinely recurring failure stays diagnosable.

### lane-guard-vs-cwd-writing-mcp-servers

- Origin: Phase 7 integration run 2026-07-05: test_kickoff_dual_lane failed 3/3 codex attempts with reason worktree_modified
- Severity: P3
- Problem: MCP servers that write project state into the lane's working directory on startup (e.g. serena creates .serena/ when it onboards a new project path) trip the lane worktree-integrity guard: the lane fails with reason worktree_modified even though its review report is fine. Observed because serena (present in the machine-wide codex MCP config, and therefore in the computed allowlist) wrote .serena/ into a scratch fixture repo that did not gitignore it. Any consumer repo that does not gitignore a configured MCP server's state dir is exposed.
- Risk: Kickoffs fail on machines with cwd-state-writing MCP servers configured, with a misleading worktree_modified diagnosis; users burn time suspecting the review agents. The integration suite works around it by excluding such servers from its allowlist (tests/integration/conftest.py _CWD_STATE_WRITING_MCP_SERVERS), but real consumers get no such protection.
- Fix direction: Pick one or more: (1) lane worktree-integrity guard gains a configurable exclusion set (config.json key or CLI flag) for known agent-tooling state dirs, defaulting to a small curated list; (2) doctor detects configured MCP servers known to write cwd state and warns with allowlist guidance; (3) document MCP allowlist hygiene (allowlist only review-relevant servers) in the USER-GUIDE customization section.

### init-cli-path-consumer-default

- Origin: Phase 7 E2E-1 plugin-path verification 2026-07-05, caveat C1 (tmp/e2e-plugin-report.md)
- Severity: P3
- Problem: multi-agent-review init writes cli_path: ./bin/multi-agent-review into the scaffolded config. That path is correct for consumers who copy the bin/ shims, but does not exist in a plugin-only consumer repo; skill CLI discovery validates runnability and falls through to the bundled plugin shim, so reviews work, but the config value is misleading to anyone reading it.
- Risk: Consumers debugging CLI resolution follow the config to a nonexistent path; confusion, not breakage.
- Fix direction: Either scaffold cli_path as null with a _comment explaining both consumption modes (bin/ shims vs installed plugin discovery), or have init detect a bin/ shim and only then write the path.

### output-root-in-worktree-guard-confusion

- Origin: Phase 7 E2E-1 plugin-path verification 2026-07-05, caveat C2 (tmp/e2e-plugin-report.md)
- Severity: P3
- Problem: The lane worktree-integrity guard fingerprints tracked+untracked state; only untracked tmp/ is exempt. An explicit --output-root pointing inside the reviewed worktree but outside tmp/ makes the untracked set grow during the run, so preflight/lanes fail with reason worktree_modified -- which says nothing about the actual cause (artifact location).
- Risk: A consumer who overrides --output-root to an in-repo path gets a confusing hard failure; the default (repo tmp/) is safe, so the edge only bites people trying to be tidy.
- Fix direction: Preflight-validate --output-root: if it resolves inside the review worktree and outside the exempted tmp/ subtree, fail fast with a clear message (or auto-exempt the given output root from the fingerprint).

### doctor-mcp-static-fallback-parity

- Origin: dogfood review wave lens-doctor-e2e-2 (2026-07-05), integrated finding
- Severity: P3
- Problem: _doctor_codex_mcp_check (cli.py) returns early with load-failure or no-servers guidance when live `codex mcp list --json` discovery fails or lists no servers, but the real disable-all kickoff path (_build_codex_mcp_overrides in runner.py) falls back to _discover_codex_mcp_servers_from_config() in both states and then emits enabled=false overrides for the static-config server set. Doctor does not model that fallback branch, so its prediction and remediation can diverge from what a default kickoff actually does in those two states.
- Risk: In the discovery-fails-but-TOML-parses and lists-empty-but-TOML-names-servers edges, doctor's guidance ("repair, no bypass" / "add an entry") may not match the kickoff outcome, and fallback-only override failures (e.g. override-unsafe server names present only in the static set) go undetected.
- Fix direction: Make _doctor_codex_mcp_check build and probe the same server set _build_codex_mcp_overrides would use for default disable-all mode, including the static-config fallback on discovery error and empty discovery; reserve the unbypassable load-failure guidance for cases where neither live discovery nor the static fallback yields a usable server list. Add doctor tests for both fallback states.

### review-worktree-lens-catalog-divergence

- Origin: dogfood review wave lens-doctor-e2e-2 (2026-07-05), integrated finding (Claude lane)
- Severity: P3
- Problem: kickoff --lens validates against the origin worktree's layered catalog (uncommitted overlay edits included), while a --review-worktree run re-validates inside run_kickoff against the detached-at-HEAD copy; _propagate_uncommitted_state materializes the files under review, not the uncommitted .multi-agent-review/prompt-templates.yaml overlay. A lens that exists only in an uncommitted origin overlay passes CLI validation and then fails late with blocker=unknown_lens (and in auto mode leaves a preserved worktree).
- Risk: Contradictory validation signals for one mistake -- the CLI accepts a lens the run then rejects; narrow UX trap, loud failure. The divergence class predates lens validation (overlay prompt content already differed the same way) but is now user-visible as two different error surfaces.
- Fix direction: Make one catalog authoritative in that mode (skip origin-side CLI lens validation when --review-worktree is set, or thread the CLI-loaded catalog through KickoffConfig.template_catalog); at minimum, extend the unknown_lens failure message to note that an uncommitted overlay lens is invisible to the detached review worktree. Add a kickoff test for an origin-only uncommitted overlay lens with --review-worktree.

## Resolved
