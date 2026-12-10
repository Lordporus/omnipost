"""Task 1: X composer writes must target the modal, not the background feed composer.

`x.com/compose/post` mounts the modal a beat after the feed, so the page can hold
two composers. Every write path is now dialog-only: if the modal is absent the
call fails closed instead of touching the feed's inline composer.
"""
import asyncio
import unittest
from pathlib import Path
from tempfile import TemporaryDirectory
from unittest.mock import patch

from scripts import post


async def _no_sleep(*_args, **_kwargs):
    return None


class _Page:
    """Fake CDP session that records selectors and dispatched events."""

    def __init__(self, node_id=42, pos=None):
        self.node_id = node_id
        self.pos = pos
        self.selectors = []
        self.set_files = []
        self.inserted = []
        self.mouse = []

    async def send(self, method, **kwargs):
        if method == "DOM.getDocument":
            return {"root": {"nodeId": 1}}
        if method == "DOM.querySelector":
            self.selectors.append(kwargs["selector"])
            return {"nodeId": self.node_id}
        if method == "DOM.setFileInputFiles":
            self.set_files.append(kwargs)
            return {}
        if method == "Input.insertText":
            self.inserted.append(kwargs.get("text"))
            return {}
        if method == "Input.dispatchMouseEvent":
            self.mouse.append(kwargs)
            return {}
        raise AssertionError(f"unexpected CDP method {method}")

    async def eval(self, js):
        if "getBoundingClientRect" in js:
            return self.pos
        return ('{"btn_disabled": false, "media_count": 1, "uploading": false, '
                '"editor_text": "typed", "has_editor": true}')


class TestXDialogScope(unittest.TestCase):
    def setUp(self):
        self.tmp = TemporaryDirectory()
        self.image = Path(self.tmp.name) / "card.png"
        self.image.write_bytes(b"\x89PNG\r\n\x1a\n")

    def tearDown(self):
        self.tmp.cleanup()

    def test_attach_uses_dialog_scoped_input_only(self):
        page = _Page(node_id=42)
        with patch("asyncio.sleep", new=_no_sleep):
            status = asyncio.run(post._attach_images(page, [self.image]))
        self.assertEqual(status, "attached:1")
        self.assertEqual(page.selectors, [f"{post.DIALOG} {post.FILE_INPUT}"])
        self.assertEqual(page.set_files[0]["nodeId"], 42)

    def test_missing_dialog_input_fails_closed(self):
        page = _Page(node_id=0)
        with patch("asyncio.sleep", new=_no_sleep):
            status = asyncio.run(post._attach_images(page, [self.image]))
        self.assertEqual(status, "no-file-input")
        self.assertEqual(page.set_files, [])

    def test_insert_text_reads_back_through_compose_state(self):
        page = _Page()
        with patch("asyncio.sleep", new=_no_sleep):
            got = asyncio.run(post._insert_text(page, "hello"))
        self.assertEqual(page.inserted, ["hello"])
        self.assertEqual(got, "typed")

    def test_click_post_refuses_without_dialog(self):
        page = _Page(pos=None)
        with patch("asyncio.sleep", new=_no_sleep):
            result = asyncio.run(post._click_post(page))
        self.assertEqual(result, "no-dialog")
        self.assertEqual(page.mouse, [])

    def test_composer_js_requires_dialog(self):
        for js in (post.FOCUS_JS, post.COMPOSE_READY_JS, post.COMPOSE_STATE_JS):
            self.assertIn('[role="dialog"]', js)
            self.assertNotIn("|| document", js)

    def test_uploading_ignores_permanent_progressbar_stub(self):
        # X keeps a role="progressbar" in the composer at all times; treating it
        # as an upload signal made every image post fail with fail:uploading.
        self.assertNotIn('role="progressbar"', post.COMPOSE_STATE_JS)
        self.assertIn("naturalWidth", post.COMPOSE_STATE_JS)


class _ComposePage:
    """Minimal page for do_post: dialog ready, nothing to screenshot."""

    async def eval(self, js):
        if js == post.COMPOSE_READY_JS:
            return "ready"
        if js == "location.href":
            return "https://x.com/compose/post"
        return ""

    async def send(self, *_args, **_kwargs):
        return {}

    async def __aexit__(self, *_exc):
        return None


class TestXTextGuard(unittest.TestCase):
    def test_value_post_fails_when_the_body_did_not_land(self):
        # X allows image-only posts, so an insert that misses the dialog would
        # publish media with no text unless the body is verified.
        page = _ComposePage()

        async def _open(_url):
            return page

        async def _login(_page):
            return {"logged_in": True, "handle": ""}

        async def _insert(_page, _text):
            return ""

        async def _settle(*_args, **_kwargs):
            return None

        with patch.multiple(
            post,
            cfg=lambda: {},
            load_state=lambda: {},
            handle=lambda: "",
            validate_draft_guardrails=lambda **_kw: None,
            _open=_open,
            wait_login=_login,
            _insert_text=_insert,
        ), patch("scripts.browser.ensure_chrome"), \
           patch("scripts.browser.settle_page", new=_settle):
            with self.assertRaises(SystemExit) as raised:
                asyncio.run(post.do_post("hello world", dry_run=True))

        self.assertIn("text did not land", str(raised.exception))


