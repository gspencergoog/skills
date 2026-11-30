"""Unit tests for prepare_design_context.py."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

_SCRIPTS_DIR = Path(__file__).resolve().parent
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import prepare_design_context as pdc


class PrepareDesignContextTests(unittest.TestCase):
    """Tests mode classification, door signals, link resolution, and code metrics."""

    def test_classify_target_mode_variants(self) -> None:
        """Classifies design-doc, code-architecture, and conformance modes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "spec.md"
            spec.write_text("# Spec\n", encoding="utf-8")
            schema = root / "item.schema.json"
            schema.write_text(
                '{"$schema": "https://json-schema.org/draft/2020-12/schema"}\n',
                encoding="utf-8",
            )
            code_dir = root / "pkg"
            code_dir.mkdir()
            (code_dir / "mod.py").write_text("x = 1\n", encoding="utf-8")

            self.assertEqual(
                pdc.classify_target_mode([spec, schema], None), "design-doc"
            )
            self.assertEqual(
                pdc.classify_target_mode([code_dir], None), "code-architecture"
            )
            self.assertEqual(pdc.classify_target_mode([code_dir], spec), "conformance")

    def test_door_classification_two_way_vs_one_way(self) -> None:
        """Distinguishes reversible internal helpers from one-way door changes."""
        two_way = pdc.classify_door_reversibility(
            "Refactor internal helper loop.", 80, False
        )
        self.assertEqual(two_way.overall, "two-way")
        self.assertEqual(two_way.recommended_flags, [])

        one_way = pdc.classify_door_reversibility(
            "CREATE TABLE orders_v2 and update protobuf wire format.",
            450,
            True,
        )
        self.assertEqual(one_way.overall, "one-way")
        self.assertIn("persisted-schema", one_way.signals)
        self.assertIn("wire-protocol", one_way.signals)
        self.assertIn("public-contract", one_way.signals)
        self.assertIn("large-spec", one_way.signals)
        self.assertEqual(one_way.recommended_flags, ["--panel"])

    def test_external_artifact_file_uri_and_repo_relative_links(self) -> None:
        """Resolves valid file://#L... and repo-relative links in external artifacts."""
        with (
            tempfile.TemporaryDirectory() as repo_tmp,
            tempfile.TemporaryDirectory() as ext_tmp,
        ):
            repo_root = Path(repo_tmp)
            (repo_root / "docs").mkdir()
            target_doc = repo_root / "docs" / "guide.md"
            target_doc.write_text("# Guide\nLine 2\n", encoding="utf-8")

            ext_dir = Path(ext_tmp)
            artifact = ext_dir / "converged_design.md"
            artifact.write_text(
                "# Design\n\n"
                "- **D1 (2026-11-09)**: Chose SQLite WAL.\n\n"
                f"See [guide](file://{target_doc}#L1-L2), "
                "[rel](docs/guide.md), [badrel](docs/no_such_doc.md), "
                "[badanchor](#missing-section), "
                "and [dead](file:///nonexistent/missing.md#L5).\n\n"
                "```mermaid\nflowchart LR\n    A --> B\n```\n",
                encoding="utf-8",
            )
            out_dir = ext_dir / "out"
            ctx = pdc.build_design_context([str(artifact)], repo_root, out_dir)
            self.assertEqual(ctx["mode"], "design-doc")
            self.assertEqual(ctx["markdown"]["mermaid_count"], 1)
            self.assertEqual(len(ctx["markdown"]["settled_decisions"]), 1)
            broken = ctx["markdown"]["broken_links"]
            self.assertEqual(len(broken), 3)
            raw_targets = {b["raw_target"] for b in broken}
            self.assertIn("docs/no_such_doc.md", raw_targets)
            self.assertIn("#missing-section", raw_targets)
            self.assertIn("file:///nonexistent/missing.md#L5", raw_targets)

    def test_large_markdown_splits_chunks(self) -> None:
        """Passes --split-chunks when Markdown input exceeds 500 lines."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            big = root / "big_rfc.md"
            lines = ["# Big RFC\n"] + [
                f"## Section {i}\nBody line {i}.\n" for i in range(260)
            ]
            big.write_text("".join(lines), encoding="utf-8")
            out_dir = root / "scratch"
            ctx = pdc.build_design_context(["big_rfc.md"], root, out_dir)
            self.assertGreaterEqual(len(ctx["markdown"]["chunks"]), 1)
            self.assertTrue((out_dir / "design_context.json").is_file())

    def test_code_architecture_detects_python_import_cycles_and_mocked_tools(
        self,
    ) -> None:
        """Detects Python import cycles and handles missing optional tools gracefully."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            pkg = root / "modpkg"
            pkg.mkdir()
            (pkg / "alpha.py").write_text(
                "import modpkg.beta\n\ndef f():\n    return 1\n", encoding="utf-8"
            )
            (pkg / "beta.py").write_text(
                "from modpkg import alpha\n\ndef g():\n    return 2\n", encoding="utf-8"
            )
            (pkg / "test_alpha.py").write_text(
                "def test_x():\n    assert True\n", encoding="utf-8"
            )
            (pkg / "package.json").write_text('{"name": "demo"}\n', encoding="utf-8")

            fake_cc = {
                "files": [
                    {
                        "file": "modpkg/alpha.py",
                        "functions": [{"name": "f", "score": 19, "line": 3}],
                    }
                ]
            }
            with (
                mock.patch("shutil.which", return_value=None),
                mock.patch.object(
                    pdc, "_probe_packrat_hotspots", return_value=([], "", False)
                ),
                mock.patch("subprocess.run") as run_mock,
            ):
                run_mock.return_value = subprocess.CompletedProcess(
                    args=[], returncode=0, stdout=json.dumps(fake_cc), stderr=""
                )
                ctx = pdc.build_design_context(["modpkg"], root, root / "out")

            self.assertEqual(ctx["mode"], "code-architecture")
            self.assertEqual(ctx["door_classification"]["overall"], "one-way")
            self.assertEqual(len(ctx["code_metrics"]["dependency_cycles"]), 1)
            self.assertEqual(
                ctx["code_metrics"]["high_complexity_functions"][0]["score"], 19
            )
            self.assertIn("sem", ctx["code_metrics"]["skipped_probes"])

    def test_conformance_mode_and_cli_main_exit_codes(self) -> None:
        """Runs CLI main() in conformance mode and exits 2 on missing paths."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "spec.md"
            spec.write_text(
                "# Governing Spec\nMust hold invariant.\n", encoding="utf-8"
            )
            src = root / "impl.py"
            src.write_text("def run():\n    return True\n", encoding="utf-8")
            out_dir = root / "ctx"

            rc_ok = pdc.main(
                [
                    "--root",
                    str(root),
                    "--output-dir",
                    str(out_dir),
                    "--against",
                    "spec.md",
                    "impl.py",
                ]
            )
            self.assertEqual(rc_ok, 0)
            saved = json.loads(
                (out_dir / "design_context.json").read_text(encoding="utf-8")
            )
            self.assertEqual(saved["mode"], "conformance")

            rc_missing_target = pdc.main(
                ["--root", str(root), "--output-dir", str(out_dir), "nope.py"]
            )
            self.assertEqual(rc_missing_target, 2)
            rc_missing_spec = pdc.main(
                [
                    "--root",
                    str(root),
                    "--output-dir",
                    str(out_dir),
                    "--against",
                    "nope.md",
                    "impl.py",
                ]
            )
            self.assertEqual(rc_missing_spec, 2)
            rc_bad_args = pdc.main([])
            self.assertEqual(rc_bad_args, 2)

    def test_count_substantive_lines_diff_weight_rules(self) -> None:
        """Pins substantive line weights for tests, lockfiles, yaml, schemas, and Markdown."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            tests_dir = root / "tests"
            tests_dir.mkdir()
            test_file = tests_dir / "test_x.py"
            test_file.write_text(
                "# comment line\n"
                "import os\n\n"
                + "".join(f"x_{i} = {i}\n" for i in range(8)),
                encoding="utf-8",
            )
            lockfile = root / "package-lock.json"
            lockfile.write_text('{"name": "pkg", "lockfileVersion": 3}\n', encoding="utf-8")
            yaml_file = root / "config.yaml"
            yaml_file.write_text("key: value\nother: 2\n", encoding="utf-8")
            schema_file = root / "contract.schema.json"
            schema_file.write_text(
                "\n".join(f'  "field_{i}": "string"' for i in range(10)) + "\n\n",
                encoding="utf-8",
            )
            md_file = root / "notes.md"
            md_file.write_text(
                "# Heading\n\n- bullet one\n- bullet two\n\nParagraph text.\n",
                encoding="utf-8",
            )

            self.assertEqual(pdc.count_substantive_lines([test_file], root), 2)
            self.assertEqual(pdc.count_substantive_lines([lockfile], root), 0)
            self.assertEqual(pdc.count_substantive_lines([yaml_file], root), 0)
            self.assertEqual(pdc.count_substantive_lines([schema_file], root), 10)
            self.assertEqual(pdc.count_substantive_lines([md_file], root), 4)

    def test_extract_deferred_decisions_and_assumed_defaults_skips_fences(self) -> None:
        """Extracts deferred decisions and inline assumed tags while ignoring code fences."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "spec.md"
            spec.write_text(
                "# Feature Design\n\n"
                "Retry timeout is 5s [assumed: say otherwise].\n"
                "Payload size caps at 1 MB [assumed].\n\n"
                "## Deferred Decisions\n"
                "- Exact retry backoff multiplier left to /plan.\n"
                "1. Log format wording for debug mode.\n\n"
                "## Next Section\n"
                "- This bullet belongs to Next Section.\n\n"
                "### Deferred Decisions\n"
                "- Sub-section deferred item.\n\n"
                "## Higher Heading\n"
                "- Bullet after higher heading should not leak.\n\n"
                "```markdown\n"
                "## Deferred Decisions\n"
                "- Fenced bullet should be ignored.\n"
                "Cache TTL is 60s [assumed: say otherwise].\n"
                "```\n\n"
                "~~~\n"
                "### Deferred Decisions\n"
                "- Tilde-fenced bullet should also be ignored.\n"
                "Tilde line [assumed].\n"
                "~~~\n",
                encoding="utf-8",
            )
            out_dir = root / "out"
            ctx = pdc.build_design_context(["spec.md"], root, out_dir)
            md = ctx["markdown"]
            self.assertEqual(
                md["deferred_decisions"],
                [
                    "Exact retry backoff multiplier left to /plan.",
                    "Log format wording for debug mode.",
                    "Sub-section deferred item.",
                ],
            )
            self.assertEqual(
                md["assumed_defaults"],
                [
                    "Retry timeout is 5s [assumed: say otherwise].",
                    "Payload size caps at 1 MB [assumed].",
                ],
            )

            empty = pdc.stage_design_markdown([], root, root / "empty_out")
            self.assertEqual(empty["deferred_decisions"], [])
            self.assertEqual(empty["assumed_defaults"], [])

    def test_design_doc_probes_linked_code_files_without_input_cap(self) -> None:
        """Probes all linked in-repo code files, ignores external links, sorts and caps output."""
        with (
            tempfile.TemporaryDirectory() as repo_tmp,
            tempfile.TemporaryDirectory() as ext_tmp,
        ):
            repo_root = Path(repo_tmp)
            pkg = repo_root / "pkg"
            pkg.mkdir()
            skip_dir = repo_root / "node_modules"
            skip_dir.mkdir()
            (skip_dir / "ignored.py").write_text("x = 1\n", encoding="utf-8")

            ext_dir = Path(ext_tmp)
            ext_py = ext_dir / "outside.py"
            ext_py.write_text("y = 2\n", encoding="utf-8")

            # Create 35 in-repo Python files (exceeding the old 30-file cap), with a cycle.
            (pkg / "m00.py").write_text("import pkg.m01\n", encoding="utf-8")
            (pkg / "m01.py").write_text("import pkg.m00\n", encoding="utf-8")
            for idx in range(2, 35):
                (pkg / f"m{idx:02d}.py").write_text(
                    f"def fn_{idx}():\n    return {idx}\n", encoding="utf-8"
                )

            link_lines = [
                f"- [m00](file://{pkg / 'm00.py'}#L1-L5)",
                "- [m00 dup](pkg/m00.py#L2)",
                "- [skip](node_modules/ignored.py)",
                f"- [outside file uri](file://{ext_py})",
                f"- [outside rel](../{ext_dir.name}/outside.py)",
            ]
            for idx in range(1, 35):
                link_lines.append(f"- [m{idx:02d}](pkg/m{idx:02d}.py)")

            spec = ext_dir / "feature_design.md"
            spec.write_text(
                "# Feature Spec\n\n" + "\n".join(link_lines) + "\n", encoding="utf-8"
            )

            # Build 25 synthetic hotspots using cognitive_complexity.py's "line_number" key.
            fake_cc = {
                "files": [
                    {
                        "path": f"pkg/m{idx:02d}.py",
                        "functions": [
                            {
                                "name": f"fn_{idx}",
                                "complexity": 16 + idx,
                                "line_number": 100 + idx,
                            }
                        ],
                    }
                    for idx in range(25)
                ]
            }
            seen_cc_targets: list[str] = []
            seen_pk_files: list[Path] = []

            def fake_packrat(
                files: list[Path], root: Path
            ) -> tuple[list[dict[str, object]], str, bool]:
                seen_pk_files.extend(files)
                return [{"path": "pkg/m00.py", "commits": 12}], "", True

            real_run = subprocess.run

            def selective_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                if any("cognitive_complexity.py" in str(arg) for arg in cmd):
                    t_idx = cmd.index("15") + 1
                    seen_cc_targets.extend(cmd[t_idx:])
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=1, stdout=json.dumps(fake_cc), stderr=""
                    )
                return real_run(cmd, **kwargs)  # type: ignore[arg-type]

            with (
                mock.patch.object(pdc, "_probe_packrat_hotspots", side_effect=fake_packrat),
                mock.patch("subprocess.run", side_effect=selective_run),
            ):
                ctx = pdc.build_design_context([str(spec)], repo_root, ext_dir / "out")

            cm = ctx["code_metrics"]
            self.assertEqual(cm["file_count"], 35)
            self.assertEqual(len(seen_cc_targets), 35)
            self.assertEqual(len(seen_pk_files), 35)
            self.assertEqual(len(cm["dependency_cycles"]), 1)
            self.assertIn("cognitive-complexity", cm["tools_used"])
            self.assertIn("packrat", cm["tools_used"])
            hotspots = cm["high_complexity_functions"]
            self.assertEqual(len(hotspots), pdc.MAX_COMPLEXITY_HOTSPOTS)
            # Highest score first (16 + 24 = 40) with line populated from line_number.
            self.assertEqual(hotspots[0]["score"], 40)
            self.assertEqual(hotspots[0]["line"], 124)
            self.assertEqual(hotspots[-1]["score"], 21)

    def test_design_doc_with_no_linked_code_omits_skipped_probes(self) -> None:
        """Prose-only specs with no linked code files report empty tools_used and skipped_probes."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "notes.md"
            spec.write_text("# Internal Notes\n\nSimple refactor.\n", encoding="utf-8")
            ctx = pdc.build_design_context(["notes.md"], root, root / "out")
            cm = ctx["code_metrics"]
            self.assertEqual(cm["file_count"], 0)
            self.assertEqual(cm["tools_used"], [])
            self.assertEqual(cm["skipped_probes"], [])

    def test_cognitive_complexity_batch_parse_error_bisect_fallback(self) -> None:
        """Bisects rc=2 batch parse failures to keep valid hotspots within call budget."""
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            files = []
            for name in ("good_a.py", "broken.py", "good_b.py", "good_c.py"):
                p = root / name
                p.write_text("def f():\n    return 1\n", encoding="utf-8")
                files.append(p)

            call_count = 0

            def fake_run(cmd: list[str], **kwargs: object) -> subprocess.CompletedProcess[str]:
                nonlocal call_count
                call_count += 1
                t_idx = cmd.index("15") + 1
                batch = cmd[t_idx:]
                if any(path.endswith("broken.py") for path in batch):
                    return subprocess.CompletedProcess(
                        args=cmd, returncode=2, stdout="", stderr="Syntax error"
                    )
                payload = {
                    "files": [
                        {
                            "path": path,
                            "functions": [
                                {
                                    "name": Path(path).stem,
                                    "complexity": 20,
                                    "line_number": 7,
                                }
                            ],
                        }
                        for path in batch
                    ]
                }
                return subprocess.CompletedProcess(
                    args=cmd, returncode=1, stdout=json.dumps(payload), stderr=""
                )

            with mock.patch("subprocess.run", side_effect=fake_run):
                hotspots, ran = pdc._probe_cognitive_complexity(files, root)

            self.assertTrue(ran)
            self.assertEqual(
                sorted(h["function"] for h in hotspots),
                ["good_a", "good_b", "good_c"],
            )
            self.assertTrue(all(h["line"] == 7 for h in hotspots))
            self.assertLessEqual(call_count, pdc.MAX_CC_BISECT_CALLS + 1)

    def test_door_classification_ignores_fences_and_non_goals(self) -> None:
        """Ignores fences, Non-Goals/Anti-Goals/Deferred sections, and incidental mentions."""
        doc = (
            "# Internal Skill Refinement\n\n"
            "Classify `sandbox/` directory files and render a JSON schema preview.\n\n"
            "```sql\n"
            "CREATE TABLE ignored_example (id INT);\n"
            "```\n\n"
            "## Explicit Non-Goals\n"
            "- Changing authentication or protobuf wire format.\n\n"
            "### Anti-Goals\n"
            "- Introducing a postgres database.\n\n"
            "## Deferred Decisions\n"
            "- Multi-repo package split.\n\n"
            "## Summary\n"
            "Keep changes reversible inside one repository.\n"
        )
        res = pdc.classify_door_reversibility(doc, 120, False)
        self.assertEqual(res.overall, "two-way")
        self.assertEqual(res.signals, [])

        # Heading-level exit re-enables door scanning for subsequent normative sections.
        doc_with_real_contract = (
            doc + "\n## Storage Migration\nAdd CREATE TABLE audit_events.\n"
        )
        res_contract = pdc.classify_door_reversibility(doc_with_real_contract, 140, False)
        self.assertEqual(res_contract.overall, "one-way")
        self.assertIn("persisted-schema", res_contract.signals)

        # Conformance mode: trailing ## Non-Goals in spec must not silence code file signals.
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            spec = root / "spec.md"
            spec.write_text(
                "# Spec\n\n## Non-Goals\n- Nothing persisted.\n", encoding="utf-8"
            )
            code = root / "store.py"
            code.write_text(
                'SQL = "CREATE TABLE sessions (id TEXT PRIMARY KEY)"\n',
                encoding="utf-8",
            )
            ctx = pdc.build_design_context(["store.py"], root, root / "out", against_spec=spec)
            self.assertEqual(ctx["mode"], "conformance")
            self.assertEqual(ctx["door_classification"]["overall"], "one-way")
            self.assertIn("persisted-schema", ctx["door_classification"]["signals"])


if __name__ == "__main__":
    unittest.main()
