#!/usr/bin/env python
"""Post to X through a logged-in browser session - no X API, no developer account.

Why the browser: X's API free tier needs a developer account and phone
verification, and its read quota is useless for research. Driving the real
composer costs nothing and works with the account you already have.

Every post is verified by READING THE PROFILE BACK. A click on the Post button
proves nothing.

CLI:
  python post.py check                  # session + handle + next Day number
  python post.py measure                # empirically find this account's char limit
  python post.py day                    # next "Daily AI updates | Day N"
  python post.py compose --text "..." --dry-run
  python post.py post --text-file draft.txt [--image pic.png] [--kind ai_update]
  python post.py verify                 # read the newest posts back
  python post.py shot --what profile    # screenshot for a visual check
  python post.py status
"""
from __future__ import annotations

import argparse
import asyncio
import base64
import json
import re
import sys
import time
from datetime import datetime, timezone
from pathlib import Path

try:
    from scripts import browser, ledger, settings, validator
    from scripts.browser import CDPError, Session
    from scripts.validator import (
        GuardRailError,
        CharacterLimitNotMeasuredError,
        EngagementBaitError,
        DuplicatePostError,
        HandleMismatchError,
        validate_draft_guardrails,
    )
except ImportError:
    import browser
    import ledger
    import settings
    import validator
    from browser import CDPError, Session
    from validator import (
        GuardRailError,
        CharacterLimitNotMeasuredError,
        EngagementBaitError,
        DuplicatePostError,
        HandleMismatchError,
        validate_draft_guardrails,
    )

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

_DEFAULT_ROOT = Path(__file__).resolve().parent.parent
ROOT = _DEFAULT_ROOT
_DEFAULT_STATE = _DEFAULT_ROOT / "state.json"
_DEFAULT_SHOTS = _DEFAULT_ROOT / "shots"
STATE = _DEFAULT_STATE
SHOTS = _DEFAULT_SHOTS


def _state_path() -> Path:
    if STATE != _DEFAULT_STATE:
        return STATE
    if ROOT != _DEFAULT_ROOT:
        return ROOT / "state.json"
    return settings.resolve_paths()["state"]


def _shots_dir() -> Path:
    if SHOTS != _DEFAULT_SHOTS:
        return SHOTS
    if ROOT != _DEFAULT_ROOT:
        return ROOT / "shots"
    return settings.resolve_paths()["shots"]


def _swipe_dir() -> Path:
    if ROOT != _DEFAULT_ROOT:
        return ROOT / "swipe"
    return settings.resolve_paths()["swipe"]

# x.com/compose/post mounts the modal over the feed, so two composers can exist
# in the DOM. Which one an unscoped query hits depends on mount order, so every
# composer write targets the dialog explicitly.
DIALOG = '[role="dialog"]'
EDITOR = '[data-testid="tweetTextarea_0"]'
POST_BTN = '[data-testid="tweetButton"]'
FILE_INPUT = 'input[type="file"][data-testid="fileInput"]'


# ------------------------------------------------------------------ ledger

def load_state() -> dict:
    return ledger.load_state(_state_path())


def _record_post(entry: dict, kind: str, match: dict | None, day: int | None) -> None:
    """Append under the ledger lock so a concurrent write is never erased."""
    if kind == "ai_update" and not match:
        entry["note"] = "NOT counted - verification failed, so the Day number was not consumed"
    with ledger.state_transaction(_state_path()) as fresh:
        fresh["posts"].append(entry)
        if kind == "ai_update" and match:
            fresh["ai_update_day"] = day
            fresh["last_ai_update"] = entry["at"]


def next_day(st: dict | None = None) -> int:
    """Next AI-updates day number.

    Increments ONLY when an ai_update post actually lands, so a missed day burns
    no number and the series never shows a phantom day.
    """
    st = st or load_state()
    return int(st.get("ai_update_day", 0)) + 1


def cfg() -> dict:
    return settings.load()


def handle() -> str:
    return (cfg().get("handle") or "").strip().lstrip("@")


