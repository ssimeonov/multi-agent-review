#!/usr/bin/env bash
# Regenerate skills/multi-review/references/USER-GUIDE.html from USER-GUIDE.md.
#
# The Markdown is the only edited source; the HTML is a committed, generated
# artifact. Run this after editing USER-GUIDE.md, then commit both files.
#
# Rendering lives in scripts/render_user_guide.py (shared with the drift test).
# It uses the `markdown` library, pinned in pyproject.toml's dev dependency
# group; `uv run` provides it, so no `--with` install and no network are needed
# to build. The output is deterministic (no timestamps): running this twice on
# the same Markdown yields byte-identical HTML, which is what lets
# test_user_guide_drift.py diff the committed HTML against a fresh render.
#
# Offline note: the generated HTML loads Mermaid from a CDN to render diagrams,
# so viewing the diagrams in a browser needs network access; generating the HTML
# does not, and the prose reads fine offline.
set -euo pipefail

# Resolve this script's directory with the same portable fallback the bin/
# shims use: `readlink -f` is GNU-only, so fall back to the raw path on macOS
# and other systems whose readlink lacks -f.
SCRIPT_DIR="$(cd "$(dirname "$(readlink -f "$0" 2>/dev/null || echo "$0")")" && pwd)"
REPO_ROOT="$(cd "$SCRIPT_DIR/.." && pwd)"

uv run --project "$REPO_ROOT" python "$SCRIPT_DIR/render_user_guide.py" "$@"
