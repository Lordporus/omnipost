"""Tests for 4-pillar copy contract, URL-to-reply extraction, alt_text, and best-effort Reply #1."""
from __future__ import annotations

import json
import sys
from pathlib import Path
from unittest.mock import AsyncMock, MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from adapters.base import PublishPayload, PublishResult
from adapters.bluesky import BlueskyAdapter
from adapters.linkedin import LinkedInAdapter
from adapters.threads import ThreadsAdapter
from adapters.x import XAdapter
from scripts import publish_now
from scripts.generate import PILLAR_KEYS, generate_heuristic_topic, pillar_for_slot
from scripts.llm import build_system_prompt, parse_llm_json
from scripts.platform_limits import LIMITS, count_for
from scripts.repurpose import (
    build_alt_text,
    extract_reply_text,
    format_linkedin,
    format_threads,
    format_x,
    repurpose_topic,
    strip_external_urls,
)


def test_pillar_contract_and_slot_mapping():
    assert PILLAR_KEYS == ("github_repo", "roi_case_study", "prod_fix", "workflow_diagram")
    assert pillar_for_slot("13:00", "2026-11-30") == "github_repo"
    assert pillar_for_slot("21:30", "2026-11-30") == "workflow_diagram"

    # 17:00 alternates between roi_case_study and prod_fix by day-of-year parity
    p_day1 = pillar_for_slot("17:00", "2026-11-30")
    p_day2 = pillar_for_slot("17:00", "2026-12-01")
    assert {p_day1, p_day2} == {"roi_case_study", "prod_fix"}


def test_strip_external_urls_and_extract_reply_text():
    raw = "Shipped a 4x faster CDP queue in Python. Repo: https://github.com/acme/cdp-queue Check it out."
    cleaned = strip_external_urls(raw)
    assert "http://" not in cleaned
    assert "https://" not in cleaned
    assert "Shipped a 4x faster CDP queue in Python." in cleaned

    assert (
        extract_reply_text({"repo_url": "https://github.com/acme/cdp-queue"})
        == "Repo: https://github.com/acme/cdp-queue"
    )
    assert (
        extract_reply_text({"url": "https://example.com/post-mortem"})
        == "Source: https://example.com/post-mortem"
    )
    assert (
        extract_reply_text({}, raw_texts=[raw])
        == "Repo: https://github.com/acme/cdp-queue"
    )


def test_format_x_and_threads_end_with_open_ended_questions():
    x_text = format_x(
        "Cut CDP memory by 68% across 12 workers",
        [
            "Reused one persistent browser context instead of spawning per-job.",
            "Blocked font and media requests at the protocol level. https://github.com/acme/cdp-opt",
        ],
        pillar="prod_fix",
    )
    assert "https://" not in x_text
    assert "http://" not in x_text
    assert x_text.strip().endswith("?")
    assert count_for("x", x_text) <= LIMITS["x"]["max"]

    th_text = format_threads(
        "Spent 4 hours chasing a ProseMirror hydration race condition",
        takeaway="A 20-line hydration poll fixed what three retry loops could not.",
        body="Input.insertText fired 200ms before the modal finished mounting on slow links.",
        points=["Added explicit focus + bounding box checks before typing."],
        pillar="prod_fix",
    )
    assert th_text.strip().endswith("?")
    assert LIMITS["threads"]["min"] <= count_for("threads", th_text) <= LIMITS["threads"]["max"]


def test_format_linkedin_strips_urls_and_adds_swipe_cta():
    li_text = format_linkedin(
        "Why our CDP pipeline dropped from 18% failures to under 1%",
        body=(
            "We replaced fire-and-forget clicks with a strict three-stage contract: "
            "hydration gate, protocol-level file attachment, and readback verification. "
            "See https://github.com/acme/omnipost for the full code. " * 3
        ),
        points=[
            "Hydration polling eliminated 90% of cold-start modal misses.",
            "Atomic JSON state locks prevented duplicate posts on flaky Wi-Fi.",
        ],
        takeaway="Verify readback before marking any slot done.",
        media_type="carousel",
    )
    assert "https://" not in li_text
    assert "http://" not in li_text
    assert "Swipe through the carousel below" in li_text
    assert LIMITS["linkedin"]["min"] <= count_for("linkedin", li_text) <= LIMITS["linkedin"]["max"]


