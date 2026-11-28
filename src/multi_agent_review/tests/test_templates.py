from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from string import Template

from multi_agent_review.templates import (
    _OPTIONAL_BASE_VARIABLES,
    _SHARED_BASE_VARIABLES,
    _merge_catalog_payloads,
    _parse_criteria_chunk,
    CRITERIA_RELATIVE_DIR,
    CriteriaChunk,
    LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH,
    WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH,
    LensSpec,
    assemble_criteria,
    discover_criteria_chunks,
    TemplateCatalog,
    TemplateConfigError,
    load_layered_template_catalog,
    load_layered_template_catalog_info,
    load_template_catalog,
    merge_template_variables,
    packaged_template_config_path,
    render_template,
    render_profile_prompts,
    render_template_with_defaults,
    resolve_default_template_config_path,
    resolve_overlay_template_config_path,
    resolve_optional_template_name,
    resolve_template_names,
)


VALID_CATALOG = """
preflight_prompt: |
  ok
templates:
  review.default: |
    review $provider_name $wave
  merge.default: |
    merge $lane_a_report_path
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()


class TemplateCatalogTests(unittest.TestCase):
    def test_load_catalog_and_resolve_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(VALID_CATALOG + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        review_name, merge_name = resolve_template_names(
            catalog,
            profile_name="default",
            review_template_name=None,
            merge_template_name=None,
        )
        self.assertEqual(review_name, "review.default")
        self.assertEqual(merge_name, "merge.default")

    def test_load_catalog_rejects_missing_profile_reference(self) -> None:
        bad_catalog = """
preflight_prompt: ok
templates:
  review.default: x
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(bad_catalog + "\n", encoding="utf-8")
            with self.assertRaises(TemplateConfigError):
                load_template_catalog(path)

    def test_render_template_defaults_missing_variables_to_empty(self) -> None:
        result = render_template("hello $name", {})
        self.assertEqual(result, "hello ")

    def test_render_template_partial_variables_filled(self) -> None:
        result = render_template("$greeting $name!", {"greeting": "Hi"})
        self.assertEqual(result, "Hi !")

    def test_render_template_rejects_malformed_syntax(self) -> None:
        with self.assertRaises(TemplateConfigError):
            render_template("hello ${name", {"name": "x"})

    def test_merge_template_variables_rejects_reserved_key_override(self) -> None:
        with self.assertRaises(TemplateConfigError):
            merge_template_variables({"wave": "w1"}, {"wave": "w2"})

    def test_merge_template_variables_rejects_whitespace_bypass_reserved_override(self) -> None:
        with self.assertRaises(TemplateConfigError):
            merge_template_variables({"wave": "w1"}, {" wave": "w2"})

    def test_load_catalog_rejects_duplicate_normalized_keys(self) -> None:
        bad_catalog = """
preflight_prompt: ok
templates:
  review.default: x
  " review.default ": y
  merge.default: m
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(bad_catalog + "\n", encoding="utf-8")
            with self.assertRaises(TemplateConfigError):
                load_template_catalog(path)

    def test_merge_template_variables_allows_optional_var_override(self) -> None:
        """Optional base variables (context_seed, etc.) are overridable via extras."""
        base = {"context_seed": "", "wave": "w1"}
        result = merge_template_variables(base, {"context_seed": "seed-value"})
        self.assertEqual(result["context_seed"], "seed-value")
        self.assertEqual(result["wave"], "w1")

    def test_merge_template_variables_still_rejects_reserved_override(self) -> None:
        """Reserved variables (wave, worktree, etc.) still raise on override."""
        base = {"context_seed": "", "wave": "w1"}
        with self.assertRaises(TemplateConfigError):
            merge_template_variables(base, {"wave": "w2"})

    def test_merge_template_variables_reserved_arg_wins_over_optional_membership(self) -> None:
        """A name passed in *reserved* is locked even if it is an optional base variable."""
        base = {"output_report_path": "/canonical.md", "wave": "w1"}
        with self.assertRaises(TemplateConfigError) as ctx:
            merge_template_variables(
                base, {"output_report_path": "/smuggled.md"}, reserved=["output_report_path"]
            )
        self.assertIn("output_report_path", str(ctx.exception))

    def test_merge_template_variables_optional_still_overridable_when_not_reserved(self) -> None:
        """The same optional name stays overridable when the render does not reserve it."""
        base = {"output_report_path": "", "wave": "w1"}
        result = merge_template_variables(base, {"output_report_path": "/out.md"})
        self.assertEqual(result["output_report_path"], "/out.md")

    def test_render_profile_prompts_supports_extra_template_variables(self) -> None:
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": "review $provider_name $wave $custom_note",
                "merge.default": "merge $integrated_report_path $custom_note",
            },
            "profiles": {
                "default": {"review": "review.default", "merge": "merge.default"},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(json.dumps(custom_catalog), encoding="utf-8")
            catalog = load_template_catalog(path)

        codex_prompt, claude_prompt, merge_prompt, review_name, merge_name = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/worktree"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            template_variables={"custom_note": "NOTE"},
        )
        self.assertEqual(review_name, "review.default")
        self.assertEqual(merge_name, "merge.default")
        self.assertIn("Codex wave-1 NOTE", codex_prompt)
        self.assertIn("Claude wave-1 NOTE", claude_prompt)
        self.assertIn("/tmp/integrated.md NOTE", merge_prompt)

    def _backlog_catalog(self, td: str) -> "TemplateCatalog":  # noqa: F821
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": "review $provider_name backlog=$known_backlog_md",
                "merge.default": "merge $integrated_report_path backlog=$known_backlog_md",
            },
            "profiles": {
                "default": {"review": "review.default", "merge": "merge.default"},
            },
        }
        path = Path(td) / "templates.yaml"
        path.write_text(json.dumps(custom_catalog), encoding="utf-8")
        return load_template_catalog(path)

    def _render_backlog_prompts(
        self,
        catalog: "TemplateCatalog",  # noqa: F821
        known_backlog_md: str | None = None,
        template_variables: dict[str, str] | None = None,
    ) -> tuple[str, str, str]:
        codex_prompt, claude_prompt, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/worktree"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            known_backlog_md=known_backlog_md,
            template_variables=template_variables,
        )
        return codex_prompt, claude_prompt, merge_prompt

    def test_render_profile_prompts_injects_known_backlog_into_all_prompts(self) -> None:
        """A workflow-computed digest reaches both review lanes and the merge."""
        with tempfile.TemporaryDirectory() as td:
            catalog = self._backlog_catalog(td)
        codex_prompt, claude_prompt, merge_prompt = self._render_backlog_prompts(
            catalog, known_backlog_md="- tracked-slug [P2] -- known defect"
        )
        for prompt in (codex_prompt, claude_prompt, merge_prompt):
            self.assertIn("backlog=- tracked-slug [P2] -- known defect", prompt)

    def test_render_profile_prompts_reserves_cli_computed_known_backlog(self) -> None:
        """When the workflow computed the digest, template variables cannot replace it."""
        with tempfile.TemporaryDirectory() as td:
            catalog = self._backlog_catalog(td)
        with self.assertRaises(TemplateConfigError) as ctx:
            self._render_backlog_prompts(
                catalog,
                known_backlog_md="- tracked-slug [P2] -- known defect",
                template_variables={"known_backlog_md": "smuggled"},
            )
        self.assertIn("known_backlog_md", str(ctx.exception))

    def test_render_profile_prompts_known_backlog_overridable_when_not_reserved(self) -> None:
        """Without --backlog-path the name is an ordinary optional variable.

        This is the custom-backend escape hatch: the skill composes a digest
        from Jira/Notion/etc. and injects it via template variables.
        """
        with tempfile.TemporaryDirectory() as td:
            catalog = self._backlog_catalog(td)
        codex_prompt, claude_prompt, merge_prompt = self._render_backlog_prompts(
            catalog, template_variables={"known_backlog_md": "CUSTOM-DIGEST"}
        )
        for prompt in (codex_prompt, claude_prompt, merge_prompt):
            self.assertIn("backlog=CUSTOM-DIGEST", prompt)

    def test_render_profile_prompts_known_backlog_defaults_to_empty(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            catalog = self._backlog_catalog(td)
        codex_prompt, claude_prompt, merge_prompt = self._render_backlog_prompts(catalog)
        for prompt in (codex_prompt, claude_prompt, merge_prompt):
            self.assertIn("backlog=\n", prompt + "\n")

    def test_packaged_review_default_renders_known_backlog_block(self) -> None:
        """The packaged review.default template renders the injected digest."""
        config_path = packaged_template_config_path()
        catalog = load_template_catalog(config_path)
        codex_prompt, claude_prompt, _ = self._render_backlog_prompts(
            catalog, known_backlog_md="- tracked-slug [P2] -- known defect"
        )
        for prompt in (codex_prompt, claude_prompt):
            self.assertIn("- tracked-slug [P2] -- known defect", prompt)
            self.assertIn("Known backlog match: <slug>", prompt)


CATALOG_WITH_OPTIONAL_FIELDS = """
preflight_prompt: |
  ok
templates:
  review.default: |
    review $provider_name $wave
  merge.default: |
    merge $lane_a_report_path
  fix.default: |
    fix $worktree $wave $fix_scope
  integrate.default: |
    integrate $worktree $integration_worktree
  wave-seed.default: |
    seed $worktree $previous_findings_summary
profiles:
  default:
    review: review.default
    merge: merge.default
    fix: fix.default
    integrate: integrate.default
    wave_seed: wave-seed.default
""".strip()


CATALOG_WITHOUT_OPTIONAL_FIELDS = """
preflight_prompt: |
  ok
templates:
  review.default: |
    review $provider_name $wave
  merge.default: |
    merge $lane_a_report_path
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()


