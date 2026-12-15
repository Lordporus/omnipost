"""Unit tests for scripts.profile_audit (CDP analytics sync & Viral Radar)."""
from __future__ import annotations

from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts import profile_audit
from scripts.profile_audit import (
    AUTO_END,
    AUTO_START,
    _scrape_bluesky_profile,
    _scrape_linkedin_analytics,
    _scrape_threads_profile,
    _scrape_threads_radar,
    _scrape_x_profile,
    _scrape_x_radar,
    _wait_for_selector,
    parse_metric_score,
    run_analytics,
    run_radar,
    sync_voice_samples,
)


def test_parse_metric_score_weights_and_compact_units():
    assert parse_metric_score("") == 0.0
    assert parse_metric_score("1 reply, 2 likes, 100 views") == 1 * 5.0 + 2 * 3.0 + 100 * 0.05
    assert parse_metric_score("604 impressions • 4 engagements") == round(604 * 0.05, 2)
    assert parse_metric_score("1.5K likes, 2M views") == 1500 * 3.0 + 2_000_000 * 0.05


def test_sync_voice_samples_preserves_manual_header_and_ranks(tmp_path: Path):
    sample_file = tmp_path / "voice-samples.md"
    sample_file.write_text(
        f"# Header Note\nKeep me.\n\n{AUTO_START}\nold stuff\n{AUTO_END}\n\n# Footer\n",
        encoding="utf-8",
    )
    posts = {
        "linkedin": [
            {"text": "Dry arXiv abstract summary", "metrics": "17 impressions", "score": 0.85},
            {"text": "Anthropic CI distillation post", "metrics": "604 impressions", "score": 30.2},
        ],
        "x": [
            {"text": "Zero-view tweet", "metrics": "4 views", "score": 0.2},
        ],
    }

    out = sync_voice_samples(posts, path=sample_file)
    content = out.read_text(encoding="utf-8")
    assert "# Header Note" in content
    assert "# Footer" in content
    assert "old stuff" not in content
    assert "Anthropic CI distillation post" in content
    assert "Anti-Patterns / Do Not Emulate" in content
    assert "Dry arXiv abstract summary" in content


def test_run_analytics_offline_returns_one():
    with patch("scripts.profile_audit.browser.alive", return_value=False):
        assert run_analytics() == 1


def test_run_analytics_online_syncs_samples(tmp_path: Path):
    fake_data = {
        "x": {"followers": "10 Followers", "posts": [{"text": "Winning X post", "metrics": "5 likes", "score": 15.0}]},
        "linkedin": {"impressions_7d": "1,155", "posts": []},
        "threads": {"followers": "15 followers", "recent_views": "13.2K recent views", "posts": []},
        "bluesky": {"followers": "50 followers", "posts": []},
    }
    target = tmp_path / "references" / "voice-samples.md"

    async def fake_collect(cfg):
        return fake_data

    with patch("scripts.profile_audit.browser.alive", return_value=True), \
         patch("scripts.profile_audit.settings.load", return_value={}), \
         patch("scripts.profile_audit._collect_all_metrics", side_effect=fake_collect), \
         patch("scripts.profile_audit.ROOT", tmp_path):
        code = run_analytics(sync_samples=True)

    assert code == 0
    assert target.exists()
    assert "Winning X post" in target.read_text(encoding="utf-8")


def test_run_radar_offline_and_online(capsys):
    with patch("scripts.profile_audit.browser.alive", return_value=False):
        assert run_radar() == 1

    fake_items = [
        {"text": "Voice AI agent latency dropped to 400ms", "url": "https://x.com/builder/status/1", "metrics": "10 likes", "score": 30.0},
    ]

    async def fake_radar(limit=5, own_handle="Lordporus"):
        return fake_items

    async def fake_threads_radar(limit=5, own_handle="ig_lordporus"):
        return []

    with patch("scripts.profile_audit.browser.alive", return_value=True), \
         patch("scripts.profile_audit.settings.load", return_value={}), \
         patch("scripts.profile_audit._scrape_x_radar", side_effect=fake_radar), \
         patch("scripts.profile_audit._scrape_threads_radar", side_effect=fake_threads_radar):
        assert run_radar(limit=5) == 0

    captured = capsys.readouterr().out
    assert "Voice AI agent latency" in captured


