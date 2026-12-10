"""Merchant-scoped local-only API for video material filtering, slicing, and 4D tagging."""

from __future__ import annotations

from typing import Any
from urllib.parse import quote

from fastapi import APIRouter, Query, Request
from fastapi.responses import FileResponse, Response
from pydantic import BaseModel, Field

from app.api_paths import merchant_base
from app.middleware import is_local_bypass
from app.request_context import request_db, request_merchant_id
from app.services import video_classifier as classifier
from app.services import video_filter_runner as runner
from app.services import video_filter_uat_sync as uat_sync
from app.services import video_filters as store
from app.services.video_filters import VideoFilterError
from app.time_utils import utc_iso

router = APIRouter(prefix="/video-material-filters", tags=["video-material-filters"])


class FolderCreate(BaseModel):
    input: str


class FolderRename(BaseModel):
    display_name: str


class RuleInput(BaseModel):
    id: str = ""
    text: str
    interpretation: str = ""


class PitfallInput(BaseModel):
    id: str
    enabled: bool = False


class SchemeCreate(BaseModel):
    name: str
    rules: list[RuleInput] | None = None
    pitfalls: list[PitfallInput] | None = None
    recursive: bool = True
    subpath_filter: str = ""
    output_root: str = ""
    model: str = ""
    menu_version: str = ""
    menu: dict[str, Any] | None = None


class SchemeClone(BaseModel):
    name: str = ""
    rules: list[RuleInput] | None = None
    pitfalls: list[PitfallInput] | None = None
    recursive: bool | None = None
    subpath_filter: str | None = None
    model: str | None = None


class RunCreate(BaseModel):
    request_id: str = ""
    limit: int | None = Field(default=None, ge=1, le=200)
    subpath_filter: str = ""


class ClipMetadataPayload(BaseModel):
    display_name: str | None = None
    tags_zh: list[str] | None = None
    audio_type: str | None = None


class PickPayload(BaseModel):
    picked: bool = True


class ReviewPayload(BaseModel):
    decision: str


class SyncUatPayload(BaseModel):
    cookie: str = ""
    scope: str = "curated"
    limit: int = Field(default=50, ge=0, le=2000)
    dry_run: bool = False
    force: bool = False
    am_base_url: str = ""
    send_keywords: bool = True


def _require_local(request: Request) -> None:
    if not is_local_bypass(request):
        raise VideoFilterError(
            "video_material_filters_local_only",
            "视频素材筛选只在本机开发模式（AM_BYPASS_LOCAL）可用",
            403,
        )


def folder_out(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc["_id"],
        "display_name": doc.get("display_name") or "",
        "original_input": doc.get("original_input") or "",
        "source_root": doc.get("source_root") or "",
        "source_kind": doc.get("source_kind") or "smb",
        "created_at": utc_iso(doc.get("created_at")),
    }


def scheme_out(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc["_id"],
        "folder_id": doc.get("folder_id"),
        "name": doc.get("name") or "",
        "recursive": bool(doc.get("recursive", True)),
        "subpath_filter": doc.get("subpath_filter") or "",
        "rules": [
            {
                "id": str(r.get("id") or ""),
                "text": str(r.get("text") or ""),
                "interpretation": str(r.get("interpretation") or ""),
            }
            for r in doc.get("rules") or []
            if isinstance(r, dict)
        ],
        "pitfalls": [
            {
                "id": str(p.get("id") or ""),
                "label": str(p.get("label") or ""),
                "text": str(p.get("text") or ""),
                "interpretation": str(p.get("interpretation") or ""),
                "enabled": bool(p.get("enabled")),
            }
            for p in doc.get("pitfalls") or []
            if isinstance(p, dict)
        ],
        "output_root": doc.get("output_root") or "",
        "model": doc.get("model") or "",
        "prompt_version": doc.get("prompt_version") or "",
        "menu_version": doc.get("menu_version"),
        "active_run_id": doc.get("active_run_id"),
        "created_at": utc_iso(doc.get("created_at")),
    }


