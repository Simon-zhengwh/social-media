"""Module B: Large videos + preview videos + 16-dimension video clips synchronization.

Features:
* Dual-mode Azure transfer (Azure Put Blob/Block From URL cloud copy first, seamless
  local short-path streaming + 8 MiB Put Block fallback with immediate temp unlink).
* 3-stage resumable state machine (preview_uploaded -> media_uploaded -> completed).
* Deterministic UUIDv5 clip IDs for 100% idempotent batch-upsert (<= 200/batch).
* Clip fingerprint incremental refresh: when UAT clips change on an already-synced video,
  skip Stage 1/2 video transfer and only run Stage 3 batch-upsert!
* 3-level video keyword preservation (local video_filter_clips -> UAT 16D clips -> None).
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import re
import time
from typing import Any, Callable
import uuid

import httpx

from app.config import Settings
from app.services.asset_sync import am_gateway as gw
from app.services.asset_sync import azure_uploader as az
from app.services.asset_sync import ledger
from app.services.asset_sync.errors import (
    AUTH_CODES,
    MediaMigrationError,
    MigrationSpec,
)

CLIP_SYNC_NS = uuid.UUID("7f3b8c2a-9e1d-4b5a-a2f6-3c8e7d4b1a90")
CLIP_BATCH_SIZE = 200
MAX_KEYWORD_LEN = 80

DIMENSION_KEYS: tuple[str, ...] = (
    "subject",
    "action",
    "scene",
    "framing",
    "movement",
    "composition",
    "mood",
    "angle",
    "subject_motion",
    "lighting",
    "focus",
    "occlusion",
    "stability",
    "people",
    "text",
    "crop",
)
VALID_ROLES = frozenset(
    {
        "COMPLETE",
        "OPENING",
        "MOVEMENT",
        "RESULT",
        "DETAIL",
        "CONTEXT",
        "DISPLAY",
        "TRANSITION",
    }
)
VALID_VERTICAL_CROPS = frozenset(
    {
        "NATIVE_VERTICAL",
        "FIXED_CROP",
        "TRACK_CROP",
        "LANDSCAPE_ONLY",
        "PENDING",
    }
)
VALID_STATUSES = frozenset({"APPROVED", "REVIEW_NEEDED", "EXCLUDED"})

VIDEO_FORMAT_MIME = {
    "MP4": "video/mp4",
    "MOV": "video/quicktime",
    "MKV": "video/x-matroska",
    "WEBM": "video/webm",
}
VIDEO_FORMAT_SUFFIX = {
    "MP4": ".mp4",
    "MOV": ".mov",
    "MKV": ".mkv",
    "WEBM": ".webm",
}
SUFFIX_TO_VIDEO_FORMAT = {
    ".mp4": "MP4",
    ".m4v": "MP4",
    ".mov": "MOV",
    ".mkv": "MKV",
    ".webm": "WEBM",
}
_ORIENTATION_ZH = {"portrait": "竖屏", "landscape": "横屏"}


def _video_format(item: dict[str, Any]) -> str:
    declared = str(item.get("media_library_format") or "").strip().upper()
    if declared in VIDEO_FORMAT_MIME:
        return declared
    suffix = Path(str(item.get("name") or "")).suffix.lower()
    return SUFFIX_TO_VIDEO_FORMAT.get(suffix, "MP4")


def _clean_tags(item: dict[str, Any]) -> list[str]:
    values = [str(tag).strip() for tag in (item.get("tags") or []) if str(tag).strip()]
    return list(dict.fromkeys(values))


def _video_order(items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if items and all(str(item.get("updated_time") or "").strip() for item in items):
        return sorted(items, key=lambda item: str(item.get("updated_time") or ""))
    return list(reversed(items))


def _normalize_dimensions(raw: Any) -> dict[str, str]:
    src = raw if isinstance(raw, dict) else {}
    return {key: str(src.get(key) or "").strip() for key in DIMENSION_KEYS}


def _normalize_roles(raw: Any) -> list[str]:
    if not isinstance(raw, list):
        return ["COMPLETE"]
    cleaned: list[str] = []
    for entry in raw:
        val = str(entry or "").strip().upper()
        if val in VALID_ROLES and val not in cleaned:
            cleaned.append(val)
        if len(cleaned) >= 2:
            break
    return cleaned or ["COMPLETE"]


def _normalize_vertical_crop(raw: Any) -> str:
    val = str(raw or "").strip().upper()
    return val if val in VALID_VERTICAL_CROPS else "PENDING"


def _normalize_clip_status(raw: Any) -> str:
    val = str(raw or "").strip().upper()
    return val if val in VALID_STATUSES else "REVIEW_NEEDED"


def compute_clips_fingerprint(clips: list[dict[str, Any]]) -> str:
    """Deterministic SHA-256 fingerprint across all non-deleted UAT clips of one video."""
    if not clips:
        return ""
    canonical: list[dict[str, Any]] = []
    for clip in sorted(clips, key=lambda c: str(c.get("id") or "")):
        status = _normalize_clip_status(clip.get("status"))
        raw_group = str(clip.get("group_id") or "").strip() or None
        canonical.append(
            {
                "id": str(clip.get("id") or "").strip(),
                "start_sec": round(float(clip.get("start_sec") or 0.0), 4),
                "end_sec": round(float(clip.get("end_sec") or 0.0), 4),
                "cover_sec": round(float(clip.get("cover_sec") or 0.0), 4),
                "status": status,
                "group_id": None if status == "EXCLUDED" else raw_group,
                "roles": _normalize_roles(clip.get("roles")),
                "summary": str(clip.get("summary") or "").strip(),
                "limits": [str(x).strip() for x in (clip.get("limits") or []) if str(x).strip()],
                "vertical_crop": _normalize_vertical_crop(clip.get("vertical_crop")),
                "reason": str(clip.get("reason") or "").strip() or None,
                "transcript": str(clip.get("transcript") or "").strip() or None,
                "video_duration_sec": (
                    round(float(clip["video_duration_sec"]), 4)
                    if clip.get("video_duration_sec") is not None
                    else None
                ),
                "orientation": str(clip.get("orientation") or "").strip() or None,
                "updated_time": str(clip.get("updated_time") or "").strip(),
                "dimensions": _normalize_dimensions(clip.get("dimensions")),
            }
        )
    encoded = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(encoded.encode("utf-8")).hexdigest()


def _deterministic_clip_id(
    spec: MigrationSpec,
    uat_clip_id: str,
    existing_map: dict[str, str],
) -> str:
    cached = str(existing_map.get(uat_clip_id) or "").strip()
    if cached:
        return cached
    key = f"{spec.prod_base_url}|{spec.prod_merchant_id}|{uat_clip_id}"
    return str(uuid.uuid5(CLIP_SYNC_NS, key))


def _dedupe_keywords(raw_terms: list[Any]) -> list[str]:
    result: list[str] = []
    seen: set[str] = set()
    for raw in raw_terms:
        text = re.sub(r"\s+", " ", str(raw or "")).strip().lower()
        if not text:
            continue
        text = text[:MAX_KEYWORD_LEN].strip()
        if not text or text in seen:
            continue
        seen.add(text)
        result.append(text)
        if len(result) >= gw.MAX_KEYWORDS:
            break
    return result


def resolve_video_keywords(
    db,
    uat_video: dict[str, Any],
    uat_clips: list[dict[str, Any]],
) -> list[str] | None:
    """3-level video keyword preservation.

    1. Local ``video_filter_clips`` record (if present for this UAT media ID).
    2. Synthesized from UAT 16D clips (non-EXCLUDED first, else all clips).
    3. ``None`` so Prod runs automatic keyword extraction.
    """
    source_id = str(uat_video.get("source_id") or "").strip()

    # Level 1: local video_filter_clips collection (optional, may not exist in DB).
    try:
        local_clip = db["video_filter_clips"].find_one({"uat_am_media_library_id": source_id})
    except Exception:  # noqa: BLE001
        local_clip = None

    if isinstance(local_clip, dict):
        orient = str(local_clip.get("orientation") or "").strip().lower()
        orient_terms = [_ORIENTATION_ZH[orient], orient] if orient in _ORIENTATION_ZH else ([orient] if orient else [])
        kw = _dedupe_keywords(
            [
                local_clip.get("name_zh"),
                local_clip.get("name_en"),
                local_clip.get("category"),
                *(local_clip.get("tags_zh") or []),
                *(local_clip.get("tags_en") or []),
                *(local_clip.get("actions") or []),
                local_clip.get("shot_size"),
                local_clip.get("camera_motion"),
                local_clip.get("camera_angle"),
                *(local_clip.get("mood_lighting") or []),
                *(local_clip.get("suggested_roles") or []),
                *orient_terms,
                local_clip.get("audio_type"),
            ]
        )
        if kw:
            return kw

    # Level 2: aggregate from UAT 16D clips.
    if uat_clips:
        preferred = [c for c in uat_clips if _normalize_clip_status(c.get("status")) != "EXCLUDED"]
        source_clips = preferred or uat_clips
        terms: list[Any] = list(uat_video.get("tags") or [])
        for clip in source_clips:
            dims = _normalize_dimensions(clip.get("dimensions"))
            terms.append(clip.get("summary"))
            for key in ("subject", "action", "scene", "mood"):
                terms.append(dims.get(key))
            orient = str(clip.get("orientation") or "").strip().lower()
            if orient in _ORIENTATION_ZH:
                terms.extend([_ORIENTATION_ZH[orient], orient])
            elif orient:
                terms.append(orient)
        kw = _dedupe_keywords(terms)
        if kw:
            return kw

    # Level 3: let Prod extract automatically.
    return None


def _build_batch_upsert_clip(
    clip: dict[str, Any],
    *,
    prod_clip_id: str,
    prod_media_id: str,
    prod_media_name: str,
) -> dict[str, Any]:
    status = _normalize_clip_status(clip.get("status"))
    raw_group = str(clip.get("group_id") or "").strip() or None
    reason = str(clip.get("reason") or "").strip() or None
    transcript = str(clip.get("transcript") or "").strip() or None
    orientation = str(clip.get("orientation") or "").strip() or None
    duration = clip.get("video_duration_sec")

    return {
        "id": prod_clip_id,
        "media_id": prod_media_id,
        "media_name": prod_media_name,
        "start_sec": float(clip.get("start_sec") or 0.0),
        "end_sec": float(clip.get("end_sec") or 0.0),
        "cover_sec": float(clip.get("cover_sec") or 0.0),
        "roles": _normalize_roles(clip.get("roles")),
        "summary": str(clip.get("summary") or "").strip(),
        "limits": [str(x).strip() for x in (clip.get("limits") or []) if str(x).strip()],
        "vertical_crop": _normalize_vertical_crop(clip.get("vertical_crop")),
        "dimensions": _normalize_dimensions(clip.get("dimensions")),
        "group_id": None if status == "EXCLUDED" else raw_group,
        "status": status,
        "reason": reason,
        "transcript": transcript,
        "video_duration_sec": float(duration) if duration is not None else None,
        "orientation": orientation,
    }


def _safe_video_filename(name: str, video_format: str) -> str:
    raw = str(name or "").replace("\\", "/").split("/")[-1].strip()
    suffix = VIDEO_FORMAT_SUFFIX.get(video_format, ".mp4")
    stem = Path(raw).stem.strip() if raw else ""
    stem = "".join(ch for ch in stem if ch.isprintable()).strip(" .") or "video"
    return f"{stem[:200]}{suffix}"


def plan_videos(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    uat_client: httpx.Client,
    prod_client: httpx.Client,
) -> dict[str, Any]:
    module_cfg = spec.modules["videos"]
    uat_videos = gw.search_media_library(
        uat_client, spec.uat_merchant_id, media_type="VIDEO", label="UAT", prefix="uat"
    )
    prod_videos = gw.search_media_library(
        prod_client, spec.prod_merchant_id, media_type="VIDEO", label="Prod", prefix="prod"
    )
    uat_clips, clip_status_counts = gw.search_video_clips(
        uat_client, spec.uat_merchant_id, label="UAT", prefix="uat", status=None
    )

    clips_by_media: dict[str, list[dict[str, Any]]] = {}
    for clip in uat_clips:
        mid = str(clip.get("media_id") or "").strip()
        if mid:
            clips_by_media.setdefault(mid, []).append(clip)
    for clip_list in clips_by_media.values():
        clip_list.sort(key=lambda c: (float(c.get("start_sec") or 0.0), str(c.get("id") or "")))

    uat_by_id: dict[str, dict[str, Any]] = {
        str(v.get("id") or "").strip(): v for v in uat_videos if v.get("id")
    }
    ordered_videos: list[dict[str, Any]] = _video_order(uat_videos)

    # Orphan video fallback: videos referenced by clips but absent from media-library search.
    orphan_ids = [mid for mid in clips_by_media.keys() if mid not in uat_by_id]
    for orphan_id in orphan_ids:
        fetched = gw.get_media_library_item(
            uat_client, spec.uat_merchant_id, orphan_id, label="UAT", prefix="uat"
        )
        if fetched and str(fetched.get("url") or "").strip():
            uat_by_id[orphan_id] = fetched
            ordered_videos.append(fetched)
        else:
            sample = clips_by_media[orphan_id][0]
            media_url = str(sample.get("media_url") or "").strip()
            if media_url:
                synthetic = {
                    "id": orphan_id,
                    "name": str(sample.get("media_name") or f"{orphan_id}.mp4"),
                    "url": media_url,
                    "preview_video_url": str(sample.get("preview_video_url") or "").strip(),
                    "thumbnail_image_url": str(sample.get("media_thumbnail_url") or "").strip(),
                    "media_library_type": "VIDEO",
                    "media_library_format": "MP4",
                    "tags": [],
                    "key": "",
                }
                uat_by_id[orphan_id] = synthetic
                ordered_videos.append(synthetic)

    prod_ids = {str(v.get("id") or "").strip() for v in prod_videos}
    video_ledger = ledger.load_asset_ledger(db, spec.scope, "video")
    selected_filter = (spec.selected_items or {}).get("videos")

    counters: dict[str, int] = {
        "uat_total": len(ordered_videos),
        "prod_total": len(prod_videos),
        "uat_clips_total": len(uat_clips),
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "uploaded": 0,
        "clips_refreshed": 0,
        "clips_synced": 0,
        "cloud_copy_count": 0,
        "local_stream_count": 0,
        "failed": 0,
        "done": 0,
    }
    items: list[dict[str, Any]] = []

    for raw in ordered_videos:
        source_id = str(raw["id"]).strip()
        if selected_filter is not None and source_id not in selected_filter:
            continue
        name = str(raw.get("name") or "").strip()
        vfmt = _video_format(raw)
        tags = _clean_tags(raw)
        v_clips = clips_by_media.get(source_id) or []
        fingerprint = compute_clips_fingerprint(v_clips)
        preview_url = str(raw.get("preview_video_url") or "").strip()

        entry = video_ledger.get(source_id) or {}
        stage = str(entry.get("stage") or "pending")
        prod_id = str(entry.get("prod_id") or "").strip()
        prev_fp = str(entry.get("clips_fingerprint") or "")

        status = "planned"
        reason = ""
        if not spec.force and stage == "completed" and prod_id and prod_id in prod_ids:
            if (
                module_cfg.get("sync_clips", True)
                and module_cfg.get("refresh_changed_clips", True)
                and len(v_clips) > 0
                and fingerprint != prev_fp
            ):
                status = "planned_clips_refresh"
                reason = f"切片已变更（共 {len(v_clips)} 条），跳过视频重传仅刷新切片"
            else:
                status = "skipped_ledger"
                reason = "视频与切片均已同步且无变更"
        elif not spec.force and stage == "media_uploaded" and prod_id and prod_id in prod_ids:
            if module_cfg.get("sync_clips", True) and len(v_clips) > 0:
                status = "planned_resume_clips"
                reason = f"断点续传：视频已传，仅补传 {len(v_clips)} 条切片"
            else:
                status = "skipped_ledger"
                reason = "视频已上传（无待补传切片）"
        elif (
            not spec.force
            and stage in {"completed", "media_uploaded"}
            and prod_id
            and prod_id not in prod_ids
        ):
            if spec.reupload_deleted:
                status = "planned"
                reason = "Prod 已删除，按设置重新补传视频与切片"
                prod_id = ""
            else:
                status = "skipped_target_deleted"
                reason = "台账已同步但 Prod 已删除（未开启补传）"
        elif stage == "preview_uploaded" and entry.get("prod_preview_key"):
            status = "planned"
            reason = "断点续传：预览版已传，继续上传主视频与切片"

        if status == "planned":
            counters["planned"] += 1
        elif status in {"planned_clips_refresh", "planned_resume_clips"}:
            counters["pending_refresh"] += 1
        elif status in counters:
            counters[status] += 1

        items.append(
            {
                "module": "videos",
                "source_id": source_id,
                "source_key": str(raw.get("key") or "").strip(),
                "name": name,
                "format": vfmt,
                "tags": tags,
                "has_preview": bool(preview_url),
                "clips_count": len(v_clips),
                "video_length": raw.get("video_length"),
                "size": str(raw.get("size") or ""),
                "thumbnail_url": str(raw.get("thumbnail_image_url") or ""),
                "status": status,
                "prod_media_id": prod_id or None,
                "reason": reason,
                "error": None,
                "_url": str(raw.get("url") or "").strip(),
                "_preview_url": preview_url,
                "_clips": v_clips,
                "_clips_fingerprint": fingerprint,
                "_ledger": entry,
            }
        )

    warnings: list[str] = []
    if len(uat_clips) > 0:
        warnings.append(
            f"共 {len(uat_clips)} 条 16 维切片（通过 {clip_status_counts.get('approved', 0)} / "
            f"待审 {clip_status_counts.get('review_needed', 0)} / 排除 {clip_status_counts.get('excluded', 0)}）"
        )
    if module_cfg.get("prefer_cloud_copy", True):
        warnings.append("优先 Azure 云端直拉（零本机视频流量），失败自动无缝降级本机流式分块")
    else:
        warnings.append("本机流式分块模式：同一时刻仅占单条视频临时空间并立即清理")

    return {
        "module": "videos",
        "counters": counters,
        "warnings": warnings,
        "clip_status_counts": clip_status_counts,
        "items": [ledger.strip_internal(item) for item in items],
        "_items": items,
    }


def _sync_video_clips_stage3(
    db,
    spec: MigrationSpec,
    *,
    job_id: str,
    item: dict[str, Any],
    prod_client: httpx.Client,
    prod_media_id: str,
    prod_media_name: str,
    existing_clip_map: dict[str, str],
    on_progress: Callable[[str, int, str], None],
    cancel_check: Callable[[], bool],
) -> tuple[int, dict[str, str]]:
    uat_clips: list[dict[str, Any]] = item.get("_clips") or []
    clip_id_map = dict(existing_clip_map)
    if not uat_clips:
        return 0, clip_id_map

    payload_clips: list[dict[str, Any]] = []
    for clip in uat_clips:
        uat_cid = str(clip.get("id") or "").strip()
        if not uat_cid:
            continue
        prod_cid = _deterministic_clip_id(spec, uat_cid, clip_id_map)
        clip_id_map[uat_cid] = prod_cid
        payload_clips.append(
            _build_batch_upsert_clip(
                clip,
                prod_clip_id=prod_cid,
                prod_media_id=prod_media_id,
                prod_media_name=prod_media_name,
            )
        )

    total = len(payload_clips)
    synced = 0
    for offset in range(0, total, CLIP_BATCH_SIZE):
        if cancel_check():
            raise MediaMigrationError("sync_cancelled", "同步已取消", 499)
        batch = payload_clips[offset : offset + CLIP_BATCH_SIZE]
        pct = 90 + int(round(((offset + len(batch)) / max(1, total)) * 9))
        on_progress(item["name"], pct, f"写入 16 维切片 {offset + len(batch)}/{total}")
        gw.batch_upsert_video_clips(prod_client, spec.prod_merchant_id, batch)
        synced += len(batch)

    return synced, clip_id_map


def run_videos(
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
    module_cfg = spec.modules["videos"]
    items: list[dict[str, Any]] = plan_result["_items"]
    counters = plan_result["counters"]
    limit = int(module_cfg.get("limit") or 0)
    prefer_cloud_copy = bool(module_cfg.get("prefer_cloud_copy", spec.prefer_cloud_copy))
    sync_clips = bool(module_cfg.get("sync_clips", True))

    seq_by_id: dict[str, int] = {}
    for seq, item in enumerate(items, start=1):
        seq_by_id[item["source_id"]] = seq
        ledger.upsert_job_item(db, job_id, "videos", seq, item)
        if item["status"] == "skipped_target_deleted":
            emit_log(
                level="info",
                module="videos",
                action="skip_deleted",
                source_id=item["source_id"],
                name=item["name"],
                status="skipped",
                detail=item["reason"],
            )

    actionable = [
        item
        for item in items
        if item["status"] in {"planned", "planned_clips_refresh", "planned_resume_clips"}
    ]
    if limit > 0:
        actionable = actionable[:limit]
    counters["planned"] = sum(1 for i in actionable if i["status"] == "planned")
    counters["pending_refresh"] = sum(
        1 for i in actionable if i["status"] in {"planned_clips_refresh", "planned_resume_clips"}
    )

    fatal: MediaMigrationError | None = None

    for idx, item in enumerate(actionable, start=1):
        if cancel_check():
            break

        started = time.perf_counter()
        source_id = item["source_id"]
        name = item["name"]
        vfmt = item["format"] or "MP4"
        mime = VIDEO_FORMAT_MIME.get(vfmt, "video/mp4")
        suffix = VIDEO_FORMAT_SUFFIX.get(vfmt, ".mp4")
        filename = _safe_video_filename(name, vfmt)
        entry: dict[str, Any] = dict(item.get("_ledger") or {})
        clips_fp = str(item.get("_clips_fingerprint") or "")
        clip_id_map: dict[str, str] = dict(entry.get("clip_id_map") or {})
        initial_status = item["status"]

        def _warn_cb(msg: str, _sid=source_id, _name=name) -> None:
            emit_log(
                level="warn",
                module="videos",
                action="transfer_fallback",
                source_id=_sid,
                name=_name,
                status="progress",
                detail=msg,
            )

        try:
            # --- Fast path: clips refresh / resume Stage 3 only ---
            if initial_status in {"planned_clips_refresh", "planned_resume_clips"}:
                prod_media_id = str(item.get("prod_media_id") or entry.get("prod_id") or "").strip()
                prod_media_name = str(entry.get("prod_name") or filename).strip()
                on_progress(name, 85, f"跳过视频传输，刷新切片 ({idx}/{len(actionable)})")
                synced_count, clip_id_map = _sync_video_clips_stage3(
                    db,
                    spec,
                    job_id=job_id,
                    item=item,
                    prod_client=prod_client,
                    prod_media_id=prod_media_id,
                    prod_media_name=prod_media_name,
                    existing_clip_map=clip_id_map,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                )
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="video",
                    source_id=source_id,
                    fields={
                        "name": name,
                        "status": "uploaded",
                        "stage": "completed",
                        "prod_id": prod_media_id,
                        "prod_name": prod_media_name,
                        "clips_total": len(item.get("_clips") or []),
                        "clips_synced": synced_count,
                        "clip_id_map": clip_id_map,
                        "clips_fingerprint": clips_fp,
                        "error": None,
                        "last_job_id": job_id,
                    },
                )
                item["status"] = "clips_refreshed"
                item["prod_media_id"] = prod_media_id
                item["reason"] = f"仅刷新 {synced_count} 条切片（跳过视频重传）"
                item["error"] = None
                counters["clips_refreshed"] += 1
                counters["clips_synced"] += synced_count
                counters["done"] += 1
                elapsed_ms = int((time.perf_counter() - started) * 1000)
                emit_log(
                    level="info",
                    module="videos",
                    action="clips_refreshed",
                    source_id=source_id,
                    name=name,
                    status="ok",
                    duration_ms=elapsed_ms,
                    detail=f"跳过大视频传输，刷新 {synced_count} 条 16 维切片",
                    prod_id=prod_media_id,
                )
                ledger.upsert_job_item(db, job_id, "videos", seq_by_id[source_id], item)
                continue

            # --- Stage 1: Preview video (optional, NEVER call complete-upload!) ---
            preview_url = str(item.get("_preview_url") or "").strip()
            discard_preview = spec.force or (
                spec.reupload_deleted and entry.get("stage") in {"completed", "media_uploaded"}
            )
            prod_preview_key = (
                "" if discard_preview else str(entry.get("prod_preview_key") or "").strip()
            )
            if preview_url and not prod_preview_key:
                on_progress(name, 5, f"上传预览版 ({idx}/{len(actionable)})")
                short_id = re.sub(r"[^a-zA-Z0-9]", "", source_id)[:8] or "vid"
                preview_filename = f"preview_{short_id}.mp4"
                init_p = gw.initiate_large_file_upload(
                    prod_client,
                    spec.prod_merchant_id,
                    filename=preview_filename,
                    media_format="MP4",
                )

                def _renew_preview() -> tuple[str, str, Any]:
                    fresh = gw.initiate_large_file_upload(
                        prod_client,
                        spec.prod_merchant_id,
                        filename=preview_filename,
                        media_format="MP4",
                    )
                    return (
                        fresh["upload_reference"],
                        fresh["upload_url"],
                        az.parse_expires_at(fresh.get("expires_at")),
                    )

                p_res = az.transfer_remote_to_azure(
                    clean_client,
                    settings,
                    source_url=preview_url,
                    upload_reference=init_p["upload_reference"],
                    upload_url=init_p["upload_url"],
                    content_type="video/mp4",
                    expires_at=init_p.get("expires_at"),
                    prefer_cloud_copy=prefer_cloud_copy,
                    short_prefix="p",
                    short_id=source_id,
                    suffix=".mp4",
                    renew_sas=_renew_preview,
                    on_progress=lambda pct, step: on_progress(name, min(20, int(pct * 0.2)), f"预览版：{step}"),
                    on_warn=_warn_cb,
                    cancel_check=cancel_check,
                )
                prod_preview_key = p_res.upload_reference
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="video",
                    source_id=source_id,
                    fields={
                        "name": name,
                        "source_key": item.get("source_key") or "",
                        "status": "partial",
                        "stage": "preview_uploaded",
                        "prod_preview_key": prod_preview_key,
                        "error": None,
                        "last_job_id": job_id,
                    },
                )

            # --- Stage 2: Main original-quality video ---
            on_progress(name, 22, f"初始化主视频上传 ({idx}/{len(actionable)})")
            init_main = gw.initiate_large_file_upload(
                prod_client,
                spec.prod_merchant_id,
                filename=filename,
                media_format=vfmt,
            )

            def _renew_main() -> tuple[str, str, Any]:
                fresh = gw.initiate_large_file_upload(
                    prod_client,
                    spec.prod_merchant_id,
                    filename=filename,
                    media_format=vfmt,
                )
                return (
                    fresh["upload_reference"],
                    fresh["upload_url"],
                    az.parse_expires_at(fresh.get("expires_at")),
                )

            main_res = az.transfer_remote_to_azure(
                clean_client,
                settings,
                source_url=str(item.get("_url") or ""),
                upload_reference=init_main["upload_reference"],
                upload_url=init_main["upload_url"],
                content_type=mime,
                expires_at=init_main.get("expires_at"),
                prefer_cloud_copy=prefer_cloud_copy,
                short_prefix="v",
                short_id=source_id,
                suffix=suffix,
                renew_sas=_renew_main,
                on_progress=lambda pct, step: on_progress(
                    name, 22 + int(round(pct * 0.63)), f"主视频：{step}"
                ),
                on_warn=_warn_cb,
                cancel_check=cancel_check,
            )
            if main_res.mode == "cloud_copy":
                counters["cloud_copy_count"] += 1
            else:
                counters["local_stream_count"] += 1

            on_progress(name, 87, "注册主视频并提取封面/时长")
            keywords = resolve_video_keywords(db, item, item.get("_clips") or [])
            media = gw.complete_large_file_upload(
                prod_client,
                spec.prod_merchant_id,
                upload_reference=main_res.upload_reference,
                filename=filename,
                tags=item.get("tags") or [],
                keywords=keywords,
                preview_video_key=prod_preview_key or None,
            )
            prod_media_id = str(media.get("id") or "").strip()
            prod_media_key = str(media.get("key") or main_res.upload_reference).strip()
            prod_media_name = str(media.get("name") or filename).strip()

            ledger.record_asset_item(
                db,
                spec.scope,
                asset_type="video",
                source_id=source_id,
                fields={
                    "name": name,
                    "source_key": item.get("source_key") or "",
                    "source_sha256": main_res.sha256 or "",
                    "status": "partial" if (sync_clips and item.get("_clips")) else "uploaded",
                    "stage": "media_uploaded" if (sync_clips and item.get("_clips")) else "completed",
                    "prod_id": prod_media_id,
                    "prod_key": prod_media_key,
                    "prod_name": prod_media_name,
                    "prod_preview_key": prod_preview_key or None,
                    "bytes": main_res.size_bytes,
                    "transfer_mode": main_res.mode,
                    "clips_total": len(item.get("_clips") or []),
                    "clips_synced": 0,
                    "clips_fingerprint": "",
                    "error": None,
                    "last_job_id": job_id,
                },
            )

            # --- Stage 3: 16D Video Clips batch-upsert ---
            synced_clips = 0
            if sync_clips and item.get("_clips"):
                synced_clips, clip_id_map = _sync_video_clips_stage3(
                    db,
                    spec,
                    job_id=job_id,
                    item=item,
                    prod_client=prod_client,
                    prod_media_id=prod_media_id,
                    prod_media_name=prod_media_name,
                    existing_clip_map=clip_id_map,
                    on_progress=on_progress,
                    cancel_check=cancel_check,
                )
                ledger.record_asset_item(
                    db,
                    spec.scope,
                    asset_type="video",
                    source_id=source_id,
                    fields={
                        "status": "uploaded",
                        "stage": "completed",
                        "clips_total": len(item.get("_clips") or []),
                        "clips_synced": synced_clips,
                        "clip_id_map": clip_id_map,
                        "clips_fingerprint": clips_fp,
                        "error": None,
                        "last_job_id": job_id,
                    },
                )

            item["status"] = "uploaded"
            item["prod_media_id"] = prod_media_id
            item["transfer_mode"] = main_res.mode
            item["clips_synced"] = synced_clips
            item["error"] = None
            preview_note = "+ 预览版 " if prod_preview_key else ""
            clip_note = f"+ {synced_clips} 条切片" if synced_clips else ""
            item["reason"] = f"mode={main_res.mode} {preview_note}{clip_note}".strip()
            counters["uploaded"] += 1
            counters["clips_synced"] += synced_clips
            counters["done"] += 1

            elapsed_ms = int((time.perf_counter() - started) * 1000)
            size_note = f"{main_res.size_bytes / 1_048_576:.1f} MB, " if main_res.size_bytes else ""
            log_mode = "cloud_copy" if main_res.mode == "cloud_copy" else "local_fallback"
            emit_log(
                level="info",
                module="videos",
                action="upload_video",
                source_id=source_id,
                name=name,
                status="ok",
                duration_ms=elapsed_ms,
                detail=f"mode={log_mode} ({size_note}{preview_note}{clip_note})".replace(", )", ")"),
                prod_id=prod_media_id,
                mode=log_mode,
                size_bytes=main_res.size_bytes or None,
            )
        except MediaMigrationError as exc:
            if exc.code == "sync_cancelled":
                break
            item["status"] = "failed"
            item["error"] = exc.message
            counters["failed"] += 1
            counters["done"] += 1
            ledger.record_asset_item(
                db,
                spec.scope,
                asset_type="video",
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
                module="videos",
                action="upload_video",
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
                asset_type="video",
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
                module="videos",
                action="upload_video",
                source_id=source_id,
                name=name,
                status="failed",
                detail=msg,
            )
        finally:
            ledger.upsert_job_item(db, job_id, "videos", seq_by_id[source_id], item)

        if fatal is not None:
            break

    if fatal is not None:
        raise fatal

    return {"counters": counters}
