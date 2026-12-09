"""Lightweight stdio JSON-RPC 2.0 MCP Server for OmniPost v4.0.

Exposes 5 safe tools to AI coding agents (Claude Code, Cursor, Antigravity):
- doctor
- draft_post
- capture_repo
- publish_post (defaults to dry_run=True)
- get_analytics
"""
from __future__ import annotations

import contextlib
import json
import sys
from pathlib import Path
from typing import Any, Callable

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))
if str(ROOT / "scripts") not in sys.path:
    sys.path.insert(0, str(ROOT / "scripts"))

SERVER_INFO = {"name": "omnipost-mcp", "version": "4.0.0"}
PROTOCOL_VERSION = "2024-11-05"

TOOLS: list[dict[str, Any]] = [
    {
        "name": "doctor",
        "description": "Check OmniPost environment, browser CDP, and platform session readiness.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "no_live": {"type": "boolean", "default": True, "description": "Skip live network/browser checks."},
                "profile": {"type": "string", "description": "Optional OmniPost profile name."},
            },
        },
    },
    {
        "name": "draft_post",
        "description": "Generate platform-native drafts and Humanity Score preview for a topic without publishing.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "topic": {"type": "string", "description": "Topic, build note, or GitHub URL to draft."},
                "slot": {"type": "string", "description": "Optional slot (e.g. '13:00', '17:00', '21:30')."},
                "profile": {"type": "string", "description": "Optional OmniPost profile name."},
            },
            "required": ["topic"],
        },
    },
    {
        "name": "capture_repo",
        "description": "Capture a verified 1280x720 screenshot of a GitHub repository (with OpenGraph fallback).",
        "inputSchema": {
            "type": "object",
            "properties": {
                "repo_url": {"type": "string", "description": "GitHub repository URL."},
                "out_path": {"type": "string", "description": "Optional output PNG path."},
            },
            "required": ["repo_url"],
        },
    },
    {
        "name": "publish_post",
        "description": "Publish a draft or custom text across platforms. Defaults to dry_run=True for safety.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "text": {"type": "string", "description": "Custom text to publish."},
                "draft": {"type": "string", "description": "Path to a saved draft JSON file."},
                "platforms": {"type": "string", "description": "Comma-separated platforms (e.g. 'x,bluesky')."},
                "dry_run": {"type": "boolean", "default": True, "description": "Simulate without publishing (default: true)."},
                "profile": {"type": "string", "description": "Optional OmniPost profile name."},
            },
        },
    },
    {
        "name": "get_analytics",
        "description": "Retrieve recent OmniPost engagement metrics and post history summary.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "limit": {"type": "integer", "default": 10, "description": "Maximum recent posts to return."},
                "profile": {"type": "string", "description": "Optional OmniPost profile name."},
            },
        },
    },
]


def _apply_profile(args: dict[str, Any]) -> None:
    profile = str(args.get("profile") or "").strip()
    if profile:
        import os
        os.environ["OMNIPOST_PROFILE"] = profile


def _tool_doctor(args: dict[str, Any]) -> dict[str, Any]:
    _apply_profile(args)
    import io
    from scripts import doctor
    no_live = bool(args.get("no_live", True))
    argv = ["--json", "--no-live" if no_live else "--live"]
    if args.get("profile"):
        argv.extend(["--profile", str(args["profile"])])
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf):
        code = doctor.main(argv) or 0
    raw = buf.getvalue().strip()
    checks = []
    if raw:
        try:
            checks = json.loads(raw)
        except Exception:
            print(raw, file=sys.stderr)
    return {"ok": code == 0, "no_live": no_live, "exit_code": code, "checks": checks}


