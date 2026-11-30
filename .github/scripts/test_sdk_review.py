"""Offline behavior of the reviewer entry point with a synthetic PR diff."""

import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import sdk_review

BASE = "a" * 40
HEAD = "b" * 40


class ReviewTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(directory))
        Path(".mergecraft").mkdir()
        self.config = Path(".mergecraft/config.yaml")
        self.config.write_text("trust:\n  selfReview: full\n")
        self.enterContext(
            patch.dict(
                os.environ,
                {
                    "OPENAI_API_KEY": "fixture-only",
                    "CI_STATE": "complete",
                    "CI_FAILED_COUNT": "0",
                    "MERGECRAFT_AGENTS_SDK_MODEL": "openai/example",
                    "OPENAI_AGENTS_DISABLE_TRACING": "1",
                },
            )
        )
        self.git = self.enterContext(patch.object(sdk_review, "git"))
        self.git.side_effect = [b"app.py\0", b"+changed line\n"]
        self.run_agent = self.enterContext(patch.object(sdk_review.Runner, "run_sync"))

    def report(self, summary="Reviewed the change.", findings=()):
        report = sdk_review.ReviewFindingsReport(summary=summary, findings=list(findings))
        self.run_agent.return_value = Mock(final_output_as=Mock(return_value=report))

    def test_invalid_sha(self):
        with self.assertRaisesRegex(ValueError, "exact commit SHAs"):
            sdk_review.review("main", HEAD)
        self.git.assert_not_called()

    def test_restricted_trust(self):
        self.config.write_text("trust:\n  selfReview: 'off'\n")
        with self.assertRaisesRegex(ValueError, "trust policy"):
            sdk_review.review(BASE, HEAD)
        self.run_agent.assert_not_called()

    def test_all_ignored(self):
        self.git.side_effect = [b"uv.lock\0"]
        verdict, body = sdk_review.review(BASE, HEAD)
        self.assertEqual(verdict, "success")
        self.assertIn("1 changed files match", body)
        self.run_agent.assert_not_called()

    def test_unread_page(self):
        self.report()
        with (
            patch.object(sdk_review, "PAGE_SIZE", 5),
            self.assertRaisesRegex(ValueError, "incomplete review"),
        ):
            sdk_review.review(BASE, HEAD)

    def test_empty_summary(self):
        self.report(summary="  ")
        with self.assertRaisesRegex(ValueError, "incomplete review"):
            sdk_review.review(BASE, HEAD)

    def test_clean_review(self):
        self.report()
        verdict, body = sdk_review.review(BASE, HEAD)
        self.assertEqual(verdict, "success")
        self.assertIn("0 blocking findings", body)

    def test_blocker_and_rendering(self):
        self.report(
            findings=[
                {
                    "severity": "Major",
                    "file": "app.py",
                    "line": 7,
                    "message": "<example> @team",
                    "suggested_fix": "x" * 60_000,
                }
            ]
        )
        verdict, body = sdk_review.review(BASE, HEAD)
        self.assertEqual(verdict, "failure")
        self.assertIn("1 blocking findings", body)
        self.assertIn("app.py:7", body)
        self.assertIn("&lt;example&gt; @\u200bteam", body)
        self.assertNotIn("<example>", body)
        self.assertIn("[review text truncated]", body)
        self.assertLess(len(body), 56_000)