def test_repurpose_topic_extracts_reply_text_alt_text_and_strips_urls():
    topic = {
        "headline": "Open-sourced our deterministic JSON-ledger publisher",
        "body": (
            "State transitions are atomic, idempotent, and verified via profile readback. "
            "Latency stayed under 200ms per lock across 90 scheduled runs. " * 4
        ),
        "points": [
            "Atomic file locks prevent duplicate posts on flaky connections.",
            "Readback verification confirms posts before advancing the ledger.",
            "Redacted DOM + screenshot artifacts speed up selector debugging.",
        ],
        "takeaway": "Idempotency beats blind retries every single time.",
        "category": "AI ARCHITECTURE",
        "pillar": "github_repo",
        "repo_url": "https://github.com/acme/ledger-pub",
        "x": "Open-sourced our deterministic JSON-ledger publisher: https://github.com/acme/ledger-pub\n\nAtomic file locks prevent duplicate posts on flaky connections.\n\nReadback verification confirms posts before advancing the ledger.",
        "linkedin": "Open-sourced our deterministic JSON-ledger publisher at https://github.com/acme/ledger-pub\n\n" + ("Atomic locks prevent double posts. " * 25),
    }

    poly = repurpose_topic(topic, generate_media=False, slot="13:00")
    assert "https://" not in poly["x"]["text"]
    assert "https://" not in poly["linkedin"]["text"]
    assert poly["x"]["reply_text"] == "Repo: https://github.com/acme/ledger-pub"
    assert poly["linkedin"]["reply_text"] == "Repo: https://github.com/acme/ledger-pub"
    assert poly["threads"]["reply_text"] == "Repo: https://github.com/acme/ledger-pub"
    assert poly["bluesky"]["alt_text"]
    assert "Open-sourced our deterministic JSON-ledger publisher" in poly["bluesky"]["alt_text"]
    assert "#BuildInPublic" in poly["bluesky"]["text"] or "#OpenSource" in poly["bluesky"]["text"]


def test_generate_heuristic_topic_includes_pillar_reply_and_alt():
    items = [
        {
            "title": "Deterministic CDP Browser Queue for Multi-Platform Publishing",
            "url": "https://github.com/acme/cdp-queue",
            "score": 120,
            "summary": (
                "We cut browser memory by 68% (2.4 GB to 760 MB) by reusing one persistent CDP context. "
                "Blocking font and media requests at the protocol level eliminated 90% of timeouts. "
                "Atomic ledger locks prevent duplicate posts when residential Wi-Fi drops mid-flight."
            ),
        }
    ]
    topic = generate_heuristic_topic("tech_insight", items, slot="13:00", date_str="2026-11-30")
    assert topic["pillar"] == "github_repo"
    assert topic["reply_text"] == "Repo: https://github.com/acme/cdp-queue"
    assert topic["alt_text"]
    assert "https://" not in topic["x"]
    assert "https://" not in topic["linkedin"]
    assert topic["x"].strip().endswith("?")
    assert topic["threads"].strip().endswith("?")


def test_build_system_prompt_and_parse_llm_json():
    prompt = build_system_prompt(pillar="roi_case_study")
    assert "receipts-first" in prompt.lower()
    assert "reply_text" in prompt
    assert "alt_text" in prompt
    assert "roi_case_study" in prompt

    raw = json.dumps({
        "headline": "Cut LLM eval costs by 74% with local caching",
        "body": "Moved deterministic schema checks out of the LLM loop and into a 40-line Python validator. " * 4,
        "points": [
            "Cache hit rate reached 81% on repeated CI runs.",
            "Latency dropped from 4.2s to 310ms per suite.",
            "Zero external SDK dependencies required.",
        ],
        "takeaway": "Never pay tokens for deterministic validation.",
        "category": "AI ARCHITECTURE",
        "pillar": "roi_case_study",
        "repo_url": "https://github.com/acme/eval-cache",
        "x": "Cut LLM eval costs by 74% with local caching: https://github.com/acme/eval-cache\n\nCache hit rate hit 81% on repeated CI runs.\n\nHow are you caching deterministic eval steps?",
        "linkedin": "Cut LLM eval costs by 74% with local caching at https://github.com/acme/eval-cache\n\n" + ("Moved schema checks into Python. " * 25),
    })
    parsed = parse_llm_json(raw)
    assert "https://" not in parsed["x"]
    assert "https://" not in parsed["linkedin"]
    assert parsed["reply_text"] == "Repo: https://github.com/acme/eval-cache"
    assert parsed["alt_text"]


