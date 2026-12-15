"""Service layer for 16-dimension video clip library (media_video_clips v1)."""

from __future__ import annotations

from datetime import datetime, timezone
import math
import mimetypes
from pathlib import Path
import re
from typing import Any
import uuid

from app.time_utils import utc_iso

COLLECTION = "media_video_clips"

VALID_ROLES = (
    "COMPLETE",
    "OPENING",
    "MOVEMENT",
    "RESULT",
    "DETAIL",
    "CONTEXT",
    "DISPLAY",
    "TRANSITION",
)
VALID_ROLES_SET = frozenset(VALID_ROLES)
MIN_ROLES = 1
MAX_ROLES = 2

PRIMARY_FILTER_INDEX_KEYS: list[tuple[str, int]] = [
    ("merchant_id", 1),
    ("deleted_time", 1),
    ("status", 1),
    ("roles", 1),
    ("vertical_crop", 1),
    ("updated_time", -1),
]
_LEGACY_PRIMARY_INDEX_KEYS: list[tuple[str, int]] = [
    ("merchant_id", 1),
    ("deleted_time", 1),
    ("status", 1),
    ("updated_time", -1),
]
INDEX_SPECS: tuple[list[tuple[str, int]], ...] = (
    PRIMARY_FILTER_INDEX_KEYS,
    [("merchant_id", 1), ("media_id", 1)],
    [("merchant_id", 1), ("group_id", 1)],
    [("merchant_id", 1), ("search_tokens", 1)],
    [("merchant_id", 1), ("batch_tag", 1)],
)

VALID_VERTICAL_CROPS = (
    "NATIVE_VERTICAL",
    "FIXED_CROP",
    "TRACK_CROP",
    "LANDSCAPE_ONLY",
    "PENDING",
)
VALID_VERTICAL_CROPS_SET = frozenset(VALID_VERTICAL_CROPS)

VALID_STATUSES = (
    "APPROVED",
    "REVIEW_NEEDED",
    "EXCLUDED",
)
VALID_STATUSES_SET = frozenset(VALID_STATUSES)

VALID_ORIENTATIONS = ("portrait", "landscape")
VALID_ORIENTATIONS_SET = frozenset(VALID_ORIENTATIONS)

DIMENSION_KEYS = (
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
POSITIVE_DIMENSION_KEYS = ("subject", "action", "scene", "mood")

IGNORED_TOKEN_PHRASES = ("采样未见", "未知", "不适用")
MAX_SEARCH_TOKENS = 350
_IGNORED_PHRASE_RE = re.compile("|".join(re.escape(p) for p in IGNORED_TOKEN_PHRASES))
_CJK_RUN_RE = re.compile(r"[\u4e00-\u9fff]+")
_ALNUM_WORD_RE = re.compile(r"[A-Za-z0-9]+")


class VideoClipError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def _now_iso() -> str:
    return str(utc_iso(datetime.now(timezone.utc)))


def _clean_str(value: Any) -> str:
    if value is None:
        return ""
    return str(value).strip()


def _clean_optional_str(value: Any) -> str | None:
    text = _clean_str(value)
    return text if text else None


def _clean_limits(value: Any) -> list[str]:
    if value is None:
        return []
    if not isinstance(value, list):
        raise VideoClipError("invalid_limits", "limits 必须为字符串数组", 422)
    result: list[str] = []
    for entry in value:
        text = _clean_str(entry)
        if text:
            result.append(text)
    return result


def normalize_dimensions(
    raw: Any,
    *,
    base: dict[str, str] | None = None,
) -> dict[str, str]:
    if raw is None:
        source: dict[str, Any] = {}
    elif isinstance(raw, dict):
        source = raw
    else:
        raise VideoClipError("invalid_dimensions", "dimensions 必须为对象", 422)
    result = {key: _clean_str((base or {}).get(key)) for key in DIMENSION_KEYS}
    for key in DIMENSION_KEYS:
        if key in source:
            result[key] = _clean_str(source.get(key))
    return result


def normalize_transcript(value: Any) -> str | None:
    return _clean_optional_str(value)


def compute_search_tokens(
    summary: str,
    dimensions: dict[str, str] | None,
    transcript: str | None = None,
) -> list[str]:
    """Compute positive-only search tokens from summary + subject/action/scene/mood (+ transcript).

    Explicitly ignores limits, reason, non-positive dimensions, and placeholder phrases
    ('采样未见', '未知', '不适用'). Splits Chinese runs into unigrams + adjacent bigrams
    and English/alphanumeric runs into lowercased whole words, capped at MAX_SEARCH_TOKENS.
    """
    dims = dimensions or {}
    sources = [summary] + [dims.get(key, "") for key in POSITIVE_DIMENSION_KEYS]
    clean_transcript = normalize_transcript(transcript)
    if clean_transcript:
        sources.append(clean_transcript)
    seen: set[str] = set()
    tokens: list[str] = []

    def add(token: str) -> None:
        if len(tokens) >= MAX_SEARCH_TOKENS:
            return
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)

    for raw_text in sources:
        if len(tokens) >= MAX_SEARCH_TOKENS:
            break
        text = _clean_str(raw_text)
        if not text:
            continue
        cleaned = _IGNORED_PHRASE_RE.sub(" ", text)
        for run in _CJK_RUN_RE.findall(cleaned):
            for ch in run:
                add(ch)
            for idx in range(len(run) - 1):
                add(run[idx : idx + 2])
        for word in _ALNUM_WORD_RE.findall(cleaned):
            add(word.lower())
    return tokens


