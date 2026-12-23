"""Local-only endpoints for UAT -> Prod 4-module visual asset synchronization.

Routes live outside ``/api/merchants/{merchant_id}`` so the operator can pick or enter
any UAT/Prod merchant without importing them into the local workspace catalog.
Every route is strictly gated on local AM bypass; all write routes validate CSRF headers;
session cookies live in memory only and are never written to MongoDB, logs, or reports.
"""

from __future__ import annotations

import json
from typing import Any

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import Response, StreamingResponse
from pydantic import BaseModel, Field

from app.middleware import LOCAL_ORIGINS, WRITE_METHODS, is_local_bypass
from app.services import media_migration as service
from app.services.media_migration import MediaMigrationError

DISABLED_MESSAGE = "UAT → Prod 资产同步仅在本地开发模式开放"


class ImageModuleOptions(BaseModel):
    enabled: bool = True
    limit: int = Field(default=0, ge=0)
    preserve_original: bool = True
    allow_compress_oversize: bool = False
    allow_transcode_unsupported: bool = True
    skip_same_name: bool = False
    sync_metadata_changes: bool = True
    max_body_bytes: int = Field(default=0, ge=0)


class VideoModuleOptions(BaseModel):
    enabled: bool = False
    limit: int = Field(default=0, ge=0)
    prefer_cloud_copy: bool = True
    sync_clips: bool = True
    refresh_changed_clips: bool = True


class TemplateModuleOptions(BaseModel):
    enabled: bool = False
    limit: int = Field(default=0, ge=0)
    prefer_cloud_copy: bool = True
    skip_same_name_size: bool = False


class BrandStyleModuleOptions(BaseModel):
    enabled: bool = False
    sync_settings: bool = True
    sync_styles: bool = True
    overwrite_poster_settings: bool = False
    skip_same_style_name: bool = False


class SyncModulesPayload(BaseModel):
    images: ImageModuleOptions = Field(default_factory=ImageModuleOptions)
    videos: VideoModuleOptions = Field(default_factory=VideoModuleOptions)
    templates: TemplateModuleOptions = Field(default_factory=TemplateModuleOptions)
    brand_style: BrandStyleModuleOptions = Field(default_factory=BrandStyleModuleOptions)


class MigrationPayload(BaseModel):
    uat_base_url: str = ""
    uat_merchant_id: str = ""
    uat_merchant_name: str = ""
    # Sessions travel in memory for this one request/job only; nothing persists them.
    uat_cookie: str = ""
    prod_base_url: str = ""
    prod_merchant_id: str = ""
    prod_merchant_name: str = ""
    prod_cookie: str = ""
    # Legacy V1 flat flags (kept for backward compatibility; default skip_same_name is now False).
    skip_same_name: bool = False
    force: bool = False
    reupload_deleted: bool = False
    prefer_cloud_copy: bool = True
    allow_compress_oversize: bool = False
    allow_transcode_unsupported: bool = True
    sync_metadata_changes: bool = True
    trigger_mode: str = ""
    max_body_bytes: int = Field(default=0, ge=0)
    limit: int = Field(default=0, ge=0)
    # V2 4-module configuration (optional; omitting runs V1 images-only).
    modules: SyncModulesPayload | None = None
    selected_items: dict[str, list[str]] | None = None


class VerifyAuthPayload(BaseModel):
    side: str = "both"  # "both" | "uat" | "prod"
    uat_base_url: str = ""
    uat_cookie: str = ""
    prod_base_url: str = ""
    prod_cookie: str = ""
    keyword: str = ""


class OrcaCookiePayload(BaseModel):
    base_url: str = ""


class TemplateTaggingStatusPayload(BaseModel):
    prod_base_url: str = ""
    prod_merchant_id: str = ""
    prod_cookie: str = ""


class RetryFailedPayload(BaseModel):
    uat_cookie: str = ""
    prod_cookie: str = ""
    uat_base_url: str = ""
    uat_merchant_id: str = ""
    uat_merchant_name: str = ""
    prod_base_url: str = ""
    prod_merchant_id: str = ""
    prod_merchant_name: str = ""
    force: bool | None = None
    reupload_deleted: bool | None = None
    prefer_cloud_copy: bool | None = None


def guard(request: Request) -> None:
    """Reject anything a deployed site could reach, before the body is even read."""
    if not is_local_bypass(request):
        raise MediaMigrationError("media_migration_disabled", DISABLED_MESSAGE, 404)
    if request.method.upper() not in WRITE_METHODS:
        return
    settings = request.app.state.settings
    origin = request.headers.get("origin")
    local_origin = str(settings.social_media_origin or "").rstrip("/")
    if origin not in LOCAL_ORIGINS and origin != local_origin:
        raise MediaMigrationError("csrf_origin_rejected", "写请求来源不受信任", 403)
    if request.headers.get("x-media-request") != "1":
        raise MediaMigrationError("csrf_header_required", "写请求缺少 X-Media-Request 头", 403)


