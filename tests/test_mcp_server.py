"""Tests for OmniPost v4.0 stdio JSON-RPC 2.0 MCP Server."""
from __future__ import annotations

import io
import json
from unittest.mock import patch

from omnipost import mcp_server


def test_mcp_initialize_and_tools_list_over_stdio():
    requests_in = "\n".join([
        json.dumps({"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}),
        json.dumps({"jsonrpc": "2.0", "method": "notifications/initialized"}),
        json.dumps({"jsonrpc": "2.0", "id": 2, "method": "tools/list"}),
    ]) + "\n"
    stdin = io.StringIO(requests_in)
    stdout = io.StringIO()

    rc = mcp_server.serve_stdio(stdin=stdin, stdout=stdout)
    assert rc == 0

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert len(lines) == 2
    assert lines[0]["id"] == 1
    assert lines[0]["result"]["serverInfo"]["name"] == "omnipost-mcp"

    tool_names = [t["name"] for t in lines[1]["result"]["tools"]]
    assert tool_names == ["doctor", "draft_post", "capture_repo", "publish_post", "get_analytics"]


def test_mcp_publish_post_defaults_to_dry_run_true():
    stdin = io.StringIO(
        json.dumps({
            "jsonrpc": "2.0",
            "id": 10,
            "method": "tools/call",
            "params": {"name": "publish_post", "arguments": {"text": "Hello MCP"}},
        }) + "\n"
    )
    stdout = io.StringIO()

    with patch("scripts.publish_now.main_with_args", return_value=0) as mock_pub:
        mcp_server.serve_stdio(stdin=stdin, stdout=stdout)

    mock_pub.assert_called_once()
    assert mock_pub.call_args.kwargs["dry_run"] is True
    resp = json.loads(stdout.getvalue().strip())
    payload = json.loads(resp["result"]["content"][0]["text"])
    assert payload["ok"] is True
    assert payload["dry_run"] is True


def test_mcp_doctor_and_capture_repo_tools():
    stdin = io.StringIO(
        "\n".join([
            json.dumps({"jsonrpc": "2.0", "id": 20, "method": "tools/call", "params": {"name": "doctor", "arguments": {"no_live": True}}}),
            json.dumps({"jsonrpc": "2.0", "id": 21, "method": "tools/call", "params": {"name": "capture_repo", "arguments": {"repo_url": "https://github.com/a/b"}}}),
        ]) + "\n"
    )
    stdout = io.StringIO()

    with patch("scripts.doctor.main", return_value=0), \
         patch("scripts.github_capture.capture_repo_screenshot", return_value="shots/repo_preview.png"):
        mcp_server.serve_stdio(stdin=stdin, stdout=stdout)

    lines = [json.loads(line) for line in stdout.getvalue().strip().splitlines()]
    assert json.loads(lines[0]["result"]["content"][0]["text"])["ok"] is True
    cap_res = json.loads(lines[1]["result"]["content"][0]["text"])
    assert cap_res["ok"] is True
    assert cap_res["path"] == "shots/repo_preview.png"
