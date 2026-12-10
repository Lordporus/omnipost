"""Tests for config schema, silent Windows scheduler, and CLI pillar/visual wiring."""
from __future__ import annotations

import json
import sys
import types
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

from omnipost.cli import _cmd_post, _resolve_slot_pillars, _select_pillar_candidates, build_parser


EXPECTED_SLOTS = ["13:00", "17:00", "21:30"]
EXPECTED_SUBREDDITS = [
    "n8n",
    "selfhosted",
    "SideProject",
    "Entrepreneur",
    "LocalLLaMA",
    "ExperiencedDevs",
    "ChatGPTCoding",
    "programming",
]
EXPECTED_X_QUERIES = [
    "AI automation workflow",
    "open source AI agent",
    "self hosted AI",
]
EXPECTED_VOICE_TONE = (
    "receipts-first, builder-practical, conversational, ends with an open reply question"
)
EXPECTED_MEDIA = {
    "required": False,
    "linkedin": "carousel",
    "infocard_platforms": ["x", "threads", "bluesky"],
}
EXPECTED_PILLAR_ROTATION = {
    "13:00": "github_repo",
    "17:00": ["roi_case_study", "prod_fix"],
    "21:30": "workflow_diagram",
}


@pytest.mark.parametrize("filename", ["config.json", "config.example.json"])
def test_config_files_match_schedule_and_media_contract(filename: str) -> None:
    cfg_path = ROOT / filename
    assert cfg_path.exists(), f"{filename} is missing"
    data = json.loads(cfg_path.read_text(encoding="utf-8"))

    assert data["slots"] == EXPECTED_SLOTS
    assert data["jitter_minutes"] == 30
    assert data["min_gap_hours"] == 3
    assert data["subreddits"] == EXPECTED_SUBREDDITS
    assert data["x_queries"] == EXPECTED_X_QUERIES
    assert data["voice_tone"] == EXPECTED_VOICE_TONE
    assert data["media"] == EXPECTED_MEDIA
    assert data["pillar_rotation"] == EXPECTED_PILLAR_ROTATION


def test_config_credentials_preserved_and_example_sanitized() -> None:
    example_cfg = json.loads((ROOT / "config.example.json").read_text(encoding="utf-8"))
    assert example_cfg["handle"] == "yourhandle_without_the_at"
    assert "app_password" not in example_cfg["platforms"]["bluesky"]

    cfg_path = ROOT / "config.json"
    if cfg_path.exists():
        live_cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
        # In CI, config.json is copied from config.example.json; only check live
        # credentials when a customized local config.json is present.
        if live_cfg != example_cfg:
            assert live_cfg["handle"] == "Lordporus"
            assert live_cfg["platforms"]["bluesky"]["app_password"]


def test_setup_scheduler_ps1_silent_pythonw_and_no_wake() -> None:
    ps1_text = (ROOT / "scripts" / "setup_scheduler.ps1").read_text(encoding="utf-8")
    assert "pythonw.exe" in ps1_text
    for slot in EXPECTED_SLOTS:
        assert slot in ps1_text
    assert "WakeToRun = $false" in ps1_text
    assert "StartWhenAvailable = $false" in ps1_text


def test_pillar_resolution_and_candidate_fallback() -> None:
    cfg = {"pillar_rotation": EXPECTED_PILLAR_ROTATION}
    assert _resolve_slot_pillars(cfg, "13:00") == ["github_repo"]
    assert _resolve_slot_pillars(cfg, "17:00") == ["roi_case_study", "prod_fix"]
    assert _resolve_slot_pillars(cfg, "21:30") == ["workflow_diagram"]
    assert _resolve_slot_pillars(cfg, None) == []

    items = [
        {"title": "Repo A", "pillar": "github_repo", "repo_url": "https://github.com/a/b"},
        {"title": "ROI B", "pillar": "roi_case_study"},
    ]
    assert _select_pillar_candidates(items, ["github_repo"]) == [items[0]]
    assert _select_pillar_candidates(items, ["roi_case_study", "prod_fix"]) == [items[1]]
    # Graceful fallback when no item matches target pillar
    assert _select_pillar_candidates(items, ["workflow_diagram"]) == items


def _make_base_cfg() -> dict:
    return {
        "handle": "Lordporus",
        "media": EXPECTED_MEDIA,
        "pillar_rotation": EXPECTED_PILLAR_ROTATION,
    }