def max_chars() -> int:
    """The ceiling for THIS account, from settings.limit() (never hardcoded)."""
    return settings.limit(cfg())["chars"]


async def measure_limit(ladder: tuple[int, ...] = (280, 1000, 5000, 25000, 30000),
                        max_refine: int = 6) -> dict:
    """Empirically find this account's character ceiling.

    Never assume a number: free accounts cap at 280 while Premium ones do not,
    and the ceiling decides what content is even possible. This types n
    characters into the composer and watches whether the Post button enables.
    **It never clicks Post, so it cannot publish anything.**

    Probes a ladder first (cheap, and spans free tier through Premium), then
    refines by binary search between the largest passing and smallest failing
    rung.
    """
    async def fits(n: int) -> bool:
        browser.ensure_chrome()
        page = await _open("https://x.com/compose/post")
        try:
            await browser.settle_page(page, 5)
            await wait_login(page)
            await _insert_text(page, "y" * (n - 1) + ".")
            await asyncio.sleep(2.0)
            st = json.loads(await page.eval(COMPOSE_STATE_JS))
            return not st.get("btn_disabled")
        finally:
            await page.__aexit__(None, None, None)

    lo, hi = 0, None
    probes: list[dict] = []
    for n in ladder:
        ok = await fits(n)
        probes.append({"chars": n, "accepted": ok})
        if ok:
            lo = n
        else:
            hi = n
            break

    if hi is None:                       # every rung passed
        return {"limit": f">={lo}", "limit_value": lo, "probes": probes,
                "premium": lo > 280,
                "note": "the account accepts at least the largest probe; the true ceiling "
                        "is higher. Raise the ladder to find it."}

    for _ in range(max_refine):          # narrow the gap
        if lo + 1 >= hi:
            break
        mid = (lo + hi) // 2
        if await fits(mid):
            lo = mid
        else:
            hi = mid

    return {"limit": lo, "limit_value": lo, "refuses": hi, "probes": probes,
            "premium": lo > 280,
            "note": f"the Post button accepts {lo} chars and refuses {hi}"}


# ------------------------------------------------------------------ session

LOGIN_JS = r"""
(() => {
  const url = location.href;
  const btn = document.querySelector('[data-testid="SideNav_AccountSwitcher_Button"]');
  const raw = btn ? (btn.innerText || '') : '';
  const m = raw.match(/@([A-Za-z0-9_]{1,20})/);
  const prof = document.querySelector('a[data-testid="AppTabBar_Profile_Link"]');
  const ph = prof ? (prof.getAttribute('href') || '').replace(/^\//, '') : null;
  let h = (m ? m[1] : ph) || null;
  if (!h) {
    const profLink = Array.from(document.querySelectorAll('nav a[href], header a[href], a[href]'))
      .map(a => a.getAttribute('href') || '')
      .find(href => href.match(/^\/[A-Za-z0-9_]{1,20}$/) && !['/home', '/explore', '/notifications', '/messages', '/i', '/settings', '/search', '/compose'].includes(href.toLowerCase()));
    if (profLink) {
      h = profLink.replace(/^\//, '');
    }
  }
  const login_form = !!document.querySelector('input[name="text"], input[autocomplete="username"]');
  return JSON.stringify({url, handle: h, logged_in: !!h, login_form,
                         raw: raw.replace(/\n/g, ' ').slice(0, 120)});
})()
"""


async def wait_login(page: Session, timeout: float = 25.0) -> dict:
    """Poll until the session proves itself by exposing an account handle.

    Do NOT trust the URL: x.com/home renders the login page inline for a beat
    before redirecting, so a URL-only test reports logged_in=True while the
    account switcher is still absent.
    """
    deadline = time.time() + timeout
    info: dict = {}
    while time.time() < deadline:
        try:
            info = json.loads(await page.eval(LOGIN_JS) or "{}")
        except (CDPError, OSError, asyncio.TimeoutError):
            info = {}
        if info.get("handle") or info.get("login_form"):
            return info
        await asyncio.sleep(1.0)
    return info