def extract_query_tokens(term: str) -> list[str]:
    """Extract search_tokens lookup keys for one whitespace-delimited query term."""
    seen: set[str] = set()
    tokens: list[str] = []

    def add(token: str) -> None:
        if token and token not in seen:
            seen.add(token)
            tokens.append(token)

    for run in _CJK_RUN_RE.findall(term):
        if len(run) == 1:
            add(run)
        else:
            for idx in range(len(run) - 1):
                add(run[idx : idx + 2])
    for word in _ALNUM_WORD_RE.findall(term):
        add(word.lower())
    return tokens


def _parse_float(value: Any, field_name: str, *, index: int | None = None) -> float:
    prefix = f"第 {index + 1} 条切片 " if index is not None else ""
    try:
        num = float(value)
    except (TypeError, ValueError) as exc:
        raise VideoClipError("invalid_number", f"{prefix}{field_name} 必须为数字", 422) from exc
    if not math.isfinite(num):
        raise VideoClipError("invalid_number", f"{prefix}{field_name} 必须为有限数字", 422)
    return num


def _validate_enum(value: Any, allowed: frozenset[str], field_name: str, *, index: int | None = None) -> str:
    prefix = f"第 {index + 1} 条切片 " if index is not None else ""
    text = _clean_str(value)
    if text not in allowed:
        raise VideoClipError(
            f"invalid_{field_name}",
            f"{prefix}{field_name} 非法：{text!r}",
            422,
        )
    return text


def normalize_roles(
    raw_roles: Any = None,
    *,
    legacy_role: Any = None,
    index: int | None = None,
) -> list[str]:
    """Validate and normalize clip roles: 1..2 unique valid VideoClipRole values preserving order.

    Prefers `roles`; falls back to legacy single-value `role` when `roles` is omitted.
    """
    prefix = f"第 {index + 1} 条切片 " if index is not None else ""
    if raw_roles is not None:
        if not isinstance(raw_roles, list):
            raise VideoClipError("invalid_roles", f"{prefix}roles 必须为字符串数组", 422)
        seen: set[str] = set()
        result: list[str] = []
        for entry in raw_roles:
            val = _validate_enum(entry, VALID_ROLES_SET, "roles", index=index)
            if val not in seen:
                seen.add(val)
                result.append(val)
        if not (MIN_ROLES <= len(result) <= MAX_ROLES):
            raise VideoClipError(
                "invalid_roles",
                f"{prefix}roles 数量必须为 {MIN_ROLES}～{MAX_ROLES} 个（去重后为 {len(result)} 个）",
                422,
            )
        return result

    if legacy_role is not None and _clean_str(legacy_role) != "":
        val = _validate_enum(legacy_role, VALID_ROLES_SET, "role", index=index)
        return [val]

    raise VideoClipError("invalid_roles", f"{prefix}缺少 roles（需提供 1～2 个合法用途）", 422)