def test_cmd_post_github_repo_attaches_screenshot_carousel_and_reply_text(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(["post", "--slot", "13:00"])

    repo_url = "https://github.com/acme/agent-router"
    shot_file = tmp_path / "repo_preview.png"
    shot_file.write_bytes(b"PNG")
    pdf_file = tmp_path / "carousel.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    swipe_items = [
        {
            "title": "Acme Agent Router",
            "url": repo_url,
            "repo_url": repo_url,
            "pillar": "github_repo",
            "score": 400,
        }
    ]
    topic_data = {
        "headline": "Acme Agent Router cuts LLM latency by 40%",
        "category": "GITHUB REPO",
        "pillar": "github_repo",
        "repo_url": repo_url,
        "source_url": repo_url,
        "body": "Deterministic routing in under 200 lines of Python.",
        "points": ["Zero external broker", "Typed state machine", "Sub-10ms overhead"],
        "takeaway": "Small deterministic routers beat bloated agent frameworks.",
    }

    fake_github_capture = types.ModuleType("scripts.github_capture")
    fake_github_capture.capture_repo_screenshot = MagicMock(return_value=shot_file)

    draft_dir = tmp_path / "drafts"
    with (
        patch("omnipost.cli.ROOT", tmp_path),
        patch("scripts.settings.load", return_value=_make_base_cfg()),
        patch("scripts.browser_daemon.ensure_browser_running", return_value=True),
        patch("scripts.llm.load_voice_profile", return_value=""),
        patch("scripts.generate.load_daily_swipe", return_value=swipe_items),
        patch("scripts.generate.generate_topic_from_items", return_value=topic_data),
        patch("scripts.validator.score_humanity", return_value=(90, [])),
        patch("scripts.publish_now.main_with_args", return_value=0) as mock_pub,
        patch("render.carousel.generate_standard_slides", return_value=[{"type": "hero", "title": "T"}]),
        patch("render.carousel.create_carousel_pdf", return_value=pdf_file) as mock_pdf,
        patch.dict(sys.modules, {"scripts.github_capture": fake_github_capture}),
    ):
        rc = _cmd_post(args)

    assert rc == 0
    fake_github_capture.capture_repo_screenshot.assert_called_once_with(repo_url)
    mock_pdf.assert_called_once()
    mock_pub.assert_called_once()

    draft_files = list(draft_dir.glob("*_live.json"))
    assert len(draft_files) == 1
    payload = json.loads(draft_files[0].read_text(encoding="utf-8"))

    for plat in ("x", "threads", "bluesky"):
        assert payload["platforms"][plat]["media"] == [str(shot_file)]
    assert payload["platforms"]["linkedin"]["media"] == [str(pdf_file)]
    assert payload["platforms"]["linkedin"]["media_type"] == "carousel"
    for plat in ("x", "linkedin", "threads"):
        assert payload["platforms"][plat]["reply_text"] == f"Repo: {repo_url}"
    assert payload["platforms"]["bluesky"]["alt_text"]


def test_cmd_post_non_repo_pillar_generates_infocard_and_carousel(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(["post", "--slot", "21:30", "--dry-run"])

    card_file = tmp_path / "card.png"
    card_file.write_bytes(b"PNG")
    pdf_file = tmp_path / "carousel.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    swipe_items = [
        {
            "title": "Event-driven retry workflow",
            "url": "https://example.com/workflow",
            "pillar": "workflow_diagram",
            "score": 320,
        }
    ]
    topic_data = {
        "headline": "Idempotent Retry Queues Without Deadlocks",
        "category": "WORKFLOW DIAGRAM",
        "pillar": "workflow_diagram",
        "source_url": "https://example.com/workflow",
        "body": (
            "Use bounded exponential backoff with explicit state transitions so worker fleets never spin on poisoned payloads. "
            "Pair atomic claim leases with deterministic dead-letter routing to keep queue depth predictable under load."
        ),
        "points": [
            "Enforce atomic claim locks with strict lease expiry.",
            "Quarantine repeated failures into a dead-letter queue.",
            "Persist a replayable state ledger for safe recovery.",
        ],
        "takeaway": "Every retry loop needs a terminal state and explicit ownership.",
    }

    with (
        patch("omnipost.cli.ROOT", tmp_path),
        patch("scripts.settings.load", return_value=_make_base_cfg()),
        patch("scripts.llm.load_voice_profile", return_value=""),
        patch("scripts.generate.load_daily_swipe", return_value=swipe_items),
        patch("scripts.generate.generate_topic_from_items", return_value=topic_data),
        patch("scripts.validator.score_humanity", return_value=(88, [])),
        patch("render.cards.generate_topic_cards", side_effect=RuntimeError("cdp unavailable")) as mock_cards,
        patch("render.infocard.create_infocard", return_value=card_file) as mock_card,
        patch("render.carousel.generate_standard_slides", return_value=[{"type": "hero", "title": "T"}]),
        patch("render.carousel.create_carousel_pdf", return_value=pdf_file) as mock_pdf,
    ):
        rc = _cmd_post(args)

    assert rc == 0
    mock_cards.assert_called_once()
    mock_card.assert_called_once()
    mock_pdf.assert_called_once()

    draft_files = list((tmp_path / "drafts").glob("*_live.json"))
    assert len(draft_files) == 1
    payload = json.loads(draft_files[0].read_text(encoding="utf-8"))

    for plat in ("x", "threads", "bluesky"):
        assert payload["platforms"][plat]["media"] == [str(card_file)]
    assert payload["platforms"]["linkedin"]["media"] == [str(pdf_file)]
    assert payload["platforms"]["linkedin"]["media_type"] == "carousel"
    assert payload["platforms"]["bluesky"]["alt_text"]
    assert "reply_text" not in payload["platforms"]["x"]


