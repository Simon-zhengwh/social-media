"""Module C: Poster Templates synchronization (Azure cloud copy first + magic-byte safety)."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.services.asset_sync import am_gateway as gw
from app.services.asset_sync import azure_uploader as az
from app.services.asset_sync import ledger
from app.services.asset_sync.errors import (
    AUTH_CODES,
    MediaMigrationError,
    MigrationSpec,
    validate_base_url,
    validate_cookie,
    validate_merchant_id,
)

MAX_TEMPLATE_BYTES = 20_971_520  # 20 MiB (PosterFileService)
MAX_TEMPLATE_NAME_LEN = 100
MAX_TEMPLATE_FILENAME_LEN = 180

_MAGIC_MAP = (
    (b"\x89PNG\r\n\x1a\n", ".png", "image/png"),
    (b"\xff\xd8\xff", ".jpg", "image/jpeg"),
)


def detect_template_image_magic(header: bytes) -> tuple[str, str] | None:
    """Return ``(extension, content_type)`` from exact PNG/JPEG/WebP magic bytes."""
    if not header or len(header) < 12:
        return None
    for prefix, ext, mime in _MAGIC_MAP:
        if header.startswith(prefix):
            return ext, mime
    if header[:4] == b"RIFF" and header[8:12] == b"WEBP":
        return ".webp", "image/webp"
    return None


def build_safe_template_filename(raw_name: str, source_id: str, ext: str) -> str:
    """Guarantee file_name matches ``[\\p{L}\\p{N}][\\p{L}\\p{N} ._-]{0,179}`` with no ``..``."""
    clean_ext = ext if ext.startswith(".") else f".{ext}"
    clean_ext = "." + clean_ext.lstrip(".")
    stem = Path(str(raw_name or "")).stem.strip()
    allowed_chars: list[str] = []
    for ch in stem:
        if ch.isalnum() or ch in {" ", ".", "_", "-"}:
            allowed_chars.append(ch)
        else:
            allowed_chars.append("_")
    cleaned = re.sub(r"\s+", " ", "".join(allowed_chars))
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip(" ._")
    while cleaned and not cleaned[0].isalnum():
        cleaned = cleaned[1:].strip(" ._")
    if not cleaned:
        short_id = re.sub(r"[^a-zA-Z0-9]", "", str(source_id or ""))[:8] or "item"
        cleaned = f"template_{short_id}"
    max_stem_len = max(1, MAX_TEMPLATE_FILENAME_LEN - len(clean_ext))
    cleaned = cleaned[:max_stem_len].rstrip(" .")
    cleaned = re.sub(r"\.{2,}", ".", cleaned).strip(" .")
    if not cleaned or not cleaned[0].isalnum():
        short_id = re.sub(r"[^a-zA-Z0-9]", "", str(source_id or ""))[:8] or "item"
        cleaned = f"template_{short_id}"[:max_stem_len]
    result = f"{cleaned}{clean_ext}"
    return re.sub(r"\.{2,}", ".", result)


def _template_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Oldest first so Prod preserves UAT template order."""
    if items and all(str(item.get("created_time") or "").strip() for item in items):
        return sorted(items, key=lambda item: str(item.get("created_time") or ""))
    return list(reversed(items))


def _name_size_key(name: str, width: Any, height: Any) -> tuple[str, int, int]:
    return (str(name or "").strip().casefold(), int(width or 0), int(height or 0))


def _download_template_bytes(client: httpx.Client, image_url: str) -> bytes:
    target = str(image_url or "").strip()
    if not target:
        raise MediaMigrationError("source_url_missing", "UAT 模板缺少原图 image_url")
    parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise MediaMigrationError("source_url_invalid", "UAT 模板原图地址无效")
    try:
        res = client.get(target)
    except gw.CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            "download_failed", f"模板原图下载失败（{exc.__class__.__name__}）", 502
        ) from exc
    if res.status_code >= 400:
        raise MediaMigrationError("download_failed", f"模板原图下载失败（HTTP {res.status_code}）", 502)
    data = res.content or b""
    if not data:
        raise MediaMigrationError("download_failed", "下载到的模板原图为空")
    if len(data) > MAX_TEMPLATE_BYTES:
        raise MediaMigrationError(
            "template_too_large",
            f"模板原图 {len(data) / 1_048_576:.2f} MB 超过 20 MiB 上限",
        )
    return data


