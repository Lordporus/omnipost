#!/usr/bin/env python
"""Collect the day's raw material - the "what should I post about" step.

Sources, cheapest and safest first:

  hn      Hacker News via the Algolia API - no auth, no login, structured JSON
  rss     RSS/Atom feeds (configured in config.json -> feeds)
  reddit  DOM scrape through the automation browser (Reddit blocks its .json API)
  x       DOM scrape of X search results (needs a logged-in session)

Everything lands in swipe/YYYY-MM-DD.json, normalised to one item shape:

  {source, title, url, score, comments, created, extra}

Usage:
  python research.py collect [--hours 36] [--skip x]
  python research.py sources                  # per-source health only
  python research.py hn --points 150
  python research.py reddit LocalLLaMA --t day
  python research.py x "AI agents"
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import urllib.parse
import urllib.request
import xml.etree.ElementTree as ET
from datetime import datetime, timedelta, timezone
from pathlib import Path

try:
    from scripts import browser
    from scripts import settings
except ImportError:
    import browser
    import settings

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

ROOT = Path(__file__).resolve().parent.parent
SWIPE = ROOT / "swipe"
WINS_PATH = ROOT / "drafts" / "wins.txt"

DEFAULT_WINDOW = 36

PILLARS = ("github_repo", "roi_case_study", "prod_fix", "workflow_diagram")

_GITHUB_NON_REPO_OWNERS = frozenset({
    "trending", "explore", "topics", "settings", "orgs", "sponsors",
    "features", "pricing", "login", "signup", "about", "security",
    "marketplace", "collections", "events", "search", "notifications",
})
GITHUB_REPO_RE = re.compile(
    r"^https?://(?:www\.)?github\.com/([A-Za-z0-9_.-]+)/([A-Za-z0-9_.-]+?)(?:\.git)?(?:[/?#].*)?$",
    re.IGNORECASE,
)

_WORKFLOW_KW_RE = re.compile(
    r"\b(?:workflow|workflows|architecture|diagram|diagrams|pipeline|pipelines|"
    r"n8n|zapier|langgraph|agentic|multi-agent|orchestrat\w*|flowchart|"
    r"system design|mcp server)\b",
    re.IGNORECASE,
)
_ROI_KW_RE = re.compile(
    r"\b(?:roi|revenue|arr|mrr|cost|saved|saving|savings|case study|"
    r"business|profit|pricing|growth|customers|monetiz\w*|benchmark|"
    r"latency|throughput|cheaper)\b|\bx\s*faster\b",
    re.IGNORECASE,
)
_PROD_FIX_KW_RE = re.compile(
    r"\b(?:outage|postmortem|post-mortem|bug|bugs|fix|fixed|fixes|debugging|"
    r"debug|incident|production|prod|crash|crashed|memory leak|race condition|"
    r"deadlock|regression|hotfix|root cause|lesson|lessons|mistake|mistakes|"
    r"migration|rollback)\b",
    re.IGNORECASE,
)

_WORKFLOW_SUBS = frozenset({"n8n", "automation", "workflows", "comfyui"})
_ROI_SUBS = frozenset({"entrepreneur", "sideproject", "saas", "startups"})
_PROD_FIX_SUBS = frozenset({"experienceddevs", "devops", "sysadmin", "sre"})


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _parse_dt(value: str | None) -> datetime | None:
    if not value:
        return None
    txt = value.strip()
    for fmt in ("%Y-%m-%dT%H:%M:%S.%f%z", "%Y-%m-%dT%H:%M:%S%z", "%Y-%m-%dT%H:%M:%SZ",
                "%a, %d %b %Y %H:%M:%S %z", "%a, %d %b %Y %H:%M:%S GMT"):
        try:
            return datetime.strptime(txt, fmt).astimezone(timezone.utc)
        except ValueError:
            continue
    try:
        return datetime.fromisoformat(txt.replace("Z", "+00:00")).astimezone(timezone.utc)
    except Exception:
        return None


def strip_html(html: str | None) -> str:
    if not html:
        return ""
    txt = re.sub(r"<(script|style)[^>]*>.*?</\1>", " ", html, flags=re.S | re.I)
    txt = re.sub(r"<[^>]+>", " ", txt)
    for a, b in (("&nbsp;", " "), ("&amp;", "&"), ("&quot;", '"'), ("&#x27;", "'"),
                 ("&#39;", "'"), ("&lt;", "<"), ("&gt;", ">"), ("&hellip;", "..."),
                 ("&mdash;", "-"), ("&ndash;", "-"), ("&#x2F;", "/")):
        txt = txt.replace(a, b)
    return re.sub(r"\s+", " ", txt).strip()


ARXIV_PREFIX_RE = re.compile(
    r"^(?:arXiv:\d+\.\d+(?:v\d+)?(?:\s*\[[\w\.\-]+\])?\s*)?"
    r"(?:Announce Type:\s*[\w\-]+\s*)?"
    r"(?:Abstract:\s*)?",
    re.IGNORECASE,
)
HN_TAIL_RE = re.compile(r"\s*(?:Article URL|Comments URL|Points):\s*\S+.*$", re.IGNORECASE)
CMS_TAIL_RE = re.compile(r"\s*The post .* appeared first on .*", re.IGNORECASE)


def sanitize_feed_text(raw: str | None) -> str:
    """Sanitize feed title and summary text by stripping HTML, arXiv headers, HN tails, and CMS signatures."""
    cleaned = strip_html(raw)
    cleaned = ARXIV_PREFIX_RE.sub("", cleaned).strip()
    cleaned = HN_TAIL_RE.sub("", cleaned).strip()
    cleaned = CMS_TAIL_RE.sub("", cleaned).strip()
    return cleaned


RAW_MARKER_RE = re.compile(r"(arXiv:\d|Announce Type:|Article URL:|Comments URL:)")


def sanitize_item(item: dict) -> dict:
    """Sanitize the text fields of one normalised item; return a copy."""
    cleaned = dict(item)
    for key in ("title", "summary"):
        if isinstance(cleaned.get(key), str):
            cleaned[key] = sanitize_feed_text(cleaned[key])
    extra = cleaned.get("extra")
    if isinstance(extra, str):
        cleaned["extra"] = sanitize_feed_text(extra)
    elif isinstance(extra, dict):
        cleaned["extra"] = dict(extra)
        for key in ("summary", "text", "title"):
            if isinstance(cleaned["extra"].get(key), str):
                cleaned["extra"][key] = sanitize_feed_text(cleaned["extra"][key])
    return cleaned


def extract_github_repo_url(url: str | None) -> str | None:
    """Return canonical ``https://github.com/<owner>/<repo>`` if `url` points to a GitHub repo."""
    if not url or not isinstance(url, str):
        return None
    m = GITHUB_REPO_RE.match(url.strip())
    if not m:
        return None
    owner, repo = m.group(1), m.group(2)
    if owner.lower() in _GITHUB_NON_REPO_OWNERS:
        return None
    return f"https://github.com/{owner}/{repo}"


