#!/usr/bin/env bash
# release.sh <version> -- cut and push one public snapshot release.
#
# PUSH-GUARD CONTRACT:
#   - The PUBLIC repo URL (github.com/ssimeonov/multi-agent-review) appears ONLY
#     in this file. It is never added as a git remote on the working checkout;
#     the only configured remote is `origin` = the PRIVATE repo
#     (ssimeonov/multi-agent-review-private). Pushes here use the bare-URL form,
#     so no public remote is ever wired up and no push can happen by accident.
#   - A human at a TTY must type the literal "yes" to authorize the push. The
#     confirmation is read from /dev/tty, NOT stdin, so piping input (e.g.
#     `yes | scripts/release.sh ...`) cannot satisfy it. With no controlling
#     terminal the release aborts.
#
# Each public release is a single snapshot commit built with `git commit-tree`
# from the current tree (HEAD^{tree}), parented on the previous public release
# commit (the first release is parentless, message "Initial public release";
# later ones "Release vX.Y.Z: <one-line summary>"). The commit is pushed to
# public `main` and tagged vX.Y.Z.
#
# After the public push, the same snapshot commit and tag are mirrored to the
# PRIVATE origin on the `public-mirror` branch, so the private repo carries a
# durable, browsable record of public history alongside `main`. The mirror is a
# convenience only: a mirror-side failure never rolls back the public release,
# it just prints a warning.
#
# This script does no version bumping, changelog editing, or public-remote
# configuration.
#
# Usage:
#   scripts/release.sh 0.3.1

set -euo pipefail

# The public destination. This URL exists ONLY here (see contract above).
# SSH form so the maintainer's existing GitHub SSH key authenticates the push
# with no username/password prompt (an HTTPS URL would require a git credential
# helper backed by a token). It is still only a literal string here, never a
# configured remote, so the push guard is unchanged.
PUBLIC_URL="git@github.com:ssimeonov/multi-agent-review.git"

SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

die() {
	printf 'release: %s\n' "$1" >&2
	exit 1
}

# Open the controlling terminal on fd 3. Kept as its own function so a failed
# open (no controlling terminal) does NOT permanently redirect the shell's own
# descriptors, and so the caller can suppress just this call's stderr.
open_tty() {
	exec 3<>/dev/tty
}

# Prompt on and read one line from the human terminal (/dev/tty), never stdin,
# so piped input cannot answer it. Sets TTY_LINE. Returns non-zero if there is
# no controlling terminal.
TTY_LINE=""
read_tty_line() {
	local prompt="$1"
	if ! open_tty 2>/dev/null; then
		return 1
	fi
	printf '%s' "$prompt" >&3
	IFS= read -r TTY_LINE <&3 || TTY_LINE=""
	exec 3<&-
	return 0
}

# The confirmation gate. Reads from /dev/tty (not stdin); requires the literal
# string "yes"; anything else -- including EOF -- aborts. With no controlling
# terminal it dies, because a human at a keyboard is mandatory.
confirm_release() {
	if ! open_tty 2>/dev/null; then
		die "a human terminal is required to confirm the release (/dev/tty unavailable)."
	fi
	printf 'Type exactly "yes" to push to PUBLIC main and tag v%s: ' "$VERSION" >&3
	local reply=""
	IFS= read -r reply <&3 || reply=""
	exec 3<&-
	[ "$reply" = "yes" ]
}

# --- Preconditions ---------------------------------------------------------

VERSION="${1:-}"
[ -n "$VERSION" ] || die "usage: release.sh <version>  (e.g. release.sh 0.3.1)"

if ! printf '%s' "$VERSION" | grep -Eq '^[0-9]+\.[0-9]+\.[0-9]+$'; then
	die "version '$VERSION' is not shaped like X.Y.Z"
fi

if [ -n "$(git -C "$REPO_ROOT" status --porcelain)" ]; then
	die "working tree is not clean; commit or stash changes before releasing."
fi

current_branch="$(git -C "$REPO_ROOT" rev-parse --abbrev-ref HEAD)"
if [ "$current_branch" != "main" ]; then
	die "must release from 'main'; currently on '$current_branch'."
fi

command -v python3 >/dev/null 2>&1 || die "python3 is required to read version fields."

plugin_version="$(python3 - "$REPO_ROOT/.claude-plugin/plugin.json" <<'PY'
import json
import sys
try:
    with open(sys.argv[1]) as handle:
        print(json.load(handle).get("version", ""))
except FileNotFoundError:
    print("")
PY
)"

pyproject_version="$(python3 - "$REPO_ROOT/pyproject.toml" <<'PY'
import sys
try:
    import tomllib
    with open(sys.argv[1], "rb") as handle:
        print(tomllib.load(handle).get("project", {}).get("version", ""))
except Exception:
    print("")
PY
)"

if [ "$plugin_version" != "$VERSION" ]; then
	die "plugin.json version '$plugin_version' != requested '$VERSION' (lockstep)."
fi
if [ "$pyproject_version" != "$VERSION" ]; then
	die "pyproject.toml version '$pyproject_version' != requested '$VERSION' (lockstep)."
fi

# --- Preflight sweep + lockstep --------------------------------------------

