"""Shell-level smoke test for scripts/build-user-guide.sh.

The script resolves its own directory to locate render_user_guide.py. It must do
so portably: `readlink -f` is GNU-only and aborts on macOS, so a regression
there would break the documented guide-rendering workflow before it regenerates
the committed HTML. We run the real script with a fake `uv` on PATH so the path
resolution is exercised for real without paying for a render.
"""

from __future__ import annotations

import subprocess
import tempfile
import unittest
from pathlib import Path

# tests/ -> multi_agent_review/ -> src/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
BUILD_SCRIPT = REPO_ROOT / "scripts" / "build-user-guide.sh"

_FAKE_UV = """#!/usr/bin/env bash
echo "ARGS=$*"
exit 0
"""


class BuildUserGuideScriptTests(unittest.TestCase):
    def _run(self, *, invoke: list[str]) -> str:
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            fake_uv = fake_bin / "uv"
            fake_uv.write_text(_FAKE_UV, encoding="utf-8")
            fake_uv.chmod(0o755)
            env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
            proc = subprocess.run(
                invoke,
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            return proc.stdout

    def test_resolves_render_script_via_absolute_invocation(self) -> None:
        out = self._run(invoke=["bash", str(BUILD_SCRIPT)])
        expected_render = REPO_ROOT / "scripts" / "render_user_guide.py"
        self.assertIn(str(expected_render), out)
        self.assertIn(f"--project {REPO_ROOT}", out)

    def test_resolves_render_script_via_relative_invocation(self) -> None:
        # Invoke with a relative $0 from the repo root; the fallback must still
        # resolve SCRIPT_DIR to <repo>/scripts.
        with tempfile.TemporaryDirectory() as td:
            fake_bin = Path(td) / "bin"
            fake_bin.mkdir()
            fake_uv = fake_bin / "uv"
            fake_uv.write_text(_FAKE_UV, encoding="utf-8")
            fake_uv.chmod(0o755)
            env = {"PATH": f"{fake_bin}:/usr/bin:/bin"}
            proc = subprocess.run(
                ["bash", "scripts/build-user-guide.sh"],
                cwd=str(REPO_ROOT),
                env=env,
                capture_output=True,
                text=True,
                check=True,
            )
            expected_render = REPO_ROOT / "scripts" / "render_user_guide.py"
            self.assertIn(str(expected_render), proc.stdout)


if __name__ == "__main__":
    unittest.main()
