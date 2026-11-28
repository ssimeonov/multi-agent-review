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

### allowlist-off-list-plugin-server

- Origin: Codex plugin MCP fix (2026-11-06), left out of that change's scope on purpose
- Severity: P3
- Problem: _build_codex_mcp_overrides in runner.py turns the Codex plugin system off only in disable-all mode. In allowlist mode plugins stay on, so a plugin-provided server missing from --mcp-allow still gets `-c mcp_servers.<name>.enabled=false`, which Codex rejects with `invalid transport` because config.toml declares no transport for it.
- Risk: An allowlist user with any Codex plugin server must name that server too, or the Codex lane fails preflight and the review drops to claude-only. Doctor does not predict this, because _doctor_codex_mcp_check probes only the default disable-all overrides.
- Fix direction: In allowlist mode, tell declared servers from plugin-provided ones by comparing discovery with plugins on and off. Turn plugins off when no allowlisted server is plugin-provided; otherwise decide how to exclude an off-list plugin server, since an enabled=false override cannot. Add runner tests for both cases.

### full-allowlist-still-rejects-unsafe-server-names

- Origin: review codex-plugin-fix (2026-11-06)
- Severity: P3
- Problem: _build_codex_mcp_overrides in runner.py calls _codex_override_key(server) before deciding whether the server needs an override, so a name such as my.server raises LaneMcpDiscoveryError even when it is allowlisted and no override would be emitted. _doctor_codex_mcp_check still recommends the allowlist escape hatch for this state, and test_codex_mcp_unsafe_server_name_warns_with_allowlist_guidance asserts that advice.
- Risk: A user following doctor's advice still loses the Codex lane with exit 20 (mcp_discovery_failed). The test reads as proof that the escape hatch works when it does not.
- Fix direction: Build the override key only inside the if disable: branch, so an allowlisted unsafe name emits nothing. If that is deferred, give this doctor branch accurate guidance and correct the test.

### stale-section-11-references-to-the-host-notes

- Origin: review codex-plugin-fix (2026-11-06)
- Severity: P3
- Problem: Six references cite Section 11 of docs/claude-code-host-notes.md, which ends at Section 9: the --merge-mcp-mode help text in cli.py, the merge-lane flag table row and merge-lane paragraph in src/multi_agent_review/README.md, tests/integration/README.md, tests/integration/conftest.py (codex_mcp_allow_csv docstring), and tests/integration/test_global_merge.py.
- Risk: Users and contributors following troubleshooting references reach a section that does not exist.
- Fix direction: Point all six at Section 9, or at a stable heading such as Codex execution and MCP-override strictness so renumbering cannot break them again.

### codex-model-guard-ignores-project-level-config

- Origin: review codex-plugin-fix (2026-11-06), finding F2, deferred to a separate model-work pass
- Severity: P2
- Problem: _latest_codex_model in lane_models.py checks its no-downgrade guard against _configured_codex_model, which reads only the user-level config from codex_config_path. A trusted project-local .codex/config.toml is ignored, and codex_cli_args then passes the catalog model as an explicit --model, overriding the project's choice. The code path is confirmed by reading it; the reproduction was reported by the review lanes and not rerun outside them.
- Risk: A review can silently run an older model with source=latest and no warning, breaking the guide's promise that a configured model missing from the catalog is preserved.
- Fix direction: Resolve the effective model for the lane worktree and environment before applying the guard. Add a test for project-local precedence.

### doctor-crashes-on-an-unreadable-review-config

- Origin: review codex-plugin-fix (2026-11-06), finding F4, deferred to a separate model-work pass
- Severity: P3
- Problem: load_review_config in config.py wraps only json.JSONDecodeError, so path.read_text can still raise UnicodeDecodeError or OSError. _repo_override in lane_models.py catches only ReviewConfigError and _doctor_lane_models_check in cli.py catches only LaneModelError, so the exception escapes doctor.
- Risk: An unreadable or invalidly encoded .multi-agent-review/config.json aborts doctor, including the machine-readable output used for onboarding.
- Fix direction: Normalize read and decode failures to ReviewConfigError in load_review_config so doctor returns a structured failure. Cover invalid UTF-8 and read failures.

### legacy-config-warning-skipped-outside-kickoff

- Origin: review codex-plugin-fix (2026-11-06), finding F7, deferred to a separate model-work pass
- Severity: P3
- Problem: _repo_override in lane_models.py calls load_review_config with on_legacy=None so lanes do not repeat the deprecation notice. Kickoff warns through its own earlier load, but standalone launch-lane and doctor have no such load, so they read config/review-config.json silently.
- Risk: Users keep relying on the legacy config file without the migration notice the configuration contract promises.
- Fix direction: Emit the deprecation notice once per command, and suppress repeated lane reads only when an earlier load has already warned. Cover the standalone entrypoints.