def test_voice_samples_cleared_zero_score_bluesky_entries():
    samples = (ROOT / "references" / "voice-samples.md").read_text(encoding="utf-8")
    assert "## Winning Samples" in samples
    assert "<!-- auto-samples-start -->" in samples


def test_publish_now_forwards_reply_text_and_alt_text(tmp_path, monkeypatch):
    draft_file = tmp_path / "draft.json"
    draft_payload = {
        "slots": [
            {
                "slot": "13:00",
                "x": {
                    "enabled": True,
                    "text": "Cut CDP memory by 68% across 12 workers.\n\nReused one persistent browser context.\n\nHow are you tuning browser memory?",
                    "reply_text": "Repo: https://github.com/acme/cdp-queue",
                    "media": [],
                },
                "bluesky": {
                    "enabled": True,
                    "text": "Shipped an idempotent CDP publishing pipeline in Python stdlib with zero Playwright bloat and atomic state locks. #BuildInPublic #OpenSource",
                    "alt_text": "Architecture diagram of the CDP publishing pipeline",
                    "media": [],
                },
            }
        ]
    }
    draft_file.write_text(json.dumps(draft_payload), encoding="utf-8")

    captured: dict[str, PublishPayload] = {}

    class DummyAdapter:
        def __init__(self, name: str):
            self._name = name

        @property
        def platform_name(self) -> str:
            return self._name

        @property
        def capabilities(self):
            return MagicMock(max_characters=300)

        def check_session(self):
            return {"ok": True, "handle": "tester"}

    def fake_dispatch(adapter, payload: PublishPayload, timeout: float) -> PublishResult:
        captured[adapter.platform_name] = payload
        return PublishResult(
            platform=adapter.platform_name,
            success=True,
            verified=True,
            url=f"https://example.com/{adapter.platform_name}/1",
        )

    monkeypatch.setattr(publish_now, "check_connectivity", lambda timeout=5.0: True)
    monkeypatch.setattr(publish_now.settings, "get_active_adapters", lambda: [DummyAdapter("x"), DummyAdapter("bluesky")])
    monkeypatch.setattr(publish_now, "_dispatch_worker", fake_dispatch)
    monkeypatch.setattr(publish_now.ledger, "load_state", lambda: {"posts": []})
    monkeypatch.setattr(publish_now.ledger, "is_platform_done", lambda *a, **kw: False)
    monkeypatch.setattr(publish_now.ledger, "get_idempotency_record", lambda *a, **kw: None)
    monkeypatch.setattr(publish_now.ledger, "reserve_idempotency", lambda *a, **kw: True)
    monkeypatch.setattr(publish_now.ledger, "record_platform_status", lambda *a, **kw: None)
    monkeypatch.setattr(
        publish_now.ledger,
        "get_platform_status",
        lambda *a, **kw: {"status": publish_now.ledger.STATUS_PUBLISHED_VERIFIED, "verified": True},
    )
    monkeypatch.setattr(publish_now.validator, "validate_draft_guardrails", lambda *a, **kw: (True, []))
    monkeypatch.setattr(publish_now.notify_webhook, "dispatch_summary_card", lambda *a, **kw: None)
    monkeypatch.setattr("scripts.browser.alive", lambda: True)

    rc = publish_now.main(["--draft", str(draft_file), "--slot", "13:00", "--allow-text-only"])
    assert rc == 0
    assert captured["x"].extra_metadata.get("reply_text") == "Repo: https://github.com/acme/cdp-queue"
    assert captured["bluesky"].extra_metadata.get("alt_text") == "Architecture diagram of the CDP publishing pipeline"


