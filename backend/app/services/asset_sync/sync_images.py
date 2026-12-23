"""Module A: Media Library Image synchronization (original quality + safe metadata refresh)."""

from __future__ import annotations

import base64
from concurrent.futures import Future, ThreadPoolExecutor
import hashlib
from pathlib import Path
import time
from typing import Any, Callable
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.services.asset_sync import am_gateway as gw
from app.services.asset_sync import ledger
from app.services.asset_sync.errors import (
    AUTH_CODES,
    MediaMigrationError,
    MigrationSpec,
    now,
)
from app.services.material_filter_uat_sync import fit_upload_bytes

SUPPORTED_FORMATS = frozenset({"JPEG", "PNG", "SVG", "GIF"})
FORMAT_SUFFIX = {"JPEG": ".jpg", "PNG": ".png", "SVG": ".svg", "GIF": ".gif"}
SUFFIX_FORMAT = {
    ".jpg": "JPEG",
    ".jpeg": "JPEG",
    ".jfif": "JPEG",
    ".png": "PNG",
    ".svg": "SVG",
    ".gif": "GIF",
}
MAX_ALLOWED_BODY_BYTES = 21_500_000


def _media_format(item: dict[str, Any]) -> str:
    declared = str(item.get("media_library_format") or "").strip().upper()
    if declared:
        return declared
    suffix = Path(str(item.get("name") or "")).suffix.lower()
    return SUFFIX_FORMAT.get(suffix, "")


def _clean_tags(item: dict[str, Any]) -> list[str]:
    values = [str(tag).strip() for tag in (item.get("tags") or []) if str(tag).strip()]
    return list(dict.fromkeys(values))


