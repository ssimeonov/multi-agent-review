---
templates:
  - review.default
  - review.security
---

## Shell shim safety (repo criteria)

The `bin/` shims and `examples/consumer-bin-shims/` are hand-written bash that
runs before any Python does, so a bug here breaks every consumption mode. Hold
them to these standards:

- Every shim must begin with `set -euo pipefail`. Flag any shim missing it, or
  any construct that silently defeats it (an unguarded command in a pipeline, a
  `|| true` that swallows a real failure).
- Every parameter expansion that can carry a path or user value must be
  double-quoted (`"$MULTI_AGENT_REVIEW_HOME"`, `"${BASH_SOURCE[0]}"`,
  `"$PROJECT_DIR"`). An unquoted expansion that could word-split or glob is a
  finding.
- Argument passthrough must preserve argv boundaries: `"$@"`, never `$@` or
  `$*`. The final `exec ... "$@"` is the contract.
- The resolution order (`MULTI_AGENT_REVIEW_HOME` -> `CLAUDE_PLUGIN_ROOT` ->
  self-location, where a tree with `.git` is a checkout and any other tree is an
  installed plugin) must be honored exactly, first match wins, with no silent
  fallback to a different checkout when a variable is set but points at a missing
  tree. A set-but-broken override should fail loudly, not degrade to
  self-location.
- Exit codes must propagate: the shim's exit status must be the CLI's. `exec`
  is correct; a plain call that drops `$?` is not.
- `readlink -f` is not portable to stock macOS `readlink`; verify the
  fallback (`|| echo "${BASH_SOURCE[0]}"`) is present wherever it is used.
