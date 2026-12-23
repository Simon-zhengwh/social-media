"""Module D: Brand Style synchronization (poster_settings + poster_styles).

Key guarantees:
* Logo and style reference assets reuse already-synced ``prod_key`` from ``media_migration_items``
  (after confirming the media still exists in Prod); misses are uploaded losslessly with
  ``preserve_original=True`` and recorded with ``origin="brand_asset"``.
* ``poster_settings`` previews Prod current vs UAT target diff and blocks overwrite when Prod
  already has non-empty settings unless ``overwrite_poster_settings=True`` is explicitly checked.
* ``poster_styles`` uses ledger mapping (PUT update vs POST create), respects
  ``skipped_target_deleted``, binds same ``(platform, placement, name)`` to PUT instead of
  creating duplicates, sends ``notes=None`` when blank (avoids ``@NotBlank`` 400), sends
  ``colors=[]``, and retries 409 once on ``is_default=True``.
"""

from __future__ import annotations

import base64
import hashlib
from pathlib import Path
import time
from typing import Any, Callable

import httpx

from app.config import Settings
from app.services.asset_sync import am_gateway as gw
from app.services.asset_sync import ledger
from app.services.asset_sync.errors import (
    AUTH_CODES,
    MediaMigrationError,
    MigrationSpec,
)
from app.services.asset_sync.sync_images import (
    FORMAT_SUFFIX,
    SUFFIX_FORMAT,
    SUPPORTED_FORMATS,
    download_image_bytes,
    upload_raw_max_bytes,
)
from app.services.material_filter_uat_sync import fit_upload_bytes

MAX_LOGO_IDS = 15
MAX_BRAND_COLORS = 6
MAX_REFERENCE_IDS = 5
MAX_STYLE_NAME_LEN = 100
MAX_STYLE_NOTES_LEN = 1000


def _detect_media_format(data: bytes, file_id: str) -> str | None:
    """Detect exact AM-supported image format from magic bytes; return None for WebP/HEIC/etc."""
    if data.startswith(b"\x89PNG\r\n\x1a\n"):
        return "PNG"
    if data.startswith(b"\xff\xd8\xff"):
        return "JPEG"
    if data.startswith((b"GIF87a", b"GIF89a")):
        return "GIF"
    head = data[:256].lstrip()
    if head.startswith(b"<svg") or (head.startswith(b"<?xml") and b"<svg" in data[:1024]):
        return "SVG"
    # Explicitly reject non-AM native formats rather than mislabeling them as PNG.
    if len(data) >= 12 and data[:4] == b"RIFF" and data[8:12] == b"WEBP":
        return None
    if len(data) >= 12 and data[4:8] == b"ftyp":
        return None
    if data.startswith((b"BM", b"II*\x00", b"MM\x00*")):
        return None
    suffix = Path(str(file_id or "")).suffix.lower()
    detected = SUFFIX_FORMAT.get(suffix)
    return detected if detected in SUPPORTED_FORMATS else None


def _style_match_key(style: dict[str, Any]) -> tuple[str, str, str]:
    return (
        str(style.get("platform") or "").strip().upper(),
        str(style.get("placement") or "").strip().upper(),
        str(style.get("name") or "").strip().casefold(),
    )


def _has_existing_poster_settings(settings_doc: dict[str, Any]) -> bool:
    if not isinstance(settings_doc, dict) or not settings_doc:
        return False
    if settings_doc.get("brand_colors"):
        return True
    if settings_doc.get("brand_fonts"):
        return True
    if settings_doc.get("logo_position"):
        return True
    if settings_doc.get("logo_size_percent") is not None:
        return True
    if settings_doc.get("logo_file_ids"):
        return True
    return False


def _summarize_settings(doc: dict[str, Any]) -> dict[str, Any]:
    if not isinstance(doc, dict):
        doc = {}
    return {
        "logo_count": len(doc.get("logo_file_ids") or []),
        "logo_file_ids": list(doc.get("logo_file_ids") or []),
        "brand_colors": list(doc.get("brand_colors") or []),
        "brand_fonts": doc.get("brand_fonts") or None,
        "logo_position": doc.get("logo_position") or None,
        "logo_size_percent": doc.get("logo_size_percent"),
        "default_logo_url": doc.get("default_logo_url") or None,
    }


