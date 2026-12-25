from __future__ import annotations

import math
import re
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any
from urllib.parse import quote

from app.services.object_store import ObjectStoreError

BATCH_COLLECTION = "video_review_batches"
VERSION_COLLECTION = "video_review_versions"
FEEDBACK_COLLECTION = "video_review_feedback"

ALLOWED_BATCH_STATUSES = frozenset({"open", "approved", "archived"})
ALLOWED_FEEDBACK_SCOPES = frozenset({"this_video", "long_term_rule"})
ALLOWED_FEEDBACK_STATUSES = frozenset({"open", "resolved", "wontfix"})
ALLOWED_VIDEO_EXTENSIONS = frozenset({".mp4", ".mov", ".m4v", ".webm"})
MAX_FEEDBACK_SEGMENTS = 1
SLUG_RE = re.compile(r"^[a-z0-9][a-z0-9_-]{0,79}$")
ITEM_ID_RE = re.compile(r"^[a-zA-Z0-9][a-zA-Z0-9_-]{0,79}$")


class VideoReviewError(Exception):
    def __init__(self, status_code: int, code: str, message: str) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.code = code
        self.message = message


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(value: Any) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime):
        if value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        return value.isoformat()
    return str(value)


def _normalize_slug(raw: str) -> str:
    slug = str(raw or "").strip().lower()
    if not SLUG_RE.match(slug):
        raise VideoReviewError(
            400,
            "invalid_slug",
            "批次 slug 仅支持小写字母、数字、连字符和下划线（1-80 位）",
        )
    return slug


def _normalize_item_id(raw: str) -> str:
    item_id = str(raw or "").strip()
    if not ITEM_ID_RE.match(item_id):
        raise VideoReviewError(
            400,
            "invalid_item_id",
            "视频条目 item_id 仅支持字母、数字、连字符和下划线（1-80 位）",
        )
    return item_id


def _normalize_tags(raw: Any) -> list[str]:
    if not raw:
        return []
    result: list[str] = []
    seen: set[str] = set()
    for value in raw:
        text = str(value or "").strip()[:32]
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result[:12]


def _serialize_item(item: dict[str, Any]) -> dict[str, Any]:
    return {
        "item_id": str(item.get("item_id") or ""),
        "order": int(item.get("order") or 0),
        "title": str(item.get("title") or ""),
        "subtitle": str(item.get("subtitle") or ""),
        "platform": str(item.get("platform") or ""),
        "template_tag": str(item.get("template_tag") or ""),
        "script_text": str(item.get("script_text") or ""),
        "storyboard_text": str(item.get("storyboard_text") or ""),
        "qa_summary": item.get("qa_summary"),
        "current_version_id": item.get("current_version_id") or None,
    }


def _serialize_version(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": str(doc["_id"]),
        "batch_id": str(doc["batch_id"]),
        "item_id": str(doc["item_id"]),
        "version": int(doc["version"]),
        "label": str(doc.get("label") or f"v{doc['version']}"),
        "object_key": str(doc.get("object_key") or ""),
        "video_url": str(doc.get("video_url") or ""),
        "preview_object_key": doc.get("preview_object_key") or None,
        "preview_video_url": doc.get("preview_video_url") or None,
        "preview_size_bytes": (
            int(doc["preview_size_bytes"])
            if doc.get("preview_size_bytes") is not None
            else None
        ),
        "no_bgm_object_key": doc.get("no_bgm_object_key") or None,
        "no_bgm_url": doc.get("no_bgm_url") or None,
        "size_bytes": int(doc.get("size_bytes") or 0),
        "duration_sec": float(doc["duration_sec"]) if doc.get("duration_sec") is not None else None,
        "width": int(doc["width"]) if doc.get("width") is not None else None,
        "height": int(doc["height"]) if doc.get("height") is not None else None,
        "sha256": str(doc.get("sha256") or ""),
        "change_note": str(doc.get("change_note") or ""),
        "script_snapshot": str(doc.get("script_snapshot") or ""),
        "storyboard_snapshot": str(doc.get("storyboard_snapshot") or ""),
        "qa_snapshot": doc.get("qa_snapshot"),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at") or doc.get("created_at")),
    }


def _format_timecode(seconds: float) -> str:
    safe = max(0.0, float(seconds))
    total_tenths = int(round(safe * 10))
    mins = total_tenths // 600
    secs = (total_tenths % 600) // 10
    tenths = total_tenths % 10
    return f"{mins:02d}:{secs:02d}.{tenths}"


def _format_segment_label(start_sec: float, end_sec: float | None) -> str:
    if end_sec is not None and end_sec > start_sec:
        return f"{_format_timecode(start_sec)} - {_format_timecode(end_sec)}"
    return _format_timecode(start_sec)


def _normalize_single_segment_value(
    raw_start: Any,
    raw_end: Any,
    duration_sec: float | None = None,
    *,
    strict_range: bool = True,
) -> dict[str, float | None]:
    try:
        start_val = float(raw_start)
    except (TypeError, ValueError) as exc:
        raise VideoReviewError(400, "invalid_time_range", "时间点格式无效") from exc
    if not math.isfinite(start_val) or start_val < 0:
        raise VideoReviewError(400, "invalid_time_range", "开始时间不能小于 0")
    start_sec = round(start_val, 1)

    end_sec: float | None = None
    if raw_end is not None:
        try:
            end_val = float(raw_end)
        except (TypeError, ValueError) as exc:
            raise VideoReviewError(400, "invalid_time_range", "结束时间格式无效") from exc
        if not math.isfinite(end_val) or end_val < 0:
            raise VideoReviewError(400, "invalid_time_range", "结束时间不能小于 0")
        if end_val <= start_val and strict_range:
            raise VideoReviewError(400, "invalid_time_range", "区间结束时间必须大于开始时间")
        end_sec = round(end_val, 1)
        if end_sec == start_sec:
            if strict_range:
                raise VideoReviewError(400, "invalid_time_range", "区间结束时间必须大于开始时间")
            end_sec = None
        elif end_sec < start_sec:
            raise VideoReviewError(400, "invalid_time_range", "区间结束时间必须大于开始时间")

    if duration_sec is not None and duration_sec > 0:
        max_dur = round(float(duration_sec), 1)
        if start_sec > max_dur + 0.2:
            raise VideoReviewError(
                400,
                "invalid_time_range",
                f"时间点不能超过视频时长（{_format_timecode(max_dur)}）",
            )
        if start_sec > max_dur:
            start_sec = max_dur
        if end_sec is not None:
            if end_sec > max_dur + 0.2:
                raise VideoReviewError(
                    400,
                    "invalid_time_range",
                    f"区间结束时间不能超过视频时长（{_format_timecode(max_dur)}）",
                )
            if end_sec > max_dur:
                end_sec = max_dur
            if end_sec <= start_sec:
                if strict_range:
                    raise VideoReviewError(400, "invalid_time_range", "区间结束时间必须大于开始时间")
                end_sec = None

    return {"start_sec": start_sec, "end_sec": end_sec}