async def _open(url: str) -> Session:
    ws = await browser.open_page(url)
    sess = Session(ws)
    page = await sess.__aenter__()
    await page.send("Page.enable")
    await page.send("Runtime.enable")
    return page


async def session_info() -> dict:
    browser.ensure_chrome()
    page = await _open("https://x.com/home")
    try:
        await browser.settle_page(page, 4)
        return await wait_login(page)
    finally:
        await page.__aexit__(None, None, None)


def require_session(expect: str | None = None) -> dict:
    """Refuse to continue unless the signed-in account is the configured one."""
    info = asyncio.run(session_info())
    expect = (expect if expect is not None else handle()).lower()
    if not info.get("logged_in") or not info.get("handle"):
        raise SystemExit(json.dumps({
            "error": "not logged in",
            "fix": "sign in to x.com in the automation browser window, then re-run",
            **info}, indent=2))
    if expect and info["handle"].lower() != expect:
        raise HandleMismatchError(
            f"WRONG ACCOUNT: expected @{expect}, found @{info['handle']}. Refusing to post."
        )
    return info



# ------------------------------------------------------------------ composer

_FIND_COMPOSE_DIALOG_JS = r"""
const findComposeEditor = (root) => root
  ? (root.querySelector('[data-testid="tweetTextarea_0"]')
     || root.querySelector('[role="textbox"][contenteditable="true"]')
     || root.querySelector('textarea'))
  : null;
const findComposeDialog = () => {
  const dialogs = [...document.querySelectorAll('[role="dialog"]')];
  for (const d of dialogs) {
    if (findComposeEditor(d)) {
      return d;
    }
  }
  return null;
};
const findPostButton = (root) => root
  ? (root.querySelector('[data-testid="tweetButton"]')
     || root.querySelector('button[data-testid*="tweetButton"]')
     || root.querySelector('div[role="button"][data-testid*="tweetButton"]')
     || [...root.querySelectorAll('button, div[role="button"]')].find(
          b => (b.innerText || b.textContent || '').trim() === 'Post'
        )
     || null)
  : null;
"""

FOCUS_JS = f"""
(() => {{
{_FIND_COMPOSE_DIALOG_JS}
  const root = findComposeDialog();
  if (!root) return 'no-editor';
  const el = findComposeEditor(root);
  if (!el) return 'no-editor';
  el.focus();
  try {{
    const r = document.createRange();
    r.selectNodeContents(el);
    const s = getSelection(); s.removeAllRanges(); s.addRange(r);
  }} catch (e) {{}}
  return 'focused:' + (document.activeElement === el);
}})()
"""

COMPOSE_READY_JS = f"""
(() => {{
{_FIND_COMPOSE_DIALOG_JS}
  const dialogs = document.querySelectorAll('[role="dialog"]');
  if (!dialogs.length) return 'no-dialog';
  return findComposeDialog() ? 'ready' : 'no-editor';
}})()
"""

COMPOSE_STATE_JS = f"""
(() => {{
{_FIND_COMPOSE_DIALOG_JS}
  const root = findComposeDialog();
  const btn = findPostButton(root);
  const ed  = findComposeEditor(root);
  const toast = document.querySelector('[data-testid="toast"]');
  const txt = document.body ? document.body.innerText : '';
  const imgs = root
    ? [...root.querySelectorAll('[data-testid="attachments"] img, img[src^="blob:"]')]
    : [];
  const previews = (() => {{
    if (!root) return 0;
    const tagged = root.querySelectorAll('[data-testid="attachedImage"]').length;
    return tagged || imgs.length;
  }})();
  const decoded = imgs.filter(i => i.naturalWidth > 0).length;
  return JSON.stringify({{
    has_editor: !!ed,
    editor_text: ed ? (typeof ed.value === 'string' ? ed.value : (ed.innerText || '')) : '',
    btn_found: !!btn,
    btn_disabled: btn ? (btn.getAttribute('aria-disabled') === 'true' || !!btn.disabled) : null,
    media_count: previews,
    // shortcut: X keeps a permanent progressbar stub in the composer, so a
    // decoded preview is the only usable "upload finished" signal. Upgrade to
    // a Network.responseReceived check if a post ever ships without its media.
    uploading: imgs.length > 0 && decoded < imgs.length,
    toast: toast ? (toast.innerText || '').replace(/\\n/g,' ').slice(0,160) : null,
    modal_open: !!root || !!document.querySelector('[aria-labelledby="modal-header"]'),
    sent: /Your post was sent/i.test(txt),
    error: (((toast ? toast.innerText : '') + ' ' + (document.querySelector('[aria-labelledby="modal-header"]')?.innerText || '')).match(/(Something went wrong|Whoops|Try again|exceeded|too long)[^\\n]{{0,90}}/i)||[''])[0].trim(),
    url: location.href,
  }});
}})()
"""


