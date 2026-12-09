"""Unit tests for OmniPost Polar.sh licensing boundary (`omnipost/license.py`)."""
from __future__ import annotations

import hashlib
import http.client
import io
import json
import os
import socket
import threading
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

import omnipost.license as license_mod
from omnipost.license import (
    DEFAULT_POLAR_ORGANIZATION_ID,
    DEVICE_LIMITS,
    OFFLINE_GRACE_DAYS,
    POLAR_ACTIVATE_URL,
    LicenseError,
    activate_license,
    enforce_tier,
    get_license_path,
    get_license_status,
    get_license_tier,
    get_machine_fingerprint,
    has_tier,
    license_cache_path,
    require_tier,
    resolve_organization_id,
)


class _FakeHTTPResponse:
    def __init__(self, payload: dict[str, Any] | list[Any] | str, status: int = 200) -> None:
        self.status = status
        if isinstance(payload, str):
            self._raw = payload.encode("utf-8")
        else:
            self._raw = json.dumps(payload).encode("utf-8")

    def read(self) -> bytes:
        return self._raw

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return False


def _make_http_error(code: int, body: dict[str, Any] | str) -> urllib.error.HTTPError:
    raw = body.encode("utf-8") if isinstance(body, str) else json.dumps(body).encode("utf-8")
    return urllib.error.HTTPError(
        url=POLAR_ACTIVATE_URL,
        code=code,
        msg="HTTP Error",
        hdrs=None,  # type: ignore[arg-type]
        fp=io.BytesIO(raw),
    )


