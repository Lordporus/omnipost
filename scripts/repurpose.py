"""Polymorphic Content Repurposer for OmniPost V2.

Transforms a single research insight/topic into 4 distinct channel formats:
1. X (Twitter): 220-275 weighted chars + punchy bullets + optional 16:9 card
2. Bluesky: 240-295 graphemes + byte-facet friendly URLs
3. LinkedIn: 1,500-2,500 code points + optional 1080x1080 PDF carousel
4. Meta Threads: 250-480 code points (hard ceiling 500) + conversational CTA
"""
from __future__ import annotations

import re
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from render import create_carousel_pdf

try:  # package import (tests, pipeline)
    from scripts.errors import CopyValidationError, MediaContractError, RenderError
    from scripts.platform_limits import (
        LIMITS,
        MAX_HASHTAGS,
        TARGETS,
        count_for,
        fit,
        normalise_hashtags,
        truncate_words,
        validate,
    )
except ImportError:  # direct script execution
    from errors import CopyValidationError, MediaContractError, RenderError
    from platform_limits import (
        LIMITS,
        MAX_HASHTAGS,
        TARGETS,
        count_for,
        fit,
        normalise_hashtags,
        truncate_words,
        validate,
    )

# Deterministic fallback tags, used when the model gives none or when the
# config asks for the category source. Entity-specific tags always win.
CATEGORY_HASHTAGS: dict[str, list[str]] = {
    "AI ARCHITECTURE": ["AI", "SystemDesign", "Architecture"],
    "TECH INSIGHT": ["Engineering", "Tech"],
    "AI UPDATE": ["AI", "MachineLearning"],
}
DEFAULT_HASHTAGS: list[str] = ["AI", "Engineering"]

_URL_RE = re.compile(r"https?://[^\s<>\"'()]+")

_REPLY_QUESTIONS: dict[str, str] = {
    "github_repo": "How would you wire this into your current stack?",
    "roi_case_study": "Which cost or latency bottleneck is hitting your prod runs hardest right now?",
    "prod_fix": "Which edge case broke your last production deploy?",
    "workflow_diagram": "Where does this pipeline shape break down in your setup?",
}
_DEFAULT_REPLY_QUESTION = "How are you handling this tradeoff in your own stack?"


def strip_external_urls(text: str) -> str:
    """Remove external http(s) URLs from main post copy while keeping paragraph breaks."""
    raw = str(text or "")
    if not _URL_RE.search(raw):
        return raw.strip()
    # Remove optional "Repo: <url>" / "Source: <url>" / "(<url>)" wrappers first.
    cleaned = re.sub(
        r"(?i)\b(?:repo|source|link|url)\s*:\s*https?://[^\s<>\"'()]+",
        "",
        raw,
    )
    cleaned = re.sub(r"\(\s*https?://[^\s<>\"'()]+\s*\)", "", cleaned)
    cleaned = _URL_RE.sub("", cleaned)
    lines = [re.sub(r"[ \t]{2,}", " ", line).strip(" \t") for line in cleaned.splitlines()]
    # Collapse runs of 3+ empty lines to a single blank line
    out_lines: list[str] = []
    blank_run = 0
    for line in lines:
        if not line:
            blank_run += 1
            if blank_run <= 1 and out_lines:
                out_lines.append("")
        else:
            blank_run = 0
            out_lines.append(line)
    return "\n".join(out_lines).strip()


def extract_reply_text(
    topic_data: dict[str, Any] | None,
    raw_texts: list[str] | None = None,
) -> str:
    """Build Reply #1 / First Comment text from explicit reply_text or repo/source URLs."""
    data = topic_data or {}
    explicit = str(data.get("reply_text") or "").strip()
    if explicit:
        return explicit

    candidate_url = ""
    for key in ("repo_url", "url", "source_url", "link"):
        val = str(data.get(key) or "").strip()
        if val and _URL_RE.match(val):
            candidate_url = val
            break

    if not candidate_url and raw_texts:
        for txt in raw_texts:
            m = _URL_RE.search(str(txt or ""))
            if m:
                candidate_url = m.group(0).rstrip(".,!?:;")
                break

    if not candidate_url:
        return ""
    lowered = candidate_url.lower()
    if "github.com" in lowered or "gitlab.com" in lowered:
        return f"Repo: {candidate_url}"
    return f"Source: {candidate_url}"


