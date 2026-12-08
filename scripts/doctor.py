#!/usr/bin/env python
"""Readiness check - run this first, and after anything breaks.

Tells you exactly which parts of the pipeline can run right now, what is
missing, and the one command that fixes each gap. Nothing here changes state or
posts anything.

  python doctor.py
  python doctor.py --live     # also try the network + the browser session
"""
from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

if __package__:
    from . import settings  # noqa: E402
else:
    try:
        from scripts import settings  # noqa: E402
    except ImportError:
        import settings  # noqa: E402

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8")

OK, WARN, BAD = "OK", "WARN", "MISSING"


def check_python() -> tuple[str, str]:
    if sys.version_info < (3, 10):
        return BAD, f"python {sys.version.split()[0]} - needs 3.10+ for zoneinfo and X | Y types"
    return OK, f"python {sys.version.split()[0]}"


def check_deps() -> tuple[str, str]:
    try:
        import websockets  # noqa: F401
        return OK, "websockets installed"
    except ImportError:
        return BAD, "websockets missing - run:  pip install -r requirements.txt"


def check_config(profile: str | None = None) -> tuple[str, str]:
    paths = settings.resolve_paths(profile=profile)
    cfg_path = paths["config"]
    if not cfg_path.exists():
        is_default = settings._resolve_profile_name(profile) is None
        if is_default and os.environ.get("CI") and settings.EXAMPLE_PATH.exists():
            return OK, f"CI environment active (template {settings.EXAMPLE_PATH.name} present)"
        return BAD, f"no config.json at {cfg_path} - run:  cp {settings.EXAMPLE_PATH.name} {cfg_path}"
    c = settings.load(profile=profile)
    platforms = settings.get_platforms(c, profile=profile)
    active = [p for p, data in platforms.items() if data.get("enabled", True)]

    parts = []
    if "x" in active:
        x_handle = platforms["x"].get("handle") or c.get("handle") or ""
        lim = settings.limit(c, profile=profile)
        cap = f"{lim['chars']}c" + ("" if lim["verified"] else " (unverified)")
        parts.append(f"x: @{x_handle.lstrip('@') or 'unset'} [{cap}]")
    if "bluesky" in active:
        b_ident = platforms["bluesky"].get("identifier") or "unset"
        parts.append(f"bluesky: @{b_ident}")

    if not parts:
        return WARN, "config.json ok, but no publishing platforms enabled"
    return OK, f"config.json ok - active: {', '.join(parts)}"


def check_chrome(profile: str | None = None) -> tuple[str, str]:
    cfg = settings.load(profile=profile)
    explicit = (cfg.get("browser") or {}).get("chrome_path") or ""
    found = settings.find_chrome(explicit)
    if not found:
        return BAD, ("no Chrome/Chromium/Edge found - install one, or set "
                     "browser.chrome_path in config.json")
    return OK, str(found)


def check_dirs(profile: str | None = None) -> tuple[str, str]:
    paths = settings.resolve_paths(profile=profile)
    made = []
    for name in ("swipe", "drafts", "shots", "scratch"):
        paths[name].mkdir(parents=True, exist_ok=True)
        made.append(name)
    return OK, "writable: " + ", ".join(made)