def _tool_draft_post(args: dict[str, Any]) -> dict[str, Any]:
    _apply_profile(args)
    topic_input = str(args.get("topic") or "").strip()
    if not topic_input:
        raise ValueError("topic is required")
    from scripts import generate, platform_limits, repurpose, validator
    item = {
        "title": topic_input[:120],
        "source": "mcp_draft",
        "url": topic_input if topic_input.startswith(("http://", "https://")) else "https://omnipost.local",
        "score": 250,
        "summary": (
            f"Engineering architecture, system latency, and practical production lessons on {topic_input}. "
            "How distributed pipelines, deterministic state machines, and API reliability work in production."
        ),
    }
    topic_data = generate.generate_topic_from_items(
        kind="tech_insight",
        items=[item],
        use_llm=True,
        slot=args.get("slot"),
    )
    poly = repurpose.repurpose_topic(topic_data, slot=args.get("slot"))
    scores = {}
    for plat, pdata in poly.items():
        if isinstance(pdata, dict) and pdata.get("text"):
            h_score, h_issues = validator.score_humanity(pdata["text"], platform=plat)
            try:
                platform_limits.validate(plat, pdata["text"])
                scores[plat] = {
                    "valid": True,
                    "reason": "ok",
                    "humanity_score": h_score,
                    "humanity_issues": h_issues,
                    "text": pdata["text"],
                }
            except Exception as exc:
                scores[plat] = {
                    "valid": False,
                    "reason": str(exc),
                    "humanity_score": h_score,
                    "humanity_issues": h_issues,
                    "text": pdata["text"],
                }
    return {"headline": topic_data.get("headline"), "platforms": scores}


def _tool_capture_repo(args: dict[str, Any]) -> dict[str, Any]:
    _apply_profile(args)
    repo_url = str(args.get("repo_url") or "").strip()
    if not repo_url:
        raise ValueError("repo_url is required")
    from scripts import settings
    from scripts.github_capture import capture_repo_screenshot
    out_raw = args.get("out_path")
    if out_raw:
        out_path = Path(out_raw)
    elif args.get("profile"):
        out_path = settings.resolve_paths(args.get("profile"))["shots"] / "repo_preview.png"
    else:
        out_path = None
    captured = capture_repo_screenshot(repo_url, out_path=out_path)
    return {"ok": captured is not None, "path": str(captured) if captured else None, "repo_url": repo_url}


def _tool_publish_post(args: dict[str, Any]) -> dict[str, Any]:
    _apply_profile(args)
    from scripts import publish_now
    dry_run = bool(args.get("dry_run", True))
    plats = args.get("platforms")
    if isinstance(plats, list):
        plat_list = [str(p).strip().lower() for p in plats if str(p).strip()]
        plats_str = ",".join(plat_list) or None
    elif isinstance(plats, str) and plats.strip():
        plat_list = [p.strip().lower() for p in plats.split(",") if p.strip()]
        plats_str = plats.strip()
    else:
        plat_list = []
        plats_str = None

    # For direct MCP text publishing with dry_run=False, dispatch through adapters
    # directly if no draft file is provided so short agent messages aren't blocked
    # by the 160-char editorial headline/body minimum.
    if not dry_run and args.get("text") and not args.get("draft"):
        from adapters.base import PublishPayload
        from adapters.bluesky import BlueskyAdapter
        from adapters.linkedin import LinkedInAdapter
        from adapters.threads import ThreadsAdapter
        from adapters.x import XAdapter
        from scripts import settings

        cfg = settings.load()
        if not plat_list:
            plat_list = [
                k for k, v in (cfg.get("platforms") or {}).items()
                if isinstance(v, dict) and v.get("enabled")
            ] or ["x"]
        adapter_map = {
            "x": XAdapter,
            "bluesky": BlueskyAdapter,
            "linkedin": LinkedInAdapter,
            "threads": ThreadsAdapter,
        }
        results = {}
        all_ok = True
        for pname in plat_list:
            cls = adapter_map.get(pname)
            if cls is None:
                continue
            res = cls().publish(PublishPayload(text=str(args["text"])))
            results[pname] = {"success": res.success, "verified": res.verified, "url": res.url, "error": res.error}
            if not res.success:
                all_ok = False
        return {"ok": all_ok, "dry_run": False, "exit_code": 0 if all_ok else 1, "results": results}

    import io
    buf = io.StringIO()
    with contextlib.redirect_stdout(buf), contextlib.redirect_stderr(buf):
        code = publish_now.main_with_args(
            text=args.get("text"),
            draft=args.get("draft"),
            platforms=plats_str,
            dry_run=dry_run,
            allow_text_only=True,
        )
    out = buf.getvalue().strip()
    diagnostics = [line.strip() for line in out.splitlines() if line.strip()]
    has_failure_diag = any(
        "Ready to post: False" in line or "Session: FAIL" in line or "Fits limit: False" in line
        for line in diagnostics
    )
    ready = (code == 0) and not has_failure_diag
    return {
        "ok": code == 0,
        "ready": ready,
        "dry_run": dry_run,
        "exit_code": code,
        "diagnostics": diagnostics,
    }