def build_alt_text(topic_data: dict[str, Any] | None) -> str:
    """Generate concise descriptive alt text for attached media cards."""
    data = topic_data or {}
    explicit = str(data.get("alt_text") or "").strip()
    if explicit:
        return explicit[:250].strip()

    headline = str(data.get("headline") or "Engineering workflow").strip()
    category = str(data.get("category") or "TECH INSIGHT").strip()
    points = [str(p).strip() for p in (data.get("points") or []) if str(p).strip()]
    detail = f": {points[0]}" if points else ""
    alt = f"Architecture breakdown card for {headline} ({category}){detail}"
    if len(alt) <= 250:
        return alt
    return alt[:247].rsplit(" ", 1)[0].rstrip(" ,;:-") + "..."


def _reply_question_for(pillar: str | None = None) -> str:
    key = str(pillar or "").strip().lower()
    return _REPLY_QUESTIONS.get(key, _DEFAULT_REPLY_QUESTION)


def ensure_reply_question(
    text: str,
    platform: str,
    pillar: str | None = None,
) -> str:
    """Ensure X/Threads copy ends with an open-ended technical reply question."""
    clean = str(text or "").strip()
    if not clean:
        return clean
    last_para = clean.split("\n\n")[-1].strip()
    if last_para.endswith("?"):
        return clean

    question = _reply_question_for(pillar)
    limit = LIMITS[platform]["max"]
    suffix = f"\n\n{question}"
    candidate = f"{clean}{suffix}"
    if count_for(platform, candidate) <= limit:
        return candidate

    budget = limit - count_for(platform, suffix)
    if budget >= 40:
        trimmed = truncate_words(clean, budget, platform, ellipsis=".")
        return f"{trimmed}{suffix}".strip()
    return clean


def hashtag_source(slot: str | None = None) -> str:
    """Which tag source the config asks for this slot: llm or category."""
    source = "auto"
    try:
        from scripts import settings

        source = str(((settings.load().get("hashtags") or {}).get("source")) or "auto")
    except Exception:
        pass
    source = source.strip().lower()
    if source != "auto":
        return source
    try:
        hour = int(str(slot or "0").split(":")[0])
    except ValueError:
        hour = 0
    return "llm" if hour % 2 == 0 else "category"


def hashtags_for(
    topic_data: dict[str, Any], platform: str, slot: str | None = None
) -> tuple[list[str], str]:
    """Resolve this post's tags from the configured source.

    Returns ``(tags, source_used)``. ``source_used`` is what actually produced
    the tags, so the A/B ledger never credits the model for a category fallback.

    ``llm``      use the model's tags, falling back to the category map
    ``category`` always use the category map
    ``auto``     alternate by slot hour so both sources get measured
    """
    if MAX_HASHTAGS.get(platform, 0) <= 0:
        return [], "none"

    source = hashtag_source(slot)

    if source == "llm":
        provided = (topic_data or {}).get("hashtags") or {}
        if isinstance(provided, dict):
            provided = provided.get(platform) or []
        tags = normalise_hashtags(provided, platform)
        if tags:
            return tags, "llm"

    category = str((topic_data or {}).get("category") or "").upper()
    pillar = str((topic_data or {}).get("pillar") or "").strip().lower()
    if platform == "bluesky" and pillar:
        base_tags = list(CATEGORY_HASHTAGS.get(category, DEFAULT_HASHTAGS))
        preferred = ["BuildInPublic", "OpenSource"] if pillar in ("github_repo", "workflow_diagram") else ["BuildInPublic", *base_tags]
        tags = normalise_hashtags(preferred, platform)
        return tags, "category"
    tags = normalise_hashtags(CATEGORY_HASHTAGS.get(category, DEFAULT_HASHTAGS), platform)
    return tags, "category"


