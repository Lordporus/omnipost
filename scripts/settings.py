"""Shared settings for OmniPost.

Everything install-specific lives in config.json (git-ignored). Scripts never
hardcode a handle, a path, or a character limit: they read it from here, or fall
back to a sane default that works on a fresh machine.

`config.example.json` is the template that ships with the repo; the onboarding
step copies it to config.json and fills in the answers from the interview.
"""
from __future__ import annotations

import copy
import json
import os
import re
import sys
import threading
from pathlib import Path
from typing import Any

_DEFAULT_ROOT = Path(__file__).resolve().parent.parent          # repo root
ROOT = _DEFAULT_ROOT
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if __name__ == "scripts.settings":
    sys.modules.setdefault("settings", sys.modules[__name__])
elif __name__ == "settings":
    sys.modules.setdefault("scripts.settings", sys.modules[__name__])
    if "scripts" in sys.modules:
        setattr(sys.modules["scripts"], "settings", sys.modules[__name__])
_DEFAULT_CONFIG_PATH = _DEFAULT_ROOT / "config.json"
_DEFAULT_EXAMPLE_PATH = _DEFAULT_ROOT / "config.example.json"
_DEFAULT_STATE_PATH = _DEFAULT_ROOT / "state.json"
CONFIG_PATH = _DEFAULT_CONFIG_PATH
EXAMPLE_PATH = _DEFAULT_EXAMPLE_PATH
STATE_PATH = _DEFAULT_STATE_PATH

# Conservative fallback used ONLY until the real ceiling is measured on the
# account. Deliberately the free-tier minimum: guessing low means a long draft
# gets trimmed, guessing high means a post fails at publish time. Nothing here
# assumes what any particular account can do - the limit is a property of THEIR
# account, so it gets asked for and then measured, never hardcoded.
ASSUMED_LIMIT = 280

DEFAULTS: dict[str, Any] = {
    "handle": "",                       # set during onboarding
    "premium": None,                    # None = unknown. Ask the user, then confirm with measure.
    "max_chars": None,                  # None = not measured. Fill via: post.py measure --save
    "max_chars_verified": False,        # True only after a real measurement on the account
    "timezone": "local",                # e.g. "Asia/Kolkata"; "local" = machine tz
    "slots": ["13:00", "16:00", "20:00", "00:00"],
    "jitter_minutes": 45,
    "jitter_min_minutes": 7,
    "jitter_max_minutes": 15,
    "allow_skipped_slots": False,
    "min_gap_hours": 3,
    "ai_update_slot": "16:00",
    "ai_update_header": "Daily AI updates | Day {day}",
    "ai_update_enabled": True,
    "research_hour": 11,
    "window_hours": 36,
    "subreddits": ["LocalLLaMA", "artificial", "singularity", "ChatGPTCoding",
                   "n8n", "SideProject"],
    "x_queries": ["AI agents", "AI coding", "open source LLM", "developer tools"],
    "feeds": {
        "techcrunch-ai": "https://techcrunch.com/category/artificial-intelligence/feed/",
        "arxiv-cs-ai": "https://export.arxiv.org/rss/cs.AI",
    },
    "require_verified_source": True,    # refuse to write claims it hasn't read
    "publish": {
        "retry_failed": False,          # failed posts are never retried automatically
    },
    "browser": {
        "port": 9222,
        "profile_dir": "",              # empty => <home>/.omnipost/edge-profile
        "chrome_path": "",              # empty => auto-detect
        "headless": False,
    },
    "platforms": {
        "x": {
            "enabled": True,
            "handle": "",
            "premium": None,
            "max_chars": None,
        },
        "bluesky": {
            "enabled": False,
            "identifier": "",
            "app_password_env": "BSKY_APP_PASSWORD",
        },
        "linkedin": {
            "enabled": False,
            "profile_url": "",
            "min_gap_hours": 4,
        },
        "threads": {
            "enabled": False,
            "handle": "",
        },
    },
}


def _merged(base: dict, override: dict) -> dict:
    out = dict(base)
    for k, v in (override or {}).items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _merged(out[k], v)
        else:
            out[k] = v
    return out