def _collect_brand_asset_urls(
    uat_settings: dict[str, Any],
    uat_styles: list[dict[str, Any]],
) -> dict[str, str]:
    """Map uat_file_id -> original lossless CDN url across logos and style references."""
    urls: dict[str, str] = {}
    for logo in uat_settings.get("logos") or []:
        if isinstance(logo, dict):
            fid = str(logo.get("file_id") or "").strip()
            url = str(logo.get("url") or "").strip()
            if fid and url:
                urls[fid] = url
    for style in uat_styles:
        for ref in style.get("references") or []:
            if isinstance(ref, dict):
                fid = str(ref.get("file_id") or "").strip()
                url = str(ref.get("url") or "").strip()
                if fid and url:
                    urls[fid] = url
    return urls


def plan_brand_style(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    uat_client: httpx.Client,
    prod_client: httpx.Client,
) -> dict[str, Any]:
    module_cfg = spec.modules["brand_style"]
    uat_settings = gw.get_poster_settings(
        uat_client, spec.uat_merchant_id, label="UAT", prefix="uat"
    )
    prod_settings = gw.get_poster_settings(
        prod_client, spec.prod_merchant_id, label="Prod", prefix="prod"
    )
    uat_styles = gw.search_poster_styles(
        uat_client, spec.uat_merchant_id, label="UAT", prefix="uat"
    )
    prod_styles = gw.search_poster_styles(
        prod_client, spec.prod_merchant_id, label="Prod", prefix="prod"
    )
    prod_images = gw.search_media_library(
        prod_client, spec.prod_merchant_id, media_type="IMAGE", label="Prod", prefix="prod"
    )
    prod_image_ids = {str(img.get("id") or "").strip() for img in prod_images}
    prod_image_keys = {str(img.get("key") or "").strip() for img in prod_images if img.get("key")}

    style_ledger = ledger.load_asset_ledger(db, spec.scope, "poster_style")
    image_ledger_rows = ledger.load_image_ledger(db, spec.scope)
    image_by_source_key: dict[str, list[dict[str, Any]]] = {}
    for row in image_ledger_rows.values():
        skey = str(row.get("source_key") or "").strip()
        if skey and row.get("status") == "uploaded":
            image_by_source_key.setdefault(skey, []).append(row)
    for rows in image_by_source_key.values():
        rows.sort(key=lambda r: str(r.get("updated_at") or ""), reverse=True)

    brand_asset_urls = _collect_brand_asset_urls(uat_settings, uat_styles)
    reused_assets = 0
    upload_needed_assets = 0
    for uat_fid in brand_asset_urls:
        candidates = image_by_source_key.get(uat_fid) or []
        alive = any(
            str(hit.get("prod_key") or "").strip()
            and (
                str(hit.get("prod_media_id") or "").strip() in prod_image_ids
                or str(hit.get("prod_key") or "").strip() in prod_image_keys
            )
            for hit in candidates
        )
        if alive:
            reused_assets += 1
        else:
            upload_needed_assets += 1

    prod_has_existing = _has_existing_poster_settings(prod_settings)
    selected_filter = (spec.selected_items or {}).get("brand_style")

    counters: dict[str, int] = {
        "uat_total": (1 if module_cfg.get("sync_settings", True) else 0)
        + (len(uat_styles) if module_cfg.get("sync_styles", True) else 0),
        "prod_total": (1 if prod_has_existing else 0) + len(prod_styles),
        "uat_styles_total": len(uat_styles),
        "prod_styles_total": len(prod_styles),
        "reused_assets": reused_assets,
        "upload_needed_assets": upload_needed_assets,
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "skipped_same_name": 0,
        "skipped_overwrite_guard": 0,
        "uploaded": 0,
        "updated": 0,
        "failed": 0,
        "done": 0,
    }
    items: list[dict[str, Any]] = []

    # 1) poster_settings item
    if module_cfg.get("sync_settings", True):
        if selected_filter is None or "poster_settings" in selected_filter:
            if prod_has_existing and not module_cfg.get("overwrite_poster_settings", False):
                st = "skipped_overwrite_guard"
                reason = "Prod 已有品牌设置，需勾选「确认覆盖 Prod 品牌设置」后方可执行"
                counters["skipped_overwrite_guard"] += 1
            else:
                st = "planned"
                reason = "覆盖写入品牌设置（Logo/品牌色/双语字体）" if prod_has_existing else "写入品牌设置"
                counters["planned"] += 1
            items.append(
                {
                    "module": "brand_style",
                    "kind": "poster_setting",
                    "source_id": "poster_settings",
                    "name": "品牌全局设置（Poster Settings）",
                    "status": st,
                    "prod_media_id": spec.prod_merchant_id,
                    "reason": reason,
                    "error": None,
                }
            )

    # 2) poster_styles items
    prod_styles_by_id = {str(s.get("id") or "").strip(): s for s in prod_styles}
    prod_styles_by_key = {_style_match_key(s): s for s in prod_styles}

    if module_cfg.get("sync_styles", True):
        for style in uat_styles:
            source_id = str(style.get("id") or "").strip()
            if not source_id:
                continue
            if selected_filter is not None and source_id not in selected_filter:
                continue
            name = str(style.get("name") or "").strip()
            platform = str(style.get("platform") or "").strip()
            placement = str(style.get("placement") or "").strip()
            display_name = f"{name} ({platform}/{placement})" if platform else name

            entry = style_ledger.get(source_id) or {}
            ledger_prod_id = str(entry.get("prod_id") or "").strip()
            recorded = str(entry.get("status") or "") == "uploaded"

            status = "planned"
            action_mode = "create"
            target_prod_id = ""
            reason = "新建平台风格"

            if not spec.force and recorded and ledger_prod_id and ledger_prod_id in prod_styles_by_id:
                status = "planned_update"
                action_mode = "update"
                target_prod_id = ledger_prod_id
                reason = f"幂等更新已有风格（Prod {ledger_prod_id}）"
            elif not spec.force and recorded and ledger_prod_id:
                if spec.reupload_deleted:
                    status = "planned"
                    action_mode = "create"
                    reason = "Prod 已删除，按设置重新创建风格"
                else:
                    status = "skipped_target_deleted"
                    action_mode = "skip"
                    target_prod_id = ledger_prod_id
                    reason = "台账已同步但 Prod 已删除（未开启补传）"
            else:
                matched_prod = prod_styles_by_key.get(_style_match_key(style))
                if matched_prod and not spec.force:
                    matched_id = str(matched_prod.get("id") or "").strip()
                    if module_cfg.get("skip_same_style_name", False):
                        status = "skipped_same_name"
                        action_mode = "skip"
                        target_prod_id = matched_id
                        reason = "Prod 已有同平台/用途/名称风格"
                    else:
                        status = "planned_update"
                        action_mode = "bind_update"
                        target_prod_id = matched_id
                        reason = f"绑定并更新 Prod 同名风格（{matched_id}）"

            if status == "planned":
                counters["planned"] += 1
            elif status == "planned_update":
                counters["pending_refresh"] += 1
            elif status in counters:
                counters[status] += 1

            items.append(
                {
                    "module": "brand_style",
                    "kind": "poster_style",
                    "source_id": source_id,
                    "name": display_name,
                    "platform": platform,
                    "placement": placement,
                    "is_default": bool(style.get("is_default")),
                    "status": status,
                    "prod_media_id": target_prod_id or None,
                    "reason": reason,
                    "error": None,
                    "_style": style,
                    "_action_mode": action_mode,
                    "_target_prod_id": target_prod_id,
                }
            )

    settings_diff = {
        "prod_has_existing_config": prod_has_existing,
        "prod": _summarize_settings(prod_settings),
        "uat": _summarize_settings(uat_settings),
        "reused_assets": reused_assets,
        "upload_needed_assets": upload_needed_assets,
    }

    warnings: list[str] = [
        f"Logo/参考图共 {len(brand_asset_urls)} 张：可复用已迁资产 {reused_assets} 张，需无损补传 {upload_needed_assets} 张"
    ]
    if prod_has_existing and not module_cfg.get("overwrite_poster_settings", False):
        warnings.append("Prod 已存在品牌设置，默认跳过覆盖（勾选「确认覆盖 Prod 品牌设置」后才更新）")

    return {
        "module": "brand_style",
        "counters": counters,
        "warnings": warnings,
        "settings_diff": settings_diff,
        "items": [ledger.strip_internal(item) for item in items],
        "_items": items,
        "_uat_settings": uat_settings,
        "_brand_asset_urls": brand_asset_urls,
        "_prod_image_ids": prod_image_ids,
        "_prod_image_keys": prod_image_keys,
    }


