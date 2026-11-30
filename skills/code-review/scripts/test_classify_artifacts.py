import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

import classify_artifacts
from classify_artifacts import (
    FOCUS_MIN_LINES,
    PANEL_MIN_LINES,
    RISK_ESCALATION_MIN_LINES,
    classify,
    classify_combined,
    classify_file_ring,
    classify_ring,
    main,
    scan_ring_risk_signals,
)

BLUEPRINT_FRONTMATTER = "---\nname: core\ntype: module\ndescription: x\n---\n\n# Core\n"
MUST_LINES = "".join(f"- The parser MUST handle case {i}.\n" for i in range(17))


class TestClassify(unittest.TestCase):
    def assert_type(self, path, content, expected_type, expected_rule=None):
        result = classify(path, content)
        self.assertEqual(result["type"], expected_type, result)
        if expected_rule:
            self.assertEqual(result["rule"], expected_rule, result)
        return result

    # One case per rank.
    def test_rank1_blueprint_by_frontmatter(self):
        self.assert_type(
            "docs/core.md",
            BLUEPRINT_FRONTMATTER,
            "blueprint",
            "blueprint-frontmatter-or-name",
        )

    def test_rank1_blueprint_by_filename(self):
        self.assert_type("blueprints/features/x.blueprint.md", "", "blueprint")

    def test_rank1_frontmatter_type_must_be_blueprint_kind(self):
        self.assert_type("docs/x.md", "---\ntype: tutorial\n---\n", "reference-doc")

    def test_rank1_type_outside_frontmatter_is_ignored(self):
        self.assert_type("docs/x.md", "# Title\n\ntype: module\n", "reference-doc")

    def test_rank2_schema_by_filename(self):
        result = self.assert_type(
            "specification/json/common.schema.json", "{}", "normative-spec"
        )
        self.assertEqual(result["rule"], "json-schema")

    def test_rank2_json_with_json_schema_meta_is_spec(self):
        content = '{\n  "$schema": "https://json-schema.org/draft/2020-12/schema",\n  "$defs": {}\n}'
        self.assert_type(
            "specification/v1_0/json/common_types.json", content, "normative-spec"
        )

    def test_rank2_config_json_pointing_at_schemastore_is_code(self):
        content = '{"$schema": "https://json.schemastore.org/tsconfig", "compilerOptions": {}}'
        self.assert_type("tsconfig.json", content, "code", "not-prose")

    def test_rank2_plain_json_is_code(self):
        self.assert_type("data/fixture.json", '{"a": 1}', "code")

    def test_markdown_with_embedded_schema_is_not_spec(self):
        content = '# Guide\n\n```json\n{"$schema": "https://json-schema.org/draft/2020-12/schema"}\n```\n'
        self.assert_type("docs/guide.md", content, "reference-doc")

    def test_keywords_in_fenced_code_do_not_count(self):
        content = "# Guide\n\n```python\nPROMPT = '''\nYou MUST x.\nYou MUST y.\nYou MUST z.\n'''\n```\n"
        self.assert_type("docs/guide.md", content, "reference-doc")

    def test_design_headings_in_fenced_code_do_not_count(self):
        content = (
            "# Template\n\n~~~markdown\n## Non-goals\n## Alternatives considered\n~~~\n"
        )
        self.assert_type("docs/template.md", content, "reference-doc")

    def test_rank3_design_by_headings(self):
        content = "# Plan\n\n## Non-goals\n\nx\n\n## Alternatives considered\n\ny\n"
        self.assert_type("docs/plan.md", content, "design", "design-headings-or-dir")

    def test_rank3_design_by_status_line(self):
        content = "# ADR 3\n\nStatus: Accepted\n\n## Decision\n\nUse X.\n"
        self.assert_type("notes/adr3.md", content, "design")

    def test_rank3_one_design_heading_is_not_enough(self):
        self.assert_type("docs/plan.md", "# Plan\n\n## Non-goals\n", "reference-doc")

    def test_rank3_design_by_dir(self):
        for path in ("rfcs/0001-thing.md", "docs/adr/0002.md", "proposals/x.md"):
            with self.subTest(path=path):
                self.assert_type(path, "# Title\n", "design")

    def test_rank4_normative_by_keywords(self):
        content = "A MUST do x.\nB SHOULD do y.\nC MAY do z.\n"
        self.assert_type(
            "docs/protocol.md",
            content,
            "normative-spec",
            "rfc2119-keywords-or-spec-dir",
        )

    def test_rank4_lowercase_keywords_are_not_normative(self):
        content = "You must do x.\nYou should do y.\nYou may do z.\n"
        self.assert_type("docs/guide.md", content, "reference-doc")

    def test_rank4_two_keyword_lines_are_not_enough(self):
        self.assert_type("docs/guide.md", "A MUST x.\nB SHOULD y.\n", "reference-doc")

    def test_rank4_normative_by_dir(self):
        self.assert_type(
            "specification/v0_9_1/docs/sdks_spec.md", "# SDKs\n", "normative-spec"
        )

    def test_rank5_changelog(self):
        self.assert_type("CHANGELOG.md", "## 1.0.0\n", "reference-doc", "changelog")

    def test_rank6_default(self):
        result = self.assert_type(
            "README.md", "# Hi\n", "reference-doc", "prose-default"
        )
        self.assertEqual(result["rubric"], "references/rubrics/reference_docs.md")

    # a2ui-shaped precedence cases.
    def test_blueprint_with_many_must_lines_is_blueprint(self):
        self.assert_type(
            "blueprints/modules/x.blueprint.md",
            BLUEPRINT_FRONTMATTER + MUST_LINES,
            "blueprint",
        )

    def test_blueprints_readme_is_reference_doc(self):
        self.assert_type(
            "blueprints/README.md", "# Blueprints\n\nHow to use.\n", "reference-doc"
        )

    def test_blueprint_skill_is_agent_instructions(self):
        content = "---\nname: foo\ndescription: bar\n---\n\n# Foo\n"
        result = self.assert_type(
            "blueprints/skills/foo/SKILL.md",
            content,
            "agent-instructions",
            "agent-instructions-path",
        )
        self.assertEqual(result["rubric"], "references/rubrics/agent_instructions.md")

    def test_agent_instructions_paths_and_precedence(self):
        design_and_rfc = "# Policy\n\n## Decision\n\n## Non-goals\n\n" + MUST_LINES
        instruction_paths = (
            "AGENTS.md",
            "CLAUDE.md",
            "GEMINI.md",
            "sub/SKILL.md",
            ".cursorrules",
            ".clinerules",
            ".windsurfrules",
            "rules/security.md",
            "rules/security.mdx",
            "policies/deploy.mdx",
            "prompts/reviewer.md",
            "prompts/reviewer.mdx",
            ".github/instructions/python.md",
            ".github/instructions/python.mdx",
            "agents/skills/foo/references/mandate.md",
            "agents/guide.mdx",
        )
        for path in instruction_paths:
            with self.subTest(path=path):
                res = self.assert_type(
                    path,
                    design_and_rfc,
                    "agent-instructions",
                    "agent-instructions-path",
                )
                self.assertEqual(
                    res["rubric"], "references/rubrics/agent_instructions.md"
                )

        # Blueprint still takes rank 1 precedence over agent-instructions dirs.
        self.assert_type(
            "agents/foo.blueprint.md",
            BLUEPRINT_FRONTMATTER,
            "blueprint",
            "blueprint-frontmatter-or-name",
        )
        # Non-prose code under agents/ stays code.
        self.assert_type("agents/skills/foo/scripts/tool.py", "x = 1\n", "code")
        # Ordinary .mdx pages outside agent-instruction directories stay code (not-prose).
        self.assertNotIn(".mdx", classify_artifacts.PROSE_EXTENSIONS)
        for non_instruction_mdx in (
            "docs/page.mdx",
            "src/components/Card.mdx",
            "README.mdx",
        ):
            with self.subTest(path=non_instruction_mdx):
                res = self.assert_type(
                    non_instruction_mdx,
                    "# Page\n\nYou MUST click.\n",
                    "code",
                    "not-prose",
                )
                self.assertIsNone(res["rubric"])

    # Code false-positive regressions.
    def test_code_files_stay_code(self):
        cases = {
            "spec/models/user_spec.rb": "it 'MUST' do\nend\n",
            "src/foo.spec.ts": "describe('x', () => {});\n",
            "design/tokens.ts": "export const x = 1;\n",
            "lib/parser.py": "# MUST do x\n# MUST do y\n# SHOULD do z\n",
            "package-lock.json": "{}",
        }
        for path, content in cases.items():
            with self.subTest(path=path):
                result = self.assert_type(path, content, "code", "not-prose")
                self.assertIsNone(result["rubric"])

    def test_missing_content_classifies_by_path(self):
        self.assert_type("specs/deleted.md", None, "normative-spec")
        self.assert_type("docs/deleted.md", None, "reference-doc")

    def test_extension_check_is_case_insensitive(self):
        self.assert_type("docs/NOTES.MD", "# x\n", "reference-doc")

    def test_every_doc_type_has_rubric(self):
        for doc_type in classify_artifacts.DOC_TYPES:
            self.assertIn(doc_type, classify_artifacts.RUBRICS)