async def _insert_text(page: Session, text: str) -> str:
    """Insert into the contenteditable composer so React registers it.

    Setting innerText directly does NOT update X's React state and leaves the
    Post button disabled forever - so focus the editor, then use
    Input.insertText, which fires real input events.
    """
    state = await page.eval(FOCUS_JS)
    if state != "focused:true":
        await asyncio.sleep(0.4)
        await page.eval(FOCUS_JS)
    pos_js = f"""
    (() => {{
{_FIND_COMPOSE_DIALOG_JS}
      const root = findComposeDialog();
      const el = findComposeEditor(root);
      if (!el || el.tagName !== 'TEXTAREA') return null;
      const r = el.getBoundingClientRect();
      if (!r || (!r.width && !r.height)) return null;
      return {{x: Math.round(r.left + Math.min(20, r.width / 2)), y: Math.round(r.top + Math.min(15, r.height / 2))}};
    }})()
    """
    pos = await page.eval(pos_js)
    if pos and isinstance(pos, dict) and "x" in pos and "y" in pos:
        await page.send("Input.dispatchMouseEvent", type="mousePressed", x=pos["x"], y=pos["y"], button="left", clickCount=1)
        await page.send("Input.dispatchMouseEvent", type="mouseReleased", x=pos["x"], y=pos["y"], button="left", clickCount=1)
        await asyncio.sleep(0.2)
    await page.send("Input.insertText", text=text)
    await asyncio.sleep(0.8)
    # Read back through the same scoped lookup the focus used; reading a
    # different composer is what let a wrong-target insert self-confirm.
    return json.loads(await page.eval(COMPOSE_STATE_JS)).get("editor_text", "")


ATTACH_POLLS = 60
ATTACH_POLL_INTERVAL = 1.0


async def _attach_images(page: Session, paths: list[Path]) -> str:
    """Attach local images and confirm the composer actually shows them.

    Returns ``attached:<n>`` only when the preview count matches the files sent
    and no upload is still in flight. The Post button is not evidence: typing
    text already enables it, which is how image-less posts were reported as
    attached.
    """
    files = [browser.browser_file_path(path) for path in paths]
    if not files:
        return "no-files"
    doc = await page.send("DOM.getDocument", depth=-1)
    node = await page.send(
        "DOM.querySelector", nodeId=doc["root"]["nodeId"], selector=f"{DIALOG} {FILE_INPUT}"
    )
    if not node.get("nodeId"):
        node = await page.send(
            "DOM.querySelector", nodeId=doc["root"]["nodeId"], selector=f'{DIALOG} input[type="file"]'
        )
    if not node.get("nodeId"):
        return "no-file-input"
    await page.send("DOM.setFileInputFiles", files=files, nodeId=node["nodeId"])
    seen = 0
    for _ in range(ATTACH_POLLS):
        await asyncio.sleep(ATTACH_POLL_INTERVAL)
        st = json.loads(await page.eval(COMPOSE_STATE_JS))
        seen = int(st.get("media_count") or 0)
        if seen >= len(files) and not st.get("uploading"):
            return f"attached:{seen}"
    if seen >= len(files):
        return "fail:uploading"
    return f"fail:partial:{seen}/{len(files)}"


async def _attach_image(page: Session, path: Path) -> str:
    """Backward-compatible single-image wrapper."""
    return await _attach_images(page, [path])