def with_hashtags(platform: str, text: str, tags: list[str]) -> str:
    """Append tags at the end, fitting the body first so a tag is never cut."""
    clean = normalise_hashtags(tags, platform)
    if not clean:
        return text
    existing_lower = text.lower()
    clean = [t for t in clean if t.lower() not in existing_lower]
    if not clean:
        return text
    block = " ".join(clean)
    separator = "\n\n"
    budget = LIMITS[platform]["max"] - count_for(platform, separator + block)
    if budget < LIMITS[platform]["min"]:
        return text
    body = text if count_for(platform, text) <= budget else truncate_words(
        text, budget, platform
    )
    # The budget keeps the result under max; the platform minimum stays the
    # pipeline's job, so a word-boundary cut here cannot hard-fail a post.
    return f"{body}{separator}{block}".strip()


def format_x(
    headline: str,
    points: list[str],
    body: str = "",
    takeaway: str = "",
    pillar: str | None = None,
) -> str:
    """Format for X: 220-275 weighted characters in a 3-beat narrative.

    Beat 1: Hook / Core thesis
    Beat 2: Architectural friction / Receipts
    Beat 3: Open-ended technical reply question
    No bullets (•), no external URLs, separated by blank lines.
    """
    clean_hl = strip_external_urls(str(headline or "").strip())
    clean_body = strip_external_urls(str(body or "").strip())
    clean_tk = strip_external_urls(str(takeaway or "").strip())
    raw_points = [
        strip_external_urls(re.sub(r"^[\s•\-*▸\d.)]+", "", str(p)).strip())
        for p in points
        if str(p).strip()
    ]
    raw_points = [p for p in raw_points if p]

    beat1 = clean_hl
    if clean_body or clean_tk:
        beat2 = clean_body or (raw_points[0] if raw_points else "")
        beat3 = clean_tk if clean_tk.endswith("?") else _reply_question_for(pillar)
        beats = [b for b in (beat1, beat2, beat3) if b]
    else:
        core_points = raw_points[:2] if len(raw_points) >= 2 else raw_points[:1]
        if core_points and core_points[-1].endswith("?"):
            beats = [b for b in (beat1, *core_points) if b]
        elif raw_points:
            beats = [b for b in (beat1, *core_points, _reply_question_for(pillar)) if b]
        else:
            beats = [b for b in (beat1,) if b]
    text = "\n\n".join(beats).strip()
    if raw_points or clean_body or clean_tk:
        text = ensure_reply_question(text, "x", pillar=pillar)
    return fit("x", text)


def format_bluesky(
    headline: str,
    points: list[str],
    body: str = "",
    takeaway: str = "",
) -> str:
    """Format for Bluesky: 240-295 graphemes in a 3-beat natural narrative."""
    clean_hl = str(headline or "").strip()
    clean_body = str(body or "").strip()
    clean_tk = str(takeaway or "").strip()
    raw_points = [
        re.sub(r"^[\s•\-*▸\d.)]+", "", str(p)).strip()
        for p in points
        if str(p).strip()
    ]

    beat1 = clean_hl
    if clean_body or clean_tk:
        beat2 = clean_body or (raw_points[0] if raw_points else "")
        beat3 = clean_tk or (raw_points[-1] if len(raw_points) > 1 else "")
        beats = [b for b in (beat1, beat2, beat3) if b]
    else:
        beats = [b for b in (beat1, *raw_points[:3]) if b]
    text = "\n\n".join(beats).strip()
    return fit("bluesky", text)


def _is_similar(a: str, b: str, threshold: float = 0.6) -> bool:
    """Measure word-overlap similarity between two sentences."""
    words_a = set(re.findall(r"\w+", (a or "").lower()))
    words_b = set(re.findall(r"\w+", (b or "").lower()))
    if not words_a or not words_b:
        return False
    intersection = words_a.intersection(words_b)
    return len(intersection) / min(len(words_a), len(words_b)) >= threshold