class TestPostPathsAndCDPFallback(unittest.TestCase):
    def test_paths_route_through_settings_unless_root_monkeypatched(self):
        with TemporaryDirectory() as tmp:
            fake_base = Path(tmp) / "custom_home"
            fake_paths = {
                "state": fake_base / "state.json",
                "shots": fake_base / "shots",
                "swipe": fake_base / "swipe",
            }
            with patch.object(post.settings, "resolve_paths", return_value=fake_paths), \
                 patch.object(post.ledger, "load_state", return_value={"posts": []}) as mock_load:
                self.assertEqual(post._state_path(), fake_paths["state"])
                self.assertEqual(post._shots_dir(), fake_paths["shots"])
                self.assertEqual(post._swipe_dir(), fake_paths["swipe"])
                post.load_state()
                mock_load.assert_called_once_with(fake_paths["state"])

            monkey_root = Path(tmp) / "monkey_root"
            with patch.object(post, "ROOT", monkey_root), \
                 patch.object(post.ledger, "load_state", return_value={"posts": []}) as mock_load:
                self.assertEqual(post._state_path(), monkey_root / "state.json")
                self.assertEqual(post._shots_dir(), monkey_root / "shots")
                self.assertEqual(post._swipe_dir(), monkey_root / "swipe")
                post.load_state()
                mock_load.assert_called_once_with(monkey_root / "state.json")

    def test_do_post_brings_to_front_before_navigate_and_falls_back_to_cdp_click(self):
        class _FallbackPage:
            def __init__(self):
                self.calls = []
                self.mouse = []
                self.cdp_clicked = False

            async def send(self, method, **kwargs):
                self.calls.append((method, kwargs))
                if method == "Input.dispatchMouseEvent":
                    self.mouse.append(kwargs)
                    if kwargs.get("type") == "mouseReleased":
                        self.cdp_clicked = True
                if method == "Page.captureScreenshot":
                    return {"data": "iVBORw0KGgo="}
                return {}

            async def eval(self, js):
                if js == post.COMPOSE_READY_JS:
                    return "ready" if self.cdp_clicked else "no-dialog"
                if "SideNav_NewTweet_Button" in js and "getBoundingClientRect" in js:
                    return {"x": 120, "y": 340}
                if "SideNav_NewTweet_Button" in js:
                    return True
                if js == "location.href":
                    return "https://x.com/home"
                return ""

            async def __aexit__(self, *_exc):
                return None

        page = _FallbackPage()

        async def _open(_url):
            return page

        async def _login(_page):
            return {"logged_in": True, "handle": ""}

        async def _insert(_page, text):
            return text

        async def _settle(*_args, **_kwargs):
            return None

        with TemporaryDirectory() as tmp:
            with patch.multiple(
                post,
                ROOT=Path(tmp),
                cfg=lambda: {},
                load_state=lambda: {},
                handle=lambda: "",
                validate_draft_guardrails=lambda **_kw: None,
                _open=_open,
                wait_login=_login,
                _insert_text=_insert,
            ), patch("scripts.browser.ensure_chrome"), \
               patch("scripts.browser.settle_page", new=_settle), \
               patch("asyncio.sleep", new=_no_sleep):
                result = asyncio.run(post.do_post("hello world from builder", dry_run=True))

        self.assertEqual(result.get("dry_run"), True)
        methods = [(m, kw.get("url")) for m, kw in page.calls]
        bring_idx = methods.index(("Page.bringToFront", None))
        nav_compose_idx = methods.index(("Page.navigate", "https://x.com/compose/post"))
        self.assertLess(bring_idx, nav_compose_idx)
        mouse_types = [m["type"] for m in page.mouse]
        self.assertIn("mousePressed", mouse_types)
        self.assertIn("mouseReleased", mouse_types)
        self.assertTrue(all(m["x"] == 120 and m["y"] == 340 for m in page.mouse))

    def test_xds_textarea_and_file_input_fallback(self):
        self.assertIn("querySelector('textarea')", post._FIND_COMPOSE_DIALOG_JS)
        self.assertIn("typeof ed.value === 'string'", post.COMPOSE_STATE_JS)
        self.assertIn("findPostButton", post.COMPOSE_STATE_JS)

        class _XDSPage(_Page):
            async def send(self, method, **kwargs):
                if method == "DOM.querySelector":
                    self.selectors.append(kwargs["selector"])
                    return {"nodeId": 0 if "fileInput" in kwargs["selector"] else 77}
                return await super().send(method, **kwargs)

        page = _XDSPage(pos={"x": 200, "y": 150})
        with TemporaryDirectory() as tmp:
            img = Path(tmp) / "card.png"
            img.write_bytes(b"\x89PNG\r\n\x1a\n")
            with patch("asyncio.sleep", new=_no_sleep):
                got = asyncio.run(post._insert_text(page, "hello xds"))
                status = asyncio.run(post._attach_images(page, [img]))
        self.assertEqual(got, "typed")
        self.assertTrue(any(m["type"] == "mousePressed" and m["x"] == 200 for m in page.mouse))
        self.assertEqual(status, "attached:1")
        self.assertEqual(
            page.selectors,
            [f"{post.DIALOG} {post.FILE_INPUT}", f'{post.DIALOG} input[type="file"]'],
        )
        self.assertEqual(page.set_files[0]["nodeId"], 77)

    def test_profile_and_scroll_js_support_xds_articles(self):
        self.assertIn("document.querySelectorAll('article')", post.PROFILE_JS)
        self.assertIn("whitespace-pre-wrap", post.PROFILE_JS)
        self.assertIn(':not([href*="/analytics"]):not([href*="/photo/"])', post.PROFILE_JS)
        self.assertIn("document.querySelector('article')", post.SCROLL_TO_ARTICLE_JS)
        self.assertIn("whitespace-pre-wrap", post.SCROLL_TO_ARTICLE_JS)


if __name__ == "__main__":
    unittest.main()
