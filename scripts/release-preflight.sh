#!/usr/bin/env bash
# release-preflight.sh -- scan the tracked tree for internal markers that must
# never reach the public repo, and (optionally) verify version lockstep.
#
# PUSH-GUARD CONTRACT (shared with scripts/release.sh):
#   - The PUBLIC repo URL (github.com/ssimeonov/multi-agent-review) appears ONLY
#     inside scripts/release.sh. It is never added as a git remote on the
#     working checkout; the only configured remote is `origin` = the PRIVATE
#     repo (ssimeonov/multi-agent-review-private).
#   - Public pushes use the bare-URL form, so no accidental push can happen.
#   - A human at a TTY must type "yes" to authorize a public release; the gate
#     in release.sh reads from /dev/tty and cannot be satisfied via stdin.
#
# This script is standalone and reusable: run it any time to check hygiene, or
# pass a version (X.Y.Z) to additionally enforce the release lockstep checks.
#
# Usage:
#   scripts/release-preflight.sh            # marker sweep only
#   scripts/release-preflight.sh 0.3.1      # marker sweep + version lockstep
#
# Exit codes:
#   0  clean
#   1  one or more violations
#   2  internal error (bad pathspec, missing python3, etc.)

set -euo pipefail

# Resolve this script's directory with the same portable fallback the bin/
# shims and build-user-guide.sh use: `readlink -f` is GNU-only, so fall back to
# the raw path on macOS and other systems whose readlink lacks -f.
SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

VERSION="${1:-}"

violations=0

report() {
	printf '%s\n' "$1" >&2
}

# Sweep the TRACKED tree for a single internal-marker pattern.
#
# git grep only searches tracked files in the working tree, so untracked and
# gitignored files are never flagged (matches the "tracked tree" contract).
#
# SELF-MATCH EXCLUSION: the two release scripts are deliberately excluded from
# the sweep. release.sh legitimately embeds the public GitHub URL, and BOTH
# scripts carry these very marker strings as grep-pattern literals -- sweeping
# them would flag the tooling on its own source. Excluding them keeps the sweep
# honest about the rest of the tree; a human reviews these two scripts directly.
#
# An optional third argument is an ERE of ALLOWED lines: hits matching it are
# dropped before reporting. Used for documentation placeholders that are
# generic by construction (e.g. /home/user in worked examples), not leaks.
sweep() {
	local label="$1" pattern="$2" allow="${3:-}" hits rc
	set +e
	hits="$(git -C "$REPO_ROOT" grep -n -I -e "$pattern" -- \
		':(exclude)scripts/release.sh' \
		':(exclude)scripts/release-preflight.sh')"
	rc=$?
	set -e
	if [ "$rc" -gt 1 ]; then
		report "ERROR: git grep failed (rc=$rc) for pattern '$pattern'."
		exit 2
	fi
	if [ "$rc" -eq 0 ] && [ -n "$allow" ]; then
		set +e
		hits="$(printf '%s\n' "$hits" | grep -v -E -e "$allow")"
		set -e
	fi
	if [ "$rc" -eq 0 ] && [ -n "$hits" ]; then
		report "VIOLATION [$label]: pattern '$pattern' found in tracked files:"
		printf '%s\n' "$hits" | while IFS= read -r line; do
			report "    $line"
		done
		violations=$((violations + 1))
	fi
}

plugin_version() {
	python3 - "$REPO_ROOT/.claude-plugin/plugin.json" <<'PY'
import json
import sys
try:
    with open(sys.argv[1]) as handle:
        print(json.load(handle).get("version", ""))
except FileNotFoundError:
    print("")
PY
}

pyproject_version() {
	python3 - "$REPO_ROOT/pyproject.toml" <<'PY'
import sys
try:
    import tomllib
    with open(sys.argv[1], "rb") as handle:
        print(tomllib.load(handle).get("project", {}).get("version", ""))
except Exception:
    print("")
PY
}

# --- Internal-marker sweep -------------------------------------------------
#
# "Machine-specific references" from the design are covered by the absolute
# home-directory path patterns below (/Users/ on macOS, /home/ on Linux); a
# clean public tree carries no absolute developer paths at all.
#
# /home/user is the canonical generic placeholder in the shipped skill
# walkthroughs and test fixtures, so it is allowed; any other /home/<name>
# still fails the sweep.
sweep "absolute /Users/ path" "/Users/"
sweep "absolute /home/ path" "/home/" '/home/user($|[^a-zA-Z0-9_-])'
sweep "origin-monorepo reference" "device-attribution-prototype"
sweep "private repo reference" "multi-agent-review-private"
sweep "owner placeholder" "<owner"

# --- Version lockstep (only when a version argument is supplied) -----------
if [ -n "$VERSION" ]; then
	if ! command -v python3 >/dev/null 2>&1; then
		report "ERROR: python3 is required for the version lockstep checks."
		exit 2
	fi

	changelog="$REPO_ROOT/CHANGELOG.md"
	if [ ! -f "$changelog" ]; then
		report "VIOLATION [changelog]: CHANGELOG.md not found at $changelog"
		violations=$((violations + 1))
	elif ! grep -Fq "[$VERSION]" "$changelog"; then
		report "VIOLATION [changelog]: no entry heading for [$VERSION] in CHANGELOG.md"
		violations=$((violations + 1))
	fi

	pv="$(plugin_version)"
	yv="$(pyproject_version)"
	if [ "$pv" != "$VERSION" ]; then
		report "VIOLATION [lockstep]: plugin.json version '$pv' != requested '$VERSION'"
		violations=$((violations + 1))
	fi
	if [ "$yv" != "$VERSION" ]; then
		report "VIOLATION [lockstep]: pyproject.toml version '$yv' != requested '$VERSION'"
		violations=$((violations + 1))
	fi
	if [ "$pv" != "$yv" ]; then
		report "VIOLATION [lockstep]: plugin.json '$pv' and pyproject.toml '$yv' disagree"
		violations=$((violations + 1))
	fi
fi

if [ "$violations" -gt 0 ]; then
	report "release-preflight: FAILED with $violations violation(s)."
	exit 1
fi

echo "release-preflight: clean."
