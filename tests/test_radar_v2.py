"""Comprehensive unit tests for Radar V2.1 (recency, priority gate, humanized voice, collectors)."""
from __future__ import annotations

import inspect
import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

from scripts import profile_audit, radar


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


# ---------------------------------------------------------------------------
# 1. Recency parsing, age labels, and fail-closed 72h cutoff
# ---------------------------------------------------------------------------


def test_parse_post_age_hours_formats_and_fail_closed():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)

    assert radar.parse_post_age_hours("2026-12-15T08:00:00Z", now=now) == pytest.approx(4.0, abs=0.01)
    assert radar.parse_post_age_hours("2026-12-12T11:00:00+00:00", now=now) == pytest.approx(73.0, abs=0.01)
    assert radar.parse_post_age_hours("12/14/26", now=now) == pytest.approx(36.0, abs=0.01)
    assert radar.parse_post_age_hours("12/08/26", now=now) == pytest.approx(180.0, abs=0.01)
    assert radar.parse_post_age_hours("Dec 13", now=now) == pytest.approx(60.0, abs=0.01)
    assert radar.parse_post_age_hours("Dec 11", now=now) == pytest.approx(108.0, abs=0.01)

    assert radar.parse_post_age_hours("now", now=now) == 0.0
    assert radar.parse_post_age_hours("just now", now=now) == 0.0
    assert radar.parse_post_age_hours("10m •", now=now) == pytest.approx(10.0 / 60.0, abs=0.01)
    assert radar.parse_post_age_hours("3h", now=now) == pytest.approx(3.0, abs=0.01)
    assert radar.parse_post_age_hours("2d •", now=now) == pytest.approx(48.0, abs=0.01)
    assert radar.parse_post_age_hours("1w •", now=now) == pytest.approx(168.0, abs=0.01)
    assert radar.parse_post_age_hours("2mo •", now=now) == pytest.approx(1440.0, abs=0.01)
    assert radar.parse_post_age_hours("1y", now=now) == pytest.approx(8760.0, abs=0.01)

    # Year boundary rollover for Dec 30 when now is Jan 2
    jan_now = datetime(2027, 1, 2, 12, 0, tzinfo=timezone.utc)
    assert radar.parse_post_age_hours("Dec 30", now=jan_now) == pytest.approx(84.0, abs=0.01)

    # Invalid / missing timestamps fail closed
    assert radar.parse_post_age_hours("", now=now) is None
    assert radar.parse_post_age_hours(None, now=now) is None
    assert radar.parse_post_age_hours("Sponsored • Promoted", now=now) is None

    assert radar.format_age_label(0.0) == "just now"
    assert radar.format_age_label(0.25) == "15m ago"
    assert radar.format_age_label(4.2) == "4h ago"
    assert radar.format_age_label(50.0) == "2d ago"
    assert radar.format_age_label(None) == "unknown"

    assert radar.is_within_max_age({"created_at": "2d •"}, max_age_days=3.0, now=now) is True
    assert radar.is_within_max_age({"created_at": "72h"}, max_age_days=3.0, now=now) is True
    assert radar.is_within_max_age({"created_at": "73h"}, max_age_days=3.0, now=now) is False
    assert radar.is_within_max_age({"created_at": "1w •"}, max_age_days=3.0, now=now) is False
    assert radar.is_within_max_age({"text": "No timestamp here"}, max_age_days=3.0, now=now) is False


# ---------------------------------------------------------------------------
# 2. Collectors: Bluesky, X, LinkedIn (+ authwall), Threads
# ---------------------------------------------------------------------------


@pytest.mark.asyncio
async def test_collect_bluesky_radar_atproto_since_recency_and_own_handle_filter():
    seen_endpoints: list[str] = []
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fresh_ts = (now - timedelta(hours=5)).isoformat().replace("+00:00", "Z")
    stale_ts = (now - timedelta(days=5)).isoformat().replace("+00:00", "Z")

    mock_cred = "mock-bsky-cred"

    def fake_atproto(endpoint, payload=None, token=None, timeout=15.0):
        seen_endpoints.append(endpoint)
        if endpoint == "com.atproto.server.createSession":
            assert payload == {"identifier": "lordporus.bsky.social", "password": mock_cred}
            return {"accessJwt": "jwt-123", "did": "did:plc:self", "handle": "lordporus.bsky.social"}
        if endpoint.startswith("app.bsky.feed.searchPosts"):
            assert token == "jwt-123"
            return {
                "posts": [
                    {
                        "uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz999",
                        "author": {"handle": "builder.bsky.social"},
                        "record": {"text": "Looking for a Twilio + voice AI retry pattern", "createdAt": fresh_ts},
                        "likeCount": 8,
                        "repostCount": 2,
                        "replyCount": 4,
                    },
                    {
                        "uri": "at://did:plc:old/app.bsky.feed.post/3kold888",
                        "author": {"handle": "stale.bsky.social"},
                        "record": {"text": "Old voice AI thread", "createdAt": stale_ts},
                        "likeCount": 99,
                        "repostCount": 20,
                        "replyCount": 10,
                    },
                    {
                        "uri": "at://did:plc:notime/app.bsky.feed.post/3knotime",
                        "author": {"handle": "notime.bsky.social"},
                        "record": {"text": "Missing timestamp voice AI post"},
                        "likeCount": 50,
                    },
                    {
                        "uri": "at://did:plc:self/app.bsky.feed.post/3kown111",
                        "author": {"handle": "lordporus.bsky.social"},
                        "record": {"text": "My own AI agent post", "createdAt": fresh_ts},
                        "likeCount": 50,
                        "repostCount": 10,
                        "replyCount": 5,
                    },
                ]
            }
        raise AssertionError(f"Unexpected endpoint: {endpoint}")

    cfg = {"platforms": {"bluesky": {"identifier": "lordporus.bsky.social"}}}
    with patch("scripts.radar.profile_audit._atproto_request", side_effect=fake_atproto), \
         patch("scripts.radar.settings.get_env", return_value=mock_cred):
        items = await radar._collect_bluesky_radar(
            limit=5,
            own_handle="lordporus.bsky.social",
            cfg=cfg,
            now=now,
        )

    assert len(items) == 1
    assert items[0]["platform"] == "bluesky"
    assert items[0]["url"] == "https://bsky.app/profile/builder.bsky.social/post/3kxyz999"
    assert items[0]["score"] == 4 * 5.0 + 2 * 4.0 + 8 * 3.0
    assert items[0]["age_label"] == "5h ago"
    assert any("sort=top" in ep for ep in seen_endpoints)
    assert any("sort=latest" in ep for ep in seen_endpoints)
    assert any("since=2026-12-12T12%3A00%3A00Z" in ep for ep in seen_endpoints)
    assert any("Retell%20AI" in ep for ep in seen_endpoints)
    assert any("Twilio%20AI" in ep for ep in seen_endpoints)
    assert any("q=n8n&" in ep for ep in seen_endpoints)