def format_linkedin(
    headline: str,
    body: str,
    points: list[str],
    takeaway: str = "",
    media_type: str | None = None,
) -> str:
    """Format for LinkedIn: 700-1,200 char story/teardown copy (500-2500 bounds), zero bullets, no external URLs."""
    clean_hl = strip_external_urls(str(headline or "").strip())
    clean_body = strip_external_urls(str(body or "").strip())
    raw_points = [
        strip_external_urls(re.sub(r"^[\s•\-*▸\d.)]+", "", str(point)).strip())
        for point in points
        if str(point).strip()
    ]
    raw_points = [p for p in raw_points if p]
    # Deduplicate points that mirror body, keeping up to 2 for concise narrative
    clean_points = [p for p in raw_points if not _is_similar(clean_body, p, threshold=0.6)][:2]
    if not clean_points and raw_points:
        clean_points = raw_points[:1]

    clean_tk = strip_external_urls(str(takeaway or "").strip())
    # Deduplicate takeaway if it mirrors last displayed point
    if clean_tk and clean_points and _is_similar(clean_tk, clean_points[-1], threshold=0.6):
        clean_tk = ""

    looks_like_sentence = (
        clean_hl.endswith(("?", "!", "."))
        or clean_hl.lower().startswith(("why ", "how ", "what ", "when ", "where ", "who "))
        or len(clean_hl.split()) >= 7
        or bool(re.search(r"\b(?:is|are|was|were|has|have|can|could|will|would)\b", clean_hl, re.IGNORECASE))
    )
    hook = clean_hl if looks_like_sentence else f"{clean_hl}: the production reality"

    lines = [hook]
    if clean_body:
        lines.extend(["", clean_body])
    if clean_points:
        lines.extend(["", "In production environments:"])
        for point in clean_points[:2]:
            lines.extend(["", point])
    if clean_tk:
        lines.extend(["", f"The takeaway: {clean_tk}"])

    if media_type == "carousel":
        lines.extend(["", "Swipe through the carousel below for the full visual breakdown."])
    elif media_type == "image":
        lines.extend(["", "See the visual breakdown above."])

    lines.extend(["", "#AIArchitecture #SystemDesign #SoftwareEngineering"])
    text = "\n".join(lines).strip()
    if (clean_hl or clean_body) and len(text) < 500:
        extra_beats = [
            "Real-world engineering comes down to predictable state transitions, clear ownership boundaries, and measurable latency under load.",
            "How are you handling reliability, observability, and failure isolation for this pattern in your own stack?",
        ]
        for beat in extra_beats:
            if len(text) >= 500:
                break
            if beat not in text:
                text = f"{text}\n\n{beat}"
    return fit("linkedin", text)


def format_threads(
    headline: str,
    takeaway: str = "",
    body: str = "",
    points: list[str] | None = None,
    pillar: str | None = None,
) -> str:
    """Format for Meta Threads: 250-480 characters in a conversational 3-beat narrative ending with an open-ended reply question."""
    clean_hl = str(headline or "").strip()
    clean_tk = str(takeaway or "").strip()
    clean_body = str(body or "").strip()
    raw_points = [
        re.sub(r"^[\s•\-*▸\d.)]+", "", str(point)).strip()
        for point in (points or [])
        if str(point).strip()
    ]

    # Deduplicate points that mirror body
    clean_points = [p for p in raw_points if not _is_similar(clean_body, p, threshold=0.6)]

    sections = [clean_hl]
    if clean_body:
        sections.append(clean_body)
    elif clean_points:
        sections.append(clean_points[0])

    if clean_tk and not _is_similar(clean_tk, sections[-1], threshold=0.6):
        sections.append(clean_tk)
    elif len(clean_points) > 1 and not _is_similar(clean_points[-1], sections[-1], threshold=0.6):
        sections.append(clean_points[-1])

    full_text = "\n\n".join(section for section in sections if section).strip()
    if clean_body or clean_tk or clean_points:
        full_text = ensure_reply_question(full_text, "threads", pillar=pillar)
    return fit("threads", full_text)


def _calibrated_native_text(platform: str, text: str) -> str:
    """Return native copy only when it already satisfies the platform limits."""
    candidate = str(text or "").strip()
    if not candidate:
        return ""
    try:
        if count_for(platform, candidate) > LIMITS[platform]["max"]:
            candidate = fit(platform, candidate)
        validate(platform, candidate)
        return candidate
    except CopyValidationError:
        return ""


