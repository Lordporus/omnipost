"""Tier 4 E2E Tests: Full realistic end-to-end application workflows (6 scenarios)."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import pytest

from tests.e2e.conftest import (
    REPO_ROOT,
    assert_doctor_cli_json,
    make_valid_png_bytes,
    route_https_to_mock,
)


def _has_nonempty_draft_text(obj: Any) -> bool:
    if isinstance(obj, str):
        return len(obj.strip()) >= 10
    if isinstance(obj, dict):
        return any(_has_nonempty_draft_text(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_nonempty_draft_text(v) for v in obj)
    return False


def _has_positive_metric(obj: Any) -> bool:
    if isinstance(obj, bool):
        return False
    if isinstance(obj, (int, float)):
        return obj >= 1
    if isinstance(obj, dict):
        return any(_has_positive_metric(v) for v in obj.values())
    if isinstance(obj, list):
        return any(_has_positive_metric(v) for v in obj)
    return False


def _seed_profile(
    isolated_home: Path,
    profile: str,
    *,
    extra: dict[str, Any] | None = None,
    env_text: str | None = None,
) -> Path:
    prof_dir = isolated_home / ".omnipost" / "profiles" / profile
    prof_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "handle": f"{profile}_handle",
        "premium": False,
        "max_chars": 280,
        "platforms": {
            "x": {"enabled": True, "handle": f"{profile}_x", "premium": False, "max_chars": 280},
            "bluesky": {"enabled": True, "identifier": f"{profile}.bsky.social"},
            "linkedin": {
                "enabled": True,
                "profile_url": f"https://www.linkedin.com/in/{profile}",
                "min_gap_hours": 3.5,
            },
            "threads": {"enabled": False},
        },
        "slots": ["13:00", "17:00", "21:30"],
        "browser": {"port": 9222, "profile_dir": "", "chrome_path": "", "headless": False},
    }
    if extra:
        cfg.update(extra)
    (prof_dir / "config.json").write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if env_text is not None:
        (prof_dir / ".env").write_text(env_text, encoding="utf-8")
    return prof_dir


# Workflow 1: Fresh Client Workspace Onboarding & Dry-Run Cycle
def test_t4_workflow1_fresh_client_onboarding_and_dry_run_cycle(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    acme_dir = isolated_home / ".omnipost" / "profiles" / "acme"
    wizard_stdin = "\n".join(["", "", "", "", "local", "", "", "n", "n", "", "", "none", "y", "n", "n"]) + "\n"

    init_proc = cli_runner(["init", "--profile", "acme"], input_text=wizard_stdin, timeout=15.0)
    assert init_proc.returncode == 0, f"init failed: {init_proc.stderr!r}\n{init_proc.stdout!r}"
    assert (acme_dir / "config.json").exists()
    assert (acme_dir / "state.json").exists()
    assert (acme_dir / ".env").exists()

    doc_proc = cli_runner(["doctor", "--profile", "acme", "--no-live", "--json"])
    assert_doctor_cli_json(doc_proc)

    post_proc = cli_runner(
        ["post", "--profile", "acme", "--topic", "Deterministic state machines", "--dry-run"],
        env={"GEMINI_API_KEY": "mock-gemini-key", "OMNIPOST_X_ACCESS_TOKEN": "mock-x-tok"},
        mock_server=mock_http_server,
    )
    assert post_proc.returncode == 0, f"post --dry-run failed: {post_proc.stderr!r}\n{post_proc.stdout!r}"
    assert mock_http_server.requests_for("/2/tweets") == []
    assert mock_http_server.requests_for("/rest/posts") == []
    assert mock_http_server.requests_for("createRecord") == []


# Workflow 2: Polar.sh License Activation, doctor Reporting, 14-Day Offline Grace & Expiry
def test_t4_workflow2_polar_license_lifecycle_activation_grace_expiry(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    from omnipost import license as lic

    _seed_profile(isolated_home, "wf2_acct")

    act_proc = cli_runner(
        ["activate", "PRO-WF2-KEY"],
        env={"OMNIPOST_POLAR_ORGANIZATION_ID": "org_wf2"},
        mock_server=mock_http_server,
    )
    assert act_proc.returncode == 0, f"activate failed: {act_proc.stderr!r}\n{act_proc.stdout!r}"
    assert len(mock_http_server.requests_for("/v1/customer-portal/license-keys/activate")) == 1

    cache_path = isolated_home / ".omnipost" / "license.json"
    assert cache_path.exists()
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    assert cached["tier"] == "pro"
    assert cached["machine_id"] == lic.get_machine_fingerprint()
    assert "validated_at" in cached and "expires_grace_at" in cached

    doc_pro = cli_runner(["doctor", "--profile", "wf2_acct", "--no-live", "--json"])
    assert_doctor_cli_json(doc_pro, expected_tier="pro")

    # Day 13: still within 14-day offline grace
    day13 = datetime.now(timezone.utc) - timedelta(days=13)
    cached["validated_at"] = day13.isoformat()
    cached["expires_grace_at"] = (day13 + timedelta(days=14)).isoformat()
    cache_path.write_text(json.dumps(cached), encoding="utf-8")
    assert lic.get_license_tier() == "pro"
    assert lic.require_tier("pro")(lambda: "still_pro")() == "still_pro"

    # Day 15: grace expired -> downgrades to free, require_tier("pro") raises, Phase 1 doctor stays unblocked
    day15 = datetime.now(timezone.utc) - timedelta(days=15)
    cached["validated_at"] = day15.isoformat()
    cached["expires_grace_at"] = (day15 + timedelta(days=14)).isoformat()
    cache_path.write_text(json.dumps(cached), encoding="utf-8")
    assert lic.get_license_tier() == "free"
    with pytest.raises(lic.LicenseError):
        lic.require_tier("pro")(lambda: "should_fail")()

    doc_free = cli_runner(["doctor", "--profile", "wf2_acct", "--no-live", "--json"])
    assert_doctor_cli_json(doc_free, expected_tier="free")


# Workflow 3: Multi-Channel Dual-Mode Publishing Pipeline (X v2 + LinkedIn REST + Bluesky XRPC)
def test_t4_workflow3_multi_channel_dual_mode_publishing_pipeline(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from adapters.base import PublishPayload
    from adapters.bluesky import BlueskyAdapter
    from adapters.linkedin import LinkedInAdapter
    from adapters.x import XAdapter
    from scripts import browser

    prof_dir = _seed_profile(
        isolated_home,
        "syndicate",
        extra={
            "platforms": {
                "x": {"enabled": True, "handle": "syndicate_x", "premium": False, "max_chars": 280},
                "linkedin": {
                    "enabled": True,
                    "person_urn": "urn:li:person:syndicate99",
                    "min_gap_hours": 3.5,
                },
                "bluesky": {"enabled": True, "identifier": "syndicate.bsky.social"},
            }
        },
        env_text=(
            "OMNIPOST_X_ACCESS_TOKEN=wf3-x-bearer\n"
            "OMNIPOST_LINKEDIN_ACCESS_TOKEN=wf3-li-bearer\n"
            "BSKY_IDENTIFIER=syndicate.bsky.social\n"
            "BSKY_APP_PASSWORD=wf3-bsky-app-pw\n"
        ),
    )
    monkeypatch.setenv("OMNIPOST_PROFILE", "syndicate")
    route_https_to_mock(monkeypatch, mock_http_server)
    monkeypatch.setattr(
        browser,
        "ensure_chrome",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("CDP MUST NOT run when official creds exist")),
    )

    infocard = tmp_path / "infocard.png"
    infocard.write_bytes(make_valid_png_bytes())

    x_res = XAdapter().publish(PublishPayload(text="State machines > prompt soup https://example.com"))
    li_res = LinkedInAdapter().publish(PublishPayload(text="Production architecture lessons learned"))
    bsky_res = BlueskyAdapter().publish(
        PublishPayload(text="🚀 Release v4.0 https://example.com", media_paths=[infocard])
    )

    assert x_res.success is True and x_res.platform == "x"
    assert li_res.success is True and li_res.platform == "linkedin"
    assert bsky_res.success is True and bsky_res.platform == "bluesky"

    x_reqs = mock_http_server.requests_for("/2/tweets")
    li_reqs = mock_http_server.requests_for("/rest/posts")
    bsky_sess = mock_http_server.requests_for("com.atproto.server.createSession")
    bsky_blob = mock_http_server.requests_for("com.atproto.repo.uploadBlob")
    bsky_rec = mock_http_server.requests_for("com.atproto.repo.createRecord")

    assert len(x_reqs) == 1 and x_reqs[0].headers["authorization"] == "Bearer wf3-x-bearer"
    assert len(li_reqs) == 1 and li_reqs[0].headers.get("x-restli-protocol-version") == "2.0.0"
    assert "linkedin-version" in li_reqs[0].headers
    assert li_reqs[0].json_body["author"] == "urn:li:person:syndicate99"
    assert len(bsky_sess) == 1 and len(bsky_blob) == 1 and len(bsky_rec) == 1
    assert bsky_rec[0].json_body["record"]["facets"]
    assert (prof_dir / "state.json").exists()


# Workflow 4: LinkedIn Partial Credential CDP Fallback & Cross-Profile Rate-Limit Isolation
def test_t4_workflow4_linkedin_partial_creds_cdp_fallback_and_profile_isolation(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    dir_a = _seed_profile(
        isolated_home,
        "partial_a",
        env_text="OMNIPOST_LINKEDIN_ACCESS_TOKEN=li-token-without-urn\n",
    )
    dir_b = _seed_profile(
        isolated_home,
        "complete_b",
        extra={"platforms": {"linkedin": {"enabled": True, "person_urn": "urn:li:person:completeB", "min_gap_hours": 4.0}}},
        env_text="OMNIPOST_LINKEDIN_ACCESS_TOKEN=li-token-with-urn\n",
    )
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_hits = 0

    def _cdp_stub(*a, **kw):
        nonlocal cdp_hits
        cdp_hits += 1
        raise RuntimeError("CDP_PARTIAL_CRED_SENTINEL")

    monkeypatch.setattr(browser, "ensure_chrome", _cdp_stub)

    # Profile A lacks person_urn -> must NOT hit /rest/posts, must fall back to CDP
    monkeypatch.setenv("OMNIPOST_PROFILE", "partial_a")
    try:
        res_a = LinkedInAdapter().publish(PublishPayload(text="Partial creds go CDP"))
        assert cdp_hits == 1 or "CDP_PARTIAL_CRED_SENTINEL" in str(res_a.error)
    except RuntimeError as exc:
        assert "CDP_PARTIAL_CRED_SENTINEL" in str(exc)
    assert mock_http_server.requests_for("/rest/posts") == []
    assert not (dir_a / "state.json").exists()

    # Profile B has both token + person_urn -> succeeds via /rest/posts and writes only profiles/complete_b/state.json
    monkeypatch.setenv("OMNIPOST_PROFILE", "complete_b")
    res_b = LinkedInAdapter().publish(PublishPayload(text="Complete creds go REST"))
    assert res_b.success is True
    assert len(mock_http_server.requests_for("/rest/posts")) == 1
    assert (dir_b / "state.json").exists()
    assert not (dir_a / "state.json").exists()


# Workflow 5: Full End-to-End Stdio MCP Agent Session
def test_t4_workflow5_full_stdio_mcp_agent_session(
    isolated_home: Path, mcp_client_factory, mock_http_server
) -> None:
    prof_dir = _seed_profile(isolated_home, "agent1")
    (prof_dir / "state.json").write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "posts": [
                    {
                        "id": "post-agent1-01",
                        "date": "2026-12-07",
                        "slot": "13:00",
                        "outcomes": {"x": {"success": True, "verified": True}},
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with mcp_client_factory(
        profile="agent1",
        env={"GEMINI_API_KEY": "mock-gemini", "OMNIPOST_X_ACCESS_TOKEN": "agent1-x-token"},
        mock_server=mock_http_server,
    ) as client:
        init_res = client.request(
            "initialize",
            {"protocolVersion": "2024-11-05", "capabilities": {}, "clientInfo": {"name": "agent", "version": "1.0"}},
            req_id=1,
        )
        assert "serverInfo" in init_res["result"]
        client.send_notification("notifications/initialized")

        tools_res = client.request("tools/list", req_id=2)
        assert {t["name"] for t in tools_res["result"]["tools"]} == {
            "doctor",
            "draft_post",
            "capture_repo",
            "publish_post",
            "get_analytics",
        }

        doc_res = client.call_tool("doctor", {"no_live": True}, req_id=3)
        assert doc_res["result"].get("isError") is False
        doc_parsed = json.loads(doc_res["result"]["content"][0]["text"])
        assert isinstance(doc_parsed, (dict, list)) and len(doc_parsed) >= 1
        assert any(k in json.dumps(doc_parsed).lower() for k in ("check", "status", "python", "config", "license"))

        draft_res = client.call_tool(
            "draft_post",
            {"topic": "Zero-dependency MCP servers", "platforms": ["x"]},
            req_id=4,
        )
        assert draft_res["result"].get("isError") is False
        draft_parsed = json.loads(draft_res["result"]["content"][0]["text"])
        assert isinstance(draft_parsed, dict) and len(draft_parsed) >= 1
        assert _has_nonempty_draft_text(draft_parsed)

        # Omit dry_run -> MUST default to dry_run=True and never post live
        pub_res = client.call_tool(
            "publish_post",
            {"text": "Dry run safety check in MCP workflow", "platforms": ["x"]},
            req_id=5,
        )
        assert pub_res["result"].get("isError") is False
        pub_parsed = json.loads(pub_res["result"]["content"][0]["text"])
        assert pub_parsed.get("dry_run") is True, f"Expected dry_run=True strictly, got {pub_parsed!r}"
        assert mock_http_server.requests_for("/2/tweets") == []

        ana_res = client.call_tool("get_analytics", {}, req_id=6)
        assert ana_res["result"].get("isError") is False
        ana_parsed = json.loads(ana_res["result"]["content"][0]["text"])
        assert isinstance(ana_parsed, dict) and len(ana_parsed) >= 1
        assert _has_positive_metric(ana_parsed)
        assert "x" in json.dumps(ana_parsed).lower()

        rc, _stderr = client.close()
        assert rc == 0


# Workflow 6: Backward-Compatible Legacy Root Workspace + Multi-Client Isolation + schedule --status
def test_t4_workflow6_legacy_root_compatibility_multi_client_and_schedule(
    isolated_home: Path, cli_runner
) -> None:
    from scripts import settings

    # Backward-compatible read-only resolution against existing v3.0 root workspace
    default_paths = settings.resolve_paths(None)
    named_default = settings.resolve_paths("default")
    if (REPO_ROOT / "config.json").exists():
        assert default_paths["config"].resolve() == (REPO_ROOT / "config.json").resolve()
        assert default_paths["state"].resolve() == (REPO_ROOT / "state.json").resolve()
        root_cfg = settings.load(required=True, profile=None)
        assert isinstance(root_cfg, dict) and "platforms" in root_cfg
    else:
        assert default_paths["config"].name == "config.json"
        assert default_paths["state"].name == "state.json"
    assert named_default["config"].resolve() == default_paths["config"].resolve()

    # Multi-client isolation (clientA vs clientB)
    settings.save({"handle": "client_a_handle", "platforms": {"x": {"enabled": True}}}, profile="clientA")
    settings.save({"handle": "client_b_handle", "platforms": {"bluesky": {"enabled": True}}}, profile="clientB")
    assert settings.load(profile="clientA")["handle"] == "client_a_handle"
    assert settings.load(profile="clientB")["handle"] == "client_b_handle"
    assert settings.data_dir("shots", profile="clientA") != settings.data_dir("shots", profile="clientB")

    sched_proc = cli_runner(["schedule", "--profile", "clientA", "--status"])
    assert sched_proc.returncode == 0, f"schedule --status failed: {sched_proc.stderr!r}"

    help_proc = cli_runner(["--help"])
    assert help_proc.returncode == 0
    for cmd in ("init", "post", "schedule", "doctor", "mcp", "activate"):
        assert cmd in help_proc.stdout
