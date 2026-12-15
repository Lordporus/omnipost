"""Unified Command Line Interface for OmniPost V2.0.

Provides simple, human-friendly commands for all OmniPost operations:
  omnipost post              # Autonomously harvest, draft, and publish
  omnipost post --dry-run    # Preview generated post in terminal
  omnipost post --topic "..."# Turn a specific topic or URL into multi-platform posts
  omnipost doctor            # Check environment, browser, and accounts readiness
  omnipost setup             # Interactive setup and onboarding wizard
  omnipost browser start     # Launch automation browser session
  omnipost browser status    # Check browser CDP status and open tabs
  omnipost plan              # View or generate today's schedule plan
  omnipost daemon            # Run background scheduled autoposting
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))


def _resolve_slot_pillars(cfg: dict[str, Any], slot: str | None) -> list[str]:
    """Return configured pillar key(s) for the given slot."""
    if not slot:
        return []
    rotation = cfg.get("pillar_rotation")
    if not isinstance(rotation, dict):
        return []
    val = rotation.get(slot)
    if isinstance(val, list):
        return [str(v).strip() for v in val if str(v).strip()]
    if isinstance(val, str) and val.strip():
        return [val.strip()]
    return []


def _select_pillar_candidates(
    swipe_items: list[dict[str, Any]],
    target_pillars: list[str],
) -> list[dict[str, Any]]:
    """Filter swipe items to those matching target_pillars, falling back gracefully."""
    if not target_pillars or not swipe_items:
        return swipe_items
    matched = [
        item
        for item in swipe_items
        if str(item.get("pillar") or "").strip() in target_pillars
        or ("github_repo" in target_pillars and bool(item.get("repo_url")))
    ]
    return matched if matched else swipe_items


def _cmd_post(args: argparse.Namespace) -> int:
    """Execute the flagship post workflow."""
    from scripts import due, generate, llm, publish_now, repurpose, settings, validator
    from scripts.browser_daemon import ensure_browser_running
    from scripts.platform_limits import LIMITS, count_for, validate

    cfg = settings.load()
    today = datetime.datetime.now().strftime("%Y-%m-%d")

    # 1. Custom text direct publish
    if args.text:
        return publish_now.main_with_args(
            text=args.text,
            dry_run=args.dry_run,
            platforms=args.platforms,
            force=args.force,
            allow_text_only=True,
        )

    # 2. Existing draft publish
    if args.draft:
        return publish_now.main_with_args(
            draft=args.draft,
            slot=args.slot,
            dry_run=args.dry_run,
            platforms=args.platforms,
            force=args.force,
            allow_text_only=True,
        )

    # 3. Custom Topic or Full Autonomous Harvest -> Draft -> Post
    print("=" * 60)
    print("OmniPost Autonomous Engine")
    print("=" * 60)

    if not args.dry_run:
        print("[1/4] Ensuring browser CDP automation is online...")
        ensure_browser_running()

    print("[2/4] Sourcing intelligence & selecting high-friction topic...")
    topic_data: dict[str, Any] | None = None
    selected_item: dict[str, Any] | None = None
    target_pillars = _resolve_slot_pillars(cfg, getattr(args, "slot", None))
    voice_profile = llm.load_voice_profile()

    if args.topic:
        print(f"  -> Using custom topic input: {args.topic[:80]}...")
        topic_title = args.topic.strip()
        is_github = "github.com/" in topic_title.lower()
        custom_item = {
            "title": topic_title[:120],
            "source": "custom_user_topic",
            "url": topic_title if topic_title.startswith(("http://", "https://")) else "https://omnipost.local",
            "score": 250,
            "summary": (
                f"Engineering analysis and practical production lessons on {topic_title}. "
                "How real-world systems fail, how to design resilience, and the architectural principles "
                "that actually work in high-scale production environments."
            ),
        }
        if is_github:
            custom_item["repo_url"] = topic_title
            custom_item["pillar"] = "github_repo"
        selected_item = custom_item
        ok, res = llm.generate_topic_with_llm(
            items=[custom_item],
            kind="tech_insight",
            voice_profile=voice_profile,
        )
        if ok and isinstance(res, dict):
            topic_data = res
        else:
            print("  -> LLM generation offline or unavailable; applying deterministic synthesis...")
            try:
                topic_data = generate.generate_heuristic_topic("tech_insight", [custom_item])
            except Exception:
                topic_data = {
                    "headline": topic_title[:100],
                    "category": "TECH INSIGHT",
                    "body": (
                        f"Most teams approach {topic_title} from theoretical assumptions.\n\n"
                        "In production, distributed race conditions, missing timeout bounds, and "
                        "untracked state corruption quickly expose brittle designs."
                    ),
                    "points": [
                        "Never trust external I/O without strict timeouts and atomic retries.",
                        "Enforce deterministic state machines over unbounded heuristic loops.",
                        "Verify every step with live read-back verification before proceeding.",
                    ],
                    "takeaway": f"Robust engineering with {topic_title} comes down to verified state and fail-closed safety.",
                }
    else:
        # Autonomous discovery from swipe
        swipe_items = generate.load_daily_swipe(today)
        if not swipe_items:
            print("  -> Harvesting live intelligence from Hacker News & RSS feeds...")
            try:
                from scripts import research
                res_data = research.collect(hours=36, skip=("x", "reddit"))
                swipe_items = res_data.get("items", [])
                if swipe_items:
                    swipe_path = (
                        ROOT / "swipe" / f"{today}.json"
                        if ROOT != Path(__file__).resolve().parent.parent
                        else settings.data_dir("swipe") / f"{today}.json"
                    )
                    swipe_path.parent.mkdir(parents=True, exist_ok=True)
                    swipe_path.write_text(json.dumps(res_data, indent=2, ensure_ascii=False), encoding="utf-8")
                    print(f"  -> Harvested {len(swipe_items)} intelligence candidates from feeds.")
            except Exception as e:
                print(f"  -> Live harvest error ({e}), falling back to cached swipe...")
                swipe_items = []

        if not swipe_items:
            print("  -> No feed items available; utilizing high-friction builder patterns...")
            fallback_seed = {
                "title": "Why deterministic state machines beat unbounded LLM loops in production",
                "source": "curated_builder_signal",
                "url": "https://omnipost.local/patterns",
                "score": 300,
                "summary": (
                    "Why deterministic finite state machines beat unbounded LLM loops in production. "
                    "How real systems fail when agents loop without terminal states, and why explicit "
                    "state transition ledgers are required for multi-platform reliability."
                ),
            }
            swipe_items = [fallback_seed]

        candidate_items = _select_pillar_candidates(swipe_items, target_pillars)
        recent_fps = generate.load_recent_topic_fingerprints(days=7)
        candidate_items = generate.filter_unseen_items(candidate_items, recent_fps)
        print(f"  -> {len(candidate_items)}/{len(swipe_items)} unseen intelligence candidates evaluated (pillars={target_pillars or 'any'}).")
        # Pick best item passing viral friction score
        topic_data = generate.generate_topic_from_items(
            kind="tech_insight",
            items=candidate_items,
            use_llm=True,
            voice_profile=voice_profile,
        )
        if isinstance(topic_data, dict):
            src_url = str(topic_data.get("source_url") or topic_data.get("url") or "").strip()
            selected_item = next(
                (it for it in candidate_items if src_url and str(it.get("url") or "").strip() == src_url),
                candidate_items[0] if candidate_items else None,
            )

    if not topic_data:
        print("[FAIL] Failed to generate structured topic data.")
        return 1

    headline = str(topic_data.get("headline") or "High-Performance Engineering Architecture")
    body = str(topic_data.get("body") or "")
    points = topic_data.get("points") or []
    takeaway = str(topic_data.get("takeaway") or "")
    category = str(topic_data.get("category") or "TECH INSIGHT")

    print(f"\n[3/4] Synthesizing platform-native copy for '{headline}'...")
    raw_platforms = topic_data.get("platforms") or {}

    from scripts.platform_limits import fit

    def _calibrate(plat: str, raw_val: Any, fallback_fn: Any) -> str:
        raw = str(raw_val or "").strip()
        if raw:
            if count_for(plat, raw) > LIMITS[plat]["max"]:
                try:
                    return fit(plat, raw)
                except Exception:
                    pass
            if count_for(plat, raw) >= LIMITS[plat]["min"]:
                return raw
            # If platform-native copy is slightly under min, enrich with takeaway
            # (or keep complete native copy) before falling back to body clipping.
            if takeaway and takeaway.lower() not in raw.lower():
                enriched = f"{raw}\n\n{takeaway}".strip()
                if LIMITS[plat]["min"] <= count_for(plat, enriched) <= LIMITS[plat]["max"]:
                    return enriched
                if count_for(plat, enriched) > LIMITS[plat]["max"]:
                    try:
                        return fit(plat, enriched)
                    except Exception:
                        pass
            if count_for(plat, raw) >= 100:
                return raw
        try:
            return str(fallback_fn()).strip()
        except Exception:
            return raw

    x_copy = _calibrate(
        "x",
        raw_platforms.get("x") or topic_data.get("x"),
        lambda: repurpose.format_x(headline, points, body=body, takeaway=takeaway),
    )
    bsky_copy = _calibrate(
        "bluesky",
        raw_platforms.get("bluesky") or topic_data.get("bluesky"),
        lambda: repurpose.format_bluesky(headline, points, body=body, takeaway=takeaway),
    )
    li_copy = _calibrate(
        "linkedin",
        raw_platforms.get("linkedin") or topic_data.get("linkedin"),
        lambda: repurpose.format_linkedin(headline, body, points, takeaway),
    )
    threads_copy = _calibrate(
        "threads",
        raw_platforms.get("threads") or topic_data.get("threads"),
        lambda: repurpose.format_threads(headline, takeaway, body, points),
    )

    draft_payload = {
        "slot": args.slot or "manual",
        "headline": headline,
        "topic": topic_data,
        "platforms": {
            "x": {"enabled": True, "text": x_copy, "media": [], "media_type": "image"},
            "bluesky": {"enabled": True, "text": bsky_copy, "media": [], "media_type": "image", "tag_source": "category"},
            "linkedin": {"enabled": True, "text": li_copy, "media": [], "media_type": "image", "tag_source": "category"},
            "threads": {"enabled": True, "text": threads_copy, "media": [], "media_type": "image"},
        },
    }

    # Resolve pillar & repo_url for visual asset routing and reply_text/alt_text
    active_pillar = str(
        topic_data.get("pillar")
        or (selected_item.get("pillar") if selected_item else "")
        or (target_pillars[0] if target_pillars else "")
    ).strip()
    repo_url = str(
        topic_data.get("repo_url")
        or (selected_item.get("repo_url") if selected_item else "")
        or ""
    ).strip()

    media_cfg = cfg.get("media") if isinstance(cfg.get("media"), dict) else {}
    linkedin_media_mode = str(media_cfg.get("linkedin") or "none").strip().lower()
    infocard_platforms = [
        str(p).strip().lower()
        for p in (media_cfg.get("infocard_platforms") or ["x", "threads", "bluesky"])
    ]
    author_handle = f"@{cfg.get('handle', 'Lordporus')} • OmniPost"
    slot_tag = (args.slot or "manual").replace(":", "")
    alt_text = f"{headline} — {takeaway or body[:140]}".strip(" —")[:300]

    shot_path: Path | None = None
    if active_pillar == "github_repo" and repo_url and not args.dry_run:
        try:
            from scripts.github_capture import capture_repo_screenshot
            shot_path = capture_repo_screenshot(repo_url)
        except Exception as exc:
            print(f"  -> [WARN] GitHub screenshot capture failed ({exc}); falling back to infocard.")
            shot_path = None

    if shot_path is not None:
        shot_targets = ["x", "threads", "bluesky"]
        if linkedin_media_mode != "carousel":
            shot_targets.append("linkedin")
        for plat in shot_targets:
            draft_payload["platforms"][plat]["media"] = [str(shot_path)]
    else:
        scratch_base = (
            ROOT / "scratch"
            if ROOT != Path(__file__).resolve().parent.parent
            else settings.data_dir("scratch")
        )
        media_paths: list[str] = []
        try:
            from render.cards import generate_topic_cards
            cards_out_dir = scratch_base / "cards" / f"{today}_{slot_tag}"
            card_paths = generate_topic_cards(
                topic_data,
                out_dir=cards_out_dir,
                author=author_handle,
            )
            media_paths = [str(p) for p in (card_paths or [])[:4] if p]
        except Exception as exc:
            print(f"  -> [WARN] Multi-card generation failed ({exc}); falling back to infocard.")
            media_paths = []

        if not media_paths:
            try:
                from render.infocard import create_infocard
                infocard_body = "\n".join(f"• {p}" for p in points[:3]) if points else body[:280]
                infocard_out = scratch_base / "infocards" / f"card_{today}_{slot_tag}.png"
                card_path = create_infocard(
                    title=headline,
                    body=infocard_body,
                    tag=category,
                    author=author_handle,
                    output_path=infocard_out,
                )
                media_paths = [str(card_path)]
            except Exception as exc:
                print(f"  -> [WARN] Infocard generation skipped ({exc}).")

        if media_paths:
            for plat in infocard_platforms:
                if plat in draft_payload["platforms"]:
                    draft_payload["platforms"][plat]["media"] = list(media_paths)

    if linkedin_media_mode == "carousel":
        try:
            from render.carousel import create_carousel_pdf, generate_standard_slides
            slides = generate_standard_slides(topic_data=topic_data, author=author_handle)
            scratch_base = (
                ROOT / "scratch"
                if ROOT != Path(__file__).resolve().parent.parent
                else settings.data_dir("scratch")
            )
            carousel_out = scratch_base / "carousels" / f"carousel_{today}_{slot_tag}.pdf"
            pdf_path = create_carousel_pdf(
                slides=slides,
                title=headline,
                tag=category,
                author=author_handle,
                output_path=carousel_out,
            )
            draft_payload["platforms"]["linkedin"]["media"] = [str(pdf_path)]
            draft_payload["platforms"]["linkedin"]["media_type"] = "carousel"
            draft_payload["platforms"]["linkedin"]["document_title"] = headline[:80]
        except Exception as exc:
            print(f"  -> [WARN] LinkedIn carousel PDF generation skipped ({exc}).")

    if repo_url:
        reply_label = repurpose.extract_reply_text({"repo_url": repo_url})
        if reply_label:
            for plat in ("x", "linkedin", "threads"):
                draft_payload["platforms"][plat]["reply_text"] = reply_label

    if draft_payload["platforms"]["bluesky"]["media"]:
        draft_payload["platforms"]["bluesky"]["alt_text"] = alt_text

    # Save to active draft file (profile-isolated or ~/.omnipost when installed)
    active_profile = (getattr(args, "profile", None) or os.environ.get("OMNIPOST_PROFILE") or "").strip()
    if active_profile and active_profile != "default":
        draft_dir = settings.data_dir("drafts", profile=active_profile)
    elif ROOT != Path(__file__).resolve().parent.parent:
        draft_dir = ROOT / "drafts"
    else:
        draft_dir = settings.data_dir("drafts")
    draft_file = draft_dir / f"{today}_live.json"
    draft_file.parent.mkdir(parents=True, exist_ok=True)
    draft_file.write_text(json.dumps(draft_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    # Display preview table
    print("\n" + "=" * 60)
    print("Content Preview & Humanity Gate")
    print("=" * 60)
    for p_name in ("x", "bluesky", "threads", "linkedin"):
        text = draft_payload["platforms"][p_name]["text"]
        cnt = count_for(p_name, text)
        lim = LIMITS[p_name]
        try:
            validate(p_name, text)
            valid_str = "VALID"
        except Exception as e:
            valid_str = f"INVALID ({e})"
        h_score, _ = validator.score_humanity(text, platform=p_name)
        print(f"[{p_name.upper():<8}] {cnt:>4}/{lim['max']} units | Humanity: {h_score}/100 | {valid_str}")
        print("-" * 60)
        print(text[:280] + ("..." if len(text) > 280 else ""))
        print("-" * 60)

    if args.dry_run:
        print("\n[DRY RUN] Simulation complete. No posts were published.")
        print(f"Draft saved to: {draft_file}")
        return 0

    print("\n[4/4] Broadcasting live to all connected platforms...")
    return publish_now.main_with_args(
        draft=str(draft_file),
        slot=args.slot,
        platforms=args.platforms,
        force=args.force,
        allow_text_only=True,
    )


def _cmd_doctor(args: argparse.Namespace) -> int:
    """Run system diagnostics."""
    from scripts import doctor
    argv = []
    if getattr(args, "live", True):
        argv.append("--live")
    if getattr(args, "json", False):
        argv.append("--json")
    if getattr(args, "healthcheck", False):
        argv.append("--healthcheck")
    return doctor.main(argv)


def _cmd_setup(args: argparse.Namespace) -> int:
    """Run interactive setup wizard."""
    from scripts import wizard
    return wizard.main()


def _cmd_init(args: argparse.Namespace) -> int:
    """Guided v4.0 onboarding: wizard + readiness check."""
    from scripts import wizard
    saved_argv = sys.argv[:]
    new_argv = ["wizard.py"]
    if getattr(args, "non_interactive", False) or not sys.stdin.isatty():
        new_argv.append("--non-interactive")
    if getattr(args, "profile", None):
        new_argv.extend(["--profile", str(args.profile)])
    try:
        sys.argv = new_argv
        rc = wizard.main() or 0
    finally:
        sys.argv = saved_argv
    if rc != 0:
        return rc
    if getattr(args, "schedule", False):
        return _cmd_schedule(argparse.Namespace(install=True, status=False))
    return 0


def _cmd_schedule(args: argparse.Namespace) -> int:
    """Install or inspect silent OS-native scheduled tasks."""
    import platform
    import subprocess

    system = platform.system().lower()
    install = bool(getattr(args, "install", False))

    if system == "windows":
        ps1 = ROOT / "scripts" / "setup_scheduler.ps1"
        if install:
            if ps1.exists():
                res = subprocess.run(
                    ["powershell", "-ExecutionPolicy", "Bypass", "-File", str(ps1)],
                    check=False,
                )
                return res.returncode
            from scripts import settings as _settings
            py_exe = Path(sys.executable)
            pyw_exe = py_exe.with_name("pythonw.exe")
            exec_exe = str(pyw_exe if pyw_exe.exists() else py_exe)
            work_dir = Path.home() / ".omnipost"
            work_dir.mkdir(parents=True, exist_ok=True)
            ps_cmd = (
                f"$S = New-ScheduledTaskSettingsSet -AllowStartIfOnBatteries -DontStopIfGoingOnBatteries; "
                f"$S.WakeToRun = $false; $S.StartWhenAvailable = $false; "
                f"Unregister-ScheduledTask -TaskName 'OmniPost-Slot-1700' -Confirm:$false -ErrorAction SilentlyContinue; "
                f"$RA = New-ScheduledTaskAction -Execute '{exec_exe}' -Argument '-m omnipost.cli radar --per-platform 5 --limit 20 --max-age-days 3 --telegram' -WorkingDirectory '{work_dir}'; "
                f"Register-ScheduledTask -TaskName 'OmniPost-DailyRadar' -Action $RA -Trigger (New-ScheduledTaskTrigger -Daily -At '09:30') -Settings $S -Force | Out-Null; "
                f"$DA = New-ScheduledTaskAction -Execute '{exec_exe}' -Argument '-m scripts.pipeline' -WorkingDirectory '{work_dir}'; "
                f"Register-ScheduledTask -TaskName 'OmniPost-DailyPipeline' -Action $DA -Trigger (New-ScheduledTaskTrigger -Daily -At '11:00') -Settings $S -Force | Out-Null; "
                f"foreach ($Slot in @('13:00','21:30')) {{ "
                f"$Tag = $Slot.Replace(':',''); "
                f"$SA = New-ScheduledTaskAction -Execute '{exec_exe}' -Argument \"-m omnipost.cli post --slot $Slot\" -WorkingDirectory '{work_dir}'; "
                f"Register-ScheduledTask -TaskName \"OmniPost-Slot-$Tag\" -Action $SA -Trigger (New-ScheduledTaskTrigger -Daily -At $Slot) -Settings $S -Force | Out-Null }}; "
                f"$PA = New-ScheduledTaskAction -Execute '{exec_exe}' -Argument '-m omnipost.cli poll --telegram' -WorkingDirectory '{work_dir}'; "
                f"Register-ScheduledTask -TaskName 'OmniPost-WeeklyPoll' -Action $PA -Trigger (New-ScheduledTaskTrigger -Weekly -DaysOfWeek Wednesday -At '17:00') -Settings $S -Force | Out-Null; "
                f"Write-Host 'Silent scheduled tasks registered successfully!'"
            )
            res = subprocess.run(
                ["powershell", "-NoProfile", "-ExecutionPolicy", "Bypass", "-Command", ps_cmd],
                check=False,
            )
            return res.returncode
        res = subprocess.run(
            ["powershell", "-NoProfile", "-Command", "Get-ScheduledTask -TaskName 'OmniPost*' -ErrorAction SilentlyContinue | Select-Object TaskName,State"],
            check=False,
        )
        return res.returncode

    if system == "linux":
        unit = ROOT / "systemd" / "omnipost.service"
        if install:
            print(f"[INFO] Install systemd unit from {unit} via: systemctl --user enable --now omnipost.service")
            return 0
        res = subprocess.run(["systemctl", "--user", "status", "omnipost.service"], check=False)
        return 0 if res.returncode in (0, 3, 4) else res.returncode

    print(f"[INFO] Schedule check ({system}): configure launchd/cron to run 'omnipost post'.")
    return 0


def _cmd_mcp(args: argparse.Namespace) -> int:
    """Start the stdio JSON-RPC 2.0 MCP server."""
    from omnipost import license as lic
    from omnipost import mcp_server
    lic.enforce_tier("pro")
    return mcp_server.serve_stdio()


def _cmd_activate(args: argparse.Namespace) -> int:
    """Activate a Pro/Agency license key (Gumroad or Polar.sh)."""
    from omnipost import license as lic
    res = lic.activate_license(args.key)
    print(f"[OK] Activated {res.get('tier', 'pro').upper()} license (machine={res.get('machine_id')}).")
    return 0


def _cmd_browser(args: argparse.Namespace) -> int:
    """Manage automation browser session."""
    import urllib.request
    from scripts import browser_daemon, settings

    cfg = settings.get_browser_config()
    port = cfg.get("port", 9444)
    raw_action = getattr(args, "action", "status")
    action = "status" if raw_action in ("status", "info") else ("close" if raw_action in ("close", "stop") else "start")

    if action == "start":
        print(f"Starting browser on port {port}...")
        ok = browser_daemon.ensure_browser_running()
        if ok:
            print(f"[OK] Browser is online and listening on http://127.0.0.1:{port}")
            return 0
        print("[FAIL] Failed to start browser. Run 'omnipost doctor' for diagnostics.")
        return 1

    elif action == "status":
        running = browser_daemon.is_browser_running(port=port)
        if not running:
            print(f"[OFFLINE] No browser is currently listening on port {port}.")
            print("Run 'omnipost browser start' to launch it.")
            return 1
        try:
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json/version", timeout=3) as resp:
                v_data = json.loads(resp.read().decode())
                print(f"[ONLINE] {v_data.get('Browser')} is active on port {port}.")
            with urllib.request.urlopen(f"http://127.0.0.1:{port}/json", timeout=3) as resp:
                tabs = json.loads(resp.read().decode())
                pages = [t for t in tabs if t.get("type") == "page"]
                print(f"Open pages ({len(pages)}):")
                for p in pages:
                    print(f"  • {p.get('title', 'Untitled')} -> {p.get('url')}")
            return 0
        except Exception as e:
            print(f"[WARN] Port {port} responded, but error querying CDP: {e}")
            return 1

    elif action == "close":
        print(f"Stopping browser processes on port {port}...")
        browser_daemon.stop_browser_processes(port=port)
        print("[OK] Closed.")
        return 0

    return 0


def _cmd_plan(args: argparse.Namespace) -> int:
    """Show or generate daily schedule plan."""
    from scripts import due
    if getattr(args, "make", False):
        argv = ["make-plan"]
        if args.date:
            argv.extend(["--date", args.date])
        return due.main(argv) or 0
    argv = ["show"]
    if args.date:
        argv.extend(["--date", args.date])
    return due.main(argv) or 0


def _cmd_daemon(args: argparse.Namespace) -> int:
    """Run continuous scheduled autoposting daemon."""
    from scripts import autoposter
    print("Starting OmniPost continuous scheduler daemon...")
    return autoposter.main()


def _cmd_analytics(args: argparse.Namespace) -> int:
    """Audit live profile metrics via CDP and sync winning hooks into voice-samples.md."""
    from scripts import profile_audit
    return profile_audit.run_analytics(sync_samples=not getattr(args, "no_sync", False))


def _cmd_radar(args: argparse.Namespace) -> int:
    """Scan X, LinkedIn, Threads, and Bluesky for high-signal AI/automation leads and reply opportunities."""
    import inspect
    from scripts import profile_audit

    raw_platforms = getattr(args, "platforms", None)
    platforms = (
        [p.strip().lower() for p in str(raw_platforms).split(",") if p.strip()] or None
        if raw_platforms
        else None
    )
    use_llm = not bool(getattr(args, "no_llm", False))

    per_platform = getattr(args, "per_platform", 5)
    max_age_days = getattr(args, "max_age_days", 3.0)
    min_score = getattr(args, "min_score", 35.0)

    kwargs: dict[str, Any] = {
        "limit": getattr(args, "limit", 20),
        "telegram": bool(getattr(args, "telegram", False)),
    }
    try:
        params = inspect.signature(profile_audit.run_radar).parameters
        accepts_var_kw = any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())
    except (TypeError, ValueError):
        params = {}
        accepts_var_kw = True

    if platforms is not None and ("platforms" in params or accepts_var_kw):
        kwargs["platforms"] = platforms
    if not use_llm and ("use_llm" in params or accepts_var_kw):
        kwargs["use_llm"] = False
    if "per_platform" in params or accepts_var_kw:
        kwargs["per_platform"] = int(5 if per_platform is None else per_platform)
    if "max_age_days" in params or accepts_var_kw:
        kwargs["max_age_days"] = float(3.0 if max_age_days is None else max_age_days)
    if "min_score" in params or accepts_var_kw:
        kwargs["min_score"] = float(35.0 if min_score is None else min_score)

    return profile_audit.run_radar(**kwargs)


def _build_weekly_linkedin_poll(topic: str | None = None, duration_days: int = 7) -> dict[str, Any]:
    """Generate a 4-option LinkedIn Poll draft tailored to Applied AI / Voice AI / Automation."""
    focus = (topic or "").strip() or "AI voice agents & n8n production workflows"
    week_num = datetime.date.today().isocalendar().week
    presets = [
        {
            "framing": (
                "Most teams over-index on prompt cleverness before fixing their state & retry layer.\n"
                "Where are your AI agent workflows actually breaking in production?"
            ),
            "question": "Biggest bottleneck in your AI agent workflows right now?",
            "options": [
                "Tool / API reliability",
                "Latency & voice handoff",
                "Eval & silent failures",
                "Client trust / ROI proof",
            ],
        },
        {
            "framing": (
                "Voice AI demos look effortless in 60-second clips, then hit real phone lines and noisy audio.\n"
                "What actually earns the first production automation win for clients?"
            ),
            "question": "Which automation earns client trust fastest?",
            "options": [
                "Lead qualification calls",
                "CRM & n8n back-office",
                "Support triage & routing",
                "Internal ops reporting",
            ],
        },
        {
            "framing": (
                "Multi-agent setups sound great on paper until shared rate limits and retries collide.\n"
                "How are you running agent orchestration in prod today?"
            ),
            "question": "Your go-to orchestration pattern in production?",
            "options": [
                "Single agent + strict tools",
                "Deterministic n8n state flow",
                "Supervisor + worker swarm",
                "Still prototyping locally",
            ],
        },
    ]
    selected = dict(presets[week_num % len(presets)])
    if topic and topic.strip():
        selected["framing"] = (
            f"Zooming in on {focus}:\n"
            "Teams hit very different failure modes depending on where they are in rollout."
        )
        selected["question"] = f"Biggest hurdle with {focus[:80]}?"[:140]
    selected["duration_days"] = duration_days
    selected["cta"] = "Drop your stack or edge case in the comments — curious what's holding up in prod."
    selected["options"] = [opt[:30] for opt in selected["options"][:4]]
    return selected


def _cmd_poll(args: argparse.Namespace) -> int:
    """Generate a weekly 4-option LinkedIn Poll draft and optionally send it to Telegram."""
    from scripts import settings

    cfg = settings.load()
    poll_cfg = cfg.get("weekly_poll") if isinstance(cfg.get("weekly_poll"), dict) else {}
    duration_days = int(poll_cfg.get("duration_days", 7) or 7)
    today = datetime.datetime.now().strftime("%Y-%m-%d")

    poll_data = _build_weekly_linkedin_poll(
        topic=getattr(args, "topic", None),
        duration_days=duration_days,
    )
    poll_payload = {
        "date": today,
        "platform": "linkedin",
        "type": "weekly_poll",
        "slot": str(poll_cfg.get("slot") or "17:00"),
        "day_of_week": str(poll_cfg.get("day_of_week") or "Wednesday"),
        **poll_data,
    }

    active_profile = (getattr(args, "profile", None) or os.environ.get("OMNIPOST_PROFILE") or "").strip()
    if active_profile and active_profile != "default":
        draft_dir = settings.data_dir("drafts", profile=active_profile)
    elif ROOT != Path(__file__).resolve().parent.parent:
        draft_dir = ROOT / "drafts"
    else:
        draft_dir = settings.data_dir("drafts")
    draft_file = draft_dir / f"{today}_linkedin_poll.json"
    draft_file.parent.mkdir(parents=True, exist_ok=True)
    draft_file.write_text(json.dumps(poll_payload, indent=2, ensure_ascii=False), encoding="utf-8")

    options_block = "\n".join(f"  {i}. {opt}" for i, opt in enumerate(poll_payload["options"], 1))
    formatted = (
        f"{poll_payload['framing']}\n\n"
        f"Poll Question: {poll_payload['question']}\n"
        f"{options_block}\n"
        f"Duration: {poll_payload['duration_days']} days\n\n"
        f"{poll_payload['cta']}"
    )

    if getattr(args, "json", False):
        print(json.dumps(poll_payload, indent=2, ensure_ascii=False))
    else:
        print("=" * 60)
        print("Weekly LinkedIn Poll Draft")
        print("=" * 60)
        print(formatted)
        print(f"\nSaved to: {draft_file}")

    send_telegram = bool(getattr(args, "telegram", False)) and not bool(getattr(args, "dry_run", False))
    if send_telegram:
        from scripts import notify_webhook
        sent = notify_webhook.dispatch_webhook(
            event_type="weekly_poll",
            title=f"Weekly LinkedIn Poll Draft ({today})",
            message=formatted,
            metadata={"draft": str(draft_file), "slot": poll_payload["slot"]},
        )
        print(f"[TELEGRAM] {'Sent' if sent else 'Skipped (not configured)'}")
    return 0


def build_parser() -> argparse.ArgumentParser:
    """Build the root argument parser."""
    profile_parent = argparse.ArgumentParser(add_help=False)
    profile_parent.add_argument("--profile", help="Isolated workspace profile name under ~/.omnipost/profiles/<name>/")

    parser = argparse.ArgumentParser(
        prog="omnipost",
        description="Autonomous Multi-Platform Thought Leadership Engine for Builders.",
        formatter_class=argparse.RawDescriptionHelpFormatter,
        parents=[profile_parent],
    )
    subparsers = parser.add_subparsers(dest="command", help="Available commands")

    # init (v4.0 primary onboarding)
    p_init = subparsers.add_parser("init", parents=[profile_parent], help="Initialize OmniPost profile, credentials, and optional silent scheduler")
    p_init.add_argument("--non-interactive", action="store_true", help="Use non-interactive defaults")
    p_init.add_argument("--schedule", action="store_true", help="Also register OS-native silent scheduler")
    p_init.set_defaults(func=_cmd_init)

    # post
    p_post = subparsers.add_parser("post", parents=[profile_parent], help="Harvest, synthesize, and publish a post across platforms")
    p_post.add_argument("--dry-run", action="store_true", help="Simulate generation and preview in terminal without publishing")
    p_post.add_argument("--topic", help="Custom topic, seed idea, or URL to synthesize into multi-platform posts")
    p_post.add_argument("--repo", help="GitHub repository URL to capture screenshot and synthesize post")
    p_post.add_argument("--text", help="Uniform text to publish directly")
    p_post.add_argument("--draft", help="Path to draft JSON file to publish")
    p_post.add_argument("--slot", help="Time slot identifier (e.g. 13:00)")
    p_post.add_argument("--platforms", help="Comma-separated platforms to target (e.g. x,linkedin,bluesky,threads)")
    p_post.add_argument("--archetype", choices=["war_story", "contrarian", "framework", "build_in_public"], help="Content archetype")
    p_post.add_argument("--force", action="store_true", help="Override idempotency reservations")
    p_post.set_defaults(func=_cmd_post)

    # drop (alias for post)
    p_drop = subparsers.add_parser("drop", parents=[profile_parent], help="Alias for 'post'")
    p_drop.add_argument("--dry-run", action="store_true")
    p_drop.add_argument("--topic")
    p_drop.add_argument("--repo")
    p_drop.add_argument("--text")
    p_drop.add_argument("--draft")
    p_drop.add_argument("--slot")
    p_drop.add_argument("--platforms")
    p_drop.add_argument("--archetype", choices=["war_story", "contrarian", "framework", "build_in_public"], help="Content archetype")
    p_drop.add_argument("--force", action="store_true")
    p_drop.set_defaults(func=_cmd_post)

    # schedule
    p_sched = subparsers.add_parser("schedule", parents=[profile_parent], help="Install or inspect silent OS-native scheduled posting")
    p_sched.add_argument("--install", action="store_true", help="Register silent OS scheduled tasks")
    p_sched.add_argument("--status", action="store_true", help="Show scheduled task status")
    p_sched.set_defaults(func=_cmd_schedule)

    # doctor
    p_doc = subparsers.add_parser("doctor", parents=[profile_parent], help="Check system readiness, environment, and browser credentials")
    p_doc.add_argument("--no-live", dest="live", action="store_false", help="Skip live network and CDP probes")
    p_doc.add_argument("--json", action="store_true", help="Output JSON results")
    p_doc.add_argument("--healthcheck", action="store_true", help="Exit code 1 if any check fails")
    p_doc.set_defaults(func=_cmd_doctor)

    # mcp
    p_mcp = subparsers.add_parser("mcp", parents=[profile_parent], help="Start stdio JSON-RPC 2.0 MCP server for AI coding agents")
    p_mcp.set_defaults(func=_cmd_mcp)

    # activate
    p_act = subparsers.add_parser("activate", parents=[profile_parent], help="Activate a Pro or Agency license key (Gumroad or Polar.sh)")
    p_act.add_argument("key", help="License key")
    p_act.set_defaults(func=_cmd_activate)

    # setup (v3 backward-compatible alias)
    p_setup = subparsers.add_parser("setup", parents=[profile_parent], help="Interactive setup and credential onboarding wizard")
    p_setup.set_defaults(func=_cmd_setup)

    # browser
    p_browser = subparsers.add_parser("browser", parents=[profile_parent], help="Manage automation browser session and CDP port")
    p_browser.add_argument("action", choices=["start", "status", "info", "close", "stop"], help="Browser action")
    p_browser.set_defaults(func=_cmd_browser)

    # plan
    p_plan = subparsers.add_parser("plan", parents=[profile_parent], help="View or generate today's schedule plan")
    p_plan.add_argument("--date", help="Target date YYYY-MM-DD")
    p_plan.add_argument("--make", "--make-plan", dest="make", action="store_true", help="Generate or regenerate the plan for date")
    p_plan.set_defaults(func=_cmd_plan)

    # daemon
    p_daemon = subparsers.add_parser("daemon", parents=[profile_parent], help="Run the continuous scheduler autoposter service")
    p_daemon.set_defaults(func=_cmd_daemon)

    # analytics
    p_analytics = subparsers.add_parser("analytics", parents=[profile_parent], help="Collect real CDP metrics across profiles and sync winning hooks")
    p_analytics.add_argument("--no-sync", action="store_true", help="Print metrics without updating references/voice-samples.md")
    p_analytics.set_defaults(func=_cmd_analytics)

    # radar
    p_radar = subparsers.add_parser(
        "radar",
        parents=[profile_parent],
        help="Scan X, LinkedIn, Threads, and Bluesky for high-signal AI/automation leads and reply opportunities",
    )
    p_radar.add_argument("--per-platform", type=int, default=5, help="Target opportunities per platform (default: 5)")
    p_radar.add_argument("--limit", type=int, default=20, help="Maximum total opportunities to surface (default: 20)")
    p_radar.add_argument("--max-age-days", type=float, default=3.0, help="Maximum post age in days (default: 3.0)")
    p_radar.add_argument("--min-score", type=float, default=35.0, help="Minimum priority score gate 0-100 (default: 35.0)")
    p_radar.add_argument("--telegram", action="store_true", help="Send formatted radar digest to Telegram")
    p_radar.add_argument("--platforms", help="Optional comma-separated platforms (e.g. x,linkedin,threads,bluesky)")
    p_radar.add_argument("--no-llm", action="store_true", help="Skip LLM intent classification and reply drafting")
    p_radar.set_defaults(func=_cmd_radar)

    # poll
    p_poll = subparsers.add_parser("poll", parents=[profile_parent], help="Generate a weekly 4-option LinkedIn Poll draft")
    p_poll.add_argument("--topic", help="Optional focus topic for the poll")
    p_poll.add_argument("--dry-run", action="store_true", help="Preview draft without sending Telegram notification")
    p_poll.add_argument("--telegram", action="store_true", help="Send the poll draft to Telegram for review")
    p_poll.add_argument("--json", action="store_true", help="Output poll draft as JSON")
    p_poll.set_defaults(func=_cmd_poll)

    return parser


def main(argv: list[str] | None = None) -> int:
    """CLI Entrypoint dispatcher."""
    parser = build_parser()
    args = parser.parse_args(argv)
    prev_profile = os.environ.get("OMNIPOST_PROFILE")
    profile_arg = str(getattr(args, "profile", None) or "").strip()
    has_profile_override = bool(profile_arg)
    if has_profile_override:
        os.environ["OMNIPOST_PROFILE"] = profile_arg
    if getattr(args, "repo", None) and not getattr(args, "topic", None):
        args.topic = args.repo
    if not hasattr(args, "func"):
        parser.print_help()
        if has_profile_override:
            if prev_profile is None:
                os.environ.pop("OMNIPOST_PROFILE", None)
            else:
                os.environ["OMNIPOST_PROFILE"] = prev_profile
        return 0
    try:
        if (
            profile_arg
            and profile_arg.lower() != "default"
            and getattr(args, "command", None) not in ("init", "activate", "doctor")
        ):
            from omnipost import license as lic
            lic.enforce_tier("pro")
        return args.func(args) or 0
    except KeyboardInterrupt:
        print("\n[CANCELLED] Operation aborted by user.")
        return 130
    except Exception as exc:
        print(f"\n[ERROR] {exc}", file=sys.stderr)
        return 1
    finally:
        if has_profile_override:
            if prev_profile is None:
                os.environ.pop("OMNIPOST_PROFILE", None)
            else:
                os.environ["OMNIPOST_PROFILE"] = prev_profile


if __name__ == "__main__":
    sys.exit(main())