@pytest.mark.asyncio
async def test_collect_bluesky_radar_unconfigured_returns_empty():
    with patch("scripts.radar.settings.get_env", return_value=""):
        items = await radar._collect_bluesky_radar(
            limit=5,
            own_handle="",
            cfg={"platforms": {"bluesky": {}}},
        )
    assert items == []


@pytest.mark.asyncio
async def test_collect_x_radar_3_queries_since_recency_and_timeout():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fresh_ts_1 = (now - timedelta(hours=4)).isoformat().replace("+00:00", "Z")
    fresh_ts_2 = (now - timedelta(hours=18)).isoformat().replace("+00:00", "Z")
    stale_ts = (now - timedelta(days=6)).isoformat().replace("+00:00", "Z")

    x_raw_1 = [
        {
            "text": "Voice AI agent latency dropped below 400ms with streaming VAD",
            "url": "https://x.com/founder1/status/111/analytics",
            "metrics": "3 replies, 1 reposts, 15 likes",
            "created_at": fresh_ts_1,
        },
        {
            "text": "Old AI agent thread from last week",
            "url": "https://x.com/stale/status/999",
            "metrics": "50 likes",
            "created_at": stale_ts,
        },
        {
            "text": "Missing timestamp AI agent post",
            "url": "https://x.com/notime/status/888",
            "metrics": "50 likes",
            "created_at": "",
        },
        {
            "text": "My own AI agent post",
            "url": "https://x.com/Lordporus/status/222",
            "metrics": "10 likes",
            "created_at": fresh_ts_1,
        },
        {
            "text": "Great espresso shot today",
            "url": "https://x.com/coffee/status/333",
            "metrics": "100 likes",
            "created_at": fresh_ts_1,
        },
    ]
    x_raw_2 = [
        {
            "text": "Anyone built an n8n + Twilio retry workflow for failed webhooks?",
            "url": "https://twitter.com/dev2/status/444?s=20",
            "metrics": "1 reply, 2 likes",
            "created_at": fresh_ts_2,
        },
    ]
    x_raw_3 = [
        {
            "text": "Looking for voice AI engineer with Retell + WebSocket streaming experience",
            "url": "https://x.com/cto3/status/555",
            "metrics": "2 replies, 5 likes",
            "created_at": "3h",
        },
    ]
    # 3 queries * (wait_for_selector + 2 scrolls + eval)
    page = _make_fake_page([
        True, None, None, x_raw_1,
        True, None, None, x_raw_2,
        True, None, None, x_raw_3,
    ])
    opened_urls: list[str] = []

    async def fake_open(url):
        opened_urls.append(url)
        return "ws://fake-x"

    with patch("scripts.radar.browser.open_page", side_effect=fake_open), \
         patch("scripts.radar.browser.Session", return_value=_FakeSession(page)):
        items = await radar._collect_x_radar(limit=8, own_handle="Lordporus", now=now)

    assert len(opened_urls) == 1
    assert "x.com/search?" in opened_urls[0] and "f=top" in opened_urls[0]
    assert "since%3A2026-12-12" in opened_urls[0]
    page.send.assert_any_call("Page.bringToFront")
    nav_urls = [
        str(call.kwargs.get("url", ""))
        for call in page.send.call_args_list
        if call.args == ("Page.navigate",)
    ]
    assert len(nav_urls) == 2
    assert all("f=live" in u and "since%3A2026-12-12" in u for u in nav_urls)
    urls = [it["url"] for it in items]
    assert set(urls) == {
        "https://x.com/founder1/status/111",
        "https://x.com/dev2/status/444",
        "https://x.com/cto3/status/555",
    }

    # Timeout case returns [] gracefully
    timeout_page = _make_fake_page([False] * 12)
    with patch("scripts.radar.browser.open_page", AsyncMock(return_value="ws://fake-x")), \
         patch("scripts.radar.browser.Session", return_value=_FakeSession(timeout_page)), \
         patch.object(radar, "DEFAULT_SCRAPE_TIMEOUT", 0.05):
        empty = await radar._collect_x_radar(limit=5, own_handle="Lordporus", now=now)
    assert empty == []


