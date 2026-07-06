---
templates:
  - review.default
---

## Config migration safety (repo criteria)

The config contract just moved from the legacy `config/review-config.json`
(versionless) to `.multi-agent-review/config.json` (`config_version: 2`). The
migration path must be safe in both directions:

- The legacy-location fallback must be a deprecation ramp, not a silent
  permanent alias: reading `config/review-config.json` must emit the deprecation
  notice, and the new location must win when both exist. Flag any path where the
  legacy file is read without warning, or where legacy silently shadows the new
  location.
- `config_version` handling must not silently accept a stale or future schema.
  A missing/older version is a migration prompt (the skill's job), not a silent
  proceed; a newer version must tell the user to update, not edit the config
  down. Flag engine code that coerces or ignores the version in a way that
  masks drift.
- Malformed config must degrade loudly and safely: invalid JSON or a non-object
  top level should raise/warn, and the worktree-root resolver must fall back to
  the default WITH a warning, never crash or pick an attacker-influenced path.
- Keys beginning with `_` are inline documentation and must be ignored by the
  loader, not treated as config. Verify the loader actually skips them.
