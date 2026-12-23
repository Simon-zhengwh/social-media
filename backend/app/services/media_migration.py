"""Backward-compatible facade for UAT -> Prod 4-module asset synchronization.

Core implementation lives under ``app.services.asset_sync``. Existing callers,
tests, and index initialization in ``app.main`` import collection constants,
``MediaMigrationError``, V1 helpers, and job lifecycle entrypoints from this module.
"""

from __future__ import annotations

from typing import Any

from app.config import Settings
from app.services.asset_sync import am_gateway, azure_uploader, engine, ledger, sync_images
from app.services.asset_sync.engine import (
    build_job_report,
    cancel_job,
    defaults,
    get_job,
    get_job_items,
    get_job_logs,
    iter_sse_events,
    list_jobs,
    mark_interrupted,
    plan_all as plan,
    preview,
    public_preview,
    read_orca_cookie,
    reset_jobs,
    retry_failed_job,
    run_job,
    start_job,
    template_tagging_status,
    verify_auth,
)
from app.services.asset_sync.errors import (
    ACTIVE_STATUSES,
    ASSET_ITEM_COLLECTION,
    AUTH_CODES,
    DEFAULT_PROD_BASE_URL,
    DEFAULT_UAT_BASE_URL,
    INTERRUPTED_MESSAGE,
    ITEM_COLLECTION,
    JOB_COLLECTION,
    JOB_ITEM_COLLECTION,
    LOG_COLLECTION,
    MODULE_ORDER,
    MONGO_UNAVAILABLE_MESSAGE,
    MediaMigrationError,
    MigrationSpec,
    now,
    validate_cookie as _cookie,
)
from app.services.asset_sync.ledger import (
    load_image_ledger as load_ledger,
    record_image_item as record_item,
    serialize_job,
    serialize_job_summary,
    serialize_module_states,
)
from app.services.asset_sync.sync_images import (
    FORMAT_SUFFIX,
    SUFFIX_FORMAT,
    SUPPORTED_FORMATS,
    download_image_bytes as download_image,
    prepare_image_upload,
    upload_raw_max_bytes,
)
from app.services.material_filter_uat_sync import session_cookie


def upload_body_max_bytes(settings: Settings) -> int:
    """V1-compatible helper: raw image byte budget that fits AM's JSON body limit."""
    return upload_raw_max_bytes(int(settings.am_upload_max_body_bytes))


def prepare_upload(
    data: bytes,
    item: dict[str, Any],
    settings: Settings,
    *,
    allow_compress_oversize: bool = True,
    allow_transcode_unsupported: bool = True,
) -> tuple[bytes, str, str]:
    """V1-compatible 3-tuple wrapper around ``prepare_image_upload``.

    Returns ``(bytes, media_library_format, filename)``. V2 sync code calls
    ``sync_images.prepare_image_upload`` directly with explicit opt-in compression flags.
    """
    prepared, media_format, filename, _ = prepare_image_upload(
        data,
        item,
        max_body_bytes=int(settings.am_upload_max_body_bytes),
        allow_compress_oversize=allow_compress_oversize,
        allow_transcode_unsupported=allow_transcode_unsupported,
    )
    return prepared, media_format, filename


__all__ = [
    "ACTIVE_STATUSES",
    "ASSET_ITEM_COLLECTION",
    "AUTH_CODES",
    "DEFAULT_PROD_BASE_URL",
    "DEFAULT_UAT_BASE_URL",
    "FORMAT_SUFFIX",
    "INTERRUPTED_MESSAGE",
    "ITEM_COLLECTION",
    "JOB_COLLECTION",
    "JOB_ITEM_COLLECTION",
    "LOG_COLLECTION",
    "MODULE_ORDER",
    "MONGO_UNAVAILABLE_MESSAGE",
    "MediaMigrationError",
    "MigrationSpec",
    "SUFFIX_FORMAT",
    "SUPPORTED_FORMATS",
    "_cookie",
    "am_gateway",
    "azure_uploader",
    "build_job_report",
    "cancel_job",
    "defaults",
    "download_image",
    "engine",
    "get_job",
    "get_job_items",
    "get_job_logs",
    "iter_sse_events",
    "ledger",
    "list_jobs",
    "load_ledger",
    "mark_interrupted",
    "now",
    "plan",
    "prepare_image_upload",
    "prepare_upload",
    "preview",
    "public_preview",
    "read_orca_cookie",
    "record_item",
    "reset_jobs",
    "retry_failed_job",
    "run_job",
    "serialize_job",
    "serialize_job_summary",
    "serialize_module_states",
    "session_cookie",
    "start_job",
    "sync_images",
    "template_tagging_status",
    "upload_body_max_bytes",
    "upload_raw_max_bytes",
    "verify_auth",
]