def classify_pillar(item: dict) -> str:
    """Classify a research candidate into one of the 4 content pillars."""
    existing = item.get("pillar")
    if existing in PILLARS:
        return existing

    source = (item.get("source") or "").lower()
    url = (item.get("url") or "").strip()
    if source == "github_trending" or item.get("repo_url") or extract_github_repo_url(url):
        return "github_repo"
    if source == "personal_wins":
        return "prod_fix"

    extra = item.get("extra") if isinstance(item.get("extra"), dict) else {}
    sub = (extra.get("sub") or "").lower()
    if not sub and source.startswith("reddit:r/"):
        sub = source.split("reddit:r/", 1)[1].strip()

    text = " ".join(
        str(part) for part in (
            item.get("title") or "",
            extra.get("summary") or "",
            extra.get("body") or "",
            extra.get("text") or "",
        )
        if part
    )

    if _WORKFLOW_KW_RE.search(text):
        return "workflow_diagram"
    if _ROI_KW_RE.search(text):
        return "roi_case_study"
    if _PROD_FIX_KW_RE.search(text):
        return "prod_fix"

    if sub in _WORKFLOW_SUBS:
        return "workflow_diagram"
    if sub in _ROI_SUBS:
        return "roi_case_study"
    if sub in _PROD_FIX_SUBS:
        return "prod_fix"

    return "prod_fix"


def tag_pillar(item: dict) -> dict:
    """Return a copy of `item` with ``pillar`` (and ``repo_url`` if GitHub) populated."""
    tagged = dict(item)
    repo_url = tagged.get("repo_url") or extract_github_repo_url(tagged.get("url"))
    if repo_url:
        tagged["repo_url"] = repo_url
    tagged["pillar"] = classify_pillar(tagged)
    return tagged