def _migration_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Oldest first so Prod displays media in the same order as UAT."""
    if items and all(str(item.get("updated_time") or "").strip() for item in items):
        return sorted(items, key=lambda item: str(item.get("updated_time") or ""))
    return list(reversed(items))


def _exact_name_key(value: str) -> str:
    return str(value or "").strip().casefold()


def _safe_filename(name: str, media_format: str) -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
    stem = Path(raw).stem.strip() if raw else ""
    stem = "".join(ch for ch in stem if ch.isprintable()).strip() or "image"
    return f"{stem[:200]}{FORMAT_SUFFIX[media_format]}"


def resolve_max_body_bytes(settings: Settings, module_cfg: dict[str, Any]) -> int:
    override = int(module_cfg.get("max_body_bytes") or 0)
    base = override if override > 0 else int(settings.am_upload_max_body_bytes)
    return max(1_000_000, min(base, MAX_ALLOWED_BODY_BYTES))


def upload_raw_max_bytes(max_body_bytes: int) -> int:
    budget = max(0, int(max_body_bytes) - 8192)
    return int(budget * 3 / 4)


def download_image_bytes(client: httpx.Client, url: str, settings: Settings) -> bytes:
    target = str(url or "").strip()
    if not target:
        raise MediaMigrationError("source_url_missing", "UAT 素材缺少下载地址")
    parts = urlsplit(target)
    if parts.scheme not in {"http", "https"} or not parts.netloc:
        raise MediaMigrationError("source_url_invalid", "UAT 素材下载地址无效")
    try:
        response = client.get(target)
    except gw.CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            "download_failed", f"图片下载失败（{exc.__class__.__name__}）", 502
        ) from exc
    if response.status_code >= 400:
        raise MediaMigrationError("download_failed", f"图片下载失败（HTTP {response.status_code}）", 502)
    data = response.content
    if not data:
        raise MediaMigrationError("download_failed", "下载到的图片为空")
    if len(data) > settings.max_download_bytes:
        raise MediaMigrationError("download_too_large", "图片超过下载体积上限")
    return data


def prepare_image_upload(
    data: bytes,
    item: dict[str, Any],
    *,
    max_body_bytes: int,
    allow_compress_oversize: bool,
    allow_transcode_unsupported: bool,
) -> tuple[bytes, str, str, bool]:
    """Prepare image bytes without silent quality loss.

    Returns ``(bytes, media_library_format, filename, compressed)``.
    """
    media_format = str(item.get("format") or "").upper()
    name = str(item.get("name") or "")
    max_raw = upload_raw_max_bytes(max_body_bytes)

    if media_format not in SUPPORTED_FORMATS:
        if not allow_transcode_unsupported:
            raise MediaMigrationError(
                "unsupported_image_format",
                f"格式 {media_format or '未知'} 不受 AM 原生支持，未开启允许转码为 JPEG",
            )
        converted, _, _ = fit_upload_bytes(data, max_raw, force_jpeg=True)
        return converted, "JPEG", _safe_filename(name, "JPEG"), True

    if len(data) > max_raw:
        est_body_mb = (len(data) * 4 / 3) / 1_048_576
        raw_mb = len(data) / 1_048_576
        limit_mb = max_body_bytes / 1_048_576
        if media_format == "SVG":
            raise MediaMigrationError(
                "image_too_large",
                f"SVG 原图 {raw_mb:.2f} MB（Base64 后约 {est_body_mb:.2f} MB）超出上传上限 {limit_mb:.2f} MB，无法压缩",
            )
        if not allow_compress_oversize:
            raise MediaMigrationError(
                "image_too_large",
                f"原图 {raw_mb:.2f} MB（Base64 后约 {est_body_mb:.2f} MB）超出上传上限 {limit_mb:.2f} MB，未开启有损压缩",
            )
        converted, _, reencoded = fit_upload_bytes(data, max_raw)
        if reencoded:
            return converted, "JPEG", _safe_filename(name, "JPEG"), True
        return converted, media_format, _safe_filename(name, media_format), True

    return data, media_format, _safe_filename(name, media_format), False


def _evaluate_metadata_diff(
    *,
    uat_name: str,
    uat_tags: list[str],
    prod_name: str,
    prod_tags: list[str],
    entry: dict[str, Any],
) -> dict[str, Any]:
    """Determine if UAT name/tags changed and whether Prod is untouched since last sync."""
    synced_name_raw = entry.get("synced_name")
    if synced_name_raw is None:
        synced_name_raw = entry.get("name")
    synced_name = str(synced_name_raw or "").strip()
    synced_prod_name = str(
        entry.get("synced_prod_name") or entry.get("uploaded_filename") or ""
    ).strip()
    known_synced_names = {x for x in (synced_name, synced_prod_name) if x}

    synced_tags_raw = entry.get("synced_tags")
    if synced_tags_raw is None:
        synced_tags_raw = entry.get("tags")
    synced_tags = [str(t).strip() for t in (synced_tags_raw or []) if str(t).strip()][: gw.MAX_TAGS]

    uat_tags_capped = list(uat_tags[: gw.MAX_TAGS])
    prod_tags_capped = list(prod_tags[: gw.MAX_TAGS])

    name_changed = bool(synced_name) and bool(uat_name) and uat_name != synced_name
    tags_changed = synced_tags_raw is not None and uat_tags_capped != synced_tags

    update_name = False
    update_tags = False
    conflict_fields: list[str] = []

    if name_changed:
        if prod_name in known_synced_names:
            update_name = True
        elif prod_name != uat_name:
            conflict_fields.append("名称")

    if tags_changed:
        if prod_tags_capped == synced_tags:
            update_tags = True
        elif prod_tags_capped != uat_tags_capped:
            conflict_fields.append("标签")

    return {
        "update_name": update_name,
        "update_tags": update_tags,
        "conflict_fields": conflict_fields,
    }


def plan_images(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    uat_client: httpx.Client,
    prod_client: httpx.Client,
) -> dict[str, Any]:
    module_cfg = spec.modules["images"]
    uat_items = gw.search_media_library(
        uat_client, spec.uat_merchant_id, media_type="IMAGE", label="UAT", prefix="uat"
    )
    prod_items = gw.search_media_library(
        prod_client, spec.prod_merchant_id, media_type="IMAGE", label="Prod", prefix="prod"
    )
    image_ledger = ledger.load_image_ledger(db, spec.scope)

    prod_by_id = {str(item.get("id") or "").strip(): item for item in prod_items}
    prod_exact_names = {
        _exact_name_key(str(item.get("name") or ""))
        for item in prod_items
        if str(item.get("name") or "").strip()
    }
    selected_filter = (spec.selected_items or {}).get("images")

    items: list[dict[str, Any]] = []
    counters: dict[str, int] = {
        "uat_total": len(uat_items),
        "prod_total": len(prod_items),
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "skipped_same_name": 0,
        "skipped_duplicate_hash": 0,
        "uploaded": 0,
        "metadata_updated": 0,
        "compressed": 0,
        "failed": 0,
        "done": 0,
    }
    tags_truncated_count = 0
    unsupported_format_count = 0

    for raw in _migration_order(uat_items):
        source_id = str(raw["id"]).strip()
        if selected_filter is not None and source_id not in selected_filter:
            continue
        name = str(raw.get("name") or "").strip()
        source_key = str(raw.get("key") or "").strip()
        media_format = _media_format(raw)
        tags = _clean_tags(raw)
        if len(tags) > gw.MAX_TAGS:
            tags_truncated_count += 1
        if media_format and media_format not in SUPPORTED_FORMATS:
            unsupported_format_count += 1

        entry = image_ledger.get(source_id) or {}
        prod_media_id = str(entry.get("prod_media_id") or "").strip()
        recorded = str(entry.get("status") or "") == "uploaded"

        status = "planned"
        reason = ""
        meta_plan: dict[str, Any] | None = None

        if not spec.force and recorded and prod_media_id and prod_media_id in prod_by_id:
            if module_cfg.get("sync_metadata_changes", True):
                prod_rec = prod_by_id[prod_media_id]
                diff = _evaluate_metadata_diff(
                    uat_name=name,
                    uat_tags=tags,
                    prod_name=str(prod_rec.get("name") or "").strip(),
                    prod_tags=_clean_tags(prod_rec),
                    entry=entry,
                )
                if diff["update_name"] or diff["update_tags"]:
                    status = "needs_metadata_update"
                    changed = []
                    if diff["update_name"]:
                        changed.append("名称")
                    if diff["update_tags"]:
                        changed.append("标签")
                    reason = f"UAT {'/'.join(changed)}已更新，Prod 未人工改动，将增量刷新"
                    meta_plan = diff
                elif diff["conflict_fields"]:
                    status = "skipped_ledger"
                    reason = f"Prod {'/'.join(diff['conflict_fields'])}已被人工修改，跳过覆盖"
                    meta_plan = diff
                else:
                    status = "skipped_ledger"
                    reason = "已同步过，Prod 中仍存在"
            else:
                status = "skipped_ledger"
                reason = "已同步过，Prod 中仍存在"
        elif not spec.force and recorded and prod_media_id:
            if spec.reupload_deleted:
                status = "planned"
                reason = "Prod 已删除，按用户设置重新补传"
                prod_media_id = ""
            else:
                status = "skipped_target_deleted"
                reason = "台账已同步但 Prod 已删除（未开启补传）"
        elif not spec.force and module_cfg.get("skip_same_name", False):
            if _exact_name_key(name) in prod_exact_names:
                status = "skipped_same_name"
                reason = "Prod 已有完全同名素材"
                prod_media_id = ""

        if status == "planned":
            counters["planned"] += 1
        elif status == "needs_metadata_update":
            counters["pending_refresh"] += 1
        elif status in counters:
            counters[status] += 1

        items.append(
            {
                "module": "images",
                "source_id": source_id,
                "source_key": source_key,
                "name": name,
                "format": media_format,
                "tags": tags,
                "tags_truncated": len(tags) > gw.MAX_TAGS,
                "thumbnail_url": str(raw.get("thumbnail_image_url") or ""),
                "status": status,
                "prod_media_id": prod_media_id or None,
                "reason": reason,
                "error": None,
                "_url": str(raw.get("url") or "").strip(),
                "_meta_plan": meta_plan,
                "_ledger": entry,
            }
        )

    warnings: list[str] = [
        "若 Prod 商户绑定了 Square POS，新增 JPEG/PNG 会触发 Square Catalog 自动同步",
        "AM 标签上限 5 个；Prod 将在后台自动重跑图片搜索语义词",
    ]
    if tags_truncated_count > 0:
        warnings.append(f"有 {tags_truncated_count} 张图片标签超过 5 个，同步时将按序截断")
    if unsupported_format_count > 0:
        if module_cfg.get("allow_transcode_unsupported", True):
            warnings.append(
                f"有 {unsupported_format_count} 张非 JPEG/PNG/SVG/GIF 图片，同步时将自动转为 JPEG 上传"
            )
        else:
            warnings.append(
                f"有 {unsupported_format_count} 张图片为非 JPEG/PNG/SVG/GIF 格式，需在高级选项开启「允许转码为 JPEG」"
            )

    return {
        "module": "images",
        "counters": counters,
        "warnings": warnings,
        "items": [ledger.strip_internal(item) for item in items],
        "_items": items,
        "_prod_by_id": prod_by_id,
    }


def run_images(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    job_id: str,
    plan_result: dict[str, Any],
    prod_client: httpx.Client,
    download_client: httpx.Client,
    emit_log: Callable[..., None],
    on_progress: Callable[[str, int, str], None],
    cancel_check: Callable[[], bool],
) -> dict[str, Any]:
    module_cfg = spec.modules["images"]
    items: list[dict[str, Any]] = plan_result["_items"]
    prod_by_id: dict[str, dict[str, Any]] = plan_result["_prod_by_id"]
    counters = plan_result["counters"]
    max_body_bytes = resolve_max_body_bytes(settings, module_cfg)
    limit = int(module_cfg.get("limit") or 0)

    # Record initial skipped/deleted items into job_items & emit concise logs for conflicts/deleted.
    for seq, item in enumerate(items, start=1):
        ledger.upsert_job_item(db, job_id, "images", seq, item)
        if item["status"] == "skipped_target_deleted":
            ledger.update_image_ledger_fields(
                db, spec.scope, item["source_id"], {"target_deleted_seen_at": now()}
            )
            emit_log(
                level="info",
                module="images",
                action="skip_deleted",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
            )
        elif item["status"] == "skipped_ledger" and (item.get("_meta_plan") or {}).get(
            "conflict_fields"
        ):
            emit_log(
                level="warn",
                module="images",
                action="metadata_conflict",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
                prod_id=str(item.get("prod_media_id") or ""),
            )

    seq_by_id = {item["source_id"]: idx for idx, item in enumerate(items, start=1)}

    # 1) Safe incremental metadata updates for existing synced images.
    refresh_items = [item for item in items if item["status"] == "needs_metadata_update"]
    fatal: MediaMigrationError | None = None

    for item in refresh_items:
        if cancel_check():
            break
        started = time.perf_counter()
        meta_plan = item.get("_meta_plan") or {}
        prod_id = str(item.get("prod_media_id") or "")
        on_progress(item["name"], 0, "增量更新图片名称/标签")
        try:
            updated_parts: list[str] = []
            latest_prod_name: str | None = None
            if meta_plan.get("update_name"):
                updated_media = gw.update_media_name(
                    prod_client, spec.prod_merchant_id, prod_id, item["name"]
                )
                latest_prod_name = str((updated_media or {}).get("name") or item["name"]).strip()
                updated_parts.append("名称")
            if meta_plan.get("update_tags"):
                gw.update_media_tags(
                    prod_client, spec.prod_merchant_id, prod_id, item["tags"][: gw.MAX_TAGS]
                )
                updated_parts.append("标签")
            item["status"] = "metadata_updated"
            item["reason"] = f"已增量更新 {'/'.join(updated_parts)}"
            item["error"] = None
            counters["metadata_updated"] += 1
            counters["done"] += 1
            ledger_updates: dict[str, Any] = {
                "name": item["name"],
                "tags": list(item["tags"]),
                "synced_name": item["name"],
                "synced_tags": list(item["tags"][: gw.MAX_TAGS]),
                "last_job_id": job_id,
            }
            if latest_prod_name:
                ledger_updates["synced_prod_name"] = latest_prod_name
                ledger_updates["uploaded_filename"] = latest_prod_name
            ledger.update_image_ledger_fields(
                db,
                spec.scope,
                item["source_id"],
                ledger_updates,
            )
            elapsed_ms = int((time.perf_counter() - started) * 1000)
            emit_log(
                level="info",
                module="images",
                action="metadata_updated",
                source_id=item["source_id"],
                name=item["name"],
                status="ok",
                duration_ms=elapsed_ms,
                detail=f"增量更新 {'/'.join(updated_parts)} 成功",
                prod_id=prod_id,
            )
        except MediaMigrationError as exc:
            item["status"] = "failed"
            item["error"] = exc.message
            counters["failed"] += 1
            counters["done"] += 1
            emit_log(
                level="error",
                module="images",
                action="metadata_updated",
                source_id=item["source_id"],
                name=item["name"],
                status="failed",
                detail=exc.message,
                prod_id=prod_id,
            )
            if exc.code in AUTH_CODES:
                fatal = exc
        finally:
            ledger.upsert_job_item(db, job_id, "images", seq_by_id[item["source_id"]], item)
        if fatal is not None:
            raise fatal

    # 2) Upload planned new images: prefetch downloads (concurrency=2), upload serially (1).
    planned_items = [item for item in items if item["status"] == "planned"]
    if limit > 0:
        planned_items = planned_items[:limit]
    counters["planned"] = len(planned_items)

    def _prefetch(target_item: dict[str, Any]) -> bytes:
        return download_image_bytes(download_client, target_item.get("_url") or "", settings)

    with ThreadPoolExecutor(max_workers=2) as download_pool:
        inflight: dict[int, Future[bytes]] = {}
        total_planned = len(planned_items)
        for idx, item in enumerate(planned_items):
            if cancel_check():
                break
            # Keep up to 2 downloads pipelined ahead of serial Prod uploads.
            for lookahead in range(idx, min(total_planned, idx + 2)):
                if lookahead not in inflight:
                    inflight[lookahead] = download_pool.submit(_prefetch, planned_items[lookahead])

            started = time.perf_counter()
            pct = int(round(((idx) / max(1, total_planned)) * 100))
            on_progress(item["name"], pct, f"上传图片 {idx + 1}/{total_planned}")

            try:
                raw_bytes = inflight.pop(idx).result()
                source_sha = hashlib.sha256(raw_bytes).hexdigest()

                # Content-hash deduplication against local ledger (only when Prod still holds it).
                if not spec.force:
                    dup = ledger.find_image_ledger_by_sha256(db, spec.scope, source_sha)
                    dup_prod_id = str((dup or {}).get("prod_media_id") or "").strip()
                    if (
                        dup is not None
                        and str(dup.get("source_media_id") or "") != item["source_id"]
                        and dup_prod_id
                        and dup_prod_id in prod_by_id
                    ):
                        item["status"] = "skipped_duplicate_hash"
                        item["prod_media_id"] = dup_prod_id
                        item["reason"] = f"内容 SHA-256 与已同步图片一致（Prod {dup_prod_id}）"
                        counters["skipped_duplicate_hash"] += 1
                        counters["done"] += 1
                        emit_log(
                            level="info",
                            module="images",
                            action="skip_duplicate_hash",
                            source_id=item["source_id"],
                            name=item["name"],
                            status="skipped",
                            detail=item["reason"],
                            prod_id=dup_prod_id,
                        )
                        ledger.upsert_job_item(
                            db, job_id, "images", seq_by_id[item["source_id"]], item
                        )
                        continue

                orig_format = str(item.get("format") or "").upper()
                prepared_bytes, media_format, filename, compressed = prepare_image_upload(
                    raw_bytes,
                    item,
                    max_body_bytes=max_body_bytes,
                    allow_compress_oversize=bool(module_cfg.get("allow_compress_oversize", False)),
                    allow_transcode_unsupported=bool(
                        module_cfg.get("allow_transcode_unsupported", True)
                    ),
                )
                converted_to_jpeg = orig_format not in SUPPORTED_FORMATS and media_format == "JPEG"
                media = gw.upload_media_image(
                    prod_client,
                    spec.prod_merchant_id,
                    filename=filename,
                    file_base64=base64.b64encode(prepared_bytes).decode("ascii"),
                    media_format=media_format,
                    tags=item["tags"],
                    preserve_original=bool(module_cfg.get("preserve_original", True)),
                    max_body_bytes=max_body_bytes,
                )
                prod_id = str(media.get("id") or "").strip()
                prod_key = str(media.get("key") or "").strip()
                prod_name = str(media.get("name") or filename).strip()
                prod_by_id[prod_id] = media

                item["status"] = "uploaded"
                item["prod_media_id"] = prod_id
                item["prod_key"] = prod_key
                item["format"] = media_format
                item["compressed"] = compressed
                item["bytes"] = len(prepared_bytes)
                item["error"] = None
                item["reason"] = "压缩转 JPEG 上传" if compressed else "原图无损上传"
                counters["uploaded"] += 1
                if compressed:
                    counters["compressed"] += 1
                counters["done"] += 1

                ledger.record_image_item(
                    db,
                    spec.scope,
                    source_media_id=item["source_id"],
                    status="uploaded",
                    job_id=job_id,
                    name=item["name"],
                    media_format=media_format,
                    tags=item["tags"],
                    source_key=item.get("source_key") or "",
                    prod_media_id=prod_id,
                    prod_key=prod_key,
                    uploaded_filename=prod_name,
                    sha256=source_sha,
                    size=len(prepared_bytes),
                    compressed=compressed,
                    origin="media_image",
                    synced_name=item["name"],
                    synced_prod_name=prod_name,
                    synced_tags=list(item["tags"][: gw.MAX_TAGS]),
                )
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                mb = len(prepared_bytes) / 1_048_576
                if converted_to_jpeg:
                    mode_label = f"converted_to_jpeg=true ({orig_format or 'OTHER'}->JPEG)"
                elif compressed:
                    mode_label = "降质JPEG"
                else:
                    mode_label = "原图"
                emit_log(
                    level="info",
                    module="images",
                    action="upload_image",
                    source_id=item["source_id"],
                    name=item["name"],
                    status="ok",
                    duration_ms=elapsed_ms,
                    detail=f"{mode_label} {mb:.2f} MB",
                    prod_id=prod_id,
                    mode="base64",
                    size_bytes=len(prepared_bytes),
                )
            except MediaMigrationError as exc:
                item["status"] = "failed"
                item["error"] = exc.message
                counters["failed"] += 1
                counters["done"] += 1
                ledger.record_image_item(
                    db,
                    spec.scope,
                    source_media_id=item["source_id"],
                    status="failed",
                    job_id=job_id,
                    name=item["name"],
                    media_format=item.get("format") or "",
                    tags=item.get("tags") or [],
                    source_key=item.get("source_key") or "",
                    error=exc.message,
                )
                emit_log(
                    level="error",
                    module="images",
                    action="upload_image",
                    source_id=item["source_id"],
                    name=item["name"],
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
                ledger.record_image_item(
                    db,
                    spec.scope,
                    source_media_id=item["source_id"],
                    status="failed",
                    job_id=job_id,
                    name=item["name"],
                    media_format=item.get("format") or "",
                    tags=item.get("tags") or [],
                    source_key=item.get("source_key") or "",
                    error=msg,
                )
                emit_log(
                    level="error",
                    module="images",
                    action="upload_image",
                    source_id=item["source_id"],
                    name=item["name"],
                    status="failed",
                    detail=msg,
                )
            finally:
                ledger.upsert_job_item(db, job_id, "images", seq_by_id[item["source_id"]], item)

            if fatal is not None:
                break

        for fut in inflight.values():
            fut.cancel()

    if fatal is not None:
        raise fatal

    return {"counters": counters}