def test_bluesky_adapter_uses_extra_metadata_alt_text(tmp_path):
    img = tmp_path / "card.png"
    img.write_bytes(b"\x89PNG\r\n\x1a\n" + b"0" * 100)

    adapter = BlueskyAdapter(identifier="user.bsky.social", app_password="secret")
    adapter._session_cache = {"accessJwt": "tok", "did": "did:plc:123", "handle": "user.bsky.social"}

    sent_records: list[dict] = []

    def fake_request(endpoint, data=None, headers=None, method="POST"):
        if endpoint == "com.atproto.repo.uploadBlob":
            return {"blob": {"$type": "blob", "ref": {"$link": "bafy123"}}}
        if endpoint == "com.atproto.repo.createRecord":
            sent_records.append(json.loads(data.decode("utf-8")))
            return {"uri": "at://did:plc:123/app.bsky.feed.post/abc", "cid": "cid123"}
        return {}

    with patch.object(adapter, "_request", side_effect=fake_request), \
         patch.object(adapter, "verify", return_value=True):
        res = adapter.publish(
            PublishPayload(
                text="Shipped CDP queue #BuildInPublic",
                media_paths=[img],
                extra_metadata={"alt_text": "Diagram of CDP queue architecture"},
            )
        )

    assert res.success is True
    assert res.verified is True
    assert sent_records[0]["record"]["embed"]["images"][0]["alt"] == "Diagram of CDP queue architecture"


def test_x_adapter_reply_failure_keeps_main_post_verified(caplog):
    adapter = XAdapter(port=9444)
    payload = PublishPayload(
        text="Cut CDP memory by 68%.",
        extra_metadata={"reply_text": "Repo: https://github.com/acme/cdp-queue"},
    )

    with patch("adapters.x.browser.ensure_chrome"), \
         patch("adapters.x.post.do_post", new=AsyncMock(return_value={
             "posted": True,
             "verified": True,
             "toast_sent": True,
             "tweet_url": "https://x.com/user/status/12345",
         })), \
         patch.object(adapter, "_async_post_reply", new=AsyncMock(side_effect=RuntimeError("reply box missing"))):
        res = adapter.publish(payload)

    assert res.success is True
    assert res.verified is True
    assert res.url == "https://x.com/user/status/12345"
    assert res.raw_response.get("reply_posted") is False


@pytest.mark.asyncio
async def test_linkedin_adapter_first_comment_failure_keeps_main_post_verified():
    adapter = LinkedInAdapter(port=9444)
    fake_page = MagicMock()
    fake_page.send = AsyncMock(return_value={})
    fake_page.__aexit__ = AsyncMock(return_value=None)

    async def fake_eval(js: str):
        if "post_btn" in js or "Share" in js or "Post" in js:
            return json.dumps({"clicked": True})
        if "toast" in js.lower() or "activity" in js.lower():
            return "https://www.linkedin.com/feed/update/urn:li:activity:999999999/"
        return ""

    fake_page.eval = AsyncMock(side_effect=fake_eval)

    with patch.object(adapter, "_check_rate_limit", return_value=(True, "ok")), \
         patch("adapters.linkedin.browser.ensure_chrome"), \
         patch("adapters.linkedin.browser.settle_page", new=AsyncMock()), \
         patch.object(adapter, "_open_stealth", new=AsyncMock(return_value=fake_page)), \
         patch.object(adapter, "_trigger_composer", new=AsyncMock(return_value={"result": "clicked"})), \
         patch.object(adapter, "_wait_for_composer_editor", new=AsyncMock(return_value="focused")), \
         patch.object(adapter, "_async_post_first_comment", new=AsyncMock(side_effect=RuntimeError("comment failed"))):
        res = await adapter._async_publish(
            PublishPayload(
                text="Production teardown of our CDP pipeline.",
                extra_metadata={"reply_text": "Repo: https://github.com/acme/cdp-queue"},
            )
        )

    assert res.success is True
    assert res.verified is True
    assert "urn:li:activity:999999999" in (res.url or "")
    assert res.raw_response.get("reply_posted") is False


