#!/usr/bin/env python
"""Tests for 4-pillar research classification, GitHub Trending, personal wins, and CDP capture."""
from __future__ import annotations

import base64
import json
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts import github_capture, research


SAMPLE_TRENDING_HTML = """
<div class="Box">
  <article class="Box-row">
    <h2 class="h3 lh-condensed">
      <a href="/acme/fast-agent">
        acme /
        fast-agent
      </a>
    </h2>
    <p class="col-9 color-fg-muted my-1 pr-4">
      Lightweight multi-agent runtime for &amp; local LLMs.
    </p>
    <div class="f6 color-fg-muted mt-2">
      <span class="d-inline-block ml-0 mr-3">
        <span itemprop="programmingLanguage">Python</span>
      </span>
      <a href="/acme/fast-agent/stargazers" class="Link--muted d-inline-block mr-3">
        1,234
      </a>
      <span class="d-inline-block float-sm-right">
        456 stars today
      </span>
    </div>
  </article>
  <article class="Box-row">
    <h2 class="h3 lh-condensed">
      <a href="/beta/rust-kv">beta / rust-kv</a>
    </h2>
    <div class="f6 color-fg-muted mt-2">
      <span itemprop="programmingLanguage">Rust</span>
      <a href="/beta/rust-kv/stargazers">890</a>
      <span class="d-inline-block float-sm-right">120 stars today</span>
    </div>
  </article>
</div>
"""


def test_classify_pillar_github_url_and_repo_extraction():
    item = {
        "source": "hn",
        "title": "Cool open source tool",
        "url": "https://github.com/astral-sh/uv/issues/123",
    }
    tagged = research.tag_pillar(item)
    assert tagged["pillar"] == "github_repo"
    assert tagged["repo_url"] == "https://github.com/astral-sh/uv"

    # Non-repo GitHub URLs should not be tagged as a repo_url
    assert research.extract_github_repo_url("https://github.com/trending?since=daily") is None
    assert research.extract_github_repo_url("https://github.com/topics/llm") is None


def test_classify_pillar_subreddits_and_keywords():
    wf_sub = research.tag_pillar({
        "source": "reddit:r/n8n",
        "title": "How I automated my inbox",
        "url": "https://reddit.com/r/n8n/1",
        "extra": {"sub": "n8n"},
    })
    assert wf_sub["pillar"] == "workflow_diagram"

    wf_kw = research.tag_pillar({
        "source": "hn",
        "title": "Our multi-agent pipeline architecture",
        "url": "https://example.com/arch",
    })
    assert wf_kw["pillar"] == "workflow_diagram"

    roi_sub = research.tag_pillar({
        "source": "reddit:r/SideProject",
        "title": "Launched my SaaS yesterday",
        "url": "https://reddit.com/r/SideProject/1",
        "extra": {"sub": "SideProject"},
    })
    assert roi_sub["pillar"] == "roi_case_study"

    roi_kw = research.tag_pillar({
        "source": "rss:simonwillison",
        "title": "How we cut inference cost by 70%",
        "url": "https://example.com/cost",
    })
    assert roi_kw["pillar"] == "roi_case_study"

    fix_sub = research.tag_pillar({
        "source": "reddit:r/ExperiencedDevs",
        "title": "What we learned this quarter",
        "url": "https://reddit.com/r/ExperiencedDevs/1",
        "extra": {"sub": "ExperiencedDevs"},
    })
    assert fix_sub["pillar"] == "prod_fix"

    fix_kw = research.tag_pillar({
        "source": "hn",
        "title": "Postmortem: database connection leak in production",
        "url": "https://example.com/postmortem",
    })
    assert fix_kw["pillar"] == "prod_fix"