def get_template_tagging_status(
    *,
    prod_base_url: str,
    prod_merchant_id: str,
    prod_cookie: str,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Read-only check of how many Prod poster templates already have 10D AI profile tags."""
    clean_url = validate_base_url(prod_base_url, "Prod 地址")
    clean_mid = validate_merchant_id(prod_merchant_id, "Prod Merchant ID")
    clean_cookie = validate_cookie(prod_cookie, "Prod")
    with gw.create_am_client(clean_url, clean_cookie, transport) as prod_client:
        templates = gw.search_poster_templates(
            prod_client, clean_mid, label="Prod", prefix="prod"
        )
    total = len(templates)
    tagged = sum(1 for t in templates if isinstance(t.get("profile"), dict) and bool(t.get("profile")))
    return {
        "total": total,
        "tagged": tagged,
        "untagged": max(0, total - tagged),
    }


def plan_templates(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    uat_client: httpx.Client,
    prod_client: httpx.Client,
) -> dict[str, Any]:
    module_cfg = spec.modules["templates"]
    uat_templates = gw.search_poster_templates(
        uat_client, spec.uat_merchant_id, label="UAT", prefix="uat"
    )
    prod_templates = gw.search_poster_templates(
        prod_client, spec.prod_merchant_id, label="Prod", prefix="prod"
    )
    tpl_ledger = ledger.load_asset_ledger(db, spec.scope, "poster_template")

    prod_ids = {str(t.get("id") or "").strip() for t in prod_templates}
    prod_name_sizes = {
        _name_size_key(t.get("name"), t.get("width"), t.get("height"))
        for t in prod_templates
    }
    prod_tagged = sum(
        1 for t in prod_templates if isinstance(t.get("profile"), dict) and bool(t.get("profile"))
    )
    selected_filter = (spec.selected_items or {}).get("templates")

    counters: dict[str, int] = {
        "uat_total": len(uat_templates),
        "prod_total": len(prod_templates),
        "prod_tagged": prod_tagged,
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "skipped_same_name": 0,
        "uploaded": 0,
        "cloud_copy_count": 0,
        "local_stream_count": 0,
        "failed": 0,
        "done": 0,
    }
    same_name_size_warnings = 0
    items: list[dict[str, Any]] = []

    for raw in _template_order(uat_templates):
        source_id = str(raw["id"]).strip()
        if selected_filter is not None and source_id not in selected_filter:
            continue
        name = str(raw.get("name") or "").strip()
        width = int(raw.get("width") or 0)
        height = int(raw.get("height") or 0)
        # MUST use image_url (original), NEVER thumbnail_url.
        image_url = str(raw.get("image_url") or "").strip()

        entry = tpl_ledger.get(source_id) or {}
        prod_id = str(entry.get("prod_id") or "").strip()
        recorded = str(entry.get("status") or "") == "uploaded"

        status = "planned"
        reason = ""
        if not spec.force and recorded and prod_id and prod_id in prod_ids:
            status = "skipped_ledger"
            reason = "已同步过，Prod 中仍存在"
        elif not spec.force and recorded and prod_id:
            if spec.reupload_deleted:
                status = "planned"
                reason = "Prod 已删除，按设置重新补传"
                prod_id = ""
            else:
                status = "skipped_target_deleted"
                reason = "台账已同步但 Prod 已删除（未开启补传）"
        elif not spec.force and _name_size_key(name, width, height) in prod_name_sizes:
            same_name_size_warnings += 1
            if module_cfg.get("skip_same_name_size", False):
                status = "skipped_same_name"
                reason = f"Prod 已有同名同尺寸模板（{width}×{height}）"
            else:
                status = "planned"
                reason = f"提示：Prod 已有同名同尺寸模板（{width}×{height}）"

        if status in counters:
            counters[status] += 1

        items.append(
            {
                "module": "templates",
                "source_id": source_id,
                "source_key": str(raw.get("file_id") or "").strip(),
                "name": name,
                "width": width,
                "height": height,
                "thumbnail_url": str(raw.get("thumbnail_url") or ""),
                "status": status,
                "prod_media_id": prod_id or None,
                "reason": reason,
                "error": None,
                "_image_url": image_url,
            }
        )

    warnings: list[str] = [
        f"Prod AI 10 维打标进度：{prod_tagged}/{len(prod_templates)}（新模板创建后后台每分钟自动补齐）"
    ]
    if same_name_size_warnings > 0:
        warnings.append(f"有 {same_name_size_warnings} 张模板在 Prod 存在同名同尺寸记录")

    return {
        "module": "templates",
        "counters": counters,
        "warnings": warnings,
        "items": [ledger.strip_internal(item) for item in items],
        "_items": items,
    }


def run_templates(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    job_id: str,
    plan_result: dict[str, Any],
    prod_client: httpx.Client,
    clean_client: httpx.Client,
    emit_log: Callable[..., None],
    on_progress: Callable[[str, int, str], None],
    cancel_check: Callable[[], bool],
) -> dict[str, Any]:
    module_cfg = spec.modules["templates"]
    items: list[dict[str, Any]] = plan_result["_items"]
    counters = plan_result["counters"]
    limit = int(module_cfg.get("limit") or 0)
    prefer_cloud_copy = bool(module_cfg.get("prefer_cloud_copy", spec.prefer_cloud_copy))

    seq_by_id: dict[str, int] = {}
    for seq, item in enumerate(items, start=1):
        seq_by_id[item["source_id"]] = seq
        ledger.upsert_job_item(db, job_id, "templates", seq, item)
        if item["status"] == "skipped_target_deleted":
            emit_log(
                level="info",
                module="templates",
                action="skip_deleted",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
            )

    planned = [item for item in items if item["status"] == "planned"]
    if limit > 0:
        planned = planned[:limit]
    counters["planned"] = len(planned)
    total = len(planned)
    fatal: MediaMigrationError | None = None

    for idx, item in enumerate(planned, start=1):
        if cancel_check():
            break
        started = time.perf_counter()
        source_id = item["source_id"]
        name = (str(item.get("name") or "").strip() or f"Template {source_id[:8]}")[:MAX_TEMPLATE_NAME_LEN]
        image_url = str(item.get("_image_url") or "").strip()
        pct = int(round(((idx - 1) / max(1, total)) * 100))
        on_progress(name, pct, f"同步模板 {idx}/{total}")

        try:
            if not image_url:
                raise MediaMigrationError("source_url_missing", "UAT 模板缺少原图 image_url")

            mode = "local_stream"
            file_ref = ""
            size_bytes = 0
            sha256 = ""

            if prefer_cloud_copy:
                probe = az.probe_image_header(clean_client, image_url)
                magic = detect_template_image_magic(probe.header_bytes) if probe else None
                if probe and magic and probe.content_length <= MAX_TEMPLATE_BYTES:
                    ext, content_type = magic
                    file_name = build_safe_template_filename(name, source_id, ext)
                    ticket = gw.initiate_poster_template_upload(
                        prod_client,
                        spec.prod_merchant_id,
                        file_name=file_name,
                        content_type=content_type,
                        size_bytes=probe.content_length,
                    )
                    ok, fallback_reason = az.try_cloud_copy_small_blob(
                        clean_client,
                        source_url=image_url,
                        upload_url=ticket["upload_url"],
                        content_type=content_type,
                    )
                    if ok:
                        mode = "cloud_copy"
                        file_ref = ticket["file_ref"]
                        size_bytes = probe.content_length
                    else:
                        emit_log(
                            level="warn",
                            module="templates",
                            action="transfer_fallback",
                            source_id=source_id,
                            name=name,
                            status="progress",
                            detail=f"模板云端直拉回退本机上传：{fallback_reason}",
                        )
                elif probe and probe.content_length > MAX_TEMPLATE_BYTES:
                    raise MediaMigrationError(
                        "template_too_large",
                        f"模板原图 {probe.content_length / 1_048_576:.2f} MB 超过 20 MiB 上限",
                    )

            if not file_ref:
                raw_bytes = _download_template_bytes(clean_client, image_url)
                magic = detect_template_image_magic(raw_bytes[:16])
                if not magic:
                    raise MediaMigrationError(
                        "unsupported_template_format",
                        "模板原图不是合法的 PNG / JPEG / WebP 文件",
                    )
                ext, content_type = magic
                file_name = build_safe_template_filename(name, source_id, ext)
                ticket = gw.initiate_poster_template_upload(
                    prod_client,
                    spec.prod_merchant_id,
                    file_name=file_name,
                    content_type=content_type,
                    size_bytes=len(raw_bytes),
                )
                az.upload_bytes_to_azure(
                    clean_client,
                    upload_url=ticket["upload_url"],
                    data=raw_bytes,
                    content_type=content_type,
                )
                file_ref = ticket["file_ref"]
                size_bytes = len(raw_bytes)
                sha256 = hashlib.sha256(raw_bytes).hexdigest()
                mode = "local_stream"

            completed = gw.complete_poster_template_upload(
                prod_client, spec.prod_merchant_id, file_ref
            )
            created = gw.create_poster_template(
                prod_client,
                spec.prod_merchant_id,
                name=name,
                file_id=completed["file_id"],
                width=max(1, int(completed["width"] or item.get("width") or 1)),
                height=max(1, int(completed["height"] or item.get("height") or 1)),
            )
            prod_id = str(created.get("id") or "").strip()

            item["status"] = "uploaded"
            item["prod_media_id"] = prod_id
            item["transfer_mode"] = mode
            item["bytes"] = size_bytes
            item["error"] = None
            item["reason"] = f"mode={mode} ({completed['width']}×{completed['height']})"
            counters["uploaded"] += 1
            if mode == "cloud_copy":
                counters["cloud_copy_count"] += 1
            else:
                counters["local_stream_count"] += 1
            counters["done"] += 1

            ledger.record_asset_item(
                db,
                spec.scope,
                asset_type="poster_template",
                source_id=source_id,
                fields={
                    "name": name,
                    "source_key": item.get("source_key") or "",
                    "source_sha256": sha256,
                    "status": "uploaded",
                    "stage": "completed",
                    "prod_id": prod_id,
                    "prod_key": completed["file_id"],
                    "prod_name": name,
                    "bytes": size_bytes,
                    "transfer_mode": mode,
                    "error": None,
                    "last_job_id": job_id,
                },
            )
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            log_mode = "cloud_copy" if mode == "cloud_copy" else "local_fallback"
            emit_log(
                level="info",
                module="templates",
                action="upload_template",
                source_id=source_id,
                name=name,
                status="ok",
                duration_ms=elapsed_ms,
                detail=f"mode={log_mode}, {size_bytes / 1_048_576:.2f} MB ({completed['width']}×{completed['height']})",
                prod_id=prod_id,
                mode=log_mode,
                size_bytes=size_bytes or None,
            )
        except MediaMigrationError as exc:
            item["status"] = "failed"
            item["error"] = exc.message
            counters["failed"] += 1
            counters["done"] += 1
            ledger.record_asset_item(
                db,
                spec.scope,
                asset_type="poster_template",
                source_id=source_id,
                fields={
                    "name": name,
                    "status": "failed",
                    "error": exc.message,
                    "last_job_id": job_id,
                },
            )
            emit_log(
                level="error",
                module="templates",
                action="upload_template",
                source_id=source_id,
                name=name,
                status="failed",
                detail=exc.message,
            )
            if exc.code in AUTH_CODES:
                fatal = exc
        except Exception as exc:  # noqa: BLE001
            msg = f"{exc.__class__.__name__}: {exc}"[:300]
            item["status"] = "failed"
            item["error"] = msg
            counters["failed"] += 1
            counters["done"] += 1
            ledger.record_asset_item(
                db,
                spec.scope,
                asset_type="poster_template",
                source_id=source_id,
                fields={
                    "name": name,
                    "status": "failed",
                    "error": msg,
                    "last_job_id": job_id,
                },
            )
            emit_log(
                level="error",
                module="templates",
                action="upload_template",
                source_id=source_id,
                name=name,
                status="failed",
                detail=msg,
            )
        finally:
            ledger.upsert_job_item(db, job_id, "templates", seq_by_id[source_id], item)

        if fatal is not None:
            break

    if fatal is not None:
        raise fatal

    return {"counters": counters}
