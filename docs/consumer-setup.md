# Consumer Repo Setup

This document has moved. The tool is now a Claude Code plugin bundled with its
CLI, not a sibling checkout copied in by an installer, so the old wiring steps no
longer apply.

Where the content went:

- **Installing and updating** (plugin install, marketplace updates, CLI-only
  `uv tool install`, version pinning): the repo [README](../README.md) --
  "Install" and "How updates flow".
- **Per-repo customization** (the `.multi-agent-review/` layout, `config.json`
  fields, lenses, backlog kinds, criteria chunks, the prompt-template overlay,
  `init` and `doctor`, template resolution): the
  [User Guide](../skills/multi-review/references/USER-GUIDE.md).
- **Terminology and what a review does end to end**: the same
  [User Guide](../skills/multi-review/references/USER-GUIDE.md).
- **Claude Code host invariants** (sandbox override, env inheritance, Codex MCP
  failure modes and the allowlist escape hatch): `docs/claude-code-host-notes.md`.

For a live, repo-aware answer inside a session, run `/multi-review help`.