def test_parse_github_trending_html_and_api_enrichment():
    parsed = research.parse_github_trending_html(SAMPLE_TRENDING_HTML)
    assert len(parsed) == 2
    assert parsed[0]["full_name"] == "acme/fast-agent"
    assert parsed[0]["language"] == "Python"
    assert parsed[0]["stars"] == 1234
    assert parsed[0]["stars_today"] == 456
    assert "& local LLMs" in parsed[0]["description"]

    def fake_meta(full_name: str, timeout: float = 5.0):
        if full_name == "acme/fast-agent":
            return {"stargazers_count": 1500, "language": "Python", "description": "API desc"}
        return None  # Graceful fallback for second repo

    with patch("scripts.research.get", return_value=SAMPLE_TRENDING_HTML), \
         patch("scripts.research._fetch_github_repo_meta", side_effect=fake_meta):
        items = research.github_trending(enrich=True)

    assert len(items) == 2
    assert items[0]["pillar"] == "github_repo"
    assert items[0]["repo_url"] == "https://github.com/acme/fast-agent"
    assert items[0]["stars"] == 1500
    assert items[0]["language"] == "Python"

    assert items[1]["pillar"] == "github_repo"
    assert items[1]["repo_url"] == "https://github.com/beta/rust-kv"
    assert items[1]["stars"] == 890
    assert items[1]["language"] == "Rust"


def test_load_personal_wins(tmp_path: Path):
    missing = tmp_path / "nope.txt"
    assert research.load_personal_wins(missing) == []

    wins_file = tmp_path / "wins.txt"
    wins_file.write_text(
        "# comment line\n\n  \nFixed Redis pool leak under peak load\n"
        "# another comment\nCut LLM spend by 60% with prompt caching\n",
        encoding="utf-8",
    )
    wins = research.load_personal_wins(wins_file)
    assert len(wins) == 2
    assert all(w["pillar"] == "prod_fix" for w in wins)
    assert all(w["source"] == "personal_wins" for w in wins)
    assert wins[0]["title"] == "Fixed Redis pool leak under peak load"

    # Comment-only file should return [] cleanly
    comments_only = tmp_path / "comments_only.txt"
    comments_only.write_text("# comment 1\n# comment 2\n\n", encoding="utf-8")
    assert research.load_personal_wins(comments_only) == []


def test_collect_tags_pillars_and_handles_github_failure():
    with patch("scripts.research.hn", return_value=[
             {"source": "hn", "title": "System architecture diagram", "url": "https://example.com/a", "score": 200, "comments": 10}
         ]), \
         patch("scripts.research.rss", return_value=([], {})), \
         patch("scripts.research.reddit", return_value=[]), \
         patch("scripts.research.x_search", return_value=[]), \
         patch("scripts.research.github_trending", side_effect=RuntimeError("network down")), \
         patch("scripts.research.load_personal_wins", return_value=[
             {"source": "personal_wins", "title": "Fixed prod bug", "url": "", "score": 100, "comments": 0, "pillar": "prod_fix"}
         ]):
        res = research.collect()

    assert res["status"]["github_trending"].startswith("FAIL RuntimeError")
    assert res["counts"]["total"] == 2
    assert res["counts"]["personal_wins"] == 1
    assert all(it["pillar"] in research.PILLARS for it in res["items"])


def _make_test_png(*, blank: bool = False) -> bytes:
    import io
    from PIL import Image, ImageDraw

    img = Image.new("RGB", (1280, 720), color=(13, 17, 23))
    draw = ImageDraw.Draw(img)
    # Top navbar always present
    draw.rectangle((0, 0, 1280, 64), fill=(22, 27, 34))
    if not blank:
        # High-contrast repo body content in lower 80%
        draw.rectangle((80, 180, 1200, 660), fill=(240, 246, 252))
        draw.rectangle((120, 220, 600, 320), fill=(9, 105, 218))
    buf = io.BytesIO()
    img.save(buf, format="PNG")
    return buf.getvalue()