def repurpose_topic(
    topic_data: dict[str, Any],
    date_str: str | None = None,
    generate_media: bool = False,
    author: str = "@Lordporus • OmniPost",
    slot: str | None = None,
) -> dict[str, Any]:
    """Converts topic dict into a polymorphic slot structure.
    
    Args:
        topic_data: Dict containing 'headline', 'body', 'points' (list), and optional 'takeaway'.
        date_str: Target date string (defaults to today).
        generate_media: If True, renders visual assets to disk (defaults to False for pure text).
        author: Attribution handle.
        slot: Specific slot string (e.g. 20:00) for unique asset naming.
        
    Returns:
        Polymorphic slot dictionary ready for drafts/YYYY-MM-DD.json.
    """
    headline = str(topic_data.get("headline") or "Engineering Insight").strip()
    body = str(topic_data.get("body") or "")
    raw_points = topic_data.get("points")
    if isinstance(raw_points, list):
        points = [str(p) for p in raw_points if str(p).strip()]
    elif raw_points:
        points = [str(raw_points).strip()]
    else:
        points = []
    takeaway = str(topic_data.get("takeaway") or "")
    category = str(topic_data.get("category") or "AI ARCHITECTURE")

    platforms = topic_data.get("platforms")
    if not isinstance(platforms, dict):
        platforms = {}

    def native_text(key: str) -> str:
        direct = topic_data.get(key)
        if isinstance(direct, str) and direct.strip():
            return direct.strip()
        value = platforms.get(key)
        if isinstance(value, dict):
            value = value.get("text")
        if isinstance(value, str) and value.strip():
            return value.strip()
        return ""

    carousel = topic_data.get("carousel")
    if not isinstance(carousel, dict):
        carousel = {}
    carousel_slides = carousel.get("slides") if isinstance(carousel.get("slides"), list) else []
    explicit_media_type = str(topic_data.get("media_type") or "").strip().lower()
    requested_carousel = explicit_media_type == "carousel" or (
        explicit_media_type not in ("image", "carousel")
        and generate_media
        and bool(carousel_slides)
    )
    link_media_type = "carousel" if requested_carousel else "image"

    pillar = str(topic_data.get("pillar") or "").strip().lower() or None
    reply_text = extract_reply_text(
        topic_data,
        raw_texts=[native_text("x"), native_text("linkedin"), native_text("threads")],
    )
    alt_text = build_alt_text(topic_data)

    # Calibrated synthesis for each platform. Native copy is preserved only when
    # it already fits the platform contract; otherwise the formatter rebuilds it.
    raw_native_x = native_text("x")
    stripped_native_x = strip_external_urls(raw_native_x)
    x_text = _calibrated_native_text("x", stripped_native_x) or format_x(
        headline, points, body=body, takeaway=takeaway, pillar=pillar
    )
    bsky_text = _calibrated_native_text("bluesky", native_text("bluesky")) or format_bluesky(
        headline, points, body=body, takeaway=takeaway
    )
    raw_native_li = strip_external_urls(native_text("linkedin"))
    link_text = _calibrated_native_text(
        "linkedin", raw_native_li
    ) or format_linkedin(
        headline,
        body,
        points,
        takeaway,
        media_type=link_media_type,
    )
    bsky_tags, bsky_source = hashtags_for(topic_data, "bluesky", slot)
    link_tags, link_source = hashtags_for(topic_data, "linkedin", slot)
    bsky_text = with_hashtags("bluesky", bsky_text, bsky_tags)
    link_text = with_hashtags("linkedin", link_text, link_tags)
    link_target = TARGETS.get("linkedin")
    if link_target:
        link_units = count_for("linkedin", link_text)
        if link_units < link_target[0]:
            print(
                f"[REPURPOSE] linkedin copy is {link_units} units, "
                f"target {link_target[0]}-{link_target[1]}"
            )
    thrd_text = _calibrated_native_text(
        "threads", native_text("threads")
    ) or format_threads(headline, takeaway, body, points, pillar=pillar)

    media_map: dict[str, Any] = {
        "x": [],
        "bluesky": [],
        "linkedin": [],
        "threads": [],
    }
    date_tag = (date_str or "daily").replace("-", "")
    slot_tag = (slot or "default").replace(":", "")

    if generate_media:
        # Generate 1 to 3 topic-derived 9:16 storybook cards. A render failure
        # raises RenderError and blocks the draft; there is no silent text-only
        # fallback.
        from render.cards import generate_topic_cards

        card_dir = ROOT / "scratch" / "cards"
        card_dir.mkdir(parents=True, exist_ok=True)
        base_name = f"card_{date_tag}_{slot_tag}"

        rendered_cards = generate_topic_cards(
            topic_data=topic_data,
            base_name=base_name,
            output_dir=card_dir,
            author=author,
        )

        rel_card_paths: list[str] = []
        for rendered in rendered_cards:
            card_path = Path(rendered)
            if card_path.is_file() and card_path.stat().st_size > 0:
                try:
                    rel_card_paths.append(card_path.relative_to(ROOT).as_posix())
                except ValueError:
                    rel_card_paths.append(str(card_path))

        if not rel_card_paths:
            raise RenderError("no_renderable_media")

        media_map["x"] = rel_card_paths
        media_map["bluesky"] = rel_card_paths
        media_map["threads"] = rel_card_paths
        if not requested_carousel:
            media_map["linkedin"] = rel_card_paths

    document_title = ""
    if requested_carousel:
        if not generate_media:
            raise MediaContractError(
                "LinkedIn carousel requested but media generation is disabled.",
                platform="linkedin",
                stage="media_contract",
            )
        if not carousel_slides:
            raise MediaContractError(
                "LinkedIn carousel requested but no carousel slides are available.",
                platform="linkedin",
                stage="media_contract",
            )

        carousel_title = str(carousel.get("title") or headline).strip() or "OmniPost Carousel"
        pdf_dir = ROOT / "scratch" / "carousels"
        pdf_dir.mkdir(parents=True, exist_ok=True)
        pdf_path = pdf_dir / f"linkedin_{date_tag}_{slot_tag}.pdf"
        try:
            generated_pdf = create_carousel_pdf(
                slides=carousel_slides,
                title=carousel_title,
                tag=category,
                author=author,
                output_path=pdf_path,
            )
        except Exception as exc:
            raise MediaContractError(
                f"LinkedIn carousel rendering failed: {exc}",
                platform="linkedin",
                stage="media_contract",
            ) from exc

        generated_path = Path(generated_pdf)
        if generated_path.suffix.lower() != ".pdf":
            raise MediaContractError(
                "LinkedIn carousel rendering did not produce a PDF path.",
                platform="linkedin",
                stage="media_contract",
            )
        if not generated_path.is_file() or generated_path.stat().st_size < 5000:
            size_bytes = generated_path.stat().st_size if generated_path.exists() else 0
            raise MediaContractError(
                f"LinkedIn carousel rendering produced an empty or corrupted stub ({size_bytes} bytes).",
                platform="linkedin",
                stage="media_contract",
            )
        try:
            media_path = generated_path.relative_to(ROOT).as_posix()
        except ValueError:
            media_path = str(generated_path)
        media_map["linkedin"] = [media_path]
        document_title = carousel_title

    linkedin_payload: dict[str, Any] = {
        "enabled": True,
        "text": link_text,
        "media": media_map.get("linkedin", []),
        "media_type": link_media_type,
    }
    if link_media_type == "carousel":
        linkedin_payload["document_title"] = document_title
    if link_tags:
        linkedin_payload["tag_source"] = link_source
    if reply_text:
        linkedin_payload["reply_text"] = reply_text

    bluesky_payload: dict[str, Any] = {
        "enabled": True,
        "text": bsky_text,
        "media": media_map.get("bluesky", []),
        "media_type": "image",
        "alt_text": alt_text,
    }
    if bsky_tags:
        bluesky_payload["tag_source"] = bsky_source

    x_payload: dict[str, Any] = {
        "enabled": True,
        "text": x_text,
        "media": media_map.get("x", []),
        "media_type": "image",
    }
    if reply_text:
        x_payload["reply_text"] = reply_text

    threads_payload: dict[str, Any] = {
        "enabled": True,
        "text": thrd_text,
        "media": media_map.get("threads", []),
        "media_type": "image",
    }
    if reply_text:
        threads_payload["reply_text"] = reply_text

    return {
        "x": x_payload,
        "bluesky": bluesky_payload,
        "linkedin": linkedin_payload,
        "threads": threads_payload,
    }