def _segment_sort_key(seg: dict[str, float | None]) -> tuple[float, int, float]:
    end_sec = seg.get("end_sec")
    return (
        float(seg.get("start_sec") or 0.0),
        0 if end_sec is None else 1,
        float(end_sec) if end_sec is not None else 0.0,
    )


def _validate_segments(
    raw_segments: list[Any],
    duration_sec: float | None = None,
    *,
    allow_empty: bool = False,
) -> list[dict[str, float | None]]:
    if len(raw_segments) == 0:
        if allow_empty:
            return []
        raise VideoReviewError(400, "invalid_time_range", "至少需要 1 个时间点或时间区间")
    if len(raw_segments) > MAX_FEEDBACK_SEGMENTS:
        raise VideoReviewError(
            400,
            "too_many_segments",
            "一条评论只能选择全篇、单个时间点或单个时间区间",
        )
    normalized: list[dict[str, float | None]] = []
    for raw in raw_segments:
        if not isinstance(raw, dict):
            raise VideoReviewError(400, "invalid_time_range", "时间段格式无效")
        if "start_sec" not in raw or raw.get("start_sec") is None:
            raise VideoReviewError(400, "invalid_time_range", "时间段缺少 start_sec")
        normalized.append(
            _normalize_single_segment_value(
                raw.get("start_sec"),
                raw.get("end_sec"),
                duration_sec,
                strict_range=True,
            )
        )
    normalized.sort(key=_segment_sort_key)
    return normalized


def collapse_legacy_segments(
    segments: list[dict[str, float | None]],
) -> list[dict[str, float | None]]:
    """Normalize legacy multi-segment records into a single anchor (range-first)."""
    if len(segments) <= 1:
        return [
            {
                "start_sec": max(0.0, round(float(seg.get("start_sec") or 0.0), 1)),
                "end_sec": (
                    round(float(seg["end_sec"]), 1)
                    if seg.get("end_sec") is not None
                    and round(float(seg["end_sec"]), 1)
                    > max(0.0, round(float(seg.get("start_sec") or 0.0), 1))
                    else None
                ),
            }
            for seg in segments
        ]

    sanitized: list[dict[str, float | None]] = []
    for seg in segments:
        start_sec = max(0.0, round(float(seg.get("start_sec") or 0.0), 1))
        raw_end = seg.get("end_sec")
        end_sec: float | None = None
        if raw_end is not None:
            candidate = round(float(raw_end), 1)
            if candidate > start_sec:
                end_sec = candidate
        sanitized.append({"start_sec": start_sec, "end_sec": end_sec})

    ranges = [
        seg for seg in sanitized if seg["end_sec"] is not None and seg["end_sec"] > seg["start_sec"]
    ]
    if len(ranges) == 1:
        return [{"start_sec": ranges[0]["start_sec"], "end_sec": ranges[0]["end_sec"]}]
    if len(ranges) > 1:
        return [
            {
                "start_sec": min(float(r["start_sec"] or 0.0) for r in ranges),
                "end_sec": max(float(r["end_sec"] or 0.0) for r in ranges),
            }
        ]

    starts = [float(seg["start_sec"] or 0.0) for seg in sanitized]
    min_start = min(starts)
    max_start = max(starts)
    if max_start > min_start:
        return [{"start_sec": min_start, "end_sec": max_start}]
    return [{"start_sec": min_start, "end_sec": None}]


def _normalize_persisted_segments(doc: dict[str, Any]) -> list[dict[str, float | None]]:
    raw_segments = doc.get("segments")
    if isinstance(raw_segments, list) and len(raw_segments) > 0:
        parsed: list[dict[str, float | None]] = []
        for entry in raw_segments:
            if not isinstance(entry, dict):
                continue
            raw_start = entry.get("start_sec")
            if raw_start is None:
                continue
            try:
                start_sec = max(0.0, round(float(raw_start), 1))
            except (TypeError, ValueError):
                continue
            raw_end = entry.get("end_sec")
            end_sec: float | None = None
            if raw_end is not None:
                try:
                    candidate = round(float(raw_end), 1)
                    if candidate > start_sec:
                        end_sec = candidate
                except (TypeError, ValueError):
                    end_sec = None
            parsed.append({"start_sec": start_sec, "end_sec": end_sec})
        if parsed:
            parsed.sort(key=_segment_sort_key)
            return collapse_legacy_segments(parsed)

    raw_ts = doc.get("timestamp_sec")
    if raw_ts is None:
        return []
    timestamp_sec = max(0.0, round(float(raw_ts), 1))
    raw_end = doc.get("end_sec")
    end_sec = None
    if raw_end is not None:
        try:
            candidate = round(float(raw_end), 1)
            if candidate > timestamp_sec:
                end_sec = candidate
        except (TypeError, ValueError):
            end_sec = None
    return [{"start_sec": timestamp_sec, "end_sec": end_sec}]


def _validate_end_sec(
    timestamp_sec: float,
    raw_end: Any,
    duration_sec: float | None = None,
) -> float | None:
    if raw_end is None:
        return None
    end_sec = round(float(raw_end), 1)
    if end_sec == timestamp_sec:
        return None
    if end_sec < timestamp_sec:
        raise VideoReviewError(400, "invalid_time_range", "区间结束时间必须大于开始时间")
    if duration_sec is not None and duration_sec > 0:
        max_dur = round(float(duration_sec), 1)
        if end_sec > max_dur + 0.2:
            raise VideoReviewError(
                400,
                "invalid_time_range",
                f"区间结束时间不能超过视频时长（{_format_timecode(max_dur)}）",
            )
        if end_sec > max_dur:
            end_sec = max_dur
            if end_sec <= timestamp_sec:
                return None
    return end_sec


def _feedback_time_sort_key(fb: dict[str, Any]) -> tuple[int, float, str]:
    ts = fb.get("timestamp_sec")
    is_overall = bool(fb.get("is_overall")) or ts is None
    return (
        0 if is_overall else 1,
        0.0 if is_overall else float(ts),
        str(fb.get("created_at") or ""),
    )