### guide-says-model-changes-need-a-commit

- Origin: review codex-plugin-fix (2026-11-06), finding F8, deferred to a separate model-work pass
- Severity: P3
- Problem: skills/multi-review/references/USER-GUIDE.md says "Lanes read this from the review worktree, so commit the change before it takes effect". The review reported that selection reads the current review-worktree contents and that _propagate_uncommitted_state in workflow.py can carry an uncommitted config into an automatic review worktree. The guide text is confirmed; the propagation behavior was reported by the review lanes and not rerun outside them.
- Risk: Users can mispredict which model and cost settings a review will use, especially in dirty-scope reviews.
- Fix direction: Describe the current-worktree behavior and when uncommitted config is materialized into an automatic review worktree, then regenerate USER-GUIDE.html.

### doctor-override-warning-blames-enabled-false-too-broadly

- Origin: review codex-plugin-fix (2026-11-06), residual risk in the integrated report
- Severity: P3
- Problem: _doctor_codex_mcp_check in cli.py reports that codex rejects the enabled=false override for any failed override-apply probe, and _CODEX_MCP_OVERRIDE_FIX repeats that wording. A probe can carry only -c features.plugins=false when no declared server remains, so no enabled=false override was involved.
- Risk: A user with no declared servers is pointed at an override that was never emitted and at a server entry that does not exist.
- Fix direction: Word the failure from the args actually probed, naming enabled=false only when the probe carried one. Add a test for a failing probe that holds only the plugin override.

### result-file-keeps-paths-from-the-removed-review-worktree

- Origin: review codex-plugin-fix (2026-11-06), observed in the run's review-summarize output
- Severity: P3
- Problem: With --review-worktree auto, result.json records report paths under the automatic worktree through _agent_entry in workflow.py. _copy_review_artifacts copies the reports back to the origin tmp/ and the worktree is removed on success, but the recorded paths are not rewritten, so result.json and the review-summarize tree point at files that no longer exist.
- Risk: The navigable report paths the summary promises are dead after every successful automatic-worktree review, while the real copies sit elsewhere with nothing pointing at them.
- Fix direction: Rewrite report paths in the copied result.json to the origin copies after copy-back, or have review-summarize resolve them. Add a test for a successful auto-worktree run.

### integration-fixtures-can-run-the-installed-plugin-instead-of-the-checkout

- Origin: review agentdeleg-w1-1106T1816 (2026-11-06)
- Severity: P3
- Problem: agent_env() strips MULTI_AGENT_REVIEW_HOME but keeps CLAUDE_PLUGIN_ROOT, and the shim prefers that variable over its own location.
- Risk: Run from a plugin-hosted session, integration tests can exercise the installed plugin instead of the checkout under test, so a pass or failure may describe different code.
- Fix direction: Strip CLAUDE_PLUGIN_ROOT in the fixture, or pin MULTI_AGENT_REVIEW_HOME to the repo root. Keep the shim's precedence, which is right for installed use.

### review-standard-path-can-break-the-shared-config-rule

- Origin: evaluation of the cli_path fix (2026-11-06), found by reading SKILL.md, not reproduced
- Severity: P3
- Problem: The shared-file rule under Config Schema in SKILL.md says never to write an absolute or ~-prefixed path, and to write a key only for a fact that holds in every clone. Review Standard Discovery breaks both. "Yes + path provided" saves the user's path without checking it, and "the file no longer exists, warn the user and clear the config entry" rewrites the shared file because of what one clone has on disk.
- Risk: An absolute review_standard_path is bound to one machine, and a clone missing the file (an older branch, an ignored file) clears the setting for everyone once that change is committed. This is the same failure the cli_path fix removed.
- Fix direction: Follow the cli_path handling: save only a repo-relative path, use any other path for the session only and say why, and on a missing file warn without writing unless the user asks to clear it. Pin the wording with a docs contract test like CliPathDocsContractTests in test_cli.py.

### broken-repo-relative-cli-path-gets-no-reset-offer

- Origin: evaluation of the cli_path fix (2026-11-06), found by reading SKILL.md, not reproduced
- Severity: P3
- Problem: In CLI Discovery in SKILL.md, an absolute or out-of-repo cli_path gets an offer to reset it to null, but "Repo-relative but not runnable" only reports the broken override and leaves the value for the user to fix or clear. A plugin-only repo that still holds the ./bin/multi-agent-review value init used to scaffold takes this branch.
- Risk: Those repos see the same warning every session until someone edits the file by hand, even though null is the right value and the skill could set it with the user's consent.
- Fix direction: Offer the same reset to null in the not-runnable branch and keep the value if the user declines, since a repo that expects the shim may only be missing a setup step. Cover the wording in CliPathDocsContractTests in test_cli.py.