def home() -> Path:
    try:
        h = Path.home()
        if str(h) != "~":
            return h
    except Exception:
        pass
    try:
        h = Path(os.path.expanduser("~"))
        if str(h) != "~":
            return h
    except Exception:
        pass
    env_h = os.environ.get("USERPROFILE") or os.environ.get("HOME")
    if env_h:
        return Path(env_h)
    return Path(".")


def _validate_profile_name(name: str) -> None:
    """Validate that a profile name is a single safe directory component."""
    if not isinstance(name, str) or not name or not name.strip() or name != name.strip():
        raise ValueError(f"Invalid profile name {name!r}: must not be empty or have leading/trailing whitespace")
    if "\x00" in name or any(ord(ch) < 32 for ch in name):
        raise ValueError(f"Invalid profile name {name!r}: contains control characters")
    if "/" in name or "\\" in name:
        raise ValueError(f"Invalid profile name {name!r}: path separators are not allowed")
    if ":" in name:
        raise ValueError(f"Invalid profile name {name!r}: ':' is not allowed")
    if name in (".", "..") or name.startswith(".") or ".." in name:
        raise ValueError(f"Invalid profile name {name!r}: dot/parent traversal segments are not allowed")

    profiles_root = (home() / ".omnipost" / "profiles").resolve()
    target = (profiles_root / name).resolve()
    if target == profiles_root or not target.is_relative_to(profiles_root) or target.parent != profiles_root:
        raise ValueError(f"Invalid profile name {name!r}: escapes profiles directory")


def _resolve_profile_name(profile: str | None = None) -> str | None:
    """Resolve active profile name (explicit arg > OMNIPOST_PROFILE > None)."""
    if profile is not None and profile != "":
        candidate = profile
    else:
        env_val = os.environ.get("OMNIPOST_PROFILE")
        candidate = env_val if env_val is not None and env_val != "" else None

    if candidate is None:
        return None
    if not isinstance(candidate, str):
        raise ValueError("Profile name must be a string")
    if not candidate.strip():
        raise ValueError("Profile name must not be empty or whitespace-only")
    if candidate == "default":
        return None
    _validate_profile_name(candidate)
    return candidate


def _default_browser_profile_dir(config_path: Path) -> Path:
    """Resolve default-mode browser profile dir without side-effect directory creation."""
    raw = ""
    if config_path.exists() and config_path.is_file():
        try:
            raw_cfg = json.loads(config_path.read_text(encoding="utf-8"))
            if isinstance(raw_cfg, dict):
                raw = str((raw_cfg.get("browser") or {}).get("profile_dir") or "")
        except (OSError, ValueError, TypeError):
            raw = ""
    if not raw:
        raw = os.environ.get("BROWSER_PROFILE") or ""
    if raw:
        return Path(os.path.expanduser(raw))

    # Preserve legacy .tweetytweets profile if it already exists, otherwise default to .omnipost
    legacy_edge = home() / ".tweetytweets" / "edge-profile"
    legacy_chrome = home() / ".tweetytweets" / "chrome-profile"
    default = home() / ".omnipost" / "edge-profile"
    try:
        legacy_edge_exists = legacy_edge.exists()
    except OSError:
        legacy_edge_exists = False
    try:
        legacy_chrome_exists = legacy_chrome.exists()
    except OSError:
        legacy_chrome_exists = False
    try:
        default_exists = default.exists()
    except OSError:
        default_exists = False

    legacy = legacy_edge if legacy_edge_exists else (legacy_chrome if legacy_chrome_exists else legacy_edge)
    return legacy if (legacy_edge_exists or legacy_chrome_exists) and not default_exists else default


