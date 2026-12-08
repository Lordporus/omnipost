"""Tests for Dual Mode (Official REST API vs $0 Chrome CDP fallback) on X and LinkedIn."""
from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from adapters.base import PublishPayload
from adapters.linkedin import LinkedInAdapter
from adapters.x import XAdapter


@pytest.fixture(autouse=True)
def _isolate_state_and_home(tmp_path, monkeypatch):
    """Ensure dual-mode adapter tests never write to the user's live state.json."""
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv("USERPROFILE", str(tmp_path))
    monkeypatch.setenv("OMNIPOST_PROFILE", "test_dual_mode")


def test_x_uses_official_api_when_bearer_token_set(monkeypatch):
    monkeypatch.setenv("OMNIPOST_X_ACCESS_TOKEN", "x-bearer-secret")
    adapter = XAdapter()

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.content = b'{"data":{"id":"987654321"}}'
    mock_resp.json.return_value = {"data": {"id": "987654321"}}

    with patch("adapters.x.requests.post", return_value=mock_resp) as mock_post, \
         patch("adapters.x.browser.ensure_chrome") as mock_chrome:
        res = adapter.publish(PublishPayload(text="Hello via X API", extra_metadata={"reply_text": "Repo: https://github.com/a/b"}))

    mock_chrome.assert_not_called()
    assert mock_post.call_count == 2  # main tweet + reply
    assert res.success is True
    assert res.verified is True
    assert res.post_id == "987654321"
    assert res.url == "https://x.com/i/web/status/987654321"


def test_x_falls_back_to_cdp_when_token_absent(monkeypatch):
    monkeypatch.delenv("OMNIPOST_X_ACCESS_TOKEN", raising=False)
    adapter = XAdapter()

    with patch("adapters.x.settings.load", return_value={"platforms": {"x": {}}, "browser": {"port": 9444}}), \
         patch("adapters.x.browser.ensure_chrome") as mock_chrome, \
         patch("adapters.x.post.do_post", return_value={"posted": True, "verified": True, "toast_sent": True, "tweet_url": "https://x.com/u/status/1"}):
        res = adapter.publish(PublishPayload(text="Hello via CDP"))

    mock_chrome.assert_called_once()
    assert res.success is True
    assert res.verified is True
    assert res.url == "https://x.com/u/status/1"


def test_linkedin_uses_official_api_when_token_and_urn_set(monkeypatch):
    monkeypatch.setenv("OMNIPOST_LINKEDIN_ACCESS_TOKEN", "li-token-123")
    monkeypatch.setenv("OMNIPOST_LINKEDIN_PERSON_URN", "abc123")
    adapter = LinkedInAdapter(port=9444)

    mock_resp = MagicMock()
    mock_resp.status_code = 201
    mock_resp.headers = {"x-restli-id": "urn:li:share:555666"}
    mock_resp.content = b""

    with patch("requests.post", return_value=mock_resp) as mock_post, \
         patch.object(adapter, "_async_publish") as mock_cdp:
        res = adapter.publish(PublishPayload(text="Hello via LinkedIn REST"))

    mock_cdp.assert_not_called()
    mock_post.assert_called_once()
    sent_json = mock_post.call_args.kwargs["json"]
    assert sent_json["author"] == "urn:li:person:abc123"
    assert res.success is True
    assert res.verified is True
    assert res.post_id == "urn:li:share:555666"
    assert "urn:li:share:555666" in (res.url or "")


def test_linkedin_falls_back_to_cdp_when_credentials_absent(monkeypatch):
    monkeypatch.delenv("OMNIPOST_LINKEDIN_ACCESS_TOKEN", raising=False)
    monkeypatch.delenv("OMNIPOST_LINKEDIN_PERSON_URN", raising=False)
    adapter = LinkedInAdapter(port=9444)

    async def fake_cdp(_payload):
        from adapters.base import PublishResult
        return PublishResult(platform="linkedin", success=True, verified=True, url="https://www.linkedin.com/feed/update/urn:li:activity:1/")

    with patch("adapters.linkedin.settings.load", return_value={"platforms": {"linkedin": {}}, "browser": {"port": 9444}}), \
         patch.object(adapter, "_async_publish", side_effect=fake_cdp) as mock_cdp:
        res = adapter.publish(PublishPayload(text="Hello via LinkedIn CDP"))

    mock_cdp.assert_called_once()
    assert res.success is True
    assert res.verified is True