def _serialize_feedback(doc: dict[str, Any]) -> dict[str, Any]:
    segments = _normalize_persisted_segments(doc)
    is_overall = len(segments) == 0
    if is_overall:
        timestamp_sec: float | None = None
        end_sec: float | None = None
        is_range = False
        segment_count = 0
        is_multi_segment = False
        timecode_labels: list[str] = []
        timecode_label = "全篇"
    else:
        timestamp_sec = float(segments[0]["start_sec"] or 0.0)
        end_sec = segments[0]["end_sec"]
        is_range = any(seg["end_sec"] is not None for seg in segments)
        segment_count = len(segments)
        is_multi_segment = segment_count > 1
        timecode_labels = [
            _format_segment_label(float(seg["start_sec"] or 0.0), seg["end_sec"])
            for seg in segments
        ]
        timecode_label = " / ".join(timecode_labels)
    author_id = str(doc.get("author_id") or "").strip() or "anonymous"
    author_is_authenticated = bool(
        doc["author_is_authenticated"]
        if "author_is_authenticated" in doc and doc.get("author_is_authenticated") is not None
        else (author_id != "anonymous")
    )
    return {
        "id": str(doc["_id"]),
        "batch_id": str(doc["batch_id"]),
        "item_id": str(doc["item_id"]),
        "version_id": str(doc.get("version_id") or ""),
        "version": int(doc.get("version") or 1),
        "timestamp_sec": timestamp_sec,
        "end_sec": end_sec,
        "is_overall": is_overall,
        "is_range": is_range,
        "segments": segments,
        "segment_count": segment_count,
        "is_multi_segment": is_multi_segment,
        "timecode_labels": timecode_labels,
        "timecode_label": timecode_label,
        "author_id": author_id,
        "author_name": str(doc.get("author_name") or "匿名同事"),
        "author_is_authenticated": author_is_authenticated,
        "category_tags": list(doc.get("category_tags") or []),
        "scope": str(doc.get("scope") or "this_video"),
        "comment": str(doc.get("comment") or ""),
        "status": str(doc.get("status") or "open"),
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at") or doc.get("created_at")),
    }


def _find_batch(db: Any, batch_ref: str) -> dict[str, Any]:
    ref = str(batch_ref or "").strip()
    if not ref:
        raise VideoReviewError(404, "batch_not_found", "未找到审片批次")
    doc = db[BATCH_COLLECTION].find_one({"_id": ref})
    if doc is None:
        doc = db[BATCH_COLLECTION].find_one({"slug": ref.lower()})
    if doc is None:
        raise VideoReviewError(404, "batch_not_found", f"未找到审片批次：{ref}")
    return doc


