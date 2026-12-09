"""Polar.sh licensing boundary for OmniPost (staged for open-core extraction).

Zero-coupling stdlib-only module implementing:
- Deterministic machine fingerprinting (hostname + uuid.getnode())
- Polar.sh customer-portal license key activation & device limit enforcement
- Atomic ~/.omnipost/license.json caching (resolved dynamically via Path.home())
- 14-day offline grace period & fail-closed tier evaluation
- Non-blocking tier gating helpers (has_tier, enforce_tier, require_tier)
"""
from __future__ import annotations

import functools
import hashlib
import http.client
import json
import os
import re
import socket
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Literal, TypeVar

_REAL_DATETIME = datetime

POLAR_ACTIVATE_URL = "https://api.polar.sh/v1/customer-portal/license-keys/activate"
DEFAULT_POLAR_ORGANIZATION_ID = ""
GUMROAD_VERIFY_URL = "https://api.gumroad.com/v2/licenses/verify"
DEFAULT_GUMROAD_PRODUCT_PERMALINK = "omnipost-pro"
OFFLINE_GRACE_DAYS = 14
DEVICE_LIMITS: dict[str, int] = {"pro": 2, "agency": 5}
TIERS: tuple[str, ...] = ("free", "pro", "agency")
TIER_ORDER: dict[str, int] = {"free": 0, "pro": 1, "agency": 2}
REQUEST_TIMEOUT_SECONDS = 15

TierName = Literal["free", "pro", "agency"]
PaidTierName = Literal["pro", "agency"]
F = TypeVar("F", bound=Callable[..., Any])

_VALID_KEY_STATUSES = frozenset({"granted", "active"})
_AGENCY_WORD_RE = re.compile(r"(?:^|[^a-zA-Z0-9])agency(?:$|[^a-zA-Z0-9])", re.IGNORECASE)
_GUMROAD_AGENCY_RE = re.compile(
    r"(?:^|[^a-zA-Z0-9])(agency|done[- ]for[- ]you)(?:$|[^a-zA-Z0-9])",
    re.IGNORECASE,
)
_PRO_WORD_RE = re.compile(r"(?:^|[^a-zA-Z0-9])pro(?:$|[^a-zA-Z0-9])", re.IGNORECASE)

_CACHE_IO_LOCK = threading.RLock()
_CACHE_IO_RETRY_ATTEMPTS = 10
_CACHE_IO_RETRY_BASE_DELAY = 0.005


class LicenseError(RuntimeError):
    """Domain error raised for license activation, validation, or tier failures."""

    def __init__(
        self,
        message: str,
        *,
        code: str = "",
        status_code: int | None = None,
    ) -> None:
        super().__init__(message)
        self.code = code
        self.status_code = status_code


def get_license_path() -> Path:
    """Resolve ~/.omnipost/license.json dynamically at call time."""
    return Path.home() / ".omnipost" / "license.json"


license_cache_path = get_license_path


def get_machine_fingerprint() -> str:
    """Return a deterministic SHA-256 hex fingerprint for the current machine."""
    raw = f"{socket.gethostname()}:{uuid.getnode()}".encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def resolve_organization_id(organization_id: str | None = None) -> str:
    """Resolve Polar organization ID without making network calls.

    Priority:
    1. Explicit ``organization_id`` argument (if provided; blank raises LicenseError)
    2. ``OMNIPOST_POLAR_ORGANIZATION_ID`` environment variable
    3. ``POLAR_ORGANIZATION_ID`` environment variable
    4. ``DEFAULT_POLAR_ORGANIZATION_ID`` module constant
    """
    if organization_id is not None:
        if not isinstance(organization_id, str) or not organization_id.strip():
            raise LicenseError(
                "Polar organization_id must be a non-empty string.",
                code="missing_organization_id",
            )
        return organization_id.strip()

    for candidate in (
        os.environ.get("OMNIPOST_POLAR_ORGANIZATION_ID", ""),
        os.environ.get("POLAR_ORGANIZATION_ID", ""),
        DEFAULT_POLAR_ORGANIZATION_ID if isinstance(DEFAULT_POLAR_ORGANIZATION_ID, str) else "",
    ):
        cleaned = candidate.strip()
        if cleaned:
            return cleaned

    raise LicenseError(
        "Missing Polar organization ID. Set OMNIPOST_POLAR_ORGANIZATION_ID "
        "or pass organization_id explicitly.",
        code="missing_organization_id",
    )


