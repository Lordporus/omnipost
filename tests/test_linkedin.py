"""Unit tests for the LinkedInAdapter CDP text publishing driver."""
import json
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

from adapters.base import PlatformCapabilities, PublishPayload
from adapters.linkedin import LinkedInAdapter


class TestLinkedInAdapter(unittest.TestCase):
    """Test suite for LinkedInAdapter capabilities, rate-limiting, and actions."""

    def setUp(self):
        self.adapter = LinkedInAdapter(port=9444)
        self._sleep_patcher = patch("adapters.linkedin.asyncio.sleep", new_callable=AsyncMock)
        self._sleep_patcher.start()
        self.addCleanup(self._sleep_patcher.stop)

    def test_capabilities(self):
        caps = self.adapter.capabilities
        self.assertEqual(caps.max_characters, 3000)
        self.assertTrue(caps.supports_images)
        self.assertEqual(caps.max_images, 9)
        self.assertTrue(caps.supports_pdf_carousel)
        self.assertFalse(caps.requires_public_image_url)

    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_check_session_success(self, mock_ensure, mock_open, mock_settle):
        mock_page = AsyncMock()
        mock_page.eval.return_value = json.dumps({
            "logged_in": True,
            "handle": "lordporus-kumar",
        })
        mock_open.return_value = mock_page

        res = self.adapter.check_session()
        self.assertTrue(res["ok"])
        self.assertEqual(res["handle"], "lordporus-kumar")
        self.assertEqual(res["platform"], "linkedin")

    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_check_session_logged_out(self, mock_ensure, mock_open, mock_settle):
        mock_page = AsyncMock()
        mock_page.eval.return_value = json.dumps({
            "logged_in": False,
            "handle": None,
        })
        mock_open.return_value = mock_page

        res = self.adapter.check_session()
        self.assertFalse(res["ok"])
        self.assertIn("Not logged in", res["error"])

    @patch("adapters.linkedin.STATE_PATH")
    def test_rate_limit_blocks_when_less_than_min_gap(self, mock_state_path):
        mock_state_path.exists.return_value = True
        recent_time = (datetime.now(timezone.utc) - timedelta(hours=1)).isoformat()
        mock_state_path.read_text.return_value = json.dumps({
            "posts": [
                {
                    "at": "2026-01-01T00:00:00+00:00",
                    "platform": "linkedin",
                    "platforms": {
                        "linkedin": {
                            "at": recent_time,
                            "status": "published_verified",
                            "verified": True,
                        }
                    },
                }
            ]
        })

        allowed, msg = self.adapter._check_rate_limit()
        self.assertFalse(allowed)
        self.assertIn("rate-limit guardrail", msg)

    @patch("adapters.linkedin.STATE_PATH")
    def test_rate_limit_allows_when_greater_than_min_gap(self, mock_state_path):
        mock_state_path.exists.return_value = True
        old_time = (datetime.now(timezone.utc) - timedelta(hours=5)).isoformat()
        mock_state_path.read_text.return_value = json.dumps({
            "posts": [
                {
                    "at": "2026-01-01T00:00:00+00:00",
                    "platforms": {
                        "linkedin": {
                            "at": old_time,
                            "status": "published_verified",
                            "verified": True,
                        }
                    },
                }
            ]
        })

        allowed, msg = self.adapter._check_rate_limit()
        self.assertTrue(allowed)
        self.assertIsNone(msg)

    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify", return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_publish_text_success(self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate):
        mock_page = AsyncMock()
        # Mock eval responses for trigger, focus, submit
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",               # FOCUS_EDITOR_JS
            None,                    # input/change dispatch eval
            json.dumps({"clicked": True}),  # SUBMIT_POST_JS
            "success_toast_detected",  # TOAST_QUERY_JS
        ]
        mock_open.return_value = mock_page

        payload = PublishPayload(text="Automated LinkedIn insight post.")
        res = self.adapter.publish(payload)

        self.assertEqual(res.platform, "linkedin")
        self.assertTrue(res.success)
        self.assertTrue(res.verified)
        mock_page.send.assert_any_call("Input.insertText", text="Automated LinkedIn insight post.")

    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify")
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_publish_text_with_toast_urn_success(self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",               # FOCUS_EDITOR_JS
            None,                    # input/change dispatch eval
            json.dumps({"clicked": True}),  # SUBMIT_POST_JS
            "https://www.linkedin.com/feed/update/urn:li:activity:7251892837492819201/",  # TOAST_QUERY_JS
        ]
        mock_open.return_value = mock_page

        payload = PublishPayload(text="Toast verification test.")
        res = self.adapter.publish(payload)

        self.assertEqual(res.platform, "linkedin")
        self.assertTrue(res.success)
        self.assertTrue(res.verified)
        self.assertEqual(res.post_id, "7251892837492819201")
        self.assertEqual(res.url, "https://www.linkedin.com/feed/update/urn:li:activity:7251892837492819201/")
        # _async_verify should NOT be called because toast verified it
        mock_verify.assert_not_called()

    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify")
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_publish_text_with_toast_text_success(self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
            "focused",               # FOCUS_EDITOR_JS
            None,                    # input/change dispatch eval
            json.dumps({"clicked": True}),  # SUBMIT_POST_JS
            "success_toast_detected",  # TOAST_QUERY_JS
        ]
        mock_open.return_value = mock_page

        payload = PublishPayload(text="Toast text verification test.")
        res = self.adapter.publish(payload)

        self.assertEqual(res.platform, "linkedin")
        self.assertTrue(res.success)
        self.assertTrue(res.verified)
        mock_verify.assert_not_called()

    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch.object(LinkedInAdapter, "_async_verify", return_value=True)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_composer_recovers_after_no_editor_via_reload_and_retrigger(
        self, mock_ensure, mock_open, mock_settle, mock_verify, mock_rate
    ):
        mock_page = AsyncMock()
        mock_page.eval.side_effect = [
            None,  # input/change dispatch eval
            json.dumps({"clicked": True}),  # SUBMIT_POST_JS
            "success_toast_detected",  # TOAST_QUERY_JS
        ]
        mock_open.return_value = mock_page

        with patch.object(
            LinkedInAdapter,
            "_trigger_composer",
            new=AsyncMock(
                side_effect=[
                    {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
                    {"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1},
                ]
            ),
        ) as mock_trigger, patch.object(
            LinkedInAdapter,
            "_wait_for_composer_editor",
            new=AsyncMock(side_effect=["no_editor", "focused"]),
        ) as mock_wait:
            payload = PublishPayload(text="Recovery after stuck skeleton modal.")
            res = self.adapter.publish(payload)

        self.assertTrue(res.success)
        self.assertTrue(res.verified)
        self.assertEqual(mock_trigger.await_count, 2)
        self.assertEqual(mock_wait.await_count, 2)
        mock_page.send.assert_any_call("Page.navigate", url="https://www.linkedin.com/feed/")
        self.assertEqual(mock_settle.await_count, 2)
        mock_page.send.assert_any_call(
            "Input.insertText", text="Recovery after stuck skeleton modal."
        )

    @patch.object(LinkedInAdapter, "_check_rate_limit", return_value=(True, None))
    @patch("adapters.linkedin.capture_failure_artifacts", new_callable=AsyncMock)
    @patch("scripts.browser.settle_page", new_callable=AsyncMock)
    @patch("adapters.linkedin.LinkedInAdapter._open_stealth")
    @patch("scripts.browser.ensure_chrome")
    def test_composer_fails_closed_after_all_retries_exhausted(
        self, mock_ensure, mock_open, mock_settle, mock_artifacts, mock_rate
    ):
        import asyncio
        from scripts.errors import ComposerOpenError

        mock_page = AsyncMock()
        mock_open.return_value = mock_page
        mock_artifacts.return_value = {"screenshot": "/tmp/linkedin_fail.png"}

        with patch.object(
            LinkedInAdapter,
            "_trigger_composer",
            new=AsyncMock(
                return_value={"result": "clicked", "selector": 'button[id*="share-box"]', "candidates": 1}
            ),
        ) as mock_trigger, patch.object(
            LinkedInAdapter,
            "_wait_for_composer_editor",
            new=AsyncMock(side_effect=["no_editor", "dialog_without_editor", "no_editor"]),
        ) as mock_wait:
            payload = PublishPayload(text="Stuck modal fail-closed test.")
            with self.assertRaises(ComposerOpenError) as raised:
                asyncio.run(self.adapter._async_publish(payload))

        err = raised.exception
        self.assertEqual(err.platform, "linkedin")
        self.assertEqual(err.stage, "composer_ready")
        self.assertEqual(err.artifacts, {"screenshot": "/tmp/linkedin_fail.png"})
        self.assertEqual(err.context.get("focus_status"), "no_editor")
        self.assertEqual(err.context.get("attempts"), 3)
        self.assertEqual(mock_trigger.await_count, 3)
        self.assertEqual(mock_wait.await_count, 3)
        mock_artifacts.assert_awaited_once_with(mock_page, "linkedin")

    def test_focus_editor_js_distinguishes_no_dialog_and_dialog_without_editor(self):
        from adapters.linkedin import FOCUS_EDITOR_JS

        self.assertIn("no_dialog", FOCUS_EDITOR_JS)
        self.assertIn("dialog_without_editor", FOCUS_EDITOR_JS)


if __name__ == "__main__":
    unittest.main()