def test_cmd_post_non_repo_pillar_attaches_multi_cards_and_carousel(tmp_path: Path) -> None:
    parser = build_parser()
    args = parser.parse_args(["post", "--slot", "21:30", "--dry-run"])

    card_files = []
    for i in range(1, 6):
        cf = tmp_path / f"card_{i}.png"
        cf.write_bytes(b"PNG")
        card_files.append(cf)
    pdf_file = tmp_path / "carousel.pdf"
    pdf_file.write_bytes(b"%PDF-1.4")

    swipe_items = [
        {
            "title": "Event-driven retry workflow",
            "url": "https://example.com/workflow",
            "pillar": "workflow_diagram",
            "score": 320,
        }
    ]
    topic_data = {
        "headline": "Idempotent Retry Queues Without Deadlocks",
        "category": "WORKFLOW DIAGRAM",
        "pillar": "workflow_diagram",
        "source_url": "https://example.com/workflow",
        "body": (
            "Use bounded exponential backoff with explicit state transitions so worker fleets never spin on poisoned payloads. "
            "Pair atomic claim leases with deterministic dead-letter routing to keep queue depth predictable under load."
        ),
        "points": [
            "Enforce atomic claim locks with strict lease expiry.",
            "Quarantine repeated failures into a dead-letter queue.",
            "Persist a replayable state ledger for safe recovery.",
        ],
        "takeaway": "Every retry loop needs a terminal state and explicit ownership.",
    }

    with (
        patch("omnipost.cli.ROOT", tmp_path),
        patch("scripts.settings.load", return_value=_make_base_cfg()),
        patch("scripts.llm.load_voice_profile", return_value=""),
        patch("scripts.generate.load_daily_swipe", return_value=swipe_items),
        patch("scripts.generate.generate_topic_from_items", return_value=topic_data),
        patch("scripts.validator.score_humanity", return_value=(88, [])),
        patch("render.cards.generate_topic_cards", return_value=card_files) as mock_cards,
        patch("render.infocard.create_infocard") as mock_card,
        patch("render.carousel.generate_standard_slides", return_value=[{"type": "hero", "title": "T"}]),
        patch("render.carousel.create_carousel_pdf", return_value=pdf_file) as mock_pdf,
    ):
        rc = _cmd_post(args)

    assert rc == 0
    mock_cards.assert_called_once()
    assert mock_cards.call_args.kwargs["out_dir"].parent == tmp_path / "scratch" / "cards"
    assert "author" in mock_cards.call_args.kwargs
    mock_card.assert_not_called()
    mock_pdf.assert_called_once()

    draft_files = list((tmp_path / "drafts").glob("*_live.json"))
    assert len(draft_files) == 1
    payload = json.loads(draft_files[0].read_text(encoding="utf-8"))

    expected_media = [str(p) for p in card_files[:4]]
    for plat in ("x", "threads", "bluesky"):
        assert payload["platforms"][plat]["media"] == expected_media
    assert payload["platforms"]["linkedin"]["media"] == [str(pdf_file)]
    assert payload["platforms"]["linkedin"]["media_type"] == "carousel"
    assert payload["platforms"]["bluesky"]["alt_text"]
    assert "reply_text" not in payload["platforms"]["x"]


def test_generate_topic_cards_creates_missing_out_dir(tmp_path: Path) -> None:
    from render import cards

    missing_dir = tmp_path / "nested" / "cards_out"
    assert not missing_dir.exists()

    topic_data = {
        "headline": "Idempotent Retry Queues Without Deadlocks",
        "category": "WORKFLOW DIAGRAM",
        "body": "Bounded exponential backoff keeps worker fleets predictable under load.",
        "points": [
            "Enforce atomic claim locks with strict lease expiry.",
            "Quarantine repeated failures into a dead-letter queue.",
            "Persist a replayable state ledger for safe recovery.",
        ],
        "takeaway": "Every retry loop needs a terminal state.",
    }

    async def fake_capture(card_html: str, out_path: Path, port: int = 9444, scale: float = 1.0) -> bool:
        out_path.write_bytes(b"\x89PNG\r\n\x1a\nFAKE")
        return True

    with (
        patch("render.cards.browser.ensure_chrome"),
        patch("render.cards._capture_card_png", side_effect=fake_capture),
        patch("scripts.generate.determine_card_count", return_value=3),
    ):
        result = cards.generate_topic_cards(topic_data, out_dir=missing_dir, author="@test • OmniPost")

    assert missing_dir.is_dir()
    assert len(result) == 3
    assert all(isinstance(p, Path) and p.is_file() and p.suffix == ".png" for p in result)
