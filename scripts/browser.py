#!/usr/bin/env python
"""Minimal Chrome DevTools Protocol driver for OmniPost.

Talks straight to a Chrome/Chromium debugging port, against a dedicated profile
directory that only this tool uses. No browser-automation framework, no
Playwright, no Selenium - one dependency (`websockets`).

Why a *dedicated* profile: your everyday browser has several accounts signed in.
Driving that one risks posting as the wrong account. This launches its own
profile, so the session is isolated and unambiguous.

CLI:
  python browser.py info      # is Chrome up, which tabs are open
  python browser.py launch    # start the automation browser
"""
from __future__ import annotations

import asyncio
import ipaddress
import json
import os
import socket
import subprocess
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

try:
    from scripts import settings
except ImportError:
    import settings

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class CDPError(RuntimeError):
    pass


try:
    from websockets.exceptions import WebSocketException as _WebSocketException
except ImportError:  # pragma: no cover - optional at import time
    class _WebSocketException(Exception):
        pass


def _env_var(key: str, profile: str | None = None) -> str:
    if settings._resolve_profile_name(profile) is not None:
        return settings.get_env(key, profile=profile)
    return (os.environ.get(key) or "").strip()


def _browser_config(profile: str | None = None) -> dict:
    cfg = settings.load(profile=profile) if profile is not None else settings.load()
    return cfg.get("browser") or {}


def _port(profile: str | None = None) -> int:
    bcfg = _browser_config(profile=profile) if profile is not None else _browser_config()
    return int(bcfg.get("port") or 9222)


def _host_raw(profile: str | None = None) -> str:
    bcfg = _browser_config(profile=profile) if profile is not None else _browser_config()
    return (_env_var("BROWSER_HOST", profile=profile)
            or bcfg.get("host")
            or "127.0.0.1").strip()


def _host(profile: str | None = None) -> str:
    """Resolve the CDP host.

    Docker Desktop reaches the Windows host through ``host.docker.internal``,
    but Edge/Chrome rejects a Host header that is not an IP or localhost. Resolve
    the name to its IP so both HTTP and websocket CDP requests pass that check.
    """
    raw = _host_raw(profile=profile) if profile is not None else _host_raw()
    if raw.lower() in ("localhost", "127.0.0.1", "::1"):
        return "127.0.0.1"
    try:
        ipaddress.ip_address(raw)
        return raw
    except ValueError:
        try:
            return socket.gethostbyname(raw)
        except OSError:
            return raw


def _is_remote(profile: str | None = None) -> bool:
    h = _host(profile=profile) if profile is not None else _host()
    return h not in ("127.0.0.1", "::1")


def _base(profile: str | None = None) -> str:
    h = _host(profile=profile) if profile is not None else _host()
    p = _port(profile=profile) if profile is not None else _port()
    return f"http://{h}:{p}"


def _rewrite_ws(url: str, profile: str | None = None) -> str:
    is_rem = _is_remote(profile=profile) if profile is not None else _is_remote()
    if not is_rem:
        return url
    host = _host(profile=profile) if profile is not None else _host()
    for local in ("127.0.0.1", "localhost"):
        url = url.replace(f"//{local}:", f"//{host}:")
    return url


def http_json(path: str, timeout: float = 5, profile: str | None = None) -> Any:
    base = _base(profile=profile) if profile is not None else _base()
    with urllib.request.urlopen(f"{base}{path}", timeout=timeout) as resp:
        return json.load(resp)


def browser_ws(profile: str | None = None) -> str:
    info = (
        http_json("/json/version", profile=profile)
        if profile is not None
        else http_json("/json/version")
    )
    ws_url = info["webSocketDebuggerUrl"]
    return _rewrite_ws(ws_url, profile=profile) if profile is not None else _rewrite_ws(ws_url)


def list_tabs(profile: str | None = None) -> list[dict]:
    items = (
        http_json("/json/list", profile=profile)
        if profile is not None
        else http_json("/json/list")
    )
    tabs = [t for t in items if t.get("type") == "page"]
    for tab in tabs:
        if tab.get("webSocketDebuggerUrl"):
            ws_url = tab["webSocketDebuggerUrl"]
            tab["webSocketDebuggerUrl"] = (
                _rewrite_ws(ws_url, profile=profile)
                if profile is not None
                else _rewrite_ws(ws_url)
            )
    return tabs