def _now_utc() -> datetime:
    """Return current UTC-aware datetime (resilient to monkeypatched datetime.now)."""
    now = datetime.now(timezone.utc)
    if now.tzinfo is None:
        return now.replace(tzinfo=timezone.utc)
    return now.astimezone(timezone.utc)


def _parse_iso_datetime(value: Any) -> datetime | None:
    """Parse an ISO-8601 timestamp into a UTC-aware datetime, or None if invalid."""
    if not isinstance(value, str):
        return None
    text = value.strip()
    if not text:
        return None
    if text.endswith(("Z", "z")):
        text = text[:-1] + "+00:00"
    try:
        dt = _REAL_DATETIME.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    else:
        dt = dt.astimezone(timezone.utc)
    return dt


def _extract_http_error_detail(raw_body: bytes) -> str:
    """Extract a readable message from Polar JSON or plain-text error bodies."""
    if not raw_body:
        return ""
    text = raw_body.decode("utf-8", errors="replace").strip()
    if not text:
        return ""
    try:
        parsed = json.loads(text)
    except json.JSONDecodeError:
        return text[:300]

    if isinstance(parsed, dict):
        detail = parsed.get("detail")
        error = parsed.get("error") or parsed.get("message")
        detail_str = ""
        if isinstance(detail, str):
            detail_str = detail.strip()
        elif isinstance(detail, list) and detail:
            parts: list[str] = []
            for item in detail:
                if isinstance(item, dict):
                    msg = str(item.get("msg") or "").strip()
                    loc = item.get("loc")
                    if isinstance(loc, list) and loc:
                        loc_str = ".".join(str(p) for p in loc)
                        parts.append(f"{loc_str}: {msg}" if msg else loc_str)
                    elif msg:
                        parts.append(msg)
                else:
                    parts.append(str(item))
            detail_str = "; ".join(p for p in parts if p)
        elif detail is not None:
            detail_str = str(detail)

        if isinstance(error, str) and error.strip():
            err_str = error.strip()
            if detail_str and detail_str != err_str:
                return f"{err_str}: {detail_str}"
            return err_str
        if detail_str:
            return detail_str

    return text[:300]


