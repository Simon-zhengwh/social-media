"""Merchant-scoped local API for 16-dimension video clip library (media_video_clips v1)."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Body, Request
from fastapi.responses import FileResponse
from pydantic import BaseModel, ConfigDict, Field

from app.api_paths import merchant_base
from app.middleware import is_local_bypass
from app.request_context import request_db, request_merchant_id
from app.services import video_clips as store
from app.services.video_clips import VideoClipError

router = APIRouter(prefix="/video-clips", tags=["video-clips"])


class ClipUpsertItem(BaseModel):
    model_config = ConfigDict(extra="allow", populate_by_name=True)

    id: str | None = Field(default=None, alias="_id")
    media_id: str
    start_sec: float
    end_sec: float
    cover_sec: float
    roles: list[str] | None = None
    role: str | None = None
    summary: str = ""
    limits: list[str] = Field(default_factory=list)
    vertical_crop: str
    dimensions: dict[str, Any] = Field(default_factory=dict)
    transcript: str | None = None
    group_id: str | None = None
    status: str = "REVIEW_NEEDED"
    reason: str | None = None
    media_name: str = ""
    video_duration_sec: float = 0.0
    orientation: str = "landscape"
    proxy_video_path: str = ""
    cover_image_path: str = ""
    batch_tag: str | None = None


class BatchUpsertPayload(BaseModel):
    replace_existing: bool = True
    clips: list[ClipUpsertItem] | None = None
    items: list[ClipUpsertItem] | None = None


class SearchClipsPayload(BaseModel):
    query: str = ""
    status: str | None = "ALL"
    roles: list[str] | None = None
    role: str | None = None
    vertical_crop: str | None = None
    batch_tag: str | None = None
    media_id: str | None = None
    group_id: str | None = None
    exclude_group_ids: list[str | None] | None = None
    has_speech: bool | None = None
    skip: int = Field(default=0, ge=0)
    limit: int = Field(default=200, ge=1, le=1000)


class ReviewClipPayload(BaseModel):
    status: str | None = None
    reason: str | None = None
    roles: list[str] | None = None
    role: str | None = None
    vertical_crop: str | None = None
    summary: str | None = None
    limits: list[str] | None = None
    dimensions: dict[str, Any] | None = None
    transcript: str | None = None
    group_id: str | None = None


def _require_local(request: Request) -> None:
    if not is_local_bypass(request):
        raise VideoClipError(
            "video_clips_local_only",
            "16 维视频切片库接口仅在本机开发模式（AM_BYPASS_LOCAL）可用",
            403,
        )


def clip_out(request: Request, doc: dict[str, Any]) -> dict[str, Any]:
    merchant_id = request_merchant_id(request)
    clip_id = str(doc["_id"])
    media_base = f"{merchant_base(merchant_id)}/video-clips/media/{quote(clip_id, safe='')}"
    return {
        "_id": clip_id,
        "id": clip_id,
        "merchant_id": str(doc.get("merchant_id") or merchant_id),
        "media_id": str(doc.get("media_id") or ""),
        "start_sec": float(doc.get("start_sec") or 0.0),
        "end_sec": float(doc.get("end_sec") or 0.0),
        "cover_sec": float(doc.get("cover_sec") or 0.0),
        "roles": store.extract_doc_roles(doc),
        "summary": str(doc.get("summary") or ""),
        "limits": list(doc.get("limits") or []),
        "vertical_crop": str(doc.get("vertical_crop") or ""),
        "dimensions": store.normalize_dimensions(doc.get("dimensions")),
        "transcript": store.normalize_transcript(doc.get("transcript")),
        "search_tokens": list(doc.get("search_tokens") or []),
        "group_id": store.normalize_group_id(doc.get("group_id")),
        "status": str(doc.get("status") or "REVIEW_NEEDED"),
        "reason": doc.get("reason"),
        "updated_time": doc.get("updated_time"),
        "deleted_time": doc.get("deleted_time"),
        "media_name": str(doc.get("media_name") or ""),
        "video_duration_sec": float(doc.get("video_duration_sec") or 0.0),
        "orientation": str(doc.get("orientation") or "landscape"),
        "proxy_video_path": str(doc.get("proxy_video_path") or ""),
        "cover_image_path": str(doc.get("cover_image_path") or ""),
        "batch_tag": doc.get("batch_tag"),
        "proxy_video_url": f"{media_base}/video" if doc.get("proxy_video_path") else None,
        "cover_image_url": f"{media_base}/cover" if doc.get("cover_image_path") else None,
    }


@router.post("/batch-upsert")
def batch_upsert(request: Request, payload: BatchUpsertPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    merchant_id = request_merchant_id(request)
    raw_items = payload.clips if payload.clips is not None else (payload.items or [])
    normalized_items = [item.model_dump(by_alias=True) for item in raw_items]
    result = store.batch_upsert_clips(
        db,
        merchant_id,
        normalized_items,
        replace_existing=payload.replace_existing,
    )
    return {
        "upserted_count": result["upserted_count"],
        "replaced_media_ids": result["replaced_media_ids"],
        "items": [clip_out(request, doc) for doc in result["docs"]],
    }


@router.post("/search")
def search(
    request: Request,
    payload: SearchClipsPayload | None = Body(default=None),
) -> dict[str, Any]:
    _require_local(request)
    body = payload or SearchClipsPayload()
    db = request_db(request)
    result = store.search_clips(
        db,
        query=body.query,
        status=body.status,
        roles=body.roles,
        role=body.role,
        vertical_crop=body.vertical_crop,
        batch_tag=body.batch_tag,
        media_id=body.media_id,
        group_id=body.group_id,
        exclude_group_ids=body.exclude_group_ids,
        has_speech=body.has_speech,
        skip=body.skip,
        limit=body.limit,
    )
    return {
        "items": [clip_out(request, doc) for doc in result["docs"]],
        "total": result["total"],
        "counts": result["counts"],
    }


@router.put("/{clip_id}/review")
def review(request: Request, clip_id: str, payload: ReviewClipPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    updates = {
        field: getattr(payload, field)
        for field in payload.model_fields_set
    }
    updated = store.review_clip(db, clip_id, updates)
    return clip_out(request, updated)


@router.get("/media/{clip_id}/{kind}")
def get_media(request: Request, clip_id: str, kind: str) -> FileResponse:
    _require_local(request)
    db = request_db(request)
    doc = store.get_clip(db, clip_id)
    path, media_type = store.resolve_media_file(doc, kind)
    return FileResponse(
        path,
        media_type=media_type,
        headers={"Cache-Control": "private, max-age=300"},
    )
