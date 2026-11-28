from __future__ import annotations

import json
import subprocess
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest import mock

from multi_agent_review.config import CONFIG_RELATIVE_PATH, CONFIG_VERSION
from multi_agent_review.lane_models import (
    CLAUDE_LATEST_ALIAS,
    LANE_EFFORT,
    LaneModel,
    LaneModelError,
    claude_cli_args,
    codex_cli_args,
    describe_lane_model,
    format_models_section,
    read_lane_model,
    select_lane_model,
    selection_log_line,
)


def _catalog_entry(slug: str, priority: int, *, visibility: str = "list", efforts: tuple[str, ...] = ("high", "xhigh")) -> dict:
    return {
        "slug": slug,
        "priority": priority,
        "visibility": visibility,
        "supported_reasoning_levels": [{"effort": effort} for effort in efforts],
    }


CATALOG = [
    _catalog_entry("older-model", 4),
    _catalog_entry("hidden-model", 0, visibility="hide"),
    _catalog_entry("top-model", 1),
    _catalog_entry("frontier-model", 2),
]


class _SelectionTestCase(unittest.TestCase):
    """Runs selection against a temporary repo and a fixed Codex environment."""

    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.repo = Path(tempdir.name)

    def _write_models_config(self, models: object) -> None:
        config_path = self.repo / CONFIG_RELATIVE_PATH
        config_path.parent.mkdir(parents=True, exist_ok=True)
        config_path.write_text(
            json.dumps({"config_version": CONFIG_VERSION, "models": models}),
            encoding="utf-8",
        )

    def _select(
        self,
        provider: str,
        *,
        catalog: list[dict] | None = CATALOG,
        configured: str | None = None,
    ) -> LaneModel:
        with (
            mock.patch("multi_agent_review.lane_models._codex_catalog", return_value=catalog),
            mock.patch("multi_agent_review.lane_models._configured_codex_model", return_value=configured),
        ):
            return select_lane_model(provider, worktree=self.repo)


class AutomaticSelectionTests(_SelectionTestCase):
    def test_claude_uses_the_latest_alias_at_lane_effort(self) -> None:
        self.assertEqual(
            self._select("claude"),
            LaneModel(model=CLAUDE_LATEST_ALIAS, effort=LANE_EFFORT, source="latest"),
        )

    def test_claude_selection_never_consults_the_codex_catalog(self) -> None:
        with mock.patch("multi_agent_review.lane_models._codex_catalog") as catalog:
            select_lane_model("claude", worktree=self.repo)
        catalog.assert_not_called()

    def test_codex_takes_the_top_ranked_listed_model(self) -> None:
        self.assertEqual(
            self._select("codex"),
            LaneModel(model="top-model", effort=LANE_EFFORT, source="latest"),
        )

    def test_codex_moves_off_an_older_configured_model_the_catalog_lists(self) -> None:
        self.assertEqual(self._select("codex", configured="frontier-model").model, "top-model")

    def test_codex_skips_models_without_the_lane_effort(self) -> None:
        catalog = [_catalog_entry("no-xhigh", 0, efforts=("high",)), _catalog_entry("has-xhigh", 3)]
        self.assertEqual(self._select("codex", catalog=catalog).model, "has-xhigh")

    def test_catalog_behind_the_configured_model_cannot_downgrade_it(self) -> None:
        choice = self._select("codex", configured="newer-than-catalog")
        self.assertIsNone(choice.model)
        self.assertEqual(choice.source, "cli-config")
        self.assertEqual(choice.effort, LANE_EFFORT)
        self.assertIn("newer-than-catalog", choice.note or "")

    def test_unavailable_catalog_leaves_the_model_to_the_cli(self) -> None:
        choice = self._select("codex", catalog=None)
        self.assertIsNone(choice.model)
        self.assertEqual(choice.source, "cli-config")
        self.assertIn("unavailable", choice.note or "")

    def test_catalog_with_no_usable_model_leaves_the_model_to_the_cli(self) -> None:
        choice = self._select("codex", catalog=[_catalog_entry("hidden-model", 0, visibility="hide")])
        self.assertIsNone(choice.model)
        self.assertIn("no suitable model", choice.note or "")

    def test_unsafe_catalog_slug_is_never_chosen(self) -> None:
        catalog = [_catalog_entry("--dangerous", 0), _catalog_entry("safe-model", 1)]
        self.assertEqual(self._select("codex", catalog=catalog).model, "safe-model")


