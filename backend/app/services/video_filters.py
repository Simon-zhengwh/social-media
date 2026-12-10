"""Persistence, grouping, and original-master/HD export packaging for local video material filtering."""

from __future__ import annotations

import csv
import hashlib
import io
import json
import os
import re
import shutil
import uuid
from copy import deepcopy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterable

from app.config import BACKEND_DIR, Settings
from app.services import material_filter_files as files
from app.services import material_menu_naming as menu_naming
from app.services import material_similarity as similarity
from app.services import video_classifier as classifier
from app.services import video_probe
from app.services.material_filter_files import MaterialFilterFileError

FOLDER_COLLECTION = "video_filter_folders"
SCHEME_COLLECTION = "video_filter_schemes"
RUN_COLLECTION = "video_filter_runs"
FILE_COLLECTION = "video_filter_files"
CLIP_COLLECTION = "video_filter_clips"

DECISIONS = ("pass", "fail", "uncertain", "error")
REVIEW_DECISIONS = ("pass", "fail")
ACTIVE_RUN_STATUSES = ("queued", "running")
OUTPUT_ROOT_LABEL = "video-material-filters"
MAX_RULES = 8


class VideoFilterError(Exception):
    def __init__(self, code: str, message: str, status_code: int = 422) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.status_code = status_code


def now() -> datetime:
    return datetime.now(timezone.utc)


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:16]}"


def default_rules() -> list[dict[str, Any]]:
    return [
        {
            "id": "empty_seating_scene",
            "text": "不能出现空座位场景",
            "interpretation": (
                "只有当画面主要展示无人就座的餐桌、座椅或空置待客大厅时判违规；"
                "菜品特写背景偶现空椅或有人用餐时旁边有空桌不误杀。"
            ),
        },
        {
            "id": "crab_legs",
            "text": "不能出现螃蟹腿",
            "interpretation": "画面中可辨认的螃蟹腿属于违反；不能把虾腿或其他食材直接当成螃蟹腿。",
        },
    ]


def default_pitfalls() -> list[dict[str, Any]]:
    return deepcopy(classifier.DEFAULT_PITFALLS)


def normalize_rules(raw: Iterable[Any] | None) -> list[dict[str, Any]]:
    if raw is None:
        return []
    rules: list[dict[str, Any]] = []
    seen: set[str] = set()
    for index, item in enumerate(raw, start=1):
        if isinstance(item, dict):
            text = str(item.get("text") or "").strip()
            interpretation = str(item.get("interpretation") or "").strip()
            rule_id = str(item.get("id") or "").strip()
        else:
            text = str(item or "").strip()
            interpretation = ""
            rule_id = ""
        if not text:
            continue
        rule_id = rule_id or f"rule_{index}"
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,60}", rule_id):
            rule_id = f"rule_{index}"
        if rule_id in seen:
            raise VideoFilterError("rule_id_duplicate", f"规则 ID 重复：{rule_id}")
        seen.add(rule_id)
        rules.append({"id": rule_id, "text": text, "interpretation": interpretation})
    if len(rules) > MAX_RULES:
        raise VideoFilterError("too_many_rules", f"单个方案最多 {MAX_RULES} 条自定义规则")
    return rules


def normalize_pitfalls(raw: Iterable[Any] | None) -> list[dict[str, Any]]:
    defaults = {item["id"]: dict(item) for item in classifier.DEFAULT_PITFALLS}
    if raw is None:
        return default_pitfalls()
    by_id: dict[str, bool] = {}
    for item in raw:
        if isinstance(item, dict) and item.get("id") in defaults:
            pid = str(item["id"])
            by_id[pid] = bool(item.get("enabled", defaults[pid]["enabled"]))
    result: list[dict[str, Any]] = []
    for base in classifier.DEFAULT_PITFALLS:
        entry = dict(base)
        if base["id"] in by_id:
            entry["enabled"] = by_id[base["id"]]
        result.append(entry)
    return result


def default_output_root(settings: Settings) -> str:
    return str(settings.storage_path / OUTPUT_ROOT_LABEL)


def list_available_menus(db, merchant_id: str) -> list[dict[str, Any]]:
    """Discover merchant menus from existing Mongo schemes and bundled data/menus/*.json."""
    menus_by_version: dict[str, dict[str, Any]] = {}
    for doc in db.material_filter_schemes.find({"menu": {"$ne": None}}):
        menu = doc.get("menu")
        if isinstance(menu, dict) and menu.get("menu_version") and menu.get("items"):
            ver = str(menu["menu_version"])
            menus_by_version.setdefault(
                ver,
                {
                    "menu_version": ver,
                    "label": str(doc.get("name") or ver),
                    "item_count": len(menu.get("items") or []),
                    "ambiguity_count": len(menu.get("ambiguity_groups") or []),
                    "menu": menu,
                },
            )
    menus_dir = BACKEND_DIR / "data" / "menus"
    if menus_dir.is_dir():
        for fpath in sorted(menus_dir.glob("*.json")):
            try:
                data = json.loads(fpath.read_text(encoding="utf-8"))
            except (OSError, ValueError):
                continue
            if not isinstance(data, dict) or not data.get("menu_version") or not data.get("items"):
                continue
            if data.get("merchant_id") and data.get("merchant_id") != merchant_id:
                continue
            ver = str(data["menu_version"])
            menus_by_version.setdefault(
                ver,
                {
                    "menu_version": ver,
                    "label": fpath.stem,
                    "item_count": len(data.get("items") or []),
                    "ambiguity_count": len(data.get("ambiguity_groups") or []),
                    "menu": data,
                },
            )
    return list(menus_by_version.values())


def resolve_menu_input(db, merchant_id: str, *, menu_version: str = "", menu: dict[str, Any] | None = None) -> dict[str, Any] | None:
    if menu is not None:
        try:
            return menu_naming.validate_menu(menu, merchant_id=merchant_id)
        except menu_naming.MenuNamingError as exc:
            raise VideoFilterError("invalid_menu", str(exc)) from exc
    ver = str(menu_version or "").strip()
    if not ver:
        return None
    for item in list_available_menus(db, merchant_id):
        if item["menu_version"] == ver:
            try:
                return menu_naming.validate_menu(item["menu"], merchant_id=merchant_id)
            except menu_naming.MenuNamingError as exc:
                raise VideoFilterError("invalid_menu", str(exc)) from exc
    raise VideoFilterError("menu_not_found", f"找不到菜单版本：{ver}", 404)