def resolve_paths(profile: str | None = None) -> dict[str, Path]:
    """Resolve workspace paths for default or named profile mode (side-effect free)."""
    active = _resolve_profile_name(profile)
    if active is not None:
        base = home() / ".omnipost" / "profiles" / active
        return {
            "root": base,
            "config": base / "config.json",
            "state": base / "state.json",
            "env": base / ".env",
            "browser_profile": base / "browser_profile",
            "drafts": base / "drafts",
            "shots": base / "shots",
            "swipe": base / "swipe",
            "scratch": base / "scratch",
        }

    # Default mode: preserve ROOT / config.json & ROOT / state.json, honor monkeypatches,
    # and fall back to Path.cwd() when ROOT is an installed package without config.json.
    if ROOT != _DEFAULT_ROOT:
        base = ROOT
    elif (ROOT / "config.json").exists():
        base = ROOT
    elif (Path.cwd() / "config.json").exists():
        base = Path.cwd()
    elif (home() / ".omnipost" / "config.json").exists():
        base = home() / ".omnipost"
    elif (ROOT / "scripts").exists() and (ROOT / "config.example.json").exists():
        base = ROOT
    else:
        base = home() / ".omnipost" if (home() / ".omnipost").exists() else Path.cwd()

    config_p = CONFIG_PATH if CONFIG_PATH != _DEFAULT_CONFIG_PATH else base / "config.json"
    state_p = STATE_PATH if STATE_PATH != _DEFAULT_STATE_PATH else base / "state.json"
    browser_p = _default_browser_profile_dir(config_p)

    return {
        "root": base,
        "config": config_p,
        "state": state_p,
        "env": base / ".env",
        "browser_profile": browser_p,
        "drafts": base / "drafts",
        "shots": base / "shots",
        "swipe": base / "swipe",
        "scratch": base / "scratch",
    }


def load(required: bool = False, profile: str | None = None) -> dict[str, Any]:
    """Merged config. With required=True, exits with guidance if missing."""
    cfg_path = resolve_paths(profile=profile)["config"]
    if not cfg_path.exists():
        if required:
            print(json.dumps({
                "error": f"{cfg_path} not found",
                "fix": f"cp {EXAMPLE_PATH.name} {cfg_path}  — then run the onboarding interview",
                "docs": "see README.md > Setup",
            }, indent=2), file=sys.stderr)
            raise SystemExit(2)
        return copy.deepcopy(DEFAULTS)
    try:
        user = json.loads(cfg_path.read_text(encoding="utf-8"))
    except json.JSONDecodeError as err:
        raise SystemExit(f"config.json is not valid JSON: {err}")
    return _merged(copy.deepcopy(DEFAULTS), user)


def save(cfg: dict[str, Any], profile: str | None = None) -> Path:
    """Atomically persist config dict for the active or specified profile."""
    cfg_path = resolve_paths(profile=profile)["config"]
    cfg_path.parent.mkdir(parents=True, exist_ok=True)
    content = json.dumps(cfg, indent=2, ensure_ascii=False) + "\n"
    tmp_path = cfg_path.parent / f".{cfg_path.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    try:
        tmp_path.write_text(content, encoding="utf-8")
        os.replace(tmp_path, cfg_path)
    finally:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
    return cfg_path


def env_path(profile: str | None = None) -> Path:
    """Return the .env file path for the active or specified profile."""
    return resolve_paths(profile=profile)["env"]


def _parse_env_value(raw: str) -> str:
    v = raw.strip()
    if not v or v.startswith("#"):
        return ""
    if v[0] in ('"', "'"):
        quote = v[0]
        chars: list[str] = []
        i = 1
        while i < len(v):
            ch = v[i]
            if quote == '"' and ch == "\\" and i + 1 < len(v):
                nxt = v[i + 1]
                if nxt == "n":
                    chars.append("\n")
                elif nxt == "r":
                    chars.append("\r")
                elif nxt == "t":
                    chars.append("\t")
                else:
                    chars.append(nxt)
                i += 2
                continue
            if ch == quote:
                return "".join(chars)
            chars.append(ch)
            i += 1
        return "".join(chars)
    return re.split(r"\s+#", v, maxsplit=1)[0].strip()


def _parse_env_file(path: Path) -> dict[str, str]:
    if not path.exists() or not path.is_file():
        return {}
    parsed: dict[str, str] = {}
    try:
        lines = path.read_text(encoding="utf-8").splitlines()
    except OSError:
        return {}
    for raw_line in lines:
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        line = re.sub(r"^export\s+", "", line)
        if "=" not in line:
            continue
        k, v = line.split("=", 1)
        key = k.strip()
        if not key:
            continue
        parsed[key] = _parse_env_value(v)
    return parsed