async def _click_post(page: Session) -> str:
    for _ in range(25):
        await asyncio.sleep(0.5)
        st = json.loads(await page.eval(COMPOSE_STATE_JS))
        if st.get("btn_disabled") is False:
            pos_js = f"""
            (() => {{
{_FIND_COMPOSE_DIALOG_JS}
                const root = findComposeDialog();
                if (!root) return null;
                const btn = findPostButton(root);
                if (!btn) return null;
                const r = btn.getBoundingClientRect();
                return {{x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)}};
            }})()
            """
            pos = await page.eval(pos_js)
            if not (pos and isinstance(pos, dict)):
                return "no-dialog"
            await page.send("Input.dispatchMouseEvent", type="mouseMoved", x=pos["x"], y=pos["y"])
            await page.send("Input.dispatchMouseEvent", type="mousePressed", x=pos["x"], y=pos["y"], button="left", clickCount=1)
            await asyncio.sleep(0.1)
            await page.send("Input.dispatchMouseEvent", type="mouseReleased", x=pos["x"], y=pos["y"], button="left", clickCount=1)
            await page.eval(f"(() => {{ {_FIND_COMPOSE_DIALOG_JS} const root = findComposeDialog(); if (!root) return; const b = findPostButton(root); if (b) b.click(); }})()")
            return "clicked"

    return "button never enabled"



# ------------------------------------------------------------------ read-back

PROFILE_JS = r"""
(() => {
  const articles = [...document.querySelectorAll('article[data-testid="tweet"]')];
  const nodes = articles.length ? articles : [...document.querySelectorAll('article')];
  const out = nodes.slice(0, %d).map(a => {
      const t = a.querySelector('[data-testid="tweetText"]')
        || a.querySelector('div[class*="whitespace-pre-wrap"]')
        || a.querySelector('[lang]');
      const link = a.querySelector('a[href*="/status/"]:not([href*="/analytics"]):not([href*="/photo/"])')
        || a.querySelector('a[href*="/status/"]');
      const time = a.querySelector('time');
      return {text: t ? t.innerText : (a.innerText || ''),
              url: link ? 'https://x.com' + link.getAttribute('href') : '',
              at: time ? time.getAttribute('datetime') : ''};
    });
  return JSON.stringify(out);
})()
"""


async def _read_profile(h: str | None = None, limit: int = 4,
                        wait: float = 30.0, target: str | None = None,
                        interval: float = 2.0) -> list[dict]:
    """Read the newest posts back off the profile - the only honest proof.

    Polls until the timeline renders *the post we care about*: right after a
    send, X serves a cached render, and an immediate read reports a months-old
    post as "newest". The cached DOM never refreshes itself, so every third
    failed attempt forces a reload.
    """
    h = h or handle()
    page = await _open(f"https://x.com/{h}")
    try:
        await browser.settle_page(page, 6)
        deadline = time.time() + wait
        rows: list[dict] = []
        attempts = 0
        while time.time() < deadline:
            rows = json.loads(await page.eval(PROFILE_JS % limit) or "[]")
            if rows and (not target or any(target in _norm(r.get("text")) for r in rows)):
                return rows
            attempts += 1
            if attempts % 3 == 0:
                await page.send("Page.reload", ignoreCache=True)
                await browser.settle_page(page, 4)
            await asyncio.sleep(interval)
        return rows
    finally:
        await page.__aexit__(None, None, None)


def _norm(s: str) -> str:
    return re.sub(r"\s+", " ", (s or "")).strip().lower()


# ------------------------------------------------------------------ capture

SCROLL_TO_ARTICLE_JS = r"""
(() => {
  const el = document.querySelector('article[data-testid="tweet"]') || document.querySelector('article');
  if (!el) return 'no-article';
  el.scrollIntoView({block: 'start'});
  // scrollIntoView aligns the post with the viewport top, which hides its FIRST
  // LINE - the hook, the line most worth verifying - under the sticky header.
  window.scrollBy(0, -110);
  const hasText = el.querySelector('[data-testid="tweetText"]')
    || el.querySelector('div[class*="whitespace-pre-wrap"]')
    || el.querySelector('[lang]');
  return 'scrolled:' + (hasText ? 'with-text' : 'no-text');
})()
"""