def extract_doc_roles(doc: dict[str, Any]) -> list[str]:
    """Extract normalized roles array from a document, falling back to legacy `role`."""
    raw_roles = doc.get("roles")
    if isinstance(raw_roles, list):
        seen: set[str] = set()
        result: list[str] = []
        for entry in raw_roles:
            text = _clean_str(entry)
            if text and text not in seen:
                seen.add(text)
                result.append(text)
        if result:
            return result
    legacy = _clean_str(doc.get("role"))
    if legacy:
        return [legacy]
    return []


def normalize_group_id(value: Any) -> str | None:
    return _clean_optional_str(value)


def normalize_clip_doc(doc: dict[str, Any]) -> dict[str, Any]:
    normalized = dict(doc)
    normalized["roles"] = extract_doc_roles(doc)
    normalized["group_id"] = normalize_group_id(doc.get("group_id"))
    normalized["transcript"] = normalize_transcript(doc.get("transcript"))
    normalized.pop("role", None)
    return normalized


def _normalize_index_key(key_doc: Any) -> list[tuple[str, int]]:
    if not hasattr(key_doc, "items"):
        return []
    normalized: list[tuple[str, int]] = []
    for k, v in key_doc.items():
        try:
            normalized.append((str(k), int(v)))
        except (TypeError, ValueError):
            normalized.append((str(k), 1))
    return normalized


def _default_index_name(keys: list[tuple[str, int]]) -> str:
    return "_".join(f"{k}_{v}" for k, v in keys)


def ensure_indexes(db: Any) -> None:
    """Ensure MongoDB indexes for media_video_clips, migrating legacy `role` indexes safely."""
    collection = db[COLLECTION]
    try:
        existing = list(collection.list_indexes())
    except Exception:
        existing = []

    target_key_sets = {tuple(spec) for spec in INDEX_SPECS}
    target_names = {_default_index_name(spec): tuple(spec) for spec in INDEX_SPECS}
    existing_matching_keys: set[tuple[tuple[str, int], ...]] = set()

    for idx in existing:
        name = str(idx.get("name") or "")
        if not name or name == "_id_":
            continue
        key_tuple = tuple(_normalize_index_key(idx.get("key")))
        if key_tuple in target_key_sets:
            existing_matching_keys.add(key_tuple)
            continue
        key_fields = {field for field, _ in key_tuple}
        should_drop = (
            "role" in key_fields
            or key_tuple == tuple(_LEGACY_PRIMARY_INDEX_KEYS)
            or (name in target_names and target_names[name] != key_tuple)
        )
        if should_drop:
            try:
                collection.drop_index(name)
            except Exception:
                pass

    for spec in INDEX_SPECS:
        spec_tuple = tuple(spec)
        if spec_tuple in existing_matching_keys:
            continue
        try:
            collection.create_index(spec)
        except Exception:
            conflict_name = _default_index_name(spec)
            try:
                collection.drop_index(conflict_name)
            except Exception:
                pass
            collection.create_index(spec)