def run_out(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": doc["_id"],
        "scheme_id": doc.get("scheme_id"),
        "status": doc.get("status"),
        "limit": doc.get("limit"),
        "subpath_filter": doc.get("subpath_filter") or "",
        "current_file": doc.get("current_file") or "",
        "counters": doc.get("counters") or store.empty_counters(),
        "error": doc.get("error"),
        "item_errors": [
            {
                "path": item.get("path"),
                "message": item.get("message"),
                "at": utc_iso(item.get("at")),
            }
            for item in doc.get("item_errors") or []
            if isinstance(item, dict)
        ],
        "created_at": utc_iso(doc.get("created_at")),
        "started_at": utc_iso(doc.get("started_at")),
        "finished_at": utc_iso(doc.get("finished_at")),
    }


def clip_out(request: Request, doc: dict[str, Any]) -> dict[str, Any]:
    merchant_id = request_merchant_id(request)
    base = f"{merchant_base(merchant_id)}/video-material-filters/clips/{quote(str(doc['_id']), safe='')}"
    return {
        "id": doc["_id"],
        "short_id": doc.get("short_id") or "",
        "scheme_id": doc.get("scheme_id"),
        "file_id": doc.get("file_id"),
        "source_rel_path": doc.get("source_rel_path") or "",
        "original_name": doc.get("original_name") or "",
        "source_sha256": doc.get("source_sha256") or "",
        "source_size": int(doc.get("source_size") or 0),
        "duplicate_source_paths": list(doc.get("duplicate_source_paths") or []),
        "start_sec": float(doc.get("start_sec") or 0.0),
        "end_sec": float(doc.get("end_sec") or 0.0),
        "duration_sec": float(doc.get("duration_sec") or 0.0),
        "removed_dirty_ranges": list(doc.get("removed_dirty_ranges") or []),
        # 4D tags
        "category": doc.get("category") or "",
        "naming_status": doc.get("naming_status") or "generated",
        "selected_menu_id": doc.get("selected_menu_id"),
        "candidate_menu_ids": list(doc.get("candidate_menu_ids") or []),
        "name_zh": doc.get("name_zh") or "",
        "name_en": doc.get("name_en"),
        "display_name": doc.get("display_name") or "",
        "tags_zh": list(doc.get("tags_zh") or []),
        "tags_en": list(doc.get("tags_en") or []),
        "summary": doc.get("summary") or "",
        "actions": list(doc.get("actions") or []),
        "shot_size": doc.get("shot_size") or "",
        "camera_motion": doc.get("camera_motion") or "",
        "camera_angle": doc.get("camera_angle") or "",
        "mood_lighting": list(doc.get("mood_lighting") or []),
        "suggested_roles": list(doc.get("suggested_roles") or []),
        "quality_score": int(doc.get("quality_score") or 0),
        "audio_type": doc.get("audio_type") or "",
        "orientation": doc.get("orientation") or "landscape",
        "aspect_ratio": doc.get("aspect_ratio") or "16:9",
        "width": int(doc.get("width") or 0),
        "height": int(doc.get("height") or 0),
        "fps": float(doc.get("fps") or 0.0),
        "codec_name": doc.get("codec_name") or "",
        "pix_fmt": doc.get("pix_fmt") or "",
        "is_hdr": bool(doc.get("is_hdr")),
        "color_transfer": doc.get("color_transfer") or "",
        "rotation": int(doc.get("rotation") or 0),
        # Decisions & grouping
        "rules": list(doc.get("rules") or []),
        "decision": doc.get("decision"),
        "model_decision": doc.get("model_decision"),
        "human_decision": doc.get("human_decision"),
        "effective_decision": doc.get("effective_decision"),
        "manual_pick": bool(doc.get("manual_pick")),
        "picked_at": utc_iso(doc.get("picked_at")),
        "group_id": doc.get("group_id"),
        "group_title": doc.get("group_title"),
        "model": doc.get("model"),
        "token_usage": doc.get("token_usage") or {},
        "export_status": doc.get("export_status") or "none",
        "hd_output_name": doc.get("hd_output_name"),
        "uat_am_media_library_id": doc.get("uat_am_media_library_id"),
        "uat_am_media_url": doc.get("uat_am_media_url"),
        "uat_synced_at": utc_iso(doc.get("uat_synced_at")),
        "uat_sync_error": doc.get("uat_sync_error"),
        "error": doc.get("error"),
        "thumbnail_url": f"{base}/thumbnail" if doc.get("thumbnail_path") else None,
        "proxy_url": f"{base}/proxy" if doc.get("proxy_path") else None,
        "created_at": utc_iso(doc.get("created_at")),
        "updated_at": utc_iso(doc.get("updated_at")),
    }