async def capture(what: str = "profile", h: str | None = None) -> dict:
    """Save a VIEWPORT screenshot at a stable path for a vision check.

    Viewport, never captureBeyondViewport: a tall image is downscaled into
    illegibility and a vision model then misreads it (it has been observed
    claiming a composer was empty - quoting its placeholder - while
    simultaneously reporting the Post button as enabled).
    """
    h = h or handle()
    url = f"https://x.com/{h}" if what == "profile" else "https://x.com/compose/post"
    shots_dir = _shots_dir()
    shots_dir.mkdir(parents=True, exist_ok=True)
    path = shots_dir / f"{what}.png"
    page = await _open(url)
    try:
        await browser.settle_page(page, 4.0 if what == "profile" else 3.0)
        await page.send("Emulation.setDeviceMetricsOverride", width=1280, height=1000,
                        deviceScaleFactor=1, mobile=False)
        note = None
        if what == "profile":
            note = await page.eval(SCROLL_TO_ARTICLE_JS)
            await asyncio.sleep(1.0)
        res = await page.send("Page.captureScreenshot", format="png")
        path.write_bytes(base64.b64decode(res["data"]))
        title = await page.eval("document.title")
    finally:
        await page.__aexit__(None, None, None)
    return {"screenshot": str(path.resolve()), "what": what, "url": url,
            "title": title, "framing": note}


# ------------------------------------------------------------------ posting

async def _cdp_click_compose_trigger(page: Session) -> bool:
    """Dispatch a real CDP mouse click on the side-nav compose trigger."""
    pos_js = """
    (() => {
      const el = document.querySelector('[data-testid="SideNav_NewTweet_Button"]')
        || document.querySelector('a[href="/compose/post"]');
      if (!el) return null;
      const r = el.getBoundingClientRect();
      if (!r || (!r.width && !r.height)) return null;
      return {x: Math.round(r.left + r.width / 2), y: Math.round(r.top + r.height / 2)};
    })()
    """
    pos = await page.eval(pos_js)
    if not (pos and isinstance(pos, dict) and "x" in pos and "y" in pos):
        return False
    x, y = pos["x"], pos["y"]
    await page.send("Input.dispatchMouseEvent", type="mouseMoved", x=x, y=y)
    await page.send("Input.dispatchMouseEvent", type="mousePressed", x=x, y=y, button="left", clickCount=1)
    await asyncio.sleep(0.1)
    await page.send("Input.dispatchMouseEvent", type="mouseReleased", x=x, y=y, button="left", clickCount=1)
    return True