def validate_and_build_clip(
    merchant_id: str,
    item: dict[str, Any],
    *,
    now_iso: str,
    index: int = 0,
) -> dict[str, Any]:
    prefix = f"第 {index + 1} 条切片 "
    media_id = _clean_str(item.get("media_id"))
    if not media_id:
        raise VideoClipError("missing_media_id", f"{prefix}缺少 media_id", 422)

    start_sec = _parse_float(item.get("start_sec"), "start_sec", index=index)
    cover_sec = _parse_float(item.get("cover_sec"), "cover_sec", index=index)
    end_sec = _parse_float(item.get("end_sec"), "end_sec", index=index)
    if not (0.0 <= start_sec <= cover_sec < end_sec):
        raise VideoClipError(
            "invalid_time_range",
            f"{prefix}时间区间不合法（需满足 0 <= start_sec <= cover_sec < end_sec）："
            f"start={start_sec}, cover={cover_sec}, end={end_sec}",
            422,
        )

    roles = normalize_roles(item.get("roles"), legacy_role=item.get("role"), index=index)
    vertical_crop = _validate_enum(
        item.get("vertical_crop"), VALID_VERTICAL_CROPS_SET, "vertical_crop", index=index
    )
    raw_status = item.get("status")
    status = (
        _validate_enum(raw_status, VALID_STATUSES_SET, "status", index=index)
        if raw_status is not None and _clean_str(raw_status) != ""
        else "REVIEW_NEEDED"
    )
    raw_orientation = item.get("orientation")
    orientation = (
        _validate_enum(raw_orientation, VALID_ORIENTATIONS_SET, "orientation", index=index)
        if raw_orientation is not None and _clean_str(raw_orientation) != ""
        else "landscape"
    )

    summary = _clean_str(item.get("summary"))
    limits = _clean_limits(item.get("limits"))
    dimensions = normalize_dimensions(item.get("dimensions"))
    transcript = normalize_transcript(item.get("transcript"))
    search_tokens = compute_search_tokens(summary, dimensions, transcript=transcript)

    clip_id = _clean_str(item.get("_id")) or _clean_str(item.get("id")) or uuid.uuid4().hex
    video_duration_sec = (
        _parse_float(item.get("video_duration_sec"), "video_duration_sec", index=index)
        if item.get("video_duration_sec") is not None
        else 0.0
    )
    if video_duration_sec < 0:
        raise VideoClipError(
            "invalid_video_duration",
            f"{prefix}video_duration_sec 不能小于 0",
            422,
        )

    group_id = None if status == "EXCLUDED" else normalize_group_id(item.get("group_id"))

    return {
        "_id": clip_id,
        "merchant_id": merchant_id,
        "media_id": media_id,
        "start_sec": start_sec,
        "end_sec": end_sec,
        "cover_sec": cover_sec,
        "roles": roles,
        "summary": summary,
        "limits": limits,
        "vertical_crop": vertical_crop,
        "dimensions": dimensions,
        "transcript": transcript,
        "search_tokens": search_tokens,
        "group_id": group_id,
        "status": status,
        "reason": _clean_optional_str(item.get("reason")),
        "updated_time": now_iso,
        "deleted_time": None,
        "media_name": _clean_str(item.get("media_name")),
        "video_duration_sec": video_duration_sec,
        "orientation": orientation,
        "proxy_video_path": _clean_str(item.get("proxy_video_path")),
        "cover_image_path": _clean_str(item.get("cover_image_path")),
        "batch_tag": _clean_optional_str(item.get("batch_tag")),
    }


def batch_upsert_clips(
    db: Any,
    merchant_id: str,
    items: list[dict[str, Any]],
    *,
    replace_existing: bool = True,
) -> dict[str, Any]:
    now_iso = _now_iso()
    docs = [
        validate_and_build_clip(merchant_id, item, now_iso=now_iso, index=idx)
        for idx, item in enumerate(items)
    ]

    collection = db[COLLECTION]
    media_ids = list(dict.fromkeys(doc["media_id"] for doc in docs))
    if replace_existing and media_ids:
        collection.delete_many({"media_id": {"$in": media_ids}})

    for doc in docs:
        collection.replace_one({"_id": doc["_id"]}, doc, upsert=True)

    return {
        "upserted_count": len(docs),
        "replaced_media_ids": media_ids if replace_existing else [],
        "docs": docs,
    }


