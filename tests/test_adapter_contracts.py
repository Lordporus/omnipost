"""Phase 13 adapter contract tests.

These tests deliberately mock CDP/page objects: no browser or network access is
required. They pin the recovery behaviour that failed in the live run.
"""
import json
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, patch

from adapters.linkedin import LinkedInAdapter
from adapters.threads import ThreadsAdapter
from adapters.x import XAdapter
from adapters.base import PublishPayload
from scripts.errors import RateLimitError, SelectorError


class TestLinkedInComposerContracts(unittest.TestCase):
    def setUp(self):
        self.adapter = LinkedInAdapter(port=9444)

    def test_linkedin_composer_prefers_scoped_selector(self):
        source = Path("adapters/linkedin.py").read_text(encoding="utf-8")
        self.assertNotIn("artdeco-button--tertiary", source)

        from adapters.linkedin import TRIGGER_COMPOSER_JS

        share_box = TRIGGER_COMPOSER_JS.index('button[id*="share-box"]')
        text_fallback = TRIGGER_COMPOSER_JS.index("text:start-a-post")
        self.assertLess(share_box, text_fallback)
        self.assertIn("candidates", TRIGGER_COMPOSER_JS)

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify", return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_linkedin_composer_waits_for_dialog(
        self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate, mock_sleep
    ):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "no_dialog",
            "focused",
            None,  # input/change dispatch
            json.dumps({"clicked": True}),
            "success_toast_detected",
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(PublishPayload(text="Delayed dialog test"))

        self.assertTrue(result.success)
        from adapters.linkedin import FOCUS_EDITOR_JS

        focus_calls = [
            call for call in mock_page.eval.call_args_list
            if call.args and call.args[0] == FOCUS_EDITOR_JS
        ]
        self.assertGreaterEqual(len(focus_calls), 2, "the dialog/editor should be polled")

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify", return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_linkedin_brings_tab_to_front_before_trigger(
        self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate, mock_sleep
    ):
        mock_page = AsyncMock()
        mock_page.send.side_effect = [RuntimeError("bringToFront unsupported"), None]
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",
            None,
            json.dumps({"clicked": True}),
            "success_toast_detected",
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(PublishPayload(text="Bring to front test"))

        self.assertTrue(result.success)
        self.assertEqual(mock_page.send.call_args_list[0].args, ("Page.bringToFront",))

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    def test_linkedin_wait_for_editor_retries_when_share_compose_hydrating(self, mock_sleep):
        import asyncio
        from adapters.linkedin import FOCUS_EDITOR_JS, SHARE_COMPOSE_OPEN_JS

        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            "no_editor",
            "no_editor",
            True,  # SHARE_COMPOSE_OPEN_JS
            "no_editor",
            "focused",
        ]

        status = asyncio.run(
            self.adapter._wait_for_composer_editor(
                mock_page,
                attempts=2,
                interval=0.01,
                extra_settle=0.02,
                extra_attempts=3,
            )
        )

        self.assertEqual(status, "focused")
        eval_exprs = [call.args[0] for call in mock_page.eval.call_args_list]
        self.assertIn(SHARE_COMPOSE_OPEN_JS, eval_exprs)
        self.assertEqual(eval_exprs.count(FOCUS_EDITOR_JS), 4)


class TestLinkedInRateLimitContracts(unittest.TestCase):
    def setUp(self):
        self.adapter = LinkedInAdapter(port=9444)

    def test_linkedin_rate_limit_uses_platform_at(self):
        recent = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps({
                    "posts": [{
                        "at": "2020-01-01T00:00:00+00:00",
                        "platform": "linkedin",
                        "platforms": {
                            "linkedin": {
                                "at": recent,
                                "status": "published_verified",
                                "verified": True,
                            }
                        },
                    }]
                }),
                encoding="utf-8",
            )
            with patch("adapters.linkedin.STATE_PATH", state_path):
                allowed, message = self.adapter._check_rate_limit()

        self.assertFalse(allowed)
        self.assertIn("rate-limit guardrail", message)

    def test_linkedin_rate_limit_fails_closed(self):
        with tempfile.TemporaryDirectory() as tmp:
            state_path = Path(tmp) / "state.json"
            state_path.write_text(
                json.dumps({
                    "posts": [{
                        "platforms": {"linkedin": {"at": "not-a-timestamp"}}
                    }]
                }),
                encoding="utf-8",
            )
            with patch("adapters.linkedin.STATE_PATH", state_path):
                with self.assertRaises(RateLimitError) as raised:
                    self.adapter._check_rate_limit()

        self.assertEqual(raised.exception.platform, "linkedin")
        self.assertEqual(raised.exception.stage, "rate_limit")
        self.assertIn("at", raised.exception.context)


