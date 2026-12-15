"""
test_apply_review.py - Unit tests for apply_review.py.
"""

import io
import json
import sys
import tempfile
import unittest
from contextlib import redirect_stderr
from pathlib import Path
from unittest.mock import MagicMock, patch

from apply_review import (
    AGENT_ATTRIBUTION_BADGE,
    _compute_retry_delay,
    _is_secondary_rate_limit,
    append_agent_attribution,
    build_review_payload,
    main,
    submit_review,
)


class TestApplyReview(unittest.TestCase):
    def test_append_agent_attribution_idempotent(self):
        self.assertEqual(append_agent_attribution(""), "")
        self.assertEqual(append_agent_attribution("   "), "")
        stamped = append_agent_attribution("Missing null check.")
        self.assertEqual(stamped, f"Missing null check.\n\n{AGENT_ATTRIBUTION_BADGE}")
        # Calling again does not duplicate the badge.
        self.assertEqual(append_agent_attribution(stamped), stamped)

    def test_build_review_payload_inline_and_broader_context(self):
        decisions = {
            "head_sha": "abc123456789",
            "verdict": "REQUEST_CHANGES",
            "summary_comment": "Please address the following comments.",
            "findings": [
                {
                    "id": "1",
                    "file_path": "lib/foo.dart",
                    "line_start": 15,
                    "line_end": 15,
                    "side": "RIGHT",
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "Missing null check.",
                },
                {
                    "id": "2",
                    "file_path": "lib/bar.dart",
                    "line_start": 30,
                    "line_end": 35,
                    "side": "RIGHT",
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "```suggestion\nnew code\n```",
                },
                {
                    "id": "3",
                    "file_path": "lib/baz.dart",
                    "line_start": 5,
                    "line_end": 5,
                    "side": "RIGHT",
                    "is_diff_hunk": False,  # Outside diff hunk
                    "approved": True,
                    "description": "Unused private helper",
                    "draft_comment": "Consider deleting this helper as it has no callers.",
                },
                {
                    "id": "4",
                    "file_path": "lib/ignored.dart",
                    "line_start": 1,
                    "line_end": 1,
                    "side": "RIGHT",
                    "is_diff_hunk": True,
                    "approved": False,  # Not approved
                    "draft_comment": "Ignored comment",
                },
            ],
        }

        payload = build_review_payload(decisions)

        self.assertEqual(payload["commit_id"], "abc123456789")
        self.assertEqual(payload["event"], "REQUEST_CHANGES")

        # Check inline comments (should have findings 1 and 2, but NOT 3 or 4)
        comments = payload["comments"]
        self.assertEqual(len(comments), 2)

        # Finding 1
        self.assertEqual(comments[0]["path"], "lib/foo.dart")
        self.assertEqual(comments[0]["line"], 15)
        self.assertNotIn("start_line", comments[0])
        self.assertEqual(
            comments[0]["body"],
            f"Missing null check.\n\n{AGENT_ATTRIBUTION_BADGE}",
        )

        # Finding 2 (multiline)
        self.assertEqual(comments[1]["path"], "lib/bar.dart")
        self.assertEqual(comments[1]["start_line"], 30)
        self.assertEqual(comments[1]["line"], 35)
        self.assertTrue(comments[1]["body"].endswith(AGENT_ATTRIBUTION_BADGE))

        # Check broader context in top-level body
        body = payload["body"]
        self.assertIn("Please address the following comments.", body)
        self.assertIn("Broader Context & Non-Diff Observations", body)
        self.assertIn("`lib/baz.dart:5`", body)
        self.assertIn("Consider deleting this helper as it has no callers.", body)
        self.assertNotIn("Ignored comment", body)
        self.assertTrue(body.endswith(AGENT_ATTRIBUTION_BADGE))

    def test_build_review_payload_default_verdict(self):
        decisions = {
            "findings": [
                {
                    "file_path": "test.txt",
                    "line_start": 1,
                    "line_end": 1,
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "A comment",
                }
            ]
        }
        payload = build_review_payload(decisions)
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(len(payload["comments"]), 1)
        self.assertEqual(payload["body"], "")

    def test_missing_approved_is_not_posted(self):
        decisions = {
            "findings": [
                {
                    "file_path": "a.py",
                    "line_start": 1,
                    "line_end": 1,
                    "is_diff_hunk": True,
                    "draft_comment": "No approval field",
                },
                {
                    "file_path": "b.py",
                    "line_start": 2,
                    "line_end": 2,
                    "is_diff_hunk": False,
                    "draft_comment": "No approval field either",
                },
            ]
        }
        payload = build_review_payload(decisions)
        self.assertEqual(payload["comments"], [])
        self.assertNotIn("No approval field", payload["body"])
        self.assertEqual(
            payload["body"],
            f"Reviewed and verified.\n\n{AGENT_ATTRIBUTION_BADGE}",
        )

    def test_broader_context_no_duplicate_description(self):
        decisions = {
            "findings": [
                {
                    "file_path": "lib/baz.dart",
                    "line_start": 5,
                    "line_end": 5,
                    "is_diff_hunk": False,
                    "approved": True,
                    "description": "Unused private helper.",
                    "draft_comment": "**Unused private helper.**\n\nDelete it; it has no callers.",
                },
                {
                    "file_path": "lib/qux.dart",
                    "line_start": 9,
                    "line_end": 9,
                    "is_diff_hunk": False,
                    "approved": True,
                    "description": "Stale TODO",
                    "draft_comment": "Remove the comment.",
                },
            ]
        }
        body = build_review_payload(decisions)["body"]
        self.assertIn("- **`lib/baz.dart:5`**\n", body)
        self.assertNotIn("— Unused private helper", body)
        self.assertIn("- **`lib/qux.dart:9`** — Stale TODO", body)

    def test_submit_review_dry_run(self):
        payload = {"body": "Test", "event": "COMMENT", "comments": []}
        code, resp, err = submit_review(
            "octocat", "hello-world", 100, payload, dry_run=True
        )
        self.assertEqual(code, 0)
        self.assertTrue(resp.get("dry_run"))
        self.assertEqual(err, "")

    @patch("subprocess.run")
    def test_submit_review_success(self, mock_run):
        mock_proc = MagicMock()
        mock_proc.returncode = 0
        mock_proc.stdout = json.dumps(
            {"id": 12345, "html_url": "https://github.com/o/r/pull/1#review-12345"}
        )
        mock_proc.stderr = ""
        mock_run.return_value = mock_proc

        payload = {"body": "LGTM", "event": "APPROVE", "comments": []}
        code, resp, err = submit_review("o", "r", 1, payload, dry_run=False)

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(resp["id"], 12345)
        self.assertIn("review-12345", resp["html_url"])
        mock_run.assert_called_once()

    def test_pr_description_never_posted_to_github(self):
        decisions = {
            "head_sha": "abc123",
            "verdict": "COMMENT",
            "summary_comment": "Top-level summary.",
            "pr_description": {
                "markdown": "## Intent Alignment: Diverges\nSecret reviewer notes.",
                "alignment": "DIVERGES",
            },
            "findings": [],
        }
        payload = build_review_payload(decisions)
        self.assertNotIn("Secret reviewer notes", payload["body"])
        self.assertNotIn("pr_description", payload)

    def test_request_changes_empty_summary_gets_fallback_body(self):
        decisions = {
            "verdict": "REQUEST_CHANGES",
            "summary_comment": "",
            "findings": [
                {
                    "file_path": "a.py",
                    "line_start": 10,
                    "line_end": 10,
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "Please fix this bug.",
                }
            ],
        }
        payload = build_review_payload(decisions)
        self.assertEqual(payload["event"], "REQUEST_CHANGES")
        self.assertTrue(payload["body"].strip())
        self.assertIn("Please see the inline comments", payload["body"])
        self.assertTrue(payload["body"].endswith(AGENT_ATTRIBUTION_BADGE))

    def test_inverted_line_range_normalized_and_dotfile_preserved(self):
        decisions = {
            "verdict": "COMMENT",
            "findings": [
                {
                    "file_path": "./.github/workflows/ci.yml",
                    "line_start": 25,
                    "line_end": 20,
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "Fix range and preserve leading dot.",
                }
            ],
        }
        payload = build_review_payload(decisions)
        comment = payload["comments"][0]
        self.assertEqual(comment["path"], ".github/workflows/ci.yml")
        self.assertEqual(comment["start_line"], 20)
        self.assertEqual(comment["line"], 25)

    def test_build_review_payload_includes_question_severity(self):
        decisions = {
            "head_sha": "abc123456789",
            "verdict": "COMMENT",
            "summary_comment": "Review comments.",
            "findings": [
                {
                    "id": "Q1",
                    "file_path": "lib/config.dart",
                    "line_start": 40,
                    "line_end": 40,
                    "side": "RIGHT",
                    "severity": "question",
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": "**Question**: Does defaultTimeout apply to streaming calls?",
                }
            ],
        }
        payload = build_review_payload(decisions)
        self.assertEqual(payload["event"], "COMMENT")
        self.assertEqual(len(payload["comments"]), 1)
        self.assertEqual(payload["comments"][0]["path"], "lib/config.dart")
        self.assertEqual(payload["comments"][0]["line"], 40)
        self.assertIn("defaultTimeout", payload["comments"][0]["body"])

    def test_inline_and_out_of_diff_findings_with_details_fold(self):
        folded_comment = (
            "Negative `max_retries` skips the initial attempt.\n\n"
            "```suggestion\n"
            "for attempt in range(max(1, max_retries)):\n"
            "```\n\n"
            "<details>\n"
            "<summary>Details</summary>\n\n"
            "**Evidence** (`Executed`): `pytest -k retry` failed with `None`\n\n"
            "Trace through `send_request` shows no fallback path.\n\n"
            "**Repro test**\n\n"
            "```python\n"
            "def test_negative_retries():\n"
            "    assert client.send(max_retries=-1) is not None\n"
            "```\n\n"
            "</details>"
        )
        decisions = {
            "head_sha": "abc123456789",
            "verdict": "REQUEST_CHANGES",
            "summary_comment": "Review summary.",
            "findings": [
                {
                    "id": "M1",
                    "file_path": "src/client.py",
                    "line_start": 11,
                    "line_end": 12,
                    "side": "RIGHT",
                    "is_diff_hunk": True,
                    "approved": True,
                    "draft_comment": folded_comment,
                },
                {
                    "id": "M2",
                    "file_path": "src/legacy.py",
                    "line_start": 40,
                    "line_end": 40,
                    "side": "RIGHT",
                    "is_diff_hunk": False,
                    "approved": True,
                    "description": "Same issue in legacy caller",
                    "draft_comment": folded_comment,
                },
            ],
        }
        payload = build_review_payload(decisions)
        self.assertEqual(len(payload["comments"]), 1)
        inline_body = payload["comments"][0]["body"]
        self.assertTrue(
            inline_body.endswith(f"</details>\n\n{AGENT_ATTRIBUTION_BADGE}")
        )

        top_body = payload["body"]
        self.assertIn(
            "\n  > <details>\n  > <summary>Details</summary>\n  > \n", top_body
        )
        self.assertIn(
            "\n  > **Repro test**\n  > \n  > ```python\n"
            "  > def test_negative_retries():\n"
            "  >     assert client.send(max_retries=-1) is not None\n"
            "  > ```\n  > \n  > </details>\n",
            top_body,
        )

    @patch("subprocess.run")
    def test_submit_review_retries_secondary_rate_limit_with_backoff(self, mock_run):
        rate_limit_err = (
            "gh: You have exceeded a secondary rate limit and have been temporarily "
            "blocked from content creation. Please retry your request again later. (HTTP 403)"
        )
        fail1 = MagicMock(returncode=1, stdout="", stderr=rate_limit_err)
        fail2 = MagicMock(returncode=1, stdout=None, stderr=rate_limit_err)
        ok = MagicMock(
            returncode=0,
            stdout=json.dumps({"id": 99, "html_url": "https://github.com/o/r/pull/1#r-99"}),
            stderr="",
        )
        mock_run.side_effect = [fail1, fail2, ok]
        delays: list[float] = []

        stderr_buf = io.StringIO()
        with redirect_stderr(stderr_buf):
            code, resp, err = submit_review(
                "o",
                "r",
                1,
                {"body": "ok", "event": "COMMENT", "comments": []},
                max_retries=3,
                base_delay=15.0,
                sleep_fn=delays.append,
            )

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(resp["id"], 99)
        self.assertEqual(delays, [15.0, 30.0])
        self.assertEqual(mock_run.call_count, 3)
        self.assertIn("attempt 1/4", stderr_buf.getvalue())
        self.assertIn("attempt 2/4", stderr_buf.getvalue())

    @patch("subprocess.run")
    def test_submit_review_retries_http_429_and_stdout_json_status(self, mock_run):
        json_err = json.dumps(
            {
                "message": "You have exceeded a secondary rate limit.",
                "status": "403",
            }
        )
        fail_429 = MagicMock(
            returncode=1,
            stdout="",
            stderr="gh: You have exceeded a secondary rate limit. (HTTP 429)",
        )
        fail_json = MagicMock(returncode=1, stdout=json_err, stderr="")
        ok = MagicMock(returncode=0, stdout=json.dumps({"id": 7}), stderr="")
        mock_run.side_effect = [fail_429, fail_json, ok]
        delays: list[float] = []

        with redirect_stderr(io.StringIO()):
            code, resp, err = submit_review(
                "o",
                "r",
                1,
                {"body": "ok", "event": "COMMENT", "comments": []},
                max_retries=2,
                base_delay=5.0,
                sleep_fn=delays.append,
            )

        self.assertEqual(code, 0)
        self.assertEqual(err, "")
        self.assertEqual(resp["id"], 7)
        self.assertEqual(delays, [5.0, 10.0])

    @patch("subprocess.run")
    def test_submit_review_honors_and_clamps_retry_after(self, mock_run):
        fail_huge = MagicMock(
            returncode=1,
            stdout="",
            stderr=(
                "Retry-After: 86400\n"
                "gh: You have exceeded a secondary rate limit. (HTTP 403)"
            ),
        )
        fail_exact = MagicMock(
            returncode=1,
            stdout="",
            stderr=(
                "retry-after: 42\n"
                "gh: You have exceeded a secondary rate limit. (HTTP 403)"
            ),
        )
        ok = MagicMock(returncode=0, stdout=json.dumps({"id": 10}), stderr="")
        mock_run.side_effect = [fail_huge, fail_exact, ok]
        delays: list[float] = []

        with redirect_stderr(io.StringIO()):
            code, _, _ = submit_review(
                "o",
                "r",
                1,
                {"body": "ok", "event": "COMMENT", "comments": []},
                max_retries=3,
                base_delay=15.0,
                max_delay=120.0,
                sleep_fn=delays.append,
            )

        self.assertEqual(code, 0)
        self.assertEqual(delays, [120.0, 42.0])

    def test_compute_retry_delay_ignores_non_header_retry_after_and_overflow(self):
        # JSON text, HTTP-date, or negative value must fall back to exponential backoff.
        for noise in (
            '{"retry-after": 99}',
            "Retry-After: Wed, 21 Oct 2026 07:28:00 GMT",
            "Retry-After: -10",
        ):
            self.assertEqual(_compute_retry_delay(1, 15.0, 120.0, noise), 30.0)
        # Huge attempt count or >308-digit Retry-After clamps without OverflowError.
        self.assertEqual(_compute_retry_delay(10000, 15.0, 120.0, ""), 120.0)
        self.assertEqual(
            _compute_retry_delay(0, 15.0, 120.0, "Retry-After: " + "9" * 310), 120.0
        )
        self.assertEqual(_compute_retry_delay(0, float("nan"), 120.0, ""), 15.0)
        self.assertEqual(_compute_retry_delay(0, 15.0, float("inf"), ""), 15.0)
        self.assertEqual(_compute_retry_delay(0, 15.0, 0.5, "Retry-After: 5"), 0.5)

    @patch("subprocess.run")
    def test_submit_review_exhausts_retries_and_returns_error(self, mock_run):
        rate_limit_err = "gh: You have exceeded a secondary rate limit. (HTTP 403)"
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr=rate_limit_err)
        delays: list[float] = []

        with redirect_stderr(io.StringIO()):
            code, resp, err = submit_review(
                "o",
                "r",
                1,
                {"body": "ok", "event": "COMMENT", "comments": []},
                max_retries=2,
                base_delay=10.0,
                sleep_fn=delays.append,
            )

        self.assertEqual(code, 1)
        self.assertEqual(resp, {})
        self.assertIn("secondary rate limit", err)
        self.assertEqual(delays, [10.0, 20.0])
        self.assertEqual(mock_run.call_count, 3)

    @patch("subprocess.run")
    def test_submit_review_zero_or_negative_max_retries_runs_once(self, mock_run):
        rate_limit_err = "gh: You have exceeded a secondary rate limit. (HTTP 403)"
        mock_run.return_value = MagicMock(returncode=1, stdout="", stderr=rate_limit_err)
        for retries in (0, -2):
            mock_run.reset_mock()
            delays: list[float] = []
            code, _, err = submit_review(
                "o",
                "r",
                1,
                {"body": "ok", "event": "COMMENT", "comments": []},
                max_retries=retries,
                sleep_fn=delays.append,
            )
            self.assertEqual(code, 1)
            self.assertIn("secondary rate limit", err)
            self.assertEqual(delays, [])
            self.assertEqual(mock_run.call_count, 1)

    @patch("subprocess.run")
    def test_submit_review_does_not_retry_non_rate_limit_errors(self, mock_run):
        non_retryable = [
            "gh: Resource not accessible by integration (HTTP 403)",
            "gh: API rate limit exceeded for user ID 123 (HTTP 403)",
            "gh: API rate limit exceeded (HTTP 429)",
            '{"message": "secondary rate limit", "status": "4031"}',
            "gh: Unauthorized (HTTP 401)",
            "gh: Not Found (HTTP 404)",
            "gh: Unprocessable Entity (HTTP 422)",
            "gh: Internal Server Error (HTTP 500)",
        ]
        for stderr in non_retryable:
            with self.subTest(stderr=stderr):
                self.assertFalse(_is_secondary_rate_limit(stderr, ""))
                mock_run.reset_mock()
                mock_run.return_value = MagicMock(returncode=1, stdout="", stderr=stderr)
                delays: list[float] = []
                code, _, err = submit_review(
                    "o",
                    "r",
                    1,
                    {"body": "ok", "event": "COMMENT", "comments": []},
                    max_retries=3,
                    sleep_fn=delays.append,
                )
                self.assertEqual(code, 1)
                self.assertEqual(err, stderr)
                self.assertEqual(delays, [])
                self.assertEqual(mock_run.call_count, 1)

        # Subprocess exceptions also abort immediately without retrying.
        mock_run.reset_mock()
        mock_run.side_effect = OSError("gh not found")
        delays = []
        code, _, err = submit_review(
            "o",
            "r",
            1,
            {"body": "ok", "event": "COMMENT", "comments": []},
            max_retries=3,
            sleep_fn=delays.append,
        )
        self.assertEqual(code, 1)
        self.assertIn("gh not found", err)
        self.assertEqual(delays, [])
        self.assertEqual(mock_run.call_count, 1)

    @patch("apply_review.submit_review")
    def test_main_validates_and_forwards_retry_flags(self, mock_submit):
        mock_submit.return_value = (0, {"html_url": "https://github.com/o/r/pull/1"}, "")
        with tempfile.TemporaryDirectory() as tmp:
            decisions_path = Path(tmp) / "review_decisions.json"
            decisions_path.write_text(
                json.dumps(
                    {
                        "owner": "o",
                        "repo": "r",
                        "pull_number": 1,
                        "verdict": "APPROVE",
                        "summary_comment": "LGTM",
                        "findings": [],
                    }
                ),
                encoding="utf-8",
            )

            # Valid flags forward to submit_review.
            argv = [
                "apply_review.py",
                "--decisions-file",
                str(decisions_path),
                "--max-retries",
                "2",
                "--retry-delay",
                "7.5",
            ]
            with patch.object(sys, "argv", argv):
                rc = main()
            self.assertEqual(rc, 0)
            _, kwargs = mock_submit.call_args
            self.assertEqual(kwargs["max_retries"], 2)
            self.assertEqual(kwargs["base_delay"], 7.5)

            # Invalid negative, non-finite, or non-numeric values fail argparse with exit 2.
            for bad_args in (
                ["--max-retries", "-1"],
                ["--max-retries", "abc"],
                ["--retry-delay", "-5"],
                ["--retry-delay", "abc"],
                ["--retry-delay", "nan"],
                ["--retry-delay", "inf"],
                ["--retry-delay", "-inf"],
            ):
                with self.subTest(bad_args=bad_args):
                    argv_bad = [
                        "apply_review.py",
                        "--decisions-file",
                        str(decisions_path),
                        *bad_args,
                    ]
                    with (
                        patch.object(sys, "argv", argv_bad),
                        redirect_stderr(io.StringIO()),
                        self.assertRaises(SystemExit) as cm,
                    ):
                        main()
                    self.assertEqual(cm.exception.code, 2)


if __name__ == "__main__":
    unittest.main()