def count_clips_by_status(db: Any) -> dict[str, int]:
    collection = db[COLLECTION]
    counts = {
        "ALL": 0,
        "REVIEW_NEEDED": 0,
        "APPROVED": 0,
        "EXCLUDED": 0,
    }
    for status in VALID_STATUSES:
        n = int(collection.count_documents({"deleted_time": None, "status": status}))
        counts[status] = n
        counts["ALL"] += n
    return counts


def _normalize_filter_roles(
    roles: list[str] | None = None,
    role: str | None = None,
) -> list[str]:
    if roles is not None:
        if not isinstance(roles, list):
            raise VideoClipError("invalid_roles", "roles 筛选条件必须为字符串数组", 422)
        seen: set[str] = set()
        result: list[str] = []
        for entry in roles:
            text = _clean_str(entry)
            if not text or text == "ALL":
                continue
            valid = _validate_enum(text, VALID_ROLES_SET, "roles")
            if valid not in seen:
                seen.add(valid)
                result.append(valid)
        return result
    if role is not None:
        text = _clean_str(role)
        if text and text != "ALL":
            valid = _validate_enum(text, VALID_ROLES_SET, "role")
            return [valid]
    return []


def _clip_sort_key(doc: dict[str, Any]) -> tuple[str, float, str]:
    return (
        str(doc.get("media_name") or ""),
        float(doc.get("start_sec") or 0.0),
        str(doc.get("_id") or ""),
    )


def _normalize_exclude_group_ids(
    exclude_group_ids: list[str | None] | None,
) -> list[str]:
    if exclude_group_ids is None:
        return []
    if not isinstance(exclude_group_ids, list):
        raise VideoClipError(
            "invalid_exclude_group_ids",
            "exclude_group_ids 必须为字符串数组",
            422,
        )
    seen: set[str] = set()
    result: list[str] = []
    for entry in exclude_group_ids:
        text = normalize_group_id(entry)
        if text and text not in seen:
            seen.add(text)
            result.append(text)
    return result


