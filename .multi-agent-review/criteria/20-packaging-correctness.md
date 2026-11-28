---
templates:
  - review.default
---

## Packaging correctness (repo criteria)

This repo ships as a Claude Code marketplace plugin AND a `uv`-installable
Python package. Packaging mistakes surface only after install, so scrutinize:

- `.claude-plugin/plugin.json` and `.claude-plugin/marketplace.json` must be
  valid JSON with the fields Claude Code requires (name, version, and a
  `source`/plugin entry that resolves). A marketplace entry that points at a
  path or name the repo does not provide is a finding.
- `CLAUDE_PLUGIN_ROOT` is the replace-on-update plugin cache (wiped and rebuilt
  every update); `CLAUDE_PLUGIN_DATA` is the persistent per-plugin state dir.
  Anything durable (the `uv` venv, caches) must land under `CLAUDE_PLUGIN_DATA`,
  never under `CLAUDE_PLUGIN_ROOT`. Flag any code or shim that writes state into
  the plugin root.
- A skill's shell commands do not receive `CLAUDE_PLUGIN_ROOT` or
  `CLAUDE_PLUGIN_DATA`, and may run in a sandbox that blocks writes outside the
  working directory. Flag anything an installed plugin needs at run time that
  depends on those variables being set, or that writes once the environment is
  built.
- Resource access inside the package must use `importlib.resources` (or an
  equivalent that survives being zipped/installed), not `__file__`-relative path
  math that breaks in a wheel. Flag `Path(__file__).parent / ...` reaching for
  packaged data files.
- The wheel/sdist must actually include the non-Python assets the runtime reads
  (e.g. `prompt-templates.yaml`, packaged templates). Check `pyproject.toml`
  package-data / include globs against what the code loads at runtime; a file
  read at runtime but not shipped is a P1.
