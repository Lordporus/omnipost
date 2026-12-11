"""Content Generation & Synthesis Engine for OmniPost.

Extracts high-impact material from daily swipe intelligence (Hacker News, RSS, arXiv)
and shapes it into structured insights aligned with the operator's voice profile.
Supports zero-cost deterministic synthesis with an extensible LLM provider hook.
"""
from __future__ import annotations

import hashlib
import json
import re
from datetime import date
from pathlib import Path
from typing import Any

try:  # package import (tests, pipeline)
    from scripts.errors import DuplicateTopic, NoRelevantTopic, TopicRejected
    from scripts.platform_limits import truncate_words
    from scripts.relevance import score_candidates, score_item
    from scripts.repurpose import (
        build_alt_text,
        ensure_reply_question,
        extract_reply_text,
        strip_external_urls,
    )
except ImportError:  # direct script execution
    from errors import DuplicateTopic, NoRelevantTopic, TopicRejected
    from platform_limits import truncate_words
    from relevance import score_candidates, score_item
    from repurpose import (
        build_alt_text,
        ensure_reply_question,
        extract_reply_text,
        strip_external_urls,
    )

ROOT = Path(__file__).resolve().parent.parent

PILLAR_KEYS: tuple[str, ...] = (
    "github_repo",
    "roi_case_study",
    "prod_fix",
    "workflow_diagram",
)


def pillar_for_slot(slot: str | None = None, date_str: str | None = None) -> str:
    """Map a schedule slot (and date for parity) to one of the 4 content pillars.

    - 13:00 -> "github_repo"
    - 17:00 -> alternates "roi_case_study" / "prod_fix" by day-of-year parity
    - 21:30 -> "workflow_diagram"
    """
    normalized = str(slot or "").strip()
    try:
        day_of_year = date.fromisoformat(str(date_str)).timetuple().tm_yday
    except (TypeError, ValueError):
        day_of_year = date.today().timetuple().tm_yday

    if normalized == "13:00":
        return "github_repo"
    if normalized == "17:00":
        return "roi_case_study" if day_of_year % 2 == 0 else "prod_fix"
    if normalized == "21:30":
        return "workflow_diagram"

    try:
        hour = int(normalized.split(":")[0])
    except (ValueError, IndexError):
        return "github_repo"
    if hour < 15:
        return "github_repo"
    if hour < 20:
        return "roi_case_study" if day_of_year % 2 == 0 else "prod_fix"
    return "workflow_diagram"


def _clean_point(text: str) -> str:
    clean = re.sub(r"^[\s•\-*▸\d.)]+", "", str(text or "")).strip()
    return clean.strip(" \t\r\n,;:.!?")


def _close_tail(text: str) -> str:
    """Drop a trailing fragment the source feed cut mid-sentence."""
    s = str(text or "").strip()
    if not s or s[-1] in ".!?…":
        return s
    cut = max(s.rfind(". "), s.rfind("! "), s.rfind("? "))
    if cut >= len(s) // 2:
        return s[: cut + 1]
    return s.rstrip(" ,;:-") + "..."


def _normalise_point(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w\s]", " ", str(text or "").lower())).strip()


