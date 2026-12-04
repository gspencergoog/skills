"""Unit tests for lint_review.py."""

import contextlib
import difflib
import importlib.util
import io
import json
import os
import pathlib
import sys
import tempfile
import unittest

_SCRIPTS_DIR = pathlib.Path(__file__).resolve().parent
_CONTEXT_INDEXER_SCRIPTS = _SCRIPTS_DIR.parents[1] / "context-indexer" / "scripts"
for _p in map(str, (_SCRIPTS_DIR, _CONTEXT_INDEXER_SCRIPTS)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import stage_diffs
from lint_review import _FIX_HINTS, check_report, main, parse_report

CLEAN_REPORT = """\
## Summary
Reviewed 2 files. Citation audit: 1 checked, 0 dropped. Flags: `--verify`.

## Changed Files Summary
- `split_diff.py`: Updated `_fits_limits` to measure UTF-8 bytes.

## Review Comments (Ordered by Severity)

### H1. `_fits_limits` measures code points instead of UTF-8 bytes
- **File**: `split_diff.py`
- **Line**: `50`
- **Severity**: `high`
- **Evidence**: `Executed` — `python3 -m unittest` — chunk reached 48,120 bytes
- **Body**: `len(text)` counts characters rather than UTF-8 bytes.
- **Why**: Multibyte diffs exceed `view_file`'s 46,080-byte read cap and truncate.
- **Suggestion**:
```python
return _byte_len(text) <= max_bytes and _line_count(text) <= max_lines
```

### M1. Weak assertion in multibyte boundary test
- **File**: `test_split_diff.py`
- **Line**: `354`
- **Severity**: `medium`
- **Evidence**: Read — `self.assertIsInstance(chunks, list)` (`test_split_diff.py:354`)
- **Body**: The test checks only the return type.
- **Why**: Regressions in byte-limit splitting pass the test suite unnoticed.
- **Suggestion**: Assert `len(chunks) == 2` and check each chunk's byte size.

## Questions

### Q1. Can `split_diff_grouped` receive surrogate-escaped text on stdin?
- **File**: `split_diff.py`
- **Line**: `41`
- **Evidence**: `Speculation` — `sys.stdin.read()` uses the locale encoding
- **Why**: If binary diffs contain non-UTF-8 bytes, `encode("utf-8")` raises `UnicodeEncodeError` (`medium`).
- **To settle**: Check how `git diff` binary paths are piped into `split_diff.py` in `SKILL.md`.

## Checked and Found Clean
- Line-count splitting boundary in `_fits_limits`: `Read` — `_line_count(text) <= max_lines` unchanged at `split_diff.py:50`
- Manifest total byte count: `Read` — `split_diff.py:161` still calls `_byte_len(diff_content)`

## Recommendations
- Restore `_byte_len(text)` in `_fits_limits`.
"""


class TestLintReview(unittest.TestCase):
    """Tests for parse_report, check_report, and CLI exit codes."""

    def test_clean_report_passes(self):
        report = parse_report(CLEAN_REPORT)
        self.assertEqual(len(report.findings), 2)
        self.assertEqual(len(report.questions), 1)
        self.assertEqual(len(report.clean_lines), 2)
        self.assertEqual(check_report(report), [])

    def test_document_finding_with_category_passes(self):
        doc_report = """\
## Review Comments (Ordered by Severity)
### C1. Contradictory retry limits
- **File**: `spec.md`
- **Line**: `42`
- **Severity**: `critical`
- **Category**: `inconsistency`
- **Evidence**: `Read` — "MUST retry 3 times" (`spec.md:42`) vs "MUST NOT retry" (`spec.md:108`)
- **Body**: Section 2 and Section 5 contradict on retry behavior.
- **Why**: Two compliant implementations will not interoperate on transient errors.
- **Suggestion**: Remove the prohibition in Section 5.
"""
        self.assertEqual(check_report(parse_report(doc_report)), [])

    def test_empty_findings_with_clean_section_passes(self):
        empty_report = """\
## Summary
No defects found.

## Review Comments (Ordered by Severity)
None.

## Checked and Found Clean
- Off-by-one in chunk splitter: `Executed` — `python3 -m unittest` passed 53 tests
"""
        self.assertEqual(check_report(parse_report(empty_report)), [])

    def test_unparsed_review_comments_fails(self):
        bad = """\
## Review Comments (Ordered by Severity)
- **File**: `foo.py`
- **Severity**: `high`
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("review-comments-unparsed", rules)

    def test_ids_sequential_and_order_fails(self):
        bad = """\
## Review Comments (Ordered by Severity)
### M1. First medium
- **Severity**: `medium`
- **Evidence**: `Read` — `foo.py:1`
- **Why**: Breaks callers.

### H2. High after medium and skipping H1
- **Severity**: `high`
- **Evidence**: `Read` — `foo.py:2`
- **Why**: Corrupts state.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertEqual(rules.count("ids-sequential"), 2)

    def test_severity_matches_id_fails(self):
        bad = """\
## Review Comments (Ordered by Severity)
### H1. Mismatched severity
- **Severity**: `low`
- **Evidence**: `Read` — `foo.py:1`
- **Why**: Minor issue.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("severity-matches-id", rules)

    def test_evidence_required_and_recalled_and_cap(self):
        bad = """\
## Review Comments (Ordered by Severity)
### C1. Speculative critical
- **Severity**: `critical`
- **Evidence**: `Speculation` — might fail under load
- **Why**: Service outage.

### H1. Recalled high
- **Severity**: `high`
- **Evidence**: `Recalled` — docs say this is unsafe
- **Why**: Crash on startup.

### M1. Missing tier
- **Severity**: `medium`
- **Evidence**: some quote without a tier
- **Why**: Wrong return value.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("severity-cap", rules)
        self.assertIn("evidence-recalled", rules)
        self.assertIn("evidence-required", rules)

    def test_why_required_fails(self):
        bad = """\
## Review Comments (Ordered by Severity)
### L1. No why field
- **Severity**: `low`
- **Evidence**: `Read` — `foo.py:1`
- **Body**: Unused variable.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("why-required", rules)

    def test_question_fields_and_max_3(self):
        questions = "\n".join(
            f"""\
### Q{i}. Question {i}?
- **Evidence**: `Speculation` — unchecked
- **Why**: Could fail.
- **To settle**: Read `bar.py`."""
            for i in range(1, 5)
        )
        bad = f"## Questions\n{questions}\n"
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("question-fields", rules)

        missing_settle = """\
## Questions
### Q1. Missing settle?
- **Evidence**: `Speculation` — unchecked
- **Why**: Could fail.
"""
        rules2 = [v.rule for v in check_report(parse_report(missing_settle))]
        self.assertIn("question-fields", rules2)

    def test_clean_line_tier_and_max_10(self):
        lines = "\n".join(f"- Hypothesis {i}: `Read` — `foo.py:{i}`" for i in range(11))
        bad = f"## Checked and Found Clean\n{lines}\n- Untiered line without proof\n"
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("clean-max-10", rules)
        self.assertIn("clean-line-tier", rules)

    def test_verified_removed_fails(self):
        bad = CLEAN_REPORT + "\n- **Verified**: `pytest` — passed\n"
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("verified-removed", rules)

    def test_main_exit_codes(self):
        self.assertEqual(main([]), 2)
        self.assertEqual(main(["/nonexistent/review_results.md"]), 2)
        with tempfile.TemporaryDirectory() as tmp:
            clean_path = pathlib.Path(tmp) / "clean.md"
            clean_path.write_text(CLEAN_REPORT, encoding="utf-8")
            self.assertEqual(main([str(clean_path)]), 0)

            bad_path = pathlib.Path(tmp) / "bad.md"
            bad_path.write_text(
                "## Review Comments\nSome unparsed text\n", encoding="utf-8"
            )
            self.assertEqual(main([str(bad_path)]), 1)

    def test_export_json_valid_report(self):
        with tempfile.TemporaryDirectory() as tmp:
            clean_path = pathlib.Path(tmp) / "clean.md"
            clean_path.write_text(CLEAN_REPORT, encoding="utf-8")
            json_path = pathlib.Path(tmp) / "output.json"

            exit_code = main([str(clean_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 0)
            self.assertTrue(json_path.is_file())

            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data["review_summary"]["verdict"], "REQUEST_CHANGES")
            self.assertEqual(len(data["findings"]), 2)

            h1 = data["findings"][0]
            self.assertEqual(h1["id"], "H1")
            self.assertEqual(h1["severity"], "high")
            self.assertEqual(h1["file_path"], "split_diff.py")
            self.assertEqual(h1["line_start"], 50)
            self.assertEqual(h1["line_end"], 50)
            self.assertEqual(h1["evidence_tier"], "Executed")
            self.assertIn("48,120 bytes", h1["evidence_detail"])
            self.assertEqual(
                h1["description"],
                "`_fits_limits` measures code points instead of UTF-8 bytes",
            )
            self.assertIn("Multibyte diffs exceed", h1["why"])
            self.assertIn("return _byte_len(text) <= max_bytes", h1["suggestion"])
            h1_visible, _, h1_fold = h1["draft_comment"].partition("\n\n<details>")
            self.assertIn(
                "`len(text)` counts characters rather than UTF-8 bytes. "
                "Multibyte diffs exceed `view_file`'s 46,080-byte read cap and truncate.",
                h1_visible,
            )
            self.assertNotIn("**Impact**:", h1_visible)
            self.assertIn(f"**Impact**: {h1['why']}", h1_fold)
            self.assertIn("```suggestion", h1_visible)

            self.assertEqual(len(data["questions"]), 1)
            q1 = data["questions"][0]
            self.assertEqual(q1["id"], "Q1")
            self.assertEqual(q1["severity"], "question")
            self.assertEqual(q1["file_path"], "split_diff.py")
            self.assertEqual(q1["line_start"], 41)
            self.assertEqual(q1["line_end"], 41)
            self.assertEqual(q1["evidence_tier"], "Speculation")
            self.assertIn("Check how `git diff`", q1["to_settle"])
            visible, _, fold = q1["draft_comment"].partition("\n\n<details>")
            self.assertEqual(
                visible,
                "Can `split_diff_grouped` receive surrogate-escaped text on stdin? "
                'If binary diffs contain non-UTF-8 bytes, `encode("utf-8")` raises `UnicodeEncodeError`.',
            )
            self.assertNotIn("**Question**", q1["draft_comment"])
            self.assertNotIn("**Impact**:", visible)
            self.assertNotIn("**Evidence**", visible)
            self.assertIn(
                '**Impact**: If binary diffs contain non-UTF-8 bytes, `encode("utf-8")` raises `UnicodeEncodeError`.',
                fold,
            )
            self.assertIn("**Evidence** (`Speculation`)", fold)
            self.assertIn("**To settle**: Check how `git diff`", fold)
            self.assertTrue(q1["draft_comment"].endswith("</details>"))

            self.assertEqual(len(data["review_summary"]["checked_clean"]), 2)

    def test_export_json_invalid_report_does_not_write_file(self):
        with tempfile.TemporaryDirectory() as tmp:
            bad_path = pathlib.Path(tmp) / "bad.md"
            bad_path.write_text(
                "## Review Comments\nSome unparsed text\n", encoding="utf-8"
            )
            json_path = pathlib.Path(tmp) / "output.json"

            exit_code = main([str(bad_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 1)
            self.assertFalse(json_path.exists())

    def test_export_json_preserves_indentation(self):
        report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Indented suggestion
- **File**: `example.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - file inspection
- **Body**: Nested block needs indentation.
- **Why**: Broken syntax.
- **Suggestion**:
```suggestion
        if not items:
            return []
```
"""
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = pathlib.Path(tmp) / "report.md"
            doc_path.write_text(report_text, encoding="utf-8")
            json_path = pathlib.Path(tmp) / "output.json"
            exit_code = main([str(doc_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 0)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            sugg = data["findings"][0]["draft_comment"]
            self.assertIn(
                "```suggestion\n        if not items:\n            return []\n```", sugg
            )

    def test_export_json_overview_strips_internal_process_lines(self):
        report_text = """\
## Summary
Changes look solid.
Citation audit: 4 checked, 0 dropped. Flags: `--max --claude`.
`--verify` limited to tier 1: PR author is not a repo collaborator.
1 disputed (1 withdrawn, 0 upheld).

## Review Comments (Ordered by Severity)

### L1. Minor typo
- **File**: `doc.md`
- **Line**: `1`
- **Severity**: `low`
- **Evidence**: `Read` - typo in title
- **Body**: Fix typo.
- **Why**: Better readability.
- **Suggestion**: Fix word.
"""
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = pathlib.Path(tmp) / "report.md"
            doc_path.write_text(report_text, encoding="utf-8")
            json_path = pathlib.Path(tmp) / "output.json"
            exit_code = main([str(doc_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 0)
            data = json.loads(json_path.read_text(encoding="utf-8"))
            self.assertEqual(data["review_summary"]["overview"], "Changes look solid.")
            self.assertEqual(data["review_summary"]["citation_audit"]["checked"], 4)
            self.assertEqual(data["review_summary"]["flags"], ["--max", "--claude"])

    def test_parse_verdict_word_boundaries(self):
        from lint_review import Finding, _parse_verdict

        # Contains 'already' (should not match 'ready') and 'no critical blockers'
        text = "These changes are already tested. There are no critical blockers in the implementation."
        # No high/critical findings -> should fall back to COMMENT because there is a medium finding
        findings = [Finding(id="M1", severity="medium", fields={}, line=10)]
        self.assertEqual(_parse_verdict(text, findings), "COMMENT")

        # Explicit verdict label
        text_ready = "Review complete. Verdict: Ready for merge."
        self.assertEqual(_parse_verdict(text_ready, findings), "APPROVE")

        text_blocker = "Review complete. Verdict: Critical blockers present."
        self.assertEqual(_parse_verdict(text_blocker, []), "REQUEST_CHANGES")

    def test_export_json_preserves_lead_in_text_before_fence(self):
        report_text = """\
## Summary
Verdict: Ready.

## Review Comments (Ordered by Severity)

### M1. Helper function
- **File**: `helper.py`
- **Line**: `15`
- **Severity**: `medium`
- **Evidence**: `Read` - missing helper
- **Body**: Extract helper.
- **Why**: Redundant code.
- **Suggestion**: Replace with the following helper:
```python
def helper():
    return 42
```
"""
        data = self._export(report_text)
        comment = data["findings"][0]["draft_comment"]
        # Lead-in text precedes the block and does not remove committability.
        self.assertIn(
            "Replace with the following helper:\n\n```suggestion\ndef helper():\n    return 42\n```",
            comment,
        )

    def _export(self, report_text: str) -> dict:
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = pathlib.Path(tmp) / "report.md"
            doc_path.write_text(report_text, encoding="utf-8")
            json_path = pathlib.Path(tmp) / "output.json"
            exit_code = main([str(doc_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 0)
            return json.loads(json_path.read_text(encoding="utf-8"))

    @staticmethod
    def _finding_report(suggestion_block: str) -> str:
        return f"""\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Example finding
- **File**: `example.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - file inspection
- **Body**: Something is off.
- **Why**: It breaks.
- **Suggestion**:{suggestion_block}
"""

    def test_export_json_indented_fence_keeps_relative_indentation(self):
        # Fence opener at 4 spaces; body has a line shallower than the fence
        # and a line deeper than it. Relative nesting must survive.
        report_text = self._finding_report(
            "\n    ```suggestion\n  if x:\n          y()\n    ```"
        )
        data = self._export(report_text)
        self.assertEqual(data["findings"][0]["suggestion"], "if x:\n      y()")

    def test_export_json_bare_fence_becomes_suggestion(self):
        report_text = self._finding_report("\n```\nx = compute()\n```")
        data = self._export(report_text)
        self.assertIn(
            "```suggestion\nx = compute()\n```", data["findings"][0]["draft_comment"]
        )

    def test_export_json_bare_fence_with_lead_in_becomes_suggestion(self):
        report_text = self._finding_report(
            " Use this instead:\n```\nif not items:\n    return []\n```"
        )
        data = self._export(report_text)
        self.assertIn(
            "Use this instead:\n\n```suggestion\nif not items:\n    return []\n```",
            data["findings"][0]["draft_comment"],
        )

    def test_export_json_diff_fence_is_not_committable(self):
        report_text = self._finding_report(
            "\n```diff\n-    send()\n+    await send()\n```"
        )
        data = self._export(report_text)
        comment = data["findings"][0]["draft_comment"]
        self.assertIn("```diff\n-    send()\n+    await send()\n```", comment)
        self.assertNotIn("```suggestion", comment)

    def test_second_fence_under_suggestion_fails_lint(self):
        # "Replace X with Y": the exporter cannot tell X from Y, so lint
        # fails and the orchestrator rewrites the Suggestion as one block.
        report_text = self._finding_report(
            "\n```python\nold_call()\n```\nwith:\n```python\nnew_call()\n```"
        )
        with tempfile.TemporaryDirectory() as tmp:
            doc_path = pathlib.Path(tmp) / "report.md"
            doc_path.write_text(report_text, encoding="utf-8")
            json_path = pathlib.Path(tmp) / "output.json"
            exit_code = main([str(doc_path), "--export-json", str(json_path)])
            self.assertEqual(exit_code, 1)
            self.assertFalse(json_path.exists())
        report = parse_report(report_text)
        rules = {v.rule for v in check_report(report)}
        self.assertIn("suggestion-single-fence", rules)

    def test_export_json_prose_suggestion_is_not_fenced(self):
        report_text = self._finding_report(
            " Return the error to the caller instead of logging it."
        )
        data = self._export(report_text)
        comment = data["findings"][0]["draft_comment"]
        self.assertNotIn("```suggestion", comment)
        self.assertIn("Return the error to the caller instead of logging it.", comment)

    def test_clean_overview_keeps_prose_and_strips_process_sentences(self):
        from lint_review import _clean_overview

        cases = {
            # "Flags:" inside prose is not a process sentence; the closing
            # Verdict label is a process label and is stripped.
            "Adds CLI parsing. New Flags: `--dry-run` and `--json` are wired into argparse. "
            "Verdict: Minor Revisions Needed.": "Adds CLI parsing. New Flags: `--dry-run` and `--json` are wired into argparse.",
            # Nested parentheses inside the citation audit parenthetical.
            "Refactors the parser. Citation audit: 3 checked, 1 dropped (H2 cited `parse()` "
            "which does not exist). Flags: `--max`.": "Refactors the parser.",
            # Prose after the flags sentence survives; Verdict is stripped.
            "Verdict: Ready. Flags: `--claude`. The remaining risk is the untested retry path.": "The remaining risk is the untested retry path.",
            # "none required" variant is stripped.
            "Looks good. Citation audit: none required (no critical or high findings).": "Looks good.",
            # Two paragraphs are preserved as two paragraphs.
            "First paragraph.\n\nSecond paragraph. Flags: `--fast`.": "First paragraph.\n\nSecond paragraph.",
            # One backtick span per flag, comma separated.
            "Refactors X. Flags: `--json`, `--verify`.": "Refactors X.",
            # One backtick span per flag, space separated.
            "Refactors X. Flags: `--json` `--verify`.": "Refactors X.",
            # Trailing parenthetical after the flag list.
            "Refactors X. Flags: `--fast` (`--claude` ignored).": "Refactors X.",
            # Prose after the trust-limit sentence survives.
            "Refactors X. `--verify` limited to tier 1: PR author is not a repo collaborator. "
            "The retry path remains untested.": "Refactors X. The retry path remains untested.",
            # A paragraph that starts with a process sentence keeps its prose
            # as its own paragraph.
            "First paragraph.\n\nCitation audit: 3 checked, 0 dropped. Second paragraph prose.": "First paragraph.\n\nSecond paragraph prose.",
            # A paragraph that is only process text disappears entirely.
            "First paragraph.\n\nFlags: `--max`.\n\nThird paragraph.": "First paragraph.\n\nThird paragraph.",
            # Ring Classification and Review Level banners are stripped.
            "🛡️ Ring Classification: Ring 3 (Shared Libraries & Public Contracts) -> Review Level: Panel (`--panel`)\n\n"
            "Updates the generator.\n\n"
            "Pre-Execution Security Gate: `SAFE_FOR_LOCAL_EXECUTION`.": "Updates the generator.",
            "🛡️ Review Level: Fast (`--fast` specified, ring evaluation skipped)\n\n"
            "Minor doc fix.": "Minor doc fix.",
            # Exact user repro with Ring 3, file:// links, Citation audit, Flags, and Pre-Execution Security Gate.
            "🛡️ Ring Classification: Ring 3 (Shared Libraries & Public Contracts) -> Review Level: Panel (`--panel`)\n\n"
            "This change fixes [#3485](https://github.com/octo-org/widgets/issues/3485) by updating "
            "[`prepareRef`](file:///tmp/pr-review-bfp9czs1/typescript/core/web_core/scripts/zod-generator-core.mjs#L245-L295) "
            "in [zod-generator-core.mjs](file:///tmp/pr-review-bfp9czs1/typescript/core/web_core/scripts/zod-generator-core.mjs#L185-L234).\n\n"
            "Citation audit: 2 checked, 0 dropped (`M2` from Lane A was filtered out). "
            "Flags: `--panel` (Ring 3 auto-scaled). Pre-Execution Security Gate: `SAFE_FOR_LOCAL_EXECUTION`.\n\n"
            "Verdict: Ready": "This change fixes [#3485](https://github.com/octo-org/widgets/issues/3485) by updating "
            "`prepareRef` in `zod-generator-core.mjs`.",
            # Tier 1a/1b limit, skipped security gate, clean check, and Flags: none / *(none)* / Flags in effect.
            "Refactors X. `--verify` limited to tier 1a/1b: PR author is not a repo collaborator. "
            "`--verify` and tier 1b skipped: blocked by Pre-Execution Security Gate. "
            "Both reviewer checkouts passed the post-verification working-tree clean check (`0` tracked modifications). "
            "Flags: none (one Gemini reviewer, tier 1 verification).": "Refactors X.",
            "Refactors Y. Flags in effect: `(none)` (baseline 1-reviewer standard mode). "
            "Overall verdict: **Ready**.": "Refactors Y.",
            # PR #4396 repro: capitalized Standard, semicolon-separated Focus with parentheticals, Active flags, and lowercase review level.
            "Refactors Z.\n\n"
            "Citation audit: 0 checked, 0 dropped.\n"
            "Flags: Standard (Ring 2: Application / Service Logic); "
            "`Focus: resource-lifecycle` (folded into `rev-a`).\n"
            "Verdict: Minor Revisions Needed": "Refactors Z.",
            "Refactors W. Active flags: `--panel` (Ring 3), `--focus api-surface` (folded into `rev-a`). "
            "Review level: standard. Verdict: Ready.": "Refactors W.",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_clean_overview(raw), expected)

    def test_parse_verdict_uses_last_label(self):
        from lint_review import _parse_verdict

        text = (
            "Earlier passes reached verdict Ready, but H1 regresses the export path.\n"
            "Verdict: Critical Blockers\n"
        )
        self.assertEqual(_parse_verdict(text, []), "REQUEST_CHANGES")

    def test_export_json_repro_test_is_not_committable(self):
        report_text = self._finding_report(
            "\n```suggestion\n    await send()\n```\n"
            "- **Repro test**: `tests/review_scratch_test_retry.py`\n"
            "```python\ndef test_retry_increments_once():\n    assert retry(fail_once) == 1\n```"
        )
        data = self._export(report_text)
        finding = data["findings"][0]
        comment = finding["draft_comment"]
        self.assertIn("```suggestion\n    await send()\n```", comment)
        self.assertIn(
            "**Repro test**: `tests/review_scratch_test_retry.py`\n\n"
            "```python\ndef test_retry_increments_once():\n    assert retry(fail_once) == 1\n```",
            comment,
        )
        self.assertEqual(comment.count("```suggestion"), 1)
        self.assertLess(comment.index("```suggestion"), comment.index("<details>"))
        self.assertLess(comment.index("<details>"), comment.index("**Repro test**"))
        self.assertEqual(
            finding["repro_test"],
            "def test_retry_increments_once():\n    assert retry(fail_once) == 1",
        )
        self.assertEqual(finding["suggestion"], "    await send()")

    def test_export_json_repro_test_bare_fence_defaults_to_python(self):
        report_text = self._finding_report(
            " Fix it.\n- **Repro test**:\n```\nassert retry(fail_once) == 1\n```"
        )
        data = self._export(report_text)
        self.assertIn(
            "**Repro test**\n\n```python\nassert retry(fail_once) == 1\n```",
            data["findings"][0]["draft_comment"],
        )

    @staticmethod
    def _profile_report(body: str, extra: str = "") -> str:
        return f"""\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Example finding
- **File**: `example.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - example.py:10 returns early
- **Body**: {body}
- **Why**: It breaks.
{extra}"""

    @staticmethod
    def _sentences(count: int) -> str:
        # The prose analyzer counts this sentence as 21 words.
        sentence = (
            "The cache returns stale rows after the second retry, and the eviction "
            "timer never resets on new writes from the worker."
        )
        return " ".join([sentence] * count)

    def test_pr_profile_allows_longer_comment(self):
        from lint_review import COMMENT_PROFILES

        text = self._profile_report(self._sentences(4))
        rules_default = {v.rule for v in check_report(parse_report(text))}
        self.assertNotIn("comment-prose-length", rules_default)
        pr_violations = check_report(parse_report(text), profile="pr")
        self.assertNotIn("comment-prose-length", {v.rule for v in pr_violations})
        over_text = self._profile_report(self._sentences(6))
        self.assertIn(
            "comment-prose-length",
            {v.rule for v in check_report(parse_report(over_text))},
        )
        self.assertEqual(COMMENT_PROFILES["default"].words, 120)
        self.assertEqual(COMMENT_PROFILES["default"].sentences, 6)
        self.assertEqual(COMMENT_PROFILES["pr"].words, 120)
        self.assertEqual(COMMENT_PROFILES["pr"].sentences, 6)

    def test_pr_profile_fix_hint_names_active_caps(self):
        text = self._profile_report(self._sentences(6))
        hits = [
            v
            for v in check_report(parse_report(text), profile="pr")
            if v.rule == "comment-prose-length"
        ]
        self.assertEqual(len(hits), 1)
        self.assertIn("120 words and 6 sentences", hits[0].fix)

    def test_unknown_profile_raises(self):
        with self.assertRaises(ValueError):
            check_report(parse_report(self._profile_report("Short.")), profile="x")

    def test_cli_comment_profile_flag(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = pathlib.Path(tmp) / "r.md"
            path.write_text(self._profile_report(self._sentences(4)), encoding="utf-8")
            over_path = pathlib.Path(tmp) / "over.md"
            over_path.write_text(
                self._profile_report(self._sentences(6)), encoding="utf-8"
            )
            with contextlib.redirect_stdout(io.StringIO()):
                self.assertEqual(main([str(path)]), 0)
                self.assertEqual(main([str(path), "--comment-profile", "pr"]), 0)
                self.assertEqual(main([str(over_path)]), 1)
                self.assertEqual(main([str(over_path), "--comment-profile", "pr"]), 1)

    def test_details_too_long_fails(self):
        details = self._sentences(8)
        text = self._profile_report("Short body.", f"- **Details**: {details}\n")
        rules = {v.rule for v in check_report(parse_report(text), profile="pr")}
        self.assertIn("comment-details-length", rules)
        self.assertNotIn("comment-prose-length", rules)

    def test_multiline_details_round_trips_into_fold(self):
        text = self._profile_report(
            "Short body.",
            "- **Details**: First line of the trace.\n"
            "  Second line names `caller()`.\n"
            "- **Suggestion**:\n```python\nfix()\n```\n",
        )
        report = parse_report(text)
        self.assertEqual(check_report(report, profile="pr"), [])
        data = self._export(text)
        finding = data["findings"][0]
        self.assertEqual(
            finding["details"],
            "First line of the trace.\nSecond line names `caller()`.",
        )
        comment = finding["draft_comment"]
        self.assertEqual(comment.count("<details>"), 1)
        self.assertLess(comment.index("```suggestion"), comment.index("<details>"))
        fold = comment[comment.index("<details>") :]
        self.assertIn("**Evidence** (`Read`): example.py:10 returns early", fold)
        self.assertIn("Second line names `caller()`.", fold)
        self.assertTrue(comment.endswith("</details>"))

    def test_no_fold_without_detail(self):
        from lint_review import _build_details_block

        self.assertEqual(_build_details_block("Read", "", "", "", "", ""), "")

    def test_fold_includes_impact_even_without_other_details(self):
        text = self._profile_report("Short body.").replace(
            "- **Evidence**: `Read` - example.py:10 returns early",
            "- **Evidence**: `Read`",
        )
        comment = self._export(text)["findings"][0]["draft_comment"]
        visible, _, fold = comment.partition("\n\n<details>")
        self.assertNotIn("**Impact**:", visible)
        self.assertIn("**Impact**: It breaks.", fold)
        self.assertNotIn("**Evidence**", fold)
        self.assertTrue(comment.endswith("</details>"))

    def test_summary_keeps_paragraph_breaks(self):
        report_text = """\
## Summary
First paragraph.

Second paragraph.

## Review Comments (Ordered by Severity)
None.
"""
        data = self._export(report_text)
        self.assertEqual(
            data["review_summary"]["overview"], "First paragraph.\n\nSecond paragraph."
        )

    def test_why_deduplication_in_draft_comment(self):
        report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Overlapping why is not repeated
- **File**: `split_diff.py`
- **Line**: `50`
- **Severity**: `medium`
- **Evidence**: `Read` - line 50
- **Body**: `len(text)` counts characters instead of UTF-8 bytes, so multibyte diffs exceed the 46,080-byte read cap.
- **Why**: Multibyte diffs exceed the 46,080-byte read cap.
- **Suggestion**:
```python
return _byte_len(text) <= max_bytes
```
"""
        data = self._export(report_text)
        comment = data["findings"][0]["draft_comment"]
        visible, _, fold = comment.partition("\n\n<details>")
        self.assertEqual(visible.count("46,080-byte read cap"), 1)
        self.assertNotIn("**Impact**:", visible)
        self.assertIn(
            "**Impact**: Multibyte diffs exceed the 46,080-byte read cap.", fold
        )

    def test_comment_prose_length_fails(self):
        six_sentences = (
            "First short sentence here. "
            "Second short sentence here. "
            "Third short sentence here. "
            "Fourth short sentence here. "
            "Fifth short sentence here. "
            "Sixth short sentence here."
        )
        bad = f"""\
## Review Comments (Ordered by Severity)
### M1. Too many sentences
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: {six_sentences}
- **Why**: Causes a bug.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("comment-prose-length", rules)

    def test_comment_sentence_length_threshold_28_passes_31_fails(self):
        sentence_28 = (
            "The client sends a batch request with ten items to the primary "
            "server and waits for the response header from the remote worker "
            "before closing the local socket."
        )
        self.assertEqual(len(sentence_28.split()), 28)
        ok_report = f"""\
## Review Comments (Ordered by Severity)
### M1. Twenty-eight word sentence
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: {sentence_28}
- **Why**: Drops keys silently.
"""
        self.assertEqual(check_report(parse_report(ok_report)), [])

        sentence_31 = (
            "The client sends a batch request with ten items to the primary "
            "server and waits for the response header from the remote worker "
            "in the cluster before closing the local socket."
        )
        self.assertEqual(len(sentence_31.split()), 31)
        bad_report = f"""\
## Review Comments (Ordered by Severity)
### M1. Thirty-one word sentence
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: {sentence_31}
- **Why**: Drops keys silently.
"""
        violations = check_report(parse_report(bad_report))
        rules = [v.rule for v in violations]
        self.assertIn("comment-sentence-length", rules)

    def test_fix_hints_cover_all_rules_and_print_in_cli(self):
        all_rules_samples = [
            "## Review Comments\nUnparsed comment text\n",
            """\
## Review Comments (Ordered by Severity)
### M2. Bad id and severity and missing why and recalled
- **Severity**: `low`
- **Focus**: bad focus
- **Verified**: `pytest`
- **Evidence**: `Recalled` - memory
- **Body**: We should delve into this parser branch. The parser, which when tokens that are not yet validated arrive while the buffer is still locked, fails unless the caller retries. When the caller passes a dictionary with more than thirty entries and the configuration flag for strict validation is enabled in the runtime environment, the validator drops every remaining key without logging a warning. Fourth sentence here. Fifth sentence here. Sixth sentence here. Seventh sentence here.
- **Suggestion**:
```python
old()
```
with:
```python
new()
```

### L1. Details too long
- **Severity**: `low`
- **Evidence**: `Read` - parser.py:10
- **Body**: The buffer is stale.
- **Why**: Output repeats.
- **Details**: The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here. The parser keeps a stale buffer here.

### C1. Speculative critical without tier
- **Severity**: `critical`
- **Evidence**: `Speculation` - guess
- **Why**: Outage.

### H1. Missing evidence tier
- **Severity**: `high`
- **Evidence**: no tier here
- **Why**: Crash.

## Questions
### Q1. First question?
- **Evidence**: `Speculation` - guess
- **Why**: Breaks.
### Q2. Second question?
- **Evidence**: `Speculation` - guess
- **Why**: Breaks.
- **To settle**: Check `a.py`.
### Q3. Third question?
- **Evidence**: `Speculation` - guess
- **Why**: Breaks.
- **To settle**: Check `b.py`.
### Q4. Fourth question?
- **Evidence**: `Speculation` - guess
- **Why**: Breaks.
- **To settle**: Check `c.py`.

## Checked and Found Clean
- Clean 1: `Read` - `a.py:1`
- Clean 2: `Read` - `a.py:2`
- Clean 3: `Read` - `a.py:3`
- Clean 4: `Read` - `a.py:4`
- Clean 5: `Read` - `a.py:5`
- Clean 6: `Read` - `a.py:6`
- Clean 7: `Read` - `a.py:7`
- Clean 8: `Read` - `a.py:8`
- Clean 9: `Read` - `a.py:9`
- Clean 10: `Read` - `a.py:10`
- Clean 11 without tier

## Playbook Feedback
- Leaked feedback.
""",
        ]
        emitted_rules: set[str] = set()
        for sample in all_rules_samples:
            for v in check_report(parse_report(sample)):
                emitted_rules.add(v.rule)
                self.assertIn(v.rule, _FIX_HINTS)
                self.assertTrue(v.fix)
                self.assertEqual(v.fix, _FIX_HINTS[v.rule])

        with tempfile.TemporaryDirectory() as tmp:
            tmp_path = pathlib.Path(tmp)
            ws = tmp_path / "ws"
            ws.mkdir()
            old_src = "\n".join(f"line_{i} = {i}" for i in range(1, 12)) + "\n"
            new_src = old_src.replace("line_8 = 8", "line_8 = 99")
            (ws / "app.py").write_text(new_src, encoding="utf-8")
            diff_dir = tmp_path / "staged"
            stage_diffs.split_diff_grouped(
                _git_file_diff("app.py", old_src, new_src), str(diff_dir)
            )
            playbook = tmp_path / "playbook.md"
            playbook.write_text(
                "## Failure modes\n\n1. Check nulls.\n", encoding="utf-8"
            )

            grounding_bad = """\
## Review Comments (Ordered by Severity)
### M1. Missing file
- **File**: `missing.py`
- **Line**: `1`
- **Severity**: `medium`
- **Evidence**: `Read` - missing.py:1
- **Body**: Missing file anchor.
- **Why**: Breaks lookup.

### M2. Out of bounds
- **File**: `app.py`
- **Line**: `999`
- **Severity**: `medium`
- **Evidence**: `Read` - app.py:8 `"line_8 = 99"`
- **Body**: Line past end of file.
- **Why**: Breaks navigation.

### M3. Unchanged line and drifted quote
- **File**: `app.py`
- **Line**: `2`
- **Severity**: `medium`
- **Evidence**: `Read` - app.py:2 `"nonexistent quote text here"`
- **Body**: Line was not modified and quote mismatches.
- **Why**: Misleads the author.

## Playbook Feedback
- Forgot the header.
"""
            grounding_violations = check_report(
                parse_report(grounding_bad),
                workspace=ws,
                diff_dir=diff_dir,
                worker_mode=True,
                playbook_path=playbook,
            )
            for v in grounding_violations:
                emitted_rules.add(v.rule)
                self.assertIn(v.rule, _FIX_HINTS)
                self.assertTrue(v.fix)
                if v.rule in ("anchor-line-unchanged", "evidence-quote-mismatch"):
                    self.assertTrue(v.fix.startswith(_FIX_HINTS[v.rule]), v)
                else:
                    self.assertEqual(v.fix, _FIX_HINTS[v.rule], v)

            modes_bad = grounding_bad.replace(
                "- Forgot the header.", "Failure modes checked: 9"
            )
            for v in check_report(
                parse_report(modes_bad),
                worker_mode=True,
                playbook_path=playbook,
            ):
                emitted_rules.add(v.rule)
                self.assertEqual(v.fix, _FIX_HINTS[v.rule])

            self.assertEqual(emitted_rules, set(_FIX_HINTS.keys()))

            bad_path = tmp_path / "bad.md"
            bad_path.write_text(all_rules_samples[1], encoding="utf-8")
            buf = io.StringIO()
            with contextlib.redirect_stdout(buf):
                exit_code = main([str(bad_path)])
            self.assertEqual(exit_code, 1)
            output = buf.getvalue()
            self.assertIn("Fix: ", output)
            sample2_rules = {
                v.rule for v in check_report(parse_report(all_rules_samples[1]))
            }
            for rule in (emitted_rules & sample2_rules) - {"review-comments-unparsed"}:
                self.assertIn(f"Fix: {_FIX_HINTS[rule]}", output)

            g_path = tmp_path / "g_bad.md"
            g_path.write_text(grounding_bad, encoding="utf-8")
            g_buf = io.StringIO()
            with contextlib.redirect_stdout(g_buf):
                g_exit = main(
                    [
                        str(g_path),
                        "--workspace",
                        str(ws),
                        "--diff-dir",
                        str(diff_dir),
                        "--worker",
                        "--playbook",
                        str(playbook),
                    ]
                )
            self.assertEqual(g_exit, 1)
            g_out = g_buf.getvalue()
            self.assertIn("Nearest changed lines in `app.py`: 7-8.", g_out)
            for v in grounding_violations:
                self.assertIn(f"Fix: {v.fix}", g_out)

    def test_comment_sentence_complexity_fails(self):
        complex_sentence = (
            "The parser, which when tokens that are not yet validated arrive "
            "while the buffer is still locked, fails unless the caller retries."
        )
        bad = f"""\
## Review Comments (Ordered by Severity)
### M1. Complex sentence
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: {complex_sentence}
- **Why**: Causes a failure.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("comment-sentence-complexity", rules)

    def test_comment_ai_ism_fails(self):
        for body_text in (
            "We should delve into this parser branch.",
            "The parser fails here — and drops the token.",
            "This helper serves as a wrapper around the parser.",
        ):
            with self.subTest(body_text=body_text):
                bad = f"""\
## Review Comments (Ordered by Severity)
### M1. AI-ism check
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: {body_text}
- **Why**: Breaks callers.
"""
                rules = [v.rule for v in check_report(parse_report(bad))]
                self.assertIn("comment-ai-ism", rules)

    def test_comment_technical_terms_and_noun_phrases_pass(self):
        report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Technical prose and noun phrases pass
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: The dynamic test harness bridge strips leading underscore keys inside the system configuration validation pipeline.
- **Why**: Callers receive renamed fields.
"""
        self.assertEqual(check_report(parse_report(report_text)), [])

    def test_details_long_sentence_allowed(self):
        long_details = (
            "During request handling the router copies the incoming tenant header map "
            "into a fresh dictionary and drops any underscore keys before forwarding "
            "the payload to the background worker queue for persistence."
        )  # 34 words, simple structure
        report_text = f"""\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Long sentence inside collapsed details
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: `route()` drops underscore headers.
- **Why**: Downstream workers miss metadata.
- **Details**: {long_details}
"""
        self.assertEqual(check_report(parse_report(report_text)), [])

    def test_long_suggestion_code_block_ignored_by_prose_length(self):
        long_code = "\n".join(f"    value_{i} = compute_step({i})" for i in range(30))
        report_text = f"""\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Long code block in suggestion
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `medium`
- **Evidence**: `Read` - `foo.py:10`
- **Body**: `compute_all()` skips the initialization steps.
- **Why**: Downstream callers read uninitialized state.
- **Suggestion**:
```suggestion
{long_code}
```
"""
        self.assertEqual(check_report(parse_report(report_text)), [])

    @staticmethod
    def _focus_report(focus_line: str, summary: str = "Verdict: Ready.") -> str:
        return f"""\
## Summary
{summary}

## Review Comments (Ordered by Severity)

### M1. Blocking call left inside async handler
- **File**: `handler.py`
- **Line**: `10`
- **Severity**: `medium`
- **Category**: `correctness`
{focus_line}
- **Evidence**: `Read` - `handler.py:10`
- **Body**: `fetch()` is called without `await`.
- **Why**: The handler returns before the fetch completes.
"""

    def test_focus_field_valid_passes_and_exports(self):
        cases = {
            "- **Focus**: `sync-to-async`": "sync-to-async",
            "- **Focus**: `adhoc:retry-storm-on-new-client`": "adhoc:retry-storm-on-new-client",
        }
        for focus_line, expected in cases.items():
            with self.subTest(focus_line=focus_line):
                report_text = self._focus_report(focus_line)
                self.assertEqual(check_report(parse_report(report_text)), [])
                data = self._export(report_text)
                self.assertEqual(data["findings"][0]["focus"], expected)
                self.assertIn("category", data["findings"][0])

    def test_focus_field_absent_is_not_exported(self):
        data = self._export(self._finding_report(" Fix it."))
        self.assertNotIn("focus", data["findings"][0])
        self.assertEqual(data["review_summary"]["focus_themes"], [])

    def test_focus_field_invalid_fails(self):
        for focus_line in (
            "- **Focus**: sync-to-async",
            "- **Focus**: `sync to async`",
            "- **Focus**: `sync-to-async` `adhoc:other`",
        ):
            with self.subTest(focus_line=focus_line):
                report = parse_report(self._focus_report(focus_line))
                violations = [
                    v for v in check_report(report) if v.rule == "focus-id-format"
                ]
                self.assertEqual(len(violations), 1)
                self.assertEqual(violations[0].line, report.findings[0].line)

    def test_focus_field_invalid_on_question_fails(self):
        bad = """\
## Questions
### Q1. Is the retry bounded?
- **Focus**: adhoc:retry-storm
- **Evidence**: `Speculation` - unchecked
- **Why**: Could loop.
- **To settle**: Read `retry.py`.
"""
        rules = [v.rule for v in check_report(parse_report(bad))]
        self.assertIn("focus-id-format", rules)

    def test_focus_themes_parsed_from_flags_line(self):
        from lint_review import _parse_focus_themes

        cases = {
            "Flags: `--panel`, `--focus sync-to-async (auto)`.": ["sync-to-async"],
            "Flags: `--focus adhoc:retry-storm`, `--focus sync-to-async (auto)`.": [
                "adhoc:retry-storm",
                "sync-to-async",
            ],
            "Flags: `--focus sync-to-async`, `--focus sync-to-async (auto)`.": [
                "sync-to-async"
            ],
            "Flags: `--panel`.": [],
            "Looks good.": [],
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_parse_focus_themes(raw), expected)

    def test_focus_themes_exported_in_review_summary(self):
        report_text = self._focus_report(
            "- **Focus**: `sync-to-async`",
            summary="Flags: `--panel`, `--focus sync-to-async (auto)`. Verdict: Ready.",
        )
        data = self._export(report_text)
        self.assertEqual(data["review_summary"]["focus_themes"], ["sync-to-async"])
        self.assertEqual(data["review_summary"]["flags"], ["--panel", "--focus"])

    def test_flags_deduplicated_for_two_themes(self):
        from lint_review import _parse_flags

        self.assertEqual(
            _parse_flags(
                "Flags: `--panel`, `--focus sync-to-async (auto)`, "
                "`--focus adhoc:retry-storm`."
            ),
            ["--panel", "--focus"],
        )

    def test_overview_strips_focus_flag_token(self):
        from lint_review import _clean_overview

        cases = {
            "Refactors X. Flags: `--panel`, `--focus sync-to-async (auto)`.": "Refactors X.",
            "Refactors X. Flags: `--focus adhoc:retry-storm`, "
            "`--focus sync-to-async (auto)`. Verdict: Ready.": "Refactors X.",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_clean_overview(raw), expected)

    def test_clean_overview_strips_packrat_context_notes(self):
        from lint_review import _clean_overview

        cases = {
            # Single-line multi-sentence paragraph with `--path . && packrat sync`
            # in the middle keeps surrounding prose and strips Verdict.
            "Updates widget state handling. "
            "Packrat context: skipped (octo-org/widgets is not synced; run "
            "`packrat repo add octo-org/widgets --path . && packrat sync` for "
            "faster history lookups). "
            "The fallback retry path remains untested. "
            "Verdict: Minor Revisions Needed.": (
                "Updates widget state handling. "
                "The fallback retry path remains untested."
            ),
            # Leading Packrat context sentence followed by prose on the same line.
            "Packrat context: skipped (octo-org/widgets is not synced; run "
            "`packrat repo add octo-org/widgets --path . && packrat sync` for "
            "faster history lookups). "
            "Refactors the event dispatcher.": "Refactors the event dispatcher.",
            # Ephemeral checkout `--github-only` variant and 0-chunk variant.
            "Tightens schema checks. "
            "Packrat context: skipped (octo-org/widgets is not synced; run "
            "`packrat repo add octo-org/widgets --github-only && packrat sync --repo "
            "octo-org/widgets --github-only` for faster history lookups). "
            "Verdict: Ready.": "Tightens schema checks.",
            "Cleans up CLI flags. "
            "Packrat context: skipped (octo-org/packrat has 0 indexed chunks; run "
            "`packrat sync --repo octo-org/packrat` for faster history lookups). "
            "All existing callers pass explicit paths.": (
                "Cleans up CLI flags. All existing callers pass explicit paths."
            ),
            # Unavailable variant both inline and as a standalone paragraph.
            "Updates parser. "
            "Packrat context: unavailable (syncing octo-org/widgets with `packrat` "
            "speeds up historical review context). "
            "Edge cases are covered.": "Updates parser. Edge cases are covered.",
            "First paragraph.\n\n"
            "Packrat context: unavailable (syncing octo-org/widgets with `packrat` "
            "speeds up historical review context).\n\n"
            "Third paragraph. Verdict: Ready.": "First paragraph.\n\nThird paragraph.",
        }
        for raw, expected in cases.items():
            with self.subTest(raw=raw):
                self.assertEqual(_clean_overview(raw), expected)

        report_text = self._focus_report(
            "- **Focus**: `sync-to-async`",
            summary=(
                "Updates async widget dispatch. "
                "Packrat context: skipped (octo-org/widgets is not synced; run "
                "`packrat repo add octo-org/widgets --path . && packrat sync` for "
                "faster history lookups). "
                "Timeout handling still needs a caller check. "
                "Verdict: Minor Revisions Needed."
            ),
        )
        exported = self._export(report_text)
        self.assertEqual(
            exported["review_summary"]["overview"],
            "Updates async widget dispatch. "
            "Timeout handling still needs a caller check.",
        )
        self.assertEqual(exported["review_summary"]["verdict"], "COMMENT")

    def test_playbook_feedback_section_fails_lint(self):
        leaked = self._focus_report("- **Focus**: `sync-to-async`") + (
            "\n## Playbook Feedback\n"
            "Failure modes checked: 1, 2, 4\n"
            "- Missing failure mode: cancellation during shutdown.\n"
            "\n## Recommendations\n"
            "- Await `fetch()`.\n"
        )
        report = parse_report(leaked)
        violations = [
            v for v in check_report(report) if v.rule == "playbook-feedback-leaked"
        ]
        self.assertEqual(len(violations), 1)
        heading_line = leaked.splitlines().index("## Playbook Feedback") + 1
        self.assertEqual(violations[0].line, heading_line)
        self.assertEqual(len(report.findings), 1)
        self.assertEqual(report.recommendations, ["Await `fetch()`."])

    def test_playbook_feedback_lines_are_not_parsed(self):
        leaked = """\
## Review Comments (Ordered by Severity)
None.

## Playbook Feedback
Failure modes checked: 1, 2
### H1. Not a finding
- **Severity**: `high`
- Not a recommendation.
"""
        report = parse_report(leaked)
        self.assertEqual(report.findings, [])
        self.assertEqual(report.recommendations, [])
        rules = [v.rule for v in check_report(report)]
        self.assertEqual(rules, ["playbook-feedback-leaked"])

    def test_focus_fields_survive_pr_review_normalization(self):
        diff_parser_path = (
            pathlib.Path(__file__).resolve().parents[2]
            / "pr-review"
            / "scripts"
            / "diff_parser.py"
        )
        spec = importlib.util.spec_from_file_location("diff_parser", diff_parser_path)
        if spec is None or spec.loader is None:
            self.skipTest(f"diff_parser.py not found at {diff_parser_path}")
        try:
            diff_parser = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(diff_parser)
        except Exception as exc:  # noqa: BLE001 - skip on any import failure
            self.skipTest(f"diff_parser.py import failed: {exc}")

        report_text = self._focus_report(
            "- **Focus**: `adhoc:retry-storm`",
            summary="Flags: `--focus adhoc:retry-storm`. Verdict: Ready.",
        )
        payload = self._export(report_text)
        normalized = diff_parser.normalize_findings_payload(payload)
        self.assertEqual(normalized["findings"][0]["focus"], "adhoc:retry-storm")
        self.assertEqual(
            normalized["review_summary"]["focus_themes"], ["adhoc:retry-storm"]
        )


def _git_file_diff(
    path: str, old: str | None, new: str | None, context: int = 3
) -> str:
    """Builds a git-style unified diff block for one file."""
    header = [f"diff --git a/{path} b/{path}\n"]
    if old is None:
        header.append("new file mode 100644\n")
    if new is None:
        header.append("deleted file mode 100644\n")
    body = difflib.unified_diff(
        (old or "").splitlines(keepends=True),
        (new or "").splitlines(keepends=True),
        fromfile="/dev/null" if old is None else f"a/{path}",
        tofile="/dev/null" if new is None else f"b/{path}",
        n=context,
    )
    return "".join([*header, *body])


class _TempWorkspaceMixin:
    """Helper mixin for running lint_review CLI in temporary workspaces."""

    def _run_cli(self, argv: list[str]) -> tuple[int, str, str]:
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = main(argv)
        return code, out_buf.getvalue(), err_buf.getvalue()


class TestGroundingCli(unittest.TestCase, _TempWorkspaceMixin):
    """Tests --workspace and --diff-dir grounding in check_report and CLI."""

    def test_on_hunk_quotes_and_question_grounding_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            old_a = "def calc(x):\n    return x\n"
            new_a = "def calc(x):\n    raw = fetch_value(x)\n    return raw + 1\n"
            (ws / "calc.py").write_text(new_a, encoding="utf-8")
            diff_dir = root / "staged"
            stage_diffs.split_diff_grouped(
                _git_file_diff("calc.py", old_a, new_a), str(diff_dir)
            )

            report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### H1. Unchecked lookup return value
- **File**: `calc.py`
- **Line**: `2-3`
- **Severity**: `high`
- **Evidence**: `Read` - `calc.py:2` shows "raw = fetch_value(x)" without a None guard
- **Body**: `raw + 1` runs directly after `fetch_value(x)`.
- **Why**: A missing item raises TypeError at runtime.

## Questions

### Q1. Can `fetch_value` return None for archived keys?
- **File**: `calc.py`
- **Line**: `2`
- **Evidence**: `Read` - `calc.py:2` calls "raw = fetch_value(x)"
- **Why**: Confirms whether the None guard is needed (`medium`).
- **To settle**: Inspect `fetch_value` callers.
"""
            report_path = root / "report.md"
            report_path.write_text(report_text, encoding="utf-8")
            json_plain = root / "plain.json"
            json_ground = root / "ground.json"

            code1, _, _ = self._run_cli(
                [str(report_path), "--export-json", str(json_plain)]
            )
            code2, _, _ = self._run_cli(
                [
                    str(report_path),
                    "--workspace",
                    str(ws),
                    "--diff-dir",
                    str(diff_dir),
                    "--export-json",
                    str(json_ground),
                ]
            )
            self.assertEqual(code1, 0)
            self.assertEqual(code2, 0)
            self.assertEqual(
                json_plain.read_text(encoding="utf-8"),
                json_ground.read_text(encoding="utf-8"),
            )

    def test_deletion_seams_u3_and_u0_and_eof_and_deleted_files(self):
        mid_old = "".join(f"mid_{i} = {i}\n" for i in range(1, 11))
        mid_new = "".join(f"mid_{i} = {i}\n" for i in (1, 2, 3, 4, 7, 8, 9, 10))
        top_old = "".join(f"top_{i} = {i}\n" for i in range(1, 6))
        top_new = "".join(f"top_{i} = {i}\n" for i in range(3, 6))
        eof_old = "".join(f"eof_{i} = {i}\n" for i in range(1, 7))
        eof_new = "".join(f"eof_{i} = {i}\n" for i in range(1, 5))
        gone_old = "def removed_guard():\n    return True\n"

        for ctx in (3, 0):
            with self.subTest(context=ctx), tempfile.TemporaryDirectory() as tmp:
                root = pathlib.Path(tmp)
                ws = root / "ws"
                ws.mkdir()
                (ws / "mid.py").write_text(mid_new, encoding="utf-8")
                (ws / "top.py").write_text(top_new, encoding="utf-8")
                (ws / "eof.py").write_text(eof_new, encoding="utf-8")
                diff_text = "".join(
                    [
                        _git_file_diff("mid.py", mid_old, mid_new, context=ctx),
                        _git_file_diff("top.py", top_old, top_new, context=ctx),
                        _git_file_diff("eof.py", eof_old, eof_new, context=ctx),
                        _git_file_diff("gone.py", gone_old, None, context=ctx),
                        _git_file_diff("empty_gone.py", "", None, context=ctx),
                    ]
                )
                diff_dir = root / "staged"
                stage_diffs.split_diff_grouped(diff_text, str(diff_dir))

                report_text = """\
## Summary
Verdict: Critical blockers.

## Review Comments (Ordered by Severity)

### H1. Mid-file deletion seam
- **File**: `mid.py`
- **Line**: `4`
- **Severity**: `high`
- **Evidence**: `Read` - `mid.py:4` removed "mid_5 = 5" before line 4
- **Body**: Removing line 5 changes the offset for later rows.
- **Why**: Lookups read the wrong slot.

### H2. Top-of-file deletion seam
- **File**: `top.py`
- **Line**: `1`
- **Severity**: `high`
- **Evidence**: `Read` - `top.py:1` removed "top_1 = 1" at top of file
- **Body**: Dropping the header alters startup order.
- **Why**: Initialization fails.

### H3. EOF deletion using old line number
- **File**: `eof.py`
- **Line**: `6`
- **Severity**: `high`
- **Evidence**: `Read` - `eof.py:6` removed "eof_6 = 6" at EOF
- **Body**: Removing the trailing guard leaves the tail open.
- **Why**: Tail records are dropped.

### M1. Deleted file still referenced
- **File**: `gone.py`
- **Line**: `1`
- **Severity**: `medium`
- **Evidence**: `Read` - `gone.py:1` deleted "def removed_guard():"
- **Body**: `removed_guard` was deleted while callers remain.
- **Why**: Importing it raises ImportError.

### L1. Empty deleted file anchor
- **File**: `empty_gone.py`
- **Line**: `1`
- **Severity**: `low`
- **Evidence**: `Deduction` - empty marker file deleted
- **Body**: Packaging still expects the empty marker file.
- **Why**: Discovery skips the directory.
"""
                report_path = root / "report.md"
                report_path.write_text(report_text, encoding="utf-8")
                code, out, err = self._run_cli(
                    [
                        str(report_path),
                        "--workspace",
                        str(ws),
                        "--diff-dir",
                        str(diff_dir),
                    ]
                )
                self.assertEqual(code, 0, f"out={out}\nerr={err}")

    def test_trailing_cross_file_and_ellipsis_quotes_pass(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            old_a = "def retry():\n    limit = 3\n    return limit\n"
            new_a = "def retry():\n    limit = 5\n    return limit + extra_check()\n"
            new_b = "MAX_LIMIT = 3\ndef check():\n    return MAX_LIMIT\n"
            (ws / "a.py").write_text(new_a, encoding="utf-8")
            (ws / "b.py").write_text(new_b, encoding="utf-8")
            diff_dir = root / "staged"
            stage_diffs.split_diff_grouped(
                _git_file_diff("a.py", old_a, new_a), str(diff_dir)
            )
            report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Retry limit diverges across modules
- **File**: `a.py`
- **Line**: `2-3`
- **Severity**: `medium`
- **Evidence**: `Read` - "limit = 5" (a.py:2) contradicts "MAX_LIMIT = 3" (b.py:1), and "def retry(): ... return limit + extra_check()"
- **Body**: `a.py` sets limit to 5 while `b.py` still enforces 3.
- **Why**: Callers disagree on the retry ceiling.
"""
            report_path = root / "report.md"
            report_path.write_text(report_text, encoding="utf-8")
            code, out, err = self._run_cli(
                [
                    str(report_path),
                    "--workspace",
                    str(ws),
                    "--diff-dir",
                    str(diff_dir),
                ]
            )
            self.assertEqual(code, 0, f"out={out}\nerr={err}")

    def test_off_hunk_anchor_fails_with_nearest_hint_without_rewriting(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            old_src = "\n".join(f"line_{i} = {i}" for i in range(1, 21)) + "\n"
            new_src = old_src.replace("line_15 = 15", "line_15 = 999")
            (ws / "mod.py").write_text(new_src, encoding="utf-8")
            diff_dir = root / "staged"
            stage_diffs.split_diff_grouped(
                _git_file_diff("mod.py", old_src, new_src), str(diff_dir)
            )
            report_text = """\
## Summary
Verdict: Minor revisions needed.

## Review Comments (Ordered by Severity)

### M1. Anchor placed on unchanged line
- **File**: `mod.py`
- **Line**: `2`
- **Severity**: `medium`
- **Evidence**: `Read` - `mod.py:15` has "line_15 = 999"
- **Body**: Line 15 changes the threshold without updating callers.
- **Why**: Callers send invalid payloads.
"""
            report_path = root / "report.md"
            report_path.write_text(report_text, encoding="utf-8")
            code, out, _ = self._run_cli(
                [
                    str(report_path),
                    "--workspace",
                    str(ws),
                    "--diff-dir",
                    str(diff_dir),
                ]
            )
            self.assertEqual(code, 1)
            self.assertIn("anchor-line-unchanged", out)
            self.assertIn("Nearest changed lines in `mod.py`: 14-15.", out)
            self.assertEqual(report_path.read_text(encoding="utf-8"), report_text)

    def test_drifted_quote_and_out_of_bounds_fail(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            ws = root / "ws"
            ws.mkdir()
            old_src = "a = 1\nb = 2\n"
            new_src = "a = 1\nb = 3\n"
            (ws / "mod.py").write_text(new_src, encoding="utf-8")
            diff_dir = root / "staged"
            stage_diffs.split_diff_grouped(
                _git_file_diff("mod.py", old_src, new_src), str(diff_dir)
            )
            report_text = """\
## Review Comments (Ordered by Severity)

### M1. Drifted quote
- **File**: `mod.py`
- **Line**: `2`
- **Severity**: `medium`
- **Evidence**: `Read` - `mod.py:2` reads "totally missing quote text"
- **Body**: Value 3 exceeds limit.
- **Why**: Breaks callers.

### L1. Line past EOF
- **File**: `mod.py`
- **Line**: `99`
- **Severity**: `low`
- **Evidence**: `Deduction` - `mod.py:2` changed b
- **Body**: Extra check needed.
- **Why**: Fails validation.
"""
            violations = check_report(
                parse_report(report_text), workspace=ws, diff_dir=diff_dir
            )
            rules = {v.rule for v in violations}
            self.assertEqual(
                rules,
                {
                    "evidence-quote-mismatch",
                    "anchor-line-out-of-bounds",
                },
            )

    def test_workspace_only_checks_file_bounds_and_quotes_but_skips_hunks(self):
        with tempfile.TemporaryDirectory() as tmp:
            ws = pathlib.Path(tmp) / "ws"
            ws.mkdir()
            (ws / "mod.py").write_text(
                "alpha = 1\nbeta = 2\ngamma = 3\n", encoding="utf-8"
            )
            passing = """\
## Review Comments (Ordered by Severity)

### M1. Valid file, bounds, and quote without diff-dir
- **File**: `mod.py`
- **Line**: `2`
- **Severity**: `medium`
- **Evidence**: `Read` - `mod.py:2` sets "beta = 2" without bounds check
- **Body**: `beta` accepts negative values.
- **Why**: Breaks invariant.
"""
            self.assertEqual(check_report(parse_report(passing), workspace=ws), [])

            failing = """\
## Review Comments (Ordered by Severity)

### M1. Missing file
- **File**: `absent.py`
- **Line**: `1`
- **Severity**: `medium`
- **Evidence**: `Deduction` - absent file
- **Body**: Missing module.
- **Why**: Import fails.

### M2. Bad bounds and drifted quote
- **File**: `mod.py`
- **Line**: `50`
- **Severity**: `medium`
- **Evidence**: `Read` - `mod.py:2` has "not actually in file"
- **Body**: Line is out of bounds.
- **Why**: Breaks navigation.
"""
            rules = {v.rule for v in check_report(parse_report(failing), workspace=ws)}
            self.assertEqual(
                rules,
                {
                    "anchor-file-missing",
                    "anchor-line-out-of-bounds",
                    "evidence-quote-mismatch",
                },
            )

    def test_diff_dir_only_checks_changed_lines(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            diff_dir = root / "staged"
            old_src = "\n".join(f"line_{i} = {i}" for i in range(1, 10)) + "\n"
            new_src = old_src.replace("line_8 = 8", "line_8 = 99")
            stage_diffs.split_diff_grouped(
                _git_file_diff("mod.py", old_src, new_src),
                str(diff_dir),
            )
            ok = """\
## Review Comments (Ordered by Severity)

### M1. Changed line without workspace
- **File**: `mod.py`
- **Line**: `8`
- **Severity**: `medium`
- **Evidence**: `Read` - `mod.py:8` sets "anything here is unchecked without workspace"
- **Body**: Changed value 99 breaks limit.
- **Why**: Downstream overflow.
"""
            self.assertEqual(check_report(parse_report(ok), diff_dir=diff_dir), [])
            bad = ok.replace("- **Line**: `8`", "- **Line**: `1`")
            rules = [v.rule for v in check_report(parse_report(bad), diff_dir=diff_dir)]
            self.assertEqual(rules, ["anchor-line-unchanged"])

    def test_check_report_rejects_both_diff_dir_and_diff_index(self):
        from review_lint_common import StagedDiffIndex

        empty_index = StagedDiffIndex({}, {}, {}, {}, frozenset())
        with self.assertRaises(ValueError):
            check_report(
                parse_report(CLEAN_REPORT),
                diff_dir=pathlib.Path("."),
                diff_index=empty_index,
            )


class TestWorkerModeCli(unittest.TestCase, _TempWorkspaceMixin):
    """Tests --worker and --playbook draft validation vs synthesis leaks."""

    def test_parse_report_captures_playbook_feedback_lines(self):
        self.assertIsNone(parse_report(CLEAN_REPORT).playbook_feedback_lines)

        empty_section = "## Review Comments\nNone.\n\n## Playbook Feedback\n"
        parsed_empty = parse_report(empty_section)
        self.assertEqual(parsed_empty.playbook_feedback_lines, [])
        self.assertEqual(parsed_empty.playbook_feedback_line, 4)

        filled = (
            "## Review Comments\nNone.\n\n"
            "## Playbook Feedback\nFailure modes checked: 1, 2\n"
            "- Note for step 5b.\n"
        )
        parsed_filled = parse_report(filled)
        self.assertEqual(
            parsed_filled.playbook_feedback_lines,
            [(5, "Failure modes checked: 1, 2"), (6, "- Note for step 5b.")],
        )

    def test_worker_flag_allows_catalog_and_adhoc_playbook_feedback(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            playbook = root / "sync_to_async.md"
            playbook.write_text(
                "# Sync to Async\n\n## Failure modes\n\n1. Unawaited call.\n2. Cancelled timer.\n3. Reentrant lock.\n",
                encoding="utf-8",
            )
            base_body = CLEAN_REPORT.replace("Flags: `--verify`.", "Flags: `--panel`.")
            catalog_draft = base_body + (
                "\n## Playbook Feedback\n"
                "Failure modes checked: 1-2, 3\n"
                "- Mode 2 matched `split_diff.py`.\n"
            )
            catalog_path = root / "rev_f.md"
            catalog_path.write_text(catalog_draft, encoding="utf-8")
            json_worker = root / "worker.json"
            json_clean = root / "clean.json"
            clean_path = root / "clean.md"
            clean_path.write_text(base_body, encoding="utf-8")

            code_w, out_w, err_w = self._run_cli(
                [
                    str(catalog_path),
                    "--worker",
                    "--playbook",
                    str(playbook),
                    "--export-json",
                    str(json_worker),
                ]
            )
            code_c, _, _ = self._run_cli(
                [str(clean_path), "--export-json", str(json_clean)]
            )
            self.assertEqual(code_w, 0, f"out={out_w}\nerr={err_w}")
            self.assertEqual(code_c, 0)
            self.assertEqual(
                json_worker.read_text(encoding="utf-8"),
                json_clean.read_text(encoding="utf-8"),
            )

            # Inline adhoc:<slug> draft passes --worker without --playbook.
            adhoc_path = root / "rev_adhoc.md"
            adhoc_path.write_text(
                base_body + "\n## Playbook Feedback\nFailure modes checked: 1, 4\n",
                encoding="utf-8",
            )
            code_a, _, _ = self._run_cli([str(adhoc_path), "--worker"])
            self.assertEqual(code_a, 0)

            # General worker draft without ## Playbook Feedback passes --worker.
            code_g, _, _ = self._run_cli([str(clean_path), "--worker"])
            self.assertEqual(code_g, 0)

    def test_worker_rejects_missing_and_invalid_playbook_modes(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            playbook = root / "playbook.md"
            playbook.write_text(
                "## Failure modes\n\n1. First mode.\n2. Second mode.\n",
                encoding="utf-8",
            )
            no_section = root / "missing_section.md"
            no_section.write_text(CLEAN_REPORT, encoding="utf-8")
            code1, out1, _ = self._run_cli(
                [str(no_section), "--worker", "--playbook", str(playbook)]
            )
            self.assertEqual(code1, 1)
            self.assertIn("playbook-feedback-missing", out1)

            bad_modes = root / "bad_modes.md"
            bad_modes.write_text(
                CLEAN_REPORT + "\n## Playbook Feedback\nFailure modes checked: 1, 7\n",
                encoding="utf-8",
            )
            code2, out2, _ = self._run_cli(
                [str(bad_modes), "--worker", "--playbook", str(playbook)]
            )
            self.assertEqual(code2, 1)
            self.assertIn("playbook-modes-invalid", out2)

            # Even without --playbook, non-header text or mode 0 fails under --worker.
            bad_adhoc = root / "bad_adhoc.md"
            bad_adhoc.write_text(
                CLEAN_REPORT + "\n## Playbook Feedback\nChecked all of them.\n",
                encoding="utf-8",
            )
            code3, out3, _ = self._run_cli([str(bad_adhoc), "--worker"])
            self.assertEqual(code3, 1)
            self.assertIn("playbook-feedback-missing", out3)

    def test_worker_still_enforces_all_other_rules(self):
        bad_worker = """\
## Review Comments (Ordered by Severity)

### H1. Speculative high in worker draft
- **File**: `foo.py`
- **Line**: `10`
- **Severity**: `high`
- **Evidence**: `Speculation` - guess
- **Body**: We should delve into this guess.

## Playbook Feedback
Failure modes checked: 1
"""
        rules = {
            v.rule for v in check_report(parse_report(bad_worker), worker_mode=True)
        }
        self.assertEqual(rules, {"severity-cap", "why-required", "comment-ai-ism"})

    def test_synthesis_mode_reports_playbook_feedback_leaked_once(self):
        leaked = CLEAN_REPORT + "\n## Playbook Feedback\nFailure modes checked: 1\n"
        violations = check_report(parse_report(leaked))
        leaked_rules = [v for v in violations if v.rule == "playbook-feedback-leaked"]
        self.assertEqual(len(leaked_rules), 1)
        self.assertEqual(leaked_rules[0].fix, _FIX_HINTS["playbook-feedback-leaked"])


class TestClusterCli(unittest.TestCase, _TempWorkspaceMixin):
    """Tests --cluster CLI mode without positional report."""

    def test_cluster_groups_similar_same_file_findings_and_keeps_singletons(self):
        rev_a = """\
## Review Comments (Ordered by Severity)

### H1. Null guard missing on lookup
- **File**: `pkg/store.py`
- **Line**: `17`
- **Severity**: `high`
- **Evidence**: `Read` - `pkg/store.py:17`
- **Body**: `get_item` indexes the query row without checking for `None`.
- **Why**: Missing keys raise `TypeError`.

### L1. Import sorting order
- **File**: `pkg/store.py`
- **Line**: `2`
- **Severity**: `low`
- **Evidence**: `Read` - `pkg/store.py:2`
- **Body**: Standard library imports follow local imports.
- **Why**: Minor style drift.
"""
        rev_b = """\
## Review Comments (Ordered by Severity)

### M1. Lookup crashes on missing key
- **File**: `./pkg/store.py`
- **Line**: `15-18`
- **Severity**: `medium`
- **Evidence**: `Read` - `pkg/store.py:16`
- **Body**: Query row is indexed without a `None` check, so a missing key raises `TypeError`.
- **Why**: Unhandled exception crashes the request.
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            a_path = root / "rev_a.md"
            b_path = root / "rev_b.md"
            a_path.write_text(rev_a, encoding="utf-8")
            b_path.write_text(rev_b, encoding="utf-8")
            code, out, err = self._run_cli(["--cluster", str(a_path), str(b_path)])
            self.assertEqual(code, 0, err)
            self.assertEqual(err, "")
            clusters = json.loads(out)
            self.assertEqual(len(clusters), 2)
            self.assertEqual(clusters[0]["size"], 2)
            self.assertEqual(clusters[0]["file"], "pkg/store.py")
            self.assertEqual(clusters[0]["reviewers"], ["rev_a", "rev_b"])
            self.assertEqual(
                [(m["reviewer"], m["id"]) for m in clusters[0]["members"]],
                [("rev_a", "H1"), ("rev_b", "M1")],
            )
            self.assertEqual(clusters[1]["size"], 1)
            self.assertEqual(clusters[1]["members"][0]["id"], "L1")

    def test_cluster_keeps_identical_wording_in_different_files_separate(self):
        template = """\
## Review Comments (Ordered by Severity)

### H1. Retry backoff counter never resets
- **File**: `{path}`
- **Line**: `10`
- **Severity**: `high`
- **Evidence**: `Read` - `{path}:10`
- **Body**: The retry loop never resets its backoff counter after a success.
- **Why**: Latency grows without bound.
"""
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            dir_a = root / "a"
            dir_b = root / "b"
            dir_a.mkdir()
            dir_b.mkdir()
            p1 = dir_a / "report.md"
            p2 = dir_b / "report.md"
            p1.write_text(template.format(path="a.py"), encoding="utf-8")
            p2.write_text(template.format(path="b.py"), encoding="utf-8")
            code, out, err = self._run_cli(["--cluster", str(p1), str(p2)])
            self.assertEqual(code, 0, err)
            clusters = json.loads(out)
            self.assertEqual(len(clusters), 2)
            self.assertEqual([c["size"] for c in clusters], [1, 1])
            self.assertEqual([c["file"] for c in clusters], ["a.py", "b.py"])
            self.assertEqual([c["reviewers"][0] for c in clusters], [str(p1), str(p2)])


class TestUsageErrorsAndHelp(unittest.TestCase, _TempWorkspaceMixin):
    """Tests single-line stderr usage errors (exit 2) and --help combinations."""

    def _assert_usage_error(self, argv: list[str]) -> str:
        code, out, err = self._run_cli(argv)
        self.assertEqual(code, 2, f"argv={argv} out={out!r} err={err!r}")
        self.assertEqual(out, "")
        lines = [line for line in err.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"Expected 1 stderr line, got {err!r}")
        self.assertNotIn("Traceback", err)
        return lines[0]

    def test_usage_errors_print_one_line_to_stderr_and_exit_2(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = pathlib.Path(tmp)
            report = root / "report.md"
            report.write_text(CLEAN_REPORT, encoding="utf-8")
            not_a_dir = root / "plain_file.txt"
            not_a_dir.write_text("hi", encoding="utf-8")
            empty_dir = root / "empty_diff_dir"
            empty_dir.mkdir()
            bad_json_dir = root / "bad_json_dir"
            bad_json_dir.mkdir()
            (bad_json_dir / "diff_lines.jsonl").write_text(
                "{bad json\n", encoding="utf-8"
            )

            self._assert_usage_error([])
            self._assert_usage_error([str(report), "--workspace", str(not_a_dir)])
            self._assert_usage_error(
                [str(report), "--workspace", str(root / "missing")]
            )
            self._assert_usage_error([str(report), "--workspace", ""])
            self._assert_usage_error([str(report), "--diff-dir", str(empty_dir)])
            self._assert_usage_error([str(report), "--diff-dir", str(bad_json_dir)])
            self._assert_usage_error([str(report), "--diff-dir", str(not_a_dir)])
            self._assert_usage_error([str(report), "--playbook", str(root / "nope.md")])
            self._assert_usage_error([str(report), "--playbook", str(root)])
            self._assert_usage_error(["--cluster"])
            self._assert_usage_error(["--cluster", str(report)])
            self._assert_usage_error(
                ["--cluster", str(report), str(root / "missing.md")]
            )
            self._assert_usage_error(
                [str(report), "--cluster", str(report), str(report)]
            )
            self._assert_usage_error(
                [
                    "--cluster",
                    str(report),
                    str(report),
                    "--export-json",
                    str(root / "o.json"),
                ]
            )
            self._assert_usage_error(
                ["--cluster", str(report), str(report), "--worker"]
            )
            self._assert_usage_error(
                ["--cluster", str(report), str(report), "--workspace", str(root)]
            )
            self._assert_usage_error(
                ["--cluster", str(report), str(report), "--diff-dir", str(empty_dir)]
            )
            self._assert_usage_error(
                ["--cluster", str(report), str(report), "--playbook", str(report)]
            )

            if os.geteuid() != 0:
                unreadable = root / "locked_playbook.md"
                unreadable.write_text("1. Hidden.\n", encoding="utf-8")
                unreadable.chmod(0o000)
                try:
                    self._assert_usage_error(
                        [str(report), "--worker", "--playbook", str(unreadable)]
                    )
                finally:
                    unreadable.chmod(0o644)

    def test_playbook_slug_resolution(self):
        worker_report = (
            CLEAN_REPORT + "\n## Playbook Feedback\nFailure modes checked: 1, 2\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            report = pathlib.Path(tmp) / "worker.md"
            report.write_text(worker_report, encoding="utf-8")

            code, out, err = self._run_cli(
                [str(report), "--worker", "--playbook", "trust-boundary-change"]
            )
            self.assertEqual(code, 0, msg=f"out={out!r} err={err!r}")

            for bad_slug in ("readme", "unknown-theme-slug"):
                with self.subTest(bad_slug=bad_slug):
                    code, _out, err = self._run_cli(
                        [str(report), "--worker", "--playbook", bad_slug]
                    )
                    self.assertEqual(code, 2)
                    self.assertIn("trust-boundary-change", err)

            for bad_raw in ("README", "../README.md"):
                with self.subTest(bad_raw=bad_raw):
                    code, _out, err = self._run_cli(
                        [str(report), "--worker", "--playbook", bad_raw]
                    )
                    self.assertEqual(code, 2)
                    self.assertIn("not a readable file", err)

    def test_export_json_pr_profile_approves_nit_only_and_keeps_comment_on_high(self):
        from lint_review import Finding, _parse_verdict, export_report_to_json, parse_report

        med = [Finding(id="M1", severity="medium", fields={}, line=10)]
        low = [Finding(id="L1", severity="low", fields={}, line=10)]
        high = [Finding(id="H1", severity="high", fields={}, line=10)]
        crit = [Finding(id="C1", severity="critical", fields={}, line=10)]

        minor_summary = "Small cleanup.\n\nVerdict: Minor Revisions Needed\n"
        ready_summary = "Looks good.\n\nVerdict: Ready\n"
        crit_summary = "Blocking issue.\n\nVerdict: Critical Blockers\n"

        # Default profile preserves COMMENT on Minor Revisions Needed for nit-only reports.
        self.assertEqual(_parse_verdict(minor_summary, med), "COMMENT")
        self.assertEqual(_parse_verdict(minor_summary, low), "COMMENT")

        # pr profile approves nit-only reports, keeps COMMENT on high, and REQUEST_CHANGES on critical.
        self.assertEqual(
            _parse_verdict(minor_summary, med, approve_minor_without_blockers=True),
            "APPROVE",
        )
        self.assertEqual(
            _parse_verdict(minor_summary, low, approve_minor_without_blockers=True),
            "APPROVE",
        )
        self.assertEqual(
            _parse_verdict(minor_summary, [], approve_minor_without_blockers=True),
            "APPROVE",
        )
        self.assertEqual(
            _parse_verdict(minor_summary, high, approve_minor_without_blockers=True),
            "COMMENT",
        )
        self.assertEqual(
            _parse_verdict(minor_summary, crit, approve_minor_without_blockers=True),
            "REQUEST_CHANGES",
        )
        self.assertEqual(
            _parse_verdict(ready_summary, crit, approve_minor_without_blockers=True),
            "REQUEST_CHANGES",
        )
        self.assertEqual(
            _parse_verdict(crit_summary, [], approve_minor_without_blockers=True),
            "REQUEST_CHANGES",
        )
        # Fallback without Verdict: line
        self.assertEqual(
            _parse_verdict("No verdict line.", med, approve_minor_without_blockers=True),
            "APPROVE",
        )
        self.assertEqual(
            _parse_verdict("No verdict line.", high, approve_minor_without_blockers=True),
            "REQUEST_CHANGES",
        )

        # End-to-end export_report_to_json profile validation & CLI --comment-profile pr
        nit_report = (
            "## Summary\n"
            "One medium readability note.\n\n"
            "Verdict: Minor Revisions Needed\n\n"
            "## Review Comments\n"
            "### M1. Clarify timeout helper name\n"
            "- **File**: `app.py`\n"
            "- **Lines**: `10-10`\n"
            "- **Severity**: `medium`\n"
            "- **Evidence**: `Read` — `app.py:10` reads `def t():`\n"
            "- **Body**: Rename `t` to `timeout_seconds`.\n"
            "- **Why**: Short single-letter names hide units at call sites.\n"
            "- **Suggestion**:\n"
            "```python\n"
            "def timeout_seconds():\n"
            "```\n\n"
            "## Checked and Found Clean\n"
            "None.\n\n"
            "## Recommendations\n"
            "- Merge after optional rename.\n"
        )
        with tempfile.TemporaryDirectory() as tmp:
            rep_path = pathlib.Path(tmp) / "nit.md"
            rep_path.write_text(nit_report, encoding="utf-8")
            default_json = pathlib.Path(tmp) / "default.json"
            pr_json = pathlib.Path(tmp) / "pr.json"

            code_def, _o, _e = self._run_cli([str(rep_path), "--export-json", str(default_json)])
            self.assertEqual(code_def, 0)
            self.assertEqual(
                json.loads(default_json.read_text(encoding="utf-8"))["review_summary"]["verdict"],
                "COMMENT",
            )

            code_pr, _o, _e = self._run_cli(
                [str(rep_path), "--comment-profile", "pr", "--export-json", str(pr_json)]
            )
            self.assertEqual(code_pr, 0)
            self.assertEqual(
                json.loads(pr_json.read_text(encoding="utf-8"))["review_summary"]["verdict"],
                "APPROVE",
            )

            parsed = parse_report(nit_report)
            with self.assertRaises(ValueError):
                export_report_to_json(parsed, pr_json, profile="bogus")

    def test_help_documents_all_flag_combinations(self):
        code, out, err = self._run_cli(["--help"])
        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        for flag in (
            "--workspace",
            "--diff-dir",
            "--worker",
            "--playbook",
            "--cluster",
        ):
            self.assertIn(flag, out)
        self.assertIn(
            "file existence, line bounds, and Evidence: Read quote checks", out
        )

    def test_export_normalizes_markdown_file_links_in_file_field(self):
        from lint_review import export_report_to_json

        report_md = """\
## Summary
Reviewed 1 file.

## Review Comments (Ordered by Severity)

### M1. Missing guard
- **File**: [vertex_embedder.py](file:///tmp/pr-review-kaqt06gp/skills/packrat/scripts/vertex_embedder.py)
- **Line**: `248`
- **Severity**: `medium`
- **Evidence**: `Executed` — `python3 -m unittest` — failed on empty input
- **Body**: Input can be empty.
- **Why**: Crashes at runtime.
- **Suggestion**: Guard empty input.

## Questions

### Q1. Should retries be capped?
- **File**: [vertex_embedder.py](file:///tmp/pr-review-kaqt06gp/skills/packrat/scripts/vertex_embedder.py#L250)
- **Line**: `250`
- **Evidence**: `Speculation` — retry loop looks unbounded
- **Why**: Could hang on transient errors (`medium`).
- **To settle**: Check caller timeout.
"""
        with tempfile.TemporaryDirectory() as tmp:
            out_json = pathlib.Path(tmp) / "review_results.json"
            exported = export_report_to_json(parse_report(report_md), out_json)
            self.assertEqual(
                exported["findings"][0]["file_path"],
                "skills/packrat/scripts/vertex_embedder.py",
            )
            self.assertEqual(
                exported["questions"][0]["file_path"],
                "skills/packrat/scripts/vertex_embedder.py",
            )


if __name__ == "__main__":
    unittest.main()
