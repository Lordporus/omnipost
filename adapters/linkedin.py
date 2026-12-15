"""LinkedIn platform adapter driving dedicated browser automation over CDP.

Operates with stealth configurations (masking navigator.webdriver),
ProseMirror contenteditable DOM input injection, and an anti-detection
minimum spacing constraint (default 4 hours between posts).
"""
from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from adapters.base import (
    AdapterError,
    ComposerOpenError,
    PlatformAdapter,
    PlatformCapabilities,
    PublishPayload,
    PublishResult,
    RateLimitError,
    SelectorError,
    capture_failure_artifacts,
)
from scripts import browser, settings
from scripts.browser import CDPError, Session

try:  # package import (tests, publish worker)
    from scripts.errors import MediaContractError
except ImportError:  # direct script execution
    from errors import MediaContractError

ROOT = Path(__file__).resolve().parent.parent
STATE_PATH = ROOT / "state.json"
_LOG = logging.getLogger(__name__)

_IMAGE_SUFFIXES = {".png", ".jpg", ".jpeg", ".webp"}


def _parse_iso_utc(value: Any) -> datetime:
    """Parse an ISO timestamp, treating naive values as UTC."""
    raw = str(value or "").strip()
    if not raw:
        raise ValueError("empty timestamp")
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    parsed = datetime.fromisoformat(raw)
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _last_linkedin_post_at(state: dict[str, Any]) -> datetime | None:
    """Return the newest v3 LinkedIn platform timestamp in *state*.

    Only ``posts[*].platforms.linkedin.at`` is authoritative. Legacy
    ``outcomes`` and entry-level ``platform``/``at`` fields are ignored.
    """
    if not isinstance(state, dict):
        raise ValueError("state root must be a JSON object")
    posts = state.get("posts", [])
    if not isinstance(posts, list):
        raise ValueError("state.posts must be a list")

    latest: datetime | None = None
    for entry in posts:
        if not isinstance(entry, dict):
            continue
        platforms = entry.get("platforms")
        if not isinstance(platforms, dict):
            continue
        record = platforms.get("linkedin")
        if not isinstance(record, dict):
            continue
        if record.get("status") == "failed" and not record.get("verified") and not record.get("url"):
            continue
        at_value = record.get("at")
        if not at_value:
            continue
        try:
            parsed = _parse_iso_utc(at_value)
        except Exception as exc:
            raise RateLimitError(
                f"LinkedIn rate-limit timestamp is invalid: {at_value!r}",
                platform="linkedin",
                stage="rate_limit",
                last_at=str(at_value),
                context={
                    "state_path": str(STATE_PATH),
                    "at": str(at_value),
                    "error": str(exc),
                },
            ) from exc
        if latest is None or parsed > latest:
            latest = parsed
    return latest


def _trigger_diagnostics(value: Any) -> dict[str, Any]:
    """Normalize the composer-trigger result from mocked or real CDP eval."""
    if isinstance(value, dict):
        return {
            "result": str(value.get("result") or value.get("status") or ""),
            "selector": value.get("selector"),
            "candidates": int(value.get("candidates") or 0),
        }
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return _trigger_diagnostics(parsed)
        return {"result": text, "selector": None, "candidates": 0}
    return {"result": "not_found", "selector": None, "candidates": 0}


def _is_valid_post_permalink(url: str) -> bool:
    """Return True only when *url* points to a specific LinkedIn post permalink."""
    raw = (url or "").strip()
    if not raw:
        return False
    lower = raw.lower()
    if not lower.startswith(("http://", "https://")) or "linkedin.com" not in lower:
        return False
    return bool(re.search(r"urn:li:activity:\d+", raw) or "/posts/" in lower)


def _normalize_post_url(raw_url: str) -> str:
    """Normalize relative LinkedIn permalinks to absolute https URLs."""
    cleaned = (raw_url or "").strip()
    if cleaned.startswith("/"):
        return f"https://www.linkedin.com{cleaned}"
    return cleaned


def _extract_activity_id(url: str) -> str | None:
    """Extract numeric LinkedIn activity ID from a post URL/URN if present."""
    match = re.search(r"urn:li:activity:(\d+)", url or "")
    return match.group(1) if match else None


def _focus_status(value: Any) -> str:
    """Normalize the editor-focus result from mocked or real CDP eval."""
    if isinstance(value, dict):
        return str(value.get("status") or value.get("result") or "")
    if isinstance(value, str):
        text = value.strip()
        try:
            parsed = json.loads(text)
        except (TypeError, ValueError):
            parsed = None
        if isinstance(parsed, dict):
            return _focus_status(parsed)
        return text
    return ""


def _select_linkedin_media(payload: PublishPayload) -> tuple[str, Path | None]:
    """Resolve LinkedIn's media precedence without touching the browser.

    D-07: images win whenever they are attached. A PDF is selected only when
    ``media_type == "carousel"`` and no images are attached. A carousel request
    without a PDF is a contract error, not a silent text-only fallback.
    """
    image_targets = [
        path for path in payload.media_paths if path.suffix.lower() in _IMAGE_SUFFIXES
    ]
    if image_targets:
        return "images", None

    pdf_targets = [
        path for path in payload.media_paths if path.suffix.lower() == ".pdf"
    ]
    if payload.media_type == "carousel":
        if not pdf_targets:
            raise MediaContractError(
                "LinkedIn carousel requested but no .pdf path was provided.",
                platform="linkedin",
                stage="media_contract",
            )
        return "document", pdf_targets[0]

    if pdf_targets:
        raise MediaContractError(
            "LinkedIn image payload contains a PDF path; set media_type='carousel'.",
            platform="linkedin",
            stage="media_contract",
        )
    return "text", None


# Stealth script to mask automated browser flags
STEALTH_JS = r"""
(() => {
  try {
    Object.defineProperty(navigator, 'webdriver', {
      get: () => false,
      configurable: true,
    });
  } catch (e) {}
  window.chrome = window.chrome || { runtime: {} };
})()
"""