def _detect_tier_and_limit(payload: dict[str, Any]) -> tuple[PaidTierName, int]:
    """Infer paid tier ('pro' vs 'agency') and effective device limit from Polar response.

    Note: Never inspects device ``label`` (e.g. 'MacBook Pro') to infer tier.
    """
    license_key_obj = (
        payload.get("license_key") if isinstance(payload.get("license_key"), dict) else {}
    )
    meta_obj = payload.get("meta") if isinstance(payload.get("meta"), dict) else {}
    conditions_obj = (
        payload.get("conditions") if isinstance(payload.get("conditions"), dict) else {}
    )
    lk_meta = (
        license_key_obj.get("meta")
        if isinstance(license_key_obj.get("meta"), dict)
        else {}
    )
    lk_metadata = (
        license_key_obj.get("metadata")
        if isinstance(license_key_obj.get("metadata"), dict)
        else {}
    )
    benefit_obj = (
        license_key_obj.get("benefit")
        if isinstance(license_key_obj.get("benefit"), dict)
        else (payload.get("benefit") if isinstance(payload.get("benefit"), dict) else {})
    )
    benefit_props = (
        benefit_obj.get("properties")
        if isinstance(benefit_obj.get("properties"), dict)
        else {}
    )
    product_obj = (
        license_key_obj.get("product")
        if isinstance(license_key_obj.get("product"), dict)
        else (payload.get("product") if isinstance(payload.get("product"), dict) else {})
    )
    product_meta = (
        product_obj.get("metadata")
        if isinstance(product_obj.get("metadata"), dict)
        else {}
    )

    detected_tier: PaidTierName | None = None

    explicit_candidates = (
        payload.get("tier"),
        payload.get("plan"),
        meta_obj.get("tier"),
        meta_obj.get("plan"),
        conditions_obj.get("tier"),
        conditions_obj.get("plan"),
        license_key_obj.get("tier"),
        license_key_obj.get("plan"),
        lk_meta.get("tier"),
        lk_meta.get("plan"),
        lk_metadata.get("tier"),
        lk_metadata.get("plan"),
        benefit_obj.get("tier"),
        benefit_obj.get("plan"),
        benefit_props.get("tier"),
        benefit_props.get("plan"),
        product_obj.get("tier"),
        product_obj.get("plan"),
        product_meta.get("tier"),
        product_meta.get("plan"),
    )
    for val in explicit_candidates:
        if isinstance(val, str):
            norm = val.strip().lower()
            if norm == "agency":
                detected_tier = "agency"
                break
            if norm == "pro":
                detected_tier = "pro"
                break

    if detected_tier is None:
        text_candidates = (
            benefit_obj.get("name"),
            benefit_obj.get("description"),
            product_obj.get("name"),
            product_obj.get("description"),
            license_key_obj.get("benefit_name"),
            payload.get("benefit_name"),
            license_key_obj.get("product_name"),
            payload.get("product_name"),
        )
        for text in text_candidates:
            if isinstance(text, str):
                if _AGENCY_WORD_RE.search(text):
                    detected_tier = "agency"
                    break
                if _PRO_WORD_RE.search(text):
                    detected_tier = "pro"
                    break

    raw_limit: Any = None
    for candidate_limit in (
        license_key_obj.get("limit_activations"),
        payload.get("limit_activations"),
        payload.get("device_limit"),
    ):
        if candidate_limit is not None:
            raw_limit = candidate_limit
            break

    parsed_limit: int | None = None
    if raw_limit is not None:
        if isinstance(raw_limit, bool) or not isinstance(raw_limit, int):
            raise LicenseError(
                "Invalid activation limit returned by Polar licensing API.",
                code="invalid_response",
            )
        if raw_limit <= 0:
            raise LicenseError(
                "License key does not permit device activations (limit_activations <= 0).",
                code="device_limit_exceeded",
            )
        parsed_limit = raw_limit

    if detected_tier is None:
        if parsed_limit is not None and parsed_limit >= DEVICE_LIMITS["agency"]:
            detected_tier = "agency"
        else:
            detected_tier = "pro"

    effective_limit = (
        min(parsed_limit, DEVICE_LIMITS[detected_tier])
        if parsed_limit is not None
        else DEVICE_LIMITS[detected_tier]
    )

    activations_list = (
        payload.get("activations")
        if isinstance(payload.get("activations"), list)
        else (
            license_key_obj.get("activations")
            if isinstance(license_key_obj.get("activations"), list)
            else None
        )
    )
    if activations_list is not None and len(activations_list) > effective_limit:
        raise LicenseError(
            f"Device activation limit exceeded ({len(activations_list)}/{effective_limit} devices).",
            code="device_limit_exceeded",
        )

    activations_count = (
        payload.get("activations_count")
        if "activations_count" in payload
        else license_key_obj.get("activations_count")
    )
    if (
        activations_count is not None
        and not isinstance(activations_count, bool)
        and isinstance(activations_count, int)
        and activations_count > effective_limit
    ):
        raise LicenseError(
            f"Device activation limit exceeded ({activations_count}/{effective_limit} devices).",
            code="device_limit_exceeded",
        )

    limit_usage = (
        license_key_obj.get("limit_usage")
        if "limit_usage" in license_key_obj
        else payload.get("limit_usage")
    )
    usage = (
        license_key_obj.get("usage")
        if "usage" in license_key_obj
        else payload.get("usage")
    )
    if (
        limit_usage is None
        and usage is not None
        and not isinstance(usage, bool)
        and isinstance(usage, int)
        and usage > effective_limit
    ):
        raise LicenseError(
            f"Device activation limit exceeded ({usage}/{effective_limit} devices).",
            code="device_limit_exceeded",
        )

    return detected_tier, effective_limit