class _FakeSession:
    def __init__(self, page):
        self._page = page

    async def __aenter__(self):
        return self._page

    async def __aexit__(self, exc_type, exc, tb):
        return False


def _make_fake_page(eval_side_effect):
    page = MagicMock()
    page.send = AsyncMock(return_value={})
    page.eval = AsyncMock(side_effect=eval_side_effect)
    return page


@pytest.mark.asyncio
async def test_scrape_bluesky_profile_atproto_authenticated():
    mock_cred = "mock-bsky-cred"

    def fake_atproto(endpoint, payload=None, token=None, timeout=15.0):
        if endpoint == "com.atproto.server.createSession":
            assert payload == {"identifier": "lordporus.bsky.social", "password": mock_cred}
            return {"accessJwt": "jwt-xyz", "did": "did:plc:abc", "handle": "lordporus.bsky.social"}
        if endpoint.startswith("app.bsky.actor.getProfile"):
            assert token == "jwt-xyz"
            return {"followersCount": 64, "followsCount": 45, "postsCount": 73}
        if endpoint.startswith("app.bsky.feed.getAuthorFeed"):
            assert token == "jwt-xyz"
            return {
                "feed": [
                    {
                        "post": {
                            "record": {"text": "Built a low-latency voice agent."},
                            "likeCount": 4,
                            "repostCount": 1,
                            "replyCount": 2,
                        }
                    },
                    {
                        "reason": {"$type": "app.bsky.feed.defs#reasonRepost"},
                        "post": {
                            "record": {"text": "Someone else's reposted post"},
                            "likeCount": 99,
                            "repostCount": 10,
                            "replyCount": 5,
                        },
                    },
                ]
            }
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    with patch("scripts.profile_audit._atproto_request", side_effect=fake_atproto), \
         patch("scripts.profile_audit.settings.get_env", return_value=mock_cred):
        res = await _scrape_bluesky_profile(
            "lordporus.bsky.social",
            cfg={"platforms": {"bluesky": {"identifier": "lordporus.bsky.social"}}},
        )

    assert res["followers"] == "64 followers"
    assert res["source"] == "atproto"
    assert len(res["posts"]) == 1
    assert res["posts"][0]["text"] == "Built a low-latency voice agent."
    assert res["posts"][0]["metrics"] == "2 replies, 1 reposts, 4 likes"
    assert res["posts"][0]["score"] == 2 * 5.0 + 1 * 4.0 + 4 * 3.0


@pytest.mark.asyncio
async def test_scrape_bluesky_profile_falls_back_to_cdp_when_unconfigured():
    page = _make_fake_page([{"followers": "64 followers", "posts": [{"text": "CDP fallback post", "metrics": ""}]}])

    with patch("scripts.profile_audit.settings.get_env", return_value=""), \
         patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(page)), \
         patch("scripts.profile_audit.browser.settle_page", AsyncMock()):
        res = await _scrape_bluesky_profile("lordporus.bsky.social", cfg={"platforms": {"bluesky": {}}})

    assert res["followers"] == "64 followers"
    assert res["posts"][0]["text"] == "CDP fallback post"


@pytest.mark.asyncio
async def test_scrape_threads_profile_and_radar():
    profile_payload = {
        "followers": "15 followers",
        "recent_views": "13.2K recent views",
        "posts": [
            {"text": "Day 5 of building AI calling agents", "metrics": "3 replies, 1 reposts, 12 likes"},
        ],
    }
    page = _make_fake_page([True, profile_payload])

    with patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(page)):
        res = await _scrape_threads_profile("@ig_lordporus")

    page.send.assert_any_call("Page.bringToFront")
    assert res["followers"] == "15 followers"
    assert len(res["posts"]) == 1
    assert res["posts"][0]["score"] == 3 * 5.0 + 1 * 4.0 + 12 * 3.0

    radar_raw = [
        {
            "text": "Anthropic agents hit shared GitHub API limit",
            "url": "https://www.threads.com/@256_bit_encrypted/post/abc",
            "metrics": "5 replies, 2 reposts, 20 likes",
        },
        {
            "text": "My own AI agent post",
            "url": "https://www.threads.com/@ig_lordporus/post/self",
            "metrics": "10 replies, 5 reposts, 50 likes",
        },
        {
            "text": "Just had coffee this morning",
            "url": "https://www.threads.com/@other/post/coffee",
            "metrics": "50 replies, 10 reposts, 100 likes",
        },
    ]
    radar_page = _make_fake_page([True, None, radar_raw])

    with patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(radar_page)):
        items = await _scrape_threads_radar(limit=5, own_handle="ig_lordporus")

    radar_page.send.assert_any_call("Page.bringToFront")
    assert len(items) == 1
    assert items[0]["platform"] == "threads"
    assert items[0]["url"] == "https://www.threads.com/@256_bit_encrypted/post/abc"
    assert items[0]["score"] == 5 * 5.0 + 2 * 4.0 + 20 * 3.0