class TestMain(unittest.TestCase):
    def setUp(self):
        self.root = tempfile.mkdtemp()
        os.makedirs(os.path.join(self.root, "blueprints"))
        with open(os.path.join(self.root, "blueprints", "core.md"), "w") as handle:
            handle.write(BLUEPRINT_FRONTMATTER)

    def tearDown(self):
        shutil.rmtree(self.root)

    def run_main(self, argv, stdin_text=""):
        out = io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stdin", io.StringIO(stdin_text)),
            patch("sys.stderr", io.StringIO()),
        ):
            code = main(argv)
        return code, out.getvalue()

    def test_reads_content_from_root(self):
        code, out = self.run_main(["--root", self.root, "blueprints/core.md"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["type"], "blueprint")

    def test_no_content_flag(self):
        code, out = self.run_main(
            ["--root", self.root, "--no-content", "blueprints/core.md"]
        )
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["type"], "reference-doc")

    def test_stdin_paths(self):
        code, out = self.run_main(
            ["--root", self.root, "-"], "blueprints/core.md\n\nsrc/a.ts\n"
        )
        self.assertEqual(code, 0)
        self.assertEqual([r["type"] for r in json.loads(out)], ["blueprint", "code"])

    def test_missing_file_uses_path_only(self):
        code, out = self.run_main(["--root", self.root, "specs/gone.md"])
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out)[0]["type"], "normative-spec")

    def test_empty_stdin_prints_empty_list(self):
        code, out = self.run_main(["-"], "")
        self.assertEqual(code, 0)
        self.assertEqual(json.loads(out), [])

    def test_usage_error_exits_2(self):
        code, _ = self.run_main([])
        self.assertEqual(code, 2)
        code, _ = self.run_main(["--bogus", "x.md"])
        self.assertEqual(code, 2)

    def test_read_head_blocks_traversal_and_absolute_paths(self):
        with tempfile.TemporaryDirectory() as outer:
            outer_path = Path(outer)
            repo = outer_path / "repo"
            repo.mkdir()
            outside = outer_path / "outside_spec.md"
            outside.write_text(MUST_LINES, encoding="utf-8")
            escape_link = repo / "escape.md"
            escape_link.symlink_to(outside)

            self.assertIsNone(classify_artifacts._read_head(repo, "../outside_spec.md"))
            self.assertIsNone(classify_artifacts._read_head(repo, str(outside)))
            self.assertIsNone(classify_artifacts._read_head(repo, "escape.md"))

            # Crafted diff path with ../ does not sniff outside file content.
            crafted_diff = (
                "diff --git a/../outside_spec.md b/../outside_spec.md\n"
                "--- a/../outside_spec.md\n"
                "+++ b/../outside_spec.md\n"
                "@@ -1,0 +1,1 @@\n"
                "+note\n"
            )
            combined = classify_combined([], repo, crafted_diff)
            self.assertEqual(combined["artifacts"][0]["type"], "reference-doc")