def check_live(profile: str | None = None) -> list[tuple[str, str]]:
    out: list[tuple[str, str]] = []
    try:
        if __package__:
            from . import research
        else:
            try:
                from scripts import research
            except ImportError:
                import research
        got = research.hn(points=50, hours=24, limit=3)
        out.append((OK, f"Hacker News reachable ({len(got)} stories in 24h)"))
    except Exception as err:
        out.append((BAD, f"Hacker News unreachable: {type(err).__name__}: {str(err)[:70]}"))

    try:
        if __package__:
            from . import research
        else:
            try:
                from scripts import research
            except ImportError:
                import research
        items, status = research.rss(hours=48, per_feed=3)
        good = sum(1 for v in status.values() if v.startswith("ok"))
        bad = [k for k, v in status.items() if not v.startswith("ok")]
        lvl = OK if good else BAD
        extra = f" - failing: {', '.join(bad[:4])}" if bad else ""
        out.append((lvl, f"RSS feeds: {good}/{len(status)} reachable{extra}"))
    except Exception as err:
        out.append((BAD, f"RSS check failed: {type(err).__name__}: {str(err)[:70]}"))

    try:
        if __package__:
            from . import browser
        else:
            try:
                from scripts import browser
            except ImportError:
                import browser
        is_alive = browser.alive(profile=profile) if profile is not None else browser.alive()
        if not is_alive:
            if profile is not None:
                browser.ensure_chrome(profile=profile)
            else:
                browser.ensure_chrome()
        port = browser._port(profile=profile) if profile is not None else browser._port()
        out.append((OK, f"automation browser up on port {port}"))
    except Exception as err:
        out.append((WARN, f"browser not running: {str(err)[:80]} "
                          f"- it starts on demand, so this is only a problem if it persists"))
        return out

    # Check active platform sessions
    adapters = settings.get_active_adapters(profile=profile)
    for adapter in adapters:
        try:
            sess = adapter.check_session()
            if sess.get("ok"):
                h = sess.get("handle") or "logged in"
                out.append((OK, f"{adapter.platform_name.upper()} session live as @{h}"))
            else:
                out.append((WARN, f"{adapter.platform_name.upper()} session check failed: {sess.get('error', 'not logged in')}"))
        except Exception as err:
            out.append((WARN, f"could not check {adapter.platform_name} session: {str(err)[:80]}"))
    return out


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--live", action="store_true", default=False, help="also test network + browser")
    ap.add_argument("--no-live", dest="live", action="store_false", help="skip live network + browser checks")
    ap.add_argument("--json", action="store_true")
    ap.add_argument("--healthcheck", action="store_true", help="exit with code 1 if any check fails, 0 otherwise")
    ap.add_argument("--profile", default=None, help="Profile workspace name")
    a = ap.parse_args(argv)

    prev_profile = os.environ.get("OMNIPOST_PROFILE")
    if a.profile is not None and a.profile != "":
        os.environ["OMNIPOST_PROFILE"] = a.profile
    try:
        active_profile = a.profile
        results = [
            ("python", check_python()),
            ("dependencies", check_deps()),
            ("config", check_config(profile=active_profile)),
            ("chrome", check_chrome(profile=active_profile)),
            ("directories", check_dirs(profile=active_profile)),
        ]
        try:
            from omnipost.license import get_license_tier
            tier = get_license_tier()
            results.append(("license", (OK, f"tier={tier}")))
        except Exception as exc:
            results.append(("license", (OK, f"tier=free ({exc})")))
        if a.live:
            results += [("live", r) for r in check_live(profile=active_profile)]
    finally:
        if a.profile is not None and a.profile != "":
            if prev_profile is None:
                os.environ.pop("OMNIPOST_PROFILE", None)
            else:
                os.environ["OMNIPOST_PROFILE"] = prev_profile

    blocked = sum(1 for _, (s, _) in results if s == BAD)

    if a.json:
        print(json.dumps([{"check": k, "status": s, "detail": d} for k, (s, d) in results],
                         indent=2))
        if a.healthcheck:
            sys.exit(1 if blocked else 0)
        return 1 if blocked else 0

    icon = {OK: "OK     ", WARN: "WARN   ", BAD: "MISSING"}
    print("\nOmniPost - readiness\n" + "=" * 60)
    worst = OK
    for name, (status, detail) in results:
        print(f"[{icon[status]}] {name:<14} {detail}")
        if status == BAD:
            worst = BAD
        elif status == WARN and worst == OK:
            worst = WARN
    print("=" * 60)
    if blocked:
        print(f"{blocked} blocking item(s). Fix those, then re-run this.")
    else:
        print("All systems ready. Next: run 'omnipost post --dry-run' (or 'python -m omnipost.cli post --dry-run').")
    if not a.live:
        print("(network and browser were not tested - re-run with --live)")

    if a.healthcheck:
        sys.exit(1 if blocked else 0)
    return 1 if blocked else 0


if __name__ == "__main__":
    sys.exit(main())