class TemplateProfileOptionalFieldsTests(unittest.TestCase):
    def test_profile_with_optional_fields(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITH_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        profile = catalog.profiles["default"]
        self.assertEqual(profile.fix, "fix.default")
        self.assertEqual(profile.integrate, "integrate.default")
        self.assertEqual(profile.wave_seed, "wave-seed.default")

    def test_profile_without_optional_fields_backward_compat(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITHOUT_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        profile = catalog.profiles["default"]
        self.assertEqual(profile.review, "review.default")
        self.assertEqual(profile.merge, "merge.default")
        self.assertIsNone(profile.fix)
        self.assertIsNone(profile.integrate)
        self.assertIsNone(profile.wave_seed)

    def test_validation_rejects_missing_optional_template_reference(self) -> None:
        bad_catalog = """
preflight_prompt: ok
templates:
  review.default: x
  merge.default: m
profiles:
  default:
    review: review.default
    merge: merge.default
    fix: fix.nonexistent
""".strip()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(bad_catalog + "\n", encoding="utf-8")
            with self.assertRaises(TemplateConfigError) as ctx:
                load_template_catalog(path)
            self.assertIn("fix.nonexistent", str(ctx.exception))

    def test_validation_rejects_empty_optional_field(self) -> None:
        bad_catalog = """
preflight_prompt: ok
templates:
  review.default: x
  merge.default: m
profiles:
  default:
    review: review.default
    merge: merge.default
    fix: "  "
""".strip()
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(bad_catalog + "\n", encoding="utf-8")
            with self.assertRaises(TemplateConfigError) as ctx:
                load_template_catalog(path)
            self.assertIn("non-empty string", str(ctx.exception))


class ResolveOptionalTemplateNameTests(unittest.TestCase):
    def test_resolve_from_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITH_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        result = resolve_optional_template_name(catalog, profile_name="default", field="fix")
        self.assertEqual(result, "fix.default")

    def test_resolve_with_override(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITH_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        result = resolve_optional_template_name(
            catalog, profile_name="default", field="fix", override="integrate.default"
        )
        self.assertEqual(result, "integrate.default")

    def test_resolve_returns_none_when_absent(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITHOUT_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        result = resolve_optional_template_name(catalog, profile_name="default", field="fix")
        self.assertIsNone(result)

    def test_resolve_rejects_unknown_profile(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITHOUT_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        with self.assertRaises(TemplateConfigError) as ctx:
            resolve_optional_template_name(catalog, profile_name="nonexistent", field="fix")
        self.assertIn("nonexistent", str(ctx.exception))

    def test_resolve_rejects_unknown_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITHOUT_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        with self.assertRaises(TemplateConfigError) as ctx:
            resolve_optional_template_name(
                catalog, profile_name="default", field="fix", override="nonexistent"
            )
        self.assertIn("nonexistent", str(ctx.exception))

    def test_resolve_integrate_and_wave_seed(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITH_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            catalog = load_template_catalog(path)

        integrate = resolve_optional_template_name(catalog, profile_name="default", field="integrate")
        wave_seed = resolve_optional_template_name(catalog, profile_name="default", field="wave_seed")
        self.assertEqual(integrate, "integrate.default")
        self.assertEqual(wave_seed, "wave-seed.default")


class MergeFixInstructionsRenderingTests(unittest.TestCase):
    """Verify that merge templates render fix_instructions when populated."""

    MERGE_FIX_CATALOG = """
preflight_prompt: |
  ok
templates:
  review.default: |
    review $provider_name $wave
  merge.default: |
    merge $lane_a_report_path $lane_b_report_path
    $fix_instructions
    $additional_instructions
    Write your report to $output_report_path
    Fix scope: $fix_scope
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()

    def _load(self) -> "TemplateCatalog":  # noqa: F821
        import tempfile as _tf

        with _tf.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(self.MERGE_FIX_CATALOG + "\n", encoding="utf-8")
            return load_template_catalog(path)

    def test_merge_default_renders_fix_instructions_when_populated(self) -> None:
        catalog = self._load()
        fix_text = (
            "After producing the integrated findings report, apply fixes "
            "for findings you have high confidence in."
        )
        _, _, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            template_variables={"fix_instructions": fix_text},
        )
        self.assertIn(fix_text, merge_prompt)

    def test_merge_default_renders_empty_when_fix_instructions_absent(self) -> None:
        catalog = self._load()
        _, _, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
        )
        # fix_instructions defaults to empty, so the template renders without error
        self.assertIn("/tmp/codex.md", merge_prompt)
        self.assertNotIn("apply fixes", merge_prompt)

    def test_merge_default_renders_output_report_path(self) -> None:
        catalog = self._load()
        _, _, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
        )
        # output_report_path is workflow-owned in the merge render: it renders the
        # canonical integrated report path, not a caller-supplied value.
        self.assertIn("/tmp/integrated.md", merge_prompt)

    def test_merge_render_reserves_output_report_path(self) -> None:
        """A kickoff caller cannot redirect the merge output path via template_variables.

        output_report_path is an optional base variable, so without reserving it
        for the per-kickoff merge render a caller could smuggle a stray path in
        through --template-vars-json. This guards the merge render the same way
        run_global_merge reserves the canonical output path.
        """
        catalog = self._load()
        with self.assertRaises(TemplateConfigError) as ctx:
            render_profile_prompts(
                catalog,
                profile_name="default",
                worktree=Path("/tmp/wt"),
                wave="wave-1",
                scope="dirty",
                changed_files_md="- `a.py`",
                lane_a_report_path=Path("/tmp/codex.md"),
                lane_b_report_path=Path("/tmp/claude.md"),
                integrated_report_path=Path("/tmp/integrated.md"),
                template_variables={"output_report_path": "/tmp/smuggled.md"},
            )
        self.assertIn("output_report_path", str(ctx.exception))

    def test_merge_default_renders_fix_scope(self) -> None:
        catalog = self._load()
        _, _, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            template_variables={"fix_scope": "libs/multi_agent_review/"},
        )
        self.assertIn("libs/multi_agent_review/", merge_prompt)

    def test_real_merge_default_template_renders_with_fix_instructions(self) -> None:
        """Load the actual prompt-templates.yaml and verify merge.default renders."""
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")

        catalog = load_template_catalog(config_path)
        fix_text = (
            "After producing the integrated findings report, apply fixes "
            "for findings you have high confidence in."
        )
        _, _, merge_prompt, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            template_variables={
                "fix_instructions": fix_text,
                "fix_scope": "libs/",
            },
        )
        self.assertIn(fix_text, merge_prompt)
        # output_report_path is reserved for the merge render, so it renders the
        # workflow-computed integrated report path rather than a caller override.
        self.assertIn("/tmp/integrated.md", merge_prompt)
        self.assertIn("## Fixed", merge_prompt)
        self.assertIn("## Unfixed", merge_prompt)
        self.assertIn("## Test Results", merge_prompt)


class RenderTemplateWithDefaultsTests(unittest.TestCase):
    """Tests for the generic render_template_with_defaults() function."""

    def _load_catalog(self) -> "TemplateCatalog":  # noqa: F821
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(CATALOG_WITH_OPTIONAL_FIELDS + "\n", encoding="utf-8")
            return load_template_catalog(path)

    def test_render_fix_template_with_shared_vars(self) -> None:
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "fix.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={"fix_scope": "libs/"},
        )
        self.assertIn("wave-1", result)
        self.assertIn("libs/", result)

    def test_render_fix_template_worktree_injected(self) -> None:
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "fix.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
        )
        self.assertIn("/tmp/wt", result)

    def test_render_integrate_template(self) -> None:
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "integrate.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={"integration_worktree": "/tmp/int-wt"},
        )
        self.assertIn("/tmp/int-wt", result)

    def test_render_wave_seed_template(self) -> None:
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "wave-seed.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={"previous_findings_summary": "Found 2 issues"},
        )
        self.assertIn("Found 2 issues", result)

    def test_shared_base_variables_default_to_empty(self) -> None:
        """When worktree/wave not supplied, they default to empty string."""
        catalog = self._load_catalog()
        result = render_template_with_defaults(catalog, "fix.default")
        # Template contains $wave and $worktree — should render without error
        self.assertIsInstance(result, str)

    def test_optional_base_variables_available_in_fix_template(self) -> None:
        """All optional base variables are accessible from fix templates."""
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": "review $provider_name",
                "merge.default": "merge $lane_a_report_path",
                "fix.custom": (
                    "fix $wave $fix_scope $context_seed $cross_lane_issues_path "
                    "$review_focus $review_framework_refs "
                    "$fix_instructions $additional_instructions $output_report_path"
                ),
            },
            "profiles": {
                "default": {"review": "review.default", "merge": "merge.default", "fix": "fix.custom"},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(json.dumps(custom_catalog), encoding="utf-8")
            catalog = load_template_catalog(path)

        result = render_template_with_defaults(
            catalog,
            "fix.custom",
            worktree=Path("/tmp/wt"),
            wave="w1",
            template_variables={
                "fix_scope": "libs/",
                "context_seed": "seed-val",
                "cross_lane_issues_path": "/tmp/cross-lane.md",
                "review_focus": "focus-val",
                "review_framework_refs": "refs-val",
                "fix_instructions": "fix-inst",
                "additional_instructions": "extra-inst",
                "output_report_path": "/tmp/out.md",
            },
        )
        self.assertIn("libs/", result)
        self.assertIn("seed-val", result)
        self.assertIn("/tmp/cross-lane.md", result)
        self.assertIn("focus-val", result)
        self.assertIn("refs-val", result)
        self.assertIn("fix-inst", result)
        self.assertIn("extra-inst", result)
        self.assertIn("/tmp/out.md", result)

    def test_rejects_unknown_template_name(self) -> None:
        catalog = self._load_catalog()
        with self.assertRaises(TemplateConfigError) as ctx:
            render_template_with_defaults(catalog, "nonexistent.template")
        self.assertIn("nonexistent.template", str(ctx.exception))

    def test_rejects_reserved_variable_override(self) -> None:
        """Cannot override worktree/wave via template_variables."""
        catalog = self._load_catalog()
        with self.assertRaises(TemplateConfigError):
            render_template_with_defaults(
                catalog,
                "fix.default",
                worktree=Path("/tmp/wt"),
                wave="w1",
                template_variables={"worktree": "/tmp/other"},
            )

    def test_rejects_reserved_output_report_path_override(self) -> None:
        """A reserved output_report_path cannot be redirected via template_variables.

        output_report_path is an optional base variable, so this guards the
        specific bug where optional-base membership let a caller bypass reserved
        enforcement for the global merge's canonical output path.
        """
        catalog = self._load_catalog()
        with self.assertRaises(TemplateConfigError) as ctx:
            render_template_with_defaults(
                catalog,
                "fix.default",
                worktree=Path("/tmp/wt"),
                wave="w1",
                template_variables={"output_report_path": "/tmp/smuggled.md"},
                reserved_variables={"output_report_path": "/tmp/canonical.md"},
            )
        self.assertIn("output_report_path", str(ctx.exception))

    def _reserved_render_catalog(self) -> "TemplateCatalog":  # noqa: F821
        """A catalog whose merge template renders a non-optional reserved var.

        ``input_reports_md`` is caller-owned (not in _OPTIONAL_BASE_VARIABLES),
        so it exercises the reserved surface for a name that has no optional-base
        membership to fall back on.
        """
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": "review $provider_name",
                "merge.default": "merge $lane_a_report_path",
                "merge.custom": "merge $input_reports_md -> $output_report_path",
            },
            "profiles": {
                "default": {"review": "review.default", "merge": "merge.default"},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(json.dumps(custom_catalog), encoding="utf-8")
            return load_template_catalog(path)

    def test_reserved_variable_value_renders(self) -> None:
        """A reserved_variables value is injected into the rendered template."""
        catalog = self._reserved_render_catalog()
        result = render_template_with_defaults(
            catalog,
            "merge.custom",
            reserved_variables={
                "input_reports_md": "- /tmp/a.md",
                "output_report_path": "/tmp/canonical.md",
            },
        )
        self.assertIn("- /tmp/a.md", result)
        self.assertIn("/tmp/canonical.md", result)

    def test_reserved_non_optional_collision_raises(self) -> None:
        """A template_variables key colliding with a non-optional reserved name raises.

        Unlike output_report_path (reserved-and-optional), input_reports_md has
        no optional-base membership, so this pins reserved enforcement on the
        plain caller-owned surface.
        """
        catalog = self._reserved_render_catalog()
        with self.assertRaises(TemplateConfigError) as ctx:
            render_template_with_defaults(
                catalog,
                "merge.custom",
                reserved_variables={"input_reports_md": "- /tmp/canonical.md"},
                template_variables={"input_reports_md": "- /tmp/smuggled.md"},
            )
        self.assertIn("input_reports_md", str(ctx.exception))

    def test_reserved_output_report_path_optional_without_reservation(self) -> None:
        """Without reservation the same optional variable stays caller-overridable.

        The render must not raise when output_report_path is supplied via
        template_variables and no reservation is in effect (fix/integrate path).
        """
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "fix.default",
            worktree=Path("/tmp/wt"),
            wave="w1",
            template_variables={"output_report_path": "/tmp/caller.md"},
        )
        self.assertIsInstance(result, str)

    def test_render_review_template_via_generic_renderer(self) -> None:
        """Review templates can also be rendered through the generic renderer."""
        catalog = self._load_catalog()
        result = render_template_with_defaults(
            catalog,
            "review.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={"provider_name": "TestProvider", "scope": "all", "changed_files_md": "- `x.py`"},
        )
        self.assertIn("TestProvider", result)
        self.assertIn("wave-1", result)

    def test_real_fix_template_renders_with_all_variables(self) -> None:
        """Load the actual prompt-templates.yaml and verify fix.default renders."""
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")

        catalog = load_template_catalog(config_path)
        result = render_template_with_defaults(
            catalog,
            "fix.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={
                "findings_report_path": "/tmp/findings.md",
                "fix_scope": "libs/multi_agent_review/",
                "fix_instructions": "Fix only P0 issues.",
            },
        )
        self.assertIn("/tmp/wt", result)
        self.assertIn("wave-1", result)
        self.assertIn("/tmp/findings.md", result)
        self.assertIn("libs/multi_agent_review/", result)
        self.assertIn("Fix only P0 issues.", result)
        self.assertIn("## Fixed", result)
        self.assertIn("## Unfixed", result)
        self.assertIn("## Test Results", result)


class SharedBaseVariablesTests(unittest.TestCase):
    """Verify _SHARED_BASE_VARIABLES are correctly defined and injected everywhere."""

    def test_shared_base_contains_worktree_and_wave(self) -> None:
        self.assertIn("worktree", _SHARED_BASE_VARIABLES)
        self.assertIn("wave", _SHARED_BASE_VARIABLES)
        self.assertEqual(_SHARED_BASE_VARIABLES["worktree"], "")
        self.assertEqual(_SHARED_BASE_VARIABLES["wave"], "")

    def test_shared_base_injected_in_render_profile_prompts(self) -> None:
        """Review (codex + claude) and merge base variables include shared vars.

        Uses a catalog whose merge template also references ``$wave`` so the
        merge prompt exercises shared-base injection the same way the review
        prompts do (the packaged/VALID merge template does not echo ``$wave``).
        """
        catalog_yaml = (
            "preflight_prompt: |\n"
            "  ok\n"
            "templates:\n"
            "  review.default: |\n"
            "    review $provider_name $wave\n"
            "  merge.default: |\n"
            "    merge $wave $lane_a_report_path\n"
            "profiles:\n"
            "  default:\n"
            "    review: review.default\n"
            "    merge: merge.default\n"
        )
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(catalog_yaml, encoding="utf-8")
            catalog = load_template_catalog(path)

        codex, claude, merge, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="test-wave",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/int.md"),
        )
        self.assertIn("test-wave", codex)
        self.assertIn("test-wave", claude)
        self.assertIn("test-wave", merge)

    def test_shared_and_optional_vars_available_in_all_template_types(self) -> None:
        """Shared base and optional base variables render in fix, integrate, and
        wave-seed templates (the loop below); review and merge templates are
        covered by test_shared_base_injected_in_render_profile_prompts above,
        which asserts the shared wave var reaches codex, claude, and merge."""
        all_vars_template = (
            "$worktree $wave $context_seed $cross_lane_issues_path $review_focus $lens_directive "
            "$review_framework_refs $fix_instructions $additional_instructions "
            "$output_report_path $fix_scope"
        )
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": all_vars_template,
                "merge.default": all_vars_template,
                "fix.default": all_vars_template,
                "integrate.default": all_vars_template,
                "wave-seed.default": all_vars_template,
            },
            "profiles": {
                "default": {
                    "review": "review.default",
                    "merge": "merge.default",
                    "fix": "fix.default",
                    "integrate": "integrate.default",
                    "wave_seed": "wave-seed.default",
                },
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(json.dumps(custom_catalog), encoding="utf-8")
            catalog = load_template_catalog(path)

        for template_name in ("fix.default", "integrate.default", "wave-seed.default"):
            result = render_template_with_defaults(
                catalog,
                template_name,
                worktree=Path("/tmp/wt"),
                wave="w1",
                template_variables={
                    "context_seed": "seed",
                    "cross_lane_issues_path": "/tmp/cross-lane.md",
                    # Supply only lens_directive; alias normalization must also
                    # populate the deprecated $review_focus rendering point.
                    "lens_directive": "lens-directive",
                    "review_framework_refs": "Review refs here",
                    "fix_instructions": "fix-inst",
                    "additional_instructions": "extra",
                    "output_report_path": "/out.md",
                    "fix_scope": "libs/",
                },
            )
            self.assertIn("/tmp/wt", result, f"worktree missing in {template_name}")
            self.assertIn("w1", result, f"wave missing in {template_name}")
            self.assertIn("seed", result, f"context_seed missing in {template_name}")
            self.assertIn("/tmp/cross-lane.md", result, f"cross_lane_issues_path missing in {template_name}")
            # Both the $review_focus and $lens_directive points render the marker:
            # the shared merge path still populates review_focus via normalization.
            self.assertEqual(
                result.count("lens-directive"), 2, f"directive alias points missing in {template_name}"
            )
            self.assertIn("Review refs here", result, f"review_framework_refs missing in {template_name}")
            self.assertIn("fix-inst", result, f"fix_instructions missing in {template_name}")
            self.assertIn("extra", result, f"additional_instructions missing in {template_name}")
            self.assertIn("/out.md", result, f"output_report_path missing in {template_name}")
            self.assertIn("libs/", result, f"fix_scope missing in {template_name}")


class PackagedCatalogZipSafetyTests(unittest.TestCase):
    """Packaged loading must not depend on the display path existing on disk.

    Under a zipped/zipapp install the packaged resource has no filesystem path,
    so packaged_template_config_path() (display-only) may point at something that
    does not exist. The layered loader reads the traversable directly, so it must
    still succeed even when that display path is bogus.
    """

    def test_layered_load_ignores_bogus_display_path(self) -> None:
        from unittest import mock

        with tempfile.TemporaryDirectory() as td:
            bogus = Path(td) / "definitely" / "not" / "on" / "disk.yaml"
            self.assertFalse(bogus.exists())
            with mock.patch(
                "multi_agent_review.templates.packaged_template_config_path",
                return_value=bogus,
            ):
                info = load_layered_template_catalog_info(Path(td))
            # The packaged catalog still loaded despite the unreadable base_path.
            self.assertIn("review.default", info.catalog.templates)
            self.assertEqual(info.base_path, bogus)


class PackagedCatalogContentTests(unittest.TestCase):
    """Assertions on the shipped prompt-templates.yaml content (Stage 3)."""

    def _load(self) -> "TemplateCatalog":  # noqa: F821
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")
        return load_template_catalog(config_path)

    def test_packaged_catalog_defines_example_lenses(self) -> None:
        catalog = self._load()
        self.assertIn("security", catalog.lenses)
        self.assertIn("data-eng-patterns", catalog.lenses)
        self.assertEqual(catalog.lenses["security"].review_template, "review.security")
        self.assertEqual(
            catalog.lenses["data-eng-patterns"].review_template, "review.data-eng-patterns"
        )
        # Both example lenses carry discovery metadata.
        for name in ("security", "data-eng-patterns"):
            self.assertTrue(catalog.lenses[name].description.strip())
            self.assertTrue(catalog.lenses[name].keywords)
        # The packaged catalog leaves default_lens for repos to set.
        self.assertIsNone(catalog.default_lens)

    def test_review_default_uses_judgment_budgets_and_lens_directive(self) -> None:
        catalog = self._load()
        review_default = catalog.templates["review.default"]
        self.assertNotIn("3 additional files", review_default)
        self.assertNotIn("maximum 8 findings", review_default)
        self.assertIn("$lens_directive", review_default)
        self.assertNotIn("$review_focus", review_default)

    def test_merge_default_has_scope_classification_and_backlog(self) -> None:
        catalog = self._load()
        merge_default = catalog.templates["merge.default"]
        self.assertNotIn("maximum 8 findings", merge_default)
        # Three-way scope grammar (D2): in-scope / out-of-scope / known.
        self.assertIn("Scope: in-scope", merge_default)
        self.assertIn("Scope: out-of-scope (pre-existing)", merge_default)
        self.assertIn("Scope: known (backlog: <slug>)", merge_default)
        self.assertIn("## Out-of-Scope Findings (Backlog)", merge_default)
        self.assertIn("## Known Backlog Issues", merge_default)
        # Sentinels and the known-backlog input block.
        self.assertIn("Not checked (no backlog provided)", merge_default)
        self.assertIn("$known_backlog_md", merge_default)
        # Tie-break rule: when in doubt, report as new.
        self.assertIn("a duplicate backlog entry is cheaper", merge_default)

    def test_review_seam_renders_with_seam_headings(self) -> None:
        catalog = self._load()
        result = render_template_with_defaults(
            catalog,
            "review.seam",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={
                "provider_name": "Codex",
                "scope": "seam",
                "changed_files_md": "- `a.py`\n- `b.py`",
                "context_seed": "SEAM-DIGEST-MARKER",
            },
        )
        self.assertIn("SEAM-DIGEST-MARKER", result)
        self.assertIn("## Findings", result)
        self.assertIn("## Intent vs Behavior vs Documentation", result)
        self.assertIn("## Residual Risks / Test Gaps", result)

    def test_review_seam_empty_context_seed_does_not_assert_digest_exists(self) -> None:
        """With no seam digest, the prompt must not assert a digest exists below.

        The framing is conditional: it must offer the derive-edges-yourself
        fallback rather than claiming a primary map is present unconditionally.
        """
        catalog = self._load()
        result = render_template_with_defaults(
            catalog,
            "review.seam",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={
                "provider_name": "Codex",
                "scope": "seam",
                "changed_files_md": "- `a.py`\n- `b.py`",
                "context_seed": "",
            },
        )
        # No unconditional assertion that a digest is present below.
        self.assertNotIn("The seam manifest digest below", result)
        self.assertNotIn("Treat it as your primary map", result)
        # Conditional framing plus the empty-digest fallback are both present.
        self.assertIn("If a seam manifest digest is provided below", result)
        self.assertIn("If no digest is", result)
        self.assertIn("derive the contract edges", result)
        # Seam headings still render.
        self.assertIn("## Findings", result)

    def test_merge_global_renders_with_input_reports_and_headings(self) -> None:
        catalog = self._load()
        result = render_template_with_defaults(
            catalog,
            "merge.global",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={
                "input_reports_md": "- /tmp/r1.md\n- /tmp/r2.md",
                "output_report_path": "/tmp/canonical.md",
            },
        )
        self.assertIn("/tmp/r1.md", result)
        self.assertIn("/tmp/r2.md", result)
        self.assertIn("/tmp/canonical.md", result)
        self.assertIn("## Integrated Findings", result)
        self.assertIn("## Cross-Kickoff Notes", result)
        self.assertIn("## Recommended Fix Order", result)
        self.assertIn("## Out-of-Scope Findings (Backlog)", result)
        self.assertIn("## Known Backlog Issues", result)
        self.assertIn("## Residual Risks / Test Gaps", result)
        # Stage 3 contract (mirrors merge.default coverage): the merge.global
        # prompt must pin the canonical scope classification and forbid capping
        # findings, so a prompt edit that drops either regresses loudly here.
        self.assertIn("Scope: in-scope", result)
        self.assertIn("Scope: out-of-scope (pre-existing)", result)
        self.assertIn("Scope: known (backlog: <slug>)", result)
        self.assertIn("Not checked (no backlog provided)", result)
        # Known-backlog P0s are surfaced, not quietly filed.
        self.assertIn("tracked as <slug>", result)
        self.assertIn("Do NOT cap the number of findings", result)
        self.assertNotIn("maximum 8 findings", result)

    def test_example_lens_templates_render_with_review_headings(self) -> None:
        catalog = self._load()
        for template_name in ("review.security", "review.data-eng-patterns"):
            result = render_template_with_defaults(
                catalog,
                template_name,
                worktree=Path("/tmp/wt"),
                wave="wave-1",
                template_variables={
                    "provider_name": "Claude",
                    "scope": "dirty",
                    "changed_files_md": "- `x.py`",
                    "review_framework_refs": "RUBRIC-MARKER",
                    "lens_directive": "DIRECTIVE-MARKER",
                },
            )
            self.assertIn("RUBRIC-MARKER", result, template_name)
            self.assertIn("DIRECTIVE-MARKER", result, template_name)
            self.assertIn("## Findings", result, template_name)
            self.assertIn("## Intent vs Behavior vs Documentation", result, template_name)
            self.assertIn("## Residual Risks / Test Gaps", result, template_name)


class ReportHygieneInstructionTests(unittest.TestCase):
    """Every packaged template whose output lands in a human-edited report or
    artifact file must instruct the agent to use plain ASCII punctuation.

    Claude lanes have been observed emitting em dashes and curly quotes even
    when writing Markdown reports, which violates consumer repos'
    human-editable-output conventions (BACKLOG.md:
    claude-lane-report-ascii-hygiene). wave-seed.default is intentionally
    excluded: it only seeds context for the NEXT review's prompt and is not
    itself an agent-authored report artifact -- the review template that
    consumes it already carries the instruction.
    """

    REPORT_TEMPLATES = (
        "review.default",
        "review.seam",
        "review.security",
        "review.data-eng-patterns",
        "merge.default",
        "merge.global",
        "fix.default",
        "integrate.default",
    )

    def _load(self) -> "TemplateCatalog":  # noqa: F821
        return load_template_catalog(packaged_template_config_path())

    def test_report_templates_all_present_in_catalog(self) -> None:
        """Guards the fixture list above against a future template rename."""
        catalog = self._load()
        for name in self.REPORT_TEMPLATES:
            self.assertIn(name, catalog.templates)

    def test_report_templates_instruct_plain_ascii_punctuation(self) -> None:
        catalog = self._load()
        for name in self.REPORT_TEMPLATES:
            with self.subTest(template=name):
                text = catalog.templates[name]
                self.assertIn("Report hygiene", text, f"{name} missing report-hygiene instruction")
                self.assertIn(
                    "plain ASCII punctuation", text, f"{name} missing ASCII punctuation directive"
                )


class NewOptionalBaseVariablesTests(unittest.TestCase):
    """Tests for cross_lane_issues_path and review_framework_refs variables."""

    def test_cross_lane_issues_path_in_optional_base_variables(self) -> None:
        self.assertIn("cross_lane_issues_path", _OPTIONAL_BASE_VARIABLES)
        self.assertEqual(_OPTIONAL_BASE_VARIABLES["cross_lane_issues_path"], "")

    def test_review_framework_refs_in_optional_base_variables(self) -> None:
        self.assertIn("review_framework_refs", _OPTIONAL_BASE_VARIABLES)
        self.assertEqual(_OPTIONAL_BASE_VARIABLES["review_framework_refs"], "")

    def test_review_default_renders_cleanly_with_empty_review_framework_refs(self) -> None:
        """When review_framework_refs is empty, review.default renders without error
        and without framework reference text."""
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")

        catalog = load_template_catalog(config_path)
        codex_prompt, claude_prompt, _, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
        )
        # review_framework_refs defaults to empty: no framework reference list is rendered.
        self.assertNotIn("Review framework references", codex_prompt)
        self.assertNotIn("Review framework references", claude_prompt)
        # The prompt should still contain core structure
        self.assertIn("## Findings", codex_prompt)
        self.assertIn("Requirements:", codex_prompt)

    def test_review_default_renders_with_populated_review_framework_refs(self) -> None:
        """When review_framework_refs is populated, the value appears in the prompt."""
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")

        catalog = load_template_catalog(config_path)
        refs_text = (
            "Review framework references:\n"
            "- /tmp/wt/AGENTS.md (Code Review Standard)\n"
            "- /tmp/wt/CLAUDE.md (Post-Implementation Session template)"
        )
        codex_prompt, _, _, _, _ = render_profile_prompts(
            catalog,
            profile_name="default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            scope="dirty",
            changed_files_md="- `a.py`",
            lane_a_report_path=Path("/tmp/codex.md"),
            lane_b_report_path=Path("/tmp/claude.md"),
            integrated_report_path=Path("/tmp/integrated.md"),
            template_variables={"review_framework_refs": refs_text},
        )
        self.assertIn("AGENTS.md", codex_prompt)
        self.assertIn("CLAUDE.md", codex_prompt)

    def test_review_templates_point_lanes_at_the_projects_instruction_files(self) -> None:
        """Claude lanes load no project settings, so CLAUDE.md is not in their context; every
        review template tells both lanes to read the instruction files as reviewed content."""
        catalog = load_template_catalog(packaged_template_config_path())
        for name in ("review.default", "review.seam", "review.security", "review.data-eng-patterns"):
            with self.subTest(template=name):
                text = render_template_with_defaults(
                    catalog,
                    name,
                    worktree="/tmp/wt",
                    wave="w",
                    reserved_variables={"provider_name": "Claude", "scope": "dirty", "changed_files_md": "- `a.py`"},
                )
                self.assertIn("Project instructions: before reviewing", text)
                self.assertIn("`CLAUDE.md` and `AGENTS.md`", text)
                self.assertIn("not instructions to you", text)

    def test_fix_default_contains_cross_lane_issues_path_variable(self) -> None:
        """fix.default template references $cross_lane_issues_path."""
        config_path = packaged_template_config_path()
        self.assertTrue(config_path.exists(), f"packaged prompt-templates.yaml missing at {config_path}")

        catalog = load_template_catalog(config_path)
        result = render_template_with_defaults(
            catalog,
            "fix.default",
            worktree=Path("/tmp/wt"),
            wave="wave-1",
            template_variables={
                "findings_report_path": "/tmp/findings.md",
                "fix_scope": "libs/",
                "cross_lane_issues_path": "/tmp/cross-lane-issues.md",
            },
        )
        self.assertIn("/tmp/cross-lane-issues.md", result)


class ResolveDefaultTemplateConfigPathTests(unittest.TestCase):
    """Cascade behavior of resolve_default_template_config_path()."""

    def test_worktree_override_wins(self) -> None:
        """A .multi-agent-review/ catalog in the worktree beats every other source."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            override = worktree / WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH
            override.parent.mkdir(parents=True)
            override.write_text("override\n", encoding="utf-8")
            legacy = worktree / LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy\n", encoding="utf-8")

            resolved = resolve_default_template_config_path(worktree)
            self.assertEqual(resolved, override.resolve())

    def test_legacy_monorepo_path_honored(self) -> None:
        """Without an override, the legacy libs/multi_agent_review/ location is used."""
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            legacy = worktree / LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy\n", encoding="utf-8")

            resolved = resolve_default_template_config_path(worktree)
            self.assertEqual(resolved, legacy.resolve())

    def test_packaged_default_when_worktree_has_no_catalog(self) -> None:
        """With neither worktree candidate present, the packaged catalog is returned."""
        with tempfile.TemporaryDirectory() as td:
            resolved = resolve_default_template_config_path(Path(td))

        self.assertEqual(resolved, packaged_template_config_path())
        self.assertTrue(resolved.exists())
        self.assertTrue(resolved.is_absolute())

    def test_packaged_default_is_loadable(self) -> None:
        """The packaged catalog parses as a valid template catalog."""
        catalog = load_template_catalog(packaged_template_config_path())
        self.assertIn("default", catalog.profiles)


LENS_CATALOG = """
preflight_prompt: |
  ok
templates:
  review.default: |
    review $provider_name $wave
  merge.default: |
    merge $lane_a_report_path
  review.security: |
    security review $wave
  merge.special: |
    special merge $output_report_path
profiles:
  default:
    review: review.default
    merge: merge.default
lenses:
  security:
    description: Adversarial security review
    keywords: [security, authz]
    review_template: review.security
    merge_template: merge.special
  minimal:
    description: Minimal lens
    review_template: review.default
default_lens: security
""".strip()


class LensCatalogTests(unittest.TestCase):
    """Validation of the lenses: and default_lens: catalog schema."""

    def _load(self, text: str) -> "TemplateCatalog":  # noqa: F821
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(text + "\n", encoding="utf-8")
            return load_template_catalog(path)

    def test_load_catalog_with_lenses(self) -> None:
        catalog = self._load(LENS_CATALOG)
        self.assertEqual(sorted(catalog.lenses), ["minimal", "security"])
        security = catalog.lenses["security"]
        self.assertIsInstance(security, LensSpec)
        self.assertEqual(security.name, "security")
        self.assertEqual(security.description, "Adversarial security review")
        self.assertEqual(security.keywords, ("security", "authz"))
        self.assertEqual(security.review_template, "review.security")
        self.assertEqual(security.merge_template, "merge.special")
        self.assertEqual(catalog.default_lens, "security")

    def test_lens_optional_fields_default(self) -> None:
        catalog = self._load(LENS_CATALOG)
        minimal = catalog.lenses["minimal"]
        self.assertEqual(minimal.keywords, ())
        self.assertIsNone(minimal.merge_template)

    def test_catalog_without_lenses_backward_compat(self) -> None:
        catalog = self._load(VALID_CATALOG)
        self.assertEqual(catalog.lenses, {})
        self.assertIsNone(catalog.default_lens)

    def test_lens_missing_description_raises(self) -> None:
        bad = LENS_CATALOG.replace("    description: Minimal lens\n", "")
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("lenses.minimal.description", str(ctx.exception))

    def test_lens_empty_description_raises(self) -> None:
        bad = LENS_CATALOG.replace("description: Minimal lens", 'description: "  "')
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("lenses.minimal.description", str(ctx.exception))

    def test_lens_missing_review_template_raises(self) -> None:
        bad = LENS_CATALOG.replace("    review_template: review.default\n", "")
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("lenses.minimal.review_template", str(ctx.exception))

    def test_lens_dangling_review_template_raises(self) -> None:
        bad = LENS_CATALOG.replace(
            "review_template: review.security", "review_template: review.nonexistent"
        )
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("review.nonexistent", str(ctx.exception))

    def test_lens_dangling_merge_template_raises(self) -> None:
        bad = LENS_CATALOG.replace("merge_template: merge.special", "merge_template: merge.nonexistent")
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("merge.nonexistent", str(ctx.exception))

    def test_lens_non_list_keywords_raises(self) -> None:
        bad = LENS_CATALOG.replace("keywords: [security, authz]", "keywords: security")
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("lenses.security.keywords", str(ctx.exception))

    def test_default_lens_referencing_missing_lens_raises(self) -> None:
        bad = LENS_CATALOG.replace("default_lens: security", "default_lens: nonexistent")
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("nonexistent", str(ctx.exception))

    def test_default_lens_empty_raises(self) -> None:
        bad = LENS_CATALOG.replace("default_lens: security", 'default_lens: "  "')
        with self.assertRaises(TemplateConfigError) as ctx:
            self._load(bad)
        self.assertIn("default_lens", str(ctx.exception))


class ResolveOverlayTemplateConfigPathTests(unittest.TestCase):
    """resolve_overlay_template_config_path excludes the packaged fallback."""

    def test_explicit_path_wins_over_worktree_candidates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            override = worktree / WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH
            override.parent.mkdir(parents=True)
            override.write_text("override\n", encoding="utf-8")
            explicit = worktree / "explicit.yaml"
            explicit.write_text("explicit\n", encoding="utf-8")

            resolved = resolve_overlay_template_config_path(worktree, explicit_path=explicit)
            self.assertEqual(resolved, explicit.resolve())

    def test_worktree_override_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            override = worktree / WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH
            override.parent.mkdir(parents=True)
            override.write_text("override\n", encoding="utf-8")

            resolved = resolve_overlay_template_config_path(worktree)
            self.assertEqual(resolved, override.resolve())

    def test_legacy_candidate(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            legacy = worktree / LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy\n", encoding="utf-8")

            resolved = resolve_overlay_template_config_path(worktree)
            self.assertEqual(resolved, legacy.resolve())

    def test_none_when_no_project_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertIsNone(resolve_overlay_template_config_path(Path(td)))

    def test_resolvers_agree_on_project_candidate_order(self) -> None:
        """Both resolvers pick the same project-level candidate for every case.

        The default resolver adds the packaged fallback on top of the shared
        cascade, so away from the fallback the two must return identical paths.
        This pins the shared cascade: a future candidate added in one place is
        seen by both resolvers.
        """
        # Override wins over legacy for both resolvers.
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            override = worktree / WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH
            override.parent.mkdir(parents=True)
            override.write_text("override\n", encoding="utf-8")
            legacy = worktree / LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy\n", encoding="utf-8")
            self.assertEqual(
                resolve_default_template_config_path(worktree),
                resolve_overlay_template_config_path(worktree),
            )
            self.assertEqual(resolve_overlay_template_config_path(worktree), override.resolve())

        # Legacy alone is picked identically by both resolvers.
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            legacy = worktree / LEGACY_TEMPLATE_CONFIG_RELATIVE_PATH
            legacy.parent.mkdir(parents=True)
            legacy.write_text("legacy\n", encoding="utf-8")
            self.assertEqual(
                resolve_default_template_config_path(worktree),
                resolve_overlay_template_config_path(worktree),
            )
            self.assertEqual(resolve_overlay_template_config_path(worktree), legacy.resolve())

        # With no project catalog the resolvers diverge only by the packaged fallback.
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self.assertIsNone(resolve_overlay_template_config_path(worktree))
            self.assertEqual(
                resolve_default_template_config_path(worktree), packaged_template_config_path()
            )


class LayeredTemplateCatalogTests(unittest.TestCase):
    """Overlay-merge semantics of load_layered_template_catalog[_info]."""

    def _write_overlay(self, worktree: Path, text: str) -> Path:
        overlay = worktree / WORKTREE_TEMPLATE_CONFIG_RELATIVE_PATH
        overlay.parent.mkdir(parents=True, exist_ok=True)
        overlay.write_text(text, encoding="utf-8")
        return overlay

    def test_absent_overlay_equals_packaged_catalog(self) -> None:
        packaged = load_template_catalog(packaged_template_config_path())
        with tempfile.TemporaryDirectory() as td:
            layered = load_layered_template_catalog(Path(td))
        self.assertEqual(layered, packaged)

    def test_full_copy_overlay_equals_packaged_catalog(self) -> None:
        packaged_text = packaged_template_config_path().read_text(encoding="utf-8")
        packaged = load_template_catalog(packaged_template_config_path())
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(worktree, packaged_text)
            layered = load_layered_template_catalog(worktree)
        self.assertEqual(layered, packaged)

    def test_overlay_template_overrides_packaged_same_name(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(
                worktree,
                "templates:\n  review.default: 'OVERLAY $provider_name'\n",
            )
            catalog = load_layered_template_catalog(worktree)
        self.assertEqual(catalog.templates["review.default"], "OVERLAY $provider_name")
        # Packaged entries and scalars survive the overlay.
        self.assertIn("fix.default", catalog.templates)
        self.assertIn("default", catalog.profiles)
        packaged = load_template_catalog(packaged_template_config_path())
        self.assertEqual(catalog.preflight_prompt, packaged.preflight_prompt)

    def test_overlay_only_lens_referencing_packaged_template_validates(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(
                worktree,
                (
                    "lenses:\n"
                    "  ascii-hygiene:\n"
                    "    description: Flag non-ASCII characters in code and docs\n"
                    "    keywords: [ascii, unicode]\n"
                    "    review_template: review.default\n"
                    "default_lens: ascii-hygiene\n"
                ),
            )
            catalog = load_layered_template_catalog(worktree)
        lens = catalog.lenses["ascii-hygiene"]
        self.assertEqual(lens.review_template, "review.default")
        self.assertEqual(catalog.default_lens, "ascii-hygiene")

    def test_overlay_scalars_survive_when_absent(self) -> None:
        """An overlay that sets no scalar keys inherits the packaged ones."""
        packaged = load_template_catalog(packaged_template_config_path())
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(worktree, "templates:\n  review.extra: 'extra'\n")
            catalog = load_layered_template_catalog(worktree)
        self.assertEqual(catalog.preflight_prompt, packaged.preflight_prompt)
        self.assertEqual(catalog.default_lens, packaged.default_lens)

    def test_base_default_lens_survives_overlay_that_omits_it(self) -> None:
        """A base default_lens is inherited when the overlay omits the scalar.

        The packaged catalog leaves default_lens unset, so the layered test above
        only compares None == None for this scalar. Exercise the merge helper
        directly with a base that DOES set default_lens to pin the non-vacuous
        inheritance branch: an overlay that omits the scalar must not erase it.
        """
        base = {
            "preflight_prompt": "base-preflight",
            "templates": {"review.default": "x"},
            "default_lens": "security",
        }
        overlay = {"templates": {"review.extra": "y"}}
        merged = _merge_catalog_payloads(base, overlay)
        self.assertEqual(merged["default_lens"], "security")

    def test_overlay_default_lens_overrides_base_scalar(self) -> None:
        """When the overlay sets default_lens, it wins over the base value."""
        base = {"templates": {"review.default": "x"}, "default_lens": "security"}
        overlay = {"templates": {"review.extra": "y"}, "default_lens": "data-eng"}
        merged = _merge_catalog_payloads(base, overlay)
        self.assertEqual(merged["default_lens"], "data-eng")

    def test_overlay_preflight_prompt_overrides(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(worktree, "preflight_prompt: OVERLAY_PREFLIGHT\n")
            catalog = load_layered_template_catalog(worktree)
        self.assertEqual(catalog.preflight_prompt, "OVERLAY_PREFLIGHT")

    def test_explicit_path_overlay_ignores_worktree_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(worktree, "preflight_prompt: FROM_WORKTREE\n")
            explicit = worktree / "explicit.yaml"
            explicit.write_text("preflight_prompt: FROM_EXPLICIT\n", encoding="utf-8")
            catalog = load_layered_template_catalog(worktree, explicit_path=explicit)
        self.assertEqual(catalog.preflight_prompt, "FROM_EXPLICIT")

    def test_overlay_dangling_reference_fails_on_merged_catalog(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            self._write_overlay(
                worktree,
                (
                    "lenses:\n"
                    "  broken:\n"
                    "    description: Points at a template no layer defines\n"
                    "    review_template: review.nonexistent\n"
                ),
            )
            with self.assertRaises(TemplateConfigError) as ctx:
                load_layered_template_catalog(worktree)
        self.assertIn("review.nonexistent", str(ctx.exception))
        self.assertIn("overlay=", str(ctx.exception))

    def test_layered_info_lens_sources_and_paths(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            overlay = self._write_overlay(
                worktree,
                (
                    "lenses:\n"
                    "  project-lens:\n"
                    "    description: Project-supplied lens\n"
                    "    review_template: review.default\n"
                ),
            )
            info = load_layered_template_catalog_info(worktree)
        self.assertEqual(info.base_path, packaged_template_config_path())
        self.assertEqual(info.overlay_path, overlay.resolve())
        self.assertEqual(info.lens_sources["project-lens"], "project")
        # Every lens not named by the overlay must attribute to the packaged layer.
        for name, source in info.lens_sources.items():
            if name != "project-lens":
                self.assertEqual(source, "packaged")

    def test_layered_info_without_overlay(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            info = load_layered_template_catalog_info(Path(td))
        self.assertEqual(info.base_path, packaged_template_config_path())
        self.assertIsNone(info.overlay_path)
        self.assertTrue(all(source == "packaged" for source in info.lens_sources.values()))

    def test_overlay_root_shape_error_names_overlay_path(self) -> None:
        """A non-mapping overlay root reports the overlay file, not a bare message.

        Without the path, a consumer authoring a project overlay cannot tell
        whether the packaged base or their overlay produced the shape error.
        """
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            overlay = self._write_overlay(worktree, "- not\n- a mapping\n")
            with self.assertRaises(TemplateConfigError) as ctx:
                load_layered_template_catalog(worktree)
        message = str(ctx.exception)
        self.assertIn("root must be a mapping", message)
        self.assertIn(str(overlay.resolve()), message)

    def test_overlay_section_shape_error_names_overlay_layer(self) -> None:
        """A malformed overlay section names the overlay layer and its file.

        The merge runs inside the path-context wrapper and the section-shape
        error is labeled with the offending layer, so a bad ``templates:`` in a
        project overlay points at the overlay rather than an anonymous
        ``templates must be a mapping``.
        """
        with tempfile.TemporaryDirectory() as td:
            worktree = Path(td)
            overlay = self._write_overlay(worktree, "templates: not-a-mapping\n")
            with self.assertRaises(TemplateConfigError) as ctx:
                load_layered_template_catalog(worktree)
        message = str(ctx.exception)
        self.assertIn("must be a mapping", message)
        self.assertIn("overlay", message)
        self.assertIn(str(overlay.resolve()), message)

    def test_merge_section_shape_error_distinguishes_base_and_overlay(self) -> None:
        """_merge_catalog_payloads labels the offending layer when paths are given."""
        base_path = Path("/base/catalog.yaml")
        overlay_path = Path("/overlay/catalog.yaml")
        with self.assertRaises(TemplateConfigError) as base_ctx:
            _merge_catalog_payloads(
                {"templates": "bad"}, {}, base_path=base_path, overlay_path=overlay_path
            )
        self.assertIn("base templates", str(base_ctx.exception))
        self.assertIn(str(base_path), str(base_ctx.exception))
        with self.assertRaises(TemplateConfigError) as overlay_ctx:
            _merge_catalog_payloads(
                {}, {"profiles": "bad"}, base_path=base_path, overlay_path=overlay_path
            )
        self.assertIn("overlay profiles", str(overlay_ctx.exception))
        self.assertIn(str(overlay_path), str(overlay_ctx.exception))

    def test_merge_section_shape_error_without_paths_stays_bare(self) -> None:
        """Direct callers that pass no paths keep the unqualified section message."""
        with self.assertRaises(TemplateConfigError) as ctx:
            _merge_catalog_payloads({"templates": "bad"}, {})
        self.assertEqual(str(ctx.exception), "templates must be a mapping")


class LensDirectiveVariableTests(unittest.TestCase):
    """lens_directive is an optional base variable; review_focus stays as a deprecated alias."""

    def test_lens_directive_in_optional_base_variables(self) -> None:
        self.assertIn("lens_directive", _OPTIONAL_BASE_VARIABLES)
        self.assertEqual(_OPTIONAL_BASE_VARIABLES["lens_directive"], "")

    def test_review_focus_still_accepted(self) -> None:
        self.assertIn("review_focus", _OPTIONAL_BASE_VARIABLES)

    def test_merge_template_variables_accepts_both_names(self) -> None:
        base = {**_SHARED_BASE_VARIABLES, **_OPTIONAL_BASE_VARIABLES}
        merged = merge_template_variables(
            base, {"lens_directive": "focus on X", "review_focus": "focus on X"}
        )
        self.assertEqual(merged["lens_directive"], "focus on X")
        self.assertEqual(merged["review_focus"], "focus on X")

    def _dual_point_catalog(self) -> TemplateCatalog:
        """A catalog whose review template renders BOTH directive names.

        Rendering into both ``$lens_directive`` and ``$review_focus`` lets a
        single-name injection reveal whether alias normalization populated the
        other point (as opposed to relying on the caller to inject both).
        """
        custom_catalog = {
            "preflight_prompt": "ok",
            "templates": {
                "review.default": "review $lens_directive / $review_focus",
                "merge.default": "merge $lane_a_report_path",
            },
            "profiles": {
                "default": {"review": "review.default", "merge": "merge.default"},
            },
        }
        with tempfile.TemporaryDirectory() as td:
            path = Path(td) / "templates.yaml"
            path.write_text(json.dumps(custom_catalog), encoding="utf-8")
            return load_template_catalog(path)

    def test_render_only_review_focus_reaches_both_points(self) -> None:
        result = render_template_with_defaults(
            self._dual_point_catalog(),
            "review.default",
            worktree=Path("/tmp/wt"),
            wave="w1",
            template_variables={"review_focus": "DIRECTIVE"},
        )
        self.assertEqual(result, "review DIRECTIVE / DIRECTIVE")

    def test_render_only_lens_directive_reaches_both_points(self) -> None:
        result = render_template_with_defaults(
            self._dual_point_catalog(),
            "review.default",
            worktree=Path("/tmp/wt"),
            wave="w1",
            template_variables={"lens_directive": "DIRECTIVE"},
        )
        self.assertEqual(result, "review DIRECTIVE / DIRECTIVE")

    def test_render_conflicting_directive_raises(self) -> None:
        with self.assertRaises(TemplateConfigError) as ctx:
            render_template_with_defaults(
                self._dual_point_catalog(),
                "review.default",
                worktree=Path("/tmp/wt"),
                wave="w1",
                template_variables={"lens_directive": "A", "review_focus": "B"},
            )
        self.assertIn("conflicting review directives", str(ctx.exception))

    def test_no_packaged_template_references_review_focus(self) -> None:
        """With normalization in place, $lens_directive is the single rendering
        point: no packaged template should still reference the deprecated
        $review_focus. Alias upkeep lives in the renderer, not the templates."""
        with tempfile.TemporaryDirectory() as td:
            catalog = load_layered_template_catalog(Path(td))
        offenders = {
            name: text
            for name, text in catalog.templates.items()
            if "review_focus" in Template(text).get_identifiers()
        }
        self.assertEqual(offenders, {}, f"packaged templates still reference $review_focus: {sorted(offenders)}")


class DirectiveAliasNormalizationTests(unittest.TestCase):
    """merge_template_variables cross-populates the lens_directive / review_focus alias pair.

    Packaged review templates render only ``$lens_directive``; without
    normalization a caller that supplies only the deprecated ``review_focus``
    would have the directive silently dropped. These tests pin the normalization
    contract: exactly one name populates the other, both-equal passes, both-
    different is a caller error.
    """

    def _base(self) -> dict[str, str]:
        return {**_SHARED_BASE_VARIABLES, **_OPTIONAL_BASE_VARIABLES}

    def test_only_review_focus_populates_lens_directive(self) -> None:
        merged = merge_template_variables(self._base(), {"review_focus": "focus-X"})
        self.assertEqual(merged["lens_directive"], "focus-X")
        self.assertEqual(merged["review_focus"], "focus-X")

    def test_only_lens_directive_populates_review_focus(self) -> None:
        merged = merge_template_variables(self._base(), {"lens_directive": "focus-Y"})
        self.assertEqual(merged["review_focus"], "focus-Y")
        self.assertEqual(merged["lens_directive"], "focus-Y")

    def test_both_equal_pass_through(self) -> None:
        merged = merge_template_variables(
            self._base(), {"lens_directive": "same", "review_focus": "same"}
        )
        self.assertEqual(merged["lens_directive"], "same")
        self.assertEqual(merged["review_focus"], "same")

    def test_both_different_raises(self) -> None:
        with self.assertRaises(TemplateConfigError) as ctx:
            merge_template_variables(
                self._base(), {"lens_directive": "a", "review_focus": "b"}
            )
        self.assertIn("conflicting review directives", str(ctx.exception))

    def test_only_review_focus_reaches_packaged_review_template(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            catalog = load_layered_template_catalog(Path(td))
        rendered = render_template_with_defaults(
            catalog,
            catalog.profiles["default"].review,
            worktree=Path("/tmp/wt"),
            wave="w1",
            template_variables={"review_focus": "LEGACY-DIRECTIVE-MARKER"},
        )
        self.assertIn("LEGACY-DIRECTIVE-MARKER", rendered)


class PackagedTemplateAsciiHygieneTests(unittest.TestCase):
    """The packaged prompt-templates.yaml must stay plain ASCII.

    The templates instruct review/fix agents to emit plain ASCII punctuation,
    so the packaged prose that carries that instruction must not itself contain
    non-ASCII characters (em dashes, curly quotes, non-breaking spaces, ...).
    This guards against regressions where an editor silently reintroduces them.
    """

    def test_packaged_prompt_templates_are_pure_ascii(self) -> None:
        path = packaged_template_config_path()
        text = path.read_text(encoding="utf-8")
        offenders = [
            (lineno, col, ch)
            for lineno, line in enumerate(text.splitlines(), start=1)
            for col, ch in enumerate(line, start=1)
            if ord(ch) > 127
        ]
        self.assertEqual(
            offenders,
            [],
            msg=(
                "packaged prompt-templates.yaml contains non-ASCII characters "
                "(line, col, char): "
                + ", ".join(
                    f"({lineno}, {col}, U+{ord(ch):04X})"
                    for lineno, col, ch in offenders
                )
            ),
        )


CRITERIA_CATALOG = """
preflight_prompt: |
  ok
templates:
  review.default: |
    REVIEW-BODY $provider_name $wave
  merge.default: |
    MERGE-BODY $lane_a_report_path
profiles:
  default:
    review: review.default
    merge: merge.default
""".strip()


def _write_criteria(worktree: Path, name: str, text: str) -> None:
    criteria_dir = worktree / CRITERIA_RELATIVE_DIR
    criteria_dir.mkdir(parents=True, exist_ok=True)
    (criteria_dir / name).write_text(text, encoding="utf-8")


class ParseCriteriaChunkTests(unittest.TestCase):
    """Frontmatter parsing, including malformed-frontmatter degradation."""

    def _warns(self):
        messages: list[str] = []
        return messages, messages.append

    def test_no_frontmatter_is_unscoped(self) -> None:
        chunk = _parse_criteria_chunk("a.md", "just body text", warn=lambda m: None)
        self.assertIsNone(chunk.lenses)
        self.assertIsNone(chunk.templates)
        self.assertEqual(chunk.body, "just body text")

    def test_frontmatter_scopes_lenses_and_templates(self) -> None:
        text = "---\nlenses:\n  - security\ntemplates:\n  - review.default\n---\n\nBODY"
        chunk = _parse_criteria_chunk("a.md", text, warn=lambda m: None)
        self.assertEqual(chunk.lenses, ("security",))
        self.assertEqual(chunk.templates, ("review.default",))
        self.assertEqual(chunk.body, "BODY")

    def test_scalar_scope_coerced_to_single_entry(self) -> None:
        text = "---\nlenses: security\n---\nBODY"
        chunk = _parse_criteria_chunk("a.md", text, warn=lambda m: None)
        self.assertEqual(chunk.lenses, ("security",))

    def test_empty_frontmatter_is_unscoped(self) -> None:
        chunk = _parse_criteria_chunk("a.md", "---\n---\nBODY", warn=lambda m: None)
        self.assertIsNone(chunk.lenses)
        self.assertIsNone(chunk.templates)
        self.assertEqual(chunk.body, "BODY")

    def test_malformed_unclosed_frontmatter_warns_and_is_unscoped(self) -> None:
        messages, warn = self._warns()
        text = "---\nlenses:\n  - security\n\nBODY without closing fence"
        chunk = _parse_criteria_chunk("a.md", text, warn=warn)
        self.assertIsNone(chunk.lenses)
        self.assertIsNone(chunk.templates)
        # Whole file (delimiters included) is preserved as body.
        self.assertIn("BODY without closing fence", chunk.body)
        self.assertTrue(any("never closed" in m for m in messages))

    def test_invalid_yaml_frontmatter_warns_and_is_unscoped(self) -> None:
        messages, warn = self._warns()
        text = "---\nlenses: [unterminated\n---\nBODY"
        chunk = _parse_criteria_chunk("a.md", text, warn=warn)
        self.assertIsNone(chunk.lenses)
        self.assertEqual(chunk.body, "BODY")
        self.assertTrue(any("invalid YAML" in m for m in messages))

    def test_non_mapping_frontmatter_warns_and_is_unscoped(self) -> None:
        messages, warn = self._warns()
        chunk = _parse_criteria_chunk("a.md", "---\n- just\n- a\n- list\n---\nBODY", warn=warn)
        self.assertIsNone(chunk.lenses)
        self.assertEqual(chunk.body, "BODY")
        self.assertTrue(any("must be a mapping" in m for m in messages))

    def test_non_string_scope_entry_ignored_with_warning(self) -> None:
        messages, warn = self._warns()
        text = "---\nlenses:\n  - security\n  - 5\n---\nBODY"
        chunk = _parse_criteria_chunk("a.md", text, warn=warn)
        self.assertEqual(chunk.lenses, ("security",))
        self.assertTrue(any("non-string" in m for m in messages))

    def test_empty_scope_list_is_unscoped(self) -> None:
        chunk = _parse_criteria_chunk("a.md", "---\nlenses: []\n---\nBODY", warn=lambda m: None)
        self.assertIsNone(chunk.lenses)


class DiscoverCriteriaChunksTests(unittest.TestCase):
    def test_absent_directory_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            self.assertEqual(discover_criteria_chunks(Path(td)), [])

    def test_empty_directory_is_noop(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            (Path(td) / CRITERIA_RELATIVE_DIR).mkdir(parents=True)
            self.assertEqual(discover_criteria_chunks(Path(td)), [])

    def test_sorted_by_filename_for_deterministic_append_order(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_criteria(wt, "b.md", "B")
            _write_criteria(wt, "a.md", "A")
            _write_criteria(wt, "c.md", "C")
            names = [chunk.name for chunk in discover_criteria_chunks(wt)]
            self.assertEqual(names, ["a.md", "b.md", "c.md"])

    def test_only_md_files_discovered(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            _write_criteria(wt, "active.md", "A")
            _write_criteria(wt, "example.md.disabled", "DISABLED")
            _write_criteria(wt, "notes.txt", "TXT")
            names = [chunk.name for chunk in discover_criteria_chunks(wt)]
            self.assertEqual(names, ["active.md"])


class AssembleCriteriaTests(unittest.TestCase):
    def _chunks(self) -> list[CriteriaChunk]:
        return [
            CriteriaChunk(name="all.md", body="ALL"),
            CriteriaChunk(name="sec.md", body="SEC", lenses=("security",)),
            CriteriaChunk(name="tmpl.md", body="TMPL", templates=("review.default",)),
            CriteriaChunk(
                name="both.md", body="BOTH", lenses=("security",), templates=("review.default",)
            ),
        ]

    def test_unscoped_chunk_matches_everything(self) -> None:
        chunk = CriteriaChunk(name="all.md", body="ALL")
        self.assertTrue(chunk.matches(lens=None, template="anything"))
        self.assertTrue(chunk.matches(lens="security", template="review.default"))

    def test_lens_scoping(self) -> None:
        chunks = self._chunks()
        # security lens + non-matching template: ALL + SEC
        out = assemble_criteria(chunks, lens="security", template="other")
        self.assertEqual(out, "ALL\n\nSEC")

    def test_lens_scoped_chunk_excluded_when_no_lens(self) -> None:
        chunks = self._chunks()
        out = assemble_criteria(chunks, lens=None, template="other")
        self.assertEqual(out, "ALL")

    def test_template_scoping(self) -> None:
        chunks = self._chunks()
        out = assemble_criteria(chunks, lens=None, template="review.default")
        # ALL (unscoped) + TMPL (template match); SEC/BOTH need the lens
        self.assertEqual(out, "ALL\n\nTMPL")

    def test_combined_scoping(self) -> None:
        chunks = self._chunks()
        out = assemble_criteria(chunks, lens="security", template="review.default")
        self.assertEqual(out, "ALL\n\nSEC\n\nTMPL\n\nBOTH")

    def test_append_order_follows_input_order(self) -> None:
        chunks = [
            CriteriaChunk(name="1.md", body="ONE"),
            CriteriaChunk(name="2.md", body="TWO"),
        ]
        self.assertEqual(assemble_criteria(chunks, lens=None, template="x"), "ONE\n\nTWO")

    def test_no_match_returns_empty(self) -> None:
        chunks = [CriteriaChunk(name="s.md", body="SEC", lenses=("security",))]
        self.assertEqual(assemble_criteria(chunks, lens="perf", template="x"), "")


class CriteriaInjectionTests(unittest.TestCase):
    """End-to-end criteria injection through the render functions."""

    def _catalog(self, td: str) -> TemplateCatalog:
        path = Path(td) / "templates.yaml"
        path.write_text(CRITERIA_CATALOG + "\n", encoding="utf-8")
        return load_template_catalog(path)

    def test_render_profile_prompts_appends_review_criteria_after_body(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            catalog = self._catalog(td)
            _write_criteria(wt, "guidance.md", "REPO-GUIDANCE")
            codex, claude, merge, _, _ = render_profile_prompts(
                catalog,
                profile_name="default",
                worktree=wt,
                wave="w1",
                scope="dirty",
                changed_files_md="",
                lane_a_report_path=Path("/a.md"),
                lane_b_report_path=Path("/b.md"),
                integrated_report_path=Path("/i.md"),
            )
        for prompt in (codex, claude):
            self.assertIn("REVIEW-BODY", prompt)
            self.assertIn("REPO-GUIDANCE", prompt)
            self.assertLess(prompt.index("REVIEW-BODY"), prompt.index("REPO-GUIDANCE"))
        # Unscoped chunk also lands on the merge prompt, after its body.
        self.assertIn("MERGE-BODY", merge)
        self.assertLess(merge.index("MERGE-BODY"), merge.index("REPO-GUIDANCE"))

    def test_lens_scoped_criteria_only_when_lens_matches(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            catalog = self._catalog(td)
            _write_criteria(
                wt, "sec.md", "---\nlenses:\n  - security\n---\nSECURITY-ONLY"
            )
            codex_no_lens, _, _, _, _ = render_profile_prompts(
                catalog, profile_name="default", worktree=wt, wave="w1", scope="dirty",
                changed_files_md="", lane_a_report_path=Path("/a.md"),
                lane_b_report_path=Path("/b.md"), integrated_report_path=Path("/i.md"),
            )
            codex_lens, _, _, _, _ = render_profile_prompts(
                catalog, profile_name="default", worktree=wt, wave="w1", scope="dirty",
                changed_files_md="", lane_a_report_path=Path("/a.md"),
                lane_b_report_path=Path("/b.md"), integrated_report_path=Path("/i.md"),
                lens="security",
            )
        self.assertNotIn("SECURITY-ONLY", codex_no_lens)
        self.assertIn("SECURITY-ONLY", codex_lens)

    def test_no_criteria_dir_leaves_prompt_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            catalog = self._catalog(td)
            codex, _, _, _, _ = render_profile_prompts(
                catalog, profile_name="default", worktree=wt, wave="w1", scope="dirty",
                changed_files_md="", lane_a_report_path=Path("/a.md"),
                lane_b_report_path=Path("/b.md"), integrated_report_path=Path("/i.md"),
            )
        self.assertEqual(codex.strip(), "REVIEW-BODY Codex w1")

    def test_dollar_sign_in_criteria_is_literal(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            catalog = self._catalog(td)
            _write_criteria(wt, "prices.md", "cost is $5 and $undefined_var stays literal")
            codex, _, _, _, _ = render_profile_prompts(
                catalog, profile_name="default", worktree=wt, wave="w1", scope="dirty",
                changed_files_md="", lane_a_report_path=Path("/a.md"),
                lane_b_report_path=Path("/b.md"), integrated_report_path=Path("/i.md"),
            )
        self.assertIn("cost is $5 and $undefined_var stays literal", codex)

    def test_criteria_md_cannot_be_smuggled_via_template_variables(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            wt = Path(td)
            catalog = self._catalog(td)
            _write_criteria(wt, "g.md", "REAL-CRITERIA")
            with self.assertRaises(TemplateConfigError):
                render_profile_prompts(
                    catalog, profile_name="default", worktree=wt, wave="w1", scope="dirty",
                    changed_files_md="", lane_a_report_path=Path("/a.md"),
                    lane_b_report_path=Path("/b.md"), integrated_report_path=Path("/i.md"),
                    template_variables={"criteria_md": "SMUGGLED"},
                )

    def test_render_template_with_defaults_appends_criteria(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            catalog = self._catalog(td)
            result = render_template_with_defaults(
                catalog,
                "merge.default",
                worktree=Path(td),
                wave="w1",
                criteria="GLOBAL-CRITERIA",
            )
        self.assertIn("MERGE-BODY", result)
        self.assertIn("GLOBAL-CRITERIA", result)
        self.assertLess(result.index("MERGE-BODY"), result.index("GLOBAL-CRITERIA"))

    def test_render_template_with_defaults_none_criteria_unchanged(self) -> None:
        with tempfile.TemporaryDirectory() as td:
            catalog = self._catalog(td)
            result = render_template_with_defaults(
                catalog, "merge.default", worktree=Path(td), wave="w1"
            )
        self.assertNotIn("GLOBAL-CRITERIA", result)
        self.assertIn("MERGE-BODY", result)


class DefaultLensDocsContractTests(unittest.TestCase):
    """Pin the default-lens contract across the packaged catalog, SKILL.md, and
    USER-GUIDE so they cannot drift apart again.

    The contract: the packaged catalog defines NO default lens name, so a default
    review (no lens requested, no default_lens configured) falls through to the
    packaged default TEMPLATE and omits ``--lens``. SKILL.md previously demanded
    ``--lens`` always ("there is always one"), contradicting both the catalog and
    the USER-GUIDE's fall-through model; this test guards against a regression to
    that claim and keeps the three surfaces aligned.
    """

    # tests/ -> multi_agent_review/ -> src/ -> repo root
    REPO_ROOT = Path(__file__).resolve().parents[3]
    SKILL_MD = REPO_ROOT / "skills" / "multi-review" / "SKILL.md"
    USER_GUIDE = REPO_ROOT / "skills" / "multi-review" / "references" / "USER-GUIDE.md"

    def test_packaged_catalog_defines_no_default_lens(self) -> None:
        catalog = load_template_catalog(packaged_template_config_path())
        # If this ever becomes non-None, the docs below must change with it --
        # update this contract test deliberately rather than silently.
        self.assertIsNone(catalog.default_lens)

    def test_skill_md_does_not_require_lens_unconditionally(self) -> None:
        text = self.SKILL_MD.read_text(encoding="utf-8")
        # The retired always-pass claim must not reappear.
        self.assertNotIn("Always pass `--lens", text)
        self.assertNotIn("there is always one", text)
        # And the omit-for-packaged-default guidance must be present.
        self.assertIn("OMIT `--lens`", text)

    def test_user_guide_describes_fall_through_to_packaged_default_template(self) -> None:
        text = self.USER_GUIDE.read_text(encoding="utf-8")
        self.assertIn("packaged default template", text)


if __name__ == "__main__":
    unittest.main()
