"""Shared exceptions, constants, request spec and secret sanitization for UAT -> Prod asset sync."""

from __future__ import annotations

import re
from datetime import datetime, timezone
from typing import Any
from urllib.parse import urlsplit, urlunsplit

from app.services.material_filter_uat_sync import session_cookie

DEFAULT_UAT_BASE_URL = "https://am.connexup-uat.net"
DEFAULT_PROD_BASE_URL = "https://am.connexup.net"

ITEM_COLLECTION = "media_migration_items"
ASSET_ITEM_COLLECTION = "asset_sync_items"
JOB_COLLECTION = "media_migration_jobs"
JOB_ITEM_COLLECTION = "media_migration_job_items"
LOG_COLLECTION = "media_migration_logs"

MODULE_ORDER: tuple[str, ...] = ("images", "videos", "templates", "brand_style")
ACTIVE_STATUSES: tuple[str, ...] = ("queued", "running")

AUTH_CODES = frozenset(
    {
        "uat_cookie_invalid",
        "uat_access_rejected",
        "prod_cookie_invalid",
        "prod_access_rejected",
    }
)

INTERRUPTED_MESSAGE = "后端服务重启，同步已中断；再次点击「开始同步」只处理尚未完成的资产。"
MONGO_UNAVAILABLE_MESSAGE = (
    "本机 MongoDB 不可用（127.0.0.1:27018），请先启动 Docker Desktop 并执行 docker compose up -d"
)

_URL_RE = re.compile(r"https?://[^\s'\"<>]+", re.IGNORECASE)
_SENSITIVE_QUERY_RE = re.compile(
    r"(?:^|&)(?:sig|sv|se|st|sp|sr|skoid|sktid|skt|ske|sks|skv|token|auth)=",
    re.IGNORECASE,
)
_COOKIE_RE = re.compile(r"(AMSessionId\s*=\s*)([^;\s,'\"]+)", re.IGNORECASE)


def now() -> datetime:
    return datetime.now(timezone.utc)


def sanitize_url(url: str) -> str:
    """Strip query parameters from signed/SAS URLs so tokens never enter logs or DB."""
    raw = str(url or "").strip()
    if not raw:
        return ""
    try:
        parts = urlsplit(raw)
        if parts.query and _SENSITIVE_QUERY_RE.search(parts.query):
            return urlunsplit((parts.scheme, parts.netloc, parts.path, "", ""))
    except ValueError:
        pass
    return raw


def sanitize_text(value: Any, *, max_len: int = 500) -> str:
    """Remove any AMSessionId tokens or Azure SAS query strings from logs/errors/reports."""
    text = str(value or "")
    if not text:
        return ""
    text = _COOKIE_RE.sub(r"\1***", text)
    text = _URL_RE.sub(lambda match: sanitize_url(match.group(0)), text)
    if max_len > 0 and len(text) > max_len:
        return text[:max_len]
    return text


class MediaMigrationError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        clean = sanitize_text(message, max_len=600)
        super().__init__(clean)
        self.code = code
        self.message = clean
        self.status_code = status_code


def validate_base_url(value: Any, label: str) -> str:
    url = str(value or "").strip().rstrip("/")
    if not url:
        raise MediaMigrationError("base_url_required", f"请填写 {label}")
    parts = urlsplit(url)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise MediaMigrationError("invalid_base_url", f"{label} 必须是以 http(s):// 开头的完整地址")
    return url


def validate_merchant_id(value: Any, label: str) -> str:
    merchant_id = str(value or "").strip()
    if not merchant_id:
        raise MediaMigrationError("merchant_id_required", f"请填写 {label}")
    return merchant_id


def validate_cookie(value: Any, label: str) -> str:
    cookie = session_cookie(str(value or ""))
    if not cookie:
        raise MediaMigrationError("cookie_required", f"请粘贴 {label} AM Console Cookie")
    return cookie


def _non_negative_int(value: Any, label: str = "limit") -> int:
    if value is None or value == "":
        return 0
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        raise MediaMigrationError("invalid_limit", f"{label} 必须是整数") from None
    return max(0, parsed)


def _normalize_selected_items(raw: Any) -> dict[str, set[str]] | None:
    if not isinstance(raw, dict):
        return None
    normalized: dict[str, set[str]] = {}
    for module in MODULE_ORDER:
        entries = raw.get(module)
        if isinstance(entries, (list, tuple, set)):
            ids = {str(x).strip() for x in entries if str(x).strip()}
            if ids:
                normalized[module] = ids
    return normalized or None