# JavaScript to detect active LinkedIn session
CHECK_SESSION_JS = r"""
(() => {
  const url = location.href;
  const isFeed = url.includes('/feed');
  const profileLink = document.querySelector('a[href*="/in/"]');
  const navUser = document.querySelector('.global-nav__me, button[aria-label*="Me"]');
  const loginForm = document.querySelector('form.login__form, input#username, input#password');
  
  let handle = null;
  if (profileLink) {
    const m = profileLink.href.match(/\/in\/([^\/\?]+)/);
    if (m) handle = m[1];
  }
  
  return JSON.stringify({
    url: url,
    logged_in: !loginForm && (!!isFeed || !!navUser || !!handle),
    handle: handle,
    title: document.title
  });
})()
"""

# Scoped selectors are deliberately checked before any text/aria fallback. A
# generic tertiary artdeco button class is not used because it is shared by
# Like/Comment and other feed controls.
LINKEDIN_COMPOSER_SELECTORS = [
    'div[role="button"][aria-label="Start a post"]',
    'div#draft-text-replaceable-component',
    'div[aria-label="Start a post"]',
    'button[id*="share-box"]',
    'button.share-box-feed-entry__trigger',
    'div.share-box-feed-entry__wrapper',
    'div.share-box-feed-entry__wrapper button',
    'div.share-box-feed-entry__wrapper [role="button"]',
]

# JavaScript to trigger the post composer and return observable diagnostics.
TRIGGER_COMPOSER_JS = r"""
(() => {
  const scopedSelectors = [
    'div[role="button"][aria-label="Start a post"]',
    'div#draft-text-replaceable-component',
    'div[aria-label="Start a post"]',
    'button[id*="share-box"]',
    'button.share-box-feed-entry__trigger',
    'div.share-box-feed-entry__wrapper',
    'div.share-box-feed-entry__wrapper button',
    'div.share-box-feed-entry__wrapper [role="button"]'
  ];

  const clickNode = (node, selector, candidates) => {
    let target = node;
    if (!target.matches('button, [role="button"]')) {
      target = target.querySelector('button, [role="button"]')
        || target.closest('button, [role="button"]')
        || target;
    }
    if (!target) return null;
    const rect = target.getBoundingClientRect();
    const style = window.getComputedStyle(target);
    const visible = rect.width > 0 && rect.height > 0
      && style.display !== 'none'
      && style.visibility !== 'hidden'
      && style.opacity !== '0'
      && style.pointerEvents !== 'none';
    const enabled = !target.disabled
      && target.getAttribute('aria-disabled') !== 'true';
    if (!visible || !enabled) {
      return {result: 'not_ready', selector: selector, candidates: candidates};
    }
    try { target.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (e) {}
    try {
      const r = target.getBoundingClientRect();
      const x = r.left + r.width / 2;
      const y = r.top + r.height / 2;
      ['pointerdown', 'mousedown', 'pointerup', 'mouseup', 'click'].forEach(evtType => {
        target.dispatchEvent(new MouseEvent(evtType, {
          bubbles: true,
          cancelable: true,
          view: window,
          clientX: x,
          clientY: y
        }));
      });
    } catch (e) {}
    if (typeof target.click === 'function') {
      try { target.click(); } catch (e) {}
    }
    return {result: 'clicked', selector: selector, candidates: candidates};
  };

  let notReady = null;

  // Check for exact "start a post" clickable element first
  const allCandidates = [...document.querySelectorAll('button, [role="button"], div')];
  for (const n of allCandidates) {
    const txt = (n.innerText || '').trim().toLowerCase();
    const aria = (n.getAttribute('aria-label') || '').trim().toLowerCase();
    if (txt === 'start a post' || aria === 'start a post' || txt === 'create a post') {
      const clicked = clickNode(n, 'exact:start_a_post', 1);
      if (clicked && clicked.result === 'clicked') return clicked;
      if (clicked && !notReady) notReady = clicked;
    }
  }

  for (const selector of scopedSelectors) {
    const nodes = [...document.querySelectorAll(selector)];
    if (!nodes.length) continue;
    const clicked = clickNode(nodes[0], selector, nodes.length);
    if (clicked && clicked.result === 'clicked') return clicked;
    if (clicked && !notReady) notReady = clicked;
  }

  const labelOf = (node) => (
    ((node.innerText || '') + ' ' + (node.getAttribute('aria-label') || '')).toLowerCase()
  );
  const isComposerTrigger = (node) => {
    const label = labelOf(node);
    return label.includes('start a post') || label.includes('create a post');
  };

  const candidates = [];
  const scan = (root) => {
    for (const node of root.querySelectorAll('button, [role="button"]')) {
      if (isComposerTrigger(node)) candidates.push(node);
    }
  };

  // Prefer the feed's share box, then fall back to a text/aria match. No
  // generic button class is ever used as a fallback.
  for (const root of document.querySelectorAll('div.share-box-feed-entry__wrapper, .share-box, div[role="main"]')) {
    scan(root);
    if (candidates.length) break;
  }
  if (!candidates.length) scan(document);

  if (candidates.length) {
    const clicked = clickNode(candidates[0], 'text:start-a-post', candidates.length);
    if (clicked && clicked.result === 'clicked') return clicked;
    if (clicked && !notReady) notReady = clicked;
  }

  if (notReady) return notReady;
  return {result: 'not_found', selector: null, candidates: candidates.length};
})()
"""

FOCUS_EDITOR_JS = r"""
(() => {
  // LinkedIn renders the composer as an inline overlay, not always inside
  // div[role="dialog"], so the editor is looked up directly.
  const dialog = document.querySelector('dialog, div[role="dialog"]:not(.vjs-modal-dialog)')
    || document.querySelector('div.artdeco-modal')
    || document.querySelector('.share-box');

  let ed = null;
  for (const root of dialog ? [dialog, document] : [document]) {
    ed = root.querySelector('div.tiptap.ProseMirror')
      || root.querySelector('div[role="textbox"][contenteditable="true"]')
      || root.querySelector('div[contenteditable="true"]');
    if (ed) break;
  }
  if (!ed) return dialog ? 'dialog_without_editor' : 'no_dialog';

  const rect = ed.getBoundingClientRect();
  const style = window.getComputedStyle(ed);
  const visible = rect.width > 0 && rect.height > 0
    && style.display !== 'none'
    && style.visibility !== 'hidden'
    && style.opacity !== '0';
  if (!visible) return 'editor_not_visible';

  const enabled = !ed.disabled
    && ed.getAttribute('aria-disabled') !== 'true'
    && ed.getAttribute('contenteditable') !== 'false'
    && !ed.readOnly;
  if (!enabled) return 'editor_disabled';

  try { ed.scrollIntoView({block: 'center', inline: 'nearest'}); } catch (e) {}
  ed.focus();
  try { ed.click(); } catch (e) {}
  const active = document.activeElement === ed || ed.contains(document.activeElement);
  return active ? 'focused' : 'not_focused';
})()
"""