def _tool_get_analytics(args: dict[str, Any]) -> dict[str, Any]:
    _apply_profile(args)
    from scripts import settings
    limit = int(args.get("limit") or 10)
    st_path = settings.resolve_paths(args.get("profile"))["state"]
    if not st_path.exists():
        return {"total_posts": 0, "recent": []}
    data = json.loads(st_path.read_text(encoding="utf-8"))
    posts = data.get("posts") or []
    recent = []
    for p in posts[-limit:]:
        if not isinstance(p, dict):
            continue
        entry = dict(p)
        plats = list((p.get("platforms") or {}).keys()) if isinstance(p.get("platforms"), dict) else []
        if not plats and p.get("platform"):
            plats = [str(p["platform"])]
        if not plats and p.get("tweet_url"):
            plats = ["x"]
        if plats and "platforms" not in entry:
            entry["platforms"] = plats
        recent.append(entry)
    return {"total_posts": len(posts), "recent": recent}


_HANDLERS: dict[str, Callable[[dict[str, Any]], dict[str, Any]]] = {
    "doctor": _tool_doctor,
    "draft_post": _tool_draft_post,
    "capture_repo": _tool_capture_repo,
    "publish_post": _tool_publish_post,
    "get_analytics": _tool_get_analytics,
}


def handle_request(req: dict[str, Any], stderr=None) -> dict[str, Any] | None:
    """Handle one JSON-RPC 2.0 request and return a response dict (or None for notifications)."""
    req_id = req.get("id")
    method = req.get("method")
    params = req.get("params") or {}

    if method == "notifications/initialized":
        return None

    if method == "initialize":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {
                "protocolVersion": PROTOCOL_VERSION,
                "capabilities": {"tools": {}},
                "serverInfo": SERVER_INFO,
            },
        }

    if method == "tools/list":
        return {
            "jsonrpc": "2.0",
            "id": req_id,
            "result": {"tools": TOOLS},
        }

    if method == "tools/call":
        name = str(params.get("name") or "")
        arguments = params.get("arguments") or {}
        handler = _HANDLERS.get(name)
        if handler is None:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "error": {"code": -32602, "message": f"Unknown tool: {name}"},
            }
        try:
            # Guard stdout so print() inside tool helpers never corrupts JSON-RPC framing.
            err_stream = stderr if stderr is not None else sys.stderr
            with contextlib.redirect_stdout(err_stream):
                result_data = handler(arguments)
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps(result_data, ensure_ascii=False)}],
                    "isError": False,
                },
            }
        except Exception as exc:
            return {
                "jsonrpc": "2.0",
                "id": req_id,
                "result": {
                    "content": [{"type": "text", "text": json.dumps({"error": str(exc)})}],
                    "isError": True,
                },
            }

    if req_id is None:
        return None
    return {
        "jsonrpc": "2.0",
        "id": req_id,
        "error": {"code": -32601, "message": f"Method not found: {method}"},
    }


def serve_stdio(stdin=None, stdout=None, stderr=None) -> int:
    """Run the stdio JSON-RPC 2.0 loop."""
    from omnipost.license import enforce_tier
    enforce_tier("pro")
    in_stream = stdin or sys.stdin
    out_stream = stdout or sys.stdout
    for raw_line in in_stream:
        line = raw_line.strip()
        if not line:
            continue
        try:
            req = json.loads(line)
        except json.JSONDecodeError as exc:
            resp = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": str(exc)}}
            out_stream.write(json.dumps(resp) + "\n")
            out_stream.flush()
            continue
        resp = handle_request(req, stderr=stderr)
        if resp is not None:
            out_stream.write(json.dumps(resp, ensure_ascii=False) + "\n")
            out_stream.flush()
    return 0


def serve(profile: str | None = None, stdin=None, stdout=None, stderr=None) -> int:
    """Profile-aware alias for serve_stdio."""
    import os
    prev_profile = os.environ.get("OMNIPOST_PROFILE")
    if profile:
        os.environ["OMNIPOST_PROFILE"] = str(profile).strip()
    try:
        return serve_stdio(stdin=stdin, stdout=stdout, stderr=stderr)
    finally:
        if prev_profile is None:
            os.environ.pop("OMNIPOST_PROFILE", None)
        else:
            os.environ["OMNIPOST_PROFILE"] = prev_profile
