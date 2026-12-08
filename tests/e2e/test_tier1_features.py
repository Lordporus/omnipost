"""Tier 1 E2E Tests: Happy-path feature coverage across F1-F5 (>=25 tests, >=5 per feature area)."""

from __future__ import annotations

import json
import subprocess
import sys
try:
    import tomllib
except ModuleNotFoundError:  # Python 3.10
    import tomli as tomllib  # type: ignore[no-redef]
import zipfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
import pytest

from tests.e2e.conftest import (
    REPO_ROOT,
    assert_doctor_cli_json,
    build_temp_dist,
    inspect_dist_archive,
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


def _seed_profile_config(isolated_home: Path, profile: str, extra: dict[str, Any] | None = None) -> Path:
    prof_dir = isolated_home / ".omnipost" / "profiles" / profile
    prof_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "handle": f"{profile}_handle",
        "premium": False,
        "max_chars": 280,
        "platforms": {
            "x": {"enabled": True, "handle": f"{profile}_x", "premium": False, "max_chars": 280},
            "bluesky": {
                "enabled": True,
                "identifier": f"{profile}.bsky.social",
                "app_password_env": "BSKY_APP_PASSWORD",
            },
            "linkedin": {
                "enabled": True,
                "profile_url": f"https://www.linkedin.com/in/{profile}",
                "min_gap_hours": 3.5,
            },
            "threads": {"enabled": False, "handle": ""},
        },
        "slots": ["13:00", "17:00", "21:30"],
        "browser": {"port": 9222, "profile_dir": "", "chrome_path": "", "headless": False},
    }
    if extra:
        cfg.update(extra)
    cfg_path = prof_dir / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return cfg_path


# ===========================================================================
# F1: Multi-Profile Isolation & Backward Compatibility (6 tests)
# ===========================================================================


def test_f1_resolve_paths_default_preserves_root_config_and_state(isolated_home: Path) -> None:
    from scripts import settings

    expected_keys = {
        "root",
        "config",
        "state",
        "env",
        "browser_profile",
        "drafts",
        "shots",
        "swipe",
        "scratch",
    }
    has_root_cfg = (REPO_ROOT / "config.json").exists()
    for prof in (None, "default"):
        paths = settings.resolve_paths(prof)
        assert expected_keys.issubset(paths.keys())
        if has_root_cfg:
            assert paths["config"].resolve() == (REPO_ROOT / "config.json").resolve()
            assert paths["state"].resolve() == (REPO_ROOT / "state.json").resolve()
        else:
            assert paths["config"].name == "config.json"
            assert paths["state"].name == "state.json"


def test_f1_resolve_paths_named_profile_isolates_all_subpaths(isolated_home: Path) -> None:
    from scripts import settings

    paths = settings.resolve_paths("clientA")
    expected_root = (isolated_home / ".omnipost" / "profiles" / "clientA").resolve()
    assert paths["root"].resolve() == expected_root
    assert paths["config"].resolve() == (expected_root / "config.json").resolve()
    assert paths["state"].resolve() == (expected_root / "state.json").resolve()
    assert paths["env"].resolve() == (expected_root / ".env").resolve()
    assert paths["browser_profile"].resolve() == (expected_root / "browser_profile").resolve()
    assert paths["drafts"].resolve() == (expected_root / "drafts").resolve()
    assert paths["shots"].resolve() == (expected_root / "shots").resolve()
    assert paths["swipe"].resolve() == (expected_root / "swipe").resolve()
    assert paths["scratch"].resolve() == (expected_root / "scratch").resolve()


def test_f1_resolve_paths_reads_omnipost_profile_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import settings

    monkeypatch.setenv("OMNIPOST_PROFILE", "env_workspace")
    paths = settings.resolve_paths()
    expected_root = (isolated_home / ".omnipost" / "profiles" / "env_workspace").resolve()
    assert paths["root"].resolve() == expected_root
    assert paths["config"].resolve() == (expected_root / "config.json").resolve()


