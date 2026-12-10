import asyncio
import logging
import os
import sys
from pathlib import Path
from typing import Any

import requests

from adapters.base import (
    AdapterError,
    PlatformAdapter,
    PlatformCapabilities,
    PublishPayload,
    PublishResult,
)
from scripts import browser, post, settings
from scripts.browser import CDPError

_LOG = logging.getLogger(__name__)


class XAdapter(PlatformAdapter):
    """Adapter for X (Twitter) using Chrome/Edge DevTools Protocol automation."""

    def __init__(self, port: int | None = None):
        cfg = settings.load()
        browser_cfg = cfg.get("browser", {})
        self._port = port or int(browser_cfg.get("port", 9444) if isinstance(browser_cfg, dict) else 9444)

    @property
    def platform_name(self) -> str:
        return "x"

    @property
    def capabilities(self) -> PlatformCapabilities:
        limits = settings.limit()
        return PlatformCapabilities(
            max_characters=limits.get("chars", 280),
            supports_markdown=False,
            supports_images=True,
            max_images=4,
            supports_pdf_carousel=False,
            requires_public_image_url=False,
        )

    def check_session(self) -> dict[str, Any]:
        """Check active session for X via CDP."""
        try:
            info = asyncio.run(post.session_info())
            handle = info.get("handle")
            return {
                "ok": bool(handle),
                "platform": "x",
                "handle": handle,
                "tier": info.get("tier", "free"),
                "error": None if handle else "No active X session or handle found",
            }
        except Exception as exc:
            return {
                "ok": False,
                "platform": "x",
                "handle": None,
                "tier": "unknown",
                "error": str(exc),
            }

    def _official_api_token(self) -> str:
        env_tok = settings.get_env("OMNIPOST_X_ACCESS_TOKEN").strip()
        if env_tok:
            return env_tok
        cfg = settings.load()
        x_cfg = cfg.get("platforms", {}).get("x", {})
        if isinstance(x_cfg, dict):
            return str(x_cfg.get("access_token") or x_cfg.get("api_bearer_token") or "").strip()
        return ""

    def _publish_official_api(self, payload: PublishPayload, token: str) -> PublishResult:
        """Publish to X v2 API (`POST /2/tweets`) when OAuth 2.0 Bearer token is configured."""
        headers = {
            "Authorization": f"Bearer {token}",
            "Content-Type": "application/json",
        }
        try:
            resp = requests.post(
                "https://api.twitter.com/2/tweets",
                headers=headers,
                json={"text": payload.text},
                timeout=30,
            )
            data = resp.json() if resp.content else {}
            if resp.status_code not in (200, 201):
                err = data.get("detail") or data.get("title") or f"HTTP {resp.status_code}"
                return PublishResult(
                    platform="x",
                    success=False,
                    verified=False,
                    error=f"X API error: {err}",
                    raw_response=data if isinstance(data, dict) else {"status": resp.status_code},
                )
            tweet_data = data.get("data") or {}
            tweet_id = str(tweet_data.get("id") or "")
            tweet_url = f"https://x.com/i/web/status/{tweet_id}" if tweet_id else None

            reply_text = str((payload.extra_metadata or {}).get("reply_text") or "").strip()
            if tweet_id and reply_text:
                try:
                    r_resp = requests.post(
                        "https://api.twitter.com/2/tweets",
                        headers=headers,
                        json={"text": reply_text, "reply": {"in_reply_to_tweet_id": tweet_id}},
                        timeout=20,
                    )
                    data["reply_posted"] = r_resp.status_code in (200, 201)
                except Exception as exc:
                    _LOG.warning("x_api_reply_failed: %s", exc)
                    data["reply_posted"] = False

            res_obj = PublishResult(
                platform="x",
                success=True,
                post_id=tweet_id or None,
                url=tweet_url,
                verified=True,
                raw_response=data if isinstance(data, dict) else {},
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
                    platform="x",
                    result=res_obj,
                    text=payload.text,
                    auto_save=True,
                )
            except Exception:
                pass
            return res_obj
        except Exception as exc:
            return PublishResult(platform="x", success=False, verified=False, error=str(exc))

    def publish(self, payload: PublishPayload) -> PublishResult:
        """Publish post to X via official v2 API if configured, else CDP composer automation."""
        token = self._official_api_token()
        if token:
            return self._publish_official_api(payload, token)

        browser.ensure_chrome()
        media_paths = [Path(path) for path in payload.media_paths[: self.capabilities.max_images]]
        try:
            if len(media_paths) > 1:
                print(
                    f"  [X] Attaching {len(media_paths)} cards (cap {self.capabilities.max_images})",
                    file=sys.stderr,
                    flush=True,
                )
                res = asyncio.run(
                    post.do_post(
                        text=payload.text,
                        images=media_paths,
                    )
                )
            else:
                image_path: Path | None = media_paths[0] if media_paths else None
                res = asyncio.run(
                    post.do_post(
                        text=payload.text,
                        image=image_path,
                    )
                )

            # X's toast only renders once the platform accepts the post, so a toast
            # without a readback match is submitted-but-unverified, never a failure:
            # ``failed`` is retryable and would post the same text twice.
            posted = bool(res.get("posted"))
            submitted = bool(res.get("toast_sent"))
            success = posted or submitted
            verified = bool(res.get("verified"))
            tweet_url = res.get("tweet_url")
            err = res.get("error")
            if not success and not err:
                err = "Post submission failed or timed out"
            elif success and not posted:
                err = "Post was submitted, but timeline readback verification timed out"

            reply_text = str((payload.extra_metadata or {}).get("reply_text") or "").strip()
            if verified and tweet_url and reply_text:
                try:
                    reply_ok = asyncio.run(self._async_post_reply(str(tweet_url), reply_text))
                    res["reply_posted"] = bool(reply_ok)
                    if not reply_ok:
                        _LOG.warning("x_reply_failed: reply did not confirm for %s", tweet_url)
                except Exception as exc:
                    res["reply_posted"] = False
                    _LOG.warning("x_reply_failed: %s", exc)

            return PublishResult(
                platform="x",
                success=success,
                url=tweet_url,
                verified=verified,
                error=err,
                raw_response=res,
            )
        except AdapterError:
            raise
        except (CDPError, OSError, asyncio.TimeoutError) as exc:
            return PublishResult(
                platform="x",
                success=False,
                error=f"{type(exc).__name__}: {exc}",
            )

    async def _async_post_reply(self, tweet_url: str, reply_text: str) -> bool:
        """Best-effort Reply #1 on X after the main post is verified."""
        page = await post._open(tweet_url)
        try:
            await browser.settle_page(page, 4.0)
            focused = await page.eval(
                """(() => {
                    const box = document.querySelector('[data-testid="tweetTextarea_0"]')
                        || document.querySelector('[role="textbox"][contenteditable="true"]')
                        || document.querySelector('textarea');
                    if (box) { box.click(); box.focus(); return 'box'; }
                    const replyBtn = document.querySelector('[data-testid="reply"]');
                    if (replyBtn) { replyBtn.click(); return 'clicked_reply'; }
                    return 'none';
                })()"""
            )
            if focused == "clicked_reply":
                await asyncio.sleep(1.5)
                focused = await page.eval(
                    """(() => {
                        const box = document.querySelector('[data-testid="tweetTextarea_0"]')
                            || document.querySelector('[role="textbox"][contenteditable="true"]')
                            || document.querySelector('textarea');
                        if (box) { box.click(); box.focus(); return 'box'; }
                        return 'none';
                    })()"""
                )
            if focused != "box":
                return False
            pos = await page.eval(
                """(() => {
                    const box = document.querySelector('[data-testid="tweetTextarea_0"]')
                        || document.querySelector('[role="textbox"][contenteditable="true"]')
                        || document.querySelector('textarea');
                    if (!box || box.tagName !== 'TEXTAREA') return null;
                    const r = box.getBoundingClientRect();
                    if (!r || (!r.width && !r.height)) return null;
                    return {x: Math.round(r.left + Math.min(20, r.width / 2)), y: Math.round(r.top + Math.min(15, r.height / 2))};
                })()"""
            )
            if pos and isinstance(pos, dict) and "x" in pos and "y" in pos:
                await page.send("Input.dispatchMouseEvent", type="mousePressed", x=pos["x"], y=pos["y"], button="left", clickCount=1)
                await page.send("Input.dispatchMouseEvent", type="mouseReleased", x=pos["x"], y=pos["y"], button="left", clickCount=1)
                await asyncio.sleep(0.2)
            await page.send("Input.insertText", text=reply_text)
            await asyncio.sleep(1.0)
            clicked = await page.eval(
                """(() => {
                    const btn = document.querySelector('[data-testid="tweetButtonInline"]')
                        || document.querySelector('[data-testid="tweetButton"]')
                        || [...document.querySelectorAll('button, div[role="button"]')].find(
                            b => ['Reply', 'Post'].includes((b.innerText || b.textContent || '').trim())
                        );
                    if (!btn || btn.disabled || btn.getAttribute('aria-disabled') === 'true') return false;
                    btn.click();
                    return true;
                })()"""
            )
            if not clicked:
                return False
            await asyncio.sleep(2.0)
            return True
        finally:
            await page.__aexit__(None, None, None)

    def verify(self, post_id: str | None, text_snippet: str) -> bool:
        """Verify post is live by inspecting recent profile timeline."""
        try:
            head = post._norm(text_snippet)[:40]
            posts = asyncio.run(post._read_profile(target=head, wait=60.0))
            for p in posts:
                if head in post._norm(p.get("text", "")):
                    return True
            return False
        except (CDPError, OSError, asyncio.TimeoutError, ValueError):
            return False