def alive(profile: str | None = None) -> bool:
    try:
        if profile is not None:
            http_json("/json/version", timeout=3, profile=profile)
        else:
            http_json("/json/version", timeout=3)
        return True
    except Exception:
        return False


def ensure_chrome(wait: float = 25, url: str = "https://x.com/home",
                  profile: str | None = None) -> bool:
    """Return True if the debug port answers, launching the browser if needed.

    Detached so that an agent process exiting does not kill the browser (and so
    a browser outliving the agent is fine).
    """
    is_alive = alive(profile=profile) if profile is not None else alive()
    if is_alive:
        return True
    is_rem = _is_remote(profile=profile) if profile is not None else _is_remote()
    if is_rem:
        base = _base(profile=profile) if profile is not None else _base()
        raise CDPError(
            f"remote browser at {base} is not reachable; "
            "start Edge with --remote-debugging-port and check BROWSER_HOST")
    cfg = settings.load(profile=profile) if profile is not None else settings.load()
    bcfg = cfg.get("browser") or {}
    chrome = settings.find_chrome(bcfg.get("chrome_path") or "")
    if not chrome:
        raise CDPError(
            "No Chrome/Chromium/Edge found. Install one, or set "
            "browser.chrome_path in config.json to the executable.")
    prof = (
        settings.profile_dir(cfg, profile=profile)
        if profile is not None
        else settings.profile_dir(cfg)
    )
    # Clean stale Chromium locks if browser is not alive
    for lock in prof.glob("Singleton*"):
        try:
            lock.unlink()
        except OSError:
            pass

    port = _port(profile=profile) if profile is not None else _port()
    flags = [
        str(chrome),
        f"--remote-debugging-port={port}",
        "--remote-allow-origins=*",
        f"--user-data-dir={prof}",
        "--new-window",
        "--window-size=1280,800",
        "--window-position=50,50",
        "--no-first-run",
        "--no-default-browser-check",
        "--disable-background-mode",
        "--disable-background-timer-throttling",
        "--disable-renderer-backgrounding",
        "--disable-backgrounding-occluded-windows",
        url,
    ]
    if bcfg.get("headless") or _env_var("HEADLESS", profile=profile) == "1":
        flags.append("--headless=new")

    is_container_or_linux = (
        sys.platform.startswith("linux")
        or _env_var("IS_DOCKER", profile=profile) == "1"
    )
    if is_container_or_linux:
        for flag in ("--no-sandbox", "--disable-dev-shm-usage", "--disable-gpu"):
            if flag not in flags:
                flags.append(flag)
    DETACHED = 0x00000008 | 0x00000200           # Windows: DETACHED_PROCESS | CREATE_NEW_PROCESS_GROUP
    kwargs: dict[str, Any] = {"stdout": subprocess.DEVNULL,
                              "stderr": subprocess.DEVNULL,
                              "stdin": subprocess.DEVNULL}
    if sys.platform.startswith("win"):
        kwargs["creationflags"] = DETACHED
        kwargs["close_fds"] = True
    else:
        kwargs["start_new_session"] = True
    subprocess.Popen(flags, **kwargs)
    deadline = time.time() + wait
    while time.time() < deadline:
        is_up = alive(profile=profile) if profile is not None else alive()
        if is_up:
            time.sleep(2.0)
            if profile is not None:
                cleanup_ephemeral_tabs(profile=profile)
            else:
                cleanup_ephemeral_tabs()
            return True
        time.sleep(0.5)
    raise CDPError(f"browser did not open port {port} within {wait}s")


def browser_file_path(path: str | Path, profile: str | None = None) -> str:
    """Return a path the browser process can open.

    When the browser is remote (Windows Edge reached from Docker), it cannot see
    the container's ``/app`` mount. Translate that prefix to the host project
    directory configured by ``BROWSER_HOST_PROJECT_ROOT``.
    """
    raw = Path(path)
    try:
        resolved = raw.resolve()
    except OSError:
        resolved = raw
    is_rem = _is_remote(profile=profile) if profile is not None else _is_remote()
    if not is_rem:
        return str(resolved)
    bcfg = _browser_config(profile=profile) if profile is not None else _browser_config()
    host_root = (_env_var("BROWSER_HOST_PROJECT_ROOT", profile=profile)
                 or bcfg.get("host_project_root") or "").strip()
    if not host_root:
        return str(resolved)
    prefix = "/app/"
    for candidate in (raw.as_posix(), resolved.as_posix()):
        if candidate.startswith(prefix):
            return host_root.rstrip("/\\") + "/" + candidate[len(prefix):]
    return str(resolved)


