"""Artifact read helpers shared across review tooling modules."""

from __future__ import annotations

from pathlib import Path


def read_exit_code(exit_path: Path) -> str:
    if not exit_path.exists():
        return "missing"
    try:
        value = exit_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return "missing"
    return value or "missing"