@pytest.mark.asyncio
async def test_collect_linkedin_radar_2_queries_relative_age_and_cutoff():
    li_payload_1 = {
        "authwall": False,
        "posts": [
            {
                "text": "Looking for someone who has built n8n + Twilio calling agents in prod",
                "urn": "urn:li:activity:729000111222333",
                "url": "",
                "author": "Alex Founder",
                "actor_url": "https://www.linkedin.com/in/alex-founder/",
                "metrics_raw": "4 comments, 18 reactions",
                "created_at": "10m •",
            },
            {
                "text": "Old n8n post from two months ago",
                "urn": "urn:li:activity:729000000000001",
                "url": "",
                "author": "Old Poster",
                "actor_url": "https://www.linkedin.com/in/old-poster/",
                "metrics_raw": "20 reactions",
                "created_at": "2mo •",
            },
            {
                "text": "Old AI agent post from last week",
                "urn": "urn:li:activity:729000000000002",
                "url": "",
                "author": "Week Poster",
                "actor_url": "https://www.linkedin.com/in/week-poster/",
                "metrics_raw": "15 reactions",
                "created_at": "1w •",
            },
            {
                "text": "My own AI agent post",
                "urn": "urn:li:activity:999999",
                "url": "",
                "author": "Me",
                "actor_url": "https://www.linkedin.com/in/sachin-dev/",
                "metrics_raw": "10 reactions",
                "created_at": "2h •",
            },
        ],
    }
    li_payload_2 = {
        "authwall": False,
        "posts": [
            {
                "text": "Need an AI agent builder for n8n webhook automation",
                "urn": "urn:li:activity:729000444555666",
                "url": "",
                "author": "Sam Ops",
                "actor_url": "https://www.linkedin.com/in/sam-ops/",
                "metrics_raw": "2 comments, 6 reactions",
                "created_at": "2d •",
            },
        ],
    }
    # 2 queries * (wait_for_selector + current_url + 2 scrolls + payload)
    page = _make_fake_page([
        True, "https://www.linkedin.com/search/results/content/?keywords=AI%20agents", None, None, li_payload_1,
        True, "https://www.linkedin.com/search/results/content/?keywords=looking%20for", None, None, li_payload_2,
    ])
    opened_urls: list[str] = []

    async def fake_open(url):
        opened_urls.append(url)
        return "ws://fake-li"

    with patch("scripts.radar.browser.open_page", side_effect=fake_open), \
         patch("scripts.radar.browser.Session", return_value=_FakeSession(page)):
        items = await radar._collect_linkedin_radar(
            limit=8,
            own_profile_url="https://www.linkedin.com/in/sachin-dev",
        )

    assert "linkedin.com/search/results/content/" in opened_urls[0]
    assert "date_posted" in opened_urls[0]
    page.send.assert_any_call("Page.bringToFront")
    nav_urls = [
        str(call.kwargs.get("url", ""))
        for call in page.send.call_args_list
        if call.args == ("Page.navigate",)
    ]
    assert len(nav_urls) == 1 and "looking%20for%20AI%20agent%20n8n%20automation" in nav_urls[0]
    assert len(items) == 2
    assert items[0]["platform"] == "linkedin"
    assert items[0]["url"] == "https://www.linkedin.com/feed/update/urn:li:activity:729000111222333/"
    assert items[0]["score"] == 4 * 5.0 + 18 * 3.0
    assert items[0]["age_label"] == "10m ago"
    assert items[1]["age_label"] == "2d ago"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "redirect_url,payload",
    [
        ("https://www.linkedin.com/login?fromSignIn=true", None),
        ("https://www.linkedin.com/authwall?trk=gf", None),
        ("https://www.linkedin.com/search/results/content/", {"authwall": True, "posts": []}),
    ],
)
async def test_collect_linkedin_radar_authwall_fallback_returns_empty(redirect_url, payload):
    eval_seq = [True, redirect_url]
    if payload is not None:
        eval_seq.extend([None, None, payload])
    page = _make_fake_page(eval_seq)

    with patch("scripts.radar.browser.open_page", AsyncMock(return_value="ws://fake-li")), \
         patch("scripts.radar.browser.Session", return_value=_FakeSession(page)):
        items = await radar._collect_linkedin_radar(limit=8)

    assert items == []


