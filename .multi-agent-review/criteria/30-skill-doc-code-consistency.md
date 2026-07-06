## Skill / doc / code consistency (repo criteria)

This repo's docs and skill instructions ARE the product contract, and drift
between them and the code is the exact failure class this redesign exists to
kill. Treat a documented behavior that the code does not implement (or the
reverse) as a real finding, not a nitpick:

- `skills/multi-review/SKILL.md` and `skills/multi-review/references/help.md`
  describe CLI subcommands, flags, and behaviors. Every flag or subcommand they
  instruct the skill to use must exist in `src/multi_agent_review/cli.py` with
  the described semantics. A referenced flag that was renamed or removed is a
  finding; a documented default that disagrees with argparse is a finding.
- `README.md` and `skills/multi-review/references/USER-GUIDE.md` describe the
  install/dev/customization workflows. Commands, paths (`.multi-agent-review/`,
  `config/review-config.json` legacy), env vars (`MULTI_AGENT_REVIEW_HOME`,
  `CLAUDE_PLUGIN_ROOT`), and config keys they mention must match the code and
  the example config.
- Config-schema descriptions (`config_version`, `backlog`, `cli_path`,
  `worktree_root`, `default_lens`, `review_standard_path`)
  must agree across SKILL.md, the USER-GUIDE, `init`'s scaffold, and the loader
  in `src/multi_agent_review/config.py`.
- When code and docs disagree, say which one you believe is correct and why;
  do not just note "these differ."