@router.get("/defaults")
def get_defaults(request: Request) -> dict[str, Any]:
    _require_local(request)
    settings = request.app.state.settings
    return {
        "rules": store.default_rules(),
        "pitfalls": store.default_pitfalls(),
        "model": settings.video_filter_model,
        "fallback_model": settings.video_filter_fallback_model,
        "output_root": store.default_output_root(settings),
        "categories": list(classifier.CATEGORIES),
        "orientations": ["landscape", "portrait", "square"],
        "suggested_roles": list(classifier.SUGGESTED_ROLES),
        "audio_types": list(classifier.AUDIO_TYPES),
    }


@router.get("/menus")
def list_menus(request: Request) -> dict[str, Any]:
    _require_local(request)
    menus = store.list_available_menus(request_db(request), request_merchant_id(request))
    return {
        "items": [
            {
                "menu_version": m["menu_version"],
                "label": m["label"],
                "item_count": m["item_count"],
                "ambiguity_count": m["ambiguity_count"],
            }
            for m in menus
        ]
    }


@router.get("/folders")
def list_folders(request: Request) -> dict[str, Any]:
    _require_local(request)
    items = [folder_out(doc) for doc in store.list_folders(request_db(request))]
    return {"items": items, "total": len(items)}


@router.post("/folders", status_code=201)
def add_folder(request: Request, payload: FolderCreate) -> dict[str, Any]:
    _require_local(request)
    folder, created = store.add_folder(request_db(request), payload.input)
    return {**folder_out(folder), "created": created}


@router.patch("/folders/{folder_id}")
def rename_folder(request: Request, folder_id: str, payload: FolderRename) -> dict[str, Any]:
    _require_local(request)
    folder = store.rename_folder(request_db(request), folder_id, payload.display_name)
    return folder_out(folder)


@router.delete("/folders/{folder_id}")
def delete_folder(request: Request, folder_id: str, purge_local: bool = False) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    folder = store.get_folder(db, folder_id)
    deleted = store.delete_folder(db, request.app.state.settings, folder, purge_local=purge_local)
    return {"deleted": folder_id, "purge_local": purge_local, **deleted}


@router.get("/folders/{folder_id}/schemes")
def list_schemes(request: Request, folder_id: str) -> dict[str, Any]:
    _require_local(request)
    items = [scheme_out(doc) for doc in store.list_schemes(request_db(request), folder_id)]
    return {"items": items, "total": len(items)}


@router.post("/folders/{folder_id}/schemes", status_code=201)
def create_scheme(request: Request, folder_id: str, payload: SchemeCreate) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    folder = store.get_folder(db, folder_id)
    scheme = store.create_scheme(
        db,
        request.app.state.settings,
        folder,
        name=payload.name,
        rules=[r.model_dump() for r in payload.rules] if payload.rules is not None else None,
        pitfalls=[p.model_dump() for p in payload.pitfalls] if payload.pitfalls is not None else None,
        recursive=payload.recursive,
        subpath_filter=payload.subpath_filter,
        output_root=payload.output_root,
        model=payload.model,
        menu_version=payload.menu_version,
        menu=payload.menu,
    )
    return scheme_out(scheme)