class Session:
    """One CDP websocket connection (page or browser scope)."""

    def __init__(self, ws_url: str):
        self.ws_url = ws_url
        self._id = 0

    async def __aenter__(self) -> "Session":
        import websockets
        self.ws = await websockets.connect(self.ws_url, max_size=256 * 1024 * 1024,
                                           ping_interval=None)
        return self

    async def __aexit__(self, *exc) -> None:
        try:
            await self.ws.close()
        except Exception:
            pass

    async def send(self, method: str, **params) -> dict:
        self._id += 1
        mid = self._id
        try:
            await self.ws.send(json.dumps({"id": mid, "method": method, "params": params}))
            while True:
                raw = await asyncio.wait_for(self.ws.recv(), timeout=60)
                msg = json.loads(raw)
                if msg.get("id") == mid:
                    if "error" in msg:
                        raise CDPError(f"{method}: {msg['error']}")
                    return msg.get("result", {})
        except _WebSocketException as exc:
            raise CDPError(f"{method}: {exc}") from exc

    async def eval(self, expression: str, await_promise: bool = False) -> Any:
        res = await self.send("Runtime.evaluate", expression=expression,
                              awaitPromise=await_promise, returnByValue=True)
        if "exceptionDetails" in res:
            raise CDPError(f"JS error: {res['exceptionDetails'].get('text')} "
                           f"{res['exceptionDetails'].get('exception', {}).get('description','')}")
        return res.get("result", {}).get("value")

    async def wait_ready(self, timeout: float = 30) -> None:
        deadline = time.time() + timeout
        while time.time() < deadline:
            try:
                if await self.eval("document.readyState") == "complete":
                    return
            except (CDPError, OSError, asyncio.TimeoutError, _WebSocketException):
                pass
            await asyncio.sleep(0.5)

    async def goto(self, url: str, settle: float = 4.0) -> None:
        await self.send("Page.navigate", url=url)
        await self.wait_ready()
        await asyncio.sleep(settle)


async def open_page(url: str = "about:blank", profile: str | None = None) -> str:
    """Find existing tab with matching domain or create a new one pointing at `url`."""
    if url and url != "about:blank":
        import urllib.parse
        parsed = urllib.parse.urlparse(url)
        domain = parsed.netloc.replace("www.", "").lower()
        if domain:
            tabs = list_tabs(profile=profile) if profile is not None else list_tabs()
            for tab in tabs:
                tab_url = tab.get("url", "").lower()
                tab_parsed = urllib.parse.urlparse(tab_url)
                tab_domain = tab_parsed.netloc.replace("www.", "").lower()
                is_threads = ("threads.com" in domain or "threads.net" in domain) and ("threads.com" in tab_domain or "threads.net" in tab_domain)
                if tab_domain == domain or tab_domain.endswith("." + domain) or is_threads:
                    ws = tab["webSocketDebuggerUrl"]
                    # If target url differs, navigate existing tab. For threads, navigate if on subpage or different host
                    clean_tab = tab_url.split("?")[0].rstrip("/").lower()
                    clean_target = url.split("?")[0].rstrip("/").lower()
                    needs_nav = False
                    if is_threads:
                        # threads.com and threads.net are equivalent root domains.
                        # Navigate whenever the requested path differs; reusing the
                        # home feed for a profile readback hides the user's posts.
                        target_norm = clean_target.replace("threads.net", "threads.com")
                        tab_norm = clean_tab.replace("threads.net", "threads.com")
                        needs_nav = target_norm != tab_norm
                    elif clean_target not in clean_tab:
                        needs_nav = True

                    try:
                        async with Session(ws) as p:
                            # Always activate: a background tab renders both
                            # composers in a degraded layout (X: empty dialog
                            # shells, Threads: 0x0 modal), even when the URL
                            # already matches and no navigation is needed.
                            await p.send("Page.bringToFront")
                            if needs_nav:
                                await p.send("Page.navigate", url=url)
                    except Exception:
                        pass
                    return ws

    ws_ep = browser_ws(profile=profile) if profile is not None else browser_ws()
    async with Session(ws_ep) as browser:
        target = await browser.send("Target.createTarget", url=url)
        tid = target["targetId"]
    for _ in range(40):
        tabs = list_tabs(profile=profile) if profile is not None else list_tabs()
        for tab in tabs:
            if tab["id"] == tid:
                return tab["webSocketDebuggerUrl"]
        await asyncio.sleep(0.3)
    raise CDPError("new tab never appeared in /json/list")


