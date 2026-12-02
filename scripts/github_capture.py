#!/usr/bin/env python
"""Capture a 1280x720 viewport screenshot of a GitHub repository via OmniPost's CDP browser."""
from __future__ import annotations

import asyncio
import base64
import json
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any

try:
    from scripts import browser
except ImportError:
    import browser

ROOT = Path(__file__).resolve().parent.parent
DEFAULT_OUT = ROOT / "shots" / "repo_preview.png"
VIEWPORT_WIDTH = 1280
VIEWPORT_HEIGHT = 720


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


def capture_repo_screenshot(
    repo_url: str,
    out_path: Path | None = None,
    port: int = 9444,
) -> Path | None:
    """Capture a 1280x720 PNG screenshot of `repo_url` via CDP.

    Connects to OmniPost's CDP browser on `port`, opens `repo_url`, waits for
    page load, captures the viewport via ``Page.captureScreenshot``, and writes
    the PNG to ``out_path`` (defaulting to ``shots/repo_preview.png``).

    Fail-safe: returns the output ``Path`` on success or ``None`` on any error.
    """
    try:
        parsed = urllib.parse.urlparse((repo_url or "").strip())
        if parsed.scheme not in ("http", "https") or not parsed.netloc:
            return None
        target_path = Path(out_path) if out_path is not None else DEFAULT_OUT
        png_bytes = asyncio.run(_capture_async(repo_url.strip(), port))
        if not png_bytes:
            return None
        target_path.parent.mkdir(parents=True, exist_ok=True)
        target_path.write_bytes(png_bytes)
        return target_path
    except Exception:
        return None