class MigrationSpec:
    """Validated request inputs for V1 (images-only) and V2 (4-module) sync.

    ``uat_cookie`` and ``prod_cookie`` live in memory only and must never be persisted.
    """

    def __init__(self, payload: dict[str, Any]) -> None:
        self.uat_base_url = validate_base_url(payload.get("uat_base_url"), "UAT 地址")
        self.prod_base_url = validate_base_url(payload.get("prod_base_url"), "Prod 地址")
        self.uat_merchant_id = validate_merchant_id(
            payload.get("uat_merchant_id"), "UAT Merchant ID"
        )
        self.prod_merchant_id = validate_merchant_id(
            payload.get("prod_merchant_id"), "Prod Merchant ID"
        )
        self.uat_cookie = validate_cookie(payload.get("uat_cookie"), "UAT")
        self.prod_cookie = validate_cookie(payload.get("prod_cookie"), "Prod")
        self.uat_merchant_name = str(payload.get("uat_merchant_name") or "").strip()
        self.prod_merchant_name = str(payload.get("prod_merchant_name") or "").strip()

        self.force = bool(payload.get("force", False))
        self.reupload_deleted = bool(payload.get("reupload_deleted", False))
        self.prefer_cloud_copy = bool(payload.get("prefer_cloud_copy", True))
        self.skip_same_name = bool(payload.get("skip_same_name", False))
        self.limit = _non_negative_int(payload.get("limit", 0), "limit")
        self.selected_items = _normalize_selected_items(payload.get("selected_items"))

        raw_modules = payload.get("modules")
        self.is_v2 = isinstance(raw_modules, dict) and len(raw_modules) > 0
        self.modules = self._parse_modules(raw_modules if isinstance(raw_modules, dict) else None, payload)

        enabled_count = sum(1 for cfg in self.modules.values() if cfg["enabled"])
        if enabled_count == 0:
            raise MediaMigrationError("no_modules_enabled", "请至少勾选一个同步模块")

        raw_trigger = str(payload.get("trigger_mode") or "").strip().lower()
        if raw_trigger in {"single_module", "multi_module", "retry_failed"}:
            self.trigger_mode = raw_trigger
        else:
            self.trigger_mode = "single_module" if enabled_count == 1 else "multi_module"

    def _parse_modules(
        self,
        raw_modules: dict[str, Any] | None,
        payload: dict[str, Any],
    ) -> dict[str, dict[str, Any]]:
        if raw_modules is None:
            # Backward-compatible V1 payload: images only.
            return {
                "images": {
                    "enabled": True,
                    "limit": self.limit,
                    "preserve_original": True,
                    "allow_compress_oversize": bool(payload.get("allow_compress_oversize", False)),
                    "allow_transcode_unsupported": bool(
                        payload.get("allow_transcode_unsupported", True)
                    ),
                    "skip_same_name": self.skip_same_name,
                    "sync_metadata_changes": bool(payload.get("sync_metadata_changes", True)),
                    "max_body_bytes": _non_negative_int(
                        payload.get("max_body_bytes", 0), "max_body_bytes"
                    ),
                },
                "videos": {
                    "enabled": False,
                    "limit": 0,
                    "prefer_cloud_copy": self.prefer_cloud_copy,
                    "sync_clips": True,
                    "refresh_changed_clips": True,
                },
                "templates": {
                    "enabled": False,
                    "limit": 0,
                    "prefer_cloud_copy": self.prefer_cloud_copy,
                    "skip_same_name_size": False,
                },
                "brand_style": {
                    "enabled": False,
                    "sync_settings": True,
                    "sync_styles": True,
                    "overwrite_poster_settings": False,
                    "skip_same_style_name": False,
                },
            }

        img = raw_modules.get("images") if isinstance(raw_modules.get("images"), dict) else {}
        vid = raw_modules.get("videos") if isinstance(raw_modules.get("videos"), dict) else {}
        tpl = raw_modules.get("templates") if isinstance(raw_modules.get("templates"), dict) else {}
        brd = (
            raw_modules.get("brand_style")
            if isinstance(raw_modules.get("brand_style"), dict)
            else {}
        )

        # Keep top-level skip_same_name mirrored from images config for summary readability.
        img_skip_same_name = bool(img.get("skip_same_name", self.skip_same_name))
        self.skip_same_name = img_skip_same_name

        return {
            "images": {
                "enabled": bool(img.get("enabled", False)),
                "limit": _non_negative_int(img.get("limit", self.limit), "images.limit"),
                "preserve_original": bool(img.get("preserve_original", True)),
                "allow_compress_oversize": bool(img.get("allow_compress_oversize", False)),
                "allow_transcode_unsupported": bool(img.get("allow_transcode_unsupported", True)),
                "skip_same_name": img_skip_same_name,
                "sync_metadata_changes": bool(img.get("sync_metadata_changes", True)),
                "max_body_bytes": _non_negative_int(
                    img.get("max_body_bytes", 0), "images.max_body_bytes"
                ),
            },
            "videos": {
                "enabled": bool(vid.get("enabled", False)),
                "limit": _non_negative_int(vid.get("limit", 0), "videos.limit"),
                "prefer_cloud_copy": bool(vid.get("prefer_cloud_copy", self.prefer_cloud_copy)),
                "sync_clips": bool(vid.get("sync_clips", True)),
                "refresh_changed_clips": bool(vid.get("refresh_changed_clips", True)),
            },
            "templates": {
                "enabled": bool(tpl.get("enabled", False)),
                "limit": _non_negative_int(tpl.get("limit", 0), "templates.limit"),
                "prefer_cloud_copy": bool(tpl.get("prefer_cloud_copy", self.prefer_cloud_copy)),
                "skip_same_name_size": bool(tpl.get("skip_same_name_size", False)),
            },
            "brand_style": {
                "enabled": bool(brd.get("enabled", False)),
                "sync_settings": bool(brd.get("sync_settings", True)),
                "sync_styles": bool(brd.get("sync_styles", True)),
                "overwrite_poster_settings": bool(brd.get("overwrite_poster_settings", False)),
                "skip_same_style_name": bool(brd.get("skip_same_style_name", False)),
            },
        }

    @property
    def scope(self) -> dict[str, str]:
        """The UAT -> Prod merchant pair that owns every checkpoint row."""
        return {
            "uat_base_url": self.uat_base_url,
            "uat_merchant_id": self.uat_merchant_id,
            "prod_base_url": self.prod_base_url,
            "prod_merchant_id": self.prod_merchant_id,
        }

    def public_modules(self) -> dict[str, dict[str, Any]]:
        """Persistable snapshot of module options (never contains cookies or secrets)."""
        return {key: dict(val) for key, val in self.modules.items()}