async def do_post(text: str, image: Path | None = None, kind: str = "value",
                  dry_run: bool = False, settle: float = 4.0,
                  images: list[Path] | None = None) -> dict:
    c = cfg()
    st = load_state()
    media_paths = [Path(path) for path in (images or [])]
    if image is not None and Path(image) not in media_paths:
        media_paths.insert(0, Path(image))
    day = next_day(st) if kind == "ai_update" else None
    header = None
    if kind == "ai_update" and c.get("ai_update_enabled", True):
        header = (c.get("ai_update_header") or "Daily AI updates | Day {day}").replace("{day}", str(day))
    body = f"{header}\n\n{text}" if header else text

    # Guard Rails Enforcement
    validate_draft_guardrails(
        draft={"text": body},
        cfg=c,
        state=st,
        platform="x",
        raise_on_error=True,
        swipe_dir=_swipe_dir(),
        check_warmup=not dry_run,
    )

    browser.ensure_chrome()
    page = await _open("https://x.com/compose/post")
    try:
        try:
            await page.send("Page.bringToFront")
        except Exception:
            pass
        await page.send("Page.navigate", url="https://x.com/compose/post")
        await browser.settle_page(page, settle)
        info = await wait_login(page)
        if not info.get("logged_in"):
            raise SystemExit(json.dumps({"error": "session expired mid-flow", **info}, indent=2))
        if handle() and info.get("handle", "").lower() != handle().lower():
            raise HandleMismatchError(
                f"WRONG ACCOUNT: expected @{handle()}, found @{info.get('handle')}. Refusing to post."
            )

        # The modal mounts a beat after the feed. Without this gate the insert
        # lands in the feed's inline composer, which then reads back as an empty
        # modal and fails the preview count.
        ready = "no-dialog"
        for _ in range(30):
            ready = await page.eval(COMPOSE_READY_JS)
            if ready == "ready":
                break
            await asyncio.sleep(0.5)
        if ready != "ready":
            # Cold background loads can leave /compose/post in an unhydrated
            # dialog skeleton; navigate to /home, bring tab to front, and click
            # the side-nav compose trigger cleanly.
            try:
                await page.send("Page.bringToFront")
            except Exception:
                pass
            await page.send("Page.navigate", url="https://x.com/home")
            await browser.settle_page(page, settle)
            for _ in range(15):
                clicked = await page.eval(
                    "(() => { const b = document.querySelector('[data-testid=\"SideNav_NewTweet_Button\"]') || document.querySelector('a[href=\"/compose/post\"]'); if (b) { b.click(); return true; } return false; })()"
                )
                if clicked:
                    break
                await asyncio.sleep(0.5)
            for _ in range(24):
                ready = await page.eval(COMPOSE_READY_JS)
                if ready == "ready":
                    break
                if ready == "no-dialog":
                    await page.eval(
                        "(document.querySelector('[data-testid=\"SideNav_NewTweet_Button\"]') || document.querySelector('a[href=\"/compose/post\"]'))?.click()"
                    )
                await asyncio.sleep(0.5)
            if ready != "ready":
                if await _cdp_click_compose_trigger(page):
                    for _ in range(15):
                        ready = await page.eval(COMPOSE_READY_JS)
                        if ready == "ready":
                            break
                        await asyncio.sleep(0.5)
        if ready != "ready":
            try:
                shots_dir = _shots_dir()
                shots_dir.mkdir(parents=True, exist_ok=True)
                sdata = await page.send("Page.captureScreenshot", format="png")
                (shots_dir / "x_no_editor.png").write_bytes(base64.b64decode(sdata["data"]))
            except Exception:
                pass
            return {"error": f"X compose dialog not ready: {ready}",
                    "url": await page.eval("location.href")}

        got = await _insert_text(page, body)
        # X accepts an image-only post, so a text insert that missed the dialog
        # would still publish once the media attaches. Check every kind, not
        # just ai_update, and read back through the dialog-scoped state.
        probe = body.strip()[:20]
        if probe and probe not in got:
            raise SystemExit(json.dumps({"error": "text did not land in the composer",
                                         "editor": got[:200]}, indent=2))

        img_status = None
        if media_paths:
            img_status = await _attach_images(page, media_paths)
            if len(media_paths) > 1:
                print(
                    f"  [X] Attached {len(media_paths)} cards: {img_status}",
                    file=sys.stderr,
                    flush=True,
                )

        shots_dir = _shots_dir()
        shots_dir.mkdir(parents=True, exist_ok=True)
        shot = shots_dir / "compose.png"
        shotdata = await page.send("Page.captureScreenshot", format="png")
        shot.write_bytes(base64.b64decode(shotdata["data"]))

        # Fail closed: never submit a post whose images did not land.
        if media_paths and not img_status.startswith("attached:"):
            return {"error": f"image attach failed: {img_status}",
                    "image": img_status, "screenshot": str(shot)}

        if dry_run:
            return {"dry_run": True, "chars": len(body), "editor_text": got[:200],
                    "screenshot": str(shot), "image": img_status, "next_day": day,
                    "note": "nothing was published"}

        click = await _click_post(page)
        if click != "clicked":
            return {"error": f"Post button click failed: {click}", "click": click, "screenshot": str(shot)}
        sent = False
        for _ in range(30):
            await asyncio.sleep(1.0)
            cs = json.loads(await page.eval(COMPOSE_STATE_JS))
            if cs.get("sent") or (not cs.get("modal_open") and not cs.get("has_editor")):
                sent = True
                break
            if cs.get("error"):
                return {"error": cs["error"], "click": click, "screenshot": str(shot)}
    finally:
        await page.__aexit__(None, None, None)

    # Honest verification: read the profile back, polling until this post shows up.
    head = _norm(body)[:60]
    match = None
    feed: list[dict] = []
    try:
        feed = await _read_profile(wait=90.0, target=head[:40])
    except (CDPError, OSError, asyncio.TimeoutError) as err:
        print(f"  ! read-back failed: {err}", file=sys.stderr)
    match = next((p for p in feed if head and head[:40] in _norm(p.get("text"))), None)


    entry = {
        "at": datetime.now(timezone.utc).isoformat(),
        "kind": kind, "day": day,
        "slot": datetime.now().strftime("%H:%M"),
        "text": body, "image": img_status,
        "tweet_url": (match or {}).get("url"),
        "verified": bool(match),
        "toast_sent": sent,
        "screenshot": str(shot),
    }
    _record_post(entry, kind, match, day)

    shot_profile = None
    try:
        shot_profile = (await capture("profile"))["screenshot"]
    except (CDPError, OSError, asyncio.TimeoutError) as err:
        print(f"  ! profile screenshot failed: {err}", file=sys.stderr)

    return {"posted": bool(match), "verified": bool(match), "day": day,
            "tweet_url": entry["tweet_url"], "toast_sent": sent,
            "screenshot": str(shot), "profile_screenshot": shot_profile,
            "profile_head": feed[:1]}