SHARE_COMPOSE_OPEN_JS = r"""
(() => {
  const dlg = document.querySelector('dialog[data-testid="dialog"]');
  if (dlg && (dlg.getAttribute('data-sdui-screen') || '').includes('ShareCompose')) {
    return true;
  }
  return Boolean(
    document.querySelector('[data-sdui-screen*="ShareCompose"]')
    || (dlg && dlg.querySelector('[data-sdui-screen*="ShareCompose"]'))
  );
})()
"""


SUBMIT_POST_JS = r"""
(() => {
  const postBtn = [...document.querySelectorAll('button')].find(b => (b.innerText || '').trim().toLowerCase() === 'post')
    || document.querySelector('button.share-actions__primary-action')
    || document.querySelector('button.artdeco-button--primary')
    || document.querySelector('button[data-view-name*="post-button"]');
  if (!postBtn) return JSON.stringify({error: 'post_btn_not_found'});
  const disabled = postBtn.disabled || postBtn.getAttribute('aria-disabled') === 'true';
  if (disabled) return JSON.stringify({error: 'post_btn_disabled'});
  postBtn.click();
  return JSON.stringify({clicked: true});
})()
"""

TOAST_QUERY_JS = r"""
(() => {
  const toastRoots = [
    ...document.querySelectorAll('.artdeco-toast-item, div[role="alert"]')
  ];
  for (const root of toastRoots) {
    const toastLink = root.querySelector('a[href*="/feed/update/urn:li:activity:"]')
      || root.querySelector('a[href*="urn:li:activity:"]')
      || root.querySelector('a[href*="/posts/"]');
    if (toastLink && toastLink.href) return toastLink.href;
  }
  for (const root of toastRoots) {
    const t = (root.innerText || '').toLowerCase();
    if (t.includes('post successful') || t.includes('your post was shared') || t.includes('view post')) {
      return 'success_toast_detected';
    }
  }
  return null;
})()
"""

POINTER_CLICK_JS = r"""
(selector) => {
  const el = document.querySelector(selector);
  if (!el) return 'not_found';
  const r = el.getBoundingClientRect();
  const o = {
    bubbles: true, cancelable: true, composed: true,
    clientX: r.left + r.width / 2, clientY: r.top + r.height / 2,
    button: 0, buttons: 1, pointerId: 1, pointerType: 'mouse', isPrimary: true,
  };
  el.dispatchEvent(new PointerEvent('pointerdown', o));
  el.dispatchEvent(new MouseEvent('mousedown', o));
  el.dispatchEvent(new PointerEvent('pointerup', {...o, buttons: 0}));
  el.dispatchEvent(new MouseEvent('mouseup', {...o, buttons: 0}));
  el.dispatchEvent(new MouseEvent('click', {...o, buttons: 0}));
  return 'clicked';
}
"""

# The composer header's "More" menu only offers Groups/Events/Newsletters, so it is
# never a fallback here.
EXPAND_CONTENT_TYPES_JS = f"({POINTER_CLICK_JS})('button[aria-label=\"Expand content types\"]')"

# After expanding, the document control is an <a>, not a <button>.
CLICK_DOCUMENT_ITEM_JS = f"({POINTER_CLICK_JS})('a[aria-label=\"Document\"], [aria-label=\"Document\"]')"

# "Choose file" creates the PDF input on demand and opens the OS dialog. Capture the
# input instead of letting the dialog open.
CAPTURE_FILE_INPUT_JS = r"""
(() => {
  window.__fileInput = null;
  const orig = HTMLInputElement.prototype.click;
  HTMLInputElement.prototype.click = function() {
    if (this.type === 'file') { window.__fileInput = this; return; }
    return orig.apply(this, arguments);
  };
  return 'patched';
})()
"""

CHOOSE_FILE_JS = r"""
(() => {
  const b = [...document.querySelectorAll('button')]
    .find(x => /choose file/i.test(x.innerText || ''));
  if (!b) return 'not_found';
  b.click();
  return 'clicked';
})()
"""

DOCUMENT_TITLE_JS = r"""
(title) => {
  const input = document.querySelector('input[placeholder*="descriptive title" i]')
    || document.querySelector('input[placeholder*="Title" i]')
    || document.querySelector('input[aria-label*="Title" i]')
    || document.querySelector('input[id*="document-title"]');
  if (input) {
    // React ignores a plain value assignment; go through the native setter.
    const setter = Object.getOwnPropertyDescriptor(window.HTMLInputElement.prototype, 'value').set;
    setter.call(input, title);
    if (input._valueTracker) input._valueTracker.setValue('');
    input.dispatchEvent(new Event('input', { bubbles: true }));
    input.dispatchEvent(new Event('change', { bubbles: true }));
  }

  const doneBtn = [...document.querySelectorAll('button')].find(b => {
    const t = (b.innerText || '').trim().toLowerCase();
    return t === 'done' || t === 'next';
  });
  if (doneBtn && !doneBtn.disabled) {
    doneBtn.click();
    return 'done_clicked';
  }
  return input ? 'title_filled_no_done' : 'no_title_input';
}
"""