class TestThreadsPermalinkContracts(unittest.TestCase):
    def setUp(self):
        self.adapter = ThreadsAdapter(port=9444, handle="lordporus_ai")

    @patch.object(ThreadsAdapter, "get_base_url", return_value="https://www.threads.net/")
    @patch("adapters.threads.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(ThreadsAdapter, "_async_verify", return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.threads.ThreadsAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_threads_returns_toast_permalink(
        self, mock_ensure, mock_open, mock_settle, mock_verify, mock_sleep, mock_base
    ):
        mock_page = AsyncMock()
        permalink = "https://www.threads.net/@lordporus_ai/post/ABC123"
        mock_page.eval.side_effect = [
            json.dumps({"loading": False, "button": True}),  # HYDRATED_JS
            "clicked",
            "focused",
            json.dumps({"clicked": True}),
            json.dumps({"editor_open": False, "posted": True}),
            permalink,
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(PublishPayload(text="Permalink test"))

        self.assertTrue(result.success)
        self.assertTrue(result.verified)
        self.assertEqual(result.url, permalink)
        self.assertEqual(result.post_id, "ABC123")
        mock_verify.assert_not_called()

    @patch.object(ThreadsAdapter, "get_base_url", return_value="https://www.threads.net/")
    @patch("adapters.threads.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(ThreadsAdapter, "_async_verify", return_value=False)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.threads.ThreadsAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_threads_missing_permalink_is_unverified(
        self, mock_ensure, mock_open, mock_settle, mock_verify, mock_sleep, mock_base
    ):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            json.dumps({"loading": False, "button": True}),  # HYDRATED_JS
            "clicked",
            "focused",
            json.dumps({"clicked": True}),
            json.dumps({"editor_open": False, "posted": True}),
            None,
            None,
            None,
            None,
            None,
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(PublishPayload(text="Missing permalink test"))

        self.assertTrue(result.success)
        self.assertFalse(result.verified)
        self.assertIsNone(result.url)
        self.assertEqual(
            result.raw_response["profile_url"],
            "https://www.threads.net/@lordporus_ai",
        )
        self.assertNotEqual(result.url, result.raw_response["profile_url"])


class TestXMediaContracts(unittest.TestCase):
    def setUp(self):
        self.adapter = XAdapter(port=9444)

    @patch("scripts.browser.ensure_chrome")
    @patch("scripts.post.do_post")
    def test_x_attaches_all_cards(self, mock_do_post, mock_ensure):
        async def fake_do_post(text, image=None, images=None, **kwargs):
            return {
                "posted": True,
                "tweet_url": "https://x.com/OmniPostHQ/status/123",
                "verified": True,
                "error": None,
            }

        mock_do_post.side_effect = fake_do_post
        paths = [Path("card1.png"), Path("card2.png"), Path("card3.png")]

        result = self.adapter.publish(PublishPayload(text="Storybook", media_paths=paths))

        self.assertTrue(result.success)
        mock_do_post.assert_called_once_with(text="Storybook", images=paths)


class TestTypedAdapterErrors(unittest.TestCase):
    def test_typed_error_context(self):
        error = SelectorError(
            "composer control missing",
            platform="linkedin",
            stage="composer_open",
            selector='button[id*="share-box"]',
            candidates=2,
            context={"extra": True},
        )

        self.assertEqual(error.platform, "linkedin")
        self.assertEqual(error.stage, "composer_open")
        self.assertEqual(error.context["selector"], 'button[id*="share-box"]')
        self.assertEqual(error.context["candidates"], 2)
        self.assertEqual(error.context["extra"], True)
        self.assertEqual(error.selector, 'button[id*="share-box"]')

    def test_capture_failure_artifacts_uses_data_dir_in_site_packages(self):
        import asyncio
        from adapters import base

        with tempfile.TemporaryDirectory() as tmp:
            data_shots = Path(tmp) / "data_shots"
            fake_site_pkg = Path(tmp) / "venv" / "Lib" / "site-packages"
            mock_page = AsyncMock()
            mock_page.send.return_value = {"data": "aGVsbG8="}
            mock_page.eval.return_value = "<html><body>err</body></html>"

            with patch.object(base, "ROOT", fake_site_pkg), \
                 patch("scripts.settings.data_dir", return_value=data_shots) as mock_data_dir:
                artifacts = asyncio.run(base.capture_failure_artifacts(mock_page, "linkedin"))

            mock_data_dir.assert_called_once_with("shots")
            self.assertEqual(Path(artifacts["screenshot"]).parent, data_shots)
            self.assertEqual(Path(artifacts["html"]).parent, data_shots)
            self.assertTrue(Path(artifacts["screenshot"]).is_file())
            self.assertTrue(Path(artifacts["html"]).is_file())


class TestLinkedInFirstCommentContracts(unittest.TestCase):
    def setUp(self):
        self.adapter = LinkedInAdapter(port=9444)
        self.adapter._profile_url = "https://www.linkedin.com/in/lordporus-ai/"

    def test_toast_query_is_scoped_to_toast_containers(self):
        from adapters.linkedin import TOAST_QUERY_JS

        self.assertIn(".artdeco-toast-item", TOAST_QUERY_JS)
        self.assertIn('div[role="alert"]', TOAST_QUERY_JS)
        self.assertNotIn("document.querySelector('a[href*=", TOAST_QUERY_JS)
        self.assertNotIn("document.querySelectorAll('span, div')", TOAST_QUERY_JS)

    def test_permalink_validator_rejects_feed_and_profile_urls(self):
        from adapters.linkedin import _is_valid_post_permalink

        self.assertTrue(
            _is_valid_post_permalink("https://www.linkedin.com/feed/update/urn:li:activity:777888999/")
        )
        self.assertFalse(_is_valid_post_permalink("https://www.linkedin.com/feed/"))
        self.assertFalse(_is_valid_post_permalink("https://www.linkedin.com/in/lordporus-ai/recent-activity/all/"))
        self.assertFalse(_is_valid_post_permalink(""))

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_post_first_comment", new_callable=AsyncMock, return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_first_comment_targets_exact_toast_permalink_and_author(
        self, mock_ensure, mock_open, mock_settle, mock_comment, mock_rate, mock_sleep
    ):
        post_url = "https://www.linkedin.com/feed/update/urn:li:activity:777888999/"
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",
            None,
            json.dumps({"clicked": True}),
            post_url,
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(
            PublishPayload(
                text="Shipping deterministic LinkedIn comments today.",
                extra_metadata={"reply_text": "Source: https://example.com/post"},
            )
        )

        self.assertTrue(result.success)
        self.assertTrue(result.verified)
        self.assertEqual(result.url, post_url)
        self.assertEqual(result.post_id, "777888999")
        self.assertTrue(result.raw_response.get("reply_posted"))
        mock_comment.assert_awaited_once_with(
            post_url,
            "Source: https://example.com/post",
            expected_text="Shipping deterministic LinkedIn comments today.",
            expected_author_handle="lordporus-ai",
        )

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify", return_value=True)
    @patch.object(LinkedInAdapter, "_async_post_first_comment", new_callable=AsyncMock)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_skips_comment_when_toast_has_no_post_permalink(
        self, mock_ensure, mock_open, mock_settle, mock_comment, mock_verify, mock_rate, mock_sleep
    ):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",
            None,
            json.dumps({"clicked": True}),
            "https://www.linkedin.com/feed/",
            "https://www.linkedin.com/feed/",
            "https://www.linkedin.com/feed/",
            "https://www.linkedin.com/feed/",
            "success_toast_detected",
        ]
        mock_open.return_value = mock_page

        result = self.adapter.publish(
            PublishPayload(
                text="Post without toast permalink.",
                extra_metadata={"reply_text": "Source: https://example.com/post"},
            )
        )

        self.assertTrue(result.success)
        self.assertIsNone(result.url)
        self.assertFalse(result.raw_response.get("reply_posted"))
        mock_comment.assert_not_called()

    @patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    def test_first_comment_fails_closed_on_mismatched_or_feed_post(
        self, mock_open, mock_settle, mock_sleep
    ):
        import asyncio

        # 1. Non-permalink URL never even opens a page
        ok_feed = asyncio.run(
            self.adapter._async_post_first_comment(
                "https://www.linkedin.com/feed/",
                "Source: https://example.com",
                expected_text="My post",
                expected_author_handle="lordporus-ai",
            )
        )
        self.assertFalse(ok_feed)
        mock_open.assert_not_called()

        # 2. Permalink page whose post content/author does not match refuses to type/submit
        mock_page = AsyncMock()
        mock_page.eval.return_value = "post_not_verified:text_mismatch"
        mock_open.return_value = mock_page

        ok_mismatch = asyncio.run(
            self.adapter._async_post_first_comment(
                "https://www.linkedin.com/feed/update/urn:li:activity:999000111/",
                "Source: https://example.com",
                expected_text="My actual post text",
                expected_author_handle="lordporus-ai",
            )
        )
        self.assertFalse(ok_mismatch)
        mock_page.send.assert_not_called()


if __name__ == "__main__":
    unittest.main()
