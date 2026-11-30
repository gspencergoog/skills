#!/usr/bin/env python3
"""test_validate_plan.py - Unit tests for validate_plan.py"""

import io
import json
import shutil
import sys
import tempfile
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

_SCRIPT_DIR = str(Path(__file__).resolve().parent)
if _SCRIPT_DIR not in sys.path:
    sys.path.insert(0, _SCRIPT_DIR)

from validate_plan import (
    NEXT_STEP_LIGHTWEIGHT_ZERO_Q,
    NEXT_STEP_MESSAGE,
    NEXT_STEP_STANDARD_ZERO_Q,
    PROPORTION_MAX_CODE_RATIO,
    PROPORTION_MIN_LINES,
    PlanValidator,
    _count_non_mermaid_fence_lines,
    main,
)

VALID_PLAN = """# Feature: Add Cache Invalidation

## At a glance

- **Goal:** Add cache key invalidation with a 5-minute TTL.
- **Shape:** Single sequential change across two library files.
- **Decisions needed from you:** none.
- **Biggest risk:** Stale entries if callers skip the TTL helper.
- **Not doing:** Distributed cache eviction.

## User Review Required

> [!IMPORTANT]
> This change introduces a 5-minute TTL default.

## Open Questions

None currently blocking.

## Decisions

- **Q1 (2026-11-04):** A. Keep the 5-minute TTL default.

## Proposed Changes

### Cache Subsystem
- [ ] [MODIFY] [lib/cache.py](file:///lib/cache.py)
  - Add `invalidate_key()` method.
- [ ] [NEW] [lib/ttl.py](file:///lib/ttl.py)
  - Implement time-to-live helper.

## Verification Plan

### Automated Tests
- Run `pytest tests/test_cache.py`
"""


VALID_PARALLEL_WAVE_PLAN = """# Feature: Parallel Subsystem Upgrade

## At a glance

- **Goal:** Upgrade the parser and lexer in parallel waves.
- **Shape:** 3 waves with 2 parallel tracks in Wave 2.
- **Decisions needed from you:** none.
- **Biggest risk:** Shared protocol type drift between parser and lexer.
- **Not doing:** Runtime AST optimization.

```mermaid
flowchart LR
    W1["Wave 1"] --> W2A["Track 2A"]
    W1 --> W2B["Track 2B"]
    W2A --> W3["Wave 3"]
    W2B --> W3
```

### Commits

| # | Commit | Wave |
| ---: | :--- | :--- |
| 1 | `feat: add protocol types` | 1 |
| 2 | `feat: upgrade parser and lexer` | 2 |
| 3 | `feat: wire exports` | 3 |

## User Review Required

None.

## Open Questions

None currently blocking.

## Decisions

- **Q1 (2026-11-04):** A. Land in three commits.

## Execution Strategy & Parallelization

| Setting | Value |
| :--- | :--- |
| Orchestration | `/swarm` with 2 author workers (`workspace: "share"`) |

## Phased Implementation Plan

### Wave 1: Foundation [Sequential]
- **Model tier**: Claude Fable 5.1 High
Commit Wave 1 changes before spawning Wave 2 share workers.
- [ ] [MODIFY] [lib/types.py](file:///lib/types.py)
  - Add shared protocol types.

**Wave 1 Verification**: `pytest tests/test_types.py`

### Wave 2: Core Modules [Parallel]

#### Track 2A: Parser Module
- **Model tier**: Gemini Pro Next
- **Consumes**: `Wave 1: shared protocol types`
- **Produces**: `parse_input()`
- [ ] [MODIFY] [lib/parser.py](file:///lib/parser.py)
  - Update parser implementation.
- [ ] [NEW] [tests/test_parser.py](file:///tests/test_parser.py)
  - Add parser unit tests.

**Track 2A Verification**: `pytest tests/test_parser.py`

#### Track 2B: Lexer Module
- **Model tier**: Gemini Pro Next
- **Consumes**: `Wave 1: shared protocol types`
- **Produces**: `tokenize()`
- [ ] [MODIFY] [lib/lexer.py](file:///lib/lexer.py)
  - Update lexer implementation.
- [ ] [NEW] [tests/test_lexer.py](file:///tests/test_lexer.py)
  - Add lexer unit tests.

**Track 2B Verification**: `pytest tests/test_lexer.py`

**Wave 2 Verifier & Barrier Gate**:
- Merge Track 2A and Track 2B before Wave 3 starts.

### Wave 3: Integration [Sequential]
- **Model tier**: Claude Fable 5.1 High
- [ ] [MODIFY] [lib/types.py](file:///lib/types.py)
  - Export parser and lexer symbols.

**Wave 3 Verification**: `pytest`

## Verification Plan
- Run `pytest`
"""


LIGHTWEIGHT_PLAN = """# Fix Off-by-One in Retry Counter

## At a glance

- **Goal:** Fix the retry loop so it stops after 3 attempts.
- **Decisions needed from you:** none.
- **Not doing:** Changing backoff timing.

## User Review Required

None.

## Open Questions

None currently blocking.

## Proposed Changes

- [ ] [MODIFY] [lib/retry.py](file:///lib/retry.py)
  - Use `< max_retries` instead of `<= max_retries`.

## Verification Plan

- Run `pytest tests/test_retry.py`
"""