def _atomic_write_json(target: Path, data: dict[str, Any]) -> None:
    """Atomically write JSON cache file using a unique sibling temp file + os.replace."""
    content = json.dumps(data, indent=2, ensure_ascii=False) + "\n"
    json.loads(content)
    with _CACHE_IO_LOCK:
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path = target.parent / (
            f"{target.name}.tmp.{os.getpid()}.{threading.get_ident()}.{time.time_ns()}"
        )
        try:
            tmp_path.write_text(content, encoding="utf-8")
            for attempt in range(_CACHE_IO_RETRY_ATTEMPTS):
                try:
                    os.replace(tmp_path, target)
                    break
                except PermissionError:
                    try:
                        if target.is_dir():
                            raise
                    except OSError:
                        pass
                    if attempt + 1 >= _CACHE_IO_RETRY_ATTEMPTS:
                        raise
                    time.sleep(_CACHE_IO_RETRY_BASE_DELAY * (attempt + 1))
        finally:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _read_text_with_retry(path: Path) -> str:
    """Read UTF-8 cache text with bounded PermissionError retries on Windows."""
    for attempt in range(_CACHE_IO_RETRY_ATTEMPTS):
        try:
            return path.read_text(encoding="utf-8")
        except PermissionError:
            try:
                if path.is_dir():
                    raise
            except OSError:
                pass
            if attempt + 1 >= _CACHE_IO_RETRY_ATTEMPTS:
                raise
            time.sleep(_CACHE_IO_RETRY_BASE_DELAY * (attempt + 1))
    return path.read_text(encoding="utf-8")


def _has_polar_org_id() -> bool:
    """Return True if a Polar organization ID is configured via env or module default."""
    for candidate in (
        os.environ.get("OMNIPOST_POLAR_ORGANIZATION_ID", ""),
        os.environ.get("POLAR_ORGANIZATION_ID", ""),
        DEFAULT_POLAR_ORGANIZATION_ID if isinstance(DEFAULT_POLAR_ORGANIZATION_ID, str) else "",
    ):
        if candidate.strip():
            return True
    return False


def _resolve_gumroad_product() -> tuple[str, str]:
    """Return (field_name, field_value) for Gumroad /v2/licenses/verify."""
    product_id = os.environ.get("OMNIPOST_GUMROAD_PRODUCT_ID", "").strip()
    if product_id:
        return ("product_id", product_id)
    permalink = os.environ.get("OMNIPOST_GUMROAD_PERMALINK", "").strip()
    if not permalink and isinstance(DEFAULT_GUMROAD_PRODUCT_PERMALINK, str):
        permalink = DEFAULT_GUMROAD_PRODUCT_PERMALINK.strip()
    if permalink:
        return ("product_permalink", permalink)
    raise LicenseError(
        "Missing Gumroad product ID or permalink. Set OMNIPOST_GUMROAD_PRODUCT_ID "
        "or OMNIPOST_GUMROAD_PERMALINK.",
        code="missing_product_id",
    )


def _detect_gumroad_tier(payload: dict[str, Any], purchase: dict[str, Any]) -> PaidTierName:
    """Infer 'agency' vs 'pro' from Gumroad purchase variant or product name."""
    candidates = (
        purchase.get("variants"),
        purchase.get("variant_name"),
        purchase.get("product_name"),
        payload.get("variants"),
        payload.get("product_name"),
    )
    for candidate in candidates:
        if isinstance(candidate, str) and _GUMROAD_AGENCY_RE.search(candidate):
            return "agency"
    return "pro"


