from __future__ import annotations

import io
import json
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path

from multi_agent_review.config import (
    CONFIG_VERSION,
    LoadedReviewConfig,
    ReviewConfigError,
    find_review_config,
    load_review_config,
)


class FindReviewConfigTests(unittest.TestCase):
    def _new(self, origin: Path, data: dict) -> Path:
        d = origin / ".multi-agent-review"
        d.mkdir(parents=True, exist_ok=True)
        path = d / "config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def _legacy(self, origin: Path, data: dict) -> Path:
        d = origin / "config"
        d.mkdir(parents=True, exist_ok=True)
        path = d / "review-config.json"
        path.write_text(json.dumps(data), encoding="utf-8")
        return path

    def test_absent_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(find_review_config(Path(td)))

    def test_new_location_found(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            path = self._new(origin, {"config_version": CONFIG_VERSION})
            self.assertEqual(find_review_config(origin), (path, False))

    def test_legacy_location_found(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            path = self._legacy(origin, {})
            self.assertEqual(find_review_config(origin), (path, True))

    def test_new_wins_over_legacy(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            new_path = self._new(origin, {"config_version": CONFIG_VERSION})
            self._legacy(origin, {})
            self.assertEqual(find_review_config(origin), (new_path, False))


class LoadReviewConfigTests(unittest.TestCase):
    def _new(self, origin: Path, data: dict) -> None:
        d = origin / ".multi-agent-review"
        d.mkdir(parents=True, exist_ok=True)
        (d / "config.json").write_text(json.dumps(data), encoding="utf-8")

    def _legacy(self, origin: Path, data: dict) -> None:
        d = origin / "config"
        d.mkdir(parents=True, exist_ok=True)
        (d / "review-config.json").write_text(json.dumps(data), encoding="utf-8")

    def test_absent_returns_none(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(load_review_config(Path(td)))

    def test_loads_new_without_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": CONFIG_VERSION, "default_lens": "security"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                loaded = load_review_config(origin)
            self.assertIsInstance(loaded, LoadedReviewConfig)
            assert loaded is not None
            self.assertFalse(loaded.is_legacy)
            self.assertEqual(loaded.data["default_lens"], "security")
            self.assertNotIn("DEPRECATION", stderr.getvalue())

    def test_loads_legacy_with_warning(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._legacy(origin, {"worktree_root": ".wt"})
            stderr = io.StringIO()
            with redirect_stderr(stderr):
                loaded = load_review_config(origin)
            assert loaded is not None
            self.assertTrue(loaded.is_legacy)
            self.assertIn("DEPRECATION", stderr.getvalue())

    def test_legacy_warning_suppressible(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._legacy(origin, {})
            calls: list[Path] = []
            loaded = load_review_config(origin, on_legacy=calls.append)
            assert loaded is not None
            self.assertEqual(len(calls), 1)

    def test_invalid_json_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            d = origin / ".multi-agent-review"
            d.mkdir(parents=True)
            (d / "config.json").write_text("{not json", encoding="utf-8")
            with self.assertRaises(ReviewConfigError):
                load_review_config(origin)

    def test_non_object_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, [1, 2, 3])  # type: ignore[arg-type]
            with self.assertRaises(ReviewConfigError):
                load_review_config(origin)

    def test_current_version_accepted(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": CONFIG_VERSION})
            loaded = load_review_config(origin)
            assert loaded is not None
            self.assertEqual(loaded.data["config_version"], CONFIG_VERSION)

    def test_underscore_keys_filtered_from_data(self) -> None:
        """Keys beginning with '_' are inline docs (init writes `_comment`);
        the docs promise the loader ignores them, so they must not reach
        callers via LoadedReviewConfig.data."""
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(
                origin,
                {
                    "_comment": ["inline documentation, must be ignored"],
                    "config_version": CONFIG_VERSION,
                    "default_lens": "security",
                },
            )
            loaded = load_review_config(origin)
            assert loaded is not None
            self.assertNotIn("_comment", loaded.data)
            # Real keys (including config_version) survive the filter.
            self.assertEqual(loaded.data["default_lens"], "security")
            self.assertEqual(loaded.data["config_version"], CONFIG_VERSION)

    def test_missing_version_raises_with_migration_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"cli_path": "./bin/multi-agent-review"})
            with self.assertRaises(ReviewConfigError) as cm:
                load_review_config(origin)
            self.assertIn("config_version", str(cm.exception))
            self.assertIn("init", str(cm.exception))

    def test_old_version_raises_with_migration_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": CONFIG_VERSION - 1})
            with self.assertRaises(ReviewConfigError) as cm:
                load_review_config(origin)
            self.assertIn("older", str(cm.exception))

    def test_future_version_raises_with_update_guidance(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": CONFIG_VERSION + 1})
            with self.assertRaises(ReviewConfigError) as cm:
                load_review_config(origin)
            self.assertIn("update", str(cm.exception).lower())

    def test_non_integer_version_raises(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": "2"})
            with self.assertRaises(ReviewConfigError):
                load_review_config(origin)

    def test_boolean_version_raises(self) -> None:
        # bool is an int subclass; `true` must not be read as version 1.
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._new(origin, {"config_version": True})
            with self.assertRaises(ReviewConfigError):
                load_review_config(origin)

    def test_legacy_versionless_config_accepted(self) -> None:
        # The legacy location is versionless by definition and stays exempt
        # from the config_version check.
        with tempfile.TemporaryDirectory() as td:
            origin = Path(td)
            self._legacy(origin, {"worktree_root": ".wt"})
            loaded = load_review_config(origin, on_legacy=lambda _p: None)
            assert loaded is not None
            self.assertTrue(loaded.is_legacy)
            self.assertNotIn("config_version", loaded.data)


if __name__ == "__main__":
    unittest.main()