### global-merge-claude-asked-to-write-report

- Origin: D6 test review d6merged-w1-1127T0327 (Claude lane, finding 6), 2026-11-27
- Severity: P3
- Problem: merge.global says "Write your report to $output_report_path AND return it as your final message." Auto-mode Claude lanes have no Write or Edit tool, so the lane must use a shell heredoc, which the classifier may deny outside the project, or give up on the write.
- Risk: Wasted turns, extra denials that make the lane log's denial count noisy, and "could not write the file" text in the final message, which the report contract forbids. The write is redundant: _extract_claude_result already saves the report from the result event. The default merge provider is Codex, so only an explicit --provider claude is exposed.
- Fix direction: Drop the write instruction for Claude-provider merges, or make it depend on the provider.

### claude-permission-mode-propagation-untested

- Origin: D6 test review d6merged-w1-1127T0327 (Claude lane, residual risks; Codex lane, test gaps), 2026-11-27
- Severity: P3
- Problem: Workflow tests do not check that kickoff hands claude_permission_mode to each run_lane call (preflight, review lanes, merge, global-merge), or that it writes the decisions.log and metadata keys. The global-merge CLI test covers only the default, and _claude_permission_denials has no test for several result events or for lines that mention the key outside a result event.
- Risk: Because the default is auto, a dropped keyword argument would silently ignore --claude-permission-mode bypass for that lane, and no test would fail.
- Fix direction: Add workflow tests that record the mode each run_lane call receives in both modes, plus parser tests for repeated result events.

### lane-transcripts-retention-and-location

- Origin: D6 test review d6merged-w1-1127T0327 (Claude lane, residual risks), 2026-11-27
- Severity: P3
- Problem: Auto-mode lanes keep their session transcripts, but they are subject to cleanupPeriodDays (30 days by default), they hold the full prompt and whatever the lane read from the reviewed repo, and with --review-worktree auto each wave leaves a Claude Code projects folder named for a deleted path. No absolute transcript path is recorded, and preflight lanes also create transcripts (about 160 KB each).
- Risk: Later analysis cannot find a lane's transcript reliably, and users may not expect reviewed code to persist in transcripts.
- Fix direction: Record the expected transcript path in the lane log and result.json, document retention, and consider --no-session-persistence for preflight lanes.

### lane-denials-not-in-kickoff-status

- Origin: 0.5.1 review v051-w1-1127T0451 (both lanes), and the D6 test review's Claude lane finding 1, 2026-11-27
- Severity: P3
- Problem: Claude lanes log their session's permission mode and the number of denied actions, but result.json, kickoff status, the integrated report and review-summarize carry neither. A lane whose checks were denied under the user's rules can return a report that looks complete.
- Risk: A review that could not run tests or read some files reads the same as a full one.
- Fix direction: Add permission_mode, session_id and permission_denials to each lane's result.json entry, and have review-summarize and the integrated report say when a lane had denials.

## Resolved

### init-cli-path-consumer-default

- Origin: Phase 7 E2E-1 plugin-path verification 2026-07-05, caveat C1 (tmp/e2e-plugin-report.md)
- Severity: P3
- Problem: multi-agent-review init writes cli_path: ./bin/multi-agent-review into the scaffolded config. That path is correct for consumers who copy the bin/ shims, but does not exist in a plugin-only consumer repo; skill CLI discovery validates runnability and falls through to the bundled plugin shim, so reviews work, but the config value is misleading to anyone reading it.
- Risk: Consumers debugging CLI resolution follow the config to a nonexistent path; confusion, not breakage.
- Fix direction: Either scaffold cli_path as null with a _comment explaining both consumption modes (bin/ shims vs installed plugin discovery), or have init detect a bin/ shim and only then write the path.
- Resolution: 2026-09-24. init now scaffolds cli_path: null, and its _comment explains that null means run-time auto-discovery (installed plugin, then PATH, then ./bin/) and that absolute paths do not belong in the checked-in file. Fixed together with the broader rule that config.json stays machine-independent: SKILL.md CLI Discovery no longer persists a discovered path into cli_path, honors only a repo-relative override, and reports an absolute or out-of-repo value as machine-specific drift with an offer to reset it to null. CliPathDocsContractTests (test_cli.py) pins the skill and guide text.
