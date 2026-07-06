"""Behavioral tests for the example consumer shims.

A consumer copies these into their own repo's bin/. Two repos that each add
their bin/ to PATH put two COPIES of the same shim on PATH. The shim identifies
sibling copies by a marker line and skips PAST them while scanning PATH, so:

- with a real install behind the sibling shims, delegation reaches it (and the
  recursion-guard env var never leaks into the real CLI's environment); and
- with no real install anywhere on PATH, the scan exhausts and lands on the
  install hint (exit 127) instead of hanging or dead-ending on a sibling shim.
"""

from __future__ import annotations

import os
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

# tests/ -> multi_agent_review/ -> src/ -> repo root
REPO_ROOT = Path(__file__).resolve().parents[3]
CONSUMER_SHIMS = {
    "multi-agent-review": REPO_ROOT / "examples" / "consumer-bin-shims" / "multi-agent-review",
    "review-summarize": REPO_ROOT / "examples" / "consumer-bin-shims" / "review-summarize",
}


def _guard_var(name: str) -> str:
    """The per-entrypoint recursion-guard env var the shim uses."""
    return "MAR_SHIM_GUARD_" + name.upper().replace("-", "_")


class ConsumerShimRecursionTests(unittest.TestCase):
    def test_two_shim_chain_terminates_with_install_hint(self) -> None:
        for name, shim in CONSUMER_SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as td:
                # Two separate copies of the same shim, on two PATH dirs -- the
                # cross-repo scenario that previously exec-looped.
                bin_a = Path(td) / "repo-a" / "bin"
                bin_b = Path(td) / "repo-b" / "bin"
                bin_a.mkdir(parents=True)
                bin_b.mkdir(parents=True)
                for d in (bin_a, bin_b):
                    dst = d / name
                    shutil.copy2(shim, dst)
                    dst.chmod(0o755)

                # No MULTI_AGENT_REVIEW_HOME and no real install on PATH.
                env = {"PATH": f"{bin_a}:{bin_b}:/usr/bin:/bin"}
                proc = subprocess.run(
                    [str(bin_a / name)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 127)
                self.assertIn("is not installed", proc.stderr)

    def test_two_shim_chain_reaches_real_install_without_guard_leak(self) -> None:
        # A real (non-shim) install sits behind two consumer shim copies on
        # PATH. The scan must skip both sibling shims and exec the real binary,
        # passing args through, and the recursion-guard env var must NOT leak
        # into the real binary's environment.
        for name, shim in CONSUMER_SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as td:
                bin_a = Path(td) / "repo-a" / "bin"
                bin_b = Path(td) / "repo-b" / "bin"
                real_bin = Path(td) / "real" / "bin"
                for d in (bin_a, bin_b, real_bin):
                    d.mkdir(parents=True)
                for d in (bin_a, bin_b):
                    dst = d / name
                    shutil.copy2(shim, dst)
                    dst.chmod(0o755)

                # A real downstream stub with the SAME entrypoint name but no
                # shim marker line, so the scan treats it as the real CLI. It
                # echoes its args and reports whether any guard var leaked in.
                stub = real_bin / name
                stub.write_text(
                    "#!/usr/bin/env bash\n"
                    'printf "REAL_STUB args=%s\\n" "$*"\n'
                    "if env | grep -q '^MAR_SHIM_GUARD_'; then\n"
                    '  printf "GUARD_LEAKED\\n"\n'
                    "else\n"
                    '  printf "GUARD_CLEAN\\n"\n'
                    "fi\n",
                    encoding="utf-8",
                )
                stub.chmod(0o755)

                env = {"PATH": f"{bin_a}:{bin_b}:{real_bin}:/usr/bin:/bin"}
                proc = subprocess.run(
                    [str(bin_a / name), "hello", "world"],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                self.assertIn("REAL_STUB args=hello world", proc.stdout)
                self.assertIn("GUARD_CLEAN", proc.stdout)
                self.assertNotIn("GUARD_LEAKED", proc.stdout)
                self.assertNotIn(_guard_var(name), proc.stdout)

    def test_unreadable_candidate_is_exec_attempted_not_dead_ended(self) -> None:
        # An executable-but-UNREADABLE candidate cannot be marker-checked, so the
        # shim reaches its last-resort branch and execs it (with the scoped
        # guard). The candidate here is an unreadable script, so the exec cannot
        # complete -- the point is that the shim TERMINATES via the exec branch
        # (non-zero, no install hint, no loop/hang) rather than exhausting the
        # scan to the hint. Skip as root, where -r is always true.
        if hasattr(os, "geteuid") and os.geteuid() == 0:
            self.skipTest("chmod 0o111 does not block reads when running as root")
        for name, shim in CONSUMER_SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as td:
                bin_a = Path(td) / "repo-a" / "bin"
                other = Path(td) / "other" / "bin"
                bin_a.mkdir(parents=True)
                other.mkdir(parents=True)
                dst = bin_a / name
                shutil.copy2(shim, dst)
                dst.chmod(0o755)

                # Executable (x) but not readable (r): listed by `type -aP`, fails
                # the shim's `[ -r ]` marker check, so it lands in the unreadable
                # branch.
                unreadable = other / name
                unreadable.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
                unreadable.chmod(0o111)

                env = {"PATH": f"{bin_a}:{other}:/usr/bin:/bin"}
                proc = subprocess.run(
                    [str(bin_a / name)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                # Reached the exec branch: not the exhausted-scan install hint.
                self.assertNotEqual(proc.returncode, 0)
                self.assertNotIn("is not installed", proc.stderr)

    def test_preset_guard_short_circuits_even_with_real_install(self) -> None:
        # The loop-breaker contract the unreadable branch relies on: a shim
        # invoked with its guard var already set stops with the install hint
        # (exit 127) BEFORE scanning, even when a real CLI is on PATH. This is
        # what prevents an unreadable sibling shim from looping forever.
        for name, shim in CONSUMER_SHIMS.items():
            with self.subTest(shim=name), tempfile.TemporaryDirectory() as td:
                bin_a = Path(td) / "repo-a" / "bin"
                real_bin = Path(td) / "real" / "bin"
                bin_a.mkdir(parents=True)
                real_bin.mkdir(parents=True)
                dst = bin_a / name
                shutil.copy2(shim, dst)
                dst.chmod(0o755)

                stub = real_bin / name
                stub.write_text(
                    "#!/usr/bin/env bash\nprintf 'REAL_STUB_RAN\\n'\n", encoding="utf-8"
                )
                stub.chmod(0o755)

                env = {
                    "PATH": f"{bin_a}:{real_bin}:/usr/bin:/bin",
                    _guard_var(name): "1",
                }
                proc = subprocess.run(
                    [str(bin_a / name)],
                    env=env,
                    capture_output=True,
                    text=True,
                    timeout=15,
                )
                self.assertEqual(proc.returncode, 127)
                self.assertIn("is not installed", proc.stderr)
                # Short-circuited: the real CLI was never reached.
                self.assertNotIn("REAL_STUB_RAN", proc.stdout)


if __name__ == "__main__":
    unittest.main()
