"""Offline read-only SMB video batch preparer for Orca worker contact-sheet inspection.

Scans a scheme's video source read-only, deduplicates via fast hash + streaming
SHA-256, extracts 1fps rotated/tonemapped frames, renders timestamped contact
sheet JPEGs, caches raw sampled frames locally, and writes batch manifests.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import threading
import time
import uuid
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import BACKEND_DIR, Settings, get_settings  # noqa: E402
from app.db import create_client, get_database  # noqa: E402
from app.services import material_filter_files as files  # noqa: E402
from app.services import video_classifier as classifier  # noqa: E402
from app.services import video_contact_sheet as contact_sheet  # noqa: E402
from app.services import video_filters as store  # noqa: E402
from app.services import video_probe  # noqa: E402
from app.services.material_filter_files import MaterialFilterFileError, SourceEntry  # noqa: E402
from app.services.scoped_db import ScopedDatabase  # noqa: E402


def configure_env_file(env_file: str | Path | None) -> None:
    if env_file is not None:
        candidate = Path(env_file)
        if not candidate.is_file() and not candidate.is_absolute():
            alt = PROJECT_ROOT / candidate
            if alt.is_file():
                candidate = alt
            else:
                alt_backend = BACKEND_DIR / candidate
                if alt_backend.is_file():
                    candidate = alt_backend
        if not candidate.is_file():
            raise SystemExit(f"找不到环境配置文件：{env_file}")
        os.environ["SOCIAL_MEDIA_ENV_FILE"] = str(candidate.resolve())
    elif not os.environ.get("SOCIAL_MEDIA_ENV_FILE"):
        default_env = BACKEND_DIR / ".env.local"
        if default_env.is_file():
            os.environ["SOCIAL_MEDIA_ENV_FILE"] = str(default_env.resolve())
    get_settings.cache_clear()


def _parse_files_arg(raw_files: list[str] | None) -> list[str]:
    items: list[str] = []
    seen: set[str] = set()
    for raw in raw_files or []:
        for part in str(raw).split(","):
            norm = part.strip().replace("\\", "/").strip("/")
            if norm and norm.casefold() not in seen:
                seen.add(norm.casefold())
                items.append(norm)
    return items


def _resolve_requested_entries(
    source_root: str | Path,
    requested_files: list[str],
    *,
    subpath_filter: str = "",
) -> list[SourceEntry]:
    root = Path(source_root)
    if not root.is_dir():
        raise MaterialFilterFileError("source_unavailable", f"来源目录不存在或不是文件夹：{root}", 422)
    root_real = os.path.normcase(os.path.realpath(root))
    sub = str(subpath_filter or "").strip().replace("\\", "/").strip("/")

    entries: list[SourceEntry] = []
    for rel in requested_files:
        candidate_rel = rel
        target = root / candidate_rel
        if not target.is_file() and sub and not rel.casefold().startswith(sub.casefold() + "/"):
            candidate_rel = f"{sub}/{rel}"
            target = root / candidate_rel
        if not target.is_file():
            raise MaterialFilterFileError("source_missing", f"指定的原片不存在：{rel}", 404)
        target_real = os.path.normcase(os.path.realpath(target))
        if not (target_real == root_real or target_real.startswith(root_real + os.sep)):
            raise MaterialFilterFileError("source_traversal", f"指定路径越界：{rel}", 422)
        if not video_probe.is_supported_video(target.name):
            raise MaterialFilterFileError("source_unsupported", f"不支持的视频格式：{rel}", 422)
        if sub:
            rel_cf = candidate_rel.casefold()
            sub_cf = sub.casefold()
            if not (rel_cf == sub_cf or rel_cf.startswith(sub_cf + "/")):
                continue
        stat = target.stat(follow_symlinks=False)
        entries.append(
            SourceEntry(
                relative_path=candidate_rel,
                name=target.name,
                size=int(stat.st_size),
                mtime_ns=int(stat.st_mtime_ns),
                absolute_path=str(target),
            )
        )
    return entries


def _find_db_fast_hash_candidates(
    db,
    *,
    scheme_id: str,
    rule_signature: str,
    fast_hash: str,
    current_key: str,
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []
    for cand in db[store.FILE_COLLECTION].find(
        {
            "scheme_id": scheme_id,
            "fast_hash": fast_hash,
            "status": "processed",
            "path_key": {"$ne": current_key},
        }
    ):
        existing_sig = cand.get("rule_signature")
        if not existing_sig or existing_sig == rule_signature:
            candidates.append(cand)

    for cand in db[store.FILE_COLLECTION].find(
        {
            "fast_hash": fast_hash,
            "status": "processed",
            "scheme_id": {"$ne": scheme_id},
        }
    ):
        other_scheme = db[store.SCHEME_COLLECTION].find_one({"_id": cand.get("scheme_id")})
        if other_scheme and store.scheme_rule_signature(other_scheme) == rule_signature:
            candidates.append(cand)
    return candidates


def _resolve_db_candidate_sha256(
    db,
    cand: dict[str, Any],
    *,
    default_source_root: str | Path,
    max_bytes: int,
) -> str | None:
    sha = str(cand.get("source_sha256") or "").strip()
    if sha and not sha.startswith("fast:"):
        return sha
    rel = str(cand.get("relative_path") or "").strip()
    if not rel:
        return None
    root_path = Path(default_source_root)
    folder_id = cand.get("folder_id")
    if folder_id:
        try:
            cand_folder = store.get_folder(db, str(folder_id))
            root_path = Path(cand_folder["source_root"])
        except Exception:  # noqa: BLE001
            pass
    cand_file = root_path / rel
    if not cand_file.is_file():
        return None
    computed, _, _ = video_probe.compute_sha256_streaming(cand_file, max_bytes=max_bytes)
    return computed


def _compact_menu(menu: dict[str, Any] | None) -> dict[str, Any] | None:
    if not isinstance(menu, dict) or not menu.get("items"):
        return None
    return {
        "menu_version": menu.get("menu_version"),
        "name_format": menu.get("name_format") or "zh_en",
        "items": [
            {"id": it["id"], "zh": it.get("zh"), "en": it.get("en")}
            for it in menu["items"]
            if isinstance(it, dict) and it.get("id")
        ],
        "ambiguity_groups": menu.get("ambiguity_groups") or [],
    }


def _build_scheme_context(
    scheme: dict[str, Any],
    folder: dict[str, Any],
    *,
    merchant_id: str,
    rule_signature: str,
    active_rules: list[dict[str, str]],
) -> dict[str, Any]:
    rule_id_hint = active_rules[0]["id"] if active_rules else "rule_id"
    return {
        "schema_version": "1.0",
        "merchant_id": merchant_id,
        "scheme_id": scheme["_id"],
        "scheme_name": scheme.get("name") or "",
        "folder_id": folder["_id"],
        "source_root": folder.get("source_root") or "",
        "rule_signature": rule_signature,
        "prompt_version": scheme.get("prompt_version") or classifier.PROMPT_VERSION,
        "active_rules": active_rules,
        "rule_boundary_notes": [
            "仅依据 active_rules 列出的规则逐条判定 pass/fail/uncertain 与简短可见证据。",
            "未在 active_rules 列出的情况（如未启用的陷阱规则、画质轻微波动、后厨白毛巾/正常灶台油渍等）一律不判 fail 或 uncertain。",
            "每帧左上角黑底黄字 MM:SS.s 为系统附加时间戳标记，拼图顶部为系统标题条，绝不能误判为视频自带字幕或水印。",
            "仅当 category 为「菜品食物」且确认为菜单项时使用 matched；外观/口味相近无法确认时使用 ambiguous 并填 candidate_menu_ids；菜单外/环境/人物使用 generated 且 selected_menu_id=null。",
            "不设 15 秒切片上限：同一连续干净镜头请整条保留为 1 个 segment（覆盖整个窗口即可），仅在物理切镜、明显主体/场景变化或扣除局部脏段时才拆分，不要人为拆成 10–15 秒碎段。",
        ],
        "menu": _compact_menu(scheme.get("menu")),
        "enums": {
            "categories": list(classifier.CATEGORIES),
            "shot_sizes": list(classifier.SHOT_SIZES),
            "camera_motions": list(classifier.CAMERA_MOTIONS),
            "camera_angles": list(classifier.CAMERA_ANGLES),
            "suggested_roles": list(classifier.SUGGESTED_ROLES),
            "audio_types": list(classifier.AUDIO_TYPES),
            "verdicts": sorted(classifier.VERDICTS),
            "naming_statuses": ["matched", "ambiguous", "generated"],
        },
        "results_schema": {
            "description": "每个 batch_XXX 目录输出一份 results.json，由 import_video_results.py 校验并导入本机 MongoDB。",
            "template": {
                "batch_id": "batch_001",
                "model": "orca-antigravity-low",
                "items": [
                    {
                        "file_key": "<manifest item file_key>",
                        "relative_path": "<manifest item relative_path>",
                        "windows": [
                            {
                                "window_index": 0,
                                "dirty_ranges": [
                                    {
                                        "start_sec": 0.0,
                                        "end_sec": 0.0,
                                        "rule_id": rule_id_hint,
                                        "verdict": "fail|uncertain",
                                        "reason": "可见证据",
                                    }
                                ],
                                "segments": [
                                    {
                                        "start_sec": 0.0,
                                        "end_sec": 6.0,
                                        "category": "菜品食物",
                                        "naming_status": "generated",
                                        "selected_menu_id": None,
                                        "candidate_menu_ids": [],
                                        "name_zh": "中文名称",
                                        "name_en": None,
                                        "tags_zh": ["可见内容标签1", "可见内容标签2"],
                                        "tags_en": ["tag1", "tag2"],
                                        "summary": "一句话动态画面描述",
                                        "actions": ["冒热气"],
                                        "shot_size": "特写",
                                        "camera_motion": "推近",
                                        "camera_angle": "高斜拍",
                                        "mood_lighting": ["暖光烟火气"],
                                        "suggested_roles": ["核心菜品展示"],
                                        "quality_score": 4,
                                        "audio_type": "烹饪现场声",
                                        "rules": [
                                            {"id": r["id"], "verdict": "pass", "reason": "可见证据"}
                                            for r in active_rules
                                        ],
                                    }
                                ],
                            }
                        ],
                    }
                ],
            },
        },
    }


def _write_json(path: Path, payload: Any) -> None:
    files._atomic_write(path.parent, path.name, json.dumps(payload, ensure_ascii=False, indent=2).encode("utf-8"))


_LOG_LOCK = threading.Lock()


def _thread_safe_log(message: str) -> None:
    with _LOG_LOCK:
        print(message, file=sys.stderr, flush=True)


def _prepare_single_item(
    task: dict[str, Any],
    *,
    settings: Settings,
    tmp_stage_dir: Path,
    cols: int,
    max_rows: int,
    cell_width: int,
    jpeg_quality: int,
    hw_encoder: str | None,
    stage_source_locally: bool | None,
) -> dict[str, Any]:
    entry: SourceEntry = task["entry"]
    source_path = Path(entry.absolute_path)
    should_stage = (
        bool(stage_source_locally)
        if stage_source_locally is not None
        else video_probe.is_remote_source_path(source_path)
    )
    need_sha_during_work = task["known_sha256"] is None
    temp_source_path: Path | None = None
    copy_sec = 0.0
    sha_computed = 0

    try:
        if should_stage:
            suffix = source_path.suffix.lower() if source_path.suffix else ".mp4"
            temp_name = f"{task['item_slug']}_{uuid.uuid4().hex[:8]}{suffix}"
            t_copy = time.monotonic()
            temp_source_path, computed_sha, size, mtime_ns = video_probe.copy_source_to_local_temp(
                source_path,
                tmp_stage_dir,
                temp_name=temp_name,
                compute_sha256=need_sha_during_work,
                max_bytes=settings.video_filter_max_source_bytes,
            )
            copy_sec = round(time.monotonic() - t_copy, 3)
            working_path = temp_source_path
            if need_sha_during_work:
                sha256 = str(computed_sha)
                sha_computed = 1
            else:
                sha256 = str(task["known_sha256"])
        else:
            working_path = source_path
            if need_sha_during_work:
                sha256, size, mtime_ns = video_probe.compute_sha256_streaming(
                    working_path,
                    max_bytes=settings.video_filter_max_source_bytes,
                )
                sha_computed = 1
            else:
                sha256 = str(task["known_sha256"])
                size = task["size"]
                mtime_ns = task["mtime_ns"]

        info = video_probe.probe_video(working_path)
        prefilter = video_probe.run_local_prefilter(
            working_path,
            info,
            max_side=settings.video_filter_model_image_max_side,
            timeout_seconds=settings.video_filter_ffmpeg_timeout_seconds,
        )
        planned_windows = classifier.plan_frame_windows(
            prefilter.frames,
            duration_sec=info.duration_sec,
            scene_cuts=prefilter.scene_cuts,
        )
        if not planned_windows:
            raise MaterialFilterFileError("no_frames", f"未能从视频抽取到有效关键帧：{entry.relative_path}", 422)

        frames_dir: Path = task["frames_dir"]
        sheets_dir: Path = task["sheets_dir"]
        proxy_file: Path = task["proxy_file"]

        sampled_records: list[dict[str, Any]] = []
        for idx, frame in enumerate(prefilter.frames):
            fname = f"frame_{idx:04d}.jpg"
            files._atomic_write(frames_dir, fname, frame.jpeg_bytes)
            sampled_records.append(
                {
                    "index": idx,
                    "timestamp_sec": frame.timestamp_sec,
                    "filename": fname,
                    "laplacian_var": frame.laplacian_var,
                    "bad_reasons": list(frame.bad_reasons),
                }
            )

        sheets_count = 0
        window_records: list[dict[str, Any]] = []
        for win_idx, (w_start, w_end, w_frames) in enumerate(planned_windows):
            w_bad = [
                b for b in prefilter.bad_ranges
                if b["end_sec"] > w_start and b["start_sec"] < w_end
            ]
            w_cuts = [c for c in prefilter.scene_cuts if w_start <= c <= w_end]
            sheet_records = contact_sheet.write_window_contact_sheets(
                sheets_dir,
                window_index=win_idx,
                frames=w_frames,
                file_name=entry.name,
                window_start=w_start,
                window_end=w_end,
                info=info,
                audio_stats=prefilter.audio_stats,
                cols=cols,
                max_rows=max_rows,
                cell_width=cell_width,
                jpeg_quality=jpeg_quality,
            )
            sheets_count += len(sheet_records)
            window_records.append(
                {
                    "window_index": win_idx,
                    "start_sec": w_start,
                    "end_sec": w_end,
                    "frame_count": len(w_frames),
                    "timestamps_sec": [round(float(f.timestamp_sec), 2) for f in w_frames],
                    "prefilter_bad_ranges": w_bad,
                    "scene_cuts": w_cuts,
                    "contact_sheets": sheet_records,
                }
            )

        t_proxy = time.monotonic()
        resolved_proxy, proxy_encoder = video_probe.transcode_source_proxy(
            working_path,
            proxy_file,
            info,
            hw_encoder=hw_encoder,
            timeout_seconds=settings.video_filter_ffmpeg_timeout_seconds,
        )
        proxy_sec = round(time.monotonic() - t_proxy, 3)

        item_record = {
            "file_key": task["file_key"],
            "relative_path": entry.relative_path.replace("\\", "/"),
            "original_name": entry.name,
            "size": size,
            "mtime_ns": mtime_ns,
            "fast_hash": task["fast_hash"],
            "source_sha256": sha256,
            "source_proxy_path": str(resolved_proxy),
            "source_proxy_encoder": proxy_encoder,
            "technical": asdict(info),
            "audio_stats": asdict(prefilter.audio_stats),
            "scene_cuts": prefilter.scene_cuts,
            "prefilter_bad_ranges": prefilter.bad_ranges,
            "frames_dir": str(frames_dir),
            "sampled_frames": sampled_records,
            "windows": window_records,
        }
        return {
            "idx": task["idx"],
            "batch_id": task["batch_id"],
            "item": item_record,
            "sheets_count": sheets_count,
            "sha_computed": sha_computed,
            "copy_sec": copy_sec,
            "proxy_sec": proxy_sec,
            "staged": should_stage,
        }
    finally:
        if temp_source_path is not None:
            temp_lp = files.long_path(temp_source_path)
            if os.path.exists(temp_lp):
                try:
                    os.unlink(temp_lp)
                except OSError as exc:
                    _thread_safe_log(f"[WARN] 清理临时原片失败 {temp_source_path}: {exc}")


def prepare_batches(
    db,
    settings: Settings,
    *,
    merchant_id: str,
    scheme_id: str,
    subpath: str = "",
    files_list: list[str] | None = None,
    limit: int | None = None,
    skip_processed: bool = True,
    full_sha256: bool = False,
    batch_size: int = 15,
    work_dir: str | Path | None = None,
    cols: int = contact_sheet.DEFAULT_COLS,
    max_rows: int = contact_sheet.DEFAULT_MAX_ROWS,
    cell_width: int = contact_sheet.DEFAULT_CELL_WIDTH,
    jpeg_quality: int = contact_sheet.DEFAULT_JPEG_QUALITY,
    workers: int = 2,
    hw_encoder: str | None = None,
    stage_source_locally: bool | None = None,
) -> dict[str, Any]:
    started_at = time.monotonic()
    workers = max(1, min(6, int(workers)))
    resolved_hw_pref = hw_encoder if hw_encoder is not None else settings.video_proxy_hw_encoder

    scheme = store.get_scheme(db, scheme_id)
    folder = store.get_folder(db, scheme["folder_id"])
    source_root = folder["source_root"]
    scheme_dir = store.scheme_directory(settings, scheme)

    if work_dir is not None:
        resolved_work_dir = files.ensure_local_directory(Path(work_dir))
    else:
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
        resolved_work_dir = files.ensure_local_directory(scheme_dir / "agent-batches" / stamp)

    effective_subpath = str(subpath or "").strip().replace("\\", "/").strip("/")
    if not effective_subpath and not files_list:
        effective_subpath = str(scheme.get("subpath_filter") or "").strip().replace("\\", "/").strip("/")

    requested = _parse_files_arg(files_list)
    if requested:
        entries = _resolve_requested_entries(source_root, requested, subpath_filter=effective_subpath)
    else:
        entries = video_probe.scan_video_source(
            source_root,
            recursive=bool(scheme.get("recursive", True)),
            subpath_filter=effective_subpath,
            max_files=max(settings.video_filter_max_files_per_run, 5000),
        )

    rule_sig = store.scheme_rule_signature(scheme)
    active_rules = classifier.active_rules_for_scheme(scheme)
    batch_size = max(1, int(batch_size))

    skipped_processed = 0
    duplicates: list[dict[str, Any]] = []
    seen_unique_by_fast: dict[str, list[dict[str, Any]]] = {}
    planned_tasks: list[dict[str, Any]] = []
    full_sha256_computed = 0

    for entry in entries:
        if limit is not None and len(planned_tasks) >= int(limit):
            break

        key = store.path_key(entry.relative_path)
        existing_file = store.get_file(db, scheme_id, key) if skip_processed else None
        if (
            existing_file
            and existing_file.get("status") in {"processed", "dedup_skipped"}
            and (not existing_file.get("rule_signature") or existing_file.get("rule_signature") == rule_sig)
            and existing_file.get("size") == entry.size
            and existing_file.get("mtime_ns") == entry.mtime_ns
        ):
            skipped_processed += 1
            continue

        fast_hash = video_probe.compute_fast_hash(entry.absolute_path, size=entry.size)
        size = entry.size
        mtime_ns = entry.mtime_ns

        existing_compatible = bool(
            existing_file
            and existing_file.get("status") in {"processed", "dedup_skipped"}
            and (not existing_file.get("rule_signature") or existing_file.get("rule_signature") == rule_sig)
        )
        if (
            existing_compatible
            and not full_sha256
            and existing_file.get("fast_hash") == fast_hash
            and existing_file.get("size") == entry.size
            and str(existing_file.get("source_sha256") or "") == f"fast:{fast_hash}"
        ):
            skipped_processed += 1
            continue

        db_candidates = _find_db_fast_hash_candidates(
            db,
            scheme_id=scheme_id,
            rule_signature=rule_sig,
            fast_hash=fast_hash,
            current_key=key,
        )
        in_batch_candidates = seen_unique_by_fast.get(fast_hash) or []
        need_full_sha_now = (
            bool(db_candidates)
            or bool(in_batch_candidates)
            or (
                existing_compatible
                and existing_file.get("fast_hash") == fast_hash
                and not str(existing_file.get("source_sha256") or "").startswith("fast:")
            )
        )

        if need_full_sha_now:
            sha256, size, mtime_ns = video_probe.compute_sha256_streaming(
                entry.absolute_path,
                max_bytes=settings.video_filter_max_source_bytes,
            )
            full_sha256_computed += 1
            known_sha256: str | None = sha256
        elif full_sha256:
            # Defer full SHA-256 to the worker's single sequential read so SMB is read only once.
            sha256 = ""
            known_sha256 = None
        else:
            sha256 = f"fast:{fast_hash}"
            known_sha256 = sha256

        if (
            existing_compatible
            and known_sha256
            and existing_file.get("source_sha256") == known_sha256
        ):
            skipped_processed += 1
            continue

        db_dup = None
        if db_candidates:
            for cand in db_candidates:
                cand_sha = _resolve_db_candidate_sha256(
                    db,
                    cand,
                    default_source_root=source_root,
                    max_bytes=settings.video_filter_max_source_bytes,
                )
                if cand_sha and cand_sha == sha256:
                    db_dup = cand
                    break
        if db_dup is not None:
            duplicates.append(
                {
                    "file_key": key,
                    "relative_path": entry.relative_path.replace("\\", "/"),
                    "original_name": entry.name,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "fast_hash": fast_hash,
                    "source_sha256": sha256,
                    "duplicate_of_in_db": True,
                    "duplicate_of_file_id": db_dup["_id"],
                    "duplicate_of_file_key": db_dup.get("path_key") or store.path_key(db_dup["relative_path"]),
                    "duplicate_of_rel_path": db_dup["relative_path"],
                    "tech_info": db_dup.get("tech_info") or {},
                }
            )
            continue

        batch_dup = None
        if in_batch_candidates:
            for cand_task in in_batch_candidates:
                cand_sha = cand_task["known_sha256"]
                if cand_sha is None or str(cand_sha).startswith("fast:"):
                    primary_sha, _, _ = video_probe.compute_sha256_streaming(
                        cand_task["entry"].absolute_path,
                        max_bytes=settings.video_filter_max_source_bytes,
                    )
                    cand_task["known_sha256"] = primary_sha
                    cand_sha = primary_sha
                    full_sha256_computed += 1
                if cand_sha == sha256:
                    batch_dup = cand_task
                    break
        if batch_dup is not None:
            duplicates.append(
                {
                    "file_key": key,
                    "relative_path": entry.relative_path.replace("\\", "/"),
                    "original_name": entry.name,
                    "size": size,
                    "mtime_ns": mtime_ns,
                    "fast_hash": fast_hash,
                    "source_sha256": sha256,
                    "duplicate_of_in_db": False,
                    "duplicate_of_file_id": None,
                    "duplicate_of_file_key": batch_dup["file_key"],
                    "duplicate_of_rel_path": batch_dup["entry"].relative_path.replace("\\", "/"),
                    "tech_info": {},
                }
            )
            continue

        idx = len(planned_tasks)
        batch_index = (idx // batch_size) + 1
        batch_id = f"batch_{batch_index:03d}"
        batch_dir = files.ensure_local_directory(resolved_work_dir / batch_id)
        item_slug = f"{idx + 1:03d}"

        frames_dir = files.ensure_local_directory(batch_dir / "f" / item_slug)
        sheets_dir = files.ensure_local_directory(batch_dir / "s" / item_slug)
        proxy_dir = files.ensure_local_directory(batch_dir / "p")
        proxy_file = proxy_dir / f"{item_slug}.mp4"

        task = {
            "idx": idx,
            "batch_id": batch_id,
            "item_slug": item_slug,
            "file_key": key,
            "entry": entry,
            "size": size,
            "mtime_ns": mtime_ns,
            "fast_hash": fast_hash,
            "known_sha256": known_sha256,
            "frames_dir": frames_dir,
            "sheets_dir": sheets_dir,
            "proxy_file": proxy_file,
        }
        planned_tasks.append(task)
        seen_unique_by_fast.setdefault(fast_hash, []).append(task)

    batch_items: dict[str, list[dict[str, Any]]] = {}
    total_sheets = 0
    total_copy_sec = 0.0
    total_proxy_sec = 0.0
    staged_count = 0
    selected_proxy_encoder = "libx264"

    if planned_tasks:
        selected_proxy_encoder = video_probe.probe_proxy_video_encoder(resolved_hw_pref)
        tmp_stage_dir = files.ensure_local_directory(resolved_work_dir / ".tmp")
        worker_kwargs = {
            "settings": settings,
            "tmp_stage_dir": tmp_stage_dir,
            "cols": cols,
            "max_rows": max_rows,
            "cell_width": cell_width,
            "jpeg_quality": jpeg_quality,
            "hw_encoder": resolved_hw_pref,
            "stage_source_locally": stage_source_locally,
        }
        try:
            if workers == 1 or len(planned_tasks) == 1:
                results = [_prepare_single_item(t, **worker_kwargs) for t in planned_tasks]
            else:
                with ThreadPoolExecutor(max_workers=workers, thread_name_prefix="vprep") as executor:
                    futures = [executor.submit(_prepare_single_item, t, **worker_kwargs) for t in planned_tasks]
                    results = [f.result() for f in futures]
        finally:
            try:
                if tmp_stage_dir.is_dir() and not any(tmp_stage_dir.iterdir()):
                    tmp_stage_dir.rmdir()
            except OSError:
                pass

        results.sort(key=lambda r: r["idx"])
        for res in results:
            batch_items.setdefault(res["batch_id"], []).append(res["item"])
            total_sheets += res["sheets_count"]
            full_sha256_computed += res["sha_computed"]
            total_copy_sec += res["copy_sec"]
            total_proxy_sec += res["proxy_sec"]
            if res["staged"]:
                staged_count += 1

    total_unique = len(planned_tasks)

    context_path = resolved_work_dir / "scheme_context.json"
    _write_json(
        context_path,
        _build_scheme_context(
            scheme,
            folder,
            merchant_id=merchant_id,
            rule_signature=rule_sig,
            active_rules=active_rules,
        ),
    )

    duplicates_path = resolved_work_dir / "duplicates.json"
    _write_json(
        duplicates_path,
        {
            "schema_version": "1.0",
            "merchant_id": merchant_id,
            "scheme_id": scheme_id,
            "rule_signature": rule_sig,
            "total_duplicates": len(duplicates),
            "items": duplicates,
        },
    )

    batch_summaries: list[dict[str, Any]] = []
    for batch_id, items in sorted(batch_items.items()):
        batch_dir = resolved_work_dir / batch_id
        manifest_path = batch_dir / "manifest.json"
        results_path = batch_dir / "results.json"
        manifest_payload = {
            "schema_version": "1.0",
            "batch_id": batch_id,
            "merchant_id": merchant_id,
            "scheme_id": scheme_id,
            "rule_signature": rule_sig,
            "expected_results_path": str(results_path),
            "item_count": len(items),
            "items": items,
        }
        _write_json(manifest_path, manifest_payload)
        batch_summaries.append(
            {
                "batch_id": batch_id,
                "manifest_path": str(manifest_path),
                "expected_results_path": str(results_path),
                "item_count": len(items),
                "contact_sheets": sum(len(w["contact_sheets"]) for it in items for w in it["windows"]),
            }
        )

    elapsed_sec = round(time.monotonic() - started_at, 2)
    return {
        "work_dir": str(resolved_work_dir),
        "scheme_context_path": str(context_path),
        "duplicates_path": str(duplicates_path),
        "merchant_id": merchant_id,
        "scheme_id": scheme_id,
        "workers": workers,
        "proxy_encoder": selected_proxy_encoder,
        "staged_local_copies": staged_count,
        "smb_copy_sec": round(total_copy_sec, 2),
        "proxy_transcode_sec": round(total_proxy_sec, 2),
        "scanned_candidates": len(entries),
        "skipped_processed": skipped_processed,
        "unique_items": total_unique,
        "duplicates_found": len(duplicates),
        "full_sha256_computed": full_sha256_computed,
        "total_batches": len(batch_summaries),
        "total_contact_sheets": total_sheets,
        "batches": batch_summaries,
        "elapsed_sec": elapsed_sec,
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Read-only SMB video batch preparer with 1fps sampling and contact sheets."
    )
    parser.add_argument(
        "--env-file",
        default=str(BACKEND_DIR / ".env.local"),
        help="环境配置文件路径，默认 backend/.env.local",
    )
    parser.add_argument("--merchant-id", required=True, help="商户 ID")
    parser.add_argument("--scheme-id", required=True, help="视频筛选方案 ID")
    parser.add_argument("--subpath", default="", help="可选：按子目录过滤")
    parser.add_argument(
        "--files",
        action="append",
        default=[],
        help="可选：相对路径列表（支持逗号分隔或重复传参）",
    )
    parser.add_argument("--limit", type=int, default=None, help="最多备料 N 条未处理唯一原片")
    parser.add_argument(
        "--skip-processed",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="跳过已处理且规则签名一致的文件（默认开启，可用 --no-skip-processed 关闭）",
    )
    parser.add_argument(
        "--full-sha256",
        action="store_true",
        default=False,
        help="强制对全部候选视频流式计算全量 SHA-256（默认仅在 fast_hash 碰撞时计算）",
    )
    parser.add_argument("--batch-size", type=int, default=15, help="每批最多原片数量（默认 15）")
    parser.add_argument("--work-dir", default=None, help="输出批次目录（默认 <scheme_dir>/agent-batches/<timestamp>/）")
    parser.add_argument("--cols", type=int, default=contact_sheet.DEFAULT_COLS, help="拼图列数（默认 3）")
    parser.add_argument("--max-rows", type=int, default=contact_sheet.DEFAULT_MAX_ROWS, help="每张拼图最大行数（默认 3）")
    parser.add_argument("--cell-width", type=int, default=contact_sheet.DEFAULT_CELL_WIDTH, help="单格像素宽（默认 480）")
    parser.add_argument("--jpeg-quality", type=int, default=contact_sheet.DEFAULT_JPEG_QUALITY, help="拼图 JPEG 质量（默认 85）")
    parser.add_argument(
        "--workers",
        type=int,
        default=2,
        help="并发备料线程数（默认 2，允许 1–6）",
    )
    parser.add_argument(
        "--hw-encoder",
        default=None,
        help="覆盖轻量代理硬件编码器偏好：auto|off|qsv|nvenc|amf|mf（默认取配置 VIDEO_PROXY_HW_ENCODER=auto）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    if args.workers < 1 or args.workers > 6:
        parser.error("--workers 必须在 1 到 6 之间")
    configure_env_file(args.env_file)
    settings = get_settings()
    client = create_client(settings.mongodb_uri)
    try:
        db = ScopedDatabase(get_database(client, settings.mongodb_database), args.merchant_id)
        summary = prepare_batches(
            db,
            settings,
            merchant_id=args.merchant_id,
            scheme_id=args.scheme_id,
            subpath=args.subpath,
            files_list=args.files,
            limit=args.limit,
            skip_processed=bool(args.skip_processed),
            full_sha256=bool(args.full_sha256),
            batch_size=args.batch_size,
            work_dir=args.work_dir,
            cols=args.cols,
            max_rows=args.max_rows,
            cell_width=args.cell_width,
            jpeg_quality=args.jpeg_quality,
            workers=args.workers,
            hw_encoder=args.hw_encoder,
        )
    finally:
        client.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