def get(url: str, timeout: float = 25) -> str:
    req = urllib.request.Request(url, headers={
        "User-Agent": browser.UA,
        "Accept": "application/rss+xml, application/atom+xml, application/xml, text/xml, */*",
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=timeout) as resp:
        return resp.read().decode("utf-8", "replace")


def _localname(tag: str) -> str:
    return tag.rsplit("}", 1)[-1].lower()


# ------------------------------------------------------------------ sources

def hn(points: int = 150, hours: int = DEFAULT_WINDOW, query: str | None = None,
       limit: int = 60) -> list[dict]:
    """Hacker News stories via the free Algolia API (no key, no account)."""
    since = int((_now() - timedelta(hours=hours)).timestamp())
    params = {
        "tags": "story",
        "numericFilters": f"points>{points},created_at_i>{since}",
        "hitsPerPage": str(limit),
    }
    if query:
        params["query"] = query
    url = "https://hn.algolia.com/api/v1/search_by_date?" + urllib.parse.urlencode(params)
    data = json.loads(get(url))
    out = []
    for h in data.get("hits", []):
        out.append(tag_pillar({
            "source": "hn",
            "title": sanitize_feed_text(h.get("title") or ""),
            "url": h.get("url") or f"https://news.ycombinator.com/item?id={h.get('objectID')}",
            "score": h.get("points") or 0,
            "comments": h.get("num_comments") or 0,
            "created": h.get("created_at"),
            "extra": {"hn_id": h.get("objectID"),
                      "discuss": f"https://news.ycombinator.com/item?id={h.get('objectID')}"},
        }))
    return out


def rss(feeds: dict[str, str] | None = None, hours: int = DEFAULT_WINDOW,
        per_feed: int = 12) -> tuple[list[dict], dict[str, str]]:
    """Parse RSS 2.0 + Atom with the stdlib only. Returns (items, feed_status)."""
    feeds = feeds if feeds is not None else (settings.load().get("feeds") or {})
    cutoff = _now() - timedelta(hours=hours)
    items: list[dict] = []
    status: dict[str, str] = {}
    for name, url in feeds.items():
        try:
            root = ET.fromstring(get(url))
        except Exception as err:
            status[name] = f"FAIL {type(err).__name__}: {str(err)[:70]}"
            continue
        n = 0
        for node in root.iter():
            if _localname(node.tag) not in ("item", "entry"):
                continue
            title = link = when = summary = ""
            for child in node:
                ln = _localname(child.tag)
                if ln == "title" and not title:
                    title = sanitize_feed_text(child.text or "")
                elif ln == "link" and not link:
                    link = (child.get("href") or child.text or "").strip()
                elif ln in ("pubdate", "published", "updated", "date") and not when:
                    when = (child.text or "").strip()
                elif ln in ("description", "summary", "content") and not summary:
                    summary = sanitize_feed_text(child.text or "")[:400]
            if not link:
                continue
            dt = _parse_dt(when)
            if dt and dt < cutoff:
                continue
            items.append(tag_pillar({
                "source": f"rss:{name}",
                "title": title,
                "url": link,
                "score": 0,
                "comments": 0,
                "created": dt.isoformat() if dt else when,
                "extra": {"feed": name, "summary": summary},
            }))
            n += 1
            if n >= per_feed:
                break
        status[name] = f"ok ({n} in window)"
    return items, status


REDDIT_JS = r"""
(() => {
  const ps = [...document.querySelectorAll('shreddit-post')];
  return JSON.stringify(ps.map(p => ({
    title: p.getAttribute('post-title') || '',
    permalink: p.getAttribute('permalink') || '',
    url: p.getAttribute('content-href') || '',
    score: parseInt(p.getAttribute('score') || '0', 10) || 0,
    comments: parseInt(p.getAttribute('comment-count') || '0', 10) || 0,
    created: p.getAttribute('created-timestamp') || '',
    author: p.getAttribute('author') || '',
    sub: p.getAttribute('subreddit-name') || '',
    kind: p.getAttribute('post-type') || '',
    domain: p.getAttribute('domain') || '',
    body: (p.querySelector('[slot="text-body"]') ? p.querySelector('[slot="text-body"]').innerText : '').slice(0, 600)
  })));
})()
"""


def reddit(subs: list[str] | None = None, t: str = "day") -> list[dict]:
    """Scrape subreddit top listings by reading the rendered DOM.

    Reddit serves its .json API with a network-security block, and old.reddit
    now demands a login - but the modern site renders fine in a real (even
    logged-out) browser, so read the page instead of the API.
    """
    subs = subs or (settings.load().get("subreddits") or [])
    urls = [f"https://www.reddit.com/r/{s}/top/?t={t}" for s in subs]
    raw_list = browser.scrape_many(urls, REDDIT_JS, settle=6, close_after="reddit.com")
    out: list[dict] = []
    for sub, raw in zip(subs, raw_list):
        if not raw:
            print(f"  ! r/{sub}: no data returned", file=sys.stderr)
            continue
        try:
            rows = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as err:
            print(f"  ! r/{sub}: bad JSON ({err})", file=sys.stderr)
            continue
        for r in rows:
            if not r.get("title"):
                continue
            out.append(tag_pillar({
                "source": f"reddit:r/{sub}",
                "title": r["title"],
                "url": r.get("url") or f"https://www.reddit.com{r.get('permalink','')}",
                "score": r.get("score") or 0,
                "comments": r.get("comments") or 0,
                "created": r.get("created"),
                "extra": {"sub": sub, "author": r.get("author"), "kind": r.get("kind"),
                          "permalink": f"https://www.reddit.com{r.get('permalink','')}",
                          "body": r.get("body")},
            }))
    return out


X_JS = r"""
(() => {
  const arts = [...document.querySelectorAll('article[data-testid="tweet"]')];
  const num = s => { const m = (s||'').match(/[\d.,]+[KMB]?/); if(!m) return 0;
    let v = m[0].replace(/,/g,''); const mult = {K:1e3,M:1e6,B:1e9}[v.slice(-1)];
    if (mult) v = parseFloat(v) * mult; return Math.round(parseFloat(v) || 0) || 0; };
  return JSON.stringify(arts.map(a => {
    const txt = a.querySelector('[data-testid="tweetText"]');
    const grp = a.querySelector('[role="group"][aria-label]');
    const lbl = grp ? grp.getAttribute('aria-label') : '';
    const link = a.querySelector('a[href*="/status/"]');
    const timeEl = a.querySelector('time');
    const user = a.querySelector('[data-testid="User-Name"]');
    return {
      text: txt ? txt.innerText : '',
      url: link ? ('https://x.com' + link.getAttribute('href')) : '',
      author: user ? user.innerText.replace(/\n/g,' ').slice(0,60) : '',
      metrics: lbl,
      likes: num((lbl.match(/([\d.,]+[KMB]?)\s*(?:like|Likes)/i)||[])[1]),
      reposts: num((lbl.match(/([\d.,]+[KMB]?)\s*(?:repost|Retweet)/i)||[])[1]),
      replies: num((lbl.match(/([\d.,]+[KMB]?)\s*(?:repl|comment)/i)||[])[1]),
      views: num((lbl.match(/([\d.,]+[KMB]?)\s*(?:view|View)/i)||[])[1]),
      created: timeEl ? timeEl.getAttribute('datetime') : ''
    };
  }).filter(t => t.text));
})()
"""


def x_search(queries: list[str] | None = None, mode: str = "top") -> list[dict]:
    """Scrape X search results from the DOM. Requires a logged-in session."""
    queries = queries or (settings.load().get("x_queries") or [])
    urls = ["https://x.com/search?q=" + urllib.parse.quote(q) + f"&src=typed_query&f={mode}"
            for q in queries]
    raw_list = browser.scrape_many(urls, X_JS, settle=7, close_after="x.com/search")
    out: list[dict] = []
    for q, raw in zip(queries, raw_list):
        if not raw:
            print(f"  ! x '{q}': no data (logged in?)", file=sys.stderr)
            continue
        try:
            rows = json.loads(raw)
        except (TypeError, json.JSONDecodeError) as err:
            print(f"  ! x '{q}': bad JSON ({err})", file=sys.stderr)
            continue
        for r in rows:
            out.append(tag_pillar({
                "source": f"x:{q}",
                "title": (r.get("text") or "").split("\n")[0][:140],
                "url": r.get("url"),
                "score": r.get("likes") or 0,
                "comments": r.get("replies") or 0,
                "created": r.get("created"),
                "extra": {"text": r.get("text"), "author": r.get("author"),
                          "views": r.get("views"), "reposts": r.get("reposts"),
                          "metrics": r.get("metrics"), "query": q},
            }))
    return out


def _parse_int(raw: str | None) -> int:
    """Parse a human-formatted integer like ``'1,234'`` or ``'12.5k'``."""
    if not raw:
        return 0
    txt = strip_html(raw).replace(",", "").strip().lower()
    m = re.search(r"([\d.]+)\s*([km]?)", txt)
    if not m:
        return 0
    val = float(m.group(1))
    mult = {"k": 1_000, "m": 1_000_000}.get(m.group(2), 1)
    return int(round(val * mult))


def _fetch_github_repo_meta(full_name: str, timeout: float = 5.0) -> dict | None:
    """Fetch public GitHub repository metadata with a short timeout; return None on error."""
    url = f"https://api.github.com/repos/{full_name}"
    req = urllib.request.Request(url, headers={
        "User-Agent": browser.UA,
        "Accept": "application/vnd.github+json",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.load(resp)
            return data if isinstance(data, dict) else None
    except Exception:
        return None


def parse_github_trending_html(html: str) -> list[dict]:
    """Parse GitHub Trending HTML into raw repository dicts."""
    repos: list[dict] = []
    articles = re.findall(
        r'<article[^>]*class="[^"]*Box-row[^"]*"[^>]*>(.*?)</article>',
        html or "",
        flags=re.S | re.I,
    )
    for art in articles:
        href_m = re.search(
            r'<h2[^>]*>.*?<a[^>]+href=["\']/([^/"\']+/[^/"\'\s#?]+)["\']',
            art,
            flags=re.S | re.I,
        )
        if not href_m:
            continue
        full_name = href_m.group(1).strip().strip("/")
        desc_m = re.search(r"<p[^>]*>(.*?)</p>", art, flags=re.S | re.I)
        desc = sanitize_feed_text(desc_m.group(1)) if desc_m else ""
        lang_m = re.search(
            r'<span[^>]*itemprop=["\']programmingLanguage["\'][^>]*>(.*?)</span>',
            art,
            flags=re.S | re.I,
        )
        language = strip_html(lang_m.group(1)) if lang_m else ""
        stars_m = re.search(
            r'<a[^>]+href=["\']/[^"\']+/stargazers["\'][^>]*>(.*?)</a>',
            art,
            flags=re.S | re.I,
        )
        stars = _parse_int(stars_m.group(1)) if stars_m else 0
        today_m = re.search(r"([\d,]+)\s+stars?\s+today", art, flags=re.I)
        stars_today = _parse_int(today_m.group(1)) if today_m else 0
        repos.append({
            "full_name": full_name,
            "description": desc,
            "language": language,
            "stars": stars,
            "stars_today": stars_today,
        })
    return repos


def github_trending(
    since: str = "daily",
    limit: int = 25,
    enrich: bool = True,
    enrich_limit: int = 10,
) -> list[dict]:
    """Scrape GitHub Trending and optionally enrich with GitHub public API metadata."""
    url = f"https://github.com/trending?since={urllib.parse.quote(since)}"
    html = get(url)
    parsed = parse_github_trending_html(html)[:limit]
    now_iso = _now().isoformat()
    out: list[dict] = []
    for idx, repo in enumerate(parsed):
        full_name = repo["full_name"]
        repo_url = f"https://github.com/{full_name}"
        desc = repo.get("description") or ""
        stars = repo.get("stars") or 0
        language = repo.get("language") or ""
        stars_today = repo.get("stars_today") or 0

        if enrich and idx < enrich_limit:
            meta = _fetch_github_repo_meta(full_name)
            if meta:
                stars = meta.get("stargazers_count") if meta.get("stargazers_count") is not None else stars
                language = meta.get("language") or language
                if not desc and meta.get("description"):
                    desc = sanitize_feed_text(meta["description"])

        title = f"{full_name}: {desc}" if desc else full_name
        out.append(tag_pillar({
            "source": "github_trending",
            "title": title,
            "url": repo_url,
            "repo_url": repo_url,
            "pillar": "github_repo",
            "stars": stars,
            "language": language,
            "score": stars_today or stars,
            "comments": 0,
            "created": now_iso,
            "extra": {
                "repo": full_name,
                "description": desc,
                "stars": stars,
                "stars_today": stars_today,
                "language": language,
                "summary": desc,
            },
        }))
    return out


def load_personal_wins(path: Path | None = None) -> list[dict]:
    """Read non-comment, non-empty lines from ``drafts/wins.txt`` as ``prod_fix`` candidates."""
    target = Path(path) if path is not None else WINS_PATH
    if not target.exists():
        return []
    now_iso = _now().isoformat()
    out: list[dict] = []
    for raw_line in target.read_text(encoding="utf-8").splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        out.append(tag_pillar({
            "source": "personal_wins",
            "title": line,
            "url": "",
            "score": 100,
            "comments": 0,
            "created": now_iso,
            "pillar": "prod_fix",
            "extra": {"text": line, "personal_win": True},
        }))
    return out


# ------------------------------------------------------------------ pipeline

def dedupe(items: list[dict]) -> list[dict]:
    seen_url: set[str] = set()
    seen_title: set[str] = set()
    out = []
    for it in items:
        u = (it.get("url") or "").split("?")[0].rstrip("/").lower()
        t = re.sub(r"[^a-z0-9 ]", "", (it.get("title") or "").lower())[:70]
        if u and u in seen_url:
            continue
        if t and t in seen_title:
            continue
        if u:
            seen_url.add(u)
        if t:
            seen_title.add(t)
        out.append(it)
    return out


def rank_key(it: dict) -> tuple:
    """Crude signal score. Tune the weights to your own niche."""
    src = it.get("source", "")
    if src == "hn":
        weight = 1.0
    elif src == "personal_wins":
        weight = 0.95
    elif src == "github_trending":
        weight = 0.9
    elif src.startswith("reddit"):
        weight = 0.85
    elif src.startswith("x:"):
        weight = 0.5            # self-reported engagement, least trustworthy
    else:
        weight = 0.6
    eng = (it.get("score") or 0) + 2 * (it.get("comments") or 0)
    dt = _parse_dt(it.get("created"))
    age_h = ((_now() - dt).total_seconds() / 3600) if dt else 999
    return (-(eng * weight), age_h)


def collect(hours: int = DEFAULT_WINDOW, skip: tuple[str, ...] = ()) -> dict:
    items: list[dict] = []
    status: dict[str, str] = {}

    if "hn" not in skip:
        try:
            got = hn(points=150, hours=hours)
            items += got
            status["hn"] = f"ok ({len(got)})"
        except Exception as err:
            status["hn"] = f"FAIL {type(err).__name__}: {str(err)[:80]}"
    if "rss" not in skip:
        got, st = rss(hours=hours)
        items += got
        status.update({f"rss:{k}": v for k, v in st.items()})
    if "reddit" not in skip:
        got = reddit(t="day")
        items += got
        status["reddit"] = f"ok ({len(got)})"
    if "x" not in skip:
        got = x_search()
        items += got
        status["x"] = f"ok ({len(got)})" if got else "EMPTY (needs login?)"
    if "github" not in skip and "github_trending" not in skip:
        try:
            got = github_trending()
            items += got
            status["github_trending"] = f"ok ({len(got)})"
        except Exception as err:
            status["github_trending"] = f"FAIL {type(err).__name__}: {str(err)[:80]}"
    if "wins" not in skip and "personal_wins" not in skip:
        try:
            got = load_personal_wins()
            items += got
            status["personal_wins"] = f"ok ({len(got)})"
        except Exception as err:
            status["personal_wins"] = f"FAIL {type(err).__name__}: {str(err)[:80]}"

    items = [tag_pillar(sanitize_item(it)) for it in items]
    items = dedupe(items)
    now_iso = _now().isoformat()
    for it in items:
        it.setdefault("retrieved_at", now_iso)
        it.setdefault("source_url", it.get("url"))
        it.setdefault("source_type", it.get("source"))
        it.setdefault("verified_source", True)
    items.sort(key=rank_key)
    return {
        "generated_at": now_iso,

        "window_hours": hours,
        "counts": {"total": len(items),
                   **{s: sum(1 for i in items
                             if i.get("source", "") == s or i.get("source", "").startswith(s + ":"))
                      for s in ("hn", "rss", "reddit", "x", "github_trending", "personal_wins")}},
        "status": status,
        "items": items,
    }


def clean_swipe_bank(swipe_dir: Path | None = None, apply: bool = False) -> dict:
    """Report (and optionally rewrite) raw feed markers in swipe/*.json."""
    directory = swipe_dir or SWIPE
    summary = {
        "files": 0,
        "files_changed": 0,
        "items_changed": 0,
        "markers_before": 0,
        "markers_after": 0,
        "applied": apply,
        "skipped": [],
    }
    for path in sorted(directory.glob("*.json")):
        summary["files"] += 1
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except Exception:
            summary["skipped"].append(path.name)
            continue
        items = data.get("items") if isinstance(data, dict) else data
        if not isinstance(items, list):
            summary["skipped"].append(path.name)
            continue
        cleaned_items = []
        changed = 0
        for item in items:
            if not isinstance(item, dict):
                cleaned_items.append(item)
                continue
            summary["markers_before"] += len(
                RAW_MARKER_RE.findall(json.dumps(item, ensure_ascii=False))
            )
            fixed = sanitize_item(item)
            summary["markers_after"] += len(
                RAW_MARKER_RE.findall(json.dumps(fixed, ensure_ascii=False))
            )
            if fixed != item:
                changed += 1
            cleaned_items.append(fixed)
        if changed:
            summary["files_changed"] += 1
            summary["items_changed"] += changed
            if apply:
                payload = {**data, "items": cleaned_items} if isinstance(data, dict) else cleaned_items
                path.write_text(
                    json.dumps(payload, indent=2, ensure_ascii=False), encoding="utf-8"
                )
    return summary


def main() -> None:
    ap = argparse.ArgumentParser(description=__doc__,
                                 formatter_class=argparse.RawDescriptionHelpFormatter)
    ap.add_argument("cmd", nargs="?", default="collect",
                    choices=["collect", "sources", "hn", "reddit", "x", "github", "wins"])
    ap.add_argument("args", nargs="*")
    ap.add_argument("--hours", type=int, default=DEFAULT_WINDOW)
    ap.add_argument("--points", type=int, default=150)
    ap.add_argument("--t", default="day")
    ap.add_argument("--limit", type=int, default=25)
    ap.add_argument("--out", default=None)
    ap.add_argument("--skip", default=None, help="comma list of sources to SKIP: hn,rss,reddit,x,github,wins")
    ap.add_argument("--only", default=None, help="comma list of sources to RUN: hn,rss,reddit,x,github,wins")
    ap.add_argument("--clean-swipe", action="store_true",
                    help="Audit raw feed markers in swipe/*.json")
    ap.add_argument("--apply", action="store_true",
                    help="Rewrite cleaned swipe files (use with --clean-swipe)")
    a = ap.parse_args()

    if a.clean_swipe:
        print(json.dumps(clean_swipe_bank(apply=a.apply), indent=2))
        return

    if a.cmd == "sources":
        _, st = rss(hours=a.hours)
        print(json.dumps(st, indent=2))
        return
    if a.cmd == "hn":
        print(json.dumps(hn(points=a.points, hours=a.hours)[:a.limit], indent=2)[:4000])
        return
    if a.cmd == "reddit":
        print(json.dumps(reddit(a.args or None, t=a.t)[:a.limit], indent=2)[:4000])
        return
    if a.cmd == "x":
        print(json.dumps(x_search(a.args or None)[:a.limit], indent=2)[:4000])
        return
    if a.cmd == "github":
        print(json.dumps(github_trending(limit=a.limit), indent=2)[:4000])
        return
    if a.cmd == "wins":
        print(json.dumps(load_personal_wins()[:a.limit], indent=2)[:4000])
        return

    all_src = ("hn", "rss", "reddit", "x", "github", "wins")
    if a.only:
        skip = tuple(s for s in all_src if s not in a.only.split(","))
    elif a.skip:
        skip = tuple(s.strip() for s in a.skip.split(",") if s.strip())
    else:
        skip = ()
    data = collect(hours=a.hours, skip=skip)
    out = Path(a.out) if a.out else SWIPE / f"{datetime.now():%Y-%m-%d}.json"
    out.parent.mkdir(parents=True, exist_ok=True)
    out.write_text(json.dumps(data, indent=2, ensure_ascii=False), encoding="utf-8")
    print(json.dumps({"out": str(out), "counts": data["counts"]}, indent=2))
    print("--- source status ---")
    print(json.dumps(data["status"], indent=2))
    print("--- top 12 ---")
    for i, it in enumerate(data["items"][:12], 1):
        print(f"{i:2}. [{it['source']}] {it['score']}p/{it['comments']}c  {it['title'][:88]}")


if __name__ == "__main__":
    main()
