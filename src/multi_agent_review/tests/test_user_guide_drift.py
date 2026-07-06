"""Drift check for the generated HTML user guide.

Regenerates the HTML from the committed `USER-GUIDE.md` and asserts it matches
the committed `USER-GUIDE.html` byte-for-byte. This runs in the plain unit suite
(`uv run pytest`) with no network access and no skips: the `markdown` renderer is
a pinned dev dependency, and rendering is a pure in-process transform.

When this fails, the committed HTML is stale -- run `scripts/build-user-guide.sh`
and commit the result alongside the Markdown change.
"""

from __future__ import annotations

import importlib.util
import unittest
from pathlib import Path

# tests/ -> multi_agent_review/ -> src/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
RENDERER = REPO_ROOT / "scripts" / "render_user_guide.py"
GUIDE_MD = REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.md"
GUIDE_HTML = REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.html"

REBUILD_HINT = (
    "Committed USER-GUIDE.html is out of date with USER-GUIDE.md. "
    "Run scripts/build-user-guide.sh and commit the regenerated HTML."
)


def _load_renderer():
    spec = importlib.util.spec_from_file_location("render_user_guide", RENDERER)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class UserGuideDriftTests(unittest.TestCase):
    def test_sources_exist(self) -> None:
        self.assertTrue(GUIDE_MD.exists(), f"missing {GUIDE_MD}")
        self.assertTrue(GUIDE_HTML.exists(), f"missing {GUIDE_HTML}")
        self.assertTrue(RENDERER.exists(), f"missing {RENDERER}")

    def test_committed_html_matches_fresh_render(self) -> None:
        renderer = _load_renderer()
        fresh = renderer.render(GUIDE_MD.read_text(encoding="utf-8"))
        committed = GUIDE_HTML.read_text(encoding="utf-8")
        self.assertEqual(fresh, committed, REBUILD_HINT)

    def test_render_is_deterministic(self) -> None:
        renderer = _load_renderer()
        md_text = GUIDE_MD.read_text(encoding="utf-8")
        self.assertEqual(renderer.render(md_text), renderer.render(md_text))


if __name__ == "__main__":
    unittest.main()
