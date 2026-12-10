#!/usr/bin/env python
"""Capture a 1280x720 viewport screenshot of a GitHub repository via OmniPost's CDP browser."""
from __future__ import annotations

import asyncio
import base64
import io
import json
import re
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from scripts import browser, settings
except ImportError:
    import browser
    import settings

ROOT = Path(__file__).resolve().parent.parent
_DEFAULT_OUT = ROOT / "shots" / "repo_preview.png"
DEFAULT_OUT = _DEFAULT_OUT
VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 720
_MIN_BODY_STDDEV = 8.0
_GITHUB_REPO_RE = re.compile(r"^https?://(?:www\.)?github\.com/([^/]+)/([^/?#]+)")

_REPO_READY_JS = r"""
(() => {
  if (document.readyState !== 'complete') return false;
  const el = document.querySelector('#repository-container-header, article.markdown-body, main');
  if (!el) return false;
  const textLen = (el.innerText || '').trim().length;
  const rect = el.getBoundingClientRect();
  return textLen > 100 && rect.height > 200;
})()
"""


def _cdp_http_json(path: str, port: int, timeout: float = 5.0) -> Any:
    """Fetch JSON from the CDP HTTP endpoint on `port`."""
    url = f"http://{browser._host()}:{port}{path}"
    with urllib.request.urlopen(url, timeout=timeout) as resp:
        return json.load(resp)


def _close_tab_on_port(tid: str, port: int) -> None:
    """Best-effort close of a CDP target tab on `port`."""
    if not tid:
        return
    try:
        with urllib.request.urlopen(
            f"http://{browser._host()}:{port}/json/close/{tid}", timeout=5
        ):
            pass
    except Exception:
        pass


def _ensure_cdp_version(port: int) -> dict[str, Any]:
    """Return /json/version from `port`, launching Chrome if `port` matches config."""
    try:
        return _cdp_http_json("/json/version", port, timeout=3.0)
    except Exception:
        if port == browser._port():
            browser.ensure_chrome()
            return _cdp_http_json("/json/version", port, timeout=5.0)
        raise


async def _capture_async(repo_url: str, port: int, settle: float = 2.5) -> bytes:
    """Open `repo_url` at 1280x720 in a fresh CDP tab and return PNG bytes."""
    version = _ensure_cdp_version(port)
    browser_ws = browser._rewrite_ws(version["webSocketDebuggerUrl"])

    async with browser.Session(browser_ws) as b:
        target = await b.send("Target.createTarget", url=repo_url)
        tid = target["targetId"]

    try:
        tab_ws: str | None = None
        for _ in range(40):
            for tab in _cdp_http_json("/json/list", port, timeout=5.0):
                if tab.get("id") == tid and tab.get("webSocketDebuggerUrl"):
                    tab_ws = browser._rewrite_ws(tab["webSocketDebuggerUrl"])
                    break
            if tab_ws:
                break
            await asyncio.sleep(0.3)

        if not tab_ws:
            raise browser.CDPError("new tab never appeared in /json/list")

        async with browser.Session(tab_ws) as page:
            await page.send("Page.enable")
            await page.send("Runtime.enable")
            await page.send(
                "Emulation.setDeviceMetricsOverride",
                width=VIEWPORT_WIDTH,
                height=VIEWPORT_HEIGHT,
                deviceScaleFactor=1,
                mobile=False,
            )
            await browser.settle_page(page, settle)
            dom_ready = False
            for _ in range(24):
                try:
                    dom_ready = bool(await page.eval(_REPO_READY_JS))
                except Exception:
                    dom_ready = False
                if dom_ready:
                    break
                await asyncio.sleep(0.5)
            if not dom_ready:
                raise browser.CDPError("repo body did not finish rendering")

            res = await page.send(
                "Page.captureScreenshot",
                format="png",
                captureBeyondViewport=False,
            )
            data_b64 = res.get("data")
            if not data_b64:
                raise browser.CDPError("Page.captureScreenshot returned empty data")
            return base64.b64decode(data_b64)
    finally:
        _close_tab_on_port(tid, port)


def is_valid_repo_screenshot(png_bytes: bytes) -> bool:
    """Verify the lower 80% of the screenshot is not a blank/uniform background."""
    if not png_bytes or len(png_bytes) < 2000:
        return False
    try:
        from PIL import Image, ImageStat

        with Image.open(io.BytesIO(png_bytes)) as img:
            w, h = img.size
            if w < 100 or h < 100:
                return False
            # Skip the top 20% (navbar) so a navbar-only capture cannot pass.
            body_crop = img.crop((0, int(h * 0.20), w, h)).convert("L")
            stddev = ImageStat.Stat(body_crop).stddev[0]
            return stddev >= _MIN_BODY_STDDEV
    except ImportError:
        return len(png_bytes) >= 15000
    except Exception:
        return False


def _fetch_github_opengraph(repo_url: str, timeout: float = 10.0) -> bytes | None:
    """Fetch GitHub's built-in 1280x640 OpenGraph social card for `owner/repo`."""
    m = _GITHUB_REPO_RE.match((repo_url or "").strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2).removesuffix(".git")
    og_url = f"https://opengraph.githubassets.com/1/{owner}/{repo}"
    try:
        req = urllib.request.Request(
            og_url,
            headers={"User-Agent": "OmniPost/3.0"},
        )
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = resp.read()
        return data if is_valid_repo_screenshot(data) else None
    except Exception:
        return None


def capture_repo_screenshot(
    repo_url: str,
    out_path: Path | None = None,
    port: int = 9444,
) -> Path | None:
    """Capture a verified 1280x720 PNG screenshot of `repo_url` via CDP.

    Verification & 3-tier fallback:
    1. CDP screenshot with DOM readiness + pixel variance gate (rejects blank pages).
    2. GitHub OpenGraph social card (``opengraph.githubassets.com``) if CDP fails.
    3. Returns ``None`` so the caller falls back to a rendered 16:9 infocard.
    """
    try:
        cleaned_url = (repo_url or "").strip()
        parsed = urllib.parse.urlparse(cleaned_url)
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        if out_path is not None:
            target_path = Path(out_path)
        elif DEFAULT_OUT != _DEFAULT_OUT:
            target_path = DEFAULT_OUT
        else:
            target_path = settings.resolve_paths()["shots"] / "repo_preview.png"

        png_bytes: bytes | None = None
        try:
            candidate = asyncio.run(_capture_async(cleaned_url, port))
            if is_valid_repo_screenshot(candidate):
                png_bytes = candidate
        except Exception:
            png_bytes = None

        if png_bytes is None:
            png_bytes = _fetch_github_opengraph(cleaned_url)

        if not png_bytes:
            return None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(png_bytes)
        return target_path
    except Exception:
        return None
