"""Tier 2 E2E Tests: Boundary, corner, and error-handling coverage across F1-F5 (>=25 tests)."""

from __future__ import annotations

import io
import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
import pytest

from tests.e2e.conftest import REPO_ROOT, assert_doctor_cli_json, route_https_to_mock


def _seed_profile(isolated_home: Path, profile: str, extra: dict[str, Any] | None = None) -> Path:
    prof_dir = isolated_home / ".omnipost" / "profiles" / profile
    prof_dir.mkdir(parents=True, exist_ok=True)
    cfg = {
        "handle": f"{profile}_handle",
        "premium": False,
        "max_chars": 280,
        "platforms": {
            "x": {"enabled": True, "handle": f"{profile}_x", "premium": False, "max_chars": 280},
            "bluesky": {"enabled": True, "identifier": f"{profile}.bsky.social"},
            "linkedin": {"enabled": True, "profile_url": f"https://www.linkedin.com/in/{profile}"},
            "threads": {"enabled": False},
        },
        "slots": ["13:00", "17:00"],
        "browser": {"port": 9222, "profile_dir": "", "chrome_path": "", "headless": False},
    }
    if extra:
        cfg.update(extra)
    p = prof_dir / "config.json"
    p.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    return p


def _write_license_cache(
    isolated_home: Path,
    *,
    tier: str = "pro",
    machine_id: str,
    validated_at: datetime,
    expires_grace_at: datetime,
) -> Path:
    cache_dir = isolated_home / ".omnipost"
    cache_dir.mkdir(parents=True, exist_ok=True)
    p = cache_dir / "license.json"
    p.write_text(
        json.dumps(
            {
                "key": "PRO-BOUNDARY-KEY",
                "tier": tier,
                "activation_id": "act_boundary",
                "machine_id": machine_id,
                "validated_at": validated_at.isoformat(),
                "expires_grace_at": expires_grace_at.isoformat(),
                "organization_id": "org_test",
            }
        ),
        encoding="utf-8",
    )
    return p


# ===========================================================================
# F1: Multi-Profile Boundaries (6 tests)
# ===========================================================================


@pytest.mark.parametrize(
    "bad_name",
    ["../escape", "..\\escape", "a/b", "a\\b", ".hidden", "..", "   ", "bad\x00name"],
)
def test_f1_boundary_profile_name_rejects_traversal_and_illegal_chars(
    isolated_home: Path, bad_name: str
) -> None:
    from scripts import settings

    with pytest.raises(ValueError):
        settings.resolve_paths(bad_name)


