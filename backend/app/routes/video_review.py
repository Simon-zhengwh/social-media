from __future__ import annotations

import hashlib
import json
import os
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, File, Form, Request, UploadFile
from fastapi.responses import FileResponse, Response, StreamingResponse
from pydantic import BaseModel, Field

from app.request_context import request_db, request_merchant_id, request_store
from app.services import video_review as service

router = APIRouter(prefix="/video-review", tags=["video-review"])

UPLOAD_CHUNK_BYTES = 1024 * 1024


class BatchItemPayload(BaseModel):
    item_id: str = Field(min_length=1, max_length=80)
    order: int | None = None
    title: str = Field(default="", max_length=160)
    subtitle: str = Field(default="", max_length=240)
    platform: str = Field(default="", max_length=40)
    template_tag: str = Field(default="", max_length=80)
    script_text: str | None = None
    storyboard_text: str | None = None
    qa_summary: Any = None
    current_version_id: str | None = None


class BatchUpsertPayload(BaseModel):
    id: str | None = None
    slug: str = Field(min_length=1, max_length=80)
    title: str = Field(min_length=1, max_length=160)
    description: str | None = ""
    status: str = "open"
    items: list[BatchItemPayload] | None = None


class BatchPatchPayload(BaseModel):
    title: str | None = None
    description: str | None = None
    status: str | None = None
    items: list[BatchItemPayload] | None = None


class FeedbackSegmentPayload(BaseModel):
    start_sec: float = Field(ge=0.0, le=86400.0)
    end_sec: float | None = Field(default=None, ge=0.0, le=86400.0)


class FeedbackCreatePayload(BaseModel):
    version_id: str | None = None
    timestamp_sec: float | None = Field(default=None, ge=0.0, le=86400.0)
    end_sec: float | None = Field(default=None, ge=0.0, le=86400.0)
    segments: list[FeedbackSegmentPayload] | None = None
    author_name: str = Field(default="", max_length=40)
    category_tags: list[str] = Field(default_factory=list, max_length=12)
    scope: str = "this_video"
    comment: str = Field(min_length=1, max_length=2000)


def _viewer_info(request: Request) -> dict[str, Any]:
    state = getattr(request, "state", None)
    actor = getattr(state, "actor", None) or {}
    if not actor and state is not None:
        actor = getattr(state, "merchant_context", None) or {}
    user_id = str(actor.get("user_id") or "anonymous").strip() or "anonymous"
    user_name = str(actor.get("user_name") or "").strip()
    is_authenticated = bool(
        actor.get("authenticated", user_id != "anonymous")
        and user_id != "anonymous"
        and user_name
    )
    settings = getattr(request.app.state, "settings", None)
    am_base_url = str(getattr(settings, "am_base_url", "") or "").strip().rstrip("/")
    login_url = f"{am_base_url}/" if am_base_url else None
    return {
        "authenticated": is_authenticated,
        "user_id": user_id if is_authenticated else "anonymous",
        "user_name": user_name if is_authenticated else "",
        "email": str(actor.get("email") or "").strip() if is_authenticated else "",
        "login_url": login_url,
    }


class FeedbackPatchPayload(BaseModel):
    status: str | None = None
    scope: str | None = None
    comment: str | None = None
    author_name: str | None = None
    category_tags: list[str] | None = None
    timestamp_sec: float | None = Field(default=None, ge=0.0, le=86400.0)
    end_sec: float | None = Field(default=None, ge=0.0, le=86400.0)
    segments: list[FeedbackSegmentPayload] | None = None


def _parse_json_field(raw: str | None) -> Any:
    text = str(raw or "").strip()
    if not text:
        return None
    try:
        return json.loads(text)
    except ValueError as exc:
        raise service.VideoReviewError(400, "invalid_json", "qa_snapshot 不是有效的 JSON") from exc


async def _stream_upload_to_temp(
    upload: UploadFile,
    *,
    max_bytes: int,
    suffix: str,
) -> tuple[Path, int, str]:
    handle = tempfile.NamedTemporaryFile(delete=False, suffix=suffix)
    path = Path(handle.name)
    hasher = hashlib.sha256()
    size = 0
    try:
        while True:
            chunk = await upload.read(UPLOAD_CHUNK_BYTES)
            if not chunk:
                break
            size += len(chunk)
            if size > max_bytes:
                limit_mb = max_bytes / 1_000_000
                raise service.VideoReviewError(
                    413,
                    "video_too_large",
                    f"视频大小超过限制（最大 {limit_mb:.0f} MB）",
                )
            hasher.update(chunk)
            handle.write(chunk)
        handle.flush()
        os.fsync(handle.fileno())
        handle.close()
        if size == 0:
            raise service.VideoReviewError(400, "empty_video", "上传的视频文件为空")
        return path, size, hasher.hexdigest()
    except Exception:
        handle.close()
        path.unlink(missing_ok=True)
        raise