def get_env(key: str, default: str = "", profile: str | None = None) -> str:
    """Lookup env var with precedence: os.environ > profile .env > default."""
    env_val = os.environ.get(key)
    if env_val is not None and env_val.strip():
        return env_val.strip()
    file_val = _parse_env_file(env_path(profile=profile)).get(key)
    if file_val is not None and file_val.strip():
        return file_val.strip()
    return default


def _load_cfg(profile: str | None = None) -> dict[str, Any]:
    return load(profile=profile) if profile is not None else load()


def profile_dir(cfg: dict | None = None, profile: str | None = None) -> Path:
    paths = resolve_paths(profile=profile)
    active = _resolve_profile_name(profile)
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    env_bp = (
        get_env("BROWSER_PROFILE", profile=profile)
        if active is not None
        else (os.environ.get("BROWSER_PROFILE") or "")
    )
    raw = (cfg.get("browser") or {}).get("profile_dir") or env_bp or ""
    if raw:
        p = Path(os.path.expanduser(raw))
    else:
        p = paths["browser_profile"]
    try:
        p.mkdir(parents=True, exist_ok=True)
    except OSError:
        pass
    return p


def find_chrome(explicit: str = "") -> Path | None:
    """Locate a Chrome/Chromium binary on the three desktop platforms."""
    import shutil

    if explicit:
        p = Path(os.path.expanduser(explicit))
        return p if p.exists() else None

    env_chrome = os.environ.get("CHROME_PATH")
    if env_chrome:
        p = Path(os.path.expanduser(env_chrome))
        if p.exists():
            return p

    candidates: list[str] = []
    if sys.platform.startswith("win"):
        for base in (os.environ.get("PROGRAMFILES", r"C:\Program Files"),
                     os.environ.get("PROGRAMFILES(X86)", r"C:\Program Files (x86)"),
                     os.environ.get("LOCALAPPDATA", "")):
            if base:
                candidates.append(os.path.join(base, "Google", "Chrome", "Application", "chrome.exe"))
                candidates.append(os.path.join(base, "Chromium", "Application", "chrome.exe"))
        candidates += [
            r"C:\Program Files\Microsoft\Edge\Application\msedge.exe",
            r"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe",
        ]
    elif sys.platform == "darwin":
        candidates += [
            "/Applications/Google Chrome.app/Contents/MacOS/Google Chrome",
            "/Applications/Chromium.app/Contents/MacOS/Chromium",
            "/Applications/Microsoft Edge.app/Contents/MacOS/Microsoft Edge",
        ]
    else:
        for name in ("google-chrome", "google-chrome-stable", "chromium",
                     "chromium-browser", "microsoft-edge"):
            found = shutil.which(name)
            if found:
                candidates.append(found)

    for c in candidates:
        if c and Path(c).exists():
            return Path(c)
    return None


def state_path(profile: str | None = None) -> Path:
    return resolve_paths(profile=profile)["state"]


def data_dir(name: str, profile: str | None = None) -> Path:
    paths = resolve_paths(profile=profile)
    if name in ("drafts", "shots", "swipe", "scratch", "browser_profile"):
        p = paths[name]
    else:
        if not name or Path(name).is_absolute() or ".." in Path(name).parts:
            raise ValueError(f"Invalid data directory name: {name!r}")
        p = paths["root"] / name
    p.mkdir(parents=True, exist_ok=True)
    return p


def limit(cfg: dict | None = None, profile: str | None = None) -> dict:
    """The character ceiling for THIS account, and how much to trust it.

    Never hardcode a limit: it is a property of the user's account (free tiers
    cap at 280, Premium does not). Ask the user, then MEASURE it with
    `post.py measure`, which types into the composer and reads the Post button's
    state without ever clicking it.

    Returns {chars, verified, source, fix} so callers can warn instead of
    silently assuming.
    """
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    raw = cfg.get("max_chars")
    verified = bool(cfg.get("max_chars_verified"))
    fix = "run: python scripts/post.py measure --save"
    if not raw:
        return {"chars": ASSUMED_LIMIT, "verified": False,
                "source": f"ASSUMED free-tier minimum ({ASSUMED_LIMIT}), not measured",
                "fix": fix}
    if not verified:
        return {"chars": int(raw), "verified": False,
                "source": f"from config ({int(raw)}), never measured on this account",
                "fix": fix}
    return {"chars": int(raw), "verified": True, "source": "measured on this account",
            "fix": None}