@pytest.mark.asyncio
async def test_scrape_x_profile_and_radar_bring_to_front_and_timeout():
    profile_page = _make_fake_page([
        True,
        {
            "followers": "120 Followers",
            "posts": [{"text": "n8n + Twilio voice agent", "metrics": "2 replies, 4 likes"}],
        },
    ])
    with patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(profile_page)):
        prof = await _scrape_x_profile("Lordporus")

    profile_page.send.assert_any_call("Page.bringToFront")
    assert prof["posts"][0]["score"] == 2 * 5.0 + 4 * 3.0

    # Timeout case: selector never appears -> returns [] cleanly without hanging
    timeout_page = _make_fake_page([False, False, False])
    with patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(timeout_page)), \
         patch.object(profile_audit, "DEFAULT_SCRAPE_TIMEOUT", 0.05):
        radar = await _scrape_x_radar(limit=5, own_handle="Lordporus")

    timeout_page.send.assert_any_call("Page.bringToFront")
    assert radar == []

    # Direct _wait_for_selector timeout verification
    never_page = _make_fake_page([False, False, False])
    assert await _wait_for_selector(never_page, 'article[data-testid="tweet"]', timeout=0.05, interval=0.01) is False


@pytest.mark.asyncio
async def test_scrape_linkedin_analytics_parses_multiple_posts():
    li_payload = {
        "impressions_7d": "1,155",
        "posts": [
            {"text": "First post about Voice AI", "metrics": "300 impressions • 12 engagements"},
            {"text": "Second post about n8n", "metrics": "604 impressions • 20 engagements"},
        ],
    }
    page = _make_fake_page([li_payload])

    with patch("scripts.profile_audit.browser.open_page", AsyncMock(return_value="ws://fake")), \
         patch("scripts.profile_audit.browser.Session", return_value=_FakeSession(page)), \
         patch("scripts.profile_audit.browser.settle_page", AsyncMock()):
        res = await _scrape_linkedin_analytics()

    page.send.assert_any_call("Page.bringToFront")
    assert res["impressions_7d"] == "1,155"
    assert len(res["posts"]) == 2
    assert res["posts"][0]["score"] == round(300 * 0.05, 2)
    assert res["posts"][1]["score"] == round(604 * 0.05, 2)


def test_run_radar_combines_x_and_threads_and_sends_telegram_digest(capsys):
    x_items = [
        {
            "platform": "x",
            "text": "Voice AI agent latency dropped to 400ms",
            "url": "https://x.com/builder/status/1",
            "metrics": "10 likes",
            "score": 30.0,
        },
    ]
    th_items = [
        {
            "platform": "threads",
            "text": "Give me a good MCP so my agents can use your product",
            "url": "https://www.threads.com/@dev/post/2",
            "metrics": "5 replies, 20 likes",
            "score": 85.0,
        },
    ]

    with patch("scripts.profile_audit.browser.alive", return_value=True), \
         patch("scripts.profile_audit.settings.load", return_value={}), \
         patch("scripts.profile_audit._scrape_x_radar", AsyncMock(return_value=x_items)), \
         patch("scripts.profile_audit._scrape_threads_radar", AsyncMock(return_value=th_items)), \
         patch("scripts.profile_audit.notify_webhook.dispatch_webhook", return_value=True) as mock_dispatch:
        code = run_radar(limit=5, telegram=True)

    assert code == 0
    out = capsys.readouterr().out
    assert "[THREADS]" in out
    assert "[X]" in out
    assert "Sent Viral Radar digest" in out

    mock_dispatch.assert_called_once()
    kwargs = mock_dispatch.call_args.kwargs
    assert kwargs["event_type"] == "radar_digest"
    assert "https://www.threads.com/@dev/post/2" in kwargs["message"]
    assert "https://x.com/builder/status/1" in kwargs["message"]
    assert kwargs["metadata"] == {"count": 2}