@pytest.mark.asyncio
async def test_collect_threads_radar_recent_tab_3_queries_and_cutoff():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    th_raw_1 = [
        {
            "text": "How are teams handling barge-in detection for local LLM voice agents?",
            "url": "https://www.threads.net/@voice_builder/post/DVk9AbCdEf?xmt=AQF123",
            "metrics": "6 replies, 2 reposts, 25 likes",
            "created_at": "6h",
        },
        {
            "text": "Stale Threads AI post from 12/01/26",
            "url": "https://www.threads.com/@stale/post/Old1",
            "metrics": "50 likes",
            "created_at": "12/01/26",
        },
        {
            "text": "My own AI agent post",
            "url": "https://www.threads.com/@ig_lordporus/post/Self123",
            "metrics": "20 likes",
            "created_at": "1h",
        },
    ]
    th_raw_2 = [
        {
            "text": "Testing local LLM tool calling with Ollama and Qwen",
            "url": "https://www.threads.com/@ml_eng/post/XyZ789",
            "metrics": "2 replies, 0 reposts, 10 likes",
            "created_at": (now - timedelta(hours=20)).isoformat().replace("+00:00", "Z"),
        }
    ]
    th_raw_3 = [
        {
            "text": "n8n automation dead-letter queue retry setup for Twilio webhooks",
            "url": "https://www.threads.com/@ops_eng/post/N8N123",
            "metrics": "1 reply, 4 likes",
            "created_at": "2d",
        }
    ]
    # 3 queries * (wait_for_selector + switch_recent_js + 2 scrolls + eval)
    page = _make_fake_page([
        True, True, None, None, th_raw_1,
        True, False, None, None, th_raw_2,
        True, False, None, None, th_raw_3,
    ])
    opened_urls: list[str] = []

    async def fake_open(url):
        opened_urls.append(url)
        return "ws://fake-th"

    with patch("scripts.radar.browser.open_page", side_effect=fake_open), \
         patch("scripts.radar.browser.Session", return_value=_FakeSession(page)):
        items = await radar._collect_threads_radar(limit=8, own_handle="ig_lordporus", now=now)

    assert "threads.com/search?" in opened_urls[0] and "serp_type=recent" in opened_urls[0]
    page.send.assert_any_call("Page.bringToFront")
    urls = [it["url"] for it in items]
    assert set(urls) == {
        "https://www.threads.com/@voice_builder/post/DVk9AbCdEf",
        "https://www.threads.com/@ml_eng/post/XyZ789",
        "https://www.threads.com/@ops_eng/post/N8N123",
    }
    assert all("ig_lordporus" not in u for u in urls)


# ---------------------------------------------------------------------------
# 3. radar_seen.json 14-day TTL & candidate filtering
# ---------------------------------------------------------------------------