def save_limit(chars: int, premium: bool | None = None, profile: str | None = None) -> dict:
    """Persist a MEASURED ceiling into config.json (used by post.py measure --save)."""
    cfg_path = resolve_paths(profile=profile)["config"]
    cfg: dict[str, Any] = {}
    if cfg_path.exists():
        cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
    cfg["max_chars"] = int(chars)
    cfg["max_chars_verified"] = True
    if premium is None:
        premium = int(chars) > ASSUMED_LIMIT
    cfg["premium"] = bool(premium)
    saved = save(cfg, profile=profile)
    return {"max_chars": cfg["max_chars"], "premium": cfg["premium"],
            "max_chars_verified": True, "saved_to": str(saved)}


def tzinfo(cfg: dict[str, Any] | None = None, profile: str | None = None):
    """The timezone slots are interpreted in."""
    from datetime import datetime, timedelta, timezone
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    name = (cfg.get("timezone") or "local")
    if name and name.lower() != "local":
        try:
            from zoneinfo import ZoneInfo
            return ZoneInfo(name)
        except Exception:
            pass
    return datetime.now().astimezone().tzinfo or timezone(timedelta(0))


def get_platforms(cfg: dict | None = None, profile: str | None = None) -> dict[str, Any]:
    """Return configured platforms mapping with backwards compatibility.
    
    If legacy top-level keys ('handle', 'premium', 'max_chars') are present,
    they are automatically synced into the 'platforms.x' structure.
    """
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    platforms = dict(cfg.get("platforms") or {})
    x_cfg = dict(platforms.get("x") or {})

    # Backward compatibility: populate x fields from root if missing
    if not x_cfg.get("handle") and cfg.get("handle"):
        x_cfg["handle"] = cfg["handle"]
    if x_cfg.get("premium") is None and cfg.get("premium") is not None:
        x_cfg["premium"] = cfg["premium"]
    if x_cfg.get("max_chars") is None and cfg.get("max_chars") is not None:
        x_cfg["max_chars"] = cfg["max_chars"]
    if "enabled" not in x_cfg:
        x_cfg["enabled"] = True

    platforms["x"] = x_cfg
    return platforms


def get_active_adapters(cfg: dict | None = None, profile: str | None = None) -> list[Any]:
    """Instantiate and return PlatformAdapter objects for all enabled platforms."""
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    platforms = get_platforms(cfg, profile=profile) if profile is not None else get_platforms(cfg)
    adapters = []

    # 1. X (Twitter)
    if platforms.get("x", {}).get("enabled", True):
        from adapters.x import XAdapter
        adapters.append(XAdapter())

    # 2. Bluesky
    bsky_cfg = platforms.get("bluesky", {})
    if bsky_cfg.get("enabled", False):
        from adapters.bluesky import BlueskyAdapter
        ident = bsky_cfg.get("identifier")
        pwd_env = bsky_cfg.get("app_password_env", "BSKY_APP_PASSWORD")
        pwd = get_env(pwd_env, profile=profile) or bsky_cfg.get("app_password")
        adapters.append(BlueskyAdapter(identifier=ident, app_password=pwd))

    # 3. LinkedIn
    link_cfg = platforms.get("linkedin", {})
    if link_cfg.get("enabled", False):
        from adapters.linkedin import LinkedInAdapter
        adapters.append(LinkedInAdapter())

    # 4. Meta Threads
    threads_cfg = platforms.get("threads", {})
    if threads_cfg.get("enabled", False):
        from adapters.threads import ThreadsAdapter
        adapters.append(ThreadsAdapter())

    return adapters


def get_browser_config(cfg: dict | None = None, profile: str | None = None) -> dict[str, Any]:
    """Return the browser automation configuration."""
    if cfg is None:
        cfg = _load_cfg(profile=profile)
    return cfg.get("browser", {})