@router.get("/videos")
def list_videos(request: Request):
    result = service.list_videos(request_db(request))
    result["viewer"] = _viewer_info(request)
    return result


@router.get("/export")
def export_videos(request: Request, item_id: str | None = None):
    return service.export_videos(
        request_db(request),
        request_merchant_id(request),
        item_id=item_id,
    )


@router.get("/batches")
def list_batches(request: Request):
    result = service.list_batches(request_db(request))
    result["viewer"] = _viewer_info(request)
    return result


@router.post("/batches")
def upsert_batch(payload: BatchUpsertPayload, request: Request):
    result = service.upsert_batch(request_db(request), payload.model_dump())
    result["viewer"] = _viewer_info(request)
    return result


@router.get("/batches/{batch_ref}")
def get_batch(batch_ref: str, request: Request):
    result = service.get_batch_detail(request_db(request), batch_ref)
    result["viewer"] = _viewer_info(request)
    return result


@router.patch("/batches/{batch_ref}")
def patch_batch(batch_ref: str, payload: BatchPatchPayload, request: Request):
    return service.patch_batch(
        request_db(request),
        batch_ref,
        payload.model_dump(exclude_unset=True),
    )


@router.post("/batches/{batch_ref}/items/{item_id}/versions", status_code=201)
async def upload_version(
    batch_ref: str,
    item_id: str,
    request: Request,
    video: UploadFile = File(...),
    no_bgm_video: UploadFile | None = File(default=None),
    preview_video: UploadFile | None = File(default=None),
    label: str = Form(default=""),
    change_note: str = Form(default=""),
    duration_sec: float | None = Form(default=None),
    width: int | None = Form(default=None),
    height: int | None = Form(default=None),
    script_snapshot: str = Form(default=""),
    storyboard_snapshot: str = Form(default=""),
    qa_snapshot: str = Form(default=""),
    replace_version: int | None = Form(default=None),
):
    settings = request.app.state.settings
    max_bytes = int(getattr(settings, "max_video_review_bytes", 100_000_000))
    filename = video.filename or "video.mp4"
    suffix = Path(filename).suffix.lower() or ".mp4"
    qa_obj = _parse_json_field(qa_snapshot)

    video_path: Path | None = None
    no_bgm_path: Path | None = None
    preview_path: Path | None = None
    try:
        video_path, size_bytes, sha256_hex = await _stream_upload_to_temp(
            video, max_bytes=max_bytes, suffix=suffix
        )
        no_bgm_filename = ""
        if no_bgm_video is not None and (no_bgm_video.filename or ""):
            no_bgm_filename = no_bgm_video.filename or "no_bgm.mp4"
            nb_suffix = Path(no_bgm_filename).suffix.lower() or ".mp4"
            no_bgm_path, _, _ = await _stream_upload_to_temp(
                no_bgm_video, max_bytes=max_bytes, suffix=nb_suffix
            )
        preview_filename = ""
        preview_content_type = "video/mp4"
        preview_size_bytes: int | None = None
        if preview_video is not None and (preview_video.filename or ""):
            preview_filename = preview_video.filename or "preview.mp4"
            preview_content_type = preview_video.content_type or "video/mp4"
            pv_suffix = Path(preview_filename).suffix.lower() or ".mp4"
            preview_path, preview_size_bytes, _ = await _stream_upload_to_temp(
                preview_video, max_bytes=max_bytes, suffix=pv_suffix
            )
        return service.create_version(
            request_db(request),
            request_store(request),
            merchant_id=request_merchant_id(request),
            batch_ref=batch_ref,
            item_id=item_id,
            video_path=video_path,
            original_filename=filename,
            content_type=video.content_type or "video/mp4",
            size_bytes=size_bytes,
            sha256_hex=sha256_hex,
            label=label,
            change_note=change_note,
            duration_sec=duration_sec,
            width=width,
            height=height,
            script_snapshot=script_snapshot,
            storyboard_snapshot=storyboard_snapshot,
            qa_snapshot=qa_obj,
            no_bgm_path=no_bgm_path,
            no_bgm_filename=no_bgm_filename,
            preview_path=preview_path,
            preview_filename=preview_filename,
            preview_content_type=preview_content_type,
            preview_size_bytes=preview_size_bytes,
            replace_version=replace_version,
        )
    finally:
        if video_path is not None:
            video_path.unlink(missing_ok=True)
        if no_bgm_path is not None:
            no_bgm_path.unlink(missing_ok=True)
        if preview_path is not None:
            preview_path.unlink(missing_ok=True)