# ------------------------------------------------------------------ cli

def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="status",
                    choices=["check", "day", "post", "compose", "verify", "status",
                             "shot", "measure", "limits"])
    ap.add_argument("--save", action="store_true",
                    help="measure: write the measured ceiling into config.json")
    ap.add_argument("--text", default=None)
    ap.add_argument("--text-file", default=None)
    ap.add_argument("--image", default=None)
    ap.add_argument("--kind", default="value", choices=["value", "ai_update"])
    ap.add_argument("--what", default="profile", choices=["profile", "compose"])
    ap.add_argument("--dry-run", action="store_true")
    a = ap.parse_args()

    if a.cmd == "status":
        st = load_state()
        print(json.dumps({"handle": handle() or "(not set - run onboarding)",
                          "max_chars": max_chars(),
                          "ai_update_day": st.get("ai_update_day", 0),
                          "next_day": next_day(st),
                          "posts": len(st.get("posts", [])),
                          "last": st.get("posts", [])[-1:]}, indent=2)[:2500])
        return
    if a.cmd == "day":
        st = load_state()
        print(json.dumps({"last_day": st.get("ai_update_day", 0),
                          "next_day": next_day(st)}, indent=2))
        return
    if a.cmd == "check":
        info = require_session()
        print(json.dumps({**info, "max_chars": max_chars(), "ok": True}, indent=2))
        return
    if a.cmd == "verify":
        print(json.dumps(asyncio.run(_read_profile()), indent=2, ensure_ascii=False)[:2000])
        return
    if a.cmd == "shot":
        print(json.dumps(asyncio.run(capture(a.what)), indent=2))
        return
    if a.cmd == "limits":
        print(json.dumps(settings.limit(cfg()), indent=2))
        return
    if a.cmd == "measure":
        out = asyncio.run(measure_limit())
        if a.save:
            out["saved"] = settings.save_limit(out.get("limit_value") or 280,
                                               out.get("premium"))
        else:
            out["hint"] = ("nothing was saved - re-run with --save to write this ceiling "
                           "into config.json so due.py enforces the right number")
        print(json.dumps(out, indent=2))
        return

    text = a.text
    if a.text_file:
        text = Path(a.text_file).read_text(encoding="utf-8")
    if not text:
        raise SystemExit("need --text or --text-file")
    require_session()
    out = asyncio.run(do_post(text, image=Path(a.image) if a.image else None,
                              kind=a.kind, dry_run=a.dry_run))
    print(json.dumps(out, indent=2, ensure_ascii=False)[:2500])


if __name__ == "__main__":
    main()