def test_capture_repo_screenshot_success_and_fail_safe(tmp_path: Path):
    fake_png = _make_test_png(blank=False)
    b64_png = base64.b64encode(fake_png).decode("ascii")

    sent_calls: list[tuple[str, dict]] = []

    class FakeSession:
        def __init__(self, ws_url: str):
            self.ws_url = ws_url

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return None

        async def eval(self, js: str):
            return True

        async def send(self, method: str, **params):
            sent_calls.append((method, params))
            if method == "Target.createTarget":
                return {"targetId": "tab-1"}
            if method == "Page.captureScreenshot":
                return {"data": b64_png}
            return {}

    def fake_cdp_json(path: str, port: int, timeout: float = 5.0):
        if path == "/json/version":
            return {"webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/browser/1"}
        if path == "/json/list":
            return [{"id": "tab-1", "webSocketDebuggerUrl": "ws://127.0.0.1:9444/devtools/page/tab-1"}]
        return []

    out_file = tmp_path / "shots" / "custom.png"
    with patch("scripts.github_capture._cdp_http_json", side_effect=fake_cdp_json), \
         patch("scripts.github_capture._close_tab_on_port") as mock_close, \
         patch("scripts.browser.Session", FakeSession), \
         patch("scripts.browser.settle_page", new=AsyncMock()):
        result = github_capture.capture_repo_screenshot(
            "https://github.com/acme/fast-agent",
            out_path=out_file,
            port=9444,
        )

    assert result == out_file
    assert out_file.read_bytes() == fake_png
    mock_close.assert_called_once_with("tab-1", 9444)
    assert ("Emulation.setDeviceMetricsOverride", {
        "width": 1280, "height": 720, "deviceScaleFactor": 1, "mobile": False
    }) in sent_calls
    assert any(m == "Page.captureScreenshot" for m, _ in sent_calls)

    # Fail-safe checks: never raise, return None when both CDP and OpenGraph fail
    assert github_capture.capture_repo_screenshot("", out_path=out_file) is None
    assert github_capture.capture_repo_screenshot("not-a-url", out_path=out_file) is None
    with patch("scripts.github_capture._capture_async", side_effect=RuntimeError("boom")), \
         patch("scripts.github_capture._fetch_github_opengraph", return_value=None):
        assert github_capture.capture_repo_screenshot("https://github.com/acme/fast-agent", out_path=out_file) is None


def test_capture_repo_screenshot_rejects_blank_and_falls_back_to_opengraph(tmp_path: Path):
    blank_png = _make_test_png(blank=True)
    og_png = _make_test_png(blank=False)

    assert github_capture.is_valid_repo_screenshot(blank_png) is False
    assert github_capture.is_valid_repo_screenshot(og_png) is True

    out_file = tmp_path / "shots" / "fallback.png"
    with patch("scripts.github_capture._capture_async", return_value=blank_png), \
         patch("scripts.github_capture._fetch_github_opengraph", return_value=og_png) as mock_og:
        result = github_capture.capture_repo_screenshot(
            "https://github.com/acme/fast-agent",
            out_path=out_file,
            port=9444,
        )

    mock_og.assert_called_once_with("https://github.com/acme/fast-agent")
    assert result == out_file
    assert out_file.read_bytes() == og_png


def test_github_repo_one_sentence_heuristic_fallback():
    from scripts import generate

    # 1-sentence description (>= 40 chars, 4 words) that yields only 1 raw sentence
    # and previously raised TopicRejected("insufficient_takeaways").
    item = {
        "source": "github_trending",
        "pillar": "github_repo",
        "title": "acme/fast-agent",
        "summary": "Distributed configuration synchronization framework.",
        "repo_url": "https://github.com/acme/fast-agent",
        "url": "https://github.com/acme/fast-agent",
        "language": "Python",
        "score": 456,
    }
    topic = generate.generate_heuristic_topic("tech_insight", [item])
    assert len(topic["points"]) == 3
    assert any("acme/fast-agent" in p for p in topic["points"])
    assert len(topic["carousel"]["slides"]) == 4
    assert topic["x"]

    # Also works when repo_url is present without explicit pillar="github_repo"
    item_no_pillar = {
        "source": "hn",
        "title": "beta/rust-kv",
        "summary": "Distributed configuration synchronization framework.",
        "repo_url": "https://github.com/beta/rust-kv",
        "score": 120,
    }
    topic2 = generate.generate_heuristic_topic("tech_insight", [item_no_pillar])
    assert len(topic2["points"]) == 3
    assert any("beta/rust-kv" in p for p in topic2["points"])