def test_f1_save_and_load_profile_roundtrip_leaves_root_untouched(isolated_home: Path) -> None:
    from scripts import settings

    payload = {"handle": "isolated_builder", "max_chars": 280, "platforms": {"x": {"enabled": True}}}
    saved_path = settings.save(payload, profile="roundtrip_prof")
    assert saved_path.resolve() == (
        isolated_home / ".omnipost" / "profiles" / "roundtrip_prof" / "config.json"
    ).resolve()
    assert saved_path.exists()

    loaded = settings.load(required=True, profile="roundtrip_prof")
    assert loaded["handle"] == "isolated_builder"
    assert loaded["platforms"]["x"]["enabled"] is True


def test_f1_profile_helper_functions_resolve_isolated_paths_and_env(isolated_home: Path) -> None:
    from scripts import settings

    prof = "helper_client"
    env_file = settings.env_path(profile=prof)
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("GEMINI_API_KEY=profile-gemini-secret\n", encoding="utf-8")

    expected_base = (isolated_home / ".omnipost" / "profiles" / prof).resolve()
    assert settings.state_path(profile=prof).resolve() == (expected_base / "state.json").resolve()
    assert settings.data_dir("drafts", profile=prof).resolve() == (expected_base / "drafts").resolve()
    assert settings.data_dir("shots", profile=prof).resolve() == (expected_base / "shots").resolve()
    assert settings.profile_dir(profile=prof).resolve() == (expected_base / "browser_profile").resolve()
    assert settings.get_env("GEMINI_API_KEY", profile=prof) == "profile-gemini-secret"