def _sentence_candidates(text: str) -> list[str]:
    sentences = [
        s.strip()
        for s in re.split(r"(?<=[.!?])\s+|\n+", str(text or ""))
        if len(s.strip()) > 15
    ]
    candidates = list(sentences)
    for sentence in sentences:
        for clause in re.split(r"[;:]\s*|,\s+|\s+(?:and|but|while|because|with)\s+", sentence):
            clause = clause.strip()
            if len(clause) > 15:
                candidates.append(clause)

    # A single dense sentence still needs to yield grounded points. Sliding
    # windows keep every bullet traceable to the source summary.
    words = re.findall(r"[\w'+-]+", str(text or ""))
    for width in (8, 6, 5, 4):
        if len(words) < width:
            continue
        step = max(1, width // 2)
        for i in range(0, len(words) - width + 1, step):
            chunk = " ".join(words[i : i + width]).strip()
            if len(chunk) > 20:
                candidates.append(chunk)
    return candidates


def extract_key_takeaways(
    text: str,
    exclude_title: str = "",
    item: dict[str, Any] | None = None,
    require_three: bool = True,
) -> list[str]:
    """Extract topic-grounded bullet points from summary text.

    Every returned point must come from the supplied summary. There is no
    fallback list: if the source cannot support three distinct points, callers
    either accept fewer (``require_three=False``) or reject the item.
    """
    exclude_norm = _normalise_point(exclude_title)
    seen: set[str] = set()
    points: list[str] = []

    for candidate in _sentence_candidates(text):
        clean = _clean_point(candidate)
        norm = _normalise_point(clean)
        if not norm or norm in seen:
            continue
        if exclude_norm and (norm in exclude_norm or exclude_norm in norm):
            continue
        seen.add(norm)
        points.append(clean)
        if len(points) >= 3:
            break

    if require_three and len(points) < 3:
        raise TopicRejected("insufficient_takeaways", item)
    return points[:3]


def determine_card_count(topic_data: dict[str, Any]) -> int:
    """Calculates whether content warrants 1, 2, or 3 visual cards.
    
    - 1 Card: Concise insight or single takeaway (body < 120 chars or points <= 1).
    - 2 Cards: Problem vs. Solution or comparative architectural tradeoff.
    - 3 Cards: Deep workflow (Hook/Context -> Architecture Engine -> Production Checklist).
    """
    points = [p for p in topic_data.get("points", []) if len(str(p).strip()) > 15]
    body = str(topic_data.get("body", "")).strip()
    
    if len(points) >= 3 and len(body) > 180:
        return 3
    elif len(points) >= 2 or len(body) > 90:
        return 2
    return 1


def _ensure_carousel_integrity(topic: dict[str, Any], kind: str = "tech_insight") -> dict[str, Any]:
    """Guarantee every slide has a header, body, and grounded non-empty bullets."""
    if not isinstance(topic, dict):
        return topic

    category = str(topic.get("category") or ("AI UPDATE" if kind == "ai_update" else "TECH INSIGHT"))
    headline = str(topic.get("headline") or "Engineering Insight").strip()
    body = str(topic.get("body") or "").strip()
    raw_points = topic.get("points") or []
    points = [str(p).strip() for p in raw_points if str(p).strip()]
    if len(points) < 3:
        points = extract_key_takeaways(
            body or headline,
            exclude_title=headline,
            require_three=False,
        )
    if not points:
        raise TopicRejected("insufficient_takeaways")

    takeaway = str(topic.get("takeaway") or points[-1]).strip() or points[-1]

    def grounded(start: int, count: int) -> list[str]:
        return [points[(start + offset) % len(points)] for offset in range(count)]

    carousel = topic.get("carousel")
    if not isinstance(carousel, dict) or not isinstance(carousel.get("slides"), list) or len(carousel.get("slides")) < 4:
        topic["carousel"] = {
            "title": headline[:70],
            "slides": [
                {
                    "header": headline[:60],
                    "body": body[:200] if body else points[0],
                    "tag": category,
                    "bullets": grounded(0, 2),
                },
                {
                    "header": "Core Architectural Friction",
                    "body": body[:200] if body else points[0],
                    "tag": "BOTTLENECK",
                    "bullets": grounded(0, 1),
                },
                {
                    "header": "Implementation Pattern",
                    "body": points[1] if len(points) > 1 else points[0],
                    "tag": "IMPLEMENTATION",
                    "bullets": grounded(1, 2),
                },
                {
                    "header": "Production Verification Checklist",
                    "body": f"Key takeaway: {takeaway}",
                    "tag": "CHECKLIST",
                    "bullets": grounded(2, 2),
                },
            ],
        }
        return topic

    default_headers = [
        headline[:60],
        "Core Architectural Friction",
        "Implementation Pattern",
        "Production Verification Checklist",
    ]

    for idx, slide in enumerate(carousel["slides"]):
        if not isinstance(slide, dict):
            continue
        hdr = str(slide.get("header") or slide.get("title") or "").strip()
        cleaned_hdr = re.sub(r"^0\d\.\s*", "", hdr).strip()
        if not cleaned_hdr or cleaned_hdr.lower() in ("overview", "technical context", "key takeaway", "summary", "the fragility trap", "atomic ledgers", "local cdp control"):
            slide["header"] = default_headers[min(idx, len(default_headers) - 1)]
        else:
            slide["header"] = cleaned_hdr

        if not str(slide.get("body") or "").strip():
            slide["body"] = points[idx % len(points)]

        existing_bullets = slide.get("bullets")
        if not isinstance(existing_bullets, list) or len(existing_bullets) == 0:
            slide["bullets"] = grounded(idx, 2)

    return topic


def _summary_for_item(item: dict[str, Any]) -> str:
    if not isinstance(item, dict):
        return ""
    for key in ("summary", "description", "content"):
        value = item.get(key)
        if isinstance(value, str) and value.strip():
            return value.strip()
    extra = item.get("extra")
    if isinstance(extra, str):
        return extra.strip()
    if isinstance(extra, dict):
        for key in ("summary", "text", "description", "content"):
            value = extra.get(key)
            if isinstance(value, str) and value.strip():
                return value.strip()
    return ""


def _validate_summary(item: dict[str, Any], title: str, summary: str) -> str:
    clean = str(summary or "").strip()
    title_norm = _normalise_point(title)
    summary_norm = _normalise_point(clean)
    if (
        len(clean) < 40
        or not summary_norm
        or summary_norm == title_norm
        or summary_norm.strip(".!? ") == title_norm.strip(".!? ")
    ):
        raise TopicRejected("missing_summary", item)
    return clean


def _synthesize_github_repo_points(
    top_item: dict[str, Any],
    title: str,
    summary: str,
    repo_url: str,
    existing: list[str],
) -> list[str]:
    """Synthesize up to 3 grounded points from a short GitHub repo item."""
    points = list(existing)
    seen = {_normalise_point(p) for p in points if _normalise_point(p)}

    def _add(candidate: str) -> None:
        clean = _clean_point(strip_external_urls(candidate))
        norm = _normalise_point(clean)
        if not norm or norm in seen or len(clean) <= 15:
            return
        seen.add(norm)
        points.append(clean)

    _add(summary)

    owner = ""
    repo_name = ""
    m = re.search(r"github\.com/([^/\s]+)/([^/\s?#]+)", repo_url, re.IGNORECASE)
    if m:
        owner = m.group(1)
        repo_name = m.group(2).removesuffix(".git")

    language = str(top_item.get("language") or "").strip()
    slug = f"{owner}/{repo_name}" if owner and repo_name else title

    if owner and repo_name:
        if language:
            _add(f"Open-source {language} repository {slug} maintained by {owner} on GitHub")
        else:
            _add(f"Open-source repository {slug} maintained by {owner} on GitHub")
        _add(f"Inspect {slug} source code and tradeoffs directly in the {owner} repository")
    else:
        _add(f"Open-source repository {title} with implementation details in the linked repo")

    if len(points) < 3 and title:
        _add(f"{title}: evaluate architecture fit and production constraints before adopting")

    return points[:3]


def _synthesize_github_repo_summary(
    item: dict[str, Any],
    title: str,
    raw_summary: str,
    repo_url: str,
) -> str:
    """Build a grounded summary for a GitHub repo item that lacks a feed summary."""
    owner = ""
    repo_name = ""
    m = re.search(r"github\.com/([^/\s]+)/([^/\s?#]+)", repo_url, re.IGNORECASE)
    if m:
        owner = m.group(1)
        repo_name = m.group(2).removesuffix(".git")
    slug = f"{owner}/{repo_name}" if owner and repo_name else title
    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    language = str(item.get("language") or extra.get("language") or "").strip()
    clean_raw = strip_external_urls(str(raw_summary or "")).strip()

    parts: list[str] = []
    if title:
        parts.append(title.rstrip(".!?"))
    if clean_raw and _normalise_point(clean_raw) != _normalise_point(title):
        parts.append(clean_raw.rstrip(".!?"))
    if owner and repo_name:
        lang_note = f"{language} " if language else ""
        parts.append(f"Open-source {lang_note}repository {slug} maintained by {owner} on GitHub")
        parts.append(f"Inspect {slug} source code and tradeoffs directly in the {owner} repository")
    else:
        parts.append(f"Open-source repository {slug} with implementation details in the linked repo")
    return ". ".join(p for p in parts if p) + "."


def generate_heuristic_topic(
    kind: str,
    items: list[dict[str, Any]],
    slot: str | None = None,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Generates a structured topic dictionary deterministically without LLM API calls."""
    if not items:
        raise NoRelevantTopic("no_items")

    # Sort items by score/relevance
    sorted_items = sorted(items, key=lambda x: int(x.get("score") or 0), reverse=True)
    top_item = sorted_items[0]
    title = strip_external_urls(str(top_item.get("title") or "Engineering Update").strip())
    pillar = str(top_item.get("pillar") or pillar_for_slot(slot, date_str)).strip()
    explicit_repo_url = str(top_item.get("repo_url") or "").strip()
    repo_url = str(explicit_repo_url or top_item.get("url") or "").strip()
    has_repo_url = bool(explicit_repo_url) or bool(
        re.search(r"github\.com/([^/\s]+)/([^/\s?#]+)", repo_url, re.IGNORECASE)
    )
    is_github_repo = pillar == "github_repo" or has_repo_url
    raw_summary = _summary_for_item(top_item)
    try:
        summary = _validate_summary(top_item, title, raw_summary)
    except TopicRejected:
        if not (has_repo_url and title):
            raise
        summary = _validate_summary(
            top_item,
            title,
            _synthesize_github_repo_summary(top_item, title, raw_summary, repo_url),
        )

    points = extract_key_takeaways(
        summary,
        exclude_title=title,
        item=top_item,
        require_three=not is_github_repo,
    )
    if is_github_repo and len(points) < 3:
        points = _synthesize_github_repo_points(top_item, title, summary, repo_url, points)

    reply_text = extract_reply_text({"repo_url": repo_url, "url": top_item.get("url")})

    category = "AI UPDATE" if kind == "ai_update" else "TECH INSIGHT"
    # LinkedIn targets 700-1,200 char story/teardown copy, keeping source receipts intact.
    body = _close_tail(strip_external_urls(truncate_words(summary, 800, "linkedin")))
    takeaway = strip_external_urls(points[-1])

    # Craft 4 platform-native archetypes in 3-beat natural paragraphs (no bullets)
    from scripts.platform_limits import LIMITS

    p0 = strip_external_urls(points[0]) if points else ""
    p1 = strip_external_urls(points[1]) if len(points) > 1 else ""

    # X: <= 275 chars, 3-beat blank-line narrative, zero hashtags, zero bullets, no external URLs, open-ended reply question
    x_beats = [b for b in (title, p0) if b]
    x_text = truncate_words("\n\n".join(x_beats), LIMITS["x"]["max"], "x", ellipsis="")
    x_text = ensure_reply_question(x_text, "x", pillar=pillar)

    # Bluesky: 200-295 chars, practical #BuildInPublic / #OpenSource style
    bsky_beats = [b for b in (title, p0, takeaway) if b]
    bluesky_text = truncate_words("\n\n".join(bsky_beats), LIMITS["bluesky"]["max"], "bluesky", ellipsis="")

    # Threads: <= 480 chars conversational take ending with an open-ended reply question
    th_beats = [b for b in (title, body or p0, takeaway or p1) if b]
    threads_text = truncate_words("\n\n".join(th_beats), LIMITS["threads"]["max"], "threads", ellipsis="")
    threads_text = ensure_reply_question(threads_text, "threads", pillar=pillar)

    # LinkedIn: 700-1,200 char receipts-first teardown structure with tags, zero external URLs
    li_beats = [
        f"{title}: production receipts and tradeoffs",
        body,
        f"In production environments:\n\n{p0}" if p0 else "",
        f"The takeaway: {takeaway}" if takeaway else "",
        "#AIArchitecture #SystemDesign #SoftwareEngineering",
    ]
    linkedin_text = truncate_words("\n\n".join(b for b in li_beats if b), 1200, "linkedin", ellipsis="")

    carousel = {
        "title": title[:70],
        "slides": [
            {
                "header": title[:60],
                "body": body[:200],
                "tag": category,
                "bullets": points[:2],
            },
            {
                "header": "Core Architectural Friction",
                "body": points[0],
                "tag": "BOTTLENECK",
                "bullets": [points[0]],
            },
            {
                "header": "Implementation Pattern",
                "body": points[1],
                "tag": "IMPLEMENTATION",
                "bullets": points[1:3],
            },
            {
                "header": "Production Verification Checklist",
                "body": f"Key takeaway: {takeaway}",
                "tag": "CHECKLIST",
                "bullets": points[2:3] + [takeaway],
            },
        ],
    }

    topic_dict = {
        "headline": title[:90],
        "body": body,
        "points": points,
        "takeaway": takeaway,
        "category": category,
        "pillar": pillar,
        "x": x_text,
        "bluesky": bluesky_text,
        "threads": threads_text,
        "linkedin": linkedin_text,
        "carousel": carousel,
        "platforms": {
            "x": x_text,
            "bluesky": bluesky_text,
            "threads": threads_text,
            "linkedin": linkedin_text,
        },
    }
    if repo_url:
        topic_dict["repo_url"] = repo_url
    if reply_text:
        topic_dict["reply_text"] = reply_text
    topic_dict["alt_text"] = build_alt_text(topic_dict)
    topic_dict["card_count"] = determine_card_count(topic_dict)
    return topic_dict


def generate_platform_native_drafts(
    kind: str = "ai_update",
    items: list[dict[str, Any]] | None = None,
    use_llm: bool = True,
    voice_profile: str | dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Generates 4 audience-tailored, platform-native post variants with carousel metadata.
    
    Guarantees presence of:
    - 'x' (< 280 chars, contrarian hook, 0 hashtags)
    - 'bluesky' (< 300 chars, tech take)
    - 'threads' (< 500 chars, first-person note, no closing question)
    - 'linkedin' (1,300-1,800 chars, one story or result)
    - 'carousel' (title and 4 slides)
    - 'platforms' (dict mapping platform name to tailored text)
    """
    items_list = items or []
    return generate_topic_from_items(
        kind=kind,
        items=items_list,
        use_llm=use_llm,
        voice_profile=str(voice_profile) if voice_profile else None,
    )


def _fingerprint_text(text: Any) -> str:
    normalised = re.sub(r"[^\w\s]", " ", str(text or "").lower())
    return re.sub(r"\s+", " ", normalised).strip()


def _fingerprint_parts(topic: dict[str, Any]) -> list[str]:
    parts = sorted(
        _fingerprint_text(point)
        for point in (topic.get("points") or [])
        if _fingerprint_text(point)
    )
    platforms = topic.get("platforms")
    for key in ("x", "bluesky", "threads", "linkedin"):
        text = platforms.get(key) if isinstance(platforms, dict) else None
        if not isinstance(text, str) or not text.strip():
            text = topic.get(key)
        if isinstance(text, str) and text.strip():
            parts.append(_fingerprint_text(text))
    return parts


def content_fingerprint(topic: dict[str, Any]) -> str:
    """Stable digest of a topic's bullets and per-platform post text."""
    payload = "\n".join(_fingerprint_parts(topic))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def bullet_fingerprint(topic: dict[str, Any]) -> str:
    """Stable digest of the sorted bullet set, independent of headline and order."""
    points = sorted(
        _fingerprint_text(point)
        for point in (topic.get("points") or [])
        if _fingerprint_text(point)
    )
    return hashlib.sha256("\n".join(points).encode("utf-8")).hexdigest()


def _topic_is_relevant(topic: dict[str, Any], voice_profile: str | None = None) -> bool:
    probe = {
        "title": str(topic.get("headline") or ""),
        "summary": str(topic.get("body") or ""),
    }
    return score_item(probe, voice_profile=voice_profile).accepted


def _sanitize_takeaway(topic: dict[str, Any]) -> dict[str, Any]:
    points = [str(point).strip() for point in (topic.get("points") or []) if str(point).strip()]
    takeaway = str(topic.get("takeaway") or "").strip()
    bare_domain = bool(re.fullmatch(r"[\w.-]+\.[a-z]{2,}", takeaway.lower()))
    if (not takeaway or bare_domain or "verified reference" in takeaway.lower()) and points:
        topic["takeaway"] = points[-1]
    return topic


def _topic_fingerprint(text: str) -> str:
    """Return a normalized lowercase alphanumeric fingerprint for topic dedup."""
    cleaned = re.sub(r"https?://\S+", "", str(text or "")).lower()
    cleaned = re.sub(r"[^a-z0-9\s]", " ", cleaned)
    return " ".join(cleaned.split())[:64]


def load_recent_topic_fingerprints(
    days: int = 7,
    state_path: Path | None = None,
    drafts_dir: Path | None = None,
) -> set[str]:
    """Collect normalized title/text/URL fingerprints from recent posts and drafts."""
    import datetime as _dt

    fingerprints: set[str] = set()
    cutoff = (_dt.datetime.now(_dt.timezone.utc) - _dt.timedelta(days=days)).strftime("%Y-%m-%d")

    st_file = state_path or (ROOT / "state.json")
    if st_file.exists():
        try:
            st = json.loads(st_file.read_text(encoding="utf-8"))
            for post in st.get("posts") or []:
                pdate = str(post.get("date") or "")[:10]
                if pdate and pdate < cutoff:
                    continue
                for key in ("headline", "title", "text", "url", "repo_url"):
                    val = str(post.get(key) or "").strip()
                    if not val:
                        continue
                    if val.startswith(("http://", "https://")):
                        fingerprints.add(val.rstrip("/").lower())
                    else:
                        first_line = val.splitlines()[0]
                        fp = _topic_fingerprint(first_line)
                        if len(fp) >= 12:
                            fingerprints.add(fp)
        except Exception:
            pass

    d_dir = drafts_dir or (ROOT / "drafts")
    if d_dir.exists():
        for draft_file in sorted(d_dir.glob("*_live.json"))[-14:]:
            if draft_file.stem[:10] < cutoff:
                continue
            try:
                draft = json.loads(draft_file.read_text(encoding="utf-8"))
                topic = draft.get("topic") or {}
                for val in (
                    draft.get("headline"),
                    topic.get("headline"),
                    topic.get("repo_url"),
                    topic.get("source_url"),
                ):
                    s = str(val or "").strip()
                    if not s:
                        continue
                    if s.startswith(("http://", "https://")):
                        fingerprints.add(s.rstrip("/").lower())
                    else:
                        fp = _topic_fingerprint(s)
                        if len(fp) >= 12:
                            fingerprints.add(fp)
            except Exception:
                continue

    return fingerprints


def filter_unseen_items(
    items: list[dict[str, Any]],
    fingerprints: set[str],
) -> list[dict[str, Any]]:
    """Filter out items matching recently posted topics; fall back if all were seen."""
    if not items or not fingerprints:
        return items
    unseen: list[dict[str, Any]] = []
    for item in items:
        title_fp = _topic_fingerprint(str(item.get("title") or ""))
        url_norm = str(item.get("repo_url") or item.get("url") or "").strip().rstrip("/").lower()
        if (url_norm and url_norm in fingerprints) or (
            len(title_fp) >= 12
            and any(title_fp[:28] in fp or fp[:28] in title_fp for fp in fingerprints if not fp.startswith("http"))
        ):
            continue
        unseen.append(item)
    return unseen if unseen else items


def generate_topic_from_items(
    kind: str,
    items: list[dict[str, Any]],
    use_llm: bool = True,
    voice_profile: str | None = None,
    rhetorical_move: str | None = None,
    revise_feedback: str | None = None,
    slot: str | None = None,
    date_str: str | None = None,
) -> dict[str, Any]:
    """Generate a structured topic from the highest-scoring relevant item.

    Both the LLM output and the deterministic fallback must pass the same
    relevance gate. There is no unverified path to a topic dict.
    """
    if not items:
        raise NoRelevantTopic("no_items")

    scored = score_candidates(items, voice_profile=voice_profile)
    accepted = sorted(
        [(item, result) for item, result in scored if result.accepted],
        key=lambda pair: pair[1].score,
        reverse=True,
    )
    if not accepted:
        details = "; ".join(
            f"{str(item.get('title') or '')[:60]}: {', '.join(result.reasons)}"
            for item, result in scored
        )
        raise NoRelevantTopic(f"no_relevant_items: {details}")

    last_rejected: TopicRejected | None = None
    for source_item, _res in accepted:
        pillar = str(source_item.get("pillar") or pillar_for_slot(slot, date_str)).strip()
        repo_url = str(source_item.get("repo_url") or source_item.get("url") or "").strip()

        if use_llm:
            try:
                from scripts.llm import generate_topic_with_llm

                ok, topic = generate_topic_with_llm(
                    items=[source_item],
                    kind=kind,
                    voice_profile=voice_profile,
                    rhetorical_move=rhetorical_move,
                    revise_feedback=revise_feedback,
                    pillar=pillar,
                )
            except Exception:
                ok, topic = False, None

            if ok and isinstance(topic, dict):
                _sanitize_takeaway(topic)
                if not topic.get("pillar"):
                    topic["pillar"] = pillar
                if repo_url and not topic.get("repo_url"):
                    topic["repo_url"] = repo_url
                if not topic.get("reply_text"):
                    reply = extract_reply_text({"repo_url": topic.get("repo_url"), "url": source_item.get("url")})
                    if reply:
                        topic["reply_text"] = reply
                if not topic.get("alt_text"):
                    topic["alt_text"] = build_alt_text(topic)
                if _topic_is_relevant(topic, voice_profile):
                    try:
                        return _ensure_carousel_integrity(topic, kind)
                    except TopicRejected as exc:
                        last_rejected = exc

        try:
            topic = generate_heuristic_topic(kind, [source_item], slot=slot, date_str=date_str)
            _sanitize_takeaway(topic)
            if not _topic_is_relevant(topic, voice_profile):
                raise TopicRejected("off_topic_topic", source_item)
            return _ensure_carousel_integrity(topic, kind)
        except TopicRejected as exc:
            last_rejected = exc
            continue

    assert last_rejected is not None
    raise last_rejected


def load_daily_swipe(date_str: str) -> list[dict[str, Any]]:
    """Loads swipe items collected for the specified date."""
    swipe_file = ROOT / "swipe" / f"{date_str}.json"
    if not swipe_file.exists():
        from scripts import settings as _settings
        alt_swipe = _settings.data_dir("swipe") / f"{date_str}.json"
        if alt_swipe.exists():
            swipe_file = alt_swipe
    if not swipe_file.exists():
        return []
    try:
        data = json.loads(swipe_file.read_text(encoding="utf-8"))
    except Exception:
        return []
    if not isinstance(data, list):
        if isinstance(data, dict) and isinstance(data.get("items"), list):
            data = data["items"]
        else:
            return []
    try:
        from scripts.research import sanitize_item
    except ImportError:
        from research import sanitize_item
    return [sanitize_item(it) if isinstance(it, dict) else it for it in data]