@pytest.fixture
def isolated_home(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.delenv("OMNIPOST_POLAR_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("POLAR_ORGANIZATION_ID", raising=False)
    monkeypatch.delenv("OMNIPOST_GUMROAD_PRODUCT_ID", raising=False)
    monkeypatch.delenv("OMNIPOST_GUMROAD_PERMALINK", raising=False)
    monkeypatch.delenv("OMNIPOST_LICENSE_BYPASS", raising=False)
    return tmp_path


class TestMachineFingerprintAndPaths:
    def test_license_path_resolves_dynamically_from_home(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        home_a = tmp_path / "home_a"
        home_b = tmp_path / "home_b"
        monkeypatch.setattr(Path, "home", lambda: home_a)
        assert get_license_path() == home_a / ".omnipost" / "license.json"
        assert license_cache_path() == home_a / ".omnipost" / "license.json"

        monkeypatch.setattr(Path, "home", lambda: home_b)
        assert get_license_path() == home_b / ".omnipost" / "license.json"

    def test_machine_fingerprint_deterministic_and_sensitive_to_host_and_node(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(socket, "gethostname", lambda: "builder-box-01")
        monkeypatch.setattr(uuid, "getnode", lambda: 0x112233445566)

        fp1 = get_machine_fingerprint()
        fp2 = get_machine_fingerprint()
        expected = hashlib.sha256(b"builder-box-01:18838586676582").hexdigest()
        assert fp1 == fp2 == expected
        assert len(fp1) == 64

        monkeypatch.setattr(socket, "gethostname", lambda: "builder-box-02")
        fp_host_changed = get_machine_fingerprint()
        assert fp_host_changed != fp1

        monkeypatch.setattr(socket, "gethostname", lambda: "builder-box-01")
        monkeypatch.setattr(uuid, "getnode", lambda: 0xAABBCCDDEEFF)
        fp_node_changed = get_machine_fingerprint()
        assert fp_node_changed != fp1


class TestOrganizationResolution:
    def test_org_id_precedence_and_missing_raises(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OMNIPOST_POLAR_ORGANIZATION_ID", raising=False)
        monkeypatch.delenv("POLAR_ORGANIZATION_ID", raising=False)
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")

        with pytest.raises(LicenseError, match="organization"):
            resolve_organization_id()

        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "org_default")
        assert resolve_organization_id() == "org_default"

        monkeypatch.setenv("POLAR_ORGANIZATION_ID", "org_polar_fallback")
        assert resolve_organization_id() == "org_polar_fallback"

        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org_omnipost_primary")
        assert resolve_organization_id() == "org_omnipost_primary"

        assert resolve_organization_id("  org_explicit  ") == "org_explicit"

        with pytest.raises(LicenseError):
            resolve_organization_id("   ")


class TestActivateLicense:
    def test_activate_pro_success_posts_expected_payload_and_caches_atomically(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(socket, "gethostname", lambda: "dev-workstation")
        monkeypatch.setattr(uuid, "getnode", lambda: 0x010203040506)
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-uuid-pro")

        captured: dict[str, Any] = {}

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeHTTPResponse:
            captured["url"] = req.full_url
            captured["method"] = req.get_method()
            captured["timeout"] = timeout
            captured["headers"] = {k.lower(): v for k, v in req.header_items()}
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _FakeHTTPResponse(
                {
                    "id": "act-uuid-123",
                    "label": "omnipost:dev-workstation",
                    "license_key": {
                        "status": "granted",
                        "limit_activations": 2,
                        "usage": 1,
                        "limit_usage": None,
                        "expires_at": None,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        record = activate_license("  OMNI-PRO-1111-2222  ")

        assert captured["url"] == POLAR_ACTIVATE_URL
        assert captured["method"] == "POST"
        assert captured["headers"]["content-type"] == "application/json"
        assert captured["headers"]["accept"] == "application/json"
        assert captured["body"]["key"] == "OMNI-PRO-1111-2222"
        assert captured["body"]["organization_id"] == "org-uuid-pro"
        assert captured["body"]["meta"]["machine_id"] == get_machine_fingerprint()
        assert captured["body"]["meta"]["client"] == "omnipost"

        assert record["tier"] == "pro"
        assert record["device_limit"] == DEVICE_LIMITS["pro"] == 2
        assert record["activation_id"] == "act-uuid-123"
        assert record["organization_id"] == "org-uuid-pro"
        assert record["machine_id"] == get_machine_fingerprint()

        cache_file = isolated_home / ".omnipost" / "license.json"
        assert cache_file.is_file()
        persisted = json.loads(cache_file.read_text(encoding="utf-8"))
        assert persisted == record
        assert list(cache_file.parent.glob("*.tmp.*")) == []

        assert get_license_tier() == "pro"

    def test_activate_agency_ignores_macbook_pro_label(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(socket, "gethostname", lambda: "MacBook Pro")
        monkeypatch.setenv("POLAR_ORGANIZATION_ID", "org-fallback")
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-primary")

        seen_orgs: list[str] = []

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeHTTPResponse:
            body = json.loads(req.data.decode("utf-8"))
            seen_orgs.append(body["organization_id"])
            return _FakeHTTPResponse(
                {
                    "id": "act-agency-1",
                    "label": "MacBook Pro",
                    "meta": {"tier": "agency"},
                    "license_key": {
                        "status": "granted",
                        "limit_activations": 5,
                        "usage": 2,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        record = activate_license("OMNI-AGENCY-9999", organization_id="org-explicit")
        assert seen_orgs == ["org-explicit"]
        assert record["tier"] == "agency"
        assert record["device_limit"] == DEVICE_LIMITS["agency"] == 5
        assert get_license_tier() == "agency"

    def test_activate_agency_inferred_from_limit_activations_5_with_macbook_pro_label(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeHTTPResponse:
            return _FakeHTTPResponse(
                {
                    "id": "act-agency-limit",
                    "label": "MacBook Pro",
                    "license_key": {
                        "status": "granted",
                        "limit_activations": 5,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        record = activate_license("OMNI-AG-5")
        assert record["tier"] == "agency"
        assert record["device_limit"] == 5

    @pytest.mark.parametrize("bad_key", ["", "   ", None])
    def test_activate_rejects_blank_key_without_http(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, bad_key: Any
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("HTTP call must not be made for blank key")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")

        with pytest.raises(LicenseError):
            activate_license(bad_key)  # type: ignore[arg-type]
        assert not get_license_path().exists()

    def test_activate_rejects_missing_org_id_without_http(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        def boom(*args: Any, **kwargs: Any) -> Any:
            raise AssertionError("HTTP call must not be made when org ID is missing")

        monkeypatch.setattr(urllib.request, "urlopen", boom)
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")
        monkeypatch.setattr(license_mod, "DEFAULT_GUMROAD_PRODUCT_PERMALINK", "")

        with pytest.raises(LicenseError):
            activate_license("OMNI-VALID-KEY")
        with pytest.raises(LicenseError, match="organization_id"):
            activate_license("OMNI-VALID-KEY", organization_id="")
        assert not get_license_path().exists()

    def test_activate_http_403_device_limit_does_not_overwrite_cache(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        existing = {"tier": "pro", "sentinel": True}
        cache_path = get_license_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(json.dumps(existing), encoding="utf-8")

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> Any:
            raise _make_http_error(
                403,
                {"error": "NotPermitted", "detail": "License key activation limit reached"},
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(LicenseError) as exc_info:
            activate_license("OMNI-OVER-LIMIT")
        assert exc_info.value.status_code == 403
        assert "activation limit" in str(exc_info.value).lower()
        assert json.loads(cache_path.read_text(encoding="utf-8")) == existing

    @pytest.mark.parametrize(
        "payload",
        [
            {"id": "a1", "license_key": {"status": "granted", "limit_activations": 0}},
            {
                "id": "a2",
                "license_key": {
                    "status": "granted",
                    "limit_activations": 2,
                    "activations_count": 3,
                },
            },
            {
                "id": "a3",
                "license_key": {
                    "status": "granted",
                    "limit_activations": 2,
                    "usage": 3,
                    "limit_usage": None,
                },
            },
            {
                "id": "a4",
                "activations": ["d1", "d2", "d3"],
                "license_key": {"status": "granted", "limit_activations": 2},
            },
        ],
    )
    def test_activate_rejects_response_exceeding_device_limit(
        self,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request, "urlopen", lambda req, timeout=0: _FakeHTTPResponse(payload)
        )
        with pytest.raises(LicenseError):
            activate_license("OMNI-EXCEEDED")
        assert not get_license_path().exists()

    @pytest.mark.parametrize(
        ("code", "body"),
        [
            (404, {"error": "ResourceNotFound", "detail": "License key not found"}),
            (422, {"detail": [{"loc": ["body", "organization_id"], "msg": "invalid uuid"}]}),
            (500, "Internal Server Error"),
        ],
    )
    def test_activate_http_error_codes_raise_license_error(
        self,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        code: int,
        body: dict[str, Any] | str,
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: (_ for _ in ()).throw(_make_http_error(code, body)),
        )
        with pytest.raises(LicenseError) as exc_info:
            activate_license("OMNI-BAD-HTTP")
        assert exc_info.value.status_code == code
        assert not get_license_path().exists()

    @pytest.mark.parametrize(
        "exc",
        [
            urllib.error.URLError("DNS lookup failed"),
            http.client.BadStatusLine("HTTP/1.1"),
            TimeoutError("timed out"),
        ],
    )
    def test_activate_network_errors_raise_license_error(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, exc: Exception
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: (_ for _ in ()).throw(exc),
        )
        with pytest.raises(LicenseError, match="Network error"):
            activate_license("OMNI-NET-FAIL")
        assert not get_license_path().exists()

    @pytest.mark.parametrize("bad_status", ["revoked", "disabled"])
    def test_activate_rejects_revoked_or_disabled_key(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, bad_status: str
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"id": "a1", "license_key": {"status": bad_status}}
            ),
        )
        with pytest.raises(LicenseError):
            activate_license("OMNI-REVOKED")
        assert not get_license_path().exists()

    def test_activate_rejects_expired_key(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {
                    "id": "a1",
                    "license_key": {
                        "status": "granted",
                        "expires_at": "2020-01-01T00:00:00Z",
                    },
                }
            ),
        )
        with pytest.raises(LicenseError, match="expired"):
            activate_license("OMNI-EXPIRED")
        assert not get_license_path().exists()

    @pytest.mark.parametrize(
        ("payload", "expected_tier", "expected_limit"),
        [
            (
                {
                    "id": "act-underscore-ag-1",
                    "license_key": {
                        "status": "granted",
                        "benefit": {"name": "OmniPost Agency_Plan"},
                    },
                },
                "agency",
                5,
            ),
            (
                {
                    "id": "act-underscore-ag-2",
                    "license_key": {
                        "status": "granted",
                        "product": {"name": "omnipost_agency"},
                    },
                },
                "agency",
                5,
            ),
            (
                {
                    "id": "act-underscore-pro",
                    "license_key": {
                        "status": "granted",
                        "product": {"name": "omnipost_pro_v2"},
                    },
                },
                "pro",
                2,
            ),
            (
                {
                    "id": "act-productive-5",
                    "license_key": {
                        "status": "granted",
                        "product": {"name": "Productive Workspace"},
                        "limit_activations": 5,
                    },
                },
                "agency",
                5,
            ),
        ],
    )
    def test_activate_tier_detection_handles_underscore_boundaries(
        self,
        isolated_home: Path,
        monkeypatch: pytest.MonkeyPatch,
        payload: dict[str, Any],
        expected_tier: str,
        expected_limit: int,
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(payload),
        )
        record = activate_license("OMNI-UNDERSCORE-TEST")
        assert record["tier"] == expected_tier
        assert record["device_limit"] == expected_limit
        assert get_license_tier() == expected_tier

    def test_activate_http_error_incomplete_read_raises_license_error(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")

        class _TruncatedHTTPError(urllib.error.HTTPError):
            def read(self, amt: int | None = None) -> bytes:
                raise http.client.IncompleteRead(b'{"error":', 42)

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> Any:
            raise _TruncatedHTTPError(
                url=POLAR_ACTIVATE_URL,
                code=502,
                msg="Bad Gateway",
                hdrs=None,  # type: ignore[arg-type]
                fp=None,
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

        with pytest.raises(LicenseError) as exc_info:
            activate_license("OMNI-TRUNCATED-ERR")
        assert exc_info.value.code == "api_error"
        assert exc_info.value.status_code == 502
        assert not get_license_path().exists()


class TestTierEvaluationAndOfflineGrace:
    def test_missing_corrupt_and_invalid_cache_return_free(
        self, isolated_home: Path
    ) -> None:
        assert get_license_tier() == "free"
        status_missing = get_license_status()
        assert status_missing["tier"] == "free"
        assert status_missing["valid"] is False
        assert status_missing["cached"] is False

        cache_path = get_license_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text("{corrupt-json", encoding="utf-8")
        assert get_license_tier() == "free"
        assert get_license_status()["status"] == "corrupt"

        cache_path.write_text(json.dumps(["not", "a", "dict"]), encoding="utf-8")
        assert get_license_tier() == "free"

        cache_path.write_text(
            json.dumps(
                {
                    "tier": "enterprise",
                    "machine_id": get_machine_fingerprint(),
                    "validated_at": datetime.now(timezone.utc).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        assert get_license_tier() == "free"

    def test_machine_mismatch_fails_closed(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(socket, "gethostname", lambda: "machine-a")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"id": "a1", "license_key": {"status": "granted", "limit_activations": 2}}
            ),
        )
        activate_license("OMNI-PORTABLE-TEST")
        assert get_license_tier() == "pro"

        monkeypatch.setattr(socket, "gethostname", lambda: "machine-b")
        assert get_license_tier() == "free"
        diag = get_license_status()
        assert diag["valid"] is False
        assert diag["status"] == "machine_mismatch"
        assert diag["reason"] == "machine_mismatch"

    def test_offline_grace_boundary_13d23h_vs_14d1s_and_z_naive_timestamps(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        t0 = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)
        grace_end = t0 + timedelta(days=OFFLINE_GRACE_DAYS)

        class _Clock(datetime):
            current = t0

            @classmethod
            def now(cls, tz: Any = None) -> datetime:
                return cls.current

        monkeypatch.setattr(license_mod, "datetime", _Clock)

        cache_path = get_license_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    "key": "OMNI-1234-5678-ABCD",
                    "tier": "pro",
                    "activation_id": "act-grace",
                    "machine_id": get_machine_fingerprint(),
                    "validated_at": t0.strftime("%Y-%m-%dT%H:%M:%S"),  # naive ISO
                    "expires_grace_at": grace_end.strftime("%Y-%m-%dT%H:%M:%SZ"),  # Z suffix
                    "organization_id": "org-1",
                    "device_limit": 2,
                    "status": "granted",
                    "expires_at": None,
                }
            ),
            encoding="utf-8",
        )

        # Within 14-day grace: 13 days 23 hours elapsed
        _Clock.current = t0 + timedelta(days=13, hours=23)
        assert get_license_tier() == "pro"
        status_ok = get_license_status()
        assert status_ok["valid"] is True
        assert status_ok["status"] == "active"
        assert 0.0 < status_ok["grace_remaining_days"] < 0.1

        # Past 14-day grace: 14 days 1 second elapsed
        _Clock.current = t0 + timedelta(days=14, seconds=1)
        assert get_license_tier() == "free"
        status_exp = get_license_status()
        assert status_exp["valid"] is False
        assert status_exp["status"] == "expired_grace"
        assert status_exp["reason"] == "grace_expired"
        assert status_exp["grace_remaining_days"] == 0.0

    def test_cached_license_expires_at_overrides_grace_window(
        self, isolated_home: Path
    ) -> None:
        now = datetime.now(timezone.utc)
        cache_path = get_license_path()
        cache_path.parent.mkdir(parents=True, exist_ok=True)
        cache_path.write_text(
            json.dumps(
                {
                    "key": "OMNI-EXP-1234",
                    "tier": "agency",
                    "activation_id": "act-exp",
                    "machine_id": get_machine_fingerprint(),
                    "validated_at": now.isoformat(),
                    "expires_grace_at": (now + timedelta(days=OFFLINE_GRACE_DAYS)).isoformat(),
                    "organization_id": "org-1",
                    "device_limit": 5,
                    "status": "granted",
                    "expires_at": (now - timedelta(minutes=1)).isoformat(),
                }
            ),
            encoding="utf-8",
        )
        assert get_license_tier() == "free"
        diag = get_license_status()
        assert diag["valid"] is False
        assert diag["status"] == "expired"
        assert diag["reason"] == "license_expired"

    def test_get_license_status_masks_raw_key(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"id": "act-999", "license_key": {"status": "granted", "limit_activations": 2}}
            ),
        )
        raw_key = "OMNI-SECRET-PREFIX-9876"
        activate_license(raw_key)

        diag = get_license_status()
        assert diag["tier"] == "pro"
        assert diag["valid"] is True
        assert diag["cached"] is True
        assert diag["activation_id"] == "act-999"
        assert diag["device_limit"] == 2
        assert diag["grace_remaining_days"] > 13.0
        assert diag["key_preview"] == "****-9876"
        assert raw_key not in json.dumps(diag)

    def test_concurrent_cache_writes_and_reads_have_no_races_or_tmp_leaks(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {
                    "id": "act-concurrent",
                    "license_key": {"status": "granted", "limit_activations": 2},
                }
            ),
        )
        activate_license("OMNI-CONCURRENT-INIT")

        num_writers = 4
        writes_per_writer = 25
        num_readers = 4
        barrier = threading.Barrier(num_writers + num_readers)
        stop_readers = threading.Event()
        write_errors: list[BaseException] = []
        corrupt_reads: list[dict[str, Any]] = []
        read_errors: list[BaseException] = []
        err_lock = threading.Lock()

        def writer(idx: int) -> None:
            try:
                barrier.wait(timeout=10)
                for step in range(writes_per_writer):
                    activate_license(f"OMNI-CONC-{idx}-{step}")
            except BaseException as exc:  # pragma: no cover - failure capture
                with err_lock:
                    write_errors.append(exc)

        def reader() -> None:
            try:
                barrier.wait(timeout=10)
                while not stop_readers.is_set():
                    status = get_license_status()
                    if status["status"] != "active" or status["tier"] != "pro":
                        with err_lock:
                            corrupt_reads.append(status)
            except BaseException as exc:  # pragma: no cover - failure capture
                with err_lock:
                    read_errors.append(exc)

        writer_threads = [threading.Thread(target=writer, args=(i,)) for i in range(num_writers)]
        reader_threads = [threading.Thread(target=reader) for _ in range(num_readers)]
        for t in reader_threads + writer_threads:
            t.start()
        for t in writer_threads:
            t.join(timeout=30)
        stop_readers.set()
        for t in reader_threads:
            t.join(timeout=10)

        assert write_errors == []
        assert read_errors == []
        assert corrupt_reads == []
        cache_path = get_license_path()
        assert cache_path.is_file()
        assert list(cache_path.parent.glob("*.tmp.*")) == []

    def test_transient_permission_error_retries_recover_on_write_and_read(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {
                    "id": "act-retry",
                    "license_key": {"status": "granted", "limit_activations": 2},
                }
            ),
        )

        real_replace = os.replace
        replace_attempts = 0

        def flaky_replace(src: Any, dst: Any) -> None:
            nonlocal replace_attempts
            replace_attempts += 1
            if replace_attempts <= 2:
                raise PermissionError(5, "Access is denied", str(src))
            real_replace(src, dst)

        monkeypatch.setattr(os, "replace", flaky_replace)
        record = activate_license("OMNI-RETRY-WRITE")
        assert replace_attempts == 3
        assert record["tier"] == "pro"
        assert list(get_license_path().parent.glob("*.tmp.*")) == []

        real_read_text = Path.read_text
        read_attempts = 0

        def flaky_read_text(self_path: Path, *args: Any, **kwargs: Any) -> str:
            nonlocal read_attempts
            if self_path == get_license_path():
                read_attempts += 1
                if read_attempts <= 2:
                    raise PermissionError(5, "Access is denied", str(self_path))
            return real_read_text(self_path, *args, **kwargs)

        monkeypatch.setattr(Path, "read_text", flaky_read_text)
        status = get_license_status()
        assert read_attempts == 3
        assert status["valid"] is True
        assert status["tier"] == "pro"


class TestTierGatingAndPhase1Boundary:
    def test_require_tier_helpers_and_all_call_patterns(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # Invalid tier names must raise ValueError immediately
        with pytest.raises(ValueError):
            has_tier("enterprise")
        with pytest.raises(ValueError):
            enforce_tier("platinum")
        with pytest.raises(ValueError):
            require_tier("unknown")

        # Decorating while tier is 'free' must NOT raise at decoration/import time
        @require_tier("pro")
        def pro_feature(x: int) -> int:
            return x * 2

        @require_tier("agency")
        def agency_feature() -> str:
            return "agency-ok"

        def plain_fn() -> str:
            return "wrapped-ok"

        wrapped_direct = require_tier("pro", plain_fn)

        # Under 'free' tier: free passes, pro & agency raise LicenseError
        assert has_tier("free") is True
        assert has_tier("pro") is False
        assert has_tier("agency") is False
        assert enforce_tier("free") == "free"
        with pytest.raises(LicenseError):
            pro_feature(5)
        with pytest.raises(LicenseError):
            wrapped_direct()
        with pytest.raises(LicenseError):
            require_tier("pro")()
        with pytest.raises(LicenseError):
            with require_tier("pro"):
                pass

        # Activate 'pro' tier: free & pro pass, agency still fails
        monkeypatch.setenv("OMNIPOST_POLAR_ORGANIZATION_ID", "org-1")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"id": "a-pro", "license_key": {"status": "granted", "limit_activations": 2}}
            ),
        )
        activate_license("OMNI-PRO-KEY")
        assert has_tier("pro") is True
        assert has_tier("agency") is False
        assert pro_feature(5) == 10
        assert wrapped_direct() == "wrapped-ok"
        assert require_tier("pro")() == "pro"
        with require_tier("pro") as active_tier:
            assert active_tier == "pro"
        with pytest.raises(LicenseError):
            agency_feature()

        # Activate 'agency' tier: free, pro, and agency all pass
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"id": "a-ag", "license_key": {"status": "granted", "limit_activations": 5}}
            ),
        )
        activate_license("OMNI-AGENCY-KEY")
        assert has_tier("free") is True
        assert has_tier("pro") is True
        assert has_tier("agency") is True
        assert pro_feature(7) == 14
        assert agency_feature() == "agency-ok"

    def test_phase1_non_blocking_local_workflows_on_free_tier(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.delenv("OMNIPOST_PROFILE", raising=False)
        assert get_license_tier() == "free"

        import omnipost.cli as cli_mod
        import scripts.settings as settings_mod

        cfg = settings_mod.load()
        assert isinstance(cfg, dict)
        assert "platforms" in cfg

        parser = cli_mod.build_parser()
        ns = parser.parse_args(["doctor", "--no-live"])
        assert ns.command == "doctor"
        assert ns.live is False


class TestGumroadActivationAndTierGating:
    def test_gumroad_activate_pro_default_permalink_and_offline_grace(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")
        captured: dict[str, Any] = {}

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeHTTPResponse:
            captured["url"] = req.full_url
            captured["body"] = req.data.decode("utf-8")
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "uses": 1,
                    "purchase": {
                        "id": "gum-sale-pro-1",
                        "product_name": "OmniPost Pro",
                        "variants": "(Pro)",
                        "refunded": False,
                        "chargebacked": False,
                        "disputed": False,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        record = activate_license("GUM-PRO-KEY-1234")

        assert captured["url"] == license_mod.GUMROAD_VERIFY_URL
        assert "license_key=GUM-PRO-KEY-1234" in captured["body"]
        assert "product_permalink=omnipost-pro" in captured["body"]
        assert "increment_uses_count=true" in captured["body"]
        assert record["provider"] == "gumroad"
        assert record["tier"] == "pro"
        assert record["device_limit"] == 2
        assert record["activation_id"] == "gum-sale-pro-1"
        assert get_license_tier() == "pro"
        assert get_license_status()["grace_remaining_days"] > 13.0

    @pytest.mark.parametrize("variant", ["(Agency)", "Done-For-You"])
    def test_gumroad_activate_agency_and_done_for_you_variants(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, variant: str
    ) -> None:
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")
        monkeypatch.setenv("OMNIPOST_GUMROAD_PRODUCT_ID", "prod_gum_123")
        captured: dict[str, Any] = {}

        def fake_urlopen(req: urllib.request.Request, timeout: float = 0) -> _FakeHTTPResponse:
            captured["body"] = req.data.decode("utf-8")
            return _FakeHTTPResponse(
                {
                    "success": True,
                    "uses": 5,
                    "purchase": {
                        "id": "gum-sale-ag-1",
                        "product_name": "OmniPost",
                        "variants": variant,
                        "refunded": False,
                        "chargebacked": False,
                        "disputed": False,
                    },
                }
            )

        monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)
        record = activate_license("GUM-AG-KEY")
        assert "product_id=prod_gum_123" in captured["body"]
        assert record["tier"] == "agency"
        assert record["device_limit"] == 5

    @pytest.mark.parametrize("bad_flag", ["refunded", "chargebacked", "disputed"])
    def test_gumroad_rejects_refunded_chargebacked_disputed(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch, bad_flag: str
    ) -> None:
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {
                    "success": True,
                    "uses": 1,
                    "purchase": {
                        "id": "gum-bad-1",
                        "product_name": "OmniPost Pro",
                        bad_flag: True,
                    },
                }
            ),
        )
        with pytest.raises(LicenseError, match=bad_flag):
            activate_license("GUM-REVOKED-KEY")
        assert not get_license_path().exists()

    def test_gumroad_rejects_device_limit_exceeded_and_success_false(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(license_mod, "DEFAULT_POLAR_ORGANIZATION_ID", "")
        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {
                    "success": True,
                    "uses": 3,
                    "purchase": {"id": "gum-over-pro", "variants": "(Pro)"},
                }
            ),
        )
        with pytest.raises(LicenseError, match="limit exceeded"):
            activate_license("GUM-OVER-PRO")

        monkeypatch.setattr(
            urllib.request,
            "urlopen",
            lambda req, timeout=0: _FakeHTTPResponse(
                {"success": False, "message": "That license does not exist."}
            ),
        )
        with pytest.raises(LicenseError, match="does not exist"):
            activate_license("GUM-INVALID")

    def test_mcp_and_named_profile_require_pro_tier_unless_bypassed(
        self, isolated_home: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        import io
        import omnipost.cli as cli_mod
        from omnipost import mcp_server

        # 1. Free tier blocks serve_stdio and cli mcp
        with pytest.raises(LicenseError, match="Pro tier"):
            mcp_server.serve_stdio(stdin=io.StringIO(""), stdout=io.StringIO())
        assert cli_mod.main(["mcp"]) == 1

        # 2. Free tier blocks named --profile for gated commands (e.g. post, schedule)
        assert cli_mod.main(["post", "--profile", "client_a", "--dry-run"]) == 1
        assert cli_mod.main(["schedule", "--profile", "client_a", "--status"]) == 1

        # 3. Free tier allows init/doctor/activate even with --profile, and allows --profile default
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("scripts.doctor.main", lambda argv: 0)
            assert cli_mod.main(["doctor", "--profile", "client_a", "--no-live"]) == 0
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("scripts.wizard.main", lambda *a, **kw: 0)
            assert cli_mod.main(["init", "--profile", "client_a", "--non-interactive"]) == 0
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("scripts.publish_now.main_with_args", lambda **kw: 0)
            assert cli_mod.main(["post", "--profile", "default", "--text", "hi", "--dry-run"]) == 0

        # 4. OMNIPOST_LICENSE_BYPASS=1 unlocks mcp & named --profile
        monkeypatch.setenv("OMNIPOST_LICENSE_BYPASS", "1")
        assert mcp_server.serve_stdio(stdin=io.StringIO(""), stdout=io.StringIO()) == 0
        with pytest.MonkeyPatch.context() as mp:
            mp.setattr("scripts.publish_now.main_with_args", lambda **kw: 0)
            assert cli_mod.main(["post", "--profile", "client_a", "--text", "hi", "--dry-run"]) == 0