def test_f1_dynamic_profile_switch_isolates_multiple_profiles_in_same_process(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import settings

    settings.save({"handle": "alpha_user"}, profile="alpha")
    settings.save({"handle": "beta_user"}, profile="beta")

    monkeypatch.setenv("OMNIPOST_PROFILE", "alpha")
    assert settings.load()["handle"] == "alpha_user"
    assert settings.state_path().parent.name == "alpha"

    monkeypatch.setenv("OMNIPOST_PROFILE", "beta")
    assert settings.load()["handle"] == "beta_user"
    assert settings.state_path().parent.name == "beta"


# ===========================================================================
# F2: Polar.sh Licensing Boundary & Offline Grace (6 tests)
# ===========================================================================


def test_f2_machine_fingerprint_is_deterministic_sha256(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import socket
    import uuid
    from omnipost import license as lic

    fp1 = lic.get_machine_fingerprint()
    fp2 = lic.get_machine_fingerprint()
    assert fp1 == fp2
    assert len(fp1) == 64
    assert all(c in "0123456789abcdef" for c in fp1)

    monkeypatch.setattr(socket, "gethostname", lambda: "other-build-host")
    monkeypatch.setattr(uuid, "getnode", lambda: 0x112233445566)
    fp3 = lic.get_machine_fingerprint()
    assert fp3 != fp1


def test_f2_activate_license_pro_success_caches_license_json(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    route_https_to_mock(monkeypatch, mock_http_server)
    result = lic.activate_license("PRO-KEY-001", organization_id="org_polar_test")

    reqs = mock_http_server.requests_for("/v1/customer-portal/license-keys/activate")
    assert len(reqs) == 1
    assert reqs[0].method == "POST"
    assert reqs[0].json_body["key"] == "PRO-KEY-001"
    assert reqs[0].json_body["organization_id"] == "org_polar_test"

    cache_path = isolated_home / ".omnipost" / "license.json"
    assert cache_path.exists()
    cached = json.loads(cache_path.read_text(encoding="utf-8"))
    for field in ("key", "tier", "activation_id", "machine_id", "validated_at", "expires_grace_at"):
        assert field in cached
    assert cached["tier"] == "pro"
    assert cached["machine_id"] == lic.get_machine_fingerprint()
    assert result["tier"] == "pro"
    assert lic.get_license_tier() == "pro"


def test_f2_activate_license_agency_tier_and_device_limit_5(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    assert lic.DEVICE_LIMITS == {"pro": 2, "agency": 5}
    assert lic.OFFLINE_GRACE_DAYS == 14

    mock_http_server.set_route(
        "POST",
        "/v1/customer-portal/license-keys/activate",
        status=200,
        json_body={
            "id": "act_agency_001",
            "license_key_id": "lk_agency_001",
            "label": "agency-box",
            "meta": {"tier": "agency"},
            "license_key": {
                "id": "lk_agency_001",
                "key": "AGY-KEY-999",
                "status": "granted",
                "limit_activations": 5,
                "validations": 3,
                "expires_at": None,
                "meta": {"tier": "agency"},
            },
        },
    )
    route_https_to_mock(monkeypatch, mock_http_server)
    res = lic.activate_license("AGY-KEY-999", organization_id="org_agency")
    assert res["tier"] == "agency"
    assert lic.get_license_tier() == "agency"


def test_f2_require_tier_enforces_free_pro_agency_hierarchy(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    route_https_to_mock(monkeypatch, mock_http_server)
    lic.activate_license("PRO-KEY-HIER", organization_id="org_hier")

    @lic.require_tier("free")
    def _free_fn() -> str:
        return "free_ok"

    @lic.require_tier("pro")
    def _pro_fn() -> str:
        return "pro_ok"

    @lic.require_tier("agency")
    def _agency_fn() -> str:
        return "agency_ok"

    assert _free_fn() == "free_ok"
    assert _pro_fn() == "pro_ok"
    with pytest.raises(lic.LicenseError):
        _agency_fn()


def test_f2_get_license_status_returns_structured_diagnostics(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    route_https_to_mock(monkeypatch, mock_http_server)
    lic.activate_license("PRO-KEY-STAT", organization_id="org_stat")
    status = lic.get_license_status()
    assert isinstance(status, dict)
    assert status.get("tier") == "pro"
    assert any(k in status for k in ("active", "valid", "grace_expires_at", "expires_grace_at"))


def test_f2_free_tier_default_is_non_blocking_for_phase1_cli(isolated_home: Path, cli_runner) -> None:
    from omnipost import license as lic

    assert lic.get_license_tier() == "free"
    _seed_profile_config(isolated_home, "phase1_free")
    proc = cli_runner(["doctor", "--profile", "phase1_free", "--no-live", "--json"])
    assert_doctor_cli_json(proc)


# ===========================================================================
# F3: Dual-Mode Adapters & Bluesky ATProto (6 tests)
# ===========================================================================


def test_f3_x_adapter_uses_official_api_v2_when_token_configured(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.x import XAdapter
    from scripts import browser

    _seed_profile_config(isolated_home, "x_api_prof")
    monkeypatch.setenv("OMNIPOST_PROFILE", "x_api_prof")
    monkeypatch.setenv("OMNIPOST_X_ACCESS_TOKEN", "x-oauth2-bearer-secret")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_called = False

    def _forbidden_ensure_chrome(*args, **kwargs):
        nonlocal cdp_called
        cdp_called = True
        raise AssertionError("browser.ensure_chrome() MUST NOT be called when OMNIPOST_X_ACCESS_TOKEN is set")

    monkeypatch.setattr(browser, "ensure_chrome", _forbidden_ensure_chrome)

    result = XAdapter().publish(PublishPayload(text="Hello X API v2 from OmniPost v4.0"))
    assert cdp_called is False
    assert result.platform == "x"
    assert result.success is True
    assert result.post_id == "1800000000000000001"

    reqs = mock_http_server.requests_for("/2/tweets")
    assert len(reqs) == 1
    assert reqs[0].headers.get("authorization") == "Bearer x-oauth2-bearer-secret"
    assert reqs[0].json_body["text"] == "Hello X API v2 from OmniPost v4.0"


def test_f3_x_adapter_falls_back_to_cdp_when_token_absent(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.x import XAdapter
    from scripts import browser

    _seed_profile_config(isolated_home, "x_cdp_prof")
    monkeypatch.setenv("OMNIPOST_PROFILE", "x_cdp_prof")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_entered = False

    def _sentinel_ensure_chrome(*args, **kwargs):
        nonlocal cdp_entered
        cdp_entered = True
        raise RuntimeError("CDP_SENTINEL_INVOKED")

    monkeypatch.setattr(browser, "ensure_chrome", _sentinel_ensure_chrome)

    try:
        res = XAdapter().publish(PublishPayload(text="Fallback to CDP"))
        assert cdp_entered or "CDP_SENTINEL_INVOKED" in str(res.error)
    except RuntimeError as exc:
        assert "CDP_SENTINEL_INVOKED" in str(exc)

    assert mock_http_server.requests_for("/2/tweets") == []


def test_f3_linkedin_adapter_uses_official_rest_when_token_and_urn_configured(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    _seed_profile_config(
        isolated_home,
        "li_api_prof",
        extra={
            "platforms": {
                "linkedin": {
                    "enabled": True,
                    "person_urn": "urn:li:person:builder42",
                    "min_gap_hours": 3.5,
                }
            }
        },
    )
    monkeypatch.setenv("OMNIPOST_PROFILE", "li_api_prof")
    monkeypatch.setenv("OMNIPOST_LINKEDIN_ACCESS_TOKEN", "li-oauth-token-xyz")
    route_https_to_mock(monkeypatch, mock_http_server)

    monkeypatch.setattr(
        browser,
        "ensure_chrome",
        lambda *a, **kw: (_ for _ in ()).throw(AssertionError("CDP should not launch for LinkedIn REST")),
    )

    result = LinkedInAdapter().publish(PublishPayload(text="Architecture insights via REST"))
    assert result.platform == "linkedin"
    assert result.success is True
    assert result.post_id == "urn:li:share:7200000000000000001"

    reqs = mock_http_server.requests_for("/rest/posts")
    assert len(reqs) == 1
    assert reqs[0].headers.get("authorization") == "Bearer li-oauth-token-xyz"
    assert reqs[0].headers.get("x-restli-protocol-version") == "2.0.0"
    assert "linkedin-version" in reqs[0].headers
    assert reqs[0].json_body["author"] == "urn:li:person:builder42"
    assert reqs[0].json_body["commentary"] == "Architecture insights via REST"


def test_f3_linkedin_adapter_falls_back_to_cdp_when_credentials_absent(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    _seed_profile_config(isolated_home, "li_cdp_prof")
    monkeypatch.setenv("OMNIPOST_PROFILE", "li_cdp_prof")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_entered = False

    def _sentinel_ensure_chrome(*args, **kwargs):
        nonlocal cdp_entered
        cdp_entered = True
        raise RuntimeError("CDP_LINKEDIN_SENTINEL")

    monkeypatch.setattr(browser, "ensure_chrome", _sentinel_ensure_chrome)

    try:
        res = LinkedInAdapter().publish(PublishPayload(text="LinkedIn CDP fallback"))
        assert cdp_entered or "CDP_LINKEDIN_SENTINEL" in str(res.error)
    except RuntimeError as exc:
        assert "CDP_LINKEDIN_SENTINEL" in str(exc)

    assert mock_http_server.requests_for("/rest/posts") == []


def test_f3_bluesky_adapter_atproto_xrpc_with_profile_dotenv_and_image_blob(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    from adapters.base import PublishPayload
    from adapters.bluesky import BlueskyAdapter
    from scripts import settings

    _seed_profile_config(isolated_home, "bsky_prof")
    env_file = settings.env_path(profile="bsky_prof")
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text(
        "BSKY_IDENTIFIER=builder.bsky.social\nBSKY_APP_PASSWORD=abcd-efgh-ijkl-mnop\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("OMNIPOST_PROFILE", "bsky_prof")
    route_https_to_mock(monkeypatch, mock_http_server)

    img = tmp_path / "card.png"
    img.write_bytes(make_valid_png_bytes())

    result = BlueskyAdapter().publish(
        PublishPayload(text="Shipped v4.0 https://example.com/v4", media_paths=[img])
    )
    assert result.platform == "bluesky"
    assert result.success is True
    assert result.verified is True
    assert mock_http_server.requests_for("com.atproto.server.createSession")
    assert mock_http_server.requests_for("com.atproto.repo.uploadBlob")
    create_reqs = mock_http_server.requests_for("com.atproto.repo.createRecord")
    assert len(create_reqs) == 1
    record = create_reqs[0].json_body["record"]
    assert record["text"] == "Shipped v4.0 https://example.com/v4"
    assert "facets" in record and len(record["facets"]) >= 1


def test_f3_base_adapter_shots_dir_isolates_per_profile(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters import base as adapter_base
    from scripts import settings

    monkeypatch.setenv("OMNIPOST_PROFILE", "shots_a")
    shots_a = settings.data_dir("shots")
    assert shots_a.resolve() == (isolated_home / ".omnipost" / "profiles" / "shots_a" / "shots").resolve()

    if hasattr(adapter_base, "shots_dir"):
        val_a = adapter_base.shots_dir()
        assert Path(val_a).resolve() == shots_a.resolve()

    monkeypatch.setenv("OMNIPOST_PROFILE", "shots_b")
    shots_b = settings.data_dir("shots")
    assert shots_b.resolve() == (isolated_home / ".omnipost" / "profiles" / "shots_b" / "shots").resolve()
    if hasattr(adapter_base, "shots_dir"):
        val_b = adapter_base.shots_dir()
        assert Path(val_b).resolve() == shots_b.resolve()


# ===========================================================================
# F4: Stdio JSON-RPC 2.0 MCP Server & 5 Safe Tools (6 tests)
# ===========================================================================


def test_f4_mcp_initialize_and_tools_list_exposes_5_tools(
    isolated_home: Path, mcp_client_factory
) -> None:
    _seed_profile_config(isolated_home, "mcp_list")
    with mcp_client_factory(profile="mcp_list") as client:
        init_resp = client.request(
            "initialize",
            {
                "protocolVersion": "2024-11-05",
                "capabilities": {},
                "clientInfo": {"name": "e2e-test", "version": "1.0"},
            },
            req_id=1,
        )
        assert init_resp["jsonrpc"] == "2.0"
        assert init_resp["id"] == 1
        assert "serverInfo" in init_resp["result"]
        assert "capabilities" in init_resp["result"]

        client.send_notification("notifications/initialized")

        list_resp = client.request("tools/list", req_id=2)
        assert list_resp["id"] == 2
        tools = list_resp["result"]["tools"]
        names = {t["name"] for t in tools}
        assert names == {"doctor", "draft_post", "capture_repo", "publish_post", "get_analytics"}
        for tool in tools:
            assert isinstance(tool.get("description"), str) and tool["description"]
            assert isinstance(tool.get("inputSchema"), dict)

        rc, _stderr = client.close()
        assert rc == 0


def test_f4_mcp_tool_doctor_returns_structured_json(
    isolated_home: Path, mcp_client_factory
) -> None:
    _seed_profile_config(isolated_home, "mcp_doc")
    with mcp_client_factory(profile="mcp_doc") as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        resp = client.call_tool("doctor", {"no_live": True}, req_id=2)
        result = resp["result"]
        assert result.get("isError") is False
        text = result["content"][0]["text"]
        parsed = json.loads(text)
        assert isinstance(parsed, (dict, list)) and len(parsed) >= 1
        if isinstance(parsed, list):
            assert all(isinstance(item, dict) and "check" in item and "status" in item for item in parsed)
        else:
            blob = json.dumps(parsed).lower()
            assert any(k in blob for k in ("check", "status", "python", "config", "license"))
        rc, _ = client.close()
        assert rc == 0


def test_f4_mcp_tool_draft_post_generates_draft_without_publishing(
    isolated_home: Path, mcp_client_factory, mock_http_server
) -> None:
    _seed_profile_config(isolated_home, "mcp_draft")
    with mcp_client_factory(
        profile="mcp_draft",
        env={"GEMINI_API_KEY": "mock-gemini-key", "OMNIPOST_X_ACCESS_TOKEN": "mock-x-tok"},
        mock_server=mock_http_server,
    ) as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        resp = client.call_tool(
            "draft_post",
            {"topic": "Deterministic state machines in agent systems", "platforms": ["x", "bluesky"]},
            req_id=2,
        )
        result = resp["result"]
        assert result.get("isError") is False
        payload = json.loads(result["content"][0]["text"])
        assert isinstance(payload, dict) and len(payload) >= 1
        assert _has_nonempty_draft_text(payload), f"draft_post returned empty/trivial payload: {payload!r}"
        assert mock_http_server.requests_for("/2/tweets") == []
        assert mock_http_server.requests_for("/rest/posts") == []
        assert mock_http_server.requests_for("createRecord") == []
        rc, _ = client.close()
        assert rc == 0


def test_f4_mcp_tool_capture_repo_returns_png_path_in_profile(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from scripts import github_capture, settings

    _seed_profile_config(isolated_home, "mcp_cap")
    expected_png = settings.data_dir("shots", profile="mcp_cap") / "repo_shot.png"
    assert not expected_png.exists()

    def _mock_capture(*_a, **_kw):
        expected_png.parent.mkdir(parents=True, exist_ok=True)
        expected_png.write_bytes(make_valid_png_bytes())
        return expected_png

    monkeypatch.setattr(github_capture, "capture_repo_screenshot", _mock_capture)
    route_https_to_mock(monkeypatch, mock_http_server)

    from omnipost import mcp_server

    if hasattr(mcp_server, "capture_repo_screenshot"):
        monkeypatch.setattr(mcp_server, "capture_repo_screenshot", _mock_capture)

    stdin_buf = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "capture_repo", "arguments": {"repo_url": "https://github.com/example/omnipost"}},
            }
        )
        + "\n"
    )
    stdout_buf = io.StringIO()
    rc = mcp_server.serve(profile="mcp_cap", stdin=stdin_buf, stdout=stdout_buf)
    assert rc == 0
    lines = [json.loads(line) for line in stdout_buf.getvalue().strip().splitlines()]
    assert len(lines) == 2
    call_res = lines[1]["result"]
    assert call_res.get("isError") is False
    parsed = json.loads(call_res["content"][0]["text"])
    assert expected_png.exists(), "capture_repo did not create PNG inside profile shots/ dir"
    profile_shots_dir = settings.data_dir("shots", profile="mcp_cap").resolve()
    path_values = [Path(str(v)).resolve() for v in parsed.values() if isinstance(v, str) and str(v).lower().endswith(".png")]
    assert any(p == expected_png.resolve() or p.parent == profile_shots_dir for p in path_values), (
        f"Expected profile shots PNG path in {parsed!r}"
    )


def test_f4_mcp_tool_publish_post_defaults_to_dry_run_true(
    isolated_home: Path, mcp_client_factory, mock_http_server
) -> None:
    _seed_profile_config(isolated_home, "mcp_pub_safe")
    with mcp_client_factory(
        profile="mcp_pub_safe",
        env={"OMNIPOST_X_ACCESS_TOKEN": "must-not-publish-in-dry-run"},
        mock_server=mock_http_server,
    ) as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        # Deliberately omit `dry_run` argument to verify safety default dry_run=True
        resp = client.call_tool(
            "publish_post",
            {"text": "Safety check omitted dry_run", "platforms": ["x"]},
            req_id=2,
        )
        result = resp["result"]
        assert result.get("isError") is False
        parsed = json.loads(result["content"][0]["text"])
        assert parsed.get("dry_run") is True, f"Expected dry_run=True strictly, got {parsed!r}"
        assert mock_http_server.requests_for("/2/tweets") == []
        rc, _ = client.close()
        assert rc == 0


def test_f4_mcp_tool_get_analytics_reads_profile_state_json(
    isolated_home: Path, mcp_client_factory
) -> None:
    _seed_profile_config(isolated_home, "mcp_analytics")
    state_file = isolated_home / ".omnipost" / "profiles" / "mcp_analytics" / "state.json"
    state_file.write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "posts": [
                    {
                        "id": "post-20261207-1300",
                        "date": datetime.now(timezone.utc).strftime("%Y-%m-%d"),
                        "slot": "13:00",
                        "kind": "prod_fix",
                        "outcomes": {
                            "x": {"success": True, "verified": True, "url": "https://x.com/a/status/1"}
                        },
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    with mcp_client_factory(profile="mcp_analytics") as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        resp = client.call_tool("get_analytics", {}, req_id=2)
        result = resp["result"]
        assert result.get("isError") is False
        parsed = json.loads(result["content"][0]["text"])
        assert isinstance(parsed, dict) and len(parsed) >= 1
        assert _has_positive_metric(parsed), f"Analytics did not reflect seeded post: {parsed!r}"
        assert "x" in json.dumps(parsed).lower()
        rc, _ = client.close()
        assert rc == 0


# ===========================================================================
# F5: Clean v4.0 CLI & PyPI/uv Packaging (6 tests)
# ===========================================================================


def test_f5_cli_help_lists_v4_commands_and_global_profile(cli_runner) -> None:
    proc = cli_runner(["--help"])
    assert proc.returncode == 0
    for token in ("init", "post", "schedule", "doctor", "mcp", "activate", "--profile"):
        assert token in proc.stdout


def test_f5_cli_init_profile_creates_isolated_workspace(isolated_home: Path, cli_runner) -> None:
    prof_dir = isolated_home / ".omnipost" / "profiles" / "fresh_init"
    wizard_stdin = "\n".join(["", "", "", "", "local", "", "", "n", "n", "", "", "none", "y", "n", "n"]) + "\n"
    proc = cli_runner(
        ["init", "--profile", "fresh_init"],
        input_text=wizard_stdin,
        timeout=15.0,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    assert (prof_dir / "config.json").exists()
    assert (prof_dir / "state.json").exists()
    assert (prof_dir / ".env").exists()


def test_f5_cli_doctor_profile_no_live_json_outputs_valid_json(isolated_home: Path, cli_runner) -> None:
    _seed_profile_config(isolated_home, "doc_cli")
    proc = cli_runner(["doctor", "--profile", "doc_cli", "--no-live", "--json"])
    data = assert_doctor_cli_json(proc)
    blob = json.dumps(data).lower()
    assert "license" in blob or "tier" in blob


def test_f5_cli_post_dry_run_and_schedule_status(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    _seed_profile_config(isolated_home, "post_cli")
    post_proc = cli_runner(
        ["post", "--profile", "post_cli", "--topic", "Deterministic pipelines", "--dry-run"],
        env={"GEMINI_API_KEY": "mock-gemini", "OMNIPOST_X_ACCESS_TOKEN": "mock-x-tok"},
        mock_server=mock_http_server,
    )
    assert post_proc.returncode == 0, f"stderr={post_proc.stderr!r}\nstdout={post_proc.stdout!r}"
    assert mock_http_server.requests_for("/2/tweets") == []

    sched_proc = cli_runner(["schedule", "--profile", "post_cli", "--status"])
    assert sched_proc.returncode == 0, f"stderr={sched_proc.stderr!r}\nstdout={sched_proc.stdout!r}"


def test_f5_cli_legacy_subcommands_remain_supported(cli_runner) -> None:
    for cmd in ("drop", "setup", "browser", "plan", "daemon", "analytics", "radar"):
        proc = cli_runner([cmd, "--help"])
        assert proc.returncode == 0, f"Legacy command {cmd!r} --help failed: {proc.stderr!r}"


def test_f5_packaging_pyproject_v4_render_package_data_and_wheel(tmp_path: Path) -> None:
    import omnipost

    pyproject = tomllib.loads((REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8"))
    assert pyproject["project"]["version"] == "4.0.0"
    assert pyproject["project"]["scripts"]["omnipost"] == "omnipost.cli:main"
    assert omnipost.__version__ == "4.0.0"

    setuptools_cfg = pyproject["tool"]["setuptools"]
    packages_include = setuptools_cfg["packages"]["find"]["include"]
    assert "render*" in packages_include

    pkg_data = setuptools_cfg.get("package-data", {})
    pkg_data_text = json.dumps(pkg_data)
    has_pkg_data = ".html" in pkg_data_text and ".woff2" in pkg_data_text
    manifest_path = REPO_ROOT / "MANIFEST.in"
    has_manifest = (
        bool(setuptools_cfg.get("include-package-data"))
        and manifest_path.exists()
        and (".html" in manifest_path.read_text(encoding="utf-8") or "render" in manifest_path.read_text(encoding="utf-8"))
    )
    assert has_pkg_data or has_manifest, "Expected package-data or include-package-data + MANIFEST.in for render assets"

    dist_path = build_temp_dist(tmp_path)
    assert dist_path.name.startswith("omnipost-4.0.0")
    names, ep_text = inspect_dist_archive(dist_path)

    assert "omnipost/cli.py" in names
    assert "omnipost/license.py" in names
    assert "omnipost/mcp_server.py" in names
    assert "render/__init__.py" in names
    assert "render/card_template.html" in names
    assert "render/template.html" in names
    assert any(n.startswith("render/assets/fonts/") and n.endswith(".woff2") for n in names)
    assert "omnipost = omnipost.cli:main" in ep_text