class TestPlanValidator(unittest.TestCase):
    def setUp(self) -> None:
        self.temp_dir = tempfile.mkdtemp()
        self.workspace = Path(self.temp_dir)

    def tearDown(self) -> None:
        shutil.rmtree(self.temp_dir, ignore_errors=True)

    def test_valid_plan_without_workspace(self) -> None:
        validator = PlanValidator(VALID_PLAN)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertEqual(errors, [])

    def test_missing_required_sections(self) -> None:
        invalid_plan = "# Title Only\n\nSome body text without sections."
        validator = PlanValidator(invalid_plan)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertTrue(len(errors) >= 3)
        messages = [e.message for e in errors]
        self.assertTrue(any("User Review" in m for m in messages))
        self.assertTrue(any("Proposed Changes" in m for m in messages))
        self.assertTrue(any("Verification Plan" in m for m in messages))

    def test_unclosed_code_block(self) -> None:
        broken_code_block = VALID_PLAN + "\n\n```python\ndef test():\n    pass\n"
        validator = PlanValidator(broken_code_block)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertTrue(any("Unclosed code fence" in e.message for e in errors))

    def test_placeholder_detection(self) -> None:
        plan_with_todo = VALID_PLAN.replace(
            "Add `invalidate_key()` method.",
            "TODO: implement cache method later",
        )
        validator = PlanValidator(plan_with_todo, strict=False)
        issues = validator.validate()
        warnings = [issue for issue in issues if not issue.is_error]
        self.assertTrue(any("Unresolved placeholder" in w.message for w in warnings))

        strict_validator = PlanValidator(plan_with_todo, strict=True)
        strict_issues = strict_validator.validate()
        strict_errors = [issue for issue in strict_issues if issue.is_error]
        self.assertTrue(
            any("Unresolved placeholder" in e.message for e in strict_errors)
        )

    def test_checkbox_heading_is_rejected(self) -> None:
        plan_with_checkbox_heading = VALID_PLAN.replace(
            "- [ ] [MODIFY] [lib/cache.py](file:///lib/cache.py)",
            "- [ ] #### [MODIFY] [lib/cache.py](file:///lib/cache.py)",
        )
        validator = PlanValidator(plan_with_checkbox_heading)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertTrue(
            any("task list item contains heading hashes" in e.message for e in errors)
        )

    def test_workspace_file_verification_modify_exists(self) -> None:
        lib_dir = self.workspace / "lib"
        lib_dir.mkdir(parents=True)
        (lib_dir / "cache.py").write_text("# cache", encoding="utf-8")

        plan = LIGHTWEIGHT_PLAN.replace(
            "[lib/retry.py](file:///lib/retry.py)",
            f"[{self.workspace / 'lib/cache.py'}](file://{self.workspace / 'lib/cache.py'})",
        )
        validator = PlanValidator(plan, workspace_dir=self.workspace)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertEqual(errors, [])

    def test_workspace_file_verification_modify_hallucinated(self) -> None:
        missing_file = self.workspace / "lib/nonexistent.py"
        plan = LIGHTWEIGHT_PLAN.replace(
            "[lib/retry.py](file:///lib/retry.py)",
            f"[{missing_file}](file://{missing_file})",
        )
        validator = PlanValidator(plan, workspace_dir=self.workspace)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertTrue(any("does not exist on disk" in e.message for e in errors))

    def test_workspace_file_verification_new_already_exists(self) -> None:
        existing_file = self.workspace / "already_exists.py"
        existing_file.write_text("# exists", encoding="utf-8")

        plan = LIGHTWEIGHT_PLAN.replace(
            "[MODIFY] [lib/retry.py](file:///lib/retry.py)",
            f"[NEW] [{existing_file}](file://{existing_file})",
        )
        validator = PlanValidator(plan, workspace_dir=self.workspace)
        issues = validator.validate()
        warnings = [issue for issue in issues if not issue.is_error]
        self.assertTrue(any("already exists on disk" in w.message for w in warnings))

    def test_parallel_wave_disjoint_tracks_valid(self) -> None:
        validator = PlanValidator(VALID_PARALLEL_WAVE_PLAN, strict=True)
        issues = validator.validate()
        self.assertEqual(issues, [])

    def test_parallel_wave_file_collision_is_error(self) -> None:
        colliding_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "- [ ] [MODIFY] [lib/lexer.py](file:///lib/lexer.py)",
            "- [ ] [MODIFY] `lib/parser.py`",
        )
        validator = PlanValidator(colliding_plan)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertEqual(len(errors), 1)
        self.assertIn("Parallel file collision in Wave 2", errors[0].message)
        self.assertIn("Track 2A", errors[0].message)
        self.assertIn("Track 2B", errors[0].message)
        self.assertIn("lib/parser.py", errors[0].message)

    def test_inline_parallel_wave_tag_collision_is_error(self) -> None:
        inline_plan = """# Inline Wave Plan

## At a glance

- **Goal:** Split phase work across two parallel slices.
- **Decisions needed from you:** none.
- **Not doing:** Sequential fallback.

## User Review Required
None.

## Phased Implementation Plan

### Phase 2A: First Slice [Parallel: Wave 2]
- **Model tier**: Gemini Pro Next
- [ ] [MODIFY] [src/shared.py](file:///src/shared.py)
**Phase 2A Verification**: `pytest tests/test_a.py`

### Phase 2B: Second Slice [Parallel: Wave 2]
- **Model tier**: Gemini Pro Next
- [ ] [MODIFY] [src/shared.py](file:///src/shared.py)
**Phase 2B Verification**: `pytest tests/test_b.py`

## Verification Plan
- `pytest`
"""
        validator = PlanValidator(inline_plan)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        self.assertEqual(len(errors), 1)
        self.assertIn("Parallel file collision in Wave 2", errors[0].message)
        self.assertIn("Phase 2A", errors[0].message)
        self.assertIn("Phase 2B", errors[0].message)

    def test_sequential_waves_touching_same_file_is_valid(self) -> None:
        plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "- [ ] [MODIFY] [lib/parser.py](file:///lib/parser.py)",
            "- [ ] [MODIFY] [lib/types.py](file:///lib/types.py)",
        )
        validator = PlanValidator(plan, strict=True)
        issues = validator.validate()
        self.assertEqual(issues, [])

    def test_parallel_track_missing_verification_warning_and_strict_error(self) -> None:
        missing_verif_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "**Track 2B Verification**: `pytest tests/test_lexer.py`\n",
            "",
        )
        validator = PlanValidator(missing_verif_plan, strict=False)
        issues = validator.validate()
        errors = [issue for issue in issues if issue.is_error]
        warnings = [issue for issue in issues if not issue.is_error]
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("Track 2B", warnings[0].message)
        self.assertIn("missing a track verification command", warnings[0].message)

        strict_validator = PlanValidator(missing_verif_plan, strict=True)
        strict_issues = strict_validator.validate()
        strict_errors = [issue for issue in strict_issues if issue.is_error]
        self.assertEqual(len(strict_errors), 1)

    def test_at_a_glance_valid_with_diagram_and_commits_table(self) -> None:
        extra_table_rows = "\n".join(
            f"| {i} | repo | `feat: commit {i} with extra words in the table cell` | 1 |"
            for i in range(1, 35)
        )
        plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "| 3 | `feat: wire exports` | 3 |",
            "| 3 | `feat: wire exports` | 3 |\n" + extra_table_rows,
        )
        validator = PlanValidator(plan)
        errors = [issue for issue in validator.validate() if issue.is_error]
        self.assertEqual(errors, [])

    def test_at_a_glance_missing_or_not_first_or_over_budget_is_error(self) -> None:
        no_glance = VALID_PLAN.replace("## At a glance\n", "## Overview\n")
        errors = [i for i in PlanValidator(no_glance).validate() if i.is_error]
        self.assertTrue(any("At a glance" in e.message for e in errors))

        reordered = (
            "# Feature\n\n## User Review Required\n\nNone.\n\n"
            + VALID_PLAN.split("# Feature: Add Cache Invalidation\n\n", 1)[1]
        )
        errors = [i for i in PlanValidator(reordered).validate() if i.is_error]
        self.assertTrue(any("first '##' section" in e.message for e in errors))

        missing_field = VALID_PARALLEL_WAVE_PLAN.replace(
            "- **Biggest risk:** Shared protocol type drift between parser and lexer.\n",
            "",
        )
        errors = [i for i in PlanValidator(missing_field).validate() if i.is_error]
        self.assertTrue(any("missing required field" in e.message for e in errors))
        self.assertTrue(any("biggest risk" in e.message for e in errors))

        long_goal = " ".join(["short words here."] * 65)
        over_budget = VALID_PLAN.replace(
            "Add cache key invalidation with a 5-minute TTL.",
            long_goal,
        )
        errors = [i for i in PlanValidator(over_budget).validate() if i.is_error]
        self.assertTrue(any("field bullets total" in e.message for e in errors))

    def test_brief_readability_positive_and_negative(self) -> None:
        long_exec_sentence = (
            "Update parser implementation with a deliberately verbose execution "
            "note that contains far more than twenty words in a single sentence "
            "so we confirm that execution sections are exempt from the brief "
            "sentence length check."
        )
        exec_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "Update parser implementation.",
            long_exec_sentence,
        )
        errors = [i for i in PlanValidator(exec_plan).validate() if i.is_error]
        self.assertEqual(errors, [])

        long_brief_sentence = (
            "This user review note is intentionally written as a single very "
            "long sentence with more than seventy words in it so that even when "
            "averaged together with the three short bullets in the At a glance "
            "section above the overall mean sentence length across all brief "
            "sections exceeds the twenty word readability threshold enforced by "
            "the implementation plan validator during automated checks."
        )
        bad_brief = LIGHTWEIGHT_PLAN.replace(
            "## User Review Required\n\nNone.",
            f"## User Review Required\n\n{long_brief_sentence}",
        )
        errors = [i for i in PlanValidator(bad_brief).validate() if i.is_error]
        readability_errors = [
            e for e in errors if "Brief sections average" in e.message
        ]
        self.assertTrue(
            readability_errors,
            f"Expected readability error, got: {errors}",
        )
        self.assertIn("Longest:", readability_errors[0].message)
        self.assertIn("This user review note is intentionally written", readability_errors[0].message)
        self.assertRegex(readability_errors[0].message, r"\b\d+w: '")

    def test_questions_positive_and_negative(self) -> None:
        with_question = VALID_PLAN.replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n"
            "- (Recommended) A: Yes. Consequence: callers can override TTL.\n"
            "- B: No. Consequence: simpler API.\n",
        )
        errors = [i for i in PlanValidator(with_question).validate() if i.is_error]
        self.assertEqual(errors, [])

        one_option = VALID_PLAN.replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n- (Recommended) A: Yes.\n",
        )
        errors = [i for i in PlanValidator(one_option).validate() if i.is_error]
        self.assertTrue(any("at least 2 options" in e.message for e in errors))

        no_rec = VALID_PLAN.replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n- A: Yes.\n- B: No.\n",
        )
        errors = [i for i in PlanValidator(no_rec).validate() if i.is_error]
        self.assertTrue(any("'(Recommended)' option" in e.message for e in errors))

        two_rec = VALID_PLAN.replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n"
            "- (Recommended) A: Yes.\n"
            "- (Recommended) B: No.\n",
        )
        errors = [i for i in PlanValidator(two_rec).validate() if i.is_error]
        self.assertTrue(any("'(Recommended)' option" in e.message for e in errors))

        free_bullet = VALID_PLAN.replace(
            "None currently blocking.",
            "- Should we make the TTL configurable?",
        )
        errors = [i for i in PlanValidator(free_bullet).validate() if i.is_error]
        self.assertTrue(any("free-form bullets" in e.message for e in errors))

    def test_pr_table_positive_and_negative(self) -> None:
        no_table = VALID_PARALLEL_WAVE_PLAN.replace(
            "### Commits\n\n"
            "| # | Commit | Wave |\n"
            "| ---: | :--- | :--- |\n"
            "| 1 | `feat: add protocol types` | 1 |\n"
            "| 2 | `feat: upgrade parser and lexer` | 2 |\n"
            "| 3 | `feat: wire exports` | 3 |\n\n",
            "",
        )
        errors = [i for i in PlanValidator(no_table).validate() if i.is_error]
        self.assertEqual(len(errors), 1)
        self.assertIn("no PR or Commits table", errors[0].message)

    def test_lightweight_plan_exemptions(self) -> None:
        validator = PlanValidator(LIGHTWEIGHT_PLAN, strict=True)
        self.assertTrue(validator.doc.is_lightweight)
        self.assertEqual(validator.validate(), [])

    def test_model_tiers_positive_and_negative_including_inline_track(self) -> None:
        missing_tier = VALID_PARALLEL_WAVE_PLAN.replace(
            "#### Track 2B: Lexer Module\n- **Model tier**: Gemini Pro Next\n",
            "#### Track 2B: Lexer Module\n",
        )
        errors = [i for i in PlanValidator(missing_tier).validate() if i.is_error]
        self.assertEqual(len(errors), 1)
        self.assertIn("Track 2B", errors[0].message)
        self.assertIn("Model tier", errors[0].message)

        inline_missing_tier = """# Inline Wave Plan

## At a glance

- **Goal:** Split phase work across two parallel slices.
- **Decisions needed from you:** none.
- **Not doing:** Sequential fallback.

## User Review Required
None.

## Phased Implementation Plan

### Phase 2A: First Slice [Parallel: Wave 2]
- **Model tier**: Gemini Pro Next
- [ ] [MODIFY] [src/a.py](file:///src/a.py)
**Phase 2A Verification**: `pytest tests/test_a.py`

### Phase 2B: Second Slice [Parallel: Wave 2]
- [ ] [MODIFY] [src/b.py](file:///src/b.py)
**Phase 2B Verification**: `pytest tests/test_b.py`

## Verification Plan
- `pytest`
"""
        errors = [
            i for i in PlanValidator(inline_missing_tier).validate() if i.is_error
        ]
        self.assertEqual(len(errors), 1)
        self.assertIn("Phase 2B", errors[0].message)
        self.assertIn("Model tier", errors[0].message)

    def test_parallel_orchestration_with_swarm_or_workflow_has_no_warning(self) -> None:
        validator = PlanValidator(VALID_PARALLEL_WAVE_PLAN)
        issues = validator.validate()
        self.assertEqual(issues, [])

        alt_heading_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "## Execution Strategy & Parallelization\n\n"
            "| Setting | Value |\n"
            "| :--- | :--- |\n"
            '| Orchestration | `/swarm` with 2 author workers (`workspace: "share"`) |',
            "### Execution & Verification Strategy\n\n"
            "| Setting | Value |\n"
            "| :--- | :--- |\n"
            "| Orchestration | `/run-workflow` (`parallel()` script) |",
        )
        alt_issues = PlanValidator(alt_heading_plan).validate()
        self.assertEqual(alt_issues, [])

    def test_parallel_orchestration_missing_swarm_emits_warning(self) -> None:
        no_swarm_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            '| Orchestration | `/swarm` with 2 author workers (`workspace: "share"`) |',
            "| Orchestration | Sequential single agent |",
        )
        issues = PlanValidator(no_swarm_plan).validate()
        errors = [i for i in issues if i.is_error]
        warnings = [i for i in issues if not i.is_error]
        self.assertEqual(errors, [])
        self.assertEqual(len(warnings), 1)
        self.assertEqual(
            warnings[0].message,
            "Plan contains parallel waves but Execution Strategy does not specify /swarm or /run-workflow orchestration.",
        )

    def test_parallel_orchestration_single_wave_sequential_plan_no_warning(
        self,
    ) -> None:
        single_wave_plan = VALID_PLAN.replace(
            "### Cache Subsystem\n",
            "### Wave 1: Cache Subsystem [Sequential]\n- **Model tier**: Claude Fable 5.1 High\n",
        )
        issues = PlanValidator(single_wave_plan).validate()
        self.assertEqual(issues, [])

    def test_cli_human_output_next_line_and_quiet(self) -> None:
        lightweight_file = self.workspace / "lightweight.md"
        lightweight_file.write_text(VALID_PLAN, encoding="utf-8")

        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = main([str(lightweight_file)])
        self.assertEqual(exit_code, 0)
        self.assertIn(NEXT_STEP_LIGHTWEIGHT_ZERO_Q, buf.getvalue())

        standard_file = self.workspace / "standard.md"
        standard_file.write_text(VALID_PARALLEL_WAVE_PLAN, encoding="utf-8")
        std_buf = io.StringIO()
        with redirect_stdout(std_buf):
            std_code = main([str(standard_file)])
        self.assertEqual(std_code, 0)
        self.assertIn(NEXT_STEP_STANDARD_ZERO_Q, std_buf.getvalue())

        question_plan = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 1 (Q1).",
        ).replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n"
            "- (Recommended) A: Yes. Consequence: callers can override TTL.\n"
            "- B: No. Consequence: simpler API.\n",
        )
        question_file = self.workspace / "question.md"
        question_file.write_text(question_plan, encoding="utf-8")
        q_buf = io.StringIO()
        with redirect_stdout(q_buf):
            q_code = main([str(question_file)])
        self.assertEqual(q_code, 0)
        self.assertIn(NEXT_STEP_MESSAGE, q_buf.getvalue())

        quiet_buf = io.StringIO()
        with redirect_stdout(quiet_buf):
            quiet_code = main([str(lightweight_file), "--quiet"])
        self.assertEqual(quiet_code, 0)
        self.assertEqual(quiet_buf.getvalue(), "")

        bad_file = self.workspace / "bad.md"
        bad_file.write_text("# Broken\n", encoding="utf-8")
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with redirect_stdout(out_buf), redirect_stderr(err_buf):
            bad_code = main([str(bad_file)])
        self.assertEqual(bad_code, 1)
        self.assertNotIn("NEXT:", out_buf.getvalue())

    def test_cli_json_output(self) -> None:
        lightweight_file = self.workspace / "lightweight.md"
        lightweight_file.write_text(VALID_PLAN, encoding="utf-8")

        buf = io.StringIO()
        with redirect_stdout(buf):
            exit_code = main([str(lightweight_file), "--json"])

        self.assertEqual(exit_code, 0)
        data = json.loads(buf.getvalue())
        self.assertTrue(data["valid"])
        self.assertEqual(data["errors"], [])
        self.assertEqual(data["file_action_count"], 2)
        self.assertEqual(data["next_step"], NEXT_STEP_LIGHTWEIGHT_ZERO_Q)

        standard_3file_plan = VALID_PLAN.replace(
            "- [ ] [NEW] [lib/ttl.py](file:///lib/ttl.py)\n  - Implement time-to-live helper.",
            "- [ ] [NEW] [lib/ttl.py](file:///lib/ttl.py)\n  - Implement time-to-live helper.\n"
            "- [ ] [MODIFY] [lib/evict.py](file:///lib/evict.py)\n  - Wire eviction hook.",
        )
        standard_file = self.workspace / "standard.md"
        standard_file.write_text(standard_3file_plan, encoding="utf-8")
        std_buf = io.StringIO()
        with redirect_stdout(std_buf):
            std_code = main([str(standard_file), "--json"])
        self.assertEqual(std_code, 0)
        std_data = json.loads(std_buf.getvalue())
        self.assertEqual(std_data["file_action_count"], 3)
        self.assertEqual(std_data["next_step"], NEXT_STEP_STANDARD_ZERO_Q)

        wave_file = self.workspace / "wave.md"
        wave_file.write_text(VALID_PARALLEL_WAVE_PLAN, encoding="utf-8")
        wave_buf = io.StringIO()
        with redirect_stdout(wave_buf):
            wave_code = main([str(wave_file), "--json"])
        self.assertEqual(wave_code, 0)
        self.assertEqual(
            json.loads(wave_buf.getvalue())["next_step"], NEXT_STEP_STANDARD_ZERO_Q
        )

        question_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 1 (Q1).",
        ).replace(
            "None currently blocking.",
            "### Q1: Split into two PRs instead of three commits?\n"
            "- (Recommended) A: Keep three commits. Consequence: matches wave barriers.\n"
            "- B: Split into two PRs. Consequence: separate reviews.\n",
        )
        question_file = self.workspace / "question.md"
        question_file.write_text(question_plan, encoding="utf-8")
        q_buf = io.StringIO()
        with redirect_stdout(q_buf):
            q_code = main([str(question_file), "--json"])
        self.assertEqual(q_code, 0)
        self.assertEqual(json.loads(q_buf.getvalue())["next_step"], NEXT_STEP_MESSAGE)

        quiet_buf = io.StringIO()
        with redirect_stdout(quiet_buf):
            quiet_code = main([str(lightweight_file), "--json", "--quiet"])
        self.assertEqual(quiet_code, 0)
        quiet_data = json.loads(quiet_buf.getvalue())
        self.assertNotIn("next_step", quiet_data)

    def test_pr_table_with_narrow_gfm_separators_passes(self) -> None:
        narrow_table_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "| ---: | :--- | :--- |",
            "| --: | - | :-- |",
        )
        issues = PlanValidator(narrow_table_plan, strict=True).validate()
        self.assertEqual(issues, [])

    def test_track_verification_subheading_and_sequential_track_exempt(self) -> None:
        plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "### Wave 1: Foundation [Sequential]\n",
            "### Wave 1: Foundation [Sequential]\n#### Track 1A: Substep\n",
        )
        plan = plan.replace(
            "- **Model tier**: Gemini Pro Next\n"
            "- [ ] [MODIFY] [lib/parser.py](file:///lib/parser.py)",
            "- **Model tier:** Gemini Pro Next\n"
            "- [ ] [MODIFY] [lib/parser.py](file:///lib/parser.py)",
        )
        plan = plan.replace(
            "**Track 2A Verification**: `pytest tests/test_parser.py`",
            "##### Track Verification\n- Run `pytest tests/test_parser.py`",
        )
        plan = plan.replace(
            "**Track 2B Verification**: `pytest tests/test_lexer.py`",
            "#### Track 2B Verification\n- Run `pytest tests/test_lexer.py`",
        )
        issues = PlanValidator(plan, strict=True).validate()
        self.assertEqual(issues, [])

    def test_cross_wave_new_then_modify_delete_and_rename_pass(self) -> None:
        lib_dir = self.workspace / "lib"
        tests_dir = self.workspace / "tests"
        lib_dir.mkdir(parents=True)
        tests_dir.mkdir(parents=True)
        for name in ("types.py", "parser.py", "lexer.py"):
            (lib_dir / name).write_text("# ok", encoding="utf-8")

        created_file = lib_dir / "protocol_v2.py"
        plan = VALID_PARALLEL_WAVE_PLAN
        for rel in (
            "lib/types.py",
            "lib/parser.py",
            "lib/lexer.py",
            "tests/test_parser.py",
            "tests/test_lexer.py",
        ):
            full = self.workspace / rel
            plan = plan.replace(f"[{rel}](file:///{rel})", f"[{rel}](file://{full})")

        cross_wave_plan = plan.replace(
            f"- [ ] [MODIFY] [lib/types.py](file://{lib_dir / 'types.py'})\n"
            "  - Add shared protocol types.",
            f"- [ ] [NEW] [protocol_v2.py](file://{created_file})\n"
            "  - Create shared protocol v2 types.",
        ).replace(
            f"- [ ] [MODIFY] [lib/types.py](file://{lib_dir / 'types.py'})\n"
            "  - Export parser and lexer symbols.",
            f"- [ ] [MODIFY] [protocol_v2.py](file://{created_file})\n"
            "  - Export parser and lexer symbols.\n"
            f"- [ ] [RENAME] [protocol_v2.py](file://{created_file}) -> lib/protocol.py",
        )
        issues = PlanValidator(
            cross_wave_plan, workspace_dir=self.workspace, strict=True
        ).validate()
        self.assertEqual(issues, [])

        wrong_order_plan = plan.replace(
            f"- [ ] [MODIFY] [lib/types.py](file://{lib_dir / 'types.py'})\n"
            "  - Add shared protocol types.",
            f"- [ ] [MODIFY] [protocol_v2.py](file://{created_file})\n"
            "  - Update before creation.",
        ).replace(
            f"- [ ] [MODIFY] [lib/types.py](file://{lib_dir / 'types.py'})\n"
            "  - Export parser and lexer symbols.",
            f"- [ ] [NEW] [protocol_v2.py](file://{created_file})\n"
            "  - Create too late.",
        )
        wrong_errors = [
            i
            for i in PlanValidator(
                wrong_order_plan, workspace_dir=self.workspace
            ).validate()
            if i.is_error
        ]
        self.assertEqual(len(wrong_errors), 1)
        self.assertIn(
            "File marked [MODIFY] does not exist on disk", wrong_errors[0].message
        )

    def test_rename_source_validation(self) -> None:
        lib_dir = self.workspace / "lib"
        lib_dir.mkdir(parents=True)
        existing_src = lib_dir / "old_retry.py"
        existing_src.write_text("# retry", encoding="utf-8")
        missing_src = lib_dir / "missing_retry.py"

        ok_plan = LIGHTWEIGHT_PLAN.replace(
            "- [ ] [MODIFY] [lib/retry.py](file:///lib/retry.py)",
            f"- [ ] [RENAME] [{existing_src}](file://{existing_src}) -> lib/retry.py",
        )
        self.assertEqual(
            PlanValidator(
                ok_plan, workspace_dir=self.workspace, strict=True
            ).validate(),
            [],
        )

        bad_plan = LIGHTWEIGHT_PLAN.replace(
            "- [ ] [MODIFY] [lib/retry.py](file:///lib/retry.py)",
            f"- [ ] [RENAME] [{missing_src}](file://{missing_src}) -> lib/retry.py",
        )
        errors = [
            i
            for i in PlanValidator(bad_plan, workspace_dir=self.workspace).validate()
            if i.is_error
        ]
        self.assertEqual(len(errors), 1)
        self.assertIn("File marked [RENAME] does not exist on disk", errors[0].message)

    def test_prose_action_tokens_ignored(self) -> None:
        lib_dir = self.workspace / "lib"
        lib_dir.mkdir(parents=True)
        existing = lib_dir / "retry.py"
        existing.write_text("# retry", encoding="utf-8")

        plan = LIGHTWEIGHT_PLAN.replace(
            "[lib/retry.py](file:///lib/retry.py)",
            f"[lib/retry.py](file://{existing})",
        ).replace(
            "- Use `< max_retries` instead of `<= max_retries`.",
            "- Do not [MODIFY] decision_1_catalogs or [DELETE] legacy_table in this step.\n"
            "In prose, [NEW] phantom_file.py and [RENAME] ghost.py are descriptive text.",
        )
        validator = PlanValidator(plan, workspace_dir=self.workspace, strict=True)
        self.assertEqual(validator.doc.file_action_count, 1)
        self.assertEqual(validator.validate(), [])

    def test_glance_question_consistency_positive_negative_and_post_decision(
        self,
    ) -> None:
        consistent_open = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 1 (Q1).",
        ).replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n"
            "- (Recommended) A: Yes. Consequence: flexible.\n"
            "- B: No. Consequence: simpler.\n",
        )
        self.assertEqual(PlanValidator(consistent_open, strict=True).validate(), [])

        post_decision = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** none. Recorded (Q1).",
        )
        self.assertEqual(PlanValidator(post_decision, strict=True).validate(), [])

        zero_prefix = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 0 (Q1 resolved under Decisions).",
        )
        self.assertEqual(PlanValidator(zero_prefix, strict=True).validate(), [])

        stale_none = VALID_PLAN.replace(
            "None currently blocking.",
            "### Q1: Should TTL be configurable?\n"
            "- (Recommended) A: Yes. Consequence: flexible.\n"
            "- B: No. Consequence: simpler.\n",
        )
        issues = PlanValidator(stale_none, strict=False).validate()
        self.assertEqual([i for i in issues if i.is_error], [])
        self.assertEqual(len(issues), 1)
        self.assertIn("Decisions needed from you", issues[0].message)
        strict_errors = [
            i for i in PlanValidator(stale_none, strict=True).validate() if i.is_error
        ]
        self.assertEqual(len(strict_errors), 1)

        stale_qref = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 2 (Q1, Q2).",
        )
        qref_issues = PlanValidator(stale_qref, strict=False).validate()
        self.assertEqual([i for i in qref_issues if i.is_error], [])
        self.assertEqual(len(qref_issues), 1)
        self.assertIn("0 open questions", qref_issues[0].message)
        self.assertEqual(
            len(
                [
                    i
                    for i in PlanValidator(stale_qref, strict=True).validate()
                    if i.is_error
                ]
            ),
            1,
        )

    def test_prose_rules_em_dash_prose_vs_code(self) -> None:
        backticked = VALID_PLAN.replace(
            "Add `invalidate_key()` method.",
            "Strip inline em-dashes (`\u2014`) and double-backticked `` `\u2014` `` tokens.\n\n"
            "```python\nX = '\u2014'\n```",
        )
        self.assertEqual(PlanValidator(backticked, strict=True).validate(), [])

        prose_em_dash = VALID_PLAN.replace(
            "Add `invalidate_key()` method.",
            "Add `invalidate_key()` \u2014 invalidating `stale` entries immediately.",
        )
        default_issues = PlanValidator(prose_em_dash, strict=False).validate()
        self.assertEqual([i for i in default_issues if i.is_error], [])
        self.assertEqual(len(default_issues), 1)
        self.assertIn("Em-dash", default_issues[0].message)

        strict_issues = PlanValidator(prose_em_dash, strict=True).validate()
        self.assertEqual(len([i for i in strict_issues if i.is_error]), 1)

    def test_prose_rules_default_option_prefix_vs_legitimate_prose(self) -> None:
        legit_default = VALID_PLAN.replace(
            "- **Decisions needed from you:** none.",
            "- **Decisions needed from you:** 1 (Q1).",
        ).replace(
            "None currently blocking.",
            "### Q1: Should the cache be on by default?\n"
            "- (Recommended) A: Keep the 5-minute TTL default.\n"
            "- B: Disable by default.\n",
        )
        self.assertEqual(PlanValidator(legit_default, strict=True).validate(), [])

        bad_default_prefix = legit_default.replace(
            "- B: Disable by default.\n",
            "- B: Disable by default.\n- (default) C: Use a 1-minute TTL.\n",
        )
        warnings = PlanValidator(bad_default_prefix, strict=False).validate()
        self.assertEqual([i for i in warnings if i.is_error], [])
        self.assertEqual(len(warnings), 1)
        self.assertIn("'(default)' prefix", warnings[0].message)

        strict_errors = [
            i
            for i in PlanValidator(bad_default_prefix, strict=True).validate()
            if i.is_error
        ]
        self.assertEqual(len(strict_errors), 1)

    def test_repeatable_workspace_cli_and_extra_workspaces(self) -> None:
        ws2_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ws2_dir, True)

        (self.workspace / "lib").mkdir(parents=True)
        (self.workspace / "lib/cache.py").write_text("# ws1", encoding="utf-8")
        (ws2_dir / "pkg").mkdir(parents=True)
        ws2_file = ws2_dir / "pkg/remote.py"
        ws2_file.write_text("# ws2", encoding="utf-8")

        multi_ws_plan = VALID_PLAN.replace(
            "- [ ] [MODIFY] [lib/cache.py](file:///lib/cache.py)",
            "- [ ] [MODIFY] `lib/cache.py`",
        ).replace(
            "- [ ] [NEW] [lib/ttl.py](file:///lib/ttl.py)",
            f"- [ ] [MODIFY] [pkg/remote.py](file://{ws2_file})",
        )
        plan_file = self.workspace / "multi_plan.md"
        plan_file.write_text(multi_ws_plan, encoding="utf-8")

        out_buf = io.StringIO()
        with redirect_stdout(out_buf):
            code = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--workspace",
                    str(ws2_dir),
                    "--strict",
                ]
            )
        self.assertEqual(code, 0)

        err_buf = io.StringIO()
        with redirect_stderr(err_buf):
            bad_ws_code = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--workspace",
                    str(self.workspace / "does_not_exist"),
                ]
            )
        self.assertEqual(bad_ws_code, 2)

    def test_out_of_workspace_parallel_track_warning_and_strict_error(self) -> None:
        ws2_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ws2_dir, True)

        (self.workspace / "lib").mkdir(parents=True)
        (self.workspace / "tests").mkdir(parents=True)
        (self.workspace / "lib/types.py").write_text("# types", encoding="utf-8")
        (self.workspace / "lib/parser.py").write_text("# parser", encoding="utf-8")
        (ws2_dir / "lib").mkdir(parents=True)
        (ws2_dir / "tests").mkdir(parents=True)
        (ws2_dir / "lib/lexer.py").write_text("# lexer", encoding="utf-8")

        plan = (
            VALID_PARALLEL_WAVE_PLAN.replace(
                "[lib/types.py](file:///lib/types.py)",
                f"[lib/types.py](file://{self.workspace / 'lib/types.py'})",
            )
            .replace(
                "[lib/parser.py](file:///lib/parser.py)",
                f"[lib/parser.py](file://{self.workspace / 'lib/parser.py'})",
            )
            .replace(
                "[tests/test_parser.py](file:///tests/test_parser.py)",
                f"[tests/test_parser.py](file://{self.workspace / 'tests/test_parser.py'})",
            )
            .replace(
                "[lib/lexer.py](file:///lib/lexer.py)",
                f"[lib/lexer.py](file://{ws2_dir / 'lib/lexer.py'})",
            )
            .replace(
                "[tests/test_lexer.py](file:///tests/test_lexer.py)",
                f"[tests/test_lexer.py](file://{self.workspace / 'tests/test_lexer.py'})",
            )
        )

        issues = PlanValidator(
            plan,
            workspace_dir=self.workspace,
            strict=False,
            extra_workspaces=(ws2_dir,),
        ).validate()
        self.assertEqual([i for i in issues if i.is_error], [])
        self.assertEqual(len(issues), 1)
        self.assertIn("Track 2B", issues[0].message)
        self.assertIn("outside primary workspace", issues[0].message)

        strict_issues = PlanValidator(
            plan,
            workspace_dir=self.workspace,
            strict=True,
            extra_workspaces=(ws2_dir,),
        ).validate()
        self.assertEqual(len([i for i in strict_issues if i.is_error]), 1)

    def test_relative_path_resolves_against_extra_workspaces(self) -> None:
        ws2_dir = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, ws2_dir, ignore_errors=True)
        (ws2_dir / "pkg").mkdir(parents=True)
        (ws2_dir / "pkg/remote.py").write_text("# remote", encoding="utf-8")

        plan = LIGHTWEIGHT_PLAN.replace(
            "[lib/retry.py](file:///lib/retry.py)", "`pkg/remote.py`"
        )
        issues = PlanValidator(
            plan,
            workspace_dir=self.workspace,
            strict=True,
            extra_workspaces=(ws2_dir,),
        ).validate()
        self.assertEqual(issues, [])

    def test_validate_does_not_reparse_unchanged_content(self) -> None:
        from plan_model import parse_plan as real_parse

        with mock.patch("validate_plan.parse_plan", wraps=real_parse) as mock_parse:
            validator = PlanValidator(VALID_PLAN)
            self.assertEqual(mock_parse.call_count, 1)
            validator.validate()
            self.assertEqual(mock_parse.call_count, 1)
            validator.content = LIGHTWEIGHT_PLAN
            validator.validate()
            self.assertEqual(mock_parse.call_count, 2)

    def test_track_verification_scope_unscoped_vs_scoped(self) -> None:
        unscoped_cases = [
            "ruff check .",
            "uvx ruff check .",
            "uv run pytest",
            "pytest -q",
            "cargo clippy",
            "eslint .",
            "(ruff check .)",
            "(cd sub && pytest) && ruff check .",
            "cd /tmp/worktree && ruff check .",
            "npx --package eslint eslint .",
        ]
        for cmd in unscoped_cases:
            plan = VALID_PARALLEL_WAVE_PLAN.replace(
                "**Track 2A Verification**: `pytest tests/test_parser.py`",
                f"**Track 2A Verification**: `{cmd}`",
            )
            issues = PlanValidator(plan, strict=False).validate()
            self.assertEqual(
                len(
                    [
                        i
                        for i in issues
                        if not i.is_error and "unscoped" in i.message.lower()
                    ]
                ),
                1,
                f"Expected unscoped warning for {cmd!r}, got {issues}",
            )
            strict_errors = [
                i for i in PlanValidator(plan, strict=True).validate() if i.is_error
            ]
            self.assertEqual(
                len(strict_errors), 1, f"Expected strict error for {cmd!r}"
            )

        scoped_cases = [
            "ruff check --config ruff.toml lib/parser.py",
            "uvx ruff check lib/parser.py",
            "pytest -k test_parse",
            "cargo clippy -p parser",
            "uv run --directory python/pkg_a pytest",
            "uv run --package pkg_a pytest",
            "pnpm --filter @scope/pkg_a eslint .",
            "env -C python/pkg_a pytest",
            "yarn --cwd web eslint .",
            "cd python/pkg_a && pytest",
            "(cd python/pkg_a && ruff check .)",
        ]
        for cmd in scoped_cases:
            plan = VALID_PARALLEL_WAVE_PLAN.replace(
                "**Track 2A Verification**: `pytest tests/test_parser.py`",
                f"**Track 2A Verification**: `{cmd}`",
            )
            issues = PlanValidator(plan, strict=True).validate()
            self.assertEqual(
                issues, [], f"Unexpected issue for scoped {cmd!r}: {issues}"
            )

    def test_check_tools_opt_in_and_missing_binary_or_script(self) -> None:
        (self.workspace / "scripts").mkdir(parents=True)
        (self.workspace / "scripts/existing.py").write_text("# ok", encoding="utf-8")
        (self.workspace / "sub").mkdir(parents=True)
        (self.workspace / "sub/local.py").write_text("# ok", encoding="utf-8")
        (self.workspace / "lib").mkdir(parents=True)
        (self.workspace / "tests").mkdir(parents=True)
        (self.workspace / "lib/types.py").write_text("# ok", encoding="utf-8")
        (self.workspace / "lib/parser.py").write_text("# ok", encoding="utf-8")
        (self.workspace / "lib/lexer.py").write_text("# ok", encoding="utf-8")
        fake_bin = self.workspace / "bin/fake_uvx"
        fake_bin.parent.mkdir(parents=True)
        fake_bin.write_text("#!/bin/sh\n", encoding="utf-8")

        ws_plan = VALID_PARALLEL_WAVE_PLAN.replace(
            "file:///lib/", f"file://{self.workspace}/lib/"
        ).replace("file:///tests/", f"file://{self.workspace}/tests/")

        plan_missing_bin = ws_plan.replace(
            "**Track 2A Verification**: `pytest tests/test_parser.py`",
            "**Track 2A Verification**: `no_such_runner_xyz tests/test_parser.py`",
        )
        # Opt-in: disabled by default
        self.assertEqual(
            PlanValidator(
                plan_missing_bin, workspace_dir=self.workspace, strict=True
            ).validate(),
            [],
        )
        with mock.patch(
            "validate_plan.shutil.which",
            side_effect=lambda b: "/usr/bin/" + b if b == "pytest" else None,
        ):
            issues = PlanValidator(
                plan_missing_bin,
                workspace_dir=self.workspace,
                strict=False,
                check_tools=True,
            ).validate()
            self.assertEqual(len(issues), 1)
            self.assertFalse(issues[0].is_error)
            self.assertIn("no_such_runner_xyz", issues[0].message)

        # Complex valid command: tilde path, env wrapper, python3 -m, planned [NEW] script,
        # cd subdir, uncreated worktree cd fallback, quoted '|' in jq, and prose wrapper.
        plan_complex = (
            ws_plan.replace(
                f"- [ ] [MODIFY] [lib/types.py](file://{self.workspace}/lib/types.py)",
                f"- [ ] [MODIFY] [lib/types.py](file://{self.workspace}/lib/types.py)\n- [ ] [NEW] [scripts/planned_new.py](file://{self.workspace}/scripts/planned_new.py)",
                1,
            )
            .replace(
                "**Wave 1 Verification**: `pytest tests/test_types.py`",
                "**Wave 1 Verification**: Run `(cd sub && env FOO=1 python3 local.py) && uv run --directory sub python3 local.py && command -v python3 && python3 \"$f\" && python3 -m unittest && python3 -c 'print(1)'` to verify.",
            )
            .replace(
                "**Track 2A Verification**: `pytest tests/test_parser.py`",
                "**Track 2A Verification**: `cd /nonexistent/worktree_2a && python3 scripts/existing.py | jq -e '(.a | length) == 0'` (plus Dart MCP `run_tests`)",
            )
            .replace(
                "**Track 2B Verification**: `pytest tests/test_lexer.py`",
                "**Track 2B Verification**: `~/fake_uvx ruff check lib/lexer.py && out=$(python3 scripts/planned_new.py)`",
            )
        )
        with (
            mock.patch(
                "validate_plan.shutil.which",
                side_effect=lambda b: (
                    f"/usr/bin/{b}"
                    if b in {"python3", "env", "jq", "pytest", "uv"}
                    else None
                ),
            ),
            mock.patch(
                "validate_plan.os.path.expanduser",
                side_effect=lambda p: str(fake_bin) if p == "~/fake_uvx" else p,
            ),
        ):
            issues = PlanValidator(
                plan_complex,
                workspace_dir=self.workspace,
                strict=True,
                check_tools=True,
            ).validate()
            self.assertEqual(issues, [])

        # Missing script flagged under --check-tools
        plan_missing_script = ws_plan.replace(
            "**Track 2A Verification**: `pytest tests/test_parser.py`",
            "**Track 2A Verification**: `python3 scripts/missing_script.py`",
        )
        with mock.patch(
            "validate_plan.shutil.which",
            side_effect=lambda b: (
                f"/usr/bin/{b}" if b in {"python3", "pytest"} else None
            ),
        ):
            issues = PlanValidator(
                plan_missing_script,
                workspace_dir=self.workspace,
                strict=True,
                check_tools=True,
            ).validate()
            self.assertEqual(len(issues), 1)
            self.assertIn("missing_script.py", issues[0].message)

    def test_parallel_handoff_gates_barrier_and_share_commit(self) -> None:
        no_barrier = VALID_PARALLEL_WAVE_PLAN.replace(
            "**Wave 2 Verifier & Barrier Gate**:\n- Merge Track 2A and Track 2B before Wave 3 starts.",
            "",
        )
        issues = PlanValidator(no_barrier, strict=False).validate()
        self.assertEqual(len(issues), 1)
        self.assertIn("barrier", issues[0].message.lower())

        no_commit_handoff = VALID_PARALLEL_WAVE_PLAN.replace(
            "Commit Wave 1 changes before spawning Wave 2 share workers.", ""
        )
        issues = PlanValidator(no_commit_handoff, strict=False).validate()
        self.assertEqual(len(issues), 1)
        self.assertIn("share", issues[0].message.lower())

        # Non-share dedicated worktrees should not require share commit warning
        worktree_strategy = no_commit_handoff.replace(
            '`workspace: "share"`', "dedicated linked git worktrees"
        )
        self.assertEqual(PlanValidator(worktree_strategy, strict=True).validate(), [])

        # HTML comment mentioning workspace: "share" should not trigger share commit warning
        comment_only_share = worktree_strategy.replace(
            "dedicated linked git worktrees",
            'dedicated linked git worktrees\n<!-- Note: `workspace: "share"` isolates only the primary repo. -->',
        )
        self.assertEqual(PlanValidator(comment_only_share, strict=True).validate(), [])

    def test_track_interfaces_multi_wave_vs_single_wave(self) -> None:
        missing_iface = VALID_PARALLEL_WAVE_PLAN.replace(
            "- **Consumes**: `Wave 1: shared protocol types`\n- **Produces**: `parse_input()`\n",
            "",
        )
        issues = PlanValidator(missing_iface, strict=False).validate()
        self.assertEqual(len(issues), 1)
        self.assertIn("Consumes", issues[0].message)
        self.assertEqual(len(PlanValidator(missing_iface, strict=True).validate()), 1)

        # Single-wave parallel plan is exempt from Consumes/Produces warning
        single_wave = """# Single Wave Parallel Plan

## At a glance

- **Goal:** Refactor two independent modules in parallel.
- **Shape:** 1 wave with 2 parallel tracks.
- **Decisions needed from you:** none.
- **Biggest risk:** None.
- **Not doing:** Cross-module changes.

## Execution Strategy & Parallelization

| Setting | Value |
| :--- | :--- |
| Orchestration | `/swarm` with 2 author workers |

## Open Questions

None currently blocking.

## Phased Implementation Plan

### Wave 1: Parallel Refactor [Parallel]

#### Track 1A: Alpha
- **Model tier**: parallel author pool
- [ ] [MODIFY] [a.py](file:///a.py)
**Track 1A Verification**: `pytest tests/test_a.py`

#### Track 1B: Beta
- **Model tier**: parallel author pool
- [ ] [MODIFY] [b.py](file:///b.py)
**Track 1B Verification**: `pytest tests/test_b.py`

## Verification Plan
- Run `pytest`
"""
        self.assertEqual(PlanValidator(single_wave, strict=True).validate(), [])

    def test_missing_parent_dir_deduplicated_and_advisory_under_strict(self) -> None:
        (self.workspace / "lib").mkdir(parents=True, exist_ok=True)
        (self.workspace / "lib/cache.py").write_text("# ok", encoding="utf-8")
        new_pkg_plan = (
            VALID_PLAN.replace(
                "file:///lib/cache.py", f"file://{self.workspace}/lib/cache.py"
            ).replace(
                "- [ ] [NEW] [lib/ttl.py](file:///lib/ttl.py)\n  - Implement time-to-live helper.",
                f"- [ ] [NEW] [new_pkg/sub/a.py](file://{self.workspace}/new_pkg/sub/a.py)\n"
                "  - Add module a.\n"
                f"- [ ] [NEW] [new_pkg/sub/b.py](file://{self.workspace}/new_pkg/sub/b.py)\n"
                "  - Add module b.",
            )
        )
        issues = PlanValidator(
            new_pkg_plan, workspace_dir=self.workspace, strict=True
        ).validate()
        parent_warnings = [
            i for i in issues if "Parent directory for new file" in i.message
        ]
        self.assertEqual(len(parent_warnings), 1)
        self.assertFalse(parent_warnings[0].is_error)
        self.assertTrue(parent_warnings[0].advisory)

        plan_file = self.workspace / "new_pkg_plan.md"
        plan_file.write_text(new_pkg_plan, encoding="utf-8")
        out = io.StringIO()
        with redirect_stdout(out):
            rc = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--strict",
                    "--json",
                ]
            )
        self.assertEqual(rc, 0)
        payload = json.loads(out.getvalue())
        self.assertTrue(payload["valid"])
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertTrue(payload["warnings"][0]["advisory"])

        # A non-advisory warning alongside the advisory missing-parent warning still fails --strict.
        mixed_plan = new_pkg_plan + "\nExtra prose — with em-dash.\n"
        mixed_file = self.workspace / "mixed_pkg_plan.md"
        mixed_file.write_text(mixed_plan, encoding="utf-8")
        mixed_out = io.StringIO()
        with redirect_stdout(mixed_out):
            mixed_rc = main(
                [
                    str(mixed_file),
                    "--workspace",
                    str(self.workspace),
                    "--strict",
                    "--json",
                ]
            )
        self.assertEqual(mixed_rc, 1)

    def test_cli_check_tools_flag(self) -> None:
        plan_file = self.workspace / "plan.md"
        ws_plan = (
            VALID_PARALLEL_WAVE_PLAN.replace(
                "file:///lib/", f"file://{self.workspace}/lib/"
            )
            .replace("file:///tests/", f"file://{self.workspace}/tests/")
            .replace(
                "**Track 2A Verification**: `pytest tests/test_parser.py`",
                "**Track 2A Verification**: `definitely_missing_bin_123 tests/test_parser.py`",
            )
        )
        plan_file.write_text(ws_plan, encoding="utf-8")
        (self.workspace / "lib").mkdir(parents=True)
        (self.workspace / "tests").mkdir(parents=True)
        for rel in ("lib/types.py", "lib/parser.py", "lib/lexer.py"):
            (self.workspace / rel).write_text("# ok", encoding="utf-8")
        which_mock = mock.patch(
            "validate_plan.shutil.which",
            side_effect=lambda b: "/usr/bin/pytest" if b == "pytest" else None,
        )

        # Explicit --check-tools continues to work.
        out = io.StringIO()
        err = io.StringIO()
        with which_mock, redirect_stdout(out), redirect_stderr(err):
            rc = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--check-tools",
                    "--strict",
                ]
            )
        self.assertEqual(rc, 1)
        self.assertIn("definitely_missing_bin_123", out.getvalue())

        # Default-on when --workspace is passed without --check-tools.
        out_default = io.StringIO()
        err_default = io.StringIO()
        with which_mock, redirect_stdout(out_default), redirect_stderr(err_default):
            rc_default = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--strict",
                ]
            )
        self.assertEqual(rc_default, 1)
        self.assertIn("definitely_missing_bin_123", out_default.getvalue())

        # --no-check-tools opts out even when --workspace is passed.
        out_optout = io.StringIO()
        with which_mock, redirect_stdout(out_optout):
            rc_optout = main(
                [
                    str(plan_file),
                    "--workspace",
                    str(self.workspace),
                    "--no-check-tools",
                    "--strict",
                ]
            )
        self.assertEqual(rc_optout, 0)
        self.assertNotIn("definitely_missing_bin_123", out_optout.getvalue())

        # Without --workspace, tool checks do not run by default.
        out_no_ws = io.StringIO()
        with which_mock, redirect_stdout(out_no_ws):
            rc_no_ws = main([str(plan_file), "--strict"])
        self.assertEqual(rc_no_ws, 0)
        self.assertNotIn("definitely_missing_bin_123", out_no_ws.getvalue())

    @staticmethod
    def _build_plan_with_code_and_prose(
        total_lines: int,
        code_body_lines: int,
        extra_blocks: str = "",
    ) -> str:
        base_lines = VALID_PLAN.splitlines()
        extra_block_lines = extra_blocks.splitlines() if extra_blocks else []
        fence_lines = (
            [
                "```python",
                *[f"def sig_{i}() -> None: ..." for i in range(code_body_lines)],
                "```",
            ]
            if code_body_lines > 0
            else []
        )
        used = len(base_lines) + len(extra_block_lines) + len(fence_lines)
        assert used <= total_lines, f"used {used} > total_lines {total_lines}"
        prose_padding = [f"- Check case {i}." for i in range(total_lines - used)]
        all_lines = [*base_lines, *prose_padding, *extra_block_lines, *fence_lines]
        assert len(all_lines) == total_lines
        return "\n".join(all_lines) + "\n"

    def test_code_fence_ratio_short_plans_exempt(self) -> None:
        short_plan = self._build_plan_with_code_and_prose(
            total_lines=120, code_body_lines=60
        )
        self.assertEqual(PlanValidator(short_plan, strict=True).validate(), [])

        boundary_plan = self._build_plan_with_code_and_prose(
            total_lines=PROPORTION_MIN_LINES, code_body_lines=140
        )
        self.assertEqual(len(boundary_plan.splitlines()), 250)
        self.assertEqual(PlanValidator(boundary_plan, strict=True).validate(), [])

    def test_code_fence_ratio_within_budget_passes(self) -> None:
        exact_35_pct_plan = self._build_plan_with_code_and_prose(
            total_lines=300,
            code_body_lines=int(300 * PROPORTION_MAX_CODE_RATIO),
        )
        self.assertEqual(PlanValidator(exact_35_pct_plan, strict=True).validate(), [])

    def test_code_fence_ratio_advisory_warning_and_strict_cli_pass(self) -> None:
        bloated_plan = self._build_plan_with_code_and_prose(
            total_lines=260, code_body_lines=120
        )
        issues = PlanValidator(bloated_plan, strict=False).validate()
        self.assertEqual(len(issues), 1)
        self.assertFalse(issues[0].is_error)
        self.assertTrue(issues[0].advisory)
        self.assertIn("120/260", issues[0].message)
        self.assertIn("46.2%", issues[0].message)
        self.assertIn("35%", issues[0].message)
        self.assertIn("signatures", issues[0].message)

        strict_issues = PlanValidator(bloated_plan, strict=True).validate()
        self.assertEqual(len(strict_issues), 1)
        self.assertFalse(strict_issues[0].is_error)
        self.assertTrue(strict_issues[0].advisory)

        plan_file = self.workspace / "bloated.md"
        plan_file.write_text(bloated_plan, encoding="utf-8")

        json_buf = io.StringIO()
        with redirect_stdout(json_buf):
            json_rc = main([str(plan_file), "--strict", "--json"])
        self.assertEqual(json_rc, 0)
        payload = json.loads(json_buf.getvalue())
        self.assertTrue(payload["valid"])
        self.assertEqual(payload["errors"], [])
        self.assertEqual(len(payload["warnings"]), 1)
        self.assertTrue(payload["warnings"][0]["advisory"])
        self.assertEqual(payload["next_step"], NEXT_STEP_LIGHTWEIGHT_ZERO_Q)

        human_buf = io.StringIO()
        with redirect_stdout(human_buf):
            human_rc = main([str(plan_file), "--strict"])
        self.assertEqual(human_rc, 0)
        human_out = human_buf.getvalue()
        self.assertIn("[WARNING]", human_out)
        self.assertIn("✓ Plan passed validation (1 warning(s)).", human_out)
        self.assertIn(NEXT_STEP_LIGHTWEIGHT_ZERO_Q, human_out)

        # Non-advisory warnings must still fail --strict even alongside an advisory warning.
        mixed_plan = (
            VALID_PARALLEL_WAVE_PLAN.replace(
                '| Orchestration | `/swarm` with 2 author workers (`workspace: "share"`) |',
                "| Orchestration | Sequential single agent |",
            )
            + "\n```python\n"
            + "\n".join(f"x_{i} = {i}" for i in range(200))
            + "\n```\n"
        )
        mixed_file = self.workspace / "mixed.md"
        mixed_file.write_text(mixed_plan, encoding="utf-8")
        mixed_buf = io.StringIO()
        with redirect_stdout(mixed_buf):
            mixed_rc = main([str(mixed_file), "--strict", "--json"])
        self.assertEqual(mixed_rc, 1)
        mixed_payload = json.loads(mixed_buf.getvalue())
        self.assertFalse(mixed_payload["valid"])
        self.assertEqual(len(mixed_payload["warnings"]), 2)

    def test_code_fence_ratio_excludes_mermaid_variants(self) -> None:
        mermaid_blocks = "\n".join(
            [
                "```mermaid",
                *[f"    N{i} --> N{i + 1}" for i in range(50)],
                "```",
                "~~~MERMAID",
                *[f"    M{i} --> M{i + 1}" for i in range(50)],
                "~~~",
                '```mermaid title="wave-dag"',
                *[f"    K{i} --> K{i + 1}" for i in range(50)],
                "```",
            ]
        )
        plan = self._build_plan_with_code_and_prose(
            total_lines=270,
            code_body_lines=20,
            extra_blocks=mermaid_blocks,
        )
        code_lines, has_unclosed = _count_non_mermaid_fence_lines(plan.splitlines())
        self.assertEqual((code_lines, has_unclosed), (20, False))
        self.assertEqual(PlanValidator(plan, strict=True).validate(), [])

    def test_code_fence_ratio_commonmark_nested_and_non_closing_fences(self) -> None:
        nested_lines = [
            "````markdown",
            "```python",
            "def example() -> None: ...",
            "```",
            "````",
        ]
        self.assertEqual(_count_non_mermaid_fence_lines(nested_lines), (3, False))

        trailing_text_lines = [
            "```python",
            "alpha = 1",
            "```not-a-close",
            "beta = 2",
            "```",
            "Use ```inline``` code span in prose.",
        ]
        self.assertEqual(
            _count_non_mermaid_fence_lines(trailing_text_lines), (3, False)
        )

        # Verify PlanValidator handles nested 4-backtick fences and ```not-a-close lines cleanly.
        extra = (
            "````markdown\n"
            "```python\n"
            "def inner() -> None: ...\n"
            "```\n"
            "````\n"
            "```python\n"
            "first = 1\n"
            "```not-a-close\n"
            "second = 2\n"
            "```"
        )
        valid_plan = self._build_plan_with_code_and_prose(
            total_lines=260,
            code_body_lines=20,
            extra_blocks=extra,
        )
        self.assertEqual(PlanValidator(valid_plan, strict=True).validate(), [])

        # Regression: mid-document ```not-a-close (with TODO/em-dash inside the fence)
        # and line-leading ```inline``` prose spans before ## Proposed Changes must not
        # desync plan_model.iter_non_fenced_lines from validate_plan's fence checks.
        mid_doc_plan = VALID_PLAN.replace(
            "## Proposed Changes",
            (
                "## Design\n\n"
                "```python\n"
                "alpha = 1\n"
                "```not-a-close\n"
                "# TODO: em-dash inside fence \u2014 must be ignored\n"
                "```\n\n"
                "```inline``` code span at start of prose line.\n\n"
                "## Proposed Changes"
            ),
            1,
        )
        self.assertEqual(PlanValidator(mid_doc_plan, strict=True).validate(), [])

    def test_code_fence_ratio_unclosed_fence_suppresses_ratio_warning(self) -> None:
        unclosed_plan = (
            self._build_plan_with_code_and_prose(total_lines=140, code_body_lines=0)
            + "```python\n"
            + "\n".join(f"line_{i} = {i}" for i in range(150))
            + "\n"
        )
        self.assertGreater(len(unclosed_plan.splitlines()), PROPORTION_MIN_LINES)
        code_lines, has_unclosed = _count_non_mermaid_fence_lines(
            unclosed_plan.splitlines()
        )
        self.assertEqual((code_lines, has_unclosed), (150, True))

        issues = PlanValidator(unclosed_plan, strict=False).validate()
        self.assertEqual(len(issues), 1)
        self.assertTrue(issues[0].is_error)
        self.assertIn("Unclosed code fence", issues[0].message)


if __name__ == "__main__":
    unittest.main()