echo "release: running preflight sweep..."
if ! "$SCRIPT_DIR/release-preflight.sh" "$VERSION"; then
	die "preflight failed; aborting release."
fi

# --- Unit suite (fail closed) ----------------------------------------------

echo "release: running unit suite (uv run pytest)..."
if ! ( cd "$REPO_ROOT" && uv run pytest ); then
	die "unit suite failed; aborting release."
fi

# --- Determine parent + message (query the public repo directly) -----------

echo "release: querying public repo for the previous release..."
ls_remote_out="$(git -C "$REPO_ROOT" ls-remote "$PUBLIC_URL" refs/heads/main)"
parent="$(printf '%s\n' "$ls_remote_out" | head -n 1 | cut -f1)"

msg_file="$(mktemp "${TMPDIR:-/tmp}/mar-release-msg.XXXXXX")"
trap 'rm -f "$msg_file"' EXIT

if [ -z "$parent" ]; then
	first_release=1
	printf 'Initial public release\n' >"$msg_file"
else
	first_release=0
	# Read the one-line summary from the human terminal.
	if ! read_tty_line "Enter a one-line summary for Release v$VERSION: "; then
		die "a human terminal is required to supply the release summary."
	fi
	summary="$TTY_LINE"
	[ -n "$summary" ] || die "release summary must not be empty."
	printf 'Release v%s: %s\n' "$VERSION" "$summary" >"$msg_file"
fi

# --- Build the snapshot commit ---------------------------------------------

tree="$(git -C "$REPO_ROOT" rev-parse "HEAD^{tree}")"
if [ "$first_release" -eq 1 ]; then
	new_commit="$(git -C "$REPO_ROOT" commit-tree "$tree" -F "$msg_file")"
else
	new_commit="$(git -C "$REPO_ROOT" commit-tree "$tree" -p "$parent" -F "$msg_file")"
fi

# --- Show what will ship ---------------------------------------------------

echo
echo "=================================================================="
echo "About to publish version v$VERSION to PUBLIC main + tag v$VERSION"
echo "  public target: $PUBLIC_URL"
echo "  snapshot commit: $new_commit"
if [ "$first_release" -eq 1 ]; then
	echo "  parent: (none -- first public release)"
else
	echo "  parent: $parent"
fi
echo "------------------------------------------------------------------"
echo "Commit message:"
sed 's/^/    /' "$msg_file"
echo "------------------------------------------------------------------"
if [ "$first_release" -eq 1 ]; then
	echo "First release -- summary of the snapshot:"
	git -C "$REPO_ROOT" show --stat "$new_commit"
	echo
	echo "Files in the snapshot:"
	git -C "$REPO_ROOT" ls-tree -r --name-only "$new_commit"
else
	echo "Full tree diff vs previous public release ($parent):"
	git -C "$REPO_ROOT" diff "$parent" "$new_commit"
fi
echo "=================================================================="
echo

# --- Interactive confirmation gate (cannot be satisfied non-interactively) -

confirm_release || die "release aborted (confirmation not given)."

# --- Push ------------------------------------------------------------------

echo "release: pushing snapshot commit to public main..."
git -C "$REPO_ROOT" push "$PUBLIC_URL" "$new_commit:refs/heads/main" \
	|| die "push to public main failed."

echo "release: creating annotated tag v$VERSION on the snapshot commit..."
# The tag points at a commit that is not on any local branch. That is expected
# and fine -- it is the local record of exactly what shipped; do NOT delete it.
git -C "$REPO_ROOT" tag -a "v$VERSION" -m "v$VERSION" "$new_commit" \
	|| die "creating tag v$VERSION failed."

echo "release: pushing tag v$VERSION to public..."
git -C "$REPO_ROOT" push "$PUBLIC_URL" "refs/tags/v$VERSION" \
	|| die "pushing tag v$VERSION failed."

# --- Private mirror (browsable record of public history) -------------------
# The public release has already succeeded above. `public-mirror` tracks exactly
# what public main contains, and the release tag is copied to the private origin
# too, so the private repo shows the vX.Y.Z history next to `main`. Every step
# here is best-effort: a failure warns but never fails the release, because the
# public artifact is already live.

MIRROR_BRANCH="public-mirror"
echo "release: updating private mirror branch '$MIRROR_BRANCH' -> $new_commit..."
if ! git -C "$REPO_ROOT" update-ref "refs/heads/$MIRROR_BRANCH" "$new_commit"; then
	echo "release: WARNING: could not update local ref '$MIRROR_BRANCH' (public release already succeeded)." >&2
elif ! git -C "$REPO_ROOT" push origin "refs/heads/$MIRROR_BRANCH"; then
	echo "release: WARNING: could not push '$MIRROR_BRANCH' to private origin; re-run: git push origin $MIRROR_BRANCH (public release already succeeded)." >&2
else
	git -C "$REPO_ROOT" push origin "refs/tags/v$VERSION" \
		|| echo "release: WARNING: could not push tag v$VERSION to private origin (public release already succeeded)." >&2
fi

echo
echo "release: done. Published v$VERSION (commit $new_commit) to public main."
echo "release: private mirror branch '$MIRROR_BRANCH' points at $new_commit."