def _unique_display_name(db, source) -> str:
    base = source.display_name
    candidates = [base]
    relative = getattr(source, "relative", "")
    server = getattr(source, "server", "")
    if relative:
        parent = relative.split("\\")[-1]
        candidates.append(f"{base}（{parent}）")
    if server:
        candidates.append(f"{base}（{server}）")
    for candidate in candidates:
        if db[FOLDER_COLLECTION].find_one({"display_name": candidate}) is None:
            return candidate
    return f"{base}（{source.root[:10]}）"


def add_folder(db, original_input: str, *, readable_check=None) -> tuple[dict[str, Any], bool]:
    source = files.normalize_source(original_input)
    existing = db[FOLDER_COLLECTION].find_one({"canonical_source_key": source.key})
    if existing:
        return existing, False
    (readable_check or files.check_source_readable)(source.root)
    timestamp = now()
    document = {
        "_id": new_id("vfolder"),
        "display_name": _unique_display_name(db, source),
        "original_input": str(original_input or "").strip(),
        "source_root": source.root,
        "source_kind": source.kind,
        "canonical_source_key": source.key,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    db[FOLDER_COLLECTION].insert_one(document)
    return db[FOLDER_COLLECTION].find_one({"_id": document["_id"]}), True


def list_folders(db) -> list[dict[str, Any]]:
    return list(db[FOLDER_COLLECTION].find().sort("created_at", 1))


def get_folder(db, folder_id: str) -> dict[str, Any]:
    folder = db[FOLDER_COLLECTION].find_one({"_id": folder_id})
    if not folder:
        raise VideoFilterError("folder_not_found", "视频来源文件夹不存在", 404)
    return folder


def rename_folder(db, folder_id: str, display_name: str) -> dict[str, Any]:
    name = str(display_name or "").strip()
    if not name:
        raise VideoFilterError("display_name_required", "文件夹名称不能为空")
    if len(name) > 60:
        raise VideoFilterError("display_name_too_long", "文件夹名称不能超过 60 个字符")
    folder = get_folder(db, folder_id)
    db[FOLDER_COLLECTION].update_one(
        {"_id": folder["_id"]},
        {"$set": {"display_name": name, "updated_at": now()}},
    )
    return get_folder(db, folder_id)


def delete_folder(db, settings: Settings, folder: dict[str, Any], *, purge_local: bool = False) -> dict[str, Any]:
    active = db[RUN_COLLECTION].find_one(
        {"folder_id": folder["_id"], "status": {"$in": list(ACTIVE_RUN_STATUSES)}}
    )
    if active:
        raise VideoFilterError("folder_busy", "该文件夹还有视频任务在运行，请等待完成后再删除", 409)
    schemes = list(db[SCHEME_COLLECTION].find({"folder_id": folder["_id"]}))
    purged: list[str] = []
    if purge_local:
        for scheme in schemes:
            try:
                directory = scheme_directory(settings, scheme)
            except (VideoFilterError, MaterialFilterFileError):
                continue
            if directory.name != str(scheme.get("_id")) or not directory.is_dir():
                continue
            shutil.rmtree(directory, ignore_errors=True)
            purged.append(str(directory))
    counts = {
        "schemes": len(schemes),
        "runs": db[RUN_COLLECTION].count_documents({"folder_id": folder["_id"]}),
        "files": db[FILE_COLLECTION].count_documents({"folder_id": folder["_id"]}),
        "clips": db[CLIP_COLLECTION].count_documents({"folder_id": folder["_id"]}),
        "purged_directories": purged,
    }
    db[CLIP_COLLECTION].delete_many({"folder_id": folder["_id"]})
    db[FILE_COLLECTION].delete_many({"folder_id": folder["_id"]})
    db[RUN_COLLECTION].delete_many({"folder_id": folder["_id"]})
    db[SCHEME_COLLECTION].delete_many({"folder_id": folder["_id"]})
    db[FOLDER_COLLECTION].delete_one({"_id": folder["_id"]})
    return counts


def create_scheme(
    db,
    settings: Settings,
    folder: dict[str, Any],
    *,
    name: str,
    rules: Iterable[Any] | None = None,
    pitfalls: Iterable[Any] | None = None,
    recursive: bool = True,
    subpath_filter: str = "",
    output_root: str = "",
    model: str = "",
    menu_version: str = "",
    menu: dict[str, Any] | None = None,
) -> dict[str, Any]:
    scheme_name = str(name or "").strip()
    if not scheme_name:
        raise VideoFilterError("scheme_name_required", "方案名称不能为空")
    if len(scheme_name) > 60:
        raise VideoFilterError("scheme_name_too_long", "方案名称不能超过 60 个字符")

    normalized_rules = normalize_rules(rules if rules is not None else default_rules())
    normalized_pitfalls = normalize_pitfalls(pitfalls)
    merchant_id = str(getattr(db, "merchant_id", "") or "")
    resolved_menu = resolve_menu_input(db, merchant_id, menu_version=menu_version, menu=menu)

    selected_model = str(model or settings.video_filter_model).strip()
    if not selected_model:
        raise VideoFilterError("model_required", "视频分析模型不能为空")

    root = str(output_root or "").strip() or default_output_root(settings)
    try:
        resolved_root = files.validate_local_output_root(root)
    except MaterialFilterFileError as exc:
        raise VideoFilterError(exc.code, exc.message, exc.status_code) from exc

    if (folder.get("source_kind") or "smb") == "local":
        source_path = os.path.normcase(os.path.realpath(folder["source_root"]))
        output_path = os.path.normcase(str(resolved_root))
        if output_path == source_path or output_path.startswith(source_path + os.sep):
            raise VideoFilterError("output_inside_source", "输出目录不能位于本机来源目录内部，请选择其他文件夹")

    subpath = str(subpath_filter or "").strip().replace("\\", "/").strip("/")
    timestamp = now()
    document = {
        "_id": new_id("vscheme"),
        "folder_id": folder["_id"],
        "name": scheme_name,
        "source_root_snapshot": folder["source_root"],
        "source_kind_snapshot": folder.get("source_kind") or "smb",
        "source_key_snapshot": folder["canonical_source_key"],
        "recursive": bool(recursive),
        "subpath_filter": subpath,
        "rules": normalized_rules,
        "pitfalls": normalized_pitfalls,
        "output_root": str(resolved_root),
        "model": selected_model,
        "prompt_version": classifier.PROMPT_VERSION,
        "menu_version": resolved_menu["menu_version"] if resolved_menu else None,
        "menu": resolved_menu,
        "active_run_id": None,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    db[SCHEME_COLLECTION].insert_one(document)
    return db[SCHEME_COLLECTION].find_one({"_id": document["_id"]})


def list_schemes(db, folder_id: str) -> list[dict[str, Any]]:
    get_folder(db, folder_id)
    return list(db[SCHEME_COLLECTION].find({"folder_id": folder_id}).sort("created_at", 1))


def get_scheme(db, scheme_id: str) -> dict[str, Any]:
    scheme = db[SCHEME_COLLECTION].find_one({"_id": scheme_id})
    if not scheme:
        raise VideoFilterError("scheme_not_found", "视频筛选方案不存在", 404)
    return scheme


def clone_scheme(
    db,
    settings: Settings,
    scheme: dict[str, Any],
    *,
    name: str,
    rules: Iterable[Any] | None = None,
    pitfalls: Iterable[Any] | None = None,
    recursive: bool | None = None,
    subpath_filter: str | None = None,
    model: str | None = None,
) -> dict[str, Any]:
    folder = get_folder(db, scheme["folder_id"])
    return create_scheme(
        db,
        settings,
        folder,
        name=name or f"{scheme['name']} 副本",
        rules=rules if rules is not None else scheme.get("rules"),
        pitfalls=pitfalls if pitfalls is not None else scheme.get("pitfalls"),
        recursive=scheme.get("recursive", True) if recursive is None else recursive,
        subpath_filter=scheme.get("subpath_filter", "") if subpath_filter is None else subpath_filter,
        output_root=scheme.get("output_root") or "",
        model=model or scheme.get("model") or "",
        menu=scheme.get("menu"),
    )


def delete_scheme(db, settings: Settings, scheme: dict[str, Any], *, purge_local: bool = False) -> dict[str, Any]:
    if scheme.get("active_run_id"):
        raise VideoFilterError("scheme_busy", "该方案有任务在运行，不能删除", 409)
    purged: list[str] = []
    if purge_local:
        try:
            directory = scheme_directory(settings, scheme)
            if directory.name == str(scheme.get("_id")) and directory.is_dir():
                shutil.rmtree(directory, ignore_errors=True)
                purged.append(str(directory))
        except (VideoFilterError, MaterialFilterFileError):
            pass
    db[CLIP_COLLECTION].delete_many({"scheme_id": scheme["_id"]})
    db[FILE_COLLECTION].delete_many({"scheme_id": scheme["_id"]})
    db[RUN_COLLECTION].delete_many({"scheme_id": scheme["_id"]})
    db[SCHEME_COLLECTION].delete_one({"_id": scheme["_id"]})
    return {"deleted": scheme["_id"], "purged_directories": purged}


def scheme_directory(settings: Settings, scheme: dict[str, Any]) -> Path:
    base = str(scheme.get("output_root") or "").strip() or default_output_root(settings)
    try:
        root = files.validate_local_output_root(base)
    except MaterialFilterFileError as exc:
        raise VideoFilterError(exc.code, exc.message, exc.status_code) from exc
    merchant_id = str(scheme.get("merchant_id") or "merchant")
    folder_id = str(scheme.get("folder_id") or "folder")
    scheme_id = str(scheme.get("_id") or "scheme")
    return root / merchant_id / folder_id / scheme_id


# --- runs -------------------------------------------------------------------


def empty_counters() -> dict[str, int]:
    return {
        "scanned": 0,
        "processed": 0,
        "skipped": 0,
        "dedup_skipped": 0,
        "clips_created": 0,
        "passed_clips": 0,
        "failed_clips": 0,
        "uncertain_clips": 0,
        "errors": 0,
        "prompt_tokens": 0,
        "completion_tokens": 0,
        "total_tokens": 0,
    }


def create_run(
    db,
    scheme: dict[str, Any],
    *,
    request_id: str = "",
    limit: int | None = None,
    subpath_filter: str = "",
) -> tuple[dict[str, Any], bool]:
    scheme_id = scheme["_id"]
    key = str(request_id or "").strip()
    if key:
        existing = db[RUN_COLLECTION].find_one({"scheme_id": scheme_id, "request_id": key})
        if existing:
            return existing, False
    else:
        key = new_id("vreq")

    run_id = new_id("vrun")
    claimed = db[SCHEME_COLLECTION].find_one_and_update(
        {"_id": scheme_id, "active_run_id": None},
        {"$set": {"active_run_id": run_id, "updated_at": now()}},
    )
    if not claimed:
        raise VideoFilterError("scheme_busy", "该方案已有视频扫描任务在运行，请等待完成后再试", 409)

    existing = db[RUN_COLLECTION].find_one({"scheme_id": scheme_id, "request_id": key})
    if existing:
        release_scheme_run(db, scheme_id, run_id)
        return existing, False

    timestamp = now()
    document = {
        "_id": run_id,
        "scheme_id": scheme_id,
        "folder_id": scheme.get("folder_id"),
        "request_id": key,
        "status": "queued",
        "limit": int(limit) if limit else None,
        "subpath_filter": str(subpath_filter or "").strip().replace("\\", "/").strip("/") or scheme.get("subpath_filter") or "",
        "counters": empty_counters(),
        "current_file": "",
        "error": None,
        "item_errors": [],
        "created_at": timestamp,
        "started_at": None,
        "finished_at": None,
    }
    db[RUN_COLLECTION].insert_one(document)
    return db[RUN_COLLECTION].find_one({"_id": run_id}), True


def release_scheme_run(db, scheme_id: str, run_id: str) -> None:
    db[SCHEME_COLLECTION].update_one(
        {"_id": scheme_id, "active_run_id": run_id},
        {"$set": {"active_run_id": None, "updated_at": now()}},
    )


def set_run_progress(db, run_id: str, counters: dict[str, int], current_file: str = "") -> None:
    db[RUN_COLLECTION].update_one(
        {"_id": run_id},
        {"$set": {"counters": counters, "current_file": current_file}},
    )


def record_run_error(db, run_id: str, relative_path: str, message: str) -> None:
    db[RUN_COLLECTION].update_one(
        {"_id": run_id},
        {
            "$push": {
                "item_errors": {
                    "$each": [{"path": relative_path, "message": message, "at": now()}],
                    "$slice": -20,
                }
            }
        },
    )


def get_run(db, run_id: str) -> dict[str, Any]:
    run = db[RUN_COLLECTION].find_one({"_id": run_id})
    if not run:
        raise VideoFilterError("run_not_found", "视频扫描任务不存在", 404)
    return run


def scheme_last_run(db, scheme_id: str) -> dict[str, Any] | None:
    return db[RUN_COLLECTION].find_one({"scheme_id": scheme_id}, sort=[("created_at", -1)])


def mark_scheme_interrupted(db) -> list[str]:
    runs = list(db[RUN_COLLECTION].find({"status": {"$in": list(ACTIVE_RUN_STATUSES)}}))
    run_ids = [str(doc["_id"]) for doc in runs]
    for doc in runs:
        db[RUN_COLLECTION].update_one(
            {"_id": doc["_id"]},
            {"$set": {"status": "interrupted", "finished_at": now(), "error": "服务重启，任务已中断"}},
        )
    for scheme_id in {str(doc.get("scheme_id") or "") for doc in runs if doc.get("scheme_id")}:
        db[SCHEME_COLLECTION].update_one(
            {"_id": scheme_id, "active_run_id": {"$in": run_ids}},
            {"$set": {"active_run_id": None}},
        )
    return run_ids


# --- source files & clips ---------------------------------------------------


def path_key(relative_path: str) -> str:
    return str(relative_path).replace("\\", "/").casefold()


def scheme_rule_signature(scheme: dict[str, Any]) -> str:
    payload = {
        "rules": scheme.get("rules") or [],
        "pitfalls": scheme.get("pitfalls") or [],
        "menu_version": scheme.get("menu_version") or "",
    }
    return hashlib.sha1(json.dumps(payload, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def get_file(db, scheme_id: str, key: str) -> dict[str, Any] | None:
    return db[FILE_COLLECTION].find_one({"scheme_id": scheme_id, "path_key": key})


def upsert_file(
    db,
    scheme: dict[str, Any],
    entry: files.SourceEntry,
    *,
    size: int,
    mtime_ns: int,
    fast_hash: str,
    source_sha256: str,
    tech_info: dict[str, Any],
    status: str,
    duplicate_of_file_id: str | None = None,
    duplicate_of_rel_path: str | None = None,
    error: str | None = None,
    rule_signature: str | None = None,
) -> dict[str, Any]:
    key = path_key(entry.relative_path)
    timestamp = now()
    document = {
        "scheme_id": scheme["_id"],
        "folder_id": scheme.get("folder_id"),
        "path_key": key,
        "relative_path": entry.relative_path.replace("\\", "/"),
        "original_name": entry.name,
        "size": int(size),
        "mtime_ns": int(mtime_ns),
        "fast_hash": fast_hash,
        "source_sha256": source_sha256,
        "tech_info": tech_info,
        "status": status,
        "duplicate_of_file_id": duplicate_of_file_id,
        "duplicate_of_rel_path": duplicate_of_rel_path,
        "error": error,
        "last_seen_at": timestamp,
        "updated_at": timestamp,
    }
    if rule_signature is not None:
        document["rule_signature"] = rule_signature
    existing = db[FILE_COLLECTION].find_one({"scheme_id": scheme["_id"], "path_key": key})
    if existing:
        db[FILE_COLLECTION].update_one({"_id": existing["_id"]}, {"$set": document})
        return db[FILE_COLLECTION].find_one({"_id": existing["_id"]})
    document["_id"] = new_id("vfile")
    document["duplicate_source_paths"] = []
    document["created_at"] = timestamp
    db[FILE_COLLECTION].insert_one(document)
    return db[FILE_COLLECTION].find_one({"_id": document["_id"]})


def register_duplicate_source_path(db, primary_file_id: str, duplicate_rel_path: str) -> None:
    rel = duplicate_rel_path.replace("\\", "/")
    db[FILE_COLLECTION].update_one(
        {"_id": primary_file_id},
        {"$addToSet": {"duplicate_source_paths": rel}, "$set": {"updated_at": now()}},
    )
    db[CLIP_COLLECTION].update_many(
        {"file_id": primary_file_id},
        {"$addToSet": {"duplicate_source_paths": rel}, "$set": {"updated_at": now()}},
    )


def save_clip(
    db,
    scheme: dict[str, Any],
    file_doc: dict[str, Any],
    *,
    clip_id: str,
    short_id: str,
    segment: classifier.VideoClipSegment | None,
    decision: str,
    error: str | None,
    proxy_path: str | None,
    thumbnail_path: str | None,
    visual_features: dict[str, Any] | None,
    audio_stats: dict[str, Any] | None,
    actual_model: str | None,
    token_usage: dict[str, Any] | None = None,
) -> dict[str, Any]:
    if decision not in DECISIONS:
        raise VideoFilterError("invalid_decision", "切片判断状态非法")
    tech = file_doc.get("tech_info") or {}
    timestamp = now()
    display_name = ""
    if segment:
        if segment.naming_status == "matched" and segment.name_zh and segment.name_en:
            display_name = f"{segment.name_zh}_{segment.name_en}"
        elif segment.naming_status == "ambiguous":
            display_name = f"{segment.name_zh}（菜名待确认）"
        else:
            display_name = segment.name_zh
    else:
        display_name = file_doc.get("original_name") or ""

    document = {
        "_id": clip_id,
        "short_id": short_id,
        "scheme_id": scheme["_id"],
        "folder_id": scheme.get("folder_id"),
        "file_id": file_doc["_id"],
        "source_rel_path": file_doc["relative_path"],
        "original_name": file_doc["original_name"],
        "source_sha256": file_doc.get("source_sha256") or "",
        "source_size": int(file_doc.get("size") or 0),
        "duplicate_source_paths": list(file_doc.get("duplicate_source_paths") or []),
        "start_sec": segment.start_sec if segment else 0.0,
        "end_sec": segment.end_sec if segment else float(tech.get("duration_sec") or 0.0),
        "duration_sec": segment.duration_sec if segment else float(tech.get("duration_sec") or 0.0),
        "removed_dirty_ranges": list(segment.removed_dirty_ranges) if segment else [],
        # Dimension 1: content & dish name
        "category": segment.category if segment else "",
        "naming_status": segment.naming_status if segment else "generated",
        "selected_menu_id": segment.selected_menu_id if segment else None,
        "candidate_menu_ids": list(segment.candidate_menu_ids) if segment else [],
        "name_zh": segment.name_zh if segment else "",
        "name_en": segment.name_en if segment else None,
        "display_name": display_name,
        "tags_zh": list(segment.tags_zh) if segment else [],
        "tags_en": list(segment.tags_en) if segment else [],
        "summary": segment.summary if segment else "",
        # Dimension 2: appetite actions
        "actions": list(segment.actions) if segment else [],
        # Dimension 3: cinematography & atmosphere
        "shot_size": segment.shot_size if segment else "",
        "camera_motion": segment.camera_motion if segment else "",
        "camera_angle": segment.camera_angle if segment else "",
        "mood_lighting": list(segment.mood_lighting) if segment else [],
        # Dimension 4: editing role & technical specs
        "suggested_roles": list(segment.suggested_roles) if segment else [],
        "quality_score": int(segment.quality_score) if segment else 1,
        "audio_type": segment.audio_type if segment else (audio_stats or {}).get("suggested_audio_type") or "无声",
        "orientation": tech.get("orientation") or "landscape",
        "aspect_ratio": tech.get("aspect_ratio") or "16:9",
        "width": int(tech.get("width") or 0),
        "height": int(tech.get("height") or 0),
        "fps": float(tech.get("fps") or 0.0),
        "codec_name": tech.get("codec_name") or "",
        "pix_fmt": tech.get("pix_fmt") or "",
        "is_hdr": bool(tech.get("is_hdr")),
        "color_transfer": tech.get("color_transfer") or "",
        "rotation": int(tech.get("rotation") or 0),
        # Rules & decisions
        "rules": list(segment.rules) if segment else [],
        "model_decision": segment.decision if segment else None,
        "decision": decision,
        "human_decision": None,
        "human_decided_at": None,
        "effective_decision": decision,
        "manual_pick": False,
        "picked_at": None,
        "model": actual_model,
        "prompt_version": scheme.get("prompt_version"),
        "token_usage": token_usage or {},
        "audio_stats": audio_stats or {},
        "visual_features": visual_features or {},
        "group_id": None,
        "group_title": None,
        "proxy_path": proxy_path,
        "thumbnail_path": thumbnail_path,
        "hd_output_path": None,
        "hd_output_name": None,
        "export_status": "none",
        "error": error,
        "created_at": timestamp,
        "updated_at": timestamp,
    }
    db[CLIP_COLLECTION].insert_one(document)
    return document


def get_clip(db, clip_id: str) -> dict[str, Any]:
    clip = db[CLIP_COLLECTION].find_one({"_id": clip_id})
    if not clip:
        raise VideoFilterError("clip_not_found", "视频切片不存在", 404)
    return clip


def assign_clip_groups(db, scheme_id: str) -> int:
    """Group clips by menu dish / dish name + cover frame visual similarity."""
    clips = list(db[CLIP_COLLECTION].find({"scheme_id": scheme_id}).sort("created_at", 1))
    if not clips:
        return 0

    menu_buckets: dict[str, list[dict[str, Any]]] = {}
    visual_buckets: dict[str, list[dict[str, Any]]] = {}
    fallback_clips: list[dict[str, Any]] = []

    for clip in clips:
        menu_id = clip.get("selected_menu_id")
        cat = clip.get("category") or "其他"
        name_zh = str(clip.get("name_zh") or "").strip()
        if menu_id:
            key = f"menu:{menu_id}"
            menu_buckets.setdefault(key, []).append(clip)
        elif cat == "菜品食物" and name_zh and "待确认" not in name_zh:
            key = f"dish:{name_zh.casefold()}"
            menu_buckets.setdefault(key, []).append(clip)
        elif (clip.get("visual_features") or {}).get("version") == similarity.VERSION:
            visual_buckets.setdefault(cat, []).append(clip)
        else:
            fallback_clips.append(clip)

    groups_assigned = 0
    for key, members in menu_buckets.items():
        gid = "vgrp_" + hashlib.sha1(f"{scheme_id}:{key}".encode("utf-8")).hexdigest()[:12]
        best = max(members, key=lambda c: (int(c.get("quality_score") or 0), -float(c.get("start_sec") or 0)))
        title = str(best.get("name_zh") or best.get("display_name") or "同菜镜头")
        db[CLIP_COLLECTION].update_many(
            {"_id": {"$in": [m["_id"] for m in members]}},
            {"$set": {"group_id": gid, "group_title": title}},
        )
        groups_assigned += 1

    for cat, members in visual_buckets.items():
        items = [
            {
                "id": m["_id"],
                "relative_path": f"{m.get('source_rel_path', '')}#{m.get('start_sec', 0)}",
                "sha256": f"{m.get('source_sha256', '')}:{m.get('start_sec', 0)}",
                "features": m["visual_features"],
                "clip": m,
            }
            for m in members
        ]
        clusters = similarity.cluster_files(items, max_phash=14, max_dhash=16, max_color=0.26)
        for idx, cluster in enumerate(clusters):
            cluster_clips = [it["clip"] for it in cluster]
            best = max(cluster_clips, key=lambda c: (int(c.get("quality_score") or 0), -float(c.get("start_sec") or 0)))
            seed_key = f"{scheme_id}:vis:{cat}:{best['_id']}:{idx}"
            gid = "vgrp_" + hashlib.sha1(seed_key.encode("utf-8")).hexdigest()[:12]
            title = str(best.get("name_zh") or best.get("display_name") or cat)
            db[CLIP_COLLECTION].update_many(
                {"_id": {"$in": [c["_id"] for c in cluster_clips]}},
                {"$set": {"group_id": gid, "group_title": title}},
            )
            groups_assigned += 1

    for clip in fallback_clips:
        gid = "vgrp_" + hashlib.sha1(f"{scheme_id}:single:{clip['_id']}".encode("utf-8")).hexdigest()[:12]
        title = str(clip.get("name_zh") or clip.get("display_name") or clip.get("original_name") or "未分组")
        db[CLIP_COLLECTION].update_one(
            {"_id": clip["_id"]},
            {"$set": {"group_id": gid, "group_title": title}},
        )
        groups_assigned += 1

    return groups_assigned


CLIP_SORTS = {
    "created": [("created_at", -1)],
    "quality": [("quality_score", -1), ("created_at", -1)],
    "source": [("source_rel_path", 1), ("start_sec", 1)],
    "group": [("group_id", 1), ("quality_score", -1), ("created_at", -1)],
}


def list_clips(
    db,
    scheme_id: str,
    *,
    status: str = "all",
    category: str = "",
    orientation: str = "",
    role: str = "",
    audio_type: str = "",
    search: str = "",
    sort: str = "created",
    skip: int = 0,
    limit: int = 60,
) -> dict[str, Any]:
    get_scheme(db, scheme_id)
    if sort not in CLIP_SORTS:
        raise VideoFilterError("invalid_sort", "排序方式非法")
    query: dict[str, Any] = {"scheme_id": scheme_id}
    if status and status != "all":
        if status == "picked":
            query["manual_pick"] = True
        elif status not in DECISIONS:
            raise VideoFilterError("invalid_status", "状态筛选非法")
        else:
            query["effective_decision"] = status
    if category:
        query["category"] = category
    if orientation:
        query["orientation"] = orientation
    if role:
        query["suggested_roles"] = role
    if audio_type:
        query["audio_type"] = audio_type
    keyword = str(search or "").strip()
    if keyword:
        pattern = re.escape(keyword)
        query["$or"] = [
            {"display_name": {"$regex": pattern, "$options": "i"}},
            {"name_zh": {"$regex": pattern, "$options": "i"}},
            {"name_en": {"$regex": pattern, "$options": "i"}},
            {"source_rel_path": {"$regex": pattern, "$options": "i"}},
            {"tags_zh": {"$regex": pattern, "$options": "i"}},
            {"tags_en": {"$regex": pattern, "$options": "i"}},
            {"actions": {"$regex": pattern, "$options": "i"}},
            {"summary": {"$regex": pattern, "$options": "i"}},
            {"group_title": {"$regex": pattern, "$options": "i"}},
        ]

    total = db[CLIP_COLLECTION].count_documents(query)
    items = list(
        db[CLIP_COLLECTION]
        .find(query)
        .sort(CLIP_SORTS[sort])
        .skip(max(0, skip))
        .limit(max(1, limit))
    )
    counts: dict[str, int] = {"all": db[CLIP_COLLECTION].count_documents({"scheme_id": scheme_id})}
    for dec in DECISIONS:
        counts[dec] = db[CLIP_COLLECTION].count_documents({"scheme_id": scheme_id, "effective_decision": dec})
    counts["picked"] = db[CLIP_COLLECTION].count_documents({"scheme_id": scheme_id, "manual_pick": True})
    return {"items": items, "total": total, "skip": skip, "limit": limit, "counts": counts}


def set_manual_pick(db, clip: dict[str, Any], *, picked: bool) -> dict[str, Any]:
    db[CLIP_COLLECTION].update_one(
        {"_id": clip["_id"]},
        {"$set": {"manual_pick": bool(picked), "picked_at": now() if picked else None, "updated_at": now()}},
    )
    return get_clip(db, clip["_id"])


def review_clip(db, clip: dict[str, Any], *, decision: str) -> dict[str, Any]:
    if decision not in REVIEW_DECISIONS:
        raise VideoFilterError("invalid_review_decision", "人工复核结论只能是通过或不通过")
    db[CLIP_COLLECTION].update_one(
        {"_id": clip["_id"]},
        {
            "$set": {
                "human_decision": decision,
                "human_decided_at": now(),
                "effective_decision": decision,
                "updated_at": now(),
            }
        },
    )
    return get_clip(db, clip["_id"])


def update_clip_metadata(
    db,
    clip: dict[str, Any],
    *,
    display_name: str | None = None,
    tags_zh: list[str] | None = None,
    audio_type: str | None = None,
) -> dict[str, Any]:
    updates: dict[str, Any] = {}
    if display_name is not None:
        name = str(display_name).strip()
        if not name:
            raise VideoFilterError("display_name_required", "切片名称不能为空")
        if len(name) > 80:
            raise VideoFilterError("display_name_too_long", "切片名称不能超过 80 个字符")
        updates["display_name"] = name
        updates["name_zh"] = name
    if tags_zh is not None:
        cleaned: list[str] = []
        for raw in tags_zh:
            tag = str(raw or "").strip()
            if tag and tag not in cleaned:
                cleaned.append(tag[:24])
            if len(cleaned) >= 10:
                break
        updates["tags_zh"] = cleaned
    if audio_type is not None:
        if audio_type not in classifier.AUDIO_TYPES:
            raise VideoFilterError("invalid_audio_type", "音频属性选项非法")
        updates["audio_type"] = audio_type
    if not updates:
        return clip
    updates["updated_at"] = now()
    db[CLIP_COLLECTION].update_one({"_id": clip["_id"]}, {"$set": updates})
    return get_clip(db, clip["_id"])


def proxy_file(clip: dict[str, Any], settings: Settings, scheme: dict[str, Any]) -> Path:
    if not clip.get("proxy_path"):
        raise VideoFilterError("proxy_missing", "该切片尚未生成预览代理视频", 404)
    target = scheme_directory(settings, scheme) / clip["proxy_path"]
    if not target.is_file():
        raise VideoFilterError("proxy_missing", "预览代理视频文件不存在", 404)
    return target


def thumbnail_file(clip: dict[str, Any], settings: Settings, scheme: dict[str, Any]) -> Path:
    if not clip.get("thumbnail_path"):
        raise VideoFilterError("thumbnail_missing", "该切片尚未生成封面图", 404)
    target = scheme_directory(settings, scheme) / clip["thumbnail_path"]
    if not target.is_file():
        raise VideoFilterError("thumbnail_missing", "封面图文件不存在", 404)
    return target


def _csv_safe(value: Any) -> str:
    text = str(value)
    if text[:1] in {"=", "+", "-", "@", "\t", "\r"}:
        return "'" + text
    return text


def export_picked_package(db, settings: Settings, scheme: dict[str, Any]) -> dict[str, Any]:
    """Export picked clips from read-only originals using configured quality + catalog JSON + CSV."""
    rows = list(
        db[CLIP_COLLECTION]
        .find({"scheme_id": scheme["_id"], "manual_pick": True})
        .sort([("picked_at", 1), ("created_at", 1)])
    )
    if not rows:
        raise VideoFilterError("nothing_picked", "还没有入选的视频切片，请先点「☆ 入选」", 422)

    export_quality = video_probe.normalize_video_export_quality(
        getattr(settings, "video_export_quality", "original")
    )
    folder = get_folder(db, scheme["folder_id"])
    source_root = Path(folder["source_root"])
    directory = scheme_directory(settings, scheme)
    stamp = now().strftime("%Y%m%d-%H%M%S")
    try:
        export_dir = files.ensure_local_directory(directory / "exports" / f"video-picked-{stamp}")
        clips_dir = files.ensure_local_directory(export_dir / "clips")
        thumbs_dir = files.ensure_local_directory(export_dir / "thumbnails")
    except MaterialFilterFileError as exc:
        raise VideoFilterError(exc.code, exc.message, exc.status_code) from exc

    catalog_clips: list[dict[str, Any]] = []
    csv_buf = io.StringIO()
    writer = csv.writer(csv_buf)
    writer.writerow([
        "切片文件", "封面图", "名称", "英文名", "大类", "动作", "景别", "运镜", "视角",
        "光线氛围", "推荐段落", "质量分", "音频属性", "横竖屏", "分辨率", "帧率",
        "时长(s)", "起止秒数", "来源原片", "原片哈希", "归组ID", "切片ID",
    ])

    for row in rows:
        source_path = source_root / row["source_rel_path"]
        if not source_path.is_file():
            raise VideoFilterError("source_missing", f"来源原片不可读或已移走：{row['source_rel_path']}", 404)
        file_doc = db[FILE_COLLECTION].find_one({"_id": row["file_id"]}) or {}
        tech_raw = file_doc.get("tech_info")
        if isinstance(tech_raw, dict) and tech_raw.get("width") and tech_raw.get("height"):
            info = video_probe.VideoTechnicalInfo(
                duration_sec=float(tech_raw.get("duration_sec") or 0.0),
                codec_name=str(tech_raw.get("codec_name") or ""),
                pix_fmt=str(tech_raw.get("pix_fmt") or ""),
                color_transfer=str(tech_raw.get("color_transfer") or ""),
                color_primaries=str(tech_raw.get("color_primaries") or ""),
                color_space=str(tech_raw.get("color_space") or ""),
                is_hdr=bool(tech_raw.get("is_hdr")),
                raw_width=int(tech_raw.get("raw_width") or tech_raw["width"]),
                raw_height=int(tech_raw.get("raw_height") or tech_raw["height"]),
                rotation=int(tech_raw.get("rotation") or 0),
                width=int(tech_raw["width"]),
                height=int(tech_raw["height"]),
                orientation=str(tech_raw.get("orientation") or "landscape"),
                aspect_ratio=str(tech_raw.get("aspect_ratio") or "16:9"),
                fps=float(tech_raw.get("fps") or 0.0),
                fps_str=str(tech_raw.get("fps_str") or ""),
                has_audio=bool(tech_raw.get("has_audio", True)),
                audio_codec=str(tech_raw.get("audio_codec") or ""),
            )
        else:
            info = video_probe.probe_video(source_path)

        stem = f"{files.sanitize_output_stem(row.get('display_name') or row.get('name_zh') or 'clip', fallback='视频切片', max_length=60)}__{row['short_id']}"
        clip_name = f"{stem}.mp4"
        thumb_name = f"{stem}.jpg"
        clip_start = float(row["start_sec"])
        clip_end = float(row["end_sec"])
        export_mode = video_probe.determine_export_mode(
            info,
            start_sec=clip_start,
            end_sec=clip_end,
            quality=export_quality,
        )

        hd_path = video_probe.transcode_hd_clip(
            source_path,
            clips_dir,
            clip_name,
            info,
            start_sec=clip_start,
            end_sec=clip_end,
            quality=export_quality,
            timeout_seconds=settings.video_filter_ffmpeg_timeout_seconds,
        )
        hd_info = video_probe.probe_video(hd_path)

        thumb_src = directory / str(row.get("thumbnail_path") or "")
        thumb_dst = thumbs_dir / thumb_name
        if thumb_src.is_file():
            shutil.copy2(files.long_path(thumb_src), files.long_path(thumb_dst))
        else:
            mid = (clip_start + clip_end) / 2.0
            jpg = video_probe.extract_single_frame_jpeg(source_path, info, timestamp_sec=mid, max_side=640)
            thumb_dst.write_bytes(jpg)

        db[CLIP_COLLECTION].update_one(
            {"_id": row["_id"]},
            {
                "$set": {
                    "hd_output_path": str(hd_path.relative_to(directory)).replace("\\", "/"),
                    "hd_output_name": clip_name,
                    "export_quality": export_quality,
                    "export_mode": export_mode,
                    "export_status": "exported",
                    "updated_at": now(),
                }
            },
        )

        entry = {
            "clip_id": row["_id"],
            "short_id": row["short_id"],
            "clip_path": f"clips/{clip_name}",
            "thumbnail_path": f"thumbnails/{thumb_name}",
            "group_id": row.get("group_id"),
            "group_title": row.get("group_title"),
            "quality_score": row.get("quality_score"),
            "decision": row.get("effective_decision"),
            "export_quality": export_quality,
            "export_mode": export_mode,
            "dimension_1_content": {
                "category": row.get("category"),
                "naming_status": row.get("naming_status"),
                "selected_menu_id": row.get("selected_menu_id"),
                "candidate_menu_ids": row.get("candidate_menu_ids") or [],
                "name_zh": row.get("name_zh"),
                "name_en": row.get("name_en"),
                "display_name": row.get("display_name"),
                "tags_zh": row.get("tags_zh") or [],
                "tags_en": row.get("tags_en") or [],
                "summary": row.get("summary") or "",
            },
            "dimension_2_actions": row.get("actions") or [],
            "dimension_3_cinematography": {
                "shot_size": row.get("shot_size"),
                "camera_motion": row.get("camera_motion"),
                "camera_angle": row.get("camera_angle"),
                "mood_lighting": row.get("mood_lighting") or [],
            },
            "dimension_4_editing_and_tech": {
                "suggested_roles": row.get("suggested_roles") or [],
                "quality_score": row.get("quality_score"),
                "audio_type": row.get("audio_type"),
                "export_quality": export_quality,
                "export_mode": export_mode,
                "orientation": hd_info.orientation,
                "aspect_ratio": hd_info.aspect_ratio,
                "width": hd_info.width,
                "height": hd_info.height,
                "fps": hd_info.fps,
                "duration_sec": hd_info.duration_sec or row.get("duration_sec"),
                "codec_name": hd_info.codec_name,
                "pix_fmt": hd_info.pix_fmt,
                "has_audio": hd_info.has_audio,
                "audio_codec": hd_info.audio_codec,
                "source_rel_path": row.get("source_rel_path"),
                "source_sha256": row.get("source_sha256"),
                "duplicate_source_paths": row.get("duplicate_source_paths") or [],
                "start_sec": row.get("start_sec"),
                "end_sec": row.get("end_sec"),
                "removed_dirty_ranges": row.get("removed_dirty_ranges") or [],
            },
        }
        catalog_clips.append(entry)

        writer.writerow([
            f"clips/{clip_name}",
            f"thumbnails/{thumb_name}",
            _csv_safe(row.get("display_name") or row.get("name_zh") or ""),
            _csv_safe(row.get("name_en") or ""),
            _csv_safe(row.get("category") or ""),
            _csv_safe("、".join(row.get("actions") or [])),
            _csv_safe(row.get("shot_size") or ""),
            _csv_safe(row.get("camera_motion") or ""),
            _csv_safe(row.get("camera_angle") or ""),
            _csv_safe("、".join(row.get("mood_lighting") or [])),
            _csv_safe("、".join(row.get("suggested_roles") or [])),
            row.get("quality_score") or 0,
            _csv_safe(row.get("audio_type") or ""),
            hd_info.orientation,
            f"{hd_info.width}x{hd_info.height}",
            hd_info.fps,
            hd_info.duration_sec or row.get("duration_sec"),
            f"{row.get('start_sec')}~{row.get('end_sec')}",
            _csv_safe(row.get("source_rel_path") or ""),
            row.get("source_sha256") or "",
            row.get("group_id") or "",
            row["_id"],
        ])

    catalog = {
        "schema_version": "1.0",
        "exported_at": now().isoformat(),
        "export_quality": export_quality,
        "merchant_id": scheme.get("merchant_id"),
        "scheme": {
            "id": scheme["_id"],
            "name": scheme.get("name"),
            "folder_id": scheme.get("folder_id"),
            "source_root": scheme.get("source_root_snapshot"),
            "model": scheme.get("model"),
            "prompt_version": scheme.get("prompt_version"),
            "menu_version": scheme.get("menu_version"),
            "rules": scheme.get("rules") or [],
            "pitfalls": scheme.get("pitfalls") or [],
        },
        "total_clips": len(catalog_clips),
        "clips": catalog_clips,
    }
    catalog_path = export_dir / "video-catalog.json"
    catalog_path.write_text(json.dumps(catalog, ensure_ascii=False, indent=2), encoding="utf-8")
    manifest_path = export_dir / "manifest.csv"
    manifest_path.write_bytes(b"\xef\xbb\xbf" + csv_buf.getvalue().encode("utf-8"))

    return {
        "directory": str(export_dir),
        "count": len(catalog_clips),
        "export_quality": export_quality,
        "catalog_path": str(catalog_path),
        "manifest_path": str(manifest_path),
        "clips": catalog_clips,
    }


def export_scheme_csv(db, scheme: dict[str, Any]) -> bytes:
    buf = io.StringIO()
    writer = csv.writer(buf)
    writer.writerow([
        "名称", "大类", "动作", "景别", "运镜", "视角", "推荐段落",
        "质量分", "音频属性", "横竖屏", "分辨率", "帧率", "时长(s)",
        "起止秒数", "状态", "入选", "原片路径", "切片ID",
    ])
    for row in db[CLIP_COLLECTION].find({"scheme_id": scheme["_id"]}).sort("created_at", 1):
        writer.writerow([
            _csv_safe(row.get("display_name") or ""),
            _csv_safe(row.get("category") or ""),
            _csv_safe("、".join(row.get("actions") or [])),
            _csv_safe(row.get("shot_size") or ""),
            _csv_safe(row.get("camera_motion") or ""),
            _csv_safe(row.get("camera_angle") or ""),
            _csv_safe("、".join(row.get("suggested_roles") or [])),
            row.get("quality_score") or 0,
            _csv_safe(row.get("audio_type") or ""),
            row.get("orientation") or "",
            f"{row.get('width', 0)}x{row.get('height', 0)}",
            row.get("fps") or 0,
            row.get("duration_sec") or 0,
            f"{row.get('start_sec', 0)}~{row.get('end_sec', 0)}",
            row.get("effective_decision") or "",
            "是" if row.get("manual_pick") else "否",
            _csv_safe(row.get("source_rel_path") or ""),
            row["_id"],
        ])
    return b"\xef\xbb\xbf" + buf.getvalue().encode("utf-8")