def test_radar_seen_14_day_ttl_and_filtering(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(radar.settings, "resolve_paths", lambda: {"root": tmp_path})
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    seen_file = tmp_path / "radar_seen.json"

    expired_ts = (now - timedelta(days=15)).isoformat()
    fresh_ts = (now - timedelta(days=3)).isoformat()
    seen_file.write_text(
        json.dumps({
            "https://x.com/old/status/1": expired_ts,
            "https://www.threads.com/@alice/post/AbC?xmt=1": fresh_ts,
        }),
        encoding="utf-8",
    )

    loaded = radar.load_seen_urls(now=now)
    assert "https://x.com/old/status/1" not in loaded
    assert "https://threads.com/@alice/post/AbC" in loaded

    out_path = radar.save_seen_urls(
        ["https://twitter.com/newdev/status/99/analytics"],
        now=now,
    )
    assert out_path == seen_file
    saved_data = json.loads(seen_file.read_text(encoding="utf-8"))
    assert "https://x.com/old/status/1" not in saved_data
    assert "https://threads.com/@alice/post/AbC" in saved_data
    assert "https://x.com/newdev/status/99" in saved_data

    candidates = [
        {"platform": "threads", "url": "https://www.threads.com/@alice/post/AbC", "text": "seen"},
        {"platform": "x", "url": "https://x.com/Lordporus/status/55", "text": "own x"},
        {"platform": "x", "url": "https://x.com/fresh/status/77", "text": "fresh AI agent post"},
    ]
    filtered = radar._filter_candidates(
        candidates,
        seen_urls=loaded,
        own_handles={"x": "Lordporus", "threads": "ig_lordporus"},
    )
    assert [c["url"] for c in filtered] == ["https://x.com/fresh/status/77"]


# ---------------------------------------------------------------------------
# 4. Unified Priority Score Gate (0-100) & 5/Platform Quota
# ---------------------------------------------------------------------------


def test_compute_priority_score_formula_and_tiers():
    lead_item = {
        "intent": "LEAD_HELP",
        "potential_score": 9,
        "age_hours": 3.0,
        "score": 99.0,
        "text": "Looking for Twilio voice AI help",
    }
    # 38 + (9*3=27) + 20 + min(10, log10(100)*2.5=5.0) = 90.0
    score = radar.compute_priority_score(lead_item)
    assert score == pytest.approx(38.0 + 27.0 + 20.0 + min(10.0, math.log10(100.0) * 2.5), abs=0.1)
    assert radar.priority_tier(score) == "🔥 P1 MUST-REPLY"

    viral_mid = {
        "intent": "VIRAL_REACH",
        "potential_score": 7,
        "age_hours": 20.0,
        "score": 25.0,
        "text": "Voice AI latency notes",
    }
    # 20 + 21 + 15 + ~3.54 = ~59.5
    score_mid = radar.compute_priority_score(viral_mid)
    assert 55.0 <= score_mid < 75.0
    assert radar.priority_tier(score_mid) == "⚡ P2 HIGH"

    weak_old = {
        "intent": "VIRAL_REACH",
        "potential_score": 2,
        "age_hours": 65.0,
        "score": 0.0,
        "text": "Generic post",
    }
    # 20 + 6 + 4 + 0 = 30.0 (< 35.0 gate)
    score_weak = radar.compute_priority_score(weak_old)
    assert score_weak == 30.0
    assert radar.priority_tier(score_weak) == "📌 P3 GOOD"


def test_select_prioritized_radar_5_per_platform_gate_and_global_rank():
    items: list[dict] = []
    for plat in ("x", "linkedin", "threads", "bluesky"):
        # 6 passing items per platform (5 should be kept) + 1 weak item (< 35)
        for idx in range(6):
            items.append({
                "platform": plat,
                "url": f"https://example.com/{plat}/{idx}",
                "intent": "LEAD_HELP" if idx == 0 else "VIRAL_REACH",
                "potential_score": 8 - (idx * 0.5),
                "age_hours": 4.0 + idx * 8.0,
                "score": 40.0 - idx * 5.0,
                "text": f"Voice AI + n8n engineering post {plat} #{idx}",
            })
        items.append({
            "platform": plat,
            "url": f"https://example.com/{plat}/weak",
            "intent": "VIRAL_REACH",
            "potential_score": 2.0,
            "age_hours": 68.0,
            "score": 0.0,
            "text": "Low signal post",
        })

    selected = radar.select_prioritized_radar(
        items,
        limit=20,
        per_platform=5,
        min_score=35.0,
    )
    assert len(selected) == 20
    assert all(it["priority_score"] >= 35.0 for it in selected)
    assert all("weak" not in it["url"] for it in selected)
    for plat in ("x", "linkedin", "threads", "bluesky"):
        assert sum(1 for it in selected if it["platform"] == plat) == 5

    scores = [it["priority_score"] for it in selected]
    assert scores == sorted(scores, reverse=True)
    assert selected[0]["priority_tier"] == "🔥 P1 MUST-REPLY"


# ---------------------------------------------------------------------------
# 5. Multi-Batch LLM Classification (>20), Voice Samples & Humanized Prompts
# ---------------------------------------------------------------------------


def test_classify_and_draft_replies_multi_batch_40_loads_voice_samples_and_potential_score():
    candidates = []
    for i in range(44):
        plat = ("x", "linkedin", "threads", "bluesky")[i % 4]
        candidates.append({
            "platform": plat,
            "url": f"https://example.com/{plat}/{i}",
            "text": f"AI agent voice latency post {i}",
            "score": 100.0 - i,
            "age_hours": 4.0,
        })

    # Force batch 1 index 2 to LEAD_HELP and index 1 to NOISE; batch 2 has 20 items
    batch_1_resp = json.dumps({
        "items": [
            {"index": 0, "intent": "VIRAL_REACH", "potential_score": 6, "reason": "Good thread", "suggested_reply": "Hit this exact edge case in prod—sub-300ms WebSocket streaming helps, though barge-in recovery adds complexity. How are you budgeting TTFB?"},
            {"index": 1, "intent": "NOISE", "potential_score": 1, "reason": "Hype PR", "suggested_reply": ""},
            {"index": 2, "intent": "LEAD_HELP", "potential_score": 9, "reason": "Needs n8n retry fix", "suggested_reply": "Adding webhook idempotency keys plus dead-letter retries fixes duplicate Twilio runs. Built a similar setup recently — happy to share the flow/notes if helpful."},
        ]
    })
    batch_2_resp = json.dumps({
        "items": [
            {"index": 0, "intent": "LEAD_HELP", "potential_score": 8, "reason": "Needs local LLM guardrails", "suggested_reply": "Pairing structured tool-calling with deterministic guardrails prevents schema drift. Built a similar setup recently — happy to share the flow/notes if helpful."},
        ]
    })

    with patch("scripts.radar.llm.resolve_provider", return_value="gemini"), \
         patch("scripts.radar.llm.resolve_api_key", return_value="fake-key"), \
         patch("scripts.radar.llm.load_voice_profile", return_value="Pragmatic Staff Engineer"), \
         patch("scripts.radar.llm.load_voice_samples", return_value="Day 5 of voice AI latency receipts"), \
         patch("scripts.radar.llm.call_llm_api", side_effect=[batch_1_resp, batch_2_resp]) as mock_call:
        out = radar.classify_and_draft_replies(candidates, use_llm=True)

    # 44 candidates capped at 40 balanced (10/platform) -> 2 chunks of 20
    assert mock_call.call_count == 2
    sys_sent = mock_call.call_args_list[0].kwargs["system_prompt"]
    prompt_1 = mock_call.call_args_list[0].kwargs["prompt"]
    prompt_2 = mock_call.call_args_list[1].kwargs["prompt"]
    assert "[19]" in prompt_1 and "[20]" not in prompt_1
    assert "[19]" in prompt_2 and "[20]" not in prompt_2

    # Grounded Read -> Reason -> Reply prompt checks (no forced buzzwords)
    assert "Pragmatic Staff Engineer" in sys_sent
    assert "Day 5 of voice AI latency receipts" in sys_sent
    assert "potential_score" in sys_sent
    assert "core_point" in sys_sent
    assert "reply_angle" in sys_sent
    assert sys_sent.index('"core_point"') < sys_sent.index('"suggested_reply"')
    assert sys_sent.index('"reply_angle"') < sys_sent.index('"suggested_reply"')
    assert "looking for a job" in sys_sent.lower()
    for banned_buzzword in (
        "sub-300ms WebSocket streaming",
        "TTFB budget",
        "barge-in recovery",
        "webhook idempotency",
        "dead-letter retries",
        "state-machine handoffs",
    ):
        assert banned_buzzword not in sys_sent

    assert len(out) == 3
    assert out[0]["intent"] == "LEAD_HELP"
    assert out[0]["potential_score"] == 9.0
    assert out[0]["priority_score"] > out[-1]["priority_score"]


def test_deterministic_reply_hint_and_fallback_playbooks():
    assert radar._deterministic_reply_hint("Help with Twilio voice latency?", intent="LEAD_HELP") == ""
    assert radar._deterministic_reply_hint("n8n webhook retries under load", intent="VIRAL_REACH") == ""

    candidates = [
        {"platform": "x", "url": "https://x.com/a/status/1", "text": "Voice AI benchmark dropped 30%", "score": 90.0, "age_hours": 4.0},
        {"platform": "linkedin", "url": "https://www.linkedin.com/feed/update/urn:li:activity:1/", "text": "Looking for anyone built an n8n + Twilio voice agent?", "score": 10.0, "age_hours": 4.0},
        {"platform": "threads", "url": "https://www.threads.com/@c/post/1", "text": "Just ate lunch at the park", "score": 500.0, "age_hours": 4.0},
        {"platform": "x", "url": "https://x.com/job/status/2", "text": "Looking for a job in Ethereum... I know n8n and AI agents, hire me!", "score": 40.0, "age_hours": 2.0},
    ]

    with patch("scripts.radar.llm.call_llm_api") as mock_call:
        no_llm_out = radar.classify_and_draft_replies(candidates, voice_profile="", use_llm=False)
    mock_call.assert_not_called()
    assert len(no_llm_out) == 2
    assert no_llm_out[0]["intent"] == "LEAD_HELP"
    assert no_llm_out[0]["platform"] == "linkedin"
    assert no_llm_out[0]["suggested_reply"] == ""
    assert no_llm_out[1]["intent"] == "VIRAL_REACH"
    assert no_llm_out[1]["suggested_reply"] == ""
    assert all("job" not in it["url"] for it in no_llm_out)

    with patch("scripts.radar.llm.resolve_provider", return_value="gemini"), \
         patch("scripts.radar.llm.resolve_api_key", return_value="fake-key"), \
         patch("scripts.radar.llm.call_llm_api", side_effect=RuntimeError("API 503")):
        err_out = radar.classify_and_draft_replies(candidates, voice_profile="Direct", use_llm=True)
    assert len(err_out) == 2
    assert err_out[0]["intent"] == "LEAD_HELP"
    assert err_out[0]["suggested_reply"] == ""


# ---------------------------------------------------------------------------
# 6. Digest formatting, 20-post chunking, 0-result ping, and end-to-end
# ---------------------------------------------------------------------------


def test_format_radar_digest_20_items_with_tiers_age_and_chunking_under_3800_chars():
    items = [
        {
            "platform": ("x", "linkedin", "threads", "bluesky")[i % 4],
            "intent": "LEAD_HELP" if i < 6 else "VIRAL_REACH",
            "score": 45.0,
            "priority_score": 88.0 - i * 2.0,
            "priority_tier": radar.priority_tier(88.0 - i * 2.0),
            "age_label": f"{i + 1}h ago",
            "url": f"https://example.com/dev/{i}",
            "metrics": "3 replies, 10 likes",
            "reason": "Asking for n8n + Twilio webhook retry pattern",
            "text": "x" * 280,
            "suggested_reply": "Adding webhook idempotency keys and dead-letter retries prevents duplicate runs. Built a similar setup recently — happy to share the flow/notes if helpful.",
        }
        for i in range(20)
    ]
    counts = {"x": 5, "linkedin": 5, "threads": 5, "bluesky": 5}
    digest = radar._format_radar_digest(items, per_platform_counts=counts)
    assert "X: 5 | LI: 5 | TH: 5 | BSKY: 5" in digest
    assert "🔥 P1 MUST-REPLY (88.0/100) | [LEAD/HELP] [X] | Age: 1h ago" in digest
    assert "⚡ P2 HIGH" in digest
    assert "📌 P3 GOOD" in digest
    assert 'Reply idea: "Adding webhook idempotency' in digest

    chunks = radar._chunk_digest(digest, max_chars=3800)
    assert len(chunks) >= 2
    assert all(len(c) <= 3800 for c in chunks)
    rejoined = "\n\n".join(chunks)
    for i in range(20):
        assert f"https://example.com/dev/{i}" in rejoined


def test_run_radar_signature_contract():
    for fn in (radar.run_radar, profile_audit.run_radar):
        sig = inspect.signature(fn)
        assert sig.parameters["limit"].default == 20
        assert sig.parameters["telegram"].default is False
        assert sig.parameters["platforms"].default is None
        assert sig.parameters["use_llm"].default is True
        assert sig.parameters["per_platform"].default == 5
        assert sig.parameters["max_age_days"].default == 3.0
        assert sig.parameters["min_score"].default == 35.0


def test_run_radar_zero_results_sends_guaranteed_telegram_ping(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(radar.settings, "resolve_paths", lambda: {"root": tmp_path})

    with patch("scripts.radar.browser.alive", return_value=True), \
         patch("scripts.radar.settings.load", return_value={}), \
         patch("scripts.radar._collect_x_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar._collect_linkedin_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar._collect_threads_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar._collect_bluesky_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar.notify_webhook.dispatch_webhook", return_value=True) as mock_dispatch:
        code = radar.run_radar(limit=20, telegram=True, use_llm=False)

    assert code == 0


def test_x_snowflake_iso_decodes_status_timestamp():
    ts = radar._x_snowflake_iso("https://x.com/DamianoNotes/status/2132060145362305428")
    assert ts.startswith("2026-12-13T10:28:45")
    assert radar._x_snowflake_iso("https://x.com/u/status/123") == ""
    mock_dispatch.assert_called_once()
    kwargs = mock_dispatch.call_args.kwargs
    assert kwargs["event_type"] == "radar_digest"
    assert "0 new high-signal posts" in kwargs["message"]
    assert "X: 0 | LI: 0 | TH: 0 | BSKY: 0" in kwargs["message"]
    assert kwargs["metadata"] == {"count": 0}


def test_run_radar_4_platforms_recency_gate_and_seen_persistence(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    monkeypatch.setattr(radar.settings, "resolve_paths", lambda: {"root": tmp_path})
    fresh_ts = (datetime.now(timezone.utc) - timedelta(hours=3)).isoformat().replace("+00:00", "Z")
    stale_ts = (datetime.now(timezone.utc) - timedelta(days=5)).isoformat().replace("+00:00", "Z")

    x_items = [
        {"platform": "x", "url": f"https://x.com/u/status/{i}", "text": f"Voice AI + Twilio agents prod issue {i}", "metrics": "5 likes", "score": 15.0 + i, "created_at": fresh_ts}
        for i in range(3)
    ] + [
        {"platform": "x", "url": "https://x.com/u/status/stale", "text": "Stale AI agent post", "metrics": "999 likes", "score": 999.0, "created_at": stale_ts},
        {"platform": "x", "url": "https://x.com/u/status/notime", "text": "No timestamp AI agent post", "metrics": "999 likes", "score": 999.0},
    ]
    th_items = [
        {"platform": "threads", "url": f"https://www.threads.com/@th/post/p{i}", "text": f"Voice AI barge-in latency {i}", "metrics": "4 likes", "score": 12.0 + i, "created_at": fresh_ts}
        for i in range(3)
    ]
    bsky_items = [
        {"platform": "bluesky", "url": "https://bsky.app/profile/b1.bsky.social/post/1", "text": "Looking for local LLM tool-call benchmark?", "metrics": "2 replies", "score": 10.0, "created_at": fresh_ts},
        {"platform": "bluesky", "url": "https://bsky.app/profile/b2.bsky.social/post/2", "text": "n8n automation webhook workflow teardown", "metrics": "3 likes", "score": 9.0, "created_at": fresh_ts},
    ]

    with patch("scripts.radar.browser.alive", return_value=True), \
         patch("scripts.radar.settings.load", return_value={}), \
         patch("scripts.radar._collect_x_radar", AsyncMock(return_value=x_items)), \
         patch("scripts.radar._collect_linkedin_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar._collect_threads_radar", AsyncMock(return_value=th_items)), \
         patch("scripts.radar._collect_bluesky_radar", AsyncMock(return_value=bsky_items)), \
         patch("scripts.radar.notify_webhook.dispatch_webhook", return_value=True) as mock_dispatch:
        code = profile_audit.run_radar(
            limit=20,
            telegram=True,
            use_llm=False,
            per_platform=5,
            max_age_days=3.0,
            min_score=35.0,
        )

    assert code == 0


def test_x_snowflake_iso_decodes_status_timestamp():
    ts = radar._x_snowflake_iso("https://x.com/DamianoNotes/status/2132060145362305428")
    assert ts.startswith("2026-12-13T10:28:45")
    assert radar._x_snowflake_iso("https://x.com/u/status/123") == ""
    mock_dispatch.assert_called_once()
    msg = mock_dispatch.call_args.kwargs["message"]
    assert "https://bsky.app/profile/b1.bsky.social/post/1" in msg
    assert "status/stale" not in msg
    assert "status/notime" not in msg
    assert mock_dispatch.call_args.kwargs["metadata"] == {"count": 8}

    seen = radar.load_seen_urls()
    assert len(seen) == 8

    with patch("scripts.radar.browser.alive", return_value=True), \
         patch("scripts.radar.settings.load", return_value={}), \
         patch("scripts.radar._collect_x_radar", AsyncMock(return_value=x_items)), \
         patch("scripts.radar._collect_linkedin_radar", AsyncMock(return_value=[])), \
         patch("scripts.radar._collect_threads_radar", AsyncMock(return_value=th_items)), \
         patch("scripts.radar._collect_bluesky_radar", AsyncMock(return_value=bsky_items)), \
         patch("scripts.radar.notify_webhook.dispatch_webhook", return_value=True) as mock_dispatch_2:
        code2 = profile_audit.run_radar(limit=20, telegram=True, use_llm=False)

    assert code2 == 0
    assert "0 new high-signal posts" in mock_dispatch_2.call_args.kwargs["message"]


def test_run_radar_bluesky_only_runs_when_browser_offline(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    monkeypatch.setattr(radar.settings, "resolve_paths", lambda: {"root": tmp_path})
    fresh_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    bsky_items = [
        {"platform": "bluesky", "url": "https://bsky.app/profile/b1.bsky.social/post/1", "text": "Local LLM voice agent latency teardown", "metrics": "2 likes", "score": 6.0, "created_at": fresh_ts},
    ]

    with patch("scripts.radar.browser.alive", return_value=False), \
         patch("scripts.radar.settings.load", return_value={}), \
         patch("scripts.radar._collect_bluesky_radar", AsyncMock(return_value=bsky_items)):
        code = profile_audit.run_radar(limit=4, telegram=False, platforms=["bluesky"], use_llm=False)

    assert code == 0


def test_x_snowflake_iso_decodes_status_timestamp():
    ts = radar._x_snowflake_iso("https://x.com/DamianoNotes/status/2132060145362305428")
    assert ts.startswith("2026-12-13T10:28:45")
    assert radar._x_snowflake_iso("https://x.com/u/status/123") == ""


def test_build_classifier_prompts_includes_author_and_800_char_context():
    long_text = ("A" * 500) + " tail-detail-750"
    batch = [
        {
            "platform": "linkedin",
            "author": "Jane Founder",
            "score": 42.0,
            "age_label": "2h ago",
            "metrics": "3 comments, 12 reactions",
            "text": long_text,
        }
    ]
    _sys, user_prompt = radar._build_classifier_prompts(batch, voice_profile="Direct")
    assert "Jane Founder" in user_prompt
    assert "tail-detail-750" in user_prompt
    assert len(long_text) <= 800


def test_parse_classifier_response_preserves_reasoning_and_empty_reply():
    batch = [
        {"platform": "x", "url": "https://x.com/u/status/1", "text": "Need help with $30k n8n build", "score": 10.0, "age_hours": 1.0},
        {"platform": "x", "url": "https://x.com/u/status/2", "text": "Open to work! Hire me for AI", "score": 20.0, "age_hours": 1.0},
    ]
    raw = json.dumps({
        "items": [
            {
                "index": 0,
                "intent": "LEAD_HELP",
                "potential_score": 9,
                "core_point": "Scoping a $30k n8n automation build",
                "reply_angle": "Share scoping milestones",
                "suggested_reply": "",
            },
            {
                "index": 1,
                "intent": "NOISE",
                "potential_score": 1,
                "core_point": "Job seeker",
                "reply_angle": "",
                "suggested_reply": "",
            },
        ]
    })
    kept = radar._parse_classifier_response(raw, batch)
    assert len(kept) == 1
    assert kept[0]["core_point"] == "Scoping a $30k n8n automation build"
    assert kept[0]["reply_angle"] == "Share scoping milestones"
    assert kept[0]["reason"] == "Scoping a $30k n8n automation build"
    assert kept[0]["suggested_reply"] == ""


def test_format_radar_digest_and_cli_render_trimmed_post_and_draft_manually(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
):
    long_post = "Voice AI " + ("x" * 400) + " end-marker"
    digest = radar._format_radar_digest(
        [
            {
                "platform": "bluesky",
                "intent": "VIRAL_REACH",
                "priority_score": 65.0,
                "priority_tier": "⚡ P2 HIGH",
                "age_label": "2h ago",
                "url": "https://bsky.app/profile/b.bsky.social/post/1",
                "text": long_post,
                "suggested_reply": "",
            }
        ],
        per_platform_counts={"x": 0, "linkedin": 0, "threads": 0, "bluesky": 1},
    )
    assert "end-marker" not in digest
    assert "..." in digest
    assert "Reply idea: (Draft manually)" in digest

    monkeypatch.setattr(radar.settings, "resolve_paths", lambda: {"root": tmp_path})
    fresh_ts = (datetime.now(timezone.utc) - timedelta(hours=2)).isoformat().replace("+00:00", "Z")
    bsky_items = [
        {
            "platform": "bluesky",
            "author": "b.bsky.social",
            "url": "https://bsky.app/profile/b.bsky.social/post/9",
            "text": long_post,
            "metrics": "2 likes",
            "score": 6.0,
            "created_at": fresh_ts,
        }
    ]
    with patch("scripts.radar.browser.alive", return_value=False), \
         patch("scripts.radar.settings.load", return_value={}), \
         patch("scripts.radar._collect_bluesky_radar", AsyncMock(return_value=bsky_items)):
        code = radar.run_radar(limit=4, telegram=False, platforms=["bluesky"], use_llm=False)
    assert code == 0
    out = capsys.readouterr().out
    assert "Reply:   (Draft manually)" in out
    assert "end-marker" not in out


@pytest.mark.asyncio
async def test_collect_bluesky_radar_preserves_up_to_800_chars():
    now = datetime(2026, 12, 15, 12, 0, tzinfo=timezone.utc)
    fresh_ts = (now - timedelta(hours=1)).isoformat().replace("+00:00", "Z")
    long_text = ("Voice AI " * 70) + "marker-at-end"
    assert 600 < len(long_text) <= 800

    def fake_atproto(endpoint, payload=None, token=None, timeout=15.0):
        if endpoint == "com.atproto.server.createSession":
            return {"accessJwt": "jwt-123", "did": "did:plc:self", "handle": "me.bsky.social"}
        return {
            "posts": [
                {
                    "uri": "at://did:plc:abc/app.bsky.feed.post/3kxyz",
                    "author": {"handle": "builder.bsky.social"},
                    "record": {"text": long_text, "createdAt": fresh_ts},
                    "likeCount": 5,
                    "repostCount": 1,
                    "replyCount": 2,
                }
            ]
        }

    cfg = {"platforms": {"bluesky": {"identifier": "me.bsky.social"}}}
    with patch("scripts.radar.profile_audit._atproto_request", side_effect=fake_atproto), \
         patch("scripts.radar.settings.get_env", return_value="cred"):
        items = await radar._collect_bluesky_radar(limit=5, own_handle="me.bsky.social", cfg=cfg, now=now)

    assert len(items) == 1
    assert "marker-at-end" in items[0]["text"]
    assert len(items[0]["text"]) == len(long_text.strip())