def _activate_gumroad_license(
    clean_key: str,
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Verify a Gumroad license key and cache activation locally."""
    field_name, field_value = _resolve_gumroad_product()
    machine_id = get_machine_fingerprint()

    form_data = urllib.parse.urlencode(
        {
            "license_key": clean_key,
            field_name: field_value,
            "increment_uses_count": "true",
        }
    ).encode("utf-8")
    req = urllib.request.Request(
        GUMROAD_VERIFY_URL,
        data=form_data,
        headers={
            "Content-Type": "application/x-www-form-urlencoded",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        err_bytes = b""
        try:
            err_bytes = exc.read()
        except (OSError, http.client.HTTPException):
            pass
        detail = _extract_http_error_detail(err_bytes)
        suffix = f" ({detail})" if detail else ""
        if exc.code == 404:
            raise LicenseError(
                f"Gumroad license key not found{suffix}.",
                code="invalid_key",
                status_code=404,
            ) from exc
        raise LicenseError(
            f"Gumroad verification failed with HTTP {exc.code}{suffix}.",
            code="api_error",
            status_code=exc.code,
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise LicenseError(
            f"Network error contacting Gumroad licensing API: {exc}",
            code="network_error",
        ) from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LicenseError(
            f"Invalid JSON response from Gumroad licensing API: {exc}",
            code="invalid_response",
        ) from exc

    if not isinstance(payload, dict):
        raise LicenseError(
            "Unexpected non-object JSON response from Gumroad licensing API.",
            code="invalid_response",
        )

    if payload.get("success") is not True:
        msg = str(payload.get("message") or "Gumroad license verification failed.").strip()
        raise LicenseError(msg, code="invalid_key")

    purchase = payload.get("purchase") if isinstance(payload.get("purchase"), dict) else {}
    for flag, label in (
        ("refunded", "refunded"),
        ("chargebacked", "chargebacked"),
        ("disputed", "disputed"),
    ):
        if bool(purchase.get(flag)):
            raise LicenseError(
                f"License key cannot be activated (purchase {label}).",
                code="revoked",
            )

    tier = _detect_gumroad_tier(payload, purchase)
    device_limit = DEVICE_LIMITS[tier]

    uses = payload.get("uses")
    if uses is not None:
        if isinstance(uses, bool) or not isinstance(uses, int) or uses < 0:
            raise LicenseError(
                "Invalid uses count returned by Gumroad licensing API.",
                code="invalid_response",
            )
        if uses > device_limit:
            raise LicenseError(
                f"Device activation limit exceeded ({uses}/{device_limit} devices).",
                code="device_limit_exceeded",
            )

    now_utc = _now_utc()
    grace_expires = now_utc + timedelta(days=OFFLINE_GRACE_DAYS)
    activation_id = str(
        purchase.get("id") or purchase.get("sale_id") or payload.get("id") or ""
    )

    record: dict[str, Any] = {
        "key": clean_key,
        "tier": tier,
        "provider": "gumroad",
        "activation_id": activation_id,
        "machine_id": machine_id,
        "validated_at": now_utc.isoformat(),
        "expires_grace_at": grace_expires.isoformat(),
        "organization_id": None,
        "device_limit": device_limit,
        "status": "granted",
        "expires_at": None,
    }

    try:
        _atomic_write_json(get_license_path(), record)
    except OSError as exc:
        raise LicenseError(
            f"Failed to write license cache file: {exc}",
            code="cache_write_error",
        ) from exc

    return record


def activate_license(
    key: str,
    organization_id: str | None = None,
    *,
    timeout: float = REQUEST_TIMEOUT_SECONDS,
) -> dict[str, Any]:
    """Activate a license key against Polar.sh (if org ID configured) or Gumroad.

    Returns the persisted cache dictionary on success; raises LicenseError on
    validation, HTTP, network, status, expiry, or device-limit failures without
    writing or overwriting the cache file.
    """
    if not isinstance(key, str) or not key.strip():
        raise LicenseError("License key must not be empty.", code="invalid_key")
    clean_key = key.strip()

    if organization_id is None and not _has_polar_org_id():
        return _activate_gumroad_license(clean_key, timeout=timeout)

    org_id = resolve_organization_id(organization_id)
    hostname = socket.gethostname() or "unknown"
    machine_id = get_machine_fingerprint()

    request_body = {
        "key": clean_key,
        "organization_id": org_id,
        "label": f"omnipost:{hostname}",
        "meta": {
            "machine_id": machine_id,
            "hostname": hostname,
            "platform": sys.platform,
            "client": "omnipost",
        },
    }
    encoded_body = json.dumps(request_body).encode("utf-8")
    req = urllib.request.Request(
        POLAR_ACTIVATE_URL,
        data=encoded_body,
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
        },
        method="POST",
    )

    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw_bytes = resp.read()
    except urllib.error.HTTPError as exc:
        err_bytes = b""
        try:
            err_bytes = exc.read()
        except (OSError, http.client.HTTPException):
            pass
        detail = _extract_http_error_detail(err_bytes)
        suffix = f" ({detail})" if detail else ""
        if exc.code == 403:
            raise LicenseError(
                f"Device activation limit exceeded or activation not permitted{suffix}.",
                code="device_limit_exceeded",
                status_code=403,
            ) from exc
        if exc.code == 404:
            raise LicenseError(
                f"License key or organization ID not found{suffix}.",
                code="invalid_key",
                status_code=404,
            ) from exc
        raise LicenseError(
            f"Polar activation failed with HTTP {exc.code}{suffix}.",
            code="api_error",
            status_code=exc.code,
        ) from exc
    except (urllib.error.URLError, http.client.HTTPException, TimeoutError, OSError) as exc:
        raise LicenseError(
            f"Network error contacting Polar licensing API: {exc}",
            code="network_error",
        ) from exc

    try:
        payload = json.loads(raw_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise LicenseError(
            f"Invalid JSON response from Polar licensing API: {exc}",
            code="invalid_response",
        ) from exc

    if not isinstance(payload, dict):
        raise LicenseError(
            "Unexpected non-object JSON response from Polar licensing API.",
            code="invalid_response",
        )

    license_key_obj = (
        payload.get("license_key") if isinstance(payload.get("license_key"), dict) else {}
    )
    raw_status = (
        license_key_obj.get("status")
        if "status" in license_key_obj
        else payload.get("status")
    )
    cached_status = "granted"
    if raw_status is not None:
        status_norm = str(raw_status).strip().lower()
        if status_norm not in _VALID_KEY_STATUSES:
            code = status_norm if status_norm in ("revoked", "disabled") else "invalid_status"
            raise LicenseError(
                f"License key cannot be activated (status: {status_norm or 'unknown'}).",
                code=code,
            )
        cached_status = status_norm

    now_utc = _now_utc()
    raw_expires_at = (
        license_key_obj.get("expires_at")
        if "expires_at" in license_key_obj
        else payload.get("expires_at")
    )
    expires_at_iso: str | None = None
    if raw_expires_at is not None and raw_expires_at != "":
        expires_dt = _parse_iso_datetime(raw_expires_at)
        if expires_dt is None:
            raise LicenseError(
                "Invalid expires_at timestamp in Polar response.",
                code="invalid_response",
            )
        if expires_dt <= now_utc:
            raise LicenseError("License key has expired.", code="expired")
        expires_at_iso = expires_dt.isoformat()

    tier, device_limit = _detect_tier_and_limit(payload)
    grace_expires = now_utc + timedelta(days=OFFLINE_GRACE_DAYS)
    activation_id = str(payload.get("id") or payload.get("activation_id") or "")

    record: dict[str, Any] = {
        "key": clean_key,
        "tier": tier,
        "activation_id": activation_id,
        "machine_id": machine_id,
        "validated_at": now_utc.isoformat(),
        "expires_grace_at": grace_expires.isoformat(),
        "organization_id": org_id,
        "device_limit": device_limit,
        "status": cached_status,
        "expires_at": expires_at_iso,
    }

    try:
        _atomic_write_json(get_license_path(), record)
    except OSError as exc:
        raise LicenseError(
            f"Failed to write license cache file: {exc}",
            code="cache_write_error",
        ) from exc

    return record


def _mask_key(raw_key: Any) -> str | None:
    """Mask license key prefix so full keys are never exposed in diagnostics."""
    if not isinstance(raw_key, str):
        return None
    key = raw_key.strip()
    if not key:
        return None
    if len(key) <= 4:
        return "*" * len(key)
    if len(key) <= 6:
        return ("*" * (len(key) - 2)) + key[-2:]
    if "-" in key:
        return f"****-{key[-4:]}"
    return f"****{key[-4:]}"


def _evaluate_license() -> dict[str, Any]:
    """Evaluate cached license status without raising."""
    license_path = get_license_path()
    machine_id = get_machine_fingerprint()

    result: dict[str, Any] = {
        "tier": "free",
        "valid": False,
        "cached": False,
        "status": "unactivated",
        "reason": "not_activated",
        "machine_id": machine_id,
        "cached_machine_id": None,
        "activation_id": None,
        "organization_id": None,
        "device_limit": None,
        "validated_at": None,
        "expires_grace_at": None,
        "grace_remaining_days": 0.0,
        "expires_at": None,
        "key_preview": None,
        "license_path": str(license_path),
    }

    with _CACHE_IO_LOCK:
        try:
            exists = license_path.exists()
        except OSError:
            return result

        if not exists:
            return result

        result["cached"] = True

        try:
            raw_text = _read_text_with_retry(license_path)
            data = json.loads(raw_text)
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            result["status"] = "corrupt"
            result["reason"] = "corrupt_cache"
            return result

    if not isinstance(data, dict):
        result["status"] = "corrupt"
        result["reason"] = "invalid_schema"
        return result

    result["cached_machine_id"] = (
        data.get("machine_id") if isinstance(data.get("machine_id"), str) else None
    )
    result["activation_id"] = (
        data.get("activation_id") if isinstance(data.get("activation_id"), str) else None
    )
    result["organization_id"] = (
        data.get("organization_id")
        if isinstance(data.get("organization_id"), str)
        else None
    )
    raw_limit = data.get("device_limit")
    if isinstance(raw_limit, int) and not isinstance(raw_limit, bool):
        result["device_limit"] = raw_limit
    result["validated_at"] = (
        data.get("validated_at") if isinstance(data.get("validated_at"), str) else None
    )
    result["expires_grace_at"] = (
        data.get("expires_grace_at")
        if isinstance(data.get("expires_grace_at"), str)
        else None
    )
    result["expires_at"] = (
        data.get("expires_at") if isinstance(data.get("expires_at"), str) else None
    )
    result["key_preview"] = _mask_key(data.get("key"))

    cached_tier = data.get("tier")
    if cached_tier not in ("pro", "agency"):
        result["status"] = "invalid"
        result["reason"] = "invalid_tier"
        return result

    cached_status = data.get("status")
    if cached_status is not None:
        status_norm = str(cached_status).strip().lower()
        if status_norm not in _VALID_KEY_STATUSES:
            result["status"] = "revoked"
            result["reason"] = f"status_{status_norm or 'invalid'}"
            return result

    if result["cached_machine_id"] != machine_id:
        result["status"] = "machine_mismatch"
        result["reason"] = "machine_mismatch"
        return result

    now_utc = _now_utc()

    raw_expires_at = data.get("expires_at")
    if raw_expires_at is not None and raw_expires_at != "":
        expires_dt = _parse_iso_datetime(raw_expires_at)
        if expires_dt is None:
            result["status"] = "corrupt"
            result["reason"] = "invalid_expires_at"
            return result
        if now_utc >= expires_dt:
            result["status"] = "expired"
            result["reason"] = "license_expired"
            return result

    val_dt: datetime | None = None
    if data.get("validated_at") is not None:
        val_dt = _parse_iso_datetime(data.get("validated_at"))
        if val_dt is None:
            result["status"] = "corrupt"
            result["reason"] = "invalid_validated_at"
            return result

    grace_dt: datetime | None = None
    if data.get("expires_grace_at") is not None:
        grace_dt = _parse_iso_datetime(data.get("expires_grace_at"))
        if grace_dt is None:
            result["status"] = "corrupt"
            result["reason"] = "invalid_expires_grace_at"
            return result

    if grace_dt is None and val_dt is None:
        result["status"] = "corrupt"
        result["reason"] = "missing_timestamps"
        return result

    deadlines: list[datetime] = []
    if grace_dt is not None:
        deadlines.append(grace_dt)
    if val_dt is not None:
        deadlines.append(val_dt + timedelta(days=OFFLINE_GRACE_DAYS))
    effective_grace_dt = min(deadlines)

    remaining_seconds = (effective_grace_dt - now_utc).total_seconds()
    if remaining_seconds < 0:
        result["status"] = "expired_grace"
        result["reason"] = "grace_expired"
        result["grace_remaining_days"] = 0.0
        return result

    result["tier"] = cached_tier
    result["valid"] = True
    result["status"] = "active"
    result["reason"] = "active"
    result["grace_remaining_days"] = round(remaining_seconds / 86400.0, 4)
    return result


def get_license_tier() -> TierName:
    """Return active license tier ('free', 'pro', or 'agency'); never raises."""
    tier = _evaluate_license().get("tier", "free")
    if tier in TIERS:
        return tier  # type: ignore[return-value]
    return "free"


def get_license_status() -> dict[str, Any]:
    """Return a non-throwing diagnostic snapshot suitable for `omnipost doctor`."""
    return _evaluate_license()


def _normalize_tier(min_tier: str) -> TierName:
    if not isinstance(min_tier, str):
        raise ValueError(f"Unknown license tier: {min_tier!r}. Expected one of {TIERS}.")
    normalized = min_tier.strip().lower()
    if normalized not in TIER_ORDER:
        raise ValueError(f"Unknown license tier: {min_tier!r}. Expected one of {TIERS}.")
    return normalized  # type: ignore[return-value]


def has_tier(min_tier: str) -> bool:
    """Return True if the active tier meets or exceeds ``min_tier``."""
    required = _normalize_tier(min_tier)
    current = get_license_tier()
    return TIER_ORDER[current] >= TIER_ORDER[required]


def _is_license_bypassed() -> bool:
    return os.environ.get("OMNIPOST_LICENSE_BYPASS", "").strip().lower() in ("1", "true", "yes")


def enforce_tier(min_tier: str) -> TierName:
    """Verify active tier meets ``min_tier`` or raise LicenseError."""
    required = _normalize_tier(min_tier)
    current = get_license_tier()
    if _is_license_bypassed():
        return current if TIER_ORDER[current] >= TIER_ORDER[required] else required
    if TIER_ORDER[current] < TIER_ORDER[required]:
        raise LicenseError(
            f"This feature requires OmniPost {required.title()} tier or higher "
            f"(current tier: {current}). Activate a license with: omnipost activate <KEY>",
            code="insufficient_tier",
        )
    return current


class _TierGuard:
    """Dual-mode tier guard supporting decorator, direct call, and context manager."""

    def __init__(self, min_tier: TierName) -> None:
        self.min_tier = min_tier

    def __call__(self, fn: Callable[..., Any] | None = None) -> Any:
        if fn is None:
            return enforce_tier(self.min_tier)
        if not callable(fn):
            raise TypeError(f"Expected callable or None, got {type(fn).__name__}")

        @functools.wraps(fn)
        def wrapper(*args: Any, **kwargs: Any) -> Any:
            enforce_tier(self.min_tier)
            return fn(*args, **kwargs)

        return wrapper

    def __enter__(self) -> TierName:
        return enforce_tier(self.min_tier)

    def __exit__(self, exc_type: Any, exc_val: Any, exc_tb: Any) -> bool:
        return False


def require_tier(min_tier: str, fn: Callable[..., Any] | None = None) -> Any:
    """Enforce ``min_tier`` at invocation/entry time (never at import/decoration time).

    Supports:
    - ``@require_tier("pro")``
    - ``require_tier("pro", fn)``
    - ``require_tier("pro")()``
    - ``with require_tier("pro"):``
    """
    required = _normalize_tier(min_tier)
    guard = _TierGuard(required)
    if fn is not None:
        return guard(fn)
    return guard