@pytest.mark.asyncio
async def test_threads_adapter_reply_failure_keeps_main_post_verified():
    adapter = ThreadsAdapter(port=9444)
    fake_page = MagicMock()
    fake_page.send = AsyncMock(return_value={})
    fake_page.__aexit__ = AsyncMock(return_value=None)

    eval_calls = {"n": 0}

    async def fake_eval(js: str):
        eval_calls["n"] += 1
        if "loading" in js and "button" in js:
            return json.dumps({"loading": False, "button": True})
        if "already_open" in js:
            return "clicked"
        if "no_editor" in js and "coords" in js:
            return json.dumps({"status": "focused", "coords": {"x": 10, "y": 10}})
        if "post_btn_not_found" in js:
            return json.dumps({"clicked": True})
        if "editor_open" in js:
            return json.dumps({"editor_open": False, "posted": True})
        return ""

    fake_page.eval = AsyncMock(side_effect=fake_eval)

    with patch("adapters.threads.browser.ensure_chrome"), \
         patch("adapters.threads.browser.settle_page", new=AsyncMock()), \
         patch.object(adapter, "_open_stealth", new=AsyncMock(return_value=fake_page)), \
         patch.object(adapter, "_poll_for_permalink", new=AsyncMock(return_value="https://www.threads.net/@user/post/ABC123")), \
         patch.object(adapter, "_async_post_reply", new=AsyncMock(side_effect=RuntimeError("reply failed"))):
        res = await adapter._async_publish(
            PublishPayload(
                text="Chased a ProseMirror hydration bug for 4 hours.",
                extra_metadata={"reply_text": "Repo: https://github.com/acme/cdp-queue"},
            )
        )

    assert res.success is True
    assert res.verified is True
    assert res.url == "https://www.threads.net/@user/post/ABC123"
    assert res.raw_response.get("reply_posted") is False