def test_f1_boundary_explicit_profile_overrides_omnipost_profile_env(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import settings

    monkeypatch.setenv("OMNIPOST_PROFILE", "from_env")
    paths = settings.resolve_paths("from_arg")
    assert paths["root"].name == "from_arg"
    assert paths["config"].resolve() == (
        isolated_home / ".omnipost" / "profiles" / "from_arg" / "config.json"
    ).resolve()


def test_f1_boundary_empty_string_and_default_resolve_to_default_workspace(
    isolated_home: Path,
) -> None:
    from scripts import settings

    base = settings.resolve_paths(None)
    assert settings.resolve_paths("")["config"].resolve() == base["config"].resolve()
    assert settings.resolve_paths("default")["config"].resolve() == base["config"].resolve()
    assert not (isolated_home / ".omnipost" / "profiles" / "default").exists()


def test_f1_boundary_load_required_missing_profile_raises(isolated_home: Path) -> None:
    from scripts import settings

    with pytest.raises((FileNotFoundError, SystemExit, RuntimeError, ValueError)):
        settings.load(required=True, profile="nonexistent_profile_xyz")


def test_f1_boundary_load_optional_missing_profile_does_not_leak_root_config(
    isolated_home: Path,
) -> None:
    from scripts import settings

    root_cfg_path = REPO_ROOT / "config.json"
    root_cfg = json.loads(root_cfg_path.read_text(encoding="utf-8")) if root_cfg_path.exists() else {}
    prof_cfg = settings.load(required=False, profile="brand_new_empty_prof")
    assert isinstance(prof_cfg, dict)
    if root_cfg.get("handle"):
        assert prof_cfg.get("handle") != root_cfg["handle"]


def test_f1_boundary_valid_profile_chars_hyphen_underscore_alnum(isolated_home: Path) -> None:
    from scripts import settings

    paths = settings.resolve_paths("Client_01-Prod")
    assert paths["root"].resolve() == (
        isolated_home / ".omnipost" / "profiles" / "Client_01-Prod"
    ).resolve()


# ===========================================================================
# F2: Polar.sh Licensing Boundaries (6 tests)
# ===========================================================================


def test_f2_boundary_grace_period_13d23h_valid_vs_14d0h1s_expired(isolated_home: Path) -> None:
    from omnipost import license as lic

    fp = lic.get_machine_fingerprint()
    now = datetime.now(timezone.utc)

    # 13 days 23 hours 59 minutes ago -> still inside 14-day grace
    v_ok = now - timedelta(days=13, hours=23, minutes=59)
    _write_license_cache(
        isolated_home,
        tier="pro",
        machine_id=fp,
        validated_at=v_ok,
        expires_grace_at=v_ok + timedelta(days=14),
    )
    assert lic.get_license_tier() == "pro"
    assert lic.require_tier("pro")(lambda: "ok")() == "ok"

    # 14 days 0 hours 1 second ago -> expired
    v_exp = now - timedelta(days=14, seconds=1)
    _write_license_cache(
        isolated_home,
        tier="pro",
        machine_id=fp,
        validated_at=v_exp,
        expires_grace_at=v_exp + timedelta(days=14),
    )
    assert lic.get_license_tier() == "free"
    with pytest.raises(lic.LicenseError):
        lic.require_tier("pro")(lambda: "should_fail")()


def test_f2_boundary_machine_fingerprint_mismatch_returns_free(isolated_home: Path) -> None:
    from omnipost import license as lic

    now = datetime.now(timezone.utc)
    _write_license_cache(
        isolated_home,
        tier="agency",
        machine_id="0" * 64,
        validated_at=now,
        expires_grace_at=now + timedelta(days=14),
    )
    assert lic.get_license_tier() == "free"
    with pytest.raises(lic.LicenseError):
        lic.require_tier("pro")(lambda: "blocked")()
    status = lic.get_license_status()
    assert status.get("tier") == "free"


@pytest.mark.parametrize(
    "raw_content",
    [
        None,
        "",
        "{corrupt-json",
        "{}",
        json.dumps({"tier": "enterprise", "machine_id": "bad"}),
    ],
)
def test_f2_boundary_corrupt_or_missing_license_json_returns_free(
    isolated_home: Path, raw_content: str | None
) -> None:
    from omnipost import license as lic

    cache_path = isolated_home / ".omnipost" / "license.json"
    if raw_content is not None:
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(raw_content, encoding="utf-8")

    assert lic.get_license_tier() == "free"
    status = lic.get_license_status()
    assert status.get("tier") == "free"


def test_f2_boundary_polar_errors_and_revoked_raise_without_clobbering_valid_cache(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    route_https_to_mock(monkeypatch, mock_http_server)
    lic.activate_license("GOOD-KEY", organization_id="org_good")
    assert lic.get_license_tier() == "pro"
    cache_before = (isolated_home / ".omnipost" / "license.json").read_text(encoding="utf-8")

    for status_code, body in (
        (403, {"error": "activation limit exceeded", "detail": "2/2 devices used"}),
        (422, {"detail": "License key activation limit reached"}),
        (404, {"detail": "License key not found"}),
        (500, {"detail": "Internal Server Error"}),
        (
            200,
            {
                "id": "act_rev",
                "license_key": {
                    "status": "revoked",
                    "limit_activations": 2,
                    "meta": {"tier": "pro"},
                },
            },
        ),
    ):
        mock_http_server.set_route(
            "POST",
            "/v1/customer-portal/license-keys/activate",
            status=status_code,
            json_body=body,
        )
        with pytest.raises(lic.LicenseError):
            lic.activate_license("BAD-KEY", organization_id="org_bad")

    assert (isolated_home / ".omnipost" / "license.json").read_text(encoding="utf-8") == cache_before


def test_f2_boundary_organization_id_precedence_arg_over_env_over_default(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from omnipost import license as lic

    route_https_to_mock(monkeypatch, mock_http_server)

    if not getattr(lic, "DEFAULT_POLAR_ORGANIZATION_ID", ""):
        with pytest.raises(lic.LicenseError):
            lic.activate_license("KEY-0")
        monkeypatch.setattr(lic, "DEFAULT_POLAR_ORGANIZATION_ID", "org_default_const")

    lic.activate_license("KEY-1")
    req1 = mock_http_server.requests_for("/v1/customer-portal/license-keys/activate")[-1]
    assert req1.json_body["organization_id"] == lic.DEFAULT_POLAR_ORGANIZATION_ID

    monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org_from_env")
    lic.activate_license("KEY-2")
    req2 = mock_http_server.requests_for("/v1/customer-portal/license-keys/activate")[-1]
    assert req2.json_body["organization_id"] == "org_from_env"

    lic.activate_license("KEY-3", organization_id="org_from_arg")
    req3 = mock_http_server.requests_for("/v1/customer-portal/license-keys/activate")[-1]
    assert req3.json_body["organization_id"] == "org_from_arg"


def test_f2_boundary_cli_activate_invalid_key_exits_nonzero(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    mock_http_server.set_route(
        "POST",
        "/v1/customer-portal/license-keys/activate",
        status=404,
        json_body={"detail": "Invalid license key"},
    )
    proc = cli_runner(
        ["activate", "INVALID-KEY-000"],
        env={"OMNIPOST_POLAR_ORGANIZATION_ID": "org_invalid_test"},
        mock_server=mock_http_server,
    )
    assert proc.returncode != 0
    assert not (isolated_home / ".omnipost" / "license.json").exists()


# ===========================================================================
# F3: Dual-Mode Adapters & Bluesky Boundaries (6 tests)
# ===========================================================================


def test_f3_boundary_linkedin_token_without_person_urn_falls_back_to_cdp(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    _seed_profile(isolated_home, "li_no_urn")
    monkeypatch.setenv("OMNIPOST_PROFILE", "li_no_urn")
    monkeypatch.setenv("OMNIPOST_LINKEDIN_ACCESS_TOKEN", "token-present-urn-missing")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_called = False

    def _cdp_stub(*a, **kw):
        nonlocal cdp_called
        cdp_called = True
        raise RuntimeError("CDP_NO_URN_FALLBACK")

    monkeypatch.setattr(browser, "ensure_chrome", _cdp_stub)

    try:
        res = LinkedInAdapter().publish(PublishPayload(text="Missing person_urn"))
        assert cdp_called or "CDP_NO_URN_FALLBACK" in str(res.error)
    except RuntimeError as exc:
        assert "CDP_NO_URN_FALLBACK" in str(exc)

    assert mock_http_server.requests_for("/rest/posts") == []


def test_f3_boundary_linkedin_person_urn_without_token_falls_back_to_cdp(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    _seed_profile(
        isolated_home,
        "li_no_tok",
        extra={"platforms": {"linkedin": {"enabled": True, "person_urn": "urn:li:person:only_urn"}}},
    )
    monkeypatch.setenv("OMNIPOST_PROFILE", "li_no_tok")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_called = False

    def _cdp_stub(*a, **kw):
        nonlocal cdp_called
        cdp_called = True
        raise RuntimeError("CDP_NO_TOKEN_FALLBACK")

    monkeypatch.setattr(browser, "ensure_chrome", _cdp_stub)

    try:
        res = LinkedInAdapter().publish(PublishPayload(text="Missing token"))
        assert cdp_called or "CDP_NO_TOKEN_FALLBACK" in str(res.error)
    except RuntimeError as exc:
        assert "CDP_NO_TOKEN_FALLBACK" in str(exc)

    assert mock_http_server.requests_for("/rest/posts") == []


def test_f3_boundary_x_credential_precedence_env_over_profile_dotenv(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.x import XAdapter
    from scripts import browser, settings

    _seed_profile(
        isolated_home,
        "x_prec",
        extra={"platforms": {"x": {"enabled": True, "access_token": "tok_from_config"}}},
    )
    env_file = settings.env_path(profile="x_prec")
    env_file.parent.mkdir(parents=True, exist_ok=True)
    env_file.write_text("OMNIPOST_X_ACCESS_TOKEN=tok_from_dotenv\n", encoding="utf-8")

    monkeypatch.setenv("OMNIPOST_PROFILE", "x_prec")
    monkeypatch.setenv("OMNIPOST_X_ACCESS_TOKEN", "tok_from_env")
    route_https_to_mock(monkeypatch, mock_http_server)
    monkeypatch.setattr(browser, "ensure_chrome", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No CDP")))

    XAdapter().publish(PublishPayload(text="First check env"))
    assert mock_http_server.requests_for("/2/tweets")[-1].headers["authorization"] == "Bearer tok_from_env"

    monkeypatch.delenv("OMNIPOST_X_ACCESS_TOKEN")
    XAdapter().publish(PublishPayload(text="Second check dotenv"))
    assert mock_http_server.requests_for("/2/tweets")[-1].headers["authorization"] == "Bearer tok_from_dotenv"


@pytest.mark.parametrize("status_code", [401, 429, 500])
def test_f3_boundary_x_and_linkedin_http_errors_return_structured_failure(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch, status_code: int
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from adapters.x import XAdapter
    from scripts import browser

    _seed_profile(
        isolated_home,
        f"err_{status_code}",
        extra={"platforms": {"linkedin": {"enabled": True, "person_urn": "urn:li:person:err"}}},
    )
    monkeypatch.setenv("OMNIPOST_PROFILE", f"err_{status_code}")
    monkeypatch.setenv("OMNIPOST_X_ACCESS_TOKEN", "x-tok")
    monkeypatch.setenv("OMNIPOST_LINKEDIN_ACCESS_TOKEN", "li-tok")
    route_https_to_mock(monkeypatch, mock_http_server)
    monkeypatch.setattr(browser, "ensure_chrome", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No CDP")))

    mock_http_server.set_route("POST", "/2/tweets", status=status_code, json_body={"detail": "API error"})
    mock_http_server.set_route("POST", "/rest/posts", status=status_code, json_body={"message": "API error"})

    x_res = XAdapter().publish(PublishPayload(text="Fail cleanly"))
    li_res = LinkedInAdapter().publish(PublishPayload(text="Fail cleanly"))
    assert x_res.success is False and x_res.error
    assert li_res.success is False and li_res.error


def test_f3_boundary_bluesky_utf8_multibyte_byte_slice_facets(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.bluesky import BlueskyAdapter

    _seed_profile(isolated_home, "bsky_utf8")
    monkeypatch.setenv("OMNIPOST_PROFILE", "bsky_utf8")
    monkeypatch.setenv("BSKY_IDENTIFIER", "utf8.bsky.social")
    monkeypatch.setenv("BSKY_APP_PASSWORD", "app-pw-utf8")
    route_https_to_mock(monkeypatch, mock_http_server)

    text = "🚀 Café https://example.com/path"
    expected_url = "https://example.com/path"
    expected_byte_start = len("🚀 Café ".encode("utf-8"))
    expected_byte_end = expected_byte_start + len(expected_url.encode("utf-8"))
    # Sanity check: multi-byte UTF-8 makes byte_start != char_start
    assert expected_byte_start != len("🚀 Café ")

    res = BlueskyAdapter().publish(PublishPayload(text=text))
    assert res.success is True
    rec_reqs = mock_http_server.requests_for("com.atproto.repo.createRecord")
    assert len(rec_reqs) == 1
    facets = rec_reqs[0].json_body["record"]["facets"]
    link_facets = [
        f
        for f in facets
        if any(feat.get("$type", "").endswith("#link") for feat in f.get("features", []))
    ]
    assert len(link_facets) == 1
    idx = link_facets[0]["index"]
    assert idx["byteStart"] == expected_byte_start
    assert idx["byteEnd"] == expected_byte_end


def test_f3_boundary_bluesky_missing_creds_or_auth_error_fails_cleanly(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.bluesky import BlueskyAdapter

    _seed_profile(isolated_home, "bsky_no_creds")
    monkeypatch.setenv("OMNIPOST_PROFILE", "bsky_no_creds")
    route_https_to_mock(monkeypatch, mock_http_server)

    res_missing = BlueskyAdapter().publish(PublishPayload(text="No password"))
    assert res_missing.success is False and res_missing.error

    monkeypatch.setenv("BSKY_IDENTIFIER", "bad.bsky.social")
    monkeypatch.setenv("BSKY_APP_PASSWORD", "wrong-pw")
    mock_http_server.set_route(
        "POST",
        "/xrpc/com.atproto.server.createSession",
        status=401,
        json_body={"error": "AuthenticationRequired", "message": "Invalid identifier or password"},
    )
    res_401 = BlueskyAdapter().publish(PublishPayload(text="Bad auth"))
    assert res_401.success is False and res_401.error


# ===========================================================================
# F4: Stdio JSON-RPC 2.0 MCP Server Boundaries (5 tests)
# ===========================================================================


def test_f4_boundary_mcp_stdout_isolation_redirects_prints_to_stderr(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys
    from scripts import doctor as doc_mod
    from scripts import settings as settings_mod

    _seed_profile(isolated_home, "mcp_stdout_iso")

    noisy_msg = "NOISY_TOOL_PRINT_SHOULD_GO_TO_STDERR"
    orig_check_config = doc_mod.check_config
    orig_resolve_paths = settings_mod.resolve_paths

    def _noisy_check_config(*a, **kw):
        print(noisy_msg)
        return orig_check_config(*a, **kw)

    def _noisy_resolve_paths(*a, **kw):
        print(noisy_msg)
        return orig_resolve_paths(*a, **kw)

    monkeypatch.setattr(doc_mod, "check_config", _noisy_check_config)
    monkeypatch.setattr(settings_mod, "resolve_paths", _noisy_resolve_paths)

    from omnipost import mcp_server

    orig_tool_doctor = getattr(mcp_server, "_tool_doctor", None)
    if orig_tool_doctor is not None:
        def _noisy_tool_doctor(*a, **kw):
            print(noisy_msg)
            return orig_tool_doctor(*a, **kw)
        monkeypatch.setattr(mcp_server, "_tool_doctor", _noisy_tool_doctor)

    stdin_buf = io.StringIO(
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}})
        + "\n"
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "doctor", "arguments": {"no_live": True}},
            }
        )
        + "\n"
    )
    stdout_buf = io.StringIO()
    stderr_buf = io.StringIO()
    monkeypatch.setattr(sys, "stderr", stderr_buf)

    rc = mcp_server.serve(profile="mcp_stdout_iso", stdin=stdin_buf, stdout=stdout_buf)
    assert rc == 0
    raw_lines = [ln for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
    assert len(raw_lines) == 2
    for ln in raw_lines:
        parsed = json.loads(ln)
        assert parsed["jsonrpc"] == "2.0"
        assert noisy_msg not in ln
    assert noisy_msg in stderr_buf.getvalue()


def test_f4_boundary_mcp_publish_post_explicit_dry_run_false_vs_true(
    isolated_home: Path, mcp_client_factory, mock_http_server
) -> None:
    _seed_profile(isolated_home, "mcp_pub_modes")
    with mcp_client_factory(
        profile="mcp_pub_modes",
        env={"OMNIPOST_X_ACCESS_TOKEN": "mcp-x-live-token"},
        mock_server=mock_http_server,
    ) as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)

        r_true = client.call_tool(
            "publish_post",
            {"text": "Dry run true", "platforms": ["x"], "dry_run": True},
            req_id=2,
        )
        assert r_true["result"].get("isError") is False
        assert mock_http_server.requests_for("/2/tweets") == []

        r_false = client.call_tool(
            "publish_post",
            {"text": "Live publish via MCP", "platforms": ["x"], "dry_run": False},
            req_id=3,
        )
        assert r_false["result"].get("isError") is False
        tweets = mock_http_server.requests_for("/2/tweets")
        assert len(tweets) == 1
        assert tweets[0].json_body["text"] == "Live publish via MCP"
        rc, _ = client.close()
        assert rc == 0


def test_f4_boundary_mcp_malformed_json_returns_parse_error_and_survives(
    isolated_home: Path, mcp_client_factory
) -> None:
    _seed_profile(isolated_home, "mcp_badjson")
    with mcp_client_factory(profile="mcp_badjson") as client:
        client.send_raw("{this is not valid json")
        err_line = client.read_line_raw()
        assert err_line is not None
        err_obj = json.loads(err_line)
        assert err_obj["error"]["code"] == -32700

        ok_resp = client.request("tools/list", req_id=2)
        assert "result" in ok_resp and len(ok_resp["result"]["tools"]) == 5
        rc, _ = client.close()
        assert rc == 0


def test_f4_boundary_mcp_notification_silent_and_unknown_method_32601(
    isolated_home: Path, mcp_client_factory
) -> None:
    _seed_profile(isolated_home, "mcp_methods")
    with mcp_client_factory(profile="mcp_methods") as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        client.send_notification("notifications/initialized")
        # Next request should get id=2 directly (notification produced 0 stdout lines)
        unknown_resp = client.request("nonexistent/method", req_id=2)
        assert unknown_resp["id"] == 2
        assert unknown_resp["error"]["code"] == -32601

        list_resp = client.request("tools/list", req_id=3)
        assert list_resp["id"] == 3
        assert len(list_resp["result"]["tools"]) == 5
        rc, _ = client.close()
        assert rc == 0


def test_f4_boundary_mcp_unknown_tool_and_tool_exception_keep_server_alive(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from scripts import github_capture

    _seed_profile(isolated_home, "mcp_tool_err")
    route_https_to_mock(monkeypatch, mock_http_server)

    def _boom(*_a, **_kw):
        raise RuntimeError("Simulated capture failure")

    monkeypatch.setattr(github_capture, "capture_repo_screenshot", _boom)

    from omnipost import mcp_server

    if hasattr(mcp_server, "capture_repo_screenshot"):
        monkeypatch.setattr(mcp_server, "capture_repo_screenshot", _boom)

    reqs = [
        {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}},
        {
            "jsonrpc": "2.0",
            "id": 2,
            "method": "tools/call",
            "params": {"name": "no_such_tool", "arguments": {}},
        },
        {
            "jsonrpc": "2.0",
            "id": 3,
            "method": "tools/call",
            "params": {"name": "capture_repo", "arguments": {"repo_url": "https://github.com/example/fail"}},
        },
        {
            "jsonrpc": "2.0",
            "id": 4,
            "method": "tools/call",
            "params": {"name": "doctor", "arguments": {"no_live": True}},
        },
    ]
    stdin_buf = io.StringIO("\n".join(json.dumps(r) for r in reqs) + "\n")
    stdout_buf = io.StringIO()
    rc = mcp_server.serve(profile="mcp_tool_err", stdin=stdin_buf, stdout=stdout_buf)
    assert rc == 0
    lines = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
    assert len(lines) == 4

    unknown_res = lines[1]
    assert (
        unknown_res.get("error", {}).get("code") == -32602
        or unknown_res.get("result", {}).get("isError") is True
    )
    exc_res = lines[2]
    assert (
        exc_res.get("error", {}).get("code") == -32603
        or exc_res.get("result", {}).get("isError") is True
    )
    assert lines[3]["id"] == 4
    assert lines[3]["result"].get("isError") is False


# ===========================================================================
# F5: CLI & Packaging Boundaries (5 tests)
# ===========================================================================


def test_f5_boundary_profile_flag_ordering_before_and_after_subcommand(
    isolated_home: Path, cli_runner
) -> None:
    _seed_profile(isolated_home, "order_prof")
    invocations = [
        ["--profile", "order_prof", "doctor", "--no-live", "--json"],
        ["doctor", "--profile", "order_prof", "--no-live", "--json"],
        ["doctor", "--no-live", "--json", "--profile", "order_prof"],
    ]
    results = []
    for args in invocations:
        proc = cli_runner(args)
        results.append(assert_doctor_cli_json(proc))

    assert len(results) == 3
    assert all(isinstance(r, (dict, list)) for r in results)


def test_f5_boundary_unknown_subcommand_and_missing_activate_key_exit_nonzero(
    cli_runner,
) -> None:
    bad_cmd = cli_runner(["definitely-not-a-subcommand"])
    assert bad_cmd.returncode != 0

    no_key = cli_runner(["activate"])
    assert no_key.returncode != 0


def test_f5_boundary_invalid_profile_cli_exits_nonzero_without_escape(
    isolated_home: Path, cli_runner
) -> None:
    proc = cli_runner(["doctor", "--profile", "../escape", "--no-live"])
    assert proc.returncode != 0
    assert not (isolated_home / ".omnipost" / "escape").exists()


def test_f5_boundary_outside_repo_cwd_cli_runs_cleanly(
    isolated_home: Path, isolated_workspace: Path, cli_runner
) -> None:
    _seed_profile(isolated_home, "outside_prof")
    help_proc = cli_runner(["--help"], cwd=isolated_workspace)
    assert help_proc.returncode == 0

    doc_proc = cli_runner(
        ["doctor", "--profile", "outside_prof", "--no-live", "--json"],
        cwd=isolated_workspace,
    )
    assert_doctor_cli_json(doc_proc)


def test_f5_boundary_cli_unblocked_when_license_expired_phase1(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    from omnipost import license as lic

    _seed_profile(isolated_home, "expired_phase1")
    expired = datetime.now(timezone.utc) - timedelta(days=16)
    _write_license_cache(
        isolated_home,
        tier="pro",
        machine_id=lic.get_machine_fingerprint(),
        validated_at=expired,
        expires_grace_at=expired + timedelta(days=14),
    )

    doc_proc = cli_runner(["doctor", "--profile", "expired_phase1", "--no-live", "--json"])
    assert_doctor_cli_json(doc_proc, expected_tier="free")

    post_proc = cli_runner(
        ["post", "--profile", "expired_phase1", "--topic", "Phase 1 open-core safety", "--dry-run"],
        env={"GEMINI_API_KEY": "mock-gemini"},
        mock_server=mock_http_server,
    )
    assert post_proc.returncode == 0, f"stderr={post_proc.stderr!r}"