class LinkedInAdapter(PlatformAdapter):
    """Adapter for LinkedIn using Chrome/Edge DevTools Protocol automation."""

    def __init__(self, port: int | None = None):
        cfg = settings.load()
        browser_cfg = cfg.get("browser", {})
        self._port = port or int(browser_cfg.get("port", 9444) if isinstance(browser_cfg, dict) else 9444)
        link_cfg = cfg.get("platforms", {}).get("linkedin", {})
        self._min_gap_hours = float(link_cfg.get("min_gap_hours", 4.0))
        self._profile_url = link_cfg.get("profile_url", "")

    @property
    def platform_name(self) -> str:
        return "linkedin"

    @property
    def capabilities(self) -> PlatformCapabilities:
        return PlatformCapabilities(
            max_characters=3000,
            supports_markdown=False,
            supports_images=True,
            max_images=9,
            supports_pdf_carousel=True,
            requires_public_image_url=False,
        )

    def _extract_profile_handle(self) -> str:
        """Extract the LinkedIn /in/<handle> slug from configured profile_url."""
        match = re.search(r"/in/([^/?#]+)", self._profile_url or "")
        return match.group(1).strip() if match else ""

    @staticmethod
    def _last_linkedin_post_at(state: dict[str, Any]) -> datetime | None:
        """Unit-testable alias for the module-level v3 timestamp helper."""
        return _last_linkedin_post_at(state)

    def _check_rate_limit(self) -> tuple[bool, str | None]:
        """Enforce minimum spacing using the v3 LinkedIn platform record.

        Reads ``posts[*].platforms.linkedin.at``. Any unreadable state or
        malformed timestamp fails closed with ``RateLimitError`` rather than
        silently allowing a post.
        """
        state_file = (
            STATE_PATH
            if STATE_PATH != (ROOT / "state.json")
            else settings.resolve_paths()["state"]
        )
        try:
            if not state_file.exists():
                return True, None
            st = json.loads(state_file.read_text(encoding="utf-8"))
            last_dt = _last_linkedin_post_at(st)
            if last_dt is None:
                return True, None

            now = datetime.now(timezone.utc)
            diff_hours = (now - last_dt).total_seconds() / 3600.0
            if diff_hours < self._min_gap_hours:
                return False, (
                    "LinkedIn rate-limit guardrail: only "
                    f"{diff_hours:.1f}h elapsed since last post. "
                    f"Minimum {self._min_gap_hours}h required."
                )
            return True, None
        except RateLimitError:
            raise
        except Exception as exc:
            print(
                f"  [ERROR] LinkedIn rate-limit check failed: {exc}",
                file=sys.stderr,
                flush=True,
            )
            raise RateLimitError(
                f"LinkedIn rate-limit check failed: {exc}",
                platform="linkedin",
                stage="rate_limit",
                min_gap_hours=self._min_gap_hours,
                context={"state_path": str(STATE_PATH), "error": str(exc)},
            ) from exc

    async def _open_stealth(self, url: str) -> Session:
        """Opens a CDP session and injects stealth webdriver masking scripts."""
        ws = await browser.open_page(url)
        sess = Session(ws)
        page = await sess.__aenter__()
        await page.send("Page.enable")
        await page.send("Runtime.enable")
        await page.send(
            "Page.addScriptToEvaluateOnNewDocument",
            source=STEALTH_JS,
        )
        # The script only applies to documents created after it is registered, so
        # the page must be (re)navigated here; otherwise the first load runs with
        # navigator.webdriver visible.
        await page.send("Page.navigate", url=url)
        return page

    async def _async_check_session(self) -> dict[str, Any]:
        browser.ensure_chrome()
        page = await self._open_stealth("https://www.linkedin.com/feed/")
        try:
            await browser.settle_page(page, 4.0)
            res_str = await page.eval(CHECK_SESSION_JS)
            data = json.loads(res_str or "{}")
            logged_in = bool(data.get("logged_in"))
            return {
                "ok": logged_in,
                "platform": "linkedin",
                "handle": data.get("handle") or ("logged_in_user" if logged_in else None),
                "error": None if logged_in else "Not logged in to linkedin.com in automation browser window",
            }
        finally:
            await page.__aexit__(None, None, None)

    def check_session(self) -> dict[str, Any]:
        """Check whether LinkedIn session is active in the automation browser."""
        try:
            return asyncio.run(self._async_check_session())
        except (CDPError, OSError, asyncio.TimeoutError, ValueError, RuntimeError) as exc:
            return {
                "ok": False,
                "platform": "linkedin",
                "handle": None,
                "error": str(exc),
            }

    async def _attach_images(self, page: Session, image_paths: list[Path]) -> bool:
        """Attaches 1-3 PNG images directly to LinkedIn post composer via the Media button."""
        valid_files = [browser.browser_file_path(p) for p in image_paths if p.exists() and p.suffix.lower() in (".png", ".jpg", ".jpeg", ".webp")]
        if not valid_files:
            return False

        # 1. Look for existing image input in composer
        node_id = None
        for _ in range(3):
            try:
                doc = await page.send("DOM.getDocument", depth=-1)
                root_id = doc.get("root", {}).get("nodeId", 0)
                if root_id:
                    inp = await page.send(
                        "DOM.querySelector",
                        nodeId=root_id,
                        selector='input[type="file"][accept*="image"], input[type="file"]',
                    )
                    node_id = inp.get("nodeId")
                    if node_id:
                        break
            except (CDPError, OSError, asyncio.TimeoutError, ValueError):
                pass
            await asyncio.sleep(0.3)

        # 2. If no direct input, click the Media toolbar button
        if not node_id:
            click_media_js = """
            (() => {
                const btn = document.querySelector('button[aria-label*="Media" i]')
                    || document.querySelector('button.share-promoted-detour-button[aria-label*="photo" i]')
                    || document.querySelector('button[componentkey*="dda61378"]');
                if (btn) { btn.click(); return 'clicked'; }
                return 'not_found';
            })()
            """
            trig = await page.eval(click_media_js)
            await asyncio.sleep(1.0)
            for _ in range(6):
                try:
                    doc = await page.send("DOM.getDocument", depth=-1)
                    root_id = doc.get("root", {}).get("nodeId", 0)
                    if root_id:
                        inp = await page.send(
                            "DOM.querySelector",
                            nodeId=root_id,
                            selector='input[type="file"][accept*="image"], input[type="file"]',
                        )
                        node_id = inp.get("nodeId")
                        if node_id:
                            break
                except (CDPError, OSError, asyncio.TimeoutError, ValueError):
                    pass
                await asyncio.sleep(0.4)

        if not node_id:
            return False

        # 3. Set files via CDP
        try:
            await page.send(
                "DOM.setFileInputFiles",
                files=valid_files,
                nodeId=node_id,
            )
        except (CDPError, OSError, ValueError):
            return False

        await asyncio.sleep(2.0)

        # 4. In LinkedIn media preview dialog, wait for upload processing and click "Next" / "Done"
        click_next_js = """
        (() => {
            const btns = [...document.querySelectorAll('button, div[role="button"]')];
            const nextBtn = document.querySelector('button.share-box-footer__primary-btn')
                || document.querySelector('button[aria-label="Next"]')
                || document.querySelector('button[aria-label="Done"]')
                || btns.find(b => {
                     const t = (b.innerText || b.getAttribute('aria-label') || '').trim().toLowerCase();
                     return t === 'next' || t === 'done';
                   });
            if (nextBtn && !nextBtn.disabled && !nextBtn.getAttribute('aria-disabled')) {
                nextBtn.scrollIntoView({block: 'center'});
                nextBtn.click();
                return 'clicked';
            }
            return nextBtn ? 'disabled' : 'not_found';
        })()
        """
        clicked = "not_found"
        for _ in range(15):
            clicked = await page.eval(click_next_js)
            if clicked == "clicked":
                break
            await asyncio.sleep(1.0)

        if clicked != "clicked":
            return False
        await asyncio.sleep(1.5)
        return True

    async def _attach_document(self, page: Session, pdf_path: Path, doc_title: str) -> bool:
        """Uploads a PDF through LinkedIn's document composer.

        The path was measured live on 2026-10-29: expand the content-type row, click
        the "Document" anchor (it navigates to the document composer), capture the
        on-demand PDF input, set the title, then Done returns to the post composer.
        """
        if not pdf_path.exists():
            return False

        abs_pdf = browser.browser_file_path(pdf_path)
        clean_title = (doc_title or pdf_path.stem).replace("\n", " ").strip()[:50]

        # Fast-Path: a PDF-accepting input already in the DOM (retry after a partial run)
        node_id = None
        for _ in range(5):
            try:
                doc = await page.send("DOM.getDocument", depth=-1)
                root_id = doc.get("root", {}).get("nodeId", 0)
                if root_id:
                    inp = await page.send(
                        "DOM.querySelector",
                        nodeId=root_id,
                        selector='input[type="file"][accept*="pdf"]',
                    )
                    node_id = inp.get("nodeId")
                    if node_id:
                        break
            except (CDPError, OSError, asyncio.TimeoutError, ValueError):
                pass
            await asyncio.sleep(0.4)

        if not node_id:
            if await page.eval(EXPAND_CONTENT_TYPES_JS) != "clicked":
                await capture_failure_artifacts(page, "linkedin")
                return False

            clicked = False
            for _ in range(16):
                await asyncio.sleep(0.5)
                if await page.eval(CLICK_DOCUMENT_ITEM_JS) == "clicked":
                    clicked = True
                    break
            if not clicked:
                await capture_failure_artifacts(page, "linkedin")
                return False

            # "Choose file" creates the input on demand; capture it so no OS dialog opens.
            await page.eval(CAPTURE_FILE_INPUT_JS)
            chosen = False
            for _ in range(20):
                await asyncio.sleep(0.5)
                if await page.eval(CHOOSE_FILE_JS) == "clicked":
                    chosen = True
                    break
            if not chosen:
                await capture_failure_artifacts(page, "linkedin")
                return False

        try:
            if node_id:
                await page.send("DOM.setFileInputFiles", files=[abs_pdf], nodeId=node_id)
            else:
                res = await page.send(
                    "Runtime.evaluate", expression="window.__fileInput", returnByValue=False
                )
                object_id = res.get("result", {}).get("objectId")
                if not object_id:
                    await capture_failure_artifacts(page, "linkedin")
                    return False
                await page.send("DOM.setFileInputFiles", files=[abs_pdf], objectId=object_id)

            # Upload processing, then the title + Done step
            title_done = False
            for _ in range(35):
                await asyncio.sleep(1.0)
                if await page.eval(f"({DOCUMENT_TITLE_JS})({json.dumps(clean_title)})") == "done_clicked":
                    title_done = True
                    break
            await asyncio.sleep(1.5)
            if not title_done:
                await capture_failure_artifacts(page, "linkedin")
                return False

            # Done lands back on the post composer; the caller types the text next.
            focused = False
            for _ in range(20):
                await asyncio.sleep(0.5)
                if await page.eval(FOCUS_EDITOR_JS) == "focused":
                    focused = True
                    break
            if not focused:
                await capture_failure_artifacts(page, "linkedin")
            return focused
        except (CDPError, OSError, asyncio.TimeoutError, ValueError):
            await capture_failure_artifacts(page, "linkedin")
            return False

    async def _trigger_composer(
        self,
        page: Session,
        attempts: int = 10,
        interval: float = 0.5,
    ) -> dict[str, Any]:
        """Wait for the share-box trigger to be ready/interactive, click it, and return diagnostics."""
        diag: dict[str, Any] = {"result": "not_found", "selector": None, "candidates": 0}
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(interval)
            try:
                raw = await page.eval(TRIGGER_COMPOSER_JS)
            except (CDPError, OSError, asyncio.TimeoutError) as exc:
                diag = {"result": f"eval_error:{exc}", "selector": None, "candidates": 0}
                continue
            diag = _trigger_diagnostics(raw)
            if diag.get("result") == "clicked":
                return diag
        return diag

    async def _wait_for_composer_editor(
        self,
        page: Session,
        attempts: int = 60,
        interval: float = 0.5,
        extra_settle: float = 2.0,
        extra_attempts: int = 10,
    ) -> str:
        """Poll for a visible, enabled, focused composer editor."""
        last_status = "no_dialog"
        for attempt in range(attempts):
            if attempt:
                await asyncio.sleep(interval)
            try:
                raw = await page.eval(FOCUS_EDITOR_JS)
            except (CDPError, OSError, asyncio.TimeoutError) as exc:
                last_status = f"eval_error:{exc}"
                continue
            last_status = _focus_status(raw)
            if last_status == "focused":
                return last_status

        if last_status in ("no_editor", "dialog_without_editor") and extra_attempts > 0:
            try:
                share_compose_open = bool(await page.eval(SHARE_COMPOSE_OPEN_JS))
            except (CDPError, OSError, asyncio.TimeoutError):
                share_compose_open = False
            if share_compose_open:
                try:
                    await page.send("Page.bringToFront")
                except Exception:
                    pass
                await asyncio.sleep(extra_settle)
                for _ in range(extra_attempts):
                    try:
                        raw = await page.eval(FOCUS_EDITOR_JS)
                    except (CDPError, OSError, asyncio.TimeoutError) as exc:
                        last_status = f"eval_error:{exc}"
                    else:
                        last_status = _focus_status(raw)
                        if last_status == "focused":
                            return last_status
                    await asyncio.sleep(interval)

        return last_status

    async def _async_publish(self, payload: PublishPayload) -> PublishResult:
        # 1. Spacing check. A malformed state raises RateLimitError and fails closed.
        allowed, msg = self._check_rate_limit()
        if not allowed:
            return PublishResult(
                platform="linkedin",
                success=False,
                error=msg,
            )

        browser.ensure_chrome()
        page = await self._open_stealth("https://www.linkedin.com/feed/")
        try:
            try:
                await page.send("Page.bringToFront")
            except Exception:
                pass
            await browser.settle_page(page, 4.0)

            # Retry trigger + editor focus on a bounded loop: LinkedIn's composer
            # modal can open in a stuck grey skeleton state that never mounts an
            # editor until the feed is reloaded and re-triggered.
            trigger: dict[str, Any] = {"result": "not_found", "selector": None, "candidates": 0}
            focus_status = "no_dialog"
            max_composer_attempts = 3
            for attempt in range(max_composer_attempts):
                if attempt > 0:
                    try:
                        await page.send("Page.navigate", url="https://www.linkedin.com/feed/")
                        await browser.settle_page(page, 4.0)
                    except (CDPError, OSError, asyncio.TimeoutError):
                        pass
                    try:
                        await page.send("Page.bringToFront")
                    except Exception:
                        pass

                trigger = await self._trigger_composer(page)
                if trigger.get("result") != "clicked":
                    focus_status = "trigger_failed"
                    continue

                focus_status = await self._wait_for_composer_editor(
                    page,
                    attempts=20,
                    interval=0.5,
                )
                if focus_status == "focused":
                    break

            if trigger.get("result") != "clicked":
                artifacts = await capture_failure_artifacts(page, "linkedin")
                raise ComposerOpenError(
                    "Could not open the LinkedIn composer: "
                    f"result={trigger.get('result')!r}, "
                    f"selector={trigger.get('selector')!r}, "
                    f"candidates={trigger.get('candidates', 0)}, "
                    f"selectors={LINKEDIN_COMPOSER_SELECTORS}, "
                    f"screenshot={artifacts.get('screenshot')}",
                    platform="linkedin",
                    stage="composer_open",
                    selector=trigger.get("selector") or "",
                    selectors=LINKEDIN_COMPOSER_SELECTORS,
                    candidates=int(trigger.get("candidates") or 0),
                    artifacts=artifacts,
                    context={"trigger": trigger, "attempts": max_composer_attempts},
                )

            if focus_status != "focused":
                artifacts = await capture_failure_artifacts(page, "linkedin")
                raise ComposerOpenError(
                    "LinkedIn composer dialog/editor did not become ready: "
                    f"status={focus_status!r}, selectors={LINKEDIN_COMPOSER_SELECTORS}, "
                    f"screenshot={artifacts.get('screenshot')}",
                    platform="linkedin",
                    stage="composer_ready",
                    selectors=LINKEDIN_COMPOSER_SELECTORS,
                    candidates=int(trigger.get("candidates") or 0),
                    artifacts=artifacts,
                    context={
                        "trigger": trigger,
                        "focus_status": focus_status,
                        "attempts": max_composer_attempts,
                    },
                )

            # 2. Resolve media precedence, then attach exactly one media mode.
            media_mode, pdf_target = _select_linkedin_media(payload)
            image_targets = [
                p for p in payload.media_paths if p.suffix.lower() in _IMAGE_SUFFIXES
            ] if media_mode == "images" else []
            if media_mode == "images":
                attached_img = await self._attach_images(page, image_targets)
                if not attached_img:
                    artifacts = await capture_failure_artifacts(page, "linkedin")
                    raise MediaContractError(
                        "LinkedIn image attach failed; refusing to publish text-only",
                        platform="linkedin",
                        stage="media_attach",
                        context={"trigger": trigger, "artifacts": artifacts},
                    )
                await asyncio.sleep(1.5)
                focus_status = await self._wait_for_composer_editor(page, attempts=10)
                if focus_status != "focused":
                    artifacts = await capture_failure_artifacts(page, "linkedin")
                    raise ComposerOpenError(
                        "LinkedIn editor lost focus after image attachment: "
                        f"status={focus_status!r}",
                        platform="linkedin",
                        stage="composer_ready_after_media",
                        selectors=LINKEDIN_COMPOSER_SELECTORS,
                        candidates=int(trigger.get("candidates") or 0),
                        artifacts=artifacts,
                        context={"trigger": trigger, "focus_status": focus_status},
                    )

            # 3. Attach Carousel PDF only when the media contract selected it.
            elif media_mode == "document" and pdf_target is not None:
                doc_title = payload.extra_metadata.get("document_title") or payload.text.split("\n")[0][:60]
                attached = await self._attach_document(page, pdf_target, doc_title)
                if not attached:
                    artifacts = await capture_failure_artifacts(page, "linkedin")
                    return PublishResult(
                        platform="linkedin",
                        success=False,
                        error=(
                            "Failed to attach PDF carousel document; refusing to "
                            "publish a text-only substitute. "
                            f"screenshot={artifacts.get('screenshot')}"
                        ),
                        artifacts=artifacts,
                    )
                await asyncio.sleep(1.5)

            # Inject text via CDP Input.insertText.
            await page.send("Input.insertText", text=payload.text)
            await asyncio.sleep(1.0)

            # Ensure LinkedIn's Lexical/ProseMirror framework registers the content.
            await page.eval("""
            (() => {
                const ed = document.querySelector('div[role="dialog"] div[contenteditable="true"]')
                    || document.querySelector('div.artdeco-modal div[contenteditable="true"]')
                    || document.querySelector('div.tiptap.ProseMirror')
                    || document.querySelector('div.editor-content div[contenteditable="true"]')
                    || document.querySelector('div[role="textbox"][contenteditable="true"]');
                if (ed) {
                    ed.dispatchEvent(new Event('input', { bubbles: true }));
                    ed.dispatchEvent(new Event('change', { bubbles: true }));
                }
            })()
            """)
            await asyncio.sleep(1.0)

            # Wait and submit with poll for enabled state.
            sub_res = {"error": "post_btn_disabled"}
            for _ in range(10):
                sub_res_str = await page.eval(SUBMIT_POST_JS)
                sub_res = json.loads(sub_res_str or "{}")
                if not sub_res.get("error"):
                    break
                await asyncio.sleep(1.0)

            if sub_res.get("error"):
                artifacts = await capture_failure_artifacts(page, "linkedin")
                return PublishResult(
                    platform="linkedin",
                    success=False,
                    error=f"LinkedIn post submission error: {sub_res.get('error')}",
                    artifacts=artifacts,
                )

            # In-page toast verification loop (poll for up to 5 seconds).
            toast_url = None
            verified = False
            post_id = None
            for _ in range(5):
                await asyncio.sleep(1.0)
                try:
                    toast_res = await page.eval(TOAST_QUERY_JS)
                    if toast_res and toast_res != "null":
                        if toast_res == "success_toast_detected":
                            verified = True
                            break
                        candidate_url = _normalize_post_url(str(toast_res))
                        if _is_valid_post_permalink(candidate_url):
                            toast_url = candidate_url
                            verified = True
                            post_id = _extract_activity_id(candidate_url)
                            break
                except (CDPError, OSError, asyncio.TimeoutError):
                    pass

            # If toast was not detected, fall back to recent activity feed verification.
            if not verified:
                verified = await self._async_verify(None, payload.text)

            raw_response: dict[str, Any] = {"submitted": True, "toast_url": toast_url}
            reply_text = str((payload.extra_metadata or {}).get("reply_text") or "").strip()
            if verified and toast_url and reply_text:
                try:
                    comment_ok = await self._async_post_first_comment(
                        str(toast_url),
                        reply_text,
                        expected_text=payload.text,
                        expected_author_handle=self._extract_profile_handle(),
                    )
                    raw_response["reply_posted"] = bool(comment_ok)
                    if not comment_ok:
                        _LOG.warning("linkedin_first_comment_failed: did not confirm for %s", toast_url)
                except Exception as exc:
                    raw_response["reply_posted"] = False
                    _LOG.warning("linkedin_first_comment_failed: %s", exc)
            elif reply_text and not toast_url:
                raw_response["reply_posted"] = False
                _LOG.info("linkedin_first_comment_skipped: no verified post permalink for reply_text")

            return PublishResult(
                platform="linkedin",
                success=True,
                post_id=post_id,
                url=toast_url,
                verified=verified,
                raw_response=raw_response,
            )
        finally:
            await page.__aexit__(None, None, None)

    async def _async_post_first_comment(
        self,
        activity_url: str,
        comment_text: str,
        *,
        expected_text: str = "",
        expected_author_handle: str = "",
    ) -> bool:
        """Post First Comment on LinkedIn only after positively verifying the target post."""
        clean_url = _normalize_post_url(activity_url)
        if not _is_valid_post_permalink(clean_url):
            _LOG.warning("linkedin_first_comment_skipped: invalid post permalink %r", activity_url)
            return False

        activity_id = _extract_activity_id(clean_url) or ""
        norm_snippet = re.sub(r"\s+", " ", (expected_text or "")[:60]).strip().lower()
        author_handle = (expected_author_handle or "").strip().lower()

        page = await self._open_stealth(clean_url)
        try:
            await browser.settle_page(page, 4.0)
            verify_and_focus_js = f"""(() => {{
                const activityId = {json.dumps(activity_id)};
                const snippet = {json.dumps(norm_snippet)};
                const authorHandle = {json.dumps(author_handle)};
                const norm = (s) => (s || '').replace(/\\s+/g, ' ').trim().toLowerCase();

                window.__omniTargetPost = null;
                const href = (window.location && window.location.href) ? window.location.href : '';
                if (activityId && href && !href.includes('urn:li:activity:' + activityId) && !href.includes('/posts/')) {{
                    return 'post_not_verified:url_mismatch';
                }}

                let container = null;
                if (activityId) {{
                    const urn = 'urn:li:activity:' + activityId;
                    container = document.querySelector('[data-urn*="' + urn + '"]')
                        || document.querySelector('[data-id*="' + urn + '"]');
                    if (!container) {{
                        const candidates = [...document.querySelectorAll('div.feed-shared-update-v2, article, div.occludable-update')];
                        container = candidates.find(el => el.querySelector('a[href*="' + urn + '"]')) || null;
                    }}
                }}
                if (!container) {{
                    const onPermalink = !activityId || !href || href.includes('urn:li:activity:' + activityId) || href.includes('/posts/');
                    if (onPermalink) {{
                        container = document.querySelector('div[role="main"], main');
                    }}
                }}
                if (!container) return 'post_not_verified:container_not_found';

                if (snippet && !norm(container.innerText).includes(snippet)) {{
                    return 'post_not_verified:text_mismatch';
                }}
                if (authorHandle) {{
                    const authorLinks = [...container.querySelectorAll('a[href*="/in/"]')];
                    if (authorLinks.length > 0) {{
                        const matchesAuthor = authorLinks.some(a =>
                            (a.getAttribute('href') || '').toLowerCase().includes('/in/' + authorHandle)
                        );
                        if (!matchesAuthor) return 'post_not_verified:author_mismatch';
                    }}
                }}

                window.__omniTargetPost = container;
                const commentBtn = [...container.querySelectorAll('button')]
                    .find(b => /comment/i.test((b.innerText || '') + ' ' + (b.getAttribute('aria-label') || '')));
                if (commentBtn) commentBtn.click();
                const ed = container.querySelector('.comments-comment-box__form div[contenteditable="true"]')
                    || container.querySelector('div[role="textbox"][aria-label*="comment" i]')
                    || container.querySelector('div.ql-editor[contenteditable="true"]');
                if (ed) {{ ed.focus(); ed.click(); return 'focused'; }}
                return commentBtn ? 'clicked_comment' : 'none';
            }})()"""
            focused = await page.eval(verify_and_focus_js)
            if focused == "clicked_comment":
                await asyncio.sleep(1.5)
                focused = await page.eval(
                    """(() => {
                        const container = window.__omniTargetPost;
                        if (!container) return 'post_not_verified:lost_container';
                        const ed = container.querySelector('.comments-comment-box__form div[contenteditable="true"]')
                            || container.querySelector('div[role="textbox"][aria-label*="comment" i]')
                            || container.querySelector('div.ql-editor[contenteditable="true"]');
                        if (ed) { ed.focus(); ed.click(); return 'focused'; }
                        return 'none';
                    })()"""
                )
            if focused != "focused":
                _LOG.warning("linkedin_first_comment_aborted: focus_status=%r for %s", focused, clean_url)
                return False
            await page.send("Input.insertText", text=comment_text)
            await asyncio.sleep(1.0)
            submitted = await page.eval(
                """(() => {
                    const container = window.__omniTargetPost;
                    if (!container) return false;
                    const btn = container.querySelector('button.comments-comment-box__submit-button')
                        || [...container.querySelectorAll('.comments-comment-box__form button, button')]
                            .find(b => /^(comment|post)$/i.test((b.innerText || '').trim()));
                    if (!btn || btn.disabled) return false;
                    btn.click();
                    return true;
                })()"""
            )
            if not submitted:
                return False
            await asyncio.sleep(2.0)
            return True
        finally:
            await page.__aexit__(None, None, None)

    def _official_api_credentials(self) -> tuple[str, str]:
        token = settings.get_env("OMNIPOST_LINKEDIN_ACCESS_TOKEN").strip()
        urn = settings.get_env("OMNIPOST_LINKEDIN_PERSON_URN").strip()
        if not (token and urn):
            cfg = settings.load()
            li_cfg = cfg.get("platforms", {}).get("linkedin", {})
            if isinstance(li_cfg, dict):
                token = token or str(li_cfg.get("access_token") or "").strip()
                urn = urn or str(li_cfg.get("person_urn") or "").strip()
        if urn and not urn.startswith("urn:"):
            urn = f"urn:li:person:{urn}"
        return token, urn

    def _publish_official_api(self, payload: PublishPayload, token: str, author_urn: str) -> PublishResult:
        """Publish to LinkedIn REST `POST /rest/posts` when token + person_urn are configured."""
        import requests

        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
            "LinkedIn-Version": "202405",
            "X-Restli-Protocol-Version": "2.0.0",
        }
        body = {
            "author": author_urn,
            "commentary": payload.text,
            "visibility": "PUBLIC",
            "distribution": {
                "feedDistribution": "MAIN_FEED",
                "targetEntities": [],
                "thirdPartyDistributionChannels": [],
            },
            "lifecycleState": "PUBLISHED",
            "isReshareDisabledByAuthor": False,
        }
        try:
            resp = requests.post(
                "https://api.linkedin.com/rest/posts",
                headers=headers,
                json=body,
                timeout=30,
            )
            if resp.status_code not in (200, 201):
                err_data = resp.json() if resp.content else {}
                msg = err_data.get("message") or f"HTTP {resp.status_code}"
                return PublishResult(
                    platform="linkedin",
                    success=False,
                    verified=False,
                    error=f"LinkedIn API error: {msg}",
                    raw_response=err_data if isinstance(err_data, dict) else {"status": resp.status_code},
                )
            post_id = str(resp.headers.get("x-restli-id") or "").strip()
            if not post_id and resp.content:
                try:
                    post_id = str((resp.json() or {}).get("id") or "").strip()
                except Exception:
                    pass
            post_url = f"https://www.linkedin.com/feed/update/{post_id}/" if post_id else None
            res_obj = PublishResult(
                platform="linkedin",
                success=True,
                post_id=post_id or None,
                url=post_url,
                verified=True,
                raw_response={"id": post_id, "mode": "official_api"},
            )
            try:
                from datetime import datetime, timezone
                from scripts import ledger
                now = datetime.now(timezone.utc)
                st = ledger.load_state()
                ledger.record_platform_status(
                    st,
                    date=now.strftime("%Y-%m-%d"),
                    slot="manual",
                    platform="linkedin",
                    result=res_obj,
                    text=payload.text,
                    auto_save=True,
                )
            except Exception:
                pass
            return res_obj
        except Exception as exc:
            return PublishResult(platform="linkedin", success=False, verified=False, error=str(exc))

    def publish(self, payload: PublishPayload) -> PublishResult:
        """Publish post to LinkedIn via official REST API if configured, else CDP."""
        token, author_urn = self._official_api_credentials()
        if token and author_urn:
            return self._publish_official_api(payload, token, author_urn)
        try:
            return asyncio.run(self._async_publish(payload))
        except AdapterError as exc:
            return PublishResult(
                platform="linkedin",
                success=False,
                error=str(exc),
                artifacts=dict(getattr(exc, "artifacts", {}) or {}),
                raw_response={
                    "error_type": type(exc).__name__,
                    "platform": exc.platform,
                    "stage": exc.stage,
                    "context": dict(exc.context),
                },
            )
        except (CDPError, OSError, asyncio.TimeoutError) as exc:
            return PublishResult(
                platform="linkedin",
                success=False,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def _async_verify(self, post_id: str | None, text_snippet: str) -> bool:
        """Read-back verification on recent activity page with retry polling."""
        profile = self._profile_url.strip().rstrip("/")
        if profile and not profile.startswith(("http://", "https://")):
            profile = f"https://{profile}"
        target_url = (
            f"{profile}/recent-activity/all/"
            if profile
            else "https://www.linkedin.com/feed/"
        )
        try:
            page = await self._open_stealth(target_url)
            try:
                await browser.settle_page(page, 4.0)
                deadline = time.time() + 10.0
                norm_snippet = re.sub(r"\s+", " ", text_snippet[:40]).strip().lower()

                # LinkedIn's post containers no longer use stable classes or
                # data-urn, so readback checks the rendered page text instead.
                check_js = "(() => document.body.innerText || '')()"

                while time.time() < deadline:
                    await asyncio.sleep(2.0)
                    try:
                        body = await page.eval(check_js)
                    except (CDPError, OSError, asyncio.TimeoutError, ValueError):
                        body = ""

                    if norm_snippet in re.sub(r"\s+", " ", body or "").lower():
                        return True
                return False

            finally:
                await page.__aexit__(None, None, None)
        except (CDPError, OSError, asyncio.TimeoutError, ValueError):
            return False

    def verify(self, post_id: str | None, text_snippet: str) -> bool:
        """Synchronous wrapper for activity verification."""
        try:
            return asyncio.run(self._async_verify(post_id, text_snippet))
        except (CDPError, OSError, asyncio.TimeoutError, ValueError, RuntimeError):
            return False