def search_clips(
    db: Any,
    *,
    query: str = "",
    status: str | None = "ALL",
    roles: list[str] | None = None,
    role: str | None = None,
    vertical_crop: str | None = None,
    batch_tag: str | None = None,
    media_id: str | None = None,
    group_id: str | None = None,
    exclude_group_ids: list[str | None] | None = None,
    has_speech: bool | None = None,
    skip: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    clauses: list[dict[str, Any]] = [{"deleted_time": None}]

    clean_status = _clean_str(status)
    if clean_status and clean_status != "ALL":
        _validate_enum(clean_status, VALID_STATUSES_SET, "status")
        clauses.append({"status": clean_status})

    filter_roles = _normalize_filter_roles(roles=roles, role=role)

    clean_crop = _clean_str(vertical_crop)
    if clean_crop and clean_crop != "ALL":
        _validate_enum(clean_crop, VALID_VERTICAL_CROPS_SET, "vertical_crop")
        clauses.append({"vertical_crop": clean_crop})

    clean_batch = _clean_str(batch_tag)
    if clean_batch:
        clauses.append({"batch_tag": clean_batch})

    clean_media_id = _clean_str(media_id)
    if clean_media_id:
        clauses.append({"media_id": clean_media_id})

    clean_group_id = _clean_str(group_id)
    if clean_group_id:
        clauses.append({"group_id": clean_group_id})

    clean_exclude_groups = _normalize_exclude_group_ids(exclude_group_ids)
    if clean_exclude_groups:
        clauses.append(
            {
                "$or": [
                    {"group_id": None},
                    {"group_id": ""},
                    {"group_id": {"$nin": clean_exclude_groups}},
                ]
            }
        )

    if has_speech is True:
        clauses.append({"transcript": {"$ne": None}})
    elif has_speech is False:
        clauses.append({"transcript": None})

    clean_query = _clean_str(query)
    if clean_query:
        for term in clean_query.split():
            or_parts: list[dict[str, Any]] = []
            req_tokens = extract_query_tokens(term)
            if req_tokens:
                or_parts.append({"search_tokens": {"$all": req_tokens}})
            pattern = re.escape(term)
            or_parts.append({"summary": {"$regex": pattern, "$options": "i"}})
            or_parts.append({"transcript": {"$regex": pattern, "$options": "i"}})
            or_parts.append({"media_name": {"$regex": pattern, "$options": "i"}})
            or_parts.append({"group_id": {"$regex": pattern, "$options": "i"}})
            clauses.append({"$or": or_parts})

    collection = db[COLLECTION]
    safe_skip = max(0, int(skip))
    safe_limit = max(1, min(int(limit), 1000))

    if filter_roles and not clean_query:
        has_legacy = (
            collection.find_one({"deleted_time": None, "roles": {"$exists": False}}, {"_id": 1})
            is not None
        )
        mongo_clauses = [*clauses, {"roles": {"$in": filter_roles}}]
        mongo_filter: dict[str, Any] = (
            mongo_clauses[0] if len(mongo_clauses) == 1 else {"$and": mongo_clauses}
        )
        if not has_legacy:
            total = int(collection.count_documents(mongo_filter))
            cursor = (
                collection.find(mongo_filter)
                .sort([("media_name", 1), ("start_sec", 1), ("_id", 1)])
                .skip(safe_skip)
                .limit(safe_limit)
            )
            docs = [normalize_clip_doc(doc) for doc in cursor]
            counts = count_clips_by_status(db)
            return {"docs": docs, "total": total, "counts": counts}

        filter_role_set = set(filter_roles)
        legacy_clauses = [*clauses, {"roles": {"$exists": False}}]
        legacy_filter: dict[str, Any] = (
            legacy_clauses[0] if len(legacy_clauses) == 1 else {"$and": legacy_clauses}
        )
        by_id: dict[str, dict[str, Any]] = {}
        for doc in collection.find(mongo_filter):
            norm = normalize_clip_doc(doc)
            by_id[str(norm["_id"])] = norm
        for doc in collection.find(legacy_filter):
            norm = normalize_clip_doc(doc)
            if any(r in filter_role_set for r in norm["roles"]):
                by_id[str(norm["_id"])] = norm
        matched = sorted(by_id.values(), key=_clip_sort_key)
        total = len(matched)
        docs = matched[safe_skip : safe_skip + safe_limit]
        counts = count_clips_by_status(db)
        return {"docs": docs, "total": total, "counts": counts}

    mongo_filter = clauses[0] if len(clauses) == 1 else {"$and": clauses}
    if filter_roles and clean_query:
        filter_role_set = set(filter_roles)
        matched = []
        for doc in collection.find(mongo_filter):
            norm = normalize_clip_doc(doc)
            if any(r in filter_role_set for r in norm["roles"]):
                matched.append(norm)
        matched.sort(key=_clip_sort_key)
        total = len(matched)
        docs = matched[safe_skip : safe_skip + safe_limit]
        counts = count_clips_by_status(db)
        return {"docs": docs, "total": total, "counts": counts}

    total = int(collection.count_documents(mongo_filter))
    cursor = (
        collection.find(mongo_filter)
        .sort([("media_name", 1), ("start_sec", 1), ("_id", 1)])
        .skip(safe_skip)
        .limit(safe_limit)
    )
    docs = [normalize_clip_doc(doc) for doc in cursor]
    counts = count_clips_by_status(db)
    return {"docs": docs, "total": total, "counts": counts}


def get_clip(db: Any, clip_id: str) -> dict[str, Any]:
    doc = db[COLLECTION].find_one({"_id": clip_id, "deleted_time": None})
    if doc is None:
        raise VideoClipError("clip_not_found", f"视频切片不存在：{clip_id}", 404)
    return normalize_clip_doc(doc)


def review_clip(db: Any, clip_id: str, updates: dict[str, Any]) -> dict[str, Any]:
    raw_existing = db[COLLECTION].find_one({"_id": clip_id, "deleted_time": None})
    if raw_existing is None:
        raise VideoClipError("clip_not_found", f"视频切片不存在：{clip_id}", 404)
    existing = normalize_clip_doc(raw_existing)
    patch: dict[str, Any] = {}
    recompute_tokens = False

    if "status" in updates and updates["status"] is not None:
        patch["status"] = _validate_enum(updates["status"], VALID_STATUSES_SET, "status")

    if "reason" in updates:
        patch["reason"] = _clean_optional_str(updates["reason"])

    if "roles" in updates and updates["roles"] is not None:
        patch["roles"] = normalize_roles(updates["roles"])
    elif "role" in updates and updates["role"] is not None:
        patch["roles"] = normalize_roles(legacy_role=updates["role"])
    elif "roles" not in raw_existing and existing["roles"]:
        patch["roles"] = existing["roles"]

    if "vertical_crop" in updates and updates["vertical_crop"] is not None:
        patch["vertical_crop"] = _validate_enum(
            updates["vertical_crop"], VALID_VERTICAL_CROPS_SET, "vertical_crop"
        )

    if "summary" in updates and updates["summary"] is not None:
        new_summary = _clean_str(updates["summary"])
        patch["summary"] = new_summary
        recompute_tokens = True

    if "limits" in updates and updates["limits"] is not None:
        patch["limits"] = _clean_limits(updates["limits"])

    if "dimensions" in updates and updates["dimensions"] is not None:
        existing_dims = normalize_dimensions(existing.get("dimensions"))
        patch["dimensions"] = normalize_dimensions(updates["dimensions"], base=existing_dims)
        recompute_tokens = True

    if "transcript" in updates:
        patch["transcript"] = normalize_transcript(updates["transcript"])
        recompute_tokens = True

    if "group_id" in updates:
        patch["group_id"] = normalize_group_id(updates["group_id"])

    final_status = patch.get("status", existing.get("status"))
    if final_status == "EXCLUDED":
        patch["group_id"] = None

    if recompute_tokens:
        final_summary = patch.get("summary", _clean_str(existing.get("summary")))
        final_dims = patch.get("dimensions", normalize_dimensions(existing.get("dimensions")))
        final_transcript = (
            patch["transcript"]
            if "transcript" in patch
            else normalize_transcript(existing.get("transcript"))
        )
        patch["search_tokens"] = compute_search_tokens(
            final_summary,
            final_dims,
            transcript=final_transcript,
        )

    patch["updated_time"] = _now_iso()
    update_ops: dict[str, Any] = {"$set": patch}
    if "role" in raw_existing or "roles" in patch:
        update_ops["$unset"] = {"role": ""}
    db[COLLECTION].update_one({"_id": clip_id, "deleted_time": None}, update_ops)
    merged = {**existing, **patch}
    merged.pop("role", None)
    return merged


def resolve_media_file(doc: dict[str, Any], kind: str) -> tuple[Path, str]:
    if kind == "video":
        raw_path = _clean_str(doc.get("proxy_video_path"))
        default_mime = "video/mp4"
    elif kind == "cover":
        raw_path = _clean_str(doc.get("cover_image_path"))
        default_mime = "image/jpeg"
    else:
        raise VideoClipError("invalid_media_kind", f"不支持的媒体类型：{kind}", 400)

    if not raw_path:
        raise VideoClipError("media_path_missing", f"切片未配置 {kind} 本地路径", 404)

    path = Path(raw_path)
    if not path.is_file():
        raise VideoClipError("media_file_not_found", f"本地媒体文件不存在：{path.name}", 404)

    guessed, _ = mimetypes.guess_type(str(path))
    return path, guessed or default_mime