router = APIRouter(
    prefix="/api/media-migration",
    tags=["media-migration"],
    dependencies=[Depends(guard)],
)


def _transport(request: Request) -> Any:
    return getattr(request.app.state, "media_migration_transport", None)


def _settings(request: Request):
    return request.app.state.settings


def _db(request: Request):
    return request.app.state.raw_db


@router.get("/defaults")
def get_defaults(request: Request) -> dict[str, Any]:
    return service.defaults(_settings(request))


@router.post("/verify-auth")
def verify_auth(payload: VerifyAuthPayload, request: Request) -> dict[str, Any]:
    return service.verify_auth(payload.model_dump(), transport=_transport(request))


@router.post("/merchants")
def search_merchants(payload: VerifyAuthPayload, request: Request) -> dict[str, Any]:
    return service.verify_auth(payload.model_dump(), transport=_transport(request))


@router.post("/orca-cookie")
def read_orca_cookie(payload: OrcaCookiePayload) -> dict[str, Any]:
    return service.read_orca_cookie(payload.base_url)


@router.post("/template-tagging-status")
def template_tagging_status(
    payload: TemplateTaggingStatusPayload, request: Request
) -> dict[str, Any]:
    return service.template_tagging_status(payload.model_dump(), transport=_transport(request))


@router.post("/preview")
def preview_migration(payload: MigrationPayload, request: Request) -> dict[str, Any]:
    return service.preview(
        _settings(request),
        _db(request),
        payload.model_dump(exclude_none=True),
        transport=_transport(request),
    )


@router.get("/jobs")
def list_migration_jobs(
    request: Request,
    uat_merchant_id: str = "",
    prod_merchant_id: str = "",
    limit: int = Query(default=20, ge=1, le=100),
) -> dict[str, Any]:
    return service.list_jobs(
        _db(request),
        uat_merchant_id=uat_merchant_id,
        prod_merchant_id=prod_merchant_id,
        limit=limit,
    )


@router.post("/jobs")
def start_migration_job(payload: MigrationPayload, request: Request) -> dict[str, Any]:
    return service.start_job(
        _settings(request),
        _db(request),
        payload.model_dump(exclude_none=True),
        transport=_transport(request),
    )


@router.get("/jobs/{job_id}")
def get_migration_job(
    job_id: str,
    request: Request,
    after_seq: int | None = Query(default=None, ge=0),
    include_items: bool = Query(default=True),
) -> dict[str, Any]:
    return service.get_job(
        _db(request),
        job_id,
        after_seq=after_seq,
        include_items=include_items,
    )


@router.get("/jobs/{job_id}/events")
def stream_migration_job_events(
    job_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
) -> StreamingResponse:
    # Validate job exists before opening the SSE stream.
    service.get_job(_db(request), job_id, include_items=False)
    return StreamingResponse(
        service.iter_sse_events(_db(request), job_id, after_seq=after_seq),
        media_type="text/event-stream",
        headers={
            "Cache-Control": "no-cache",
            "Connection": "keep-alive",
            "X-Accel-Buffering": "no",
        },
    )


@router.get("/jobs/{job_id}/items")
def list_migration_job_items(
    job_id: str,
    request: Request,
    module: str = "",
    status: str = "",
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=200, ge=1, le=1000),
) -> dict[str, Any]:
    return service.get_job_items(
        _db(request),
        job_id,
        module=module,
        status=status,
        skip=skip,
        limit=limit,
    )


@router.get("/jobs/{job_id}/logs")
def list_migration_job_logs(
    job_id: str,
    request: Request,
    after_seq: int = Query(default=0, ge=0),
    module: str = "",
    level: str = "",
    status: str = "",
    limit: int = Query(default=500, ge=1, le=2000),
) -> dict[str, Any]:
    return service.get_job_logs(
        _db(request),
        job_id,
        after_seq=after_seq,
        module=module,
        level=level,
        status=status,
        limit=limit,
    )


@router.post("/jobs/{job_id}/cancel")
def cancel_migration_job(job_id: str, request: Request) -> dict[str, Any]:
    return service.cancel_job(_db(request), job_id)


@router.post("/jobs/{job_id}/retry-failed")
def retry_migration_failed(
    job_id: str,
    payload: RetryFailedPayload,
    request: Request,
) -> dict[str, Any]:
    return service.retry_failed_job(
        _settings(request),
        _db(request),
        job_id,
        payload.model_dump(exclude_none=True),
        transport=_transport(request),
    )


@router.get("/jobs/{job_id}/report")
def download_migration_report(job_id: str, request: Request) -> Response:
    report = service.build_job_report(_db(request), job_id)
    content = json.dumps(report, ensure_ascii=False, indent=2)
    filename = f"asset-sync-report-{report['job_id']}.json"
    return Response(
        content=content,
        media_type="application/json; charset=utf-8",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