def _merge_items(
    existing_items: list[dict[str, Any]],
    incoming_items: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    by_id: dict[str, dict[str, Any]] = {
        str(item["item_id"]): dict(item) for item in existing_items if item.get("item_id")
    }
    ordered: list[dict[str, Any]] = []
    seen: set[str] = set()
    for idx, raw in enumerate(incoming_items, start=1):
        item_id = _normalize_item_id(str(raw.get("item_id") or ""))
        if item_id in seen:
            raise VideoReviewError(400, "duplicate_item_id", f"重复的视频条目：{item_id}")
        seen.add(item_id)
        prev = by_id.get(item_id, {})
        current_version_id = raw.get("current_version_id")
        if current_version_id is None:
            current_version_id = prev.get("current_version_id")
        ordered.append(
            {
                "item_id": item_id,
                "order": int(raw.get("order") if raw.get("order") is not None else idx),
                "title": str(raw.get("title") or prev.get("title") or item_id).strip(),
                "subtitle": str(
                    raw.get("subtitle") if raw.get("subtitle") is not None else prev.get("subtitle") or ""
                ).strip(),
                "platform": str(
                    raw.get("platform") if raw.get("platform") is not None else prev.get("platform") or ""
                ).strip(),
                "template_tag": str(
                    raw.get("template_tag")
                    if raw.get("template_tag") is not None
                    else prev.get("template_tag") or ""
                ).strip(),
                "script_text": str(
                    raw.get("script_text")
                    if raw.get("script_text") is not None
                    else prev.get("script_text") or ""
                ),
                "storyboard_text": str(
                    raw.get("storyboard_text")
                    if raw.get("storyboard_text") is not None
                    else prev.get("storyboard_text") or ""
                ),
                "qa_summary": (
                    raw.get("qa_summary")
                    if raw.get("qa_summary") is not None
                    else prev.get("qa_summary")
                ),
                "current_version_id": current_version_id or None,
            }
        )
    ordered.sort(key=lambda item: (item["order"], item["item_id"]))
    return ordered


def _serialize_batch_summary(db: Any, doc: dict[str, Any]) -> dict[str, Any]:
    batch_id = str(doc["_id"])
    version_count = int(db[VERSION_COLLECTION].count_documents({"batch_id": batch_id}))
    feedback_docs = list(db[FEEDBACK_COLLECTION].find({"batch_id": batch_id}).sort("created_at", -1))
    open_count = sum(1 for fb in feedback_docs if fb.get("status", "open") == "open")
    rule_count = sum(1 for fb in feedback_docs if fb.get("scope") == "long_term_rule")
    items = doc.get("items") or []
    return {
        "id": batch_id,
        "slug": str(doc.get("slug") or ""),
        "title": str(doc.get("title") or ""),
        "description": str(doc.get("description") or ""),
        "status": str(doc.get("status") or "open"),
        "item_count": len(items),
        "version_count": version_count,
        "open_feedback_count": open_count,
        "total_feedback_count": len(feedback_docs),
        "long_term_rule_count": rule_count,
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at") or doc.get("created_at")),
    }


_NUMERIC_TITLE_RE = re.compile(r"^\s*(\d+)(?:\b|[\s·\-_])")


def _extract_video_number(item: dict[str, Any]) -> int | None:
    title = str(item.get("title") or "").strip()
    if title.isdigit():
        return int(title)
    item_id = str(item.get("item_id") or "").strip()
    if item_id.isdigit():
        return int(item_id)
    match = _NUMERIC_TITLE_RE.match(title)
    if match:
        return int(match.group(1))
    return None


def list_batches(db: Any) -> dict[str, Any]:
    docs = list(db[BATCH_COLLECTION].find({}).sort("created_at", -1))
    rule_count = int(db[FEEDBACK_COLLECTION].count_documents({"scope": "long_term_rule"}))
    return {
        "items": [_serialize_batch_summary(db, doc) for doc in docs],
        "merchant_long_term_rule_count": rule_count,
    }


def list_videos(db: Any) -> dict[str, Any]:
    """Flatten all videos across batches using notablescan-safe merchant/batch indexes."""
    batch_docs = list(db[BATCH_COLLECTION].find({}).sort("created_at", -1))
    items_out: list[dict[str, Any]] = []
    feedback_all: list[dict[str, Any]] = []
    total_versions = 0

    for batch_doc in batch_docs:
        batch_id = str(batch_doc["_id"])
        batch_slug = str(batch_doc.get("slug") or "")
        batch_created_at = _iso(batch_doc.get("created_at"))

        versions = list(db[VERSION_COLLECTION].find({"batch_id": batch_id}).sort("created_at", -1))
        total_versions += len(versions)
        versions_by_item: dict[str, list[dict[str, Any]]] = {}
        for ver in versions:
            ver_item_id = str(ver.get("item_id") or "")
            versions_by_item.setdefault(ver_item_id, []).append(_serialize_version(ver))
        for item_versions in versions_by_item.values():
            item_versions.sort(key=lambda item: item["version"], reverse=True)

        feedback_docs = list(db[FEEDBACK_COLLECTION].find({"batch_id": batch_id}).sort("created_at", -1))
        batch_feedback = [_serialize_feedback(fb) for fb in feedback_docs]
        feedback_all.extend(batch_feedback)

        open_by_item: dict[str, int] = {}
        total_by_item: dict[str, int] = {}
        rules_by_item: dict[str, int] = {}
        open_rules_by_item: dict[str, int] = {}
        for fb in batch_feedback:
            iid = fb["item_id"]
            total_by_item[iid] = total_by_item.get(iid, 0) + 1
            if fb["status"] == "open":
                open_by_item[iid] = open_by_item.get(iid, 0) + 1
                if fb["scope"] == "long_term_rule":
                    open_rules_by_item[iid] = open_rules_by_item.get(iid, 0) + 1
            if fb["scope"] == "long_term_rule":
                rules_by_item[iid] = rules_by_item.get(iid, 0) + 1

        for raw_item in list(batch_doc.get("items") or []):
            item = _serialize_item(raw_item)
            iid = item["item_id"]
            item_versions = versions_by_item.get(iid, [])
            if not item["current_version_id"] and item_versions:
                item["current_version_id"] = item_versions[0]["id"]
            latest_created_at = item_versions[0]["created_at"] if item_versions else batch_created_at
            item["batch_id"] = batch_id
            item["batch_slug"] = batch_slug
            item["versions"] = item_versions
            item["open_feedback_count"] = open_by_item.get(iid, 0)
            item["total_feedback_count"] = total_by_item.get(iid, 0)
            item["long_term_rule_count"] = rules_by_item.get(iid, 0)
            item["open_long_term_rule_count"] = open_rules_by_item.get(iid, 0)
            item["created_at"] = latest_created_at
            items_out.append(item)

    # Non-numeric items sort by created_at DESC; numeric items always lead in numeric DESC order (013 -> 001).
    items_out.sort(
        key=lambda item: (str(item.get("created_at") or ""), str(item.get("item_id") or "")),
        reverse=True,
    )
    items_out.sort(
        key=lambda item: (0, -num) if (num := _extract_video_number(item)) is not None else (1, 0)
    )
    feedback_all.sort(
        key=lambda fb: (fb["batch_id"], fb["item_id"], *_feedback_time_sort_key(fb))
    )

    open_total = sum(1 for fb in feedback_all if fb["status"] == "open")
    rule_total = sum(1 for fb in feedback_all if fb["scope"] == "long_term_rule")
    return {
        "items": items_out,
        "feedback": feedback_all,
        "total_count": len(items_out),
        "version_count": total_versions,
        "open_feedback_count": open_total,
        "total_feedback_count": len(feedback_all),
        "long_term_rule_count": rule_total,
    }


def upsert_batch(db: Any, payload: dict[str, Any]) -> dict[str, Any]:
    slug = _normalize_slug(str(payload.get("slug") or ""))
    title = str(payload.get("title") or "").strip()
    if not title:
        raise VideoReviewError(400, "missing_title", "请填写批次标题")
    status = str(payload.get("status") or "open").strip()
    if status not in ALLOWED_BATCH_STATUSES:
        raise VideoReviewError(400, "invalid_status", "批次状态无效")

    now = _now()
    existing = db[BATCH_COLLECTION].find_one({"slug": slug})
    incoming_items = payload.get("items")
    if existing is None:
        items = _merge_items([], list(incoming_items or []))
        batch_id = str(payload.get("id") or f"vrb_{uuid.uuid4().hex[:12]}")
        doc = {
            "_id": batch_id,
            "slug": slug,
            "title": title,
            "description": str(payload.get("description") or "").strip(),
            "status": status,
            "items": items,
            "created_at": now,
            "updated_at": now,
        }
        db[BATCH_COLLECTION].insert_one(doc)
    else:
        batch_id = str(existing["_id"])
        items = (
            _merge_items(list(existing.get("items") or []), list(incoming_items))
            if incoming_items is not None
            else list(existing.get("items") or [])
        )
        description = (
            str(payload.get("description")).strip()
            if payload.get("description") is not None
            else str(existing.get("description") or "")
        )
        db[BATCH_COLLECTION].update_one(
            {"_id": batch_id},
            {
                "$set": {
                    "title": title,
                    "description": description,
                    "status": status,
                    "items": items,
                    "updated_at": now,
                }
            },
        )
    return get_batch_detail(db, batch_id)


def patch_batch(db: Any, batch_ref: str, payload: dict[str, Any]) -> dict[str, Any]:
    existing = _find_batch(db, batch_ref)
    batch_id = str(existing["_id"])
    updates: dict[str, Any] = {"updated_at": _now()}
    if payload.get("title") is not None:
        title = str(payload["title"]).strip()
        if not title:
            raise VideoReviewError(400, "missing_title", "批次标题不能为空")
        updates["title"] = title
    if payload.get("description") is not None:
        updates["description"] = str(payload["description"]).strip()
    if payload.get("status") is not None:
        status = str(payload["status"]).strip()
        if status not in ALLOWED_BATCH_STATUSES:
            raise VideoReviewError(400, "invalid_status", "批次状态无效")
        updates["status"] = status
    if payload.get("items") is not None:
        updates["items"] = _merge_items(
            list(existing.get("items") or []), list(payload["items"])
        )
    db[BATCH_COLLECTION].update_one({"_id": batch_id}, {"$set": updates})
    return get_batch_detail(db, batch_id)


def get_batch_detail(db: Any, batch_ref: str) -> dict[str, Any]:
    doc = _find_batch(db, batch_ref)
    batch_id = str(doc["_id"])
    versions = list(db[VERSION_COLLECTION].find({"batch_id": batch_id}).sort("created_at", -1))
    versions_by_item: dict[str, list[dict[str, Any]]] = {}
    for ver in versions:
        item_id = str(ver.get("item_id") or "")
        versions_by_item.setdefault(item_id, []).append(_serialize_version(ver))
    for item_versions in versions_by_item.values():
        item_versions.sort(key=lambda item: item["version"], reverse=True)

    feedback_docs = list(db[FEEDBACK_COLLECTION].find({"batch_id": batch_id}).sort("created_at", -1))
    feedback_list = [_serialize_feedback(fb) for fb in feedback_docs]
    feedback_list.sort(key=lambda fb: (fb["item_id"], *_feedback_time_sort_key(fb)))

    open_by_item: dict[str, int] = {}
    rules_by_item: dict[str, int] = {}
    for fb in feedback_list:
        iid = fb["item_id"]
        if fb["status"] == "open":
            open_by_item[iid] = open_by_item.get(iid, 0) + 1
        if fb["scope"] == "long_term_rule":
            rules_by_item[iid] = rules_by_item.get(iid, 0) + 1

    items_out: list[dict[str, Any]] = []
    for raw_item in sorted(
        list(doc.get("items") or []),
        key=lambda item: (int(item.get("order") or 0), str(item.get("item_id") or "")),
    ):
        item = _serialize_item(raw_item)
        item_versions = versions_by_item.get(item["item_id"], [])
        if not item["current_version_id"] and item_versions:
            item["current_version_id"] = item_versions[0]["id"]
        item["versions"] = item_versions
        item["open_feedback_count"] = open_by_item.get(item["item_id"], 0)
        item["long_term_rule_count"] = rules_by_item.get(item["item_id"], 0)
        items_out.append(item)

    open_total = sum(1 for fb in feedback_list if fb["status"] == "open")
    rule_total = sum(1 for fb in feedback_list if fb["scope"] == "long_term_rule")
    return {
        "id": batch_id,
        "slug": str(doc.get("slug") or ""),
        "title": str(doc.get("title") or ""),
        "description": str(doc.get("description") or ""),
        "status": str(doc.get("status") or "open"),
        "item_count": len(items_out),
        "version_count": len(versions),
        "open_feedback_count": open_total,
        "total_feedback_count": len(feedback_list),
        "long_term_rule_count": rule_total,
        "items": items_out,
        "feedback": feedback_list,
        "created_at": _iso(doc.get("created_at")),
        "updated_at": _iso(doc.get("updated_at") or doc.get("created_at")),
    }


def _video_extension(filename: str) -> str:
    ext = Path(filename or "video.mp4").suffix.lower()
    if ext not in ALLOWED_VIDEO_EXTENSIONS:
        raise VideoReviewError(
            415,
            "unsupported_video_format",
            f"仅支持上传 {', '.join(sorted(ALLOWED_VIDEO_EXTENSIONS))} 视频格式",
        )
    return ext


def _local_media_url(merchant_id: str, version_id: str, *, variant: str = "master") -> str:
    base = f"/api/merchants/{quote(merchant_id, safe='')}/video-review/versions/{quote(version_id, safe='')}/media"
    if variant in {"no_bgm", "preview", "master"}:
        return f"{base}?variant={variant}"
    return base


def create_version(
    db: Any,
    store: Any,
    *,
    merchant_id: str,
    batch_ref: str,
    item_id: str,
    video_path: Path,
    original_filename: str,
    content_type: str,
    size_bytes: int,
    sha256_hex: str,
    label: str = "",
    change_note: str = "",
    duration_sec: float | None = None,
    width: int | None = None,
    height: int | None = None,
    script_snapshot: str = "",
    storyboard_snapshot: str = "",
    qa_snapshot: Any = None,
    no_bgm_path: Path | None = None,
    no_bgm_filename: str = "",
    preview_path: Path | None = None,
    preview_filename: str = "",
    preview_content_type: str = "video/mp4",
    preview_size_bytes: int | None = None,
    replace_version: int | None = None,
) -> dict[str, Any]:
    batch = _find_batch(db, batch_ref)
    batch_id = str(batch["_id"])
    items = list(batch.get("items") or [])
    target_idx = next(
        (idx for idx, item in enumerate(items) if str(item.get("item_id")) == item_id),
        None,
    )
    if target_idx is None:
        raise VideoReviewError(404, "item_not_found", f"批次中不存在视频条目：{item_id}")

    ext = _video_extension(original_filename)
    safe_content_type = content_type.strip().lower() if content_type else "video/mp4"
    if not safe_content_type.startswith("video/"):
        safe_content_type = "video/mp4"

    existing_versions = list(
        db[VERSION_COLLECTION]
        .find({"batch_id": batch_id, "item_id": item_id})
        .sort("version", -1)
    )

    existing_doc = None
    if replace_version is not None:
        if replace_version < 1:
            raise VideoReviewError(400, "invalid_version", "版本号必须 >= 1")
        version_number = int(replace_version)
        existing_doc = next(
            (doc for doc in existing_versions if int(doc.get("version") or 0) == version_number),
            None,
        )
    else:
        max_version = int(existing_versions[0]["version"]) if existing_versions else 0
        version_number = max_version + 1

    version_id = (
        str(existing_doc["_id"]) if existing_doc is not None else f"vrv_{uuid.uuid4().hex[:12]}"
    )
    object_key = f"artifacts/video-review/{batch_id}/{item_id}/v{version_number}-{uuid.uuid4().hex[:8]}{ext}"
    try:
        stored = store.put_file(object_key, video_path, safe_content_type)
    except ObjectStoreError as exc:
        raise VideoReviewError(502, "video_upload_failed", str(exc)) from exc

    remote_url = stored.get("url") if isinstance(stored, dict) else None
    video_url = (
        str(remote_url)
        if remote_url
        else _local_media_url(merchant_id, version_id, variant="master")
    )

    no_bgm_key = (existing_doc or {}).get("no_bgm_object_key")
    no_bgm_url = (existing_doc or {}).get("no_bgm_url")
    if no_bgm_path is not None:
        nb_ext = _video_extension(no_bgm_filename or "no_bgm.mp4")
        no_bgm_key = (
            f"artifacts/video-review/{batch_id}/{item_id}/"
            f"v{version_number}-nobgm-{uuid.uuid4().hex[:8]}{nb_ext}"
        )
        try:
            nb_stored = store.put_file(no_bgm_key, no_bgm_path, "video/mp4")
        except ObjectStoreError as exc:
            raise VideoReviewError(502, "video_upload_failed", str(exc)) from exc
        nb_remote = nb_stored.get("url") if isinstance(nb_stored, dict) else None
        no_bgm_url = (
            str(nb_remote)
            if nb_remote
            else _local_media_url(merchant_id, version_id, variant="no_bgm")
        )

    preview_key = (existing_doc or {}).get("preview_object_key")
    preview_url = (existing_doc or {}).get("preview_video_url")
    final_preview_size = (existing_doc or {}).get("preview_size_bytes")
    if preview_path is not None:
        pv_ext = _video_extension(preview_filename or "preview.mp4")
        safe_pv_ct = preview_content_type.strip().lower() if preview_content_type else "video/mp4"
        if not safe_pv_ct.startswith("video/"):
            safe_pv_ct = "video/mp4"
        preview_key = (
            f"artifacts/video-review/{batch_id}/{item_id}/"
            f"v{version_number}-preview-{uuid.uuid4().hex[:8]}{pv_ext}"
        )
        try:
            pv_stored = store.put_file(preview_key, preview_path, safe_pv_ct)
        except ObjectStoreError as exc:
            raise VideoReviewError(502, "video_upload_failed", str(exc)) from exc
        pv_remote = pv_stored.get("url") if isinstance(pv_stored, dict) else None
        preview_url = (
            str(pv_remote)
            if pv_remote
            else _local_media_url(merchant_id, version_id, variant="preview")
        )
        stored_pv_size = pv_stored.get("size") if isinstance(pv_stored, dict) else None
        final_preview_size = int(stored_pv_size or preview_size_bytes or 0) or None

    now = _now()
    final_label = label.strip() or f"v{version_number}"
    doc = {
        "_id": version_id,
        "batch_id": batch_id,
        "item_id": item_id,
        "version": version_number,
        "label": final_label,
        "object_key": object_key,
        "video_url": video_url,
        "preview_object_key": preview_key or None,
        "preview_video_url": preview_url or None,
        "preview_size_bytes": int(final_preview_size) if final_preview_size is not None else None,
        "no_bgm_object_key": no_bgm_key or None,
        "no_bgm_url": no_bgm_url or None,
        "size_bytes": int(stored.get("size") or size_bytes) if isinstance(stored, dict) else size_bytes,
        "duration_sec": round(float(duration_sec), 2) if duration_sec is not None else None,
        "width": int(width) if width is not None else None,
        "height": int(height) if height is not None else None,
        "sha256": sha256_hex,
        "change_note": change_note.strip(),
        "script_snapshot": script_snapshot,
        "storyboard_snapshot": storyboard_snapshot,
        "qa_snapshot": qa_snapshot,
        "created_at": (existing_doc or {}).get("created_at") or now,
        "updated_at": now,
    }
    if existing_doc is None:
        db[VERSION_COLLECTION].insert_one(doc)
    else:
        db[VERSION_COLLECTION].replace_one({"_id": version_id}, doc)

    # Point item.current_version_id at the highest version number.
    highest_version = max(
        [version_number, *[int(v.get("version") or 0) for v in existing_versions]]
    )
    if version_number >= highest_version or not items[target_idx].get("current_version_id"):
        items[target_idx]["current_version_id"] = version_id
    db[BATCH_COLLECTION].update_one(
        {"_id": batch_id},
        {"$set": {"items": items, "updated_at": now}},
    )
    return _serialize_version(doc)


def attach_version_preview(
    db: Any,
    store: Any,
    *,
    merchant_id: str,
    batch_ref: str,
    item_id: str,
    version_id: str,
    preview_path: Path,
    original_filename: str,
    content_type: str,
    size_bytes: int,
) -> dict[str, Any]:
    batch = _find_batch(db, batch_ref)
    batch_id = str(batch["_id"])
    items = list(batch.get("items") or [])
    if not any(str(item.get("item_id")) == item_id for item in items):
        raise VideoReviewError(404, "item_not_found", f"批次中不存在视频条目：{item_id}")

    ver_id = str(version_id or "").strip()
    doc = db[VERSION_COLLECTION].find_one({"_id": ver_id})
    if (
        doc is None
        or str(doc.get("batch_id")) != batch_id
        or str(doc.get("item_id")) != item_id
    ):
        raise VideoReviewError(404, "version_not_found", "未找到视频版本")

    ext = _video_extension(original_filename)
    safe_content_type = content_type.strip().lower() if content_type else "video/mp4"
    if not safe_content_type.startswith("video/"):
        safe_content_type = "video/mp4"

    version_number = int(doc.get("version") or 1)
    preview_key = (
        f"artifacts/video-review/{batch_id}/{item_id}/"
        f"v{version_number}-preview-{uuid.uuid4().hex[:8]}{ext}"
    )
    try:
        stored = store.put_file(preview_key, preview_path, safe_content_type)
    except ObjectStoreError as exc:
        raise VideoReviewError(502, "video_upload_failed", str(exc)) from exc

    remote_url = stored.get("url") if isinstance(stored, dict) else None
    preview_url = (
        str(remote_url)
        if remote_url
        else _local_media_url(merchant_id, ver_id, variant="preview")
    )
    stored_size = stored.get("size") if isinstance(stored, dict) else None
    preview_size = int(stored_size or size_bytes)
    now = _now()
    updates = {
        "preview_object_key": preview_key,
        "preview_video_url": preview_url,
        "preview_size_bytes": preview_size,
        "updated_at": now,
    }
    db[VERSION_COLLECTION].update_one({"_id": ver_id}, {"$set": updates})
    refreshed = db[VERSION_COLLECTION].find_one({"_id": ver_id})
    return _serialize_version(refreshed or {**doc, **updates})


def _resolve_media_source(
    store: Any,
    key: str,
    url: str,
) -> tuple[Path | None, str | None] | None:
    if key:
        local_path = store.local_path(key) if hasattr(store, "local_path") else None
        if local_path is not None and local_path.is_file():
            return local_path, None
    if url.startswith("http://") or url.startswith("https://"):
        return None, url
    return None


def resolve_version_media(
    db: Any,
    store: Any,
    version_id: str,
    *,
    variant: str = "preview",
) -> tuple[Path | None, str | None, str]:
    doc = db[VERSION_COLLECTION].find_one({"_id": str(version_id or "").strip()})
    if doc is None:
        raise VideoReviewError(404, "version_not_found", "未找到视频版本")

    normalized = str(variant or "preview").strip().lower() or "preview"
    if normalized == "no_bgm":
        resolved = _resolve_media_source(
            store,
            str(doc.get("no_bgm_object_key") or ""),
            str(doc.get("no_bgm_url") or ""),
        )
        if resolved is None:
            raise VideoReviewError(404, "media_not_found", "该版本没有对应的视频文件")
        return resolved[0], resolved[1], "no_bgm"

    if normalized in {"master", "main"}:
        resolved = _resolve_media_source(
            store,
            str(doc.get("object_key") or ""),
            str(doc.get("video_url") or ""),
        )
        if resolved is None:
            raise VideoReviewError(404, "media_not_found", "视频文件不可用")
        return resolved[0], resolved[1], "master"

    # Default / preview: serve lightweight preview when present, else fall back to master.
    preview_resolved = _resolve_media_source(
        store,
        str(doc.get("preview_object_key") or ""),
        str(doc.get("preview_video_url") or ""),
    )
    if preview_resolved is not None:
        return preview_resolved[0], preview_resolved[1], "preview"

    master_resolved = _resolve_media_source(
        store,
        str(doc.get("object_key") or ""),
        str(doc.get("video_url") or ""),
    )
    if master_resolved is not None:
        return master_resolved[0], master_resolved[1], "master"
    raise VideoReviewError(404, "media_not_found", "视频文件不可用")


def get_version_media(
    db: Any,
    store: Any,
    version_id: str,
    *,
    variant: str = "preview",
) -> tuple[Path | None, str | None]:
    local_path, remote_url, _ = resolve_version_media(db, store, version_id, variant=variant)
    return local_path, remote_url


def create_feedback(
    db: Any,
    *,
    batch_ref: str,
    item_id: str,
    payload: dict[str, Any],
    viewer: dict[str, Any] | None = None,
) -> dict[str, Any]:
    batch = _find_batch(db, batch_ref)
    batch_id = str(batch["_id"])
    item = next(
        (row for row in (batch.get("items") or []) if str(row.get("item_id")) == item_id),
        None,
    )
    if item is None:
        raise VideoReviewError(404, "item_not_found", f"批次中不存在视频条目：{item_id}")

    comment = str(payload.get("comment") or "").strip()
    if not comment:
        raise VideoReviewError(400, "empty_comment", "请填写审片意见")

    viewer_info = viewer or {}
    viewer_id = str(viewer_info.get("user_id") or "").strip()
    viewer_name = str(viewer_info.get("user_name") or "").strip()[:40]
    viewer_authed = bool(
        viewer_info.get("authenticated")
        and viewer_id
        and viewer_id != "anonymous"
        and viewer_name
    )
    if viewer_authed:
        author_id = viewer_id
        author_name = viewer_name
        author_is_authenticated = True
    else:
        author_id = "anonymous"
        author_name = str(payload.get("author_name") or "").strip()[:40]
        author_is_authenticated = False
        if not author_name:
            raise VideoReviewError(400, "empty_author", "请填写你的昵称")

    scope = str(payload.get("scope") or "this_video").strip()
    if scope not in ALLOWED_FEEDBACK_SCOPES:
        raise VideoReviewError(400, "invalid_scope", "作用域仅支持 this_video 或 long_term_rule")

    version_id = str(payload.get("version_id") or item.get("current_version_id") or "").strip()
    version_num = 1
    duration_sec: float | None = None
    if version_id:
        ver_doc = db[VERSION_COLLECTION].find_one({"_id": version_id})
        if ver_doc is None or str(ver_doc.get("batch_id")) != batch_id or str(ver_doc.get("item_id")) != item_id:
            raise VideoReviewError(404, "version_not_found", "指定的视频版本不存在")
        version_num = int(ver_doc.get("version") or 1)
        if ver_doc.get("duration_sec") is not None:
            duration_sec = float(ver_doc["duration_sec"])
    else:
        latest = list(
            db[VERSION_COLLECTION]
            .find({"batch_id": batch_id, "item_id": item_id})
            .sort("version", -1)
            .limit(1)
        )
        if latest:
            version_id = str(latest[0]["_id"])
            version_num = int(latest[0].get("version") or 1)
            if latest[0].get("duration_sec") is not None:
                duration_sec = float(latest[0]["duration_sec"])

    raw_segments = payload.get("segments")
    if isinstance(raw_segments, list) and len(raw_segments) > 0:
        segments = _validate_segments(raw_segments, duration_sec)
        timestamp_sec: float | None = float(segments[0]["start_sec"] or 0.0)
        end_sec: float | None = segments[0]["end_sec"]
    elif payload.get("timestamp_sec") is not None:
        timestamp_sec = max(0.0, round(float(payload.get("timestamp_sec") or 0.0), 1))
        end_sec = _validate_end_sec(timestamp_sec, payload.get("end_sec"), duration_sec)
        segments = [{"start_sec": timestamp_sec, "end_sec": end_sec}]
    else:
        if payload.get("end_sec") is not None:
            raise VideoReviewError(400, "invalid_time_range", "设置区间结束时间时必须同时提供开始时间")
        segments = []
        timestamp_sec = None
        end_sec = None
    now = _now()
    doc = {
        "_id": f"vrf_{uuid.uuid4().hex[:12]}",
        "batch_id": batch_id,
        "item_id": item_id,
        "version_id": version_id,
        "version": version_num,
        "timestamp_sec": timestamp_sec,
        "end_sec": end_sec,
        "segments": segments,
        "author_id": author_id,
        "author_name": author_name,
        "author_is_authenticated": author_is_authenticated,
        "category_tags": _normalize_tags(payload.get("category_tags")),
        "scope": scope,
        "comment": comment[:2000],
        "status": "open",
        "created_at": now,
        "updated_at": now,
    }
    db[FEEDBACK_COLLECTION].insert_one(doc)
    return _serialize_feedback(doc)


def update_feedback(db: Any, feedback_id: str, payload: dict[str, Any]) -> dict[str, Any]:
    doc = db[FEEDBACK_COLLECTION].find_one({"_id": str(feedback_id or "").strip()})
    if doc is None:
        raise VideoReviewError(404, "feedback_not_found", "未找到该条审片意见")
    updates: dict[str, Any] = {"updated_at": _now()}
    if payload.get("status") is not None:
        status = str(payload["status"]).strip()
        if status not in ALLOWED_FEEDBACK_STATUSES:
            raise VideoReviewError(400, "invalid_status", "意见状态无效")
        updates["status"] = status
    if payload.get("scope") is not None:
        scope = str(payload["scope"]).strip()
        if scope not in ALLOWED_FEEDBACK_SCOPES:
            raise VideoReviewError(400, "invalid_scope", "作用域仅支持 this_video 或 long_term_rule")
        updates["scope"] = scope
    if payload.get("comment") is not None:
        comment = str(payload["comment"]).strip()
        if not comment:
            raise VideoReviewError(400, "empty_comment", "审片意见不能为空")
        updates["comment"] = comment[:2000]
    if payload.get("author_name") is not None:
        author = str(payload["author_name"]).strip()[:40]
        if author:
            updates["author_name"] = author
    if payload.get("category_tags") is not None:
        updates["category_tags"] = _normalize_tags(payload["category_tags"])
    duration_sec: float | None = None
    if (
        ("segments" in payload and payload.get("segments") is not None)
        or "end_sec" in payload
        or payload.get("timestamp_sec") is not None
    ):
        version_id = str(doc.get("version_id") or "").strip()
        if version_id:
            ver_doc = db[VERSION_COLLECTION].find_one({"_id": version_id})
            if ver_doc is not None and ver_doc.get("duration_sec") is not None:
                duration_sec = float(ver_doc["duration_sec"])

    if "segments" in payload and payload.get("segments") is not None:
        segments = _validate_segments(list(payload["segments"]), duration_sec, allow_empty=True)
        updates["segments"] = segments
        if segments:
            updates["timestamp_sec"] = float(segments[0]["start_sec"] or 0.0)
            updates["end_sec"] = segments[0]["end_sec"]
        else:
            updates["timestamp_sec"] = None
            updates["end_sec"] = None
    elif "timestamp_sec" in payload and payload.get("timestamp_sec") is None:
        if payload.get("end_sec") is not None:
            raise VideoReviewError(400, "invalid_time_range", "清空时间点为全篇意见时不能同时设置结束时间")
        updates["segments"] = []
        updates["timestamp_sec"] = None
        updates["end_sec"] = None
    else:
        if payload.get("timestamp_sec") is not None:
            updates["timestamp_sec"] = max(0.0, round(float(payload["timestamp_sec"]), 1))
        if "end_sec" in payload or "timestamp_sec" in updates:
            existing_segments = _normalize_persisted_segments(doc)
            existing_anchor = existing_segments[0] if existing_segments else None
            if "timestamp_sec" not in updates and existing_anchor is None:
                if payload.get("end_sec") is not None:
                    raise VideoReviewError(400, "invalid_time_range", "全篇意见设置区间需同时提供开始时间")
                updates["segments"] = []
                updates["timestamp_sec"] = None
                updates["end_sec"] = None
            else:
                effective_start = float(
                    updates.get(
                        "timestamp_sec",
                        existing_anchor["start_sec"] if existing_anchor is not None else 0.0,
                    )
                )
                if "end_sec" in payload:
                    effective_end = _validate_end_sec(
                        effective_start, payload.get("end_sec"), duration_sec
                    )
                else:
                    existing_end = existing_anchor["end_sec"] if existing_anchor is not None else None
                    effective_end = (
                        round(float(existing_end), 1)
                        if existing_end is not None and round(float(existing_end), 1) > effective_start
                        else None
                    )
                updates["timestamp_sec"] = effective_start
                updates["end_sec"] = effective_end
                updates["segments"] = [
                    {"start_sec": effective_start, "end_sec": effective_end}
                ]
    db[FEEDBACK_COLLECTION].update_one({"_id": doc["_id"]}, {"$set": updates})
    refreshed = db[FEEDBACK_COLLECTION].find_one({"_id": doc["_id"]})
    return _serialize_feedback(refreshed or {**doc, **updates})


def delete_feedback(db: Any, feedback_id: str) -> None:
    result = db[FEEDBACK_COLLECTION].delete_one({"_id": str(feedback_id or "").strip()})
    if result.deleted_count == 0:
        raise VideoReviewError(404, "feedback_not_found", "未找到该条审片意见")


def export_batch(db: Any, merchant_id: str, batch_ref: str) -> dict[str, Any]:
    detail = get_batch_detail(db, batch_ref)
    feedback_by_item: dict[str, list[dict[str, Any]]] = {}
    long_term_rules: list[dict[str, Any]] = []
    item_title_by_id = {item["item_id"]: item["title"] for item in detail["items"]}

    for fb in detail["feedback"]:
        feedback_by_item.setdefault(fb["item_id"], []).append(fb)
        if fb["scope"] == "long_term_rule":
            long_term_rules.append(
                {
                    **fb,
                    "batch_id": detail["id"],
                    "batch_slug": detail["slug"],
                    "batch_title": detail["title"],
                    "item_title": item_title_by_id.get(fb["item_id"], fb["item_id"]),
                }
            )

    items_export = []
    for item in detail["items"]:
        item_fb = sorted(
            feedback_by_item.get(item["item_id"], []),
            key=_feedback_time_sort_key,
        )
        items_export.append(
            {
                "item_id": item["item_id"],
                "order": item["order"],
                "title": item["title"],
                "subtitle": item["subtitle"],
                "platform": item["platform"],
                "template_tag": item["template_tag"],
                "script_text": item["script_text"],
                "storyboard_text": item["storyboard_text"],
                "qa_summary": item["qa_summary"],
                "current_version_id": item["current_version_id"],
                "versions": item["versions"],
                "feedback": item_fb,
            }
        )

    return {
        "schema_version": "video_review_export.v1",
        "exported_at": _iso(_now()),
        "merchant_id": merchant_id,
        "batch": {
            "id": detail["id"],
            "slug": detail["slug"],
            "title": detail["title"],
            "description": detail["description"],
            "status": detail["status"],
        },
        "stats": {
            "item_count": detail["item_count"],
            "version_count": detail["version_count"],
            "total_feedback_count": detail["total_feedback_count"],
            "open_feedback_count": detail["open_feedback_count"],
            "resolved_feedback_count": sum(
                1 for fb in detail["feedback"] if fb["status"] == "resolved"
            ),
            "long_term_rule_count": len(long_term_rules),
        },
        "long_term_rules": long_term_rules,
        "items": items_export,
    }


def export_videos(
    db: Any,
    merchant_id: str,
    *,
    item_id: str | None = None,
) -> dict[str, Any]:
    listing = list_videos(db)
    target_item_id = str(item_id or "").strip()
    if target_item_id:
        selected_items = [item for item in listing["items"] if item["item_id"] == target_item_id]
        if not selected_items:
            raise VideoReviewError(404, "item_not_found", f"未找到视频条目：{target_item_id}")
    else:
        selected_items = listing["items"]

    selected_keys = {(item["batch_id"], item["item_id"]) for item in selected_items}
    scoped_feedback = [
        fb for fb in listing["feedback"] if (fb["batch_id"], fb["item_id"]) in selected_keys
    ]
    feedback_by_key: dict[tuple[str, str], list[dict[str, Any]]] = {}
    item_meta_by_key = {
        (item["batch_id"], item["item_id"]): item for item in selected_items
    }
    long_term_rules: list[dict[str, Any]] = []

    for fb in scoped_feedback:
        key = (fb["batch_id"], fb["item_id"])
        feedback_by_key.setdefault(key, []).append(fb)
        if fb["scope"] == "long_term_rule":
            meta = item_meta_by_key.get(key) or {}
            long_term_rules.append(
                {
                    **fb,
                    "batch_slug": meta.get("batch_slug", ""),
                    "item_title": meta.get("title", fb["item_id"]),
                }
            )

    items_export = []
    for item in selected_items:
        key = (item["batch_id"], item["item_id"])
        item_fb = sorted(
            feedback_by_key.get(key, []),
            key=_feedback_time_sort_key,
        )
        items_export.append(
            {
                "batch_id": item["batch_id"],
                "batch_slug": item["batch_slug"],
                "item_id": item["item_id"],
                "order": item["order"],
                "title": item["title"],
                "subtitle": item["subtitle"],
                "platform": item["platform"],
                "template_tag": item["template_tag"],
                "script_text": item["script_text"],
                "storyboard_text": item["storyboard_text"],
                "qa_summary": item["qa_summary"],
                "current_version_id": item["current_version_id"],
                "versions": item["versions"],
                "feedback": item_fb,
            }
        )

    return {
        "schema_version": "video_review_videos_export.v1",
        "exported_at": _iso(_now()),
        "merchant_id": merchant_id,
        "filter_item_id": target_item_id or None,
        "stats": {
            "item_count": len(items_export),
            "version_count": sum(len(item["versions"]) for item in items_export),
            "total_feedback_count": len(scoped_feedback),
            "open_feedback_count": sum(1 for fb in scoped_feedback if fb["status"] == "open"),
            "resolved_feedback_count": sum(
                1 for fb in scoped_feedback if fb["status"] == "resolved"
            ),
            "long_term_rule_count": len(long_term_rules),
        },
        "long_term_rules": long_term_rules,
        "items": items_export,
    }


def export_long_term_rules(db: Any, merchant_id: str) -> dict[str, Any]:
    rules = list(
        db[FEEDBACK_COLLECTION]
        .find({"scope": "long_term_rule"})
        .sort("created_at", -1)
    )
    batches_by_id = {
        str(doc["_id"]): doc for doc in db[BATCH_COLLECTION].find({}).sort("created_at", -1)
    }
    items_out: list[dict[str, Any]] = []
    for raw in rules:
        fb = _serialize_feedback(raw)
        batch = batches_by_id.get(fb["batch_id"]) or {}
        item_title = fb["item_id"]
        for row in batch.get("items") or []:
            if str(row.get("item_id")) == fb["item_id"]:
                item_title = str(row.get("title") or fb["item_id"])
                break
        items_out.append(
            {
                **fb,
                "batch_slug": str(batch.get("slug") or ""),
                "batch_title": str(batch.get("title") or ""),
                "item_title": item_title,
            }
        )
    return {
        "schema_version": "video_review_rules.v1",
        "exported_at": _iso(_now()),
        "merchant_id": merchant_id,
        "total_rules": len(items_out),
        "long_term_rules": items_out,
    }