class CodexCatalogReadTests(_SelectionTestCase):
    def _select_with_run(self, **run_mock: Any) -> LaneModel:
        with (
            mock.patch("multi_agent_review.lane_models.subprocess.run", **run_mock),
            mock.patch("multi_agent_review.lane_models._configured_codex_model", return_value=None),
        ):
            return select_lane_model("codex", worktree=self.repo)

    def test_reads_the_cli_catalog_payload(self) -> None:
        completed = subprocess.CompletedProcess([], 0, stdout=json.dumps({"models": CATALOG}))
        self.assertEqual(self._select_with_run(return_value=completed).model, "top-model")

    def test_catalog_failures_fall_back_to_cli_config(self) -> None:
        failures: dict[str, dict[str, Any]] = {
            "missing binary": {"side_effect": FileNotFoundError("codex")},
            "timeout": {"side_effect": subprocess.TimeoutExpired("codex", 30)},
            "nonzero exit": {"return_value": subprocess.CompletedProcess([], 1, stdout="")},
            "not json": {"return_value": subprocess.CompletedProcess([], 0, stdout="WARNING: nope")},
            "wrong shape": {"return_value": subprocess.CompletedProcess([], 0, stdout='{"models": 3}')},
        }
        for name, run_mock in failures.items():
            with self.subTest(name):
                choice = self._select_with_run(**run_mock)
                self.assertIsNone(choice.model)
                self.assertEqual(choice.source, "cli-config")


class ConfiguredCodexModelTests(_SelectionTestCase):
    def _select_with_codex_home(self, config_toml: str | None) -> LaneModel:
        codex_home = self.repo / "codex-home"
        codex_home.mkdir()
        if config_toml is not None:
            (codex_home / "config.toml").write_text(config_toml, encoding="utf-8")
        with (
            mock.patch("multi_agent_review.lane_models._codex_catalog", return_value=CATALOG),
            mock.patch.dict("os.environ", {"CODEX_HOME": str(codex_home)}),
        ):
            return select_lane_model("codex", worktree=self.repo)

    def test_reads_the_model_from_codex_home(self) -> None:
        self.assertIsNone(self._select_with_codex_home('model = "newer-than-catalog"\n').model)

    def test_missing_or_broken_config_does_not_block_the_catalog_choice(self) -> None:
        for name, config_toml in {"missing": None, "broken": "model = ["}.items():
            with self.subTest(name):
                self.assertEqual(self._select_with_codex_home(config_toml).model, "top-model")
                (self.repo / "codex-home" / "config.toml").unlink(missing_ok=True)
                (self.repo / "codex-home").rmdir()