async def settle_page(page: "Session", settle: float, timeout: float = 40) -> None:
    """Wait for load as best we can; never let navigation kill the run."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            if await page.eval("document.readyState") == "complete":
                break
        except (CDPError, OSError, asyncio.TimeoutError, _WebSocketException):
            pass
        await asyncio.sleep(0.4)
    await asyncio.sleep(settle)


async def _eval_new_tab(url: str, expr: str, settle: float,
                        profile: str | None = None) -> Any:
    ws = await open_page(url, profile=profile) if profile is not None else await open_page(url)
    async with Session(ws) as page:
        await page.send("Page.enable")
        await page.send("Runtime.enable")
        await settle_page(page, settle)
        return await page.eval(expr)


def evaluate(url: str, expr: str, settle: float = 4.0,
             profile: str | None = None) -> Any:
    """Sync: open `url` in a new tab and evaluate `expr` there."""
    if profile is not None:
        ensure_chrome(profile=profile)
    else:
        ensure_chrome()
    return asyncio.run(_eval_new_tab(url, expr, settle, profile=profile))


async def _scrape_many(urls: list[str], expr: str, settle: float,
                       profile: str | None = None) -> list[Any]:
    """One tab, many URLs: open the first, then Page.navigate through the rest.

    Navigating an already-loaded tab is safe; the unsafe case was creating a
    target on about:blank. A failure on one URL yields None for that entry
    rather than aborting the whole batch.
    """
    ws = await open_page(urls[0], profile=profile) if profile is not None else await open_page(urls[0])
    out: list[Any] = []
    async with Session(ws) as page:
        await page.send("Page.enable")
        await page.send("Runtime.enable")
        await settle_page(page, settle)
        for i, u in enumerate(urls):
            if i:
                try:
                    await page.send("Page.navigate", url=u)
                except (CDPError, OSError, asyncio.TimeoutError) as err:
                    out.append(None)
                    print(f"  ! navigate failed for {u[:60]}: {err}", file=sys.stderr)
                    continue
                await settle_page(page, settle)
            try:
                out.append(await page.eval(expr))
            except (CDPError, OSError, asyncio.TimeoutError) as err:
                out.append(None)
                print(f"  ! eval failed on {u[:60]}: {err}", file=sys.stderr)
    return out


def scrape_many(urls: list[str], expr: str, settle: float = 6.0,
                close_after: str | None = None,
                profile: str | None = None) -> list[Any]:
    """Scrape a list of URLs reusing ONE tab, then close it.

    Without this you leak a tab per URL, and a single research run ends up
    competing with whatever else uses the same browser.
    """
    if not urls:
        return []
    if profile is not None:
        ensure_chrome(profile=profile)
    else:
        ensure_chrome()
    try:
        return asyncio.run(_scrape_many(urls, expr, settle, profile=profile))
    finally:
        if close_after:
            if profile is not None:
                close_tabs_matching(close_after, profile=profile)
            else:
                close_tabs_matching(close_after)


def close_tab(tab_id_or_ws: str, profile: str | None = None) -> bool:
    """Closes a tab by its targetId or webSocketDebuggerUrl."""
    if not isinstance(tab_id_or_ws, str) or not tab_id_or_ws:
        return False
    tab_id = tab_id_or_ws.rstrip("/").split("/")[-1]
    base = _base(profile=profile) if profile is not None else _base()
    try:
        with urllib.request.urlopen(f"{base}/json/close/{tab_id}", timeout=5):
            return True
    except Exception:
        return False


def close_tabs_matching(substr: str, profile: str | None = None) -> int:
    n = 0
    tabs = list_tabs(profile=profile) if profile is not None else list_tabs()
    for tab in tabs:
        if substr in (tab.get("url") or ""):
            tid = tab.get("id") or ""
            closed = close_tab(tid, profile=profile) if profile is not None else close_tab(tid)
            if closed:
                n += 1
    return n


def cleanup_ephemeral_tabs(profile: str | None = None) -> int:
    """Closes all orphan rendering and preview tabs without killing the browser."""
    try:
        tabs = list_tabs(profile=profile) if profile is not None else list_tabs()
        if len(tabs) <= 1:
            return 0
    except Exception:
        return 0
    count = 0
    for pattern in ("data:text/html", "preview.html"):
        count += (
            close_tabs_matching(pattern, profile=profile)
            if profile is not None
            else close_tabs_matching(pattern)
        )
    return count


def screenshot(url: str, out: str, settle: float = 5.0,
               full_page: bool = True, profile: str | None = None) -> dict:
    """Save a PNG. full_page=False captures the viewport only.

    Viewport-only is what you want for anything a vision model has to READ: a
    full-page grab of a long document gets downscaled into illegibility.
    """
    import base64

    async def _shot() -> dict:
        ws = await open_page(url, profile=profile) if profile is not None else await open_page(url)
        async with Session(ws) as page:
            await page.send("Page.enable")
            await page.send("Runtime.enable")
            await settle_page(page, settle)
            res = await page.send("Page.captureScreenshot", format="png",
                                  captureBeyondViewport=full_page)
            meta = await page.eval("JSON.stringify({url:location.href,title:document.title})")
        return {"png": base64.b64decode(res["data"]), "meta": json.loads(meta or "{}")}

    if profile is not None:
        ensure_chrome(profile=profile)
    else:
        ensure_chrome()
    got = asyncio.run(_shot())
    path = Path(out)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(got["png"])
    return {"screenshot": str(path.resolve()), **got["meta"]}


def plain(url: str, timeout: float = 25) -> str:
    """Plain HTTP GET with a browser UA (for sites that don't block us)."""
    req = urllib.request.Request(url, headers={
        "User-Agent": UA,
        "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,*/*;q=0.8",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def og_image(url: str, timeout: float = 20, profile: str | None = None) -> str | None:
    """Best-effort og:image / twitter:image for a URL (HTTP, browser fallback)."""
    import re

    def _scan(html: str) -> str | None:
        for pat in (r'<meta[^>]+property=["\']og:image["\'][^>]+content=["\']([^"\']+)',
                    r'<meta[^>]+content=["\']([^"\']+)["\'][^>]+property=["\']og:image["\']',
                    r'<meta[^>]+name=["\']twitter:image["\'][^>]+content=["\']([^"\']+)'):
            m = re.search(pat, html, re.I)
            if m:
                return m.group(1)
        return None

    try:
        found = _scan(plain(url, timeout))
        if found:
            return found
    except Exception:
        pass
    try:
        html = (
            evaluate(url, "document.head.innerHTML", settle=4, profile=profile)
            if profile is not None
            else evaluate(url, "document.head.innerHTML", settle=4)
        )
        return _scan(html or "")
    except Exception:
        return None


if __name__ == "__main__":
    import argparse

    ap = argparse.ArgumentParser(description="Minimal Chrome DevTools Protocol driver for OmniPost.")
    ap.add_argument("cmd", nargs="?", default="info", choices=["info", "launch"])
    ap.add_argument("--profile", default=None, help="Profile workspace name")
    args = ap.parse_args()

    if args.cmd == "info":
        cfg = settings.load(profile=args.profile)
        is_alive = alive(profile=args.profile)
        print(json.dumps({
            "alive": is_alive,
            "host": _host(profile=args.profile),
            "remote": _is_remote(profile=args.profile),
            "port": _port(profile=args.profile),
            "profile_dir": str(settings.profile_dir(cfg, profile=args.profile)),
            "chrome": str(settings.find_chrome(
                (cfg.get("browser") or {}).get("chrome_path") or "") or "NOT FOUND"),
            "tabs": [{"title": t.get("title"), "url": (t.get("url") or "")[:90]}
                     for t in (list_tabs(profile=args.profile) if is_alive else [])],
        }, indent=2))
    elif args.cmd == "launch":
        print(json.dumps({
            "started": ensure_chrome(profile=args.profile),
            "port": _port(profile=args.profile),
        }))