@router.get("/schemes/{scheme_id}")
def get_scheme(request: Request, scheme_id: str) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    last_run = store.scheme_last_run(db, scheme_id)
    return {
        **scheme_out(scheme),
        "last_run": run_out(last_run) if last_run else None,
    }


@router.post("/schemes/{scheme_id}/clone", status_code=201)
def clone_scheme(request: Request, scheme_id: str, payload: SchemeClone) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    cloned = store.clone_scheme(
        db,
        request.app.state.settings,
        scheme,
        name=payload.name,
        rules=[r.model_dump() for r in payload.rules] if payload.rules is not None else None,
        pitfalls=[p.model_dump() for p in payload.pitfalls] if payload.pitfalls is not None else None,
        recursive=payload.recursive,
        subpath_filter=payload.subpath_filter,
        model=payload.model,
    )
    return scheme_out(cloned)


@router.delete("/schemes/{scheme_id}")
def delete_scheme(request: Request, scheme_id: str, purge_local: bool = False) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    return store.delete_scheme(db, request.app.state.settings, scheme, purge_local=purge_local)


@router.post("/schemes/{scheme_id}/runs", status_code=202)
def start_run(request: Request, scheme_id: str, payload: RunCreate) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    run = runner.start_run(
        db,
        request.app.state.settings,
        request.app.state.core_ai,
        scheme,
        request_id=payload.request_id,
        limit=payload.limit,
        subpath_filter=payload.subpath_filter,
    )
    return run_out(run)


@router.get("/runs/{run_id}")
def get_run(request: Request, run_id: str) -> dict[str, Any]:
    _require_local(request)
    return run_out(store.get_run(request_db(request), run_id))


@router.post("/runs/{run_id}/resume", status_code=202)
def resume_run(request: Request, run_id: str) -> dict[str, Any]:
    _require_local(request)
    run = runner.resume_run(
        request_db(request),
        request.app.state.settings,
        request.app.state.core_ai,
        run_id,
    )
    return run_out(run)


@router.post("/runs/{run_id}/retry-failed", status_code=202)
def retry_failed(request: Request, run_id: str) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    run = store.get_run(db, run_id)
    scheme = store.get_scheme(db, run["scheme_id"])
    new_run = runner.retry_failed(db, request.app.state.settings, request.app.state.core_ai, scheme)
    return run_out(new_run)


@router.get("/schemes/{scheme_id}/clips")
def list_clips(
    request: Request,
    scheme_id: str,
    status: str = "all",
    category: str = "",
    orientation: str = "",
    role: str = "",
    audio_type: str = "",
    q: str = "",
    sort: str = "created",
    skip: int = Query(default=0, ge=0),
    limit: int = Query(default=60, ge=1, le=500),
) -> dict[str, Any]:
    _require_local(request)
    page = store.list_clips(
        request_db(request),
        scheme_id,
        status=status,
        category=category,
        orientation=orientation,
        role=role,
        audio_type=audio_type,
        search=q,
        sort=sort,
        skip=skip,
        limit=limit,
    )
    return {
        "items": [clip_out(request, item) for item in page["items"]],
        "total": page["total"],
        "skip": page["skip"],
        "limit": page["limit"],
        "counts": page["counts"],
    }


@router.get("/schemes/{scheme_id}/files")
def list_source_files(request: Request, scheme_id: str) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    store.get_scheme(db, scheme_id)
    docs = list(db[store.FILE_COLLECTION].find({"scheme_id": scheme_id}).sort("relative_path", 1))
    return {
        "total": len(docs),
        "items": [
            {
                "id": d["_id"],
                "relative_path": d.get("relative_path"),
                "original_name": d.get("original_name"),
                "size": d.get("size"),
                "source_sha256": d.get("source_sha256"),
                "status": d.get("status"),
                "duplicate_of_rel_path": d.get("duplicate_of_rel_path"),
                "duplicate_source_paths": d.get("duplicate_source_paths") or [],
                "tech_info": d.get("tech_info") or {},
                "error": d.get("error"),
            }
            for d in docs
        ],
    }