def run_brand_style(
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
    items: list[dict[str, Any]] = plan_result["_items"]
    uat_settings: dict[str, Any] = plan_result["_uat_settings"]
    brand_asset_urls: dict[str, str] = plan_result["_brand_asset_urls"]
    # Refresh Prod image inventory in case Module A uploaded images earlier in this same job!
    latest_prod_images = gw.search_media_library(
        prod_client, spec.prod_merchant_id, media_type="IMAGE", label="Prod", prefix="prod"
    )
    prod_image_ids = {str(img.get("id") or "").strip() for img in latest_prod_images}
    prod_image_keys = {
        str(img.get("key") or "").strip() for img in latest_prod_images if img.get("key")
    }

    counters = plan_result["counters"]
    resolved_file_cache: dict[str, str] = {}

    seq_by_id: dict[str, int] = {}
    for seq, item in enumerate(items, start=1):
        seq_by_id[item["source_id"]] = seq
        ledger.upsert_job_item(db, job_id, "brand_style", seq, item)
        if item["status"] == "skipped_overwrite_guard":
            emit_log(
                level="warn",
                module="brand_style",
                action="skip_overwrite_guard",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
            )
        elif item["status"] in {"skipped_target_deleted", "skipped_same_name"}:
            emit_log(
                level="info",
                module="brand_style",
                action="skip_style",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
            )

    def _resolve_brand_file_id(uat_file_id: str) -> str:
        clean_fid = str(uat_file_id or "").strip()
        if not clean_fid:
            return ""
        if clean_fid in resolved_file_cache:
            return resolved_file_cache[clean_fid]

        # 1) Reuse from media_migration_items (newest first across all matching rows).
        for hit in ledger.find_image_ledgers_by_source_key(db, spec.scope, clean_fid):
            prod_key = str(hit.get("prod_key") or "").strip()
            prod_mid = str(hit.get("prod_media_id") or "").strip()
            if prod_key and (prod_mid in prod_image_ids or prod_key in prod_image_keys):
                resolved_file_cache[clean_fid] = prod_key
                emit_log(
                    level="info",
                    module="brand_style",
                    action="reuse_asset",
                    source_id=clean_fid,
                    name=Path(clean_fid).name,
                    status="ok",
                    detail="复用已迁移资产 prod_key（零重传）",
                    prod_id=prod_mid,
                    mode="reused_key",
                )
                return prod_key

        # 2) Lossless on-demand upload using preserve_original=True (transcode WebP/HEIC to JPEG).
        src_url = brand_asset_urls.get(clean_fid)
        if not src_url:
            raise MediaMigrationError(
                "brand_asset_url_missing",
                f"Brand 资产 {clean_fid} 既未命中台账，又缺少 UAT 原图下载 URL",
            )
        raw_bytes = download_image_bytes(clean_client, src_url, settings)
        sha256 = hashlib.sha256(raw_bytes).hexdigest()
        detected_format = _detect_media_format(raw_bytes, clean_fid)
        max_raw = upload_raw_max_bytes(int(settings.am_upload_max_body_bytes))
        upload_bytes = raw_bytes
        compressed = False
        if detected_format is None:
            upload_bytes, _, _ = fit_upload_bytes(raw_bytes, max_raw, force_jpeg=True)
            media_format = "JPEG"
            compressed = True
        else:
            media_format = detected_format
        ext = FORMAT_SUFFIX.get(media_format, ".png")
        stem = Path(clean_fid).stem[:100] or f"brand_{sha256[:8]}"
        filename = f"{stem}{ext}"

        media = gw.upload_media_image(
            prod_client,
            spec.prod_merchant_id,
            filename=filename,
            file_base64=base64.b64encode(upload_bytes).decode("ascii"),
            media_format=media_format,
            tags=["brand"],
            preserve_original=True,
            max_body_bytes=int(settings.am_upload_max_body_bytes),
        )
        prod_mid = str(media.get("id") or "").strip()
        prod_key = str(media.get("key") or "").strip()
        if not prod_key:
            raise MediaMigrationError("prod_invalid_response", "Brand 资产补传响应缺少 key", 502)

        prod_image_ids.add(prod_mid)
        prod_image_keys.add(prod_key)
        prod_uploaded_name = str(media.get("name") or filename)
        ledger.record_image_item(
            db,
            spec.scope,
            source_media_id=f"brand_key:{clean_fid}",
            status="uploaded",
            job_id=job_id,
            name=filename,
            media_format=media_format,
            tags=["brand"],
            source_key=clean_fid,
            prod_media_id=prod_mid,
            prod_key=prod_key,
            uploaded_filename=prod_uploaded_name,
            sha256=sha256,
            size=len(upload_bytes),
            compressed=compressed,
            origin="brand_asset",
            synced_name=filename,
            synced_prod_name=prod_uploaded_name,
            synced_tags=["brand"],
        )
        emit_log(
            level="info",
            module="brand_style",
            action="upload_brand_asset",
            source_id=clean_fid,
            name=filename,
            status="ok",
            detail=f"{'converted_to_jpeg=true 补传' if compressed else '无损补传'} Brand 资产（{len(upload_bytes) / 1_048_576:.2f} MB）",
            prod_id=prod_mid,
            mode="base64",
            size_bytes=len(upload_bytes),
        )
        resolved_file_cache[clean_fid] = prod_key
        return prod_key

    actionable = [item for item in items if item["status"] in {"planned", "planned_update"}]
    total = len(actionable)
    fatal: MediaMigrationError | None = None

    for idx, item in enumerate(actionable, start=1):
        if cancel_check():
            break
        started = time.perf_counter()
        pct = int(round(((idx - 1) / max(1, total)) * 100))
        on_progress(item["name"], pct, f"同步 Brand Style {idx}/{total}")

        try:
            if item["kind"] == "poster_setting":
                uat_logo_ids = list(uat_settings.get("logo_file_ids") or [])[:MAX_LOGO_IDS]
                prod_logo_ids = [
                    mapped for fid in uat_logo_ids if (mapped := _resolve_brand_file_id(fid))
                ]
                size_pct = uat_settings.get("logo_size_percent")
                if size_pct is not None:
                    size_pct = max(8, min(40, int(size_pct)))
                body: dict[str, Any] = {
                    "logo_file_ids": prod_logo_ids,
                    "brand_colors": list(uat_settings.get("brand_colors") or [])[:MAX_BRAND_COLORS],
                    "brand_fonts": uat_settings.get("brand_fonts"),
                    "logo_position": uat_settings.get("logo_position"),
                    "logo_size_percent": size_pct,
                }
                gw.save_poster_settings(prod_client, spec.prod_merchant_id, body)
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="poster_setting",
                    source_id="default",
                    fields={
                        "name": "poster_settings",
                        "status": "uploaded",
                        "stage": "completed",
                        "prod_id": spec.prod_merchant_id,
                        "logo_count": len(prod_logo_ids),
                        "error": None,
                        "last_job_id": job_id,
                    },
                )
                item["status"] = "updated"
                item["reason"] = f"已写入品牌设置（Logo {len(prod_logo_ids)} 张，品牌色 {len(body['brand_colors'])} 个）"
                item["error"] = None
                counters["updated"] += 1
                counters["done"] += 1
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                emit_log(
                    level="info",
                    module="brand_style",
                    action="save_poster_settings",
                    source_id="poster_settings",
                    name=item["name"],
                    status="ok",
                    duration_ms=elapsed_ms,
                    detail=item["reason"],
                    prod_id=spec.prod_merchant_id,
                )
            else:
                style = item["_style"]
                action_mode = item["_action_mode"]
                target_prod_id = str(item.get("_target_prod_id") or "")
                uat_ref_ids = list(style.get("reference_file_ids") or [])[:MAX_REFERENCE_IDS]
                prod_ref_ids = [
                    mapped for fid in uat_ref_ids if (mapped := _resolve_brand_file_id(fid))
                ]
                raw_notes = str(style.get("notes") or "").strip()
                notes_val = raw_notes[:MAX_STYLE_NOTES_LEN] if raw_notes else None
                style_name = (str(style.get("name") or "").strip() or "Style")[:MAX_STYLE_NAME_LEN]
                is_default = bool(style.get("is_default", False))

                body = {
                    "platform": style.get("platform"),
                    "placement": style.get("placement"),
                    "name": style_name,
                    "colors": [],
                    "notes": notes_val,
                    "reference_file_ids": prod_ref_ids,
                    "is_default": is_default,
                }

                # Execute PUT/POST; retry once on 409 default conflict.
                saved: dict[str, Any] = {}
                for attempt in range(2):
                    if action_mode in {"update", "bind_update"} and target_prod_id:
                        code, saved = gw.update_poster_style(
                            prod_client, spec.prod_merchant_id, target_prod_id, body
                        )
                    else:
                        code, saved = gw.create_poster_style(
                            prod_client, spec.prod_merchant_id, body
                        )
                    if code == 409 and is_default and attempt == 0:
                        emit_log(
                            level="warn",
                            module="brand_style",
                            action="style_default_conflict_retry",
                            source_id=item["source_id"],
                            name=item["name"],
                            status="progress",
                            detail="遇到默认风格 409 冲突，正在重试 1 次",
                        )
                        time.sleep(0.5)
                        continue
                    if code == 409:
                        raise MediaMigrationError(
                            "poster_style_conflict",
                            "Prod 默认平台风格冲突（HTTP 409），重试后仍失败",
                            409,
                        )
                    break

                prod_style_id = str(saved.get("id") or target_prod_id).strip()
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="poster_style",
                    source_id=item["source_id"],
                    fields={
                        "name": style_name,
                        "status": "uploaded",
                        "stage": "completed",
                        "prod_id": prod_style_id,
                        "prod_name": style_name,
                        "platform": style.get("platform"),
                        "placement": style.get("placement"),
                        "error": None,
                        "last_job_id": job_id,
                    },
                )
                is_update = action_mode in {"update", "bind_update"}
                item["status"] = "updated" if is_update else "uploaded"
                item["prod_media_id"] = prod_style_id
                item["reason"] = f"{'更新' if is_update else '新建'}风格成功（参考图 {len(prod_ref_ids)} 张）"
                item["error"] = None
                if is_update:
                    counters["updated"] += 1
                else:
                    counters["uploaded"] += 1
                counters["done"] += 1
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                emit_log(
                    level="info",
                    module="brand_style",
                    action="update_style" if is_update else "create_style",
                    source_id=item["source_id"],
                    name=item["name"],
                    status="ok",
                    duration_ms=elapsed_ms,
                    detail=item["reason"],
                    prod_id=prod_style_id,
                )
        except MediaMigrationError as exc:
            item["status"] = "failed"
            item["error"] = exc.message
            counters["failed"] += 1
            counters["done"] += 1
            if item["kind"] == "poster_style":
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="poster_style",
                    source_id=item["source_id"],
                    fields={
                        "name": item["name"],
                        "status": "failed",
                        "error": exc.message,
                        "last_job_id": job_id,
                    },
                )
            emit_log(
                level="error",
                module="brand_style",
                action="sync_brand",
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
            emit_log(
                level="error",
                module="brand_style",
                action="sync_brand",
                source_id=item["source_id"],
                name=item["name"],
                status="failed",
                detail=msg,
            )
        finally:
            ledger.upsert_job_item(db, job_id, "brand_style", seq_by_id[item["source_id"]], item)

        if fatal is not None:
            break

    if fatal is not None:
        raise fatal

    return {"counters": counters}