class RepoOverrideTests(_SelectionTestCase):
    def test_pinned_model_and_effort_win_over_the_automatic_choice(self) -> None:
        self._write_models_config({"codex": {"model": "pinned-model", "effort": "high"}})
        self.assertEqual(
            self._select("codex"),
            LaneModel(model="pinned-model", effort="high", source="override"),
        )

    def test_pin_skips_the_catalog_lookup(self) -> None:
        self._write_models_config({"codex": {"model": "pinned-model"}})
        with mock.patch("multi_agent_review.lane_models._codex_catalog") as catalog:
            select_lane_model("codex", worktree=self.repo)
        catalog.assert_not_called()

    def test_null_hands_both_settings_back_to_the_cli(self) -> None:
        self._write_models_config({"claude": {"model": None, "effort": None}})
        self.assertEqual(
            self._select("claude"),
            LaneModel(model=None, effort=None, source="cli-config"),
        )

    def test_effort_only_override_keeps_the_automatic_model(self) -> None:
        self._write_models_config({"claude": {"effort": "high"}})
        self.assertEqual(
            self._select("claude"),
            LaneModel(model=CLAUDE_LATEST_ALIAS, effort="high", source="latest"),
        )

    def test_effort_override_decides_which_codex_models_qualify(self) -> None:
        self._write_models_config({"codex": {"effort": "high"}})
        catalog = [_catalog_entry("high-only", 0, efforts=("high",)), _catalog_entry("next", 1)]
        self.assertEqual(self._select("codex", catalog=catalog).model, "high-only")

    def test_override_for_one_provider_leaves_the_other_automatic(self) -> None:
        self._write_models_config({"codex": {"model": "pinned-model"}})
        self.assertEqual(self._select("claude").source, "latest")

    def test_model_ids_with_context_suffixes_are_accepted(self) -> None:
        self._write_models_config({"claude": {"model": "some-model[1m]"}})
        self.assertEqual(self._select("claude").model, "some-model[1m]")

    def test_underscore_keys_are_documentation(self) -> None:
        self._write_models_config({"_comment": "why", "claude": {"effort": "high"}})
        self.assertEqual(self._select("claude").effort, "high")

    def test_mistakes_are_rejected_rather_than_ignored(self) -> None:
        mistakes = {
            "not an object": "opus",
            "unknown provider": {"cluade": {"model": "x"}},
            "provider not an object": {"claude": "opus"},
            "unknown field": {"claude": {"modle": "x"}},
            "non-string value": {"claude": {"model": 5}},
            "flag-like value": {"claude": {"model": "--dangerous"}},
            "toml-breaking effort": {"codex": {"effort": 'x"; y = "z'}},
        }
        for name, models in mistakes.items():
            with self.subTest(name):
                self._write_models_config(models)
                with self.assertRaises(LaneModelError):
                    self._select("claude" if name != "toml-breaking effort" else "codex")

    def test_unloadable_config_is_reported_as_a_model_error(self) -> None:
        config_path = self.repo / CONFIG_RELATIVE_PATH
        config_path.parent.mkdir(parents=True)
        config_path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(LaneModelError):
            self._select("claude")


class CliArgsTests(unittest.TestCase):
    def test_claude_args(self) -> None:
        self.assertEqual(
            claude_cli_args(LaneModel("opus", "xhigh", "latest")),
            ["--model", "opus", "--effort", "xhigh"],
        )

    def test_codex_args(self) -> None:
        self.assertEqual(
            codex_cli_args(LaneModel("some-model", "xhigh", "latest")),
            ["--model", "some-model", "-c", 'model_reasoning_effort="xhigh"'],
        )

    def test_unset_settings_pass_no_flags(self) -> None:
        inherited = LaneModel(None, None, "cli-config")
        self.assertEqual(claude_cli_args(inherited), [])
        self.assertEqual(codex_cli_args(inherited), [])