@router.patch("/clips/{clip_id}/metadata")
def update_clip_metadata(request: Request, clip_id: str, payload: ClipMetadataPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    updated = store.update_clip_metadata(
        db,
        clip,
        display_name=payload.display_name,
        tags_zh=payload.tags_zh,
        audio_type=payload.audio_type,
    )
    return clip_out(request, updated)


@router.post("/clips/{clip_id}/pick")
def pick_clip(request: Request, clip_id: str, payload: PickPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    picked = store.set_manual_pick(db, clip, picked=payload.picked)
    return clip_out(request, picked)


@router.post("/clips/{clip_id}/review")
def review_clip(request: Request, clip_id: str, payload: ReviewPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    reviewed = store.review_clip(db, clip, decision=payload.decision)
    return clip_out(request, reviewed)


@router.post("/clips/{clip_id}/recheck")
def recheck_clip(request: Request, clip_id: str) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    scheme = store.get_scheme(db, clip["scheme_id"])
    created = runner.recheck_file_for_clip(
        db, request.app.state.settings, request.app.state.core_ai, scheme, clip
    )
    return {"items": [clip_out(request, c) for c in created]}


@router.get("/clips/{clip_id}/thumbnail")
def get_clip_thumbnail(request: Request, clip_id: str) -> FileResponse:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    scheme = store.get_scheme(db, clip["scheme_id"])
    path = store.thumbnail_file(clip, request.app.state.settings, scheme)
    return FileResponse(path, media_type="image/jpeg", headers={"Cache-Control": "private, max-age=300"})


@router.get("/clips/{clip_id}/proxy")
def get_clip_proxy(request: Request, clip_id: str) -> FileResponse:
    _require_local(request)
    db = request_db(request)
    clip = store.get_clip(db, clip_id)
    scheme = store.get_scheme(db, clip["scheme_id"])
    path = store.proxy_file(clip, request.app.state.settings, scheme)
    return FileResponse(path, media_type="video/mp4", headers={"Cache-Control": "private, max-age=300"})


@router.post("/schemes/{scheme_id}/sync-uat", status_code=202)
def start_uat_sync(request: Request, scheme_id: str, payload: SyncUatPayload) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    settings = request.app.state.settings
    sync = uat_sync.start_sync(
        db,
        settings,
        scheme,
        cookie=payload.cookie,
        scope=payload.scope,
        limit=payload.limit,
        dry_run=payload.dry_run,
        force=payload.force,
        am_base_url_override=payload.am_base_url,
        send_keywords=payload.send_keywords,
    )
    return uat_sync.sync_out(sync)


@router.get("/syncs/{sync_id}")
def get_uat_sync(request: Request, sync_id: str) -> dict[str, Any]:
    _require_local(request)
    return uat_sync.sync_out(uat_sync.get_sync(request_db(request), sync_id))


@router.post("/schemes/{scheme_id}/export-picked")
def export_picked(request: Request, scheme_id: str) -> dict[str, Any]:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    return store.export_picked_package(db, request.app.state.settings, scheme)


@router.get("/schemes/{scheme_id}/export")
def export_csv(request: Request, scheme_id: str) -> Response:
    _require_local(request)
    db = request_db(request)
    scheme = store.get_scheme(db, scheme_id)
    data = store.export_scheme_csv(db, scheme)
    safe_name = "".join(ch for ch in scheme.get("name") or "video-filter" if ch not in '\\/:*?"<>|')
    return Response(
        content=data,
        media_type="text/csv; charset=utf-8",
        headers={"Content-Disposition": f"attachment; filename*=UTF-8''{quote(safe_name)}.csv"},
    )