@router.post("/batches/{batch_ref}/items/{item_id}/versions/{version_id}/preview")
async def upload_version_preview(
    batch_ref: str,
    item_id: str,
    version_id: str,
    request: Request,
    preview_video: UploadFile = File(...),
):
    settings = request.app.state.settings
    max_bytes = int(getattr(settings, "max_video_review_bytes", 100_000_000))
    filename = preview_video.filename or "preview.mp4"
    suffix = Path(filename).suffix.lower() or ".mp4"
    preview_path: Path | None = None
    try:
        preview_path, size_bytes, _ = await _stream_upload_to_temp(
            preview_video, max_bytes=max_bytes, suffix=suffix
        )
        return service.attach_version_preview(
            request_db(request),
            request_store(request),
            merchant_id=request_merchant_id(request),
            batch_ref=batch_ref,
            item_id=item_id,
            version_id=version_id,
            preview_path=preview_path,
            original_filename=filename,
            content_type=preview_video.content_type or "video/mp4",
            size_bytes=size_bytes,
        )
    finally:
        if preview_path is not None:
            preview_path.unlink(missing_ok=True)


@router.api_route("/versions/{version_id}/media", methods=["GET", "HEAD"])
async def get_version_media(version_id: str, request: Request, variant: str = "preview"):
    local_path, remote_url, resolved_variant = service.resolve_version_media(
        request_db(request),
        request_store(request),
        version_id,
        variant=variant,
    )
    requested_preview = (str(variant or "preview").strip().lower() or "preview") == "preview"
    cache_control = (
        "public, max-age=60"
        if requested_preview and resolved_variant != "preview"
        else "public, max-age=3600"
    )
    if local_path is not None:
        return FileResponse(
            local_path,
            media_type="video/mp4",
            headers={
                "X-Video-Variant": resolved_variant,
                "Cache-Control": cache_control,
            },
        )

    upstream_headers: dict[str, str] = {"x-ms-version": "2020-10-02"}
    range_header = request.headers.get("range")
    if range_header:
        upstream_headers["Range"] = range_header
    if_range = request.headers.get("if-range")
    if if_range:
        upstream_headers["If-Range"] = if_range

    client = httpx.AsyncClient(timeout=httpx.Timeout(connect=10.0, read=120.0, write=30.0, pool=10.0), follow_redirects=True)
    if request.method == "HEAD":
        try:
            upstream = await client.head(str(remote_url), headers=upstream_headers)
        finally:
            await client.aclose()
        out_headers = {"Accept-Ranges": "bytes", "X-Video-Variant": resolved_variant}
        for key in ("content-type", "content-length", "content-range", "etag", "last-modified"):
            if key in upstream.headers:
                out_headers[key] = upstream.headers[key]
        out_headers.setdefault("content-type", "video/mp4")
        out_headers["Cache-Control"] = cache_control
        return Response(status_code=upstream.status_code, headers=out_headers)

    try:
        req = client.build_request("GET", str(remote_url), headers=upstream_headers)
        upstream = await client.send(req, stream=True)
    except Exception:
        await client.aclose()
        raise
    out_headers = {"Accept-Ranges": "bytes", "X-Video-Variant": resolved_variant}
    for key in ("content-type", "content-length", "content-range", "etag", "last-modified"):
        if key in upstream.headers:
            out_headers[key] = upstream.headers[key]
    out_headers.setdefault("content-type", "video/mp4")
    out_headers["Cache-Control"] = cache_control

    async def _stream():
        try:
            async for chunk in upstream.aiter_bytes(chunk_size=262144):
                yield chunk
        finally:
            await upstream.aclose()
            await client.aclose()

    return StreamingResponse(
        _stream(),
        status_code=upstream.status_code,
        headers=out_headers,
    )


@router.post("/batches/{batch_ref}/items/{item_id}/feedback", status_code=201)
def create_feedback(
    batch_ref: str,
    item_id: str,
    payload: FeedbackCreatePayload,
    request: Request,
):
    return service.create_feedback(
        request_db(request),
        batch_ref=batch_ref,
        item_id=item_id,
        payload=payload.model_dump(),
        viewer=_viewer_info(request),
    )


@router.patch("/feedback/{feedback_id}")
def patch_feedback(
    feedback_id: str,
    payload: FeedbackPatchPayload,
    request: Request,
):
    return service.update_feedback(
        request_db(request),
        feedback_id,
        payload.model_dump(exclude_unset=True),
    )


@router.delete("/feedback/{feedback_id}")
def delete_feedback(feedback_id: str, request: Request):
    service.delete_feedback(request_db(request), feedback_id)
    return {"ok": True}


@router.get("/batches/{batch_ref}/export")
def export_batch(batch_ref: str, request: Request):
    return service.export_batch(
        request_db(request),
        request_merchant_id(request),
        batch_ref,
    )


@router.get("/export-rules")
def export_rules(request: Request):
    return service.export_long_term_rules(
        request_db(request),
        request_merchant_id(request),
    )