def test_load_recent_topic_fingerprints_and_filter_unseen(tmp_path):
    from datetime import datetime, timezone
    from scripts import generate

    today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "posts": [
                    {
                        "date": today,
                        "text": "Static image models give you locked pixels you cannot touch.",
                        "url": "https://example.com/svg-post",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    (drafts_dir / f"{today}_live.json").write_text(
        json.dumps({"headline": "Some older draft", "topic": {"repo_url": "https://github.com/acme/already-posted"}}),
        encoding="utf-8",
    )

    fps = generate.load_recent_topic_fingerprints(days=7, state_path=state_file, drafts_dir=drafts_dir)
    items = [
        {"title": "Static image models give you locked pixels you cannot touch.", "url": "https://other.com/1"},
        {"title": "Brand new repo", "repo_url": "https://github.com/acme/already-posted"},
        {"title": "Fresh unseen automation workflow", "url": "https://example.com/fresh"},
    ]
    filtered = generate.filter_unseen_items(items, fps)
    assert len(filtered) == 1
    assert filtered[0]["title"] == "Fresh unseen automation workflow"


def test_14_day_topic_dedup_blocks_repo_slug_and_no_fallback(tmp_path):
    from datetime import datetime, timedelta, timezone
    from scripts import generate

    now = datetime.now(timezone.utc)
    ten_days_ago = (now - timedelta(days=10)).strftime("%Y-%m-%d")
    twenty_days_ago = (now - timedelta(days=20)).strftime("%Y-%m-%d")

    state_file = tmp_path / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "posts": [
                    {
                        "date": ten_days_ago,
                        "headline": "BaaRai/ARTEX: Autonomous routing",
                        "repo_url": "https://github.com/BaaRai/ARTEX",
                    },
                    {
                        "date": twenty_days_ago,
                        "headline": "Old expired topic from twenty days ago",
                        "url": "https://example.com/old-topic",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )
    drafts_dir = tmp_path / "drafts"
    drafts_dir.mkdir()
    (drafts_dir / f"{ten_days_ago}.json").write_text(
        json.dumps(
            {
                "date": ten_days_ago,
                "slots": [
                    {
                        "slot": "13:00",
                        "headline": "Inside Lovable: Engineering the $13B Vibe Coding Machine",
                        "text": "X copy",
                        "reply_text": "Source: https://example.com/lovable-deep-dive",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    fps = generate.load_recent_topic_fingerprints(days=14, state_path=state_file, drafts_dir=drafts_dir)
    # Matching by repo slug even with different title/URL format, and matching 10-day-old draft slot
    seen_items = [
        {"title": "Star BaaRai / ARTEX", "url": "https://news.ycombinator.com/item?id=999"},
        {"title": "Different title", "url": "https://example.com/lovable-deep-dive"},
    ]
    assert generate.filter_unseen_items(seen_items, fps) == []

    # 20-day-old topic is outside the 14-day window and allowed again
    expired_item = [{"title": "Old expired topic from twenty days ago", "url": "https://example.com/old-topic"}]
    assert len(generate.filter_unseen_items(expired_item, fps)) == 1


def test_boilerplate_sanitizer_and_validator_rejection():
    from scripts import llm, validator

    dirty = (
        "Skip to content\n"
        "Star BaaRai / ARTEX 1.4k\n"
        "[![Build](https://img.shields.io/badge/build-passing-green)](https://example.com)\n"
        "## Features\n"
        "Built a fast Twilio + n8n voice agent router 🚀🔥"
    )
    cleaned = llm.sanitize_scrape_boilerplate(dirty)
    assert "Star BaaRai" not in cleaned
    assert "Skip to content" not in cleaned
    assert "##" not in cleaned
    assert "🚀" not in cleaned
    assert "Twilio + n8n voice agent router" in cleaned

    score, violations = validator.score_humanity(
        "Star BaaRai / ARTEX is great. Short line.",
        platform="x",
    )
    assert score < 70
    assert any("boilerplate" in v.lower() for v in violations)

    ok, errors = validator.validate_draft_guardrails(
        "## Features\nStar BaaRai / ARTEX cuts latency by 40ms. Short.",
        cfg={"humanity_gate": False},
        platform="x",
        raise_on_error=False,
        check_measured=False,
    )
    assert ok is False
    assert any("boilerplate" in e.lower() for e in errors)


def test_link_in_reply_placement_and_build_in_public_prompt():
    from scripts import llm

    prompt = llm.build_system_prompt()
    assert "Day X" in prompt
    assert "Insight #N" in prompt
    assert "180-260" in prompt
    assert "choice question" in prompt

    raw_json = json.dumps(
        {
            "headline": "Twilio Voice AI latency drop",
            "body": "Cut Twilio + n8n voice turn latency from 920ms to 380ms in production.",
            "points": ["Streaming STT saved 540ms", "20ms audio frame buffer"],
            "takeaway": "Measure p95 turn latency before scaling agents.",
            "category": "TECH INSIGHT",
            "x": (
                "Day 12 of Voice AI in prod: streaming STT cut Twilio turn latency from 920ms to 380ms.\n\n"
                "See https://github.com/acme/voice-router\n\n"
                "Where does your p95 latency spike?"
            ),
            "linkedin": (
                "Day 12 of shipping Voice AI agents on Twilio and n8n.\n\n"
                "We cut turn latency from 920ms to 380ms by streaming STT.\n\n"
                "Full repo: https://github.com/acme/voice-router\n\n"
                "Which do you optimize first: STT streaming or LLM token speed?\n\n"
                "#VoiceAI #Twilio #n8n"
            ) + (" " * 260),
            "threads": (
                "Insight #4: most Voice AI latency is audio buffering, not the LLM. "
                "Cut our Twilio + n8n pipeline from 920ms to 380ms without swapping models. "
                "Check https://github.com/acme/voice-router — do you buffer or stream?"
            ),
            "bluesky": (
                "Cut Twilio + n8n Voice AI turn latency from 920ms to 380ms by streaming STT "
                "instead of waiting for end-of-utterance. #BuildInPublic #OpenSource"
            ),
        }
    )

    parsed = llm.parse_llm_json(raw_json)
    assert "https://" not in parsed["x"]
    assert "https://" not in parsed["linkedin"]
    assert "https://" not in parsed["threads"]
    assert "https://github.com/acme/voice-router" in parsed["reply_text"]


