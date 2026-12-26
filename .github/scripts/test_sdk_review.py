"""Offline behavior of the reviewer entry point with a synthetic PR diff."""

import asyncio
import json
import os
import unittest
from contextlib import chdir
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import Mock, patch

import sdk_review
from agents.tool_context import ToolContext

BASE = "a" * 40
HEAD = "b" * 40


class ReviewTests(unittest.TestCase):
    def setUp(self):
        directory = self.enterContext(TemporaryDirectory())
        self.enterContext(chdir(directory))
        Path(".mergecraft").mkdir()
        self.config = Path(".mergecraft/config.yaml")
        self.config.write_text((Path(__file__).resolve().parents[2] / self.config).read_text())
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
        self.git.side_effect = [
            b"app.py\0",
            b"--- a/app.py\n+++ b/app.py\n@@ -1 +1 @@\n-old\n+changed line\n",
        ]
        self.run_agent = self.enterContext(patch.object(sdk_review.Runner, "run_sync"))

    def report(self, summary="Reviewed the change.", findings=(), pages=None):
        report = sdk_review.ReviewFindingsReport(summary=summary, findings=list(findings))

        def run(agent, *, input, max_turns):
            prompt = json.loads(input)
            self.assertNotIn("diff_page_1", prompt)
            tool = next(tool for tool in agent.tools if tool.name == "read_diff_page")
            for page in range(1, prompt["diff_pages"] + 1) if pages is None else pages:
                arguments = json.dumps({"page": page})
                context = ToolContext(
                    context=None, tool_name=tool.name, tool_call_id="fixture", tool_arguments=arguments
                )
                asyncio.run(tool.on_invoke_tool(context, arguments))
            return Mock(final_output_as=Mock(return_value=report))

        self.run_agent.side_effect = run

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

    def test_no_read_on_single_page(self):
        self.report(pages=[])
        with self.assertRaisesRegex(ValueError, "incomplete review"):
            sdk_review.review(BASE, HEAD)

    def test_unread_page(self):
        self.report(pages=[1, 1, 0, 999])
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
        with patch.object(sdk_review, "PAGE_SIZE", 20):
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