class TestClassifyRing(unittest.TestCase):
    def test_ring_0_dotfiles_and_scratch(self):
        ring, rule = classify_file_ring(".bashrc")
        self.assertEqual(ring, 0)
        self.assertEqual(rule, "personal-dotfiles")

        ring, rule = classify_file_ring("scratch/experiment.py")
        self.assertEqual(ring, 0)
        self.assertEqual(rule, "scratch-or-sandbox")

    def test_sandbox_ring0_only_at_top_level(self):
        ring, rule = classify_file_ring("sandbox/exp.py")
        self.assertEqual(ring, 0)
        self.assertEqual(rule, "scratch-or-sandbox")

        ring, rule = classify_file_ring("typescript/catalogs/shared/sandbox/sandbox.ts")
        self.assertEqual(ring, 2)
        self.assertEqual(rule, "application-logic")

    def test_ring_1_tooling_ci_and_tests(self):
        ring, rule = classify_file_ring(".github/workflows/ci.yml")
        self.assertEqual(ring, 1)
        self.assertEqual(rule, "ci-workflow-or-pipeline")

        ring, rule = classify_file_ring("tsconfig.json")
        self.assertEqual(ring, 1)
        self.assertEqual(rule, "build-or-linter-config")

        ring, rule = classify_file_ring("scripts/build.sh")
        self.assertEqual(ring, 1)
        self.assertEqual(rule, "repo-tooling-or-scripts")

        ring, rule = classify_file_ring("test/auth_test.dart")
        self.assertEqual(ring, 1)
        self.assertEqual(rule, "test-suite-or-fixture")

    def test_ring_2_application_logic(self):
        ring, rule = classify_file_ring("src/auth/service.py")
        self.assertEqual(ring, 2)
        self.assertEqual(rule, "application-logic")

        ring, rule = classify_file_ring("lib/src/components/button.dart")
        self.assertEqual(ring, 2)
        self.assertEqual(rule, "application-logic")

    def test_ring_3_exported_api_and_schemas(self):
        ring, rule = classify_file_ring("lib/my_package.dart")
        self.assertEqual(ring, 3)
        self.assertEqual(rule, "dart-library-entrypoint")

        ring, rule = classify_file_ring("protos/service.proto")
        self.assertEqual(ring, 3)
        self.assertEqual(rule, "schema-or-protocol-contract")

        ring, rule = classify_file_ring("package.json")
        self.assertEqual(ring, 3)
        self.assertEqual(rule, "package-manifest-or-api-surface")

    def test_ring_4_core_engine_and_runtimes(self):
        ring, rule = classify_file_ring("engine/skwasm/core.cc")
        self.assertEqual(ring, 4)
        self.assertEqual(rule, "core-engine-or-runtime")

        ring, rule = classify_file_ring("native/ffi_bridge.c")
        self.assertEqual(ring, 4)
        self.assertEqual(rule, "native-or-ffi-plumbing")

    def test_changeset_highest_ring_wins(self):
        files = [
            "test/auth_test.dart",  # Ring 1
            "src/auth/service.py",  # Ring 2
            "protos/service.proto",  # Ring 3
        ]
        res = classify_ring(files)
        self.assertEqual(res["ring"], 3)
        self.assertEqual(res["review_level"], "panel")
        self.assertEqual(res["flags"], ["--panel"])
        self.assertEqual(res["highest_file"], "protos/service.proto")

    def test_empty_paths_defaults_to_ring_2(self):
        res = classify_ring([])
        self.assertEqual(res["ring"], 2)
        self.assertEqual(res["review_level"], "standard")
        self.assertEqual(res["flags"], [])

    def test_cli_ring_flag(self):
        out = io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stdin", io.StringIO("src/app.py\n.github/ci.yml\n")),
            patch("sys.stderr", io.StringIO()),
        ):
            code = main(["--ring", "-"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["ring"], 2)
        self.assertEqual(data["review_level"], "standard")
        self.assertFalse(data["api_mandate"])
        self.assertIsNone(data["gate_reason"])
        for key in (
            "ring",
            "label",
            "review_level",
            "flags",
            "summary",
            "highest_file",
            "highest_rule",
            "files",
            "api_mandate",
            "gate_reason",
        ):
            self.assertIn(key, data)

    def test_ring_3_volume_gate_boundary_225_vs_226(self):
        files = ["protos/service.proto"]
        at_gate = classify_ring(files, substantive_lines=PANEL_MIN_LINES)
        self.assertEqual(at_gate["ring"], 3)
        self.assertEqual(at_gate["review_level"], "standard")
        self.assertEqual(at_gate["flags"], [])
        self.assertTrue(at_gate["api_mandate"])
        self.assertTrue(at_gate["gate_reason"])

        above_gate = classify_ring(files, substantive_lines=PANEL_MIN_LINES + 1)
        self.assertEqual(above_gate["ring"], 3)
        self.assertEqual(above_gate["review_level"], "panel")
        self.assertEqual(above_gate["flags"], ["--panel"])
        self.assertFalse(above_gate["api_mandate"])
        self.assertIsNone(above_gate["gate_reason"])

    def test_other_rings_keep_levels_under_gate(self):
        ring_4 = classify_ring(["engine/skwasm/core.cc"], substantive_lines=10)
        self.assertEqual(ring_4["ring"], 4)
        self.assertEqual(ring_4["review_level"], "max")
        self.assertEqual(ring_4["flags"], ["--max"])
        self.assertFalse(ring_4["api_mandate"])
        self.assertIsNone(ring_4["gate_reason"])

        ring_0 = classify_ring([".bashrc"], substantive_lines=5)
        self.assertEqual(ring_0["ring"], 0)
        self.assertEqual(ring_0["review_level"], "fast")
        self.assertEqual(ring_0["flags"], ["--fast"])
        self.assertFalse(ring_0["api_mandate"])


def _make_diff_block(path: str, num_lines: int) -> str:
    added = "".join(f"+x{i} = compute({i})\n" for i in range(num_lines))
    return (
        f"diff --git a/{path} b/{path}\n"
        f"index 1111111..2222222 100644\n"
        f"--- a/{path}\n"
        f"+++ b/{path}\n"
        f"@@ -1,0 +1,{num_lines} @@\n"
        f"{added}"
    )


class TestClassifyCombined(unittest.TestCase):
    def setUp(self):
        self.root = Path(tempfile.mkdtemp())

    def tearDown(self):
        shutil.rmtree(self.root)

    def test_focus_dedicated_allowed_when_no_diff_text(self):
        res = classify_combined(["src/service.py"], self.root, None)
        self.assertTrue(res["focus_dedicated_allowed"])
        self.assertEqual(res["ring"]["ring"], 2)

    def test_focus_dedicated_allowed_flips_above_400(self):
        diff_400 = _make_diff_block("src/service.py", FOCUS_MIN_LINES)
        res_400 = classify_combined([], self.root, diff_400)
        self.assertEqual(res_400["substantive"]["substantive_lines"], 400)
        self.assertFalse(res_400["focus_dedicated_allowed"])

        diff_401 = _make_diff_block("src/service.py", FOCUS_MIN_LINES + 1)
        res_401 = classify_combined([], self.root, diff_401)
        self.assertEqual(res_401["substantive"]["substantive_lines"], 401)
        self.assertTrue(res_401["focus_dedicated_allowed"])

    def test_lockfile_heavy_diff_stays_under_gate_and_retains_all_files(self):
        diff_text = (
            _make_diff_block("package.json", 4)
            + _make_diff_block("package-lock.json", 7000)
            + _make_diff_block("src/app.ts", 40)
            + _make_diff_block("SKILL.md", 20)
            + _make_diff_block("docs/guide.rst", 15)
        )
        res = classify_combined([], self.root, diff_text)
        self.assertEqual(res["substantive"]["substantive_lines"], 64)
        self.assertEqual(
            res["substantive"]["excluded_files"],
            {"package-lock.json": "lockfile", "docs/guide.rst": "docs"},
        )
        self.assertEqual(res["ring"]["ring"], 3)
        self.assertEqual(res["ring"]["review_level"], "standard")
        self.assertEqual(res["ring"]["flags"], [])
        self.assertTrue(res["ring"]["api_mandate"])
        self.assertFalse(res["focus_dedicated_allowed"])
        artifact_paths = [a["path"] for a in res["artifacts"]]
        self.assertEqual(
            artifact_paths,
            [
                "package.json",
                "package-lock.json",
                "src/app.ts",
                "SKILL.md",
                "docs/guide.rst",
            ],
        )

    def test_cli_combined_and_diff_file_without_paths(self):
        diff_file = self.root / "pr.diff"
        diff_file.write_text(
            _make_diff_block("lib/public_api.dart", 50)
            + _make_diff_block("README.md", 10),
            encoding="utf-8",
        )
        out = io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", io.StringIO()),
        ):
            code = main(
                ["--root", str(self.root), "--combined", "--diff-file", str(diff_file)]
            )
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["ring"]["ring"], 3)
        self.assertEqual(data["ring"]["review_level"], "standard")
        self.assertTrue(data["ring"]["api_mandate"])
        self.assertEqual(data["substantive"]["substantive_lines"], 60)
        self.assertFalse(data["focus_dedicated_allowed"])
        self.assertEqual(
            [a["path"] for a in data["artifacts"]],
            ["lib/public_api.dart", "README.md"],
        )

    def test_cli_combined_piped_diff_extracts_paths_and_rejects_double_stdin(self):
        diff_payload = _make_diff_block("lib/public_api.dart", 30)
        out = io.StringIO()
        with (
            patch("sys.stdin", io.StringIO(diff_payload)),
            patch("sys.stdout", out),
            patch("sys.stderr", io.StringIO()),
        ):
            code = main(["--root", str(self.root), "--combined", "--diff-file", "-"])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["ring"]["highest_file"], "lib/public_api.dart")
        self.assertEqual(data["substantive"]["substantive_lines"], 30)

        with (
            patch("sys.stdin", io.StringIO(diff_payload)),
            patch("sys.stdout", io.StringIO()),
            patch("sys.stderr", io.StringIO()),
        ):
            err_code = main(
                ["--root", str(self.root), "--combined", "--diff-file", "-", "-"]
            )
        self.assertEqual(err_code, 2)

    def test_cli_ring_with_diff_file_gates_panel(self):
        diff_file = self.root / "pr.diff"
        diff_file.write_text(
            _make_diff_block("protos/service.proto", 100),
            encoding="utf-8",
        )
        out = io.StringIO()
        with (
            patch("sys.stdout", out),
            patch("sys.stderr", io.StringIO()),
        ):
            code = main(["--ring", "--diff-file", str(diff_file)])
        self.assertEqual(code, 0)
        data = json.loads(out.getvalue())
        self.assertEqual(data["ring"], 3)
        self.assertEqual(data["review_level"], "standard")
        self.assertTrue(data["api_mandate"])

    def test_ring_1_and_2_risk_x_volume_escalation(self):
        self.assertEqual(RISK_ESCALATION_MIN_LINES, 350)

        # Mechanical 500-line Ring 2 diff stays standard.
        mech_diff = _make_diff_block("src/service.py", 500)
        mech_res = classify_combined([], self.root, mech_diff)
        self.assertEqual(mech_res["ring"]["ring"], 2)
        self.assertEqual(mech_res["ring"]["review_level"], "standard")
        self.assertEqual(mech_res["ring"]["flags"], [])
        self.assertEqual(mech_res["ring"]["risk_signals"], [])
        self.assertIsNone(mech_res["ring"]["gate_reason"])

        # Boundary: <= 350 lines with risk signal stays standard.
        at_boundary = classify_ring(
            ["src/service.py"],
            substantive_lines=RISK_ESCALATION_MIN_LINES,
            risk_signals=["concurrency-or-locks"],
        )
        self.assertEqual(at_boundary["review_level"], "standard")
        self.assertEqual(at_boundary["flags"], [])
        self.assertEqual(at_boundary["risk_signals"], ["concurrency-or-locks"])
        self.assertIsNone(at_boundary["gate_reason"])

        # Ring 2 > 350 lines with risk signal escalates to --panel.
        risky_ring2_diff = (
            "diff --git a/src/service.py b/src/service.py\n"
            "--- a/src/service.py\n"
            "+++ b/src/service.py\n"
            "@@ -1,0 +1,360 @@\n"
            "+lock = threading.Lock()\n"
            + "".join(f"+x{i} = compute({i})\n" for i in range(359))
        )
        r2 = classify_combined([], self.root, risky_ring2_diff)
        self.assertEqual(r2["ring"]["ring"], 2)
        self.assertEqual(r2["ring"]["review_level"], "panel")
        self.assertEqual(r2["ring"]["flags"], ["--panel"])
        self.assertFalse(r2["ring"]["api_mandate"])
        self.assertEqual(r2["ring"]["risk_signals"], ["concurrency-or-locks"])
        self.assertIn("risk_signals", r2["ring"]["gate_reason"])

        # Ring 1 > 350 lines with risk signal escalates to --panel.
        risky_ring1_diff = (
            "diff --git a/scripts/deploy.py b/scripts/deploy.py\n"
            "--- a/scripts/deploy.py\n"
            "+++ b/scripts/deploy.py\n"
            "@@ -1,0 +1,360 @@\n"
            "+subprocess.run(['deploy'], check=True)\n"
            + "".join(f"+step_{i} = run_step({i})\n" for i in range(359))
        )
        r1 = classify_combined([], self.root, risky_ring1_diff)
        self.assertEqual(r1["ring"]["ring"], 1)
        self.assertEqual(r1["ring"]["review_level"], "panel")
        self.assertEqual(r1["ring"]["flags"], ["--panel"])
        self.assertEqual(r1["ring"]["risk_signals"], ["subprocess-or-ci-permissions"])

    def test_scan_ring_risk_signals_precision_and_all_categories(self):
        # Deleted lines, comments, tests, and markdown prose do not fire signals.
        benign = (
            "diff --git a/src/app.py b/src/app.py\n"
            "--- a/src/app.py\n"
            "+++ b/src/app.py\n"
            "@@ -1,3 +1,3 @@\n"
            "-lock = threading.Lock()\n"
            "+# Mentioning threading.Lock and subprocess.run in a comment\n"
            "+value = compute(1)\n"
            "diff --git a/tests/test_app.py b/tests/test_app.py\n"
            "--- a/tests/test_app.py\n"
            "+++ b/tests/test_app.py\n"
            "@@ -1,0 +1,2 @@\n"
            "+conn = sqlite3.connect(':memory:')\n"
            "+subprocess.run(['echo', 'hi'])\n"
            "diff --git a/docs/notes.md b/docs/notes.md\n"
            "--- a/docs/notes.md\n"
            "+++ b/docs/notes.md\n"
            "@@ -1,0 +1,2 @@\n"
            "+Use CREATE TABLE and jwt.decode with exponential_backoff.\n"
        )
        self.assertEqual(scan_ring_risk_signals(benign), [])

        # All five canonical signal categories fire on production '+' logic lines/paths.
        all_five = (
            "diff --git a/src/auth/tokens.py b/src/auth/tokens.py\n"
            "--- a/src/auth/tokens.py\n"
            "+++ b/src/auth/tokens.py\n"
            "@@ -1,0 +1,5 @@\n"
            "+lock = threading.Lock()\n"
            "+claims = jwt.decode(token)\n"
            "+cur.execute('ALTER TABLE users ADD COLUMN role TEXT')\n"
            "+subprocess.run(['audit'], check=True)\n"
            "+delay = exponential_backoff(attempt)\n"
        )
        self.assertEqual(
            scan_ring_risk_signals(all_five),
            [
                "concurrency-or-locks",
                "auth-or-trust-boundary",
                "schema-or-sql",
                "subprocess-or-ci-permissions",
                "retry-or-state-machine",
            ],
        )

        # CI workflow permissions fire subprocess-or-ci-permissions.
        ci_diff = (
            "diff --git a/.github/workflows/release.yml b/.github/workflows/release.yml\n"
            "--- a/.github/workflows/release.yml\n"
            "+++ b/.github/workflows/release.yml\n"
            "@@ -1,0 +1,3 @@\n"
            "+permissions:\n"
            "+  contents: write\n"
        )
        self.assertEqual(
            scan_ring_risk_signals(ci_diff),
            ["subprocess-or-ci-permissions"],
        )

    def test_nested_sandbox_and_caller_boundary_risk_signals(self):
        nested_sandbox_diff = (
            "diff --git a/typescript/catalogs/shared/sandbox/sandbox.ts "
            "b/typescript/catalogs/shared/sandbox/sandbox.ts\n"
            "--- a/typescript/catalogs/shared/sandbox/sandbox.ts\n"
            "+++ b/typescript/catalogs/shared/sandbox/sandbox.ts\n"
            "@@ -1,0 +1,360 @@\n"
            "+export const ready = true;\n"
            + "".join(f"+const v{i} = step({i});\n" for i in range(359))
        )
        nested_res = classify_combined([], self.root, nested_sandbox_diff)
        self.assertEqual(nested_res["ring"]["ring"], 2)
        self.assertEqual(nested_res["ring"]["review_level"], "panel")
        self.assertEqual(nested_res["ring"]["flags"], ["--panel"])
        self.assertEqual(nested_res["ring"]["risk_signals"], ["auth-or-trust-boundary"])

        boundary_tokens = (
            "const cfg = { allowedCallers: ['app'] };",
            "allowed_callers = ('app',)",
            "const opts = { requiresUserActivation: true };",
            "requires_user_activation = True",
            "iframe.setAttribute('sandbox', 'allow-same-origin');",
            "iframe.setAttribute('sandbox', 'allow-scripts');",
            "window.postMessage(payload, origin);",
            "if (event.origin !== expectedOrigin) return;",
            "check_caller(ctx)",
            "enter_trust_boundary = trust_boundary(req)",
        )
        for token_line in boundary_tokens:
            with self.subTest(token_line=token_line):
                token_diff = (
                    "diff --git a/src/bridge.ts b/src/bridge.ts\n"
                    "--- a/src/bridge.ts\n"
                    "+++ b/src/bridge.ts\n"
                    "@@ -1,0 +1,1 @@\n"
                    f"+{token_line}\n"
                )
                self.assertEqual(
                    scan_ring_risk_signals(token_diff), ["auth-or-trust-boundary"]
                )

        caller_diff = (
            "diff --git a/src/bridge.ts b/src/bridge.ts\n"
            "--- a/src/bridge.ts\n"
            "+++ b/src/bridge.ts\n"
            "@@ -1,0 +1,360 @@\n"
            "+const cfg = { allowedCallers: ['app'], requiresUserActivation: true };\n"
            "+window.postMessage(payload, '*');\n"
            + "".join(f"+const line{i} = compute({i});\n" for i in range(358))
        )
        caller_res = classify_combined([], self.root, caller_diff)
        self.assertEqual(caller_res["ring"]["ring"], 2)
        self.assertEqual(caller_res["ring"]["review_level"], "panel")
        self.assertEqual(caller_res["ring"]["flags"], ["--panel"])
        self.assertEqual(caller_res["ring"]["risk_signals"], ["auth-or-trust-boundary"])

    def test_ring0_scratch_excluded_from_risk_scan(self):
        mixed_diff = (
            _make_diff_block("src/service.py", 360)
            + "diff --git a/sandbox/exp.py b/sandbox/exp.py\n"
            "--- a/sandbox/exp.py\n"
            "+++ b/sandbox/exp.py\n"
            "@@ -1,0 +1,2 @@\n"
            "+window.postMessage(payload, '*')\n"
            "+check_caller(req)\n"
        )
        self.assertEqual(scan_ring_risk_signals(mixed_diff), [])
        res = classify_combined([], self.root, mixed_diff)
        self.assertEqual(res["ring"]["ring"], 2)
        self.assertEqual(res["ring"]["risk_signals"], [])
        self.assertEqual(res["ring"]["review_level"], "standard")
        self.assertEqual(res["ring"]["flags"], [])


if __name__ == "__main__":
    unittest.main()