class ReadLaneModelTests(unittest.TestCase):
    CODEX_HEADER = (
        "Reading additional input from stdin...\n"
        "OpenAI Codex v0.0.0\n"
        "--------\n"
        "workdir: /tmp/review\n"
        "model: reported-model\n"
        "provider: openai\n"
        "sandbox: read-only\n"
        "reasoning effort: reported-effort\n"
        "--------\n"
        "user\n"
    )

    def setUp(self) -> None:
        tempdir = tempfile.TemporaryDirectory()
        self.addCleanup(tempdir.cleanup)
        self.root = Path(tempdir.name)
        self.log = self.root / "lane.log"
        self.stream = self.root / "lane.stream.jsonl"

    def _write_log(self, selected: LaneModel, body: str = "") -> None:
        self.log.write_text(selection_log_line(selected) + body, encoding="utf-8")

    def test_missing_log_means_the_lane_did_not_run(self) -> None:
        self.assertIsNone(read_lane_model(self.log))

    def test_log_without_a_selection_means_the_lane_did_not_run(self) -> None:
        self.log.write_text("[merge] skipped - single-lane result (claude only)\n", encoding="utf-8")
        self.assertIsNone(read_lane_model(self.log))

    def test_corrupt_selection_line_is_ignored(self) -> None:
        self.log.write_text("[launch_lane] model_selection {not json\n", encoding="utf-8")
        self.assertIsNone(read_lane_model(self.log))

    def test_codex_header_overrides_the_request(self) -> None:
        self._write_log(LaneModel("requested", "xhigh", "latest"), self.CODEX_HEADER)
        self.assertEqual(
            read_lane_model(self.log),
            LaneModel("reported-model", "reported-effort", "latest"),
        )

    def test_codex_header_reveals_an_inherited_model(self) -> None:
        self._write_log(LaneModel(None, "xhigh", "cli-config", "why"), self.CODEX_HEADER)
        self.assertEqual(
            read_lane_model(self.log),
            LaneModel("reported-model", "reported-effort", "cli-config", "why"),
        )

    def test_prompt_text_is_not_mistaken_for_the_header(self) -> None:
        self._write_log(
            LaneModel("requested", "xhigh", "latest"),
            "user\nmodel: from-the-prompt\nreasoning effort: from-the-prompt\n",
        )
        self.assertEqual(read_lane_model(self.log), LaneModel("requested", "xhigh", "latest"))

    def test_claude_init_event_resolves_the_alias(self) -> None:
        self._write_log(LaneModel("opus", "xhigh", "latest"))
        self.stream.write_text(
            '{"type":"system","subtype":"hook_started"}\n'
            'not json at all\n'
            '{"type":"system","subtype":"init","model":"resolved-opus[1m]"}\n',
            encoding="utf-8",
        )
        self.assertEqual(
            read_lane_model(self.log, self.stream),
            LaneModel("resolved-opus[1m]", "xhigh", "latest"),
        )

    def test_claude_stream_without_init_keeps_the_request(self) -> None:
        self._write_log(LaneModel("opus", "xhigh", "latest"))
        self.stream.write_text('{"type":"result"}\n', encoding="utf-8")
        self.assertEqual(read_lane_model(self.log, self.stream), LaneModel("opus", "xhigh", "latest"))

    def test_absent_stream_falls_through_to_the_codex_header(self) -> None:
        self._write_log(LaneModel("requested", "xhigh", "latest"), self.CODEX_HEADER)
        self.assertEqual(
            read_lane_model(self.log, self.stream),
            LaneModel("reported-model", "reported-effort", "latest"),
        )


class DescribeTests(unittest.TestCase):
    def test_describes_a_latest_model(self) -> None:
        self.assertEqual(
            describe_lane_model(LaneModel("some-model", "xhigh", "latest")),
            "some-model, effort xhigh (latest)",
        )

    def test_describes_a_fallback_with_its_reason(self) -> None:
        self.assertEqual(
            describe_lane_model(LaneModel(None, None, "cli-config", "the catalog is unavailable")),
            "CLI-configured model, CLI-configured effort (CLI config): the catalog is unavailable",
        )

    def test_section_lists_each_lane(self) -> None:
        section = format_models_section(
            {
                "claude": LaneModel("a-model", "xhigh", "latest"),
                "codex": LaneModel("b-model", "high", "override"),
            }
        )
        self.assertEqual(
            section,
            "## Review Models\n\n"
            "- claude: a-model, effort xhigh (latest)\n"
            "- codex: b-model, effort high (repo override)\n",
        )
