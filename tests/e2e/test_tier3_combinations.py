"""Tier 3 E2E Tests: Pairwise cross-feature combination tests (8 tests)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import zipfile
from pathlib import Path
from typing import Any
import pytest

from tests.e2e.conftest import (
    _LEAKABLE_ENV_VARS,
    REPO_ROOT,
    assert_doctor_cli_json,
    build_temp_dist,
    extract_dist_package_root,
    make_valid_png_bytes,
    route_https_to_mock,
)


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
            "linkedin": {"enabled": True, "profile_url": f"https://www.linkedin.com/in/{profile}", "min_gap_hours": 4.0},
            "threads": {"enabled": False},
        },
        "slots": ["13:00", "17:00"],
        "browser": {"port": 9222, "profile_dir": "", "chrome_path": "", "headless": False},
    }
    if extra:
        cfg.update(extra)
    cfg_path = prof_dir / "config.json"
    cfg_path.write_text(json.dumps(cfg, indent=2), encoding="utf-8")
    if env_text is not None:
        (prof_dir / ".env").write_text(env_text, encoding="utf-8")
    return prof_dir


# 1. --profile (F1) x Dual-Mode Adapters (F3)
def test_t3_profile_x_dual_mode_adapters_env_isolation(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.x import XAdapter
    from scripts import browser

    _seed_profile(isolated_home, "prof_api", env_text="OMNIPOST_X_ACCESS_TOKEN=secret_prof_a\n")
    _seed_profile(isolated_home, "prof_cdp", env_text="")
    route_https_to_mock(monkeypatch, mock_http_server)

    cdp_calls = 0

    def _cdp_spy(*a, **kw):
        nonlocal cdp_calls
        cdp_calls += 1
        raise RuntimeError("CDP_FALLBACK_FOR_PROF_B")

    monkeypatch.setattr(browser, "ensure_chrome", _cdp_spy)

    monkeypatch.setenv("OMNIPOST_PROFILE", "prof_api")
    res_a = XAdapter().publish(PublishPayload(text="Profile A via API v2"))
    assert res_a.success is True
    assert cdp_calls == 0
    assert len(mock_http_server.requests_for("/2/tweets")) == 1
    assert mock_http_server.requests_for("/2/tweets")[0].headers["authorization"] == "Bearer secret_prof_a"

    monkeypatch.setenv("OMNIPOST_PROFILE", "prof_cdp")
    try:
        res_b = XAdapter().publish(PublishPayload(text="Profile B via CDP"))
        assert cdp_calls == 1 or "CDP_FALLBACK_FOR_PROF_B" in str(res_b.error)
    except RuntimeError as exc:
        assert "CDP_FALLBACK_FOR_PROF_B" in str(exc)
    assert len(mock_http_server.requests_for("/2/tweets")) == 1


# 2. --profile (F1) x MCP Server (F4)
def test_t3_profile_x_mcp_server_cross_profile_isolation(
    isolated_home: Path, mcp_client_factory
) -> None:
    dir_a = _seed_profile(isolated_home, "mcp_client_a")
    dir_b = _seed_profile(isolated_home, "mcp_client_b")

    (dir_a / "state.json").write_text(
        json.dumps(
            {
                "version": "2.0.0",
                "posts": [
                    {
                        "id": "post-a-1",
                        "date": "2026-12-07",
                        "slot": "13:00",
                        "outcomes": {"x": {"success": True, "verified": True}},
                    },
                    {
                        "id": "post-a-2",
                        "date": "2026-12-07",
                        "slot": "17:00",
                        "outcomes": {"x": {"success": True, "verified": True}},
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    (dir_b / "state.json").write_text(json.dumps({"version": "2.0.0", "posts": []}), encoding="utf-8")

    with mcp_client_factory(profile="mcp_client_a") as client_a:
        client_a.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        doc_a = json.loads(client_a.call_tool("doctor", {"no_live": True}, req_id=2)["result"]["content"][0]["text"])
        ana_a = json.loads(client_a.call_tool("get_analytics", {}, req_id=3)["result"]["content"][0]["text"])
        rc_a, _ = client_a.close()
        assert rc_a == 0

    with mcp_client_factory(profile="mcp_client_b") as client_b:
        client_b.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        doc_b = json.loads(client_b.call_tool("doctor", {"no_live": True}, req_id=2)["result"]["content"][0]["text"])
        ana_b = json.loads(client_b.call_tool("get_analytics", {}, req_id=3)["result"]["content"][0]["text"])
        rc_b, _ = client_b.close()
        assert rc_b == 0

    assert json.dumps(doc_a) != json.dumps(doc_b) or "mcp_client_a" in json.dumps(doc_a)
    assert isinstance(ana_a, dict) and len(ana_a) >= 1
    assert isinstance(ana_b, dict) and len(ana_b) >= 1
    assert json.dumps(ana_a) != json.dumps(ana_b)
    assert "2" in json.dumps(ana_a)


# 3. Polar Licensing (F2) x doctor & activate & Phase 1 non-blocking (F5)
def test_t3_polar_activate_x_doctor_json_and_phase1_nonblocking(
    isolated_home: Path, cli_runner, mock_http_server
) -> None:
    _seed_profile(isolated_home, "lic_cli_acct")

    act_proc = cli_runner(
        ["activate", "PRO-COMBO-123"],
        env={"OMNIPOST_POLAR_ORGANIZATION_ID": "org_combo"},
        mock_server=mock_http_server,
    )
    assert act_proc.returncode == 0, f"activate failed: {act_proc.stderr!r}\n{act_proc.stdout!r}"
    assert (isolated_home / ".omnipost" / "license.json").exists()

    doc_pro = cli_runner(["doctor", "--profile", "lic_cli_acct", "--no-live", "--json"])
    assert_doctor_cli_json(doc_pro, expected_tier="pro")

    (isolated_home / ".omnipost" / "license.json").unlink()
    doc_free = cli_runner(["doctor", "--profile", "lic_cli_acct", "--no-live", "--json"])
    assert_doctor_cli_json(doc_free, expected_tier="free")

    post_free = cli_runner(
        ["post", "--profile", "lic_cli_acct", "--topic", "Open core mode", "--dry-run"],
        env={"GEMINI_API_KEY": "mock-gemini"},
        mock_server=mock_http_server,
    )
    assert post_free.returncode == 0


# 4. CLI post --repo (F5) x MCP capture_repo / draft_post (F4) x Profile shots/ (F1)
def test_t3_cli_post_repo_dry_run_x_mcp_capture_repo_x_profile_shots(
    isolated_home: Path, cli_runner, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    import io
    from scripts import github_capture, settings

    _seed_profile(isolated_home, "repo_cli")
    _seed_profile(isolated_home, "repo_mcp")

    post_proc = cli_runner(
        [
            "post",
            "--profile",
            "repo_cli",
            "--repo",
            "https://github.com/example/omnipost",
            "--dry-run",
        ],
        env={"GEMINI_API_KEY": "mock-gemini"},
        mock_server=mock_http_server,
    )
    assert post_proc.returncode == 0, f"stderr={post_proc.stderr!r}\nstdout={post_proc.stdout!r}"

    mcp_shot = settings.data_dir("shots", profile="repo_mcp") / "mcp_repo_shot.png"
    assert not mcp_shot.exists()

    def _mock_capture(*_a, **_kw):
        mcp_shot.parent.mkdir(parents=True, exist_ok=True)
        mcp_shot.write_bytes(make_valid_png_bytes())
        return mcp_shot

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
        + json.dumps(
            {
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "draft_post", "arguments": {"topic": "example/omnipost", "platforms": ["x"]}},
            }
        )
        + "\n"
    )
    stdout_buf = io.StringIO()
    monkeypatch.setenv("GEMINI_API_KEY", "mock-gemini")
    rc = mcp_server.serve(profile="repo_mcp", stdin=stdin_buf, stdout=stdout_buf)
    assert rc == 0
    responses = [json.loads(ln) for ln in stdout_buf.getvalue().splitlines() if ln.strip()]
    assert len(responses) == 3
    assert responses[1]["result"].get("isError") is False
    cap_payload = json.loads(responses[1]["result"]["content"][0]["text"])
    assert mcp_shot.exists()
    assert str(mcp_shot.resolve()) in json.dumps(cap_payload) or "mcp_repo_shot.png" in json.dumps(cap_payload)
    assert responses[2]["result"].get("isError") is False
    draft_payload = json.loads(responses[2]["result"]["content"][0]["text"])
    assert isinstance(draft_payload, dict) and len(draft_payload) >= 1


# 5. Dual-Mode LinkedIn Rate-Limit (F3) x Profile state.json (F1)
def test_t3_linkedin_rate_limit_x_profile_state_json_isolation(
    isolated_home: Path, mock_http_server, monkeypatch: pytest.MonkeyPatch
) -> None:
    from adapters.base import PublishPayload
    from adapters.linkedin import LinkedInAdapter
    from scripts import browser

    dir_a = _seed_profile(
        isolated_home,
        "li_rate_a",
        extra={
            "platforms": {
                "linkedin": {
                    "enabled": True,
                    "person_urn": "urn:li:person:clientA",
                    "min_gap_hours": 4.0,
                }
            }
        },
        env_text="OMNIPOST_LINKEDIN_ACCESS_TOKEN=li_tok_a\n",
    )
    dir_b = _seed_profile(
        isolated_home,
        "li_rate_b",
        extra={
            "platforms": {
                "linkedin": {
                    "enabled": True,
                    "person_urn": "urn:li:person:clientB",
                    "min_gap_hours": 4.0,
                }
            }
        },
        env_text="OMNIPOST_LINKEDIN_ACCESS_TOKEN=li_tok_b\n",
    )
    route_https_to_mock(monkeypatch, mock_http_server)
    monkeypatch.setattr(browser, "ensure_chrome", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("No CDP")))

    monkeypatch.setenv("OMNIPOST_PROFILE", "li_rate_a")
    res_a1 = LinkedInAdapter().publish(PublishPayload(text="Client A first post"))
    assert res_a1.success is True
    assert (dir_a / "state.json").exists()

    # Profile B must NOT be blocked by Profile A's recent LinkedIn post
    monkeypatch.setenv("OMNIPOST_PROFILE", "li_rate_b")
    res_b1 = LinkedInAdapter().publish(PublishPayload(text="Client B independent post"))
    assert res_b1.success is True
    assert (dir_b / "state.json").exists()

    li_reqs = mock_http_server.requests_for("/rest/posts")
    assert len(li_reqs) == 2
    assert li_reqs[0].json_body["author"] == "urn:li:person:clientA"
    assert li_reqs[1].json_body["author"] == "urn:li:person:clientB"


# 6. Packaging dist (F5) x Outside-repo CWD CLI + render assets (F1/F5)
def test_t3_packaging_wheel_outside_repo_cwd_x_cli_and_render_assets(
    isolated_home: Path, isolated_workspace: Path, tmp_path: Path
) -> None:
    dist_path = build_temp_dist(tmp_path)
    pkg_root = extract_dist_package_root(dist_path, tmp_path / "dist_site")

    assert (pkg_root / "render" / "card_template.html").exists()
    assert (pkg_root / "render" / "template.html").exists()
    assert list((pkg_root / "render" / "assets" / "fonts").glob("*.woff2"))

    _seed_profile(isolated_home, "wheel_prof")
    env = os.environ.copy()
    for var in _LEAKABLE_ENV_VARS:
        env.pop(var, None)
    env["USERPROFILE"] = str(isolated_home)
    env["HOME"] = str(isolated_home)
    env["PYTHONPATH"] = str(pkg_root)
    env["PYTHONIOENCODING"] = "utf-8"
    env["PYTHONUTF8"] = "1"

    proc = subprocess.run(
        [sys.executable, "-m", "omnipost.cli", "doctor", "--profile", "wheel_prof", "--no-live", "--json"],
        cwd=str(isolated_workspace),
        env=env,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
    )
    assert_doctor_cli_json(proc)


# 7. MCP publish_post(dry_run=False) (F4) x Dual-Mode X Adapter (F3) x Profile (F1)
def test_t3_mcp_publish_post_dry_run_false_x_dual_mode_x_adapter(
    isolated_home: Path, mcp_client_factory, mock_http_server
) -> None:
    _seed_profile(
        isolated_home,
        "mcp_x_live",
        env_text="OMNIPOST_X_ACCESS_TOKEN=profile_dotenv_x_token\n",
    )
    with mcp_client_factory(profile="mcp_x_live", mock_server=mock_http_server) as client:
        client.request("initialize", {"protocolVersion": "2024-11-05"}, req_id=1)
        resp = client.call_tool(
            "publish_post",
            {"text": "MCP live tweet via profile .env", "platforms": ["x"], "dry_run": False},
            req_id=2,
        )
        assert resp["result"].get("isError") is False
        rc, _ = client.close()
        assert rc == 0

    reqs = mock_http_server.requests_for("/2/tweets")
    assert len(reqs) == 1
    assert reqs[0].headers["authorization"] == "Bearer profile_dotenv_x_token"
    assert reqs[0].json_body["text"] == "MCP live tweet via profile .env"


# 8. OMNIPOST_PROFILE env (F1) x CLI --profile override (F5) x schedule --status
def test_t3_env_profile_x_cli_override_x_schedule_status(
    isolated_home: Path, cli_runner
) -> None:
    _seed_profile(isolated_home, "env_prof", extra={"handle": "env_only_handle"})
    _seed_profile(isolated_home, "cli_prof", extra={"handle": "cli_override_handle"})

    doc_proc = cli_runner(
        ["doctor", "--profile", "cli_prof", "--no-live", "--json"],
        env={"OMNIPOST_PROFILE": "env_prof"},
    )
    assert_doctor_cli_json(doc_proc)
    assert "cli_prof" in doc_proc.stdout or "cli_override_handle" in doc_proc.stdout
    assert "env_only_handle" not in doc_proc.stdout

    sched_proc = cli_runner(
        ["schedule", "--profile", "cli_prof", "--status"],
        env={"OMNIPOST_PROFILE": "env_prof"},
    )
    assert sched_proc.returncode == 0


# 9. Render modules (F1/F5) x Profile-isolated shots/ directory
def test_t3_render_infocard_and_fonts_use_profile_shots_dir(
    isolated_home: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from render import cards, fonts, infocard
    from scripts import settings

    _seed_profile(isolated_home, "render_iso_acct")
    monkeypatch.setenv("OMNIPOST_PROFILE", "render_iso_acct")

    font_css = fonts.get_font_css()
    assert "@font-face" in font_css and "Geist" in font_css

    slide = {
        "headline": "Isolated Render Output",
        "tag": "ARCHITECTURE",
        "panel_tag": "KEY TAKEAWAY",
        "page_label": "SUMMARY",
        "body": "Render outputs route into profile-isolated shots.",
        "bullets": ["Offline Geist font embedding works cleanly"],
        "source": "omnipost.local",
        "timestamp": "2026-12-07",
    }
    html_doc = cards.render_card_html(slide, current_idx=0, total_count=1, author="@render_iso", font_css=font_css)
    assert "Isolated Render Output" in html_doc

    repo_shots_before = sorted((REPO_ROOT / "shots").glob("*")) if (REPO_ROOT / "shots").exists() else []
    target_out = settings.data_dir("shots") / "render_card.png"
    produced = infocard.create_infocard(
        title="Profile Isolated Card",
        body="Generated strictly inside profile shots directory.",
        output_path=target_out,
    )
    expected_dir = (isolated_home / ".omnipost" / "profiles" / "render_iso_acct" / "shots").resolve()
    assert produced.resolve() == (expected_dir / "render_card.png").resolve()
    assert produced.exists() and produced.stat().st_size > 1000
    repo_shots_after = sorted((REPO_ROOT / "shots").glob("*")) if (REPO_ROOT / "shots").exists() else []
    assert repo_shots_after == repo_shots_before
