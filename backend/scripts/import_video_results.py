"""Validate and import Orca worker video results into local MongoDB via ScopedDatabase.

Reads ``batch_*/manifest.json`` and ``batch_*/results.json`` produced by the
offline preparer + worker, runs the exact same ``video_classifier.validate_window_payload``
rules/dirty-range/menu/4D validation, saves cached cover thumbnails, transcodes
Web-playable proxy MP4s, writes ``video_filter_files`` / ``video_filter_clips`` /
``video_filter_runs``, records cross-directory duplicates, and updates clip groups.
"""

from __future__ import annotations

import argparse
import json
import os
import sys
import time
import uuid
from dataclasses import asdict
from pathlib import Path
from typing import Any

BACKEND_ROOT = Path(__file__).resolve().parents[1]
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import BACKEND_DIR, Settings, get_settings  # noqa: E402
from app.db import create_client, get_database  # noqa: E402
from app.services import material_filter_files as files  # noqa: E402
from app.services import material_similarity as similarity  # noqa: E402
from app.services import video_classifier as classifier  # noqa: E402
from app.services import video_filters as store  # noqa: E402
from app.services import video_probe  # noqa: E402
from app.services.material_filter_files import SourceEntry  # noqa: E402
from app.services.scoped_db import ScopedDatabase  # noqa: E402
from scripts.prepare_video_batches import configure_env_file  # noqa: E402


def _tech_info_from_dict(raw: dict[str, Any]) -> video_probe.VideoTechnicalInfo:
    w = int(raw.get("width") or 0)
    h = int(raw.get("height") or 0)
    return video_probe.VideoTechnicalInfo(
        duration_sec=float(raw.get("duration_sec") or 0.0),
        codec_name=str(raw.get("codec_name") or ""),
        pix_fmt=str(raw.get("pix_fmt") or ""),
        color_transfer=str(raw.get("color_transfer") or ""),
        color_primaries=str(raw.get("color_primaries") or ""),
        color_space=str(raw.get("color_space") or ""),
        is_hdr=bool(raw.get("is_hdr")),
        raw_width=int(raw.get("raw_width") or w),
        raw_height=int(raw.get("raw_height") or h),
        rotation=int(raw.get("rotation") or 0),
        width=w,
        height=h,
        orientation=str(raw.get("orientation") or video_probe.compute_orientation(w, h)),
        aspect_ratio=str(raw.get("aspect_ratio") or video_probe.compute_aspect_ratio(w, h)),
        fps=float(raw.get("fps") or 0.0),
        fps_str=str(raw.get("fps_str") or ""),
        has_audio=bool(raw.get("has_audio", True)),
        audio_codec=str(raw.get("audio_codec") or ""),
    )


def _audio_stats_from_dict(raw: dict[str, Any]) -> video_probe.AudioStats:
    has_audio = bool(raw.get("has_audio", False))
    return video_probe.AudioStats(
        has_audio=has_audio,
        mean_volume_db=float(raw["mean_volume_db"]) if raw.get("mean_volume_db") is not None else None,
        max_volume_db=float(raw["max_volume_db"]) if raw.get("max_volume_db") is not None else None,
        silence_duration_sec=float(raw.get("silence_duration_sec") or 0.0),
        silence_ratio=float(raw.get("silence_ratio") or (0.0 if has_audio else 1.0)),
        suggested_audio_type=raw.get("suggested_audio_type"),
    )


def _resolve_source_proxy_path(manifest_item: dict[str, Any], batch_dir: Path) -> Path | None:
    raw = str(manifest_item.get("source_proxy_path") or "").strip()
    if not raw:
        return None
    candidate = Path(raw)
    if not candidate.is_absolute():
        candidate = batch_dir / candidate
    if candidate.is_file() and candidate.stat().st_size > 0:
        return candidate
    return None


def _pick_cached_representative_jpeg(
    manifest_item: dict[str, Any],
    source_path: Path,
    info: video_probe.VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    source_proxy_path: Path | None = None,
) -> bytes:
    mid = (start_sec + end_sec) / 2.0
    frames_dir_raw = str(manifest_item.get("frames_dir") or "").strip()
    sampled = manifest_item.get("sampled_frames") or []
    if frames_dir_raw and sampled:
        frames_dir = Path(frames_dir_raw)
        existing = [
            f for f in sampled
            if isinstance(f, dict) and f.get("filename") and (frames_dir / str(f["filename"])).is_file()
        ]
        in_range = [
            f for f in existing
            if start_sec - 0.5 <= float(f.get("timestamp_sec") or 0.0) <= end_sec + 0.5
        ]
        candidates = in_range or existing
        if candidates:
            best = min(
                candidates,
                key=lambda f: (
                    1 if f.get("bad_reasons") else 0,
                    abs(float(f.get("timestamp_sec") or 0.0) - mid),
                    -float(f.get("laplacian_var") or 0.0),
                ),
            )
            return (frames_dir / str(best["filename"])).read_bytes()
    fallback_input = source_proxy_path if (source_proxy_path is not None and source_proxy_path.is_file()) else source_path
    return video_probe.extract_single_frame_jpeg(fallback_input, info, timestamp_sec=mid, max_side=768)


def _discover_batch_dirs(work_dir: Path | None, batch: str | None) -> tuple[Path, list[Path]]:
    if batch:
        batch_path = Path(batch)
        if batch_path.is_dir() and (batch_path / "manifest.json").is_file():
            resolved_work = work_dir.resolve() if work_dir else batch_path.resolve().parent
            return resolved_work, [batch_path.resolve()]
        if work_dir is None:
            raise SystemExit(f"找不到批次目录 {batch}，请同时传 --work-dir")
        resolved_work = work_dir.resolve()
        candidate = resolved_work / batch
        if not candidate.is_dir():
            raise SystemExit(f"指定批次目录不存在：{candidate}")
        return resolved_work, [candidate]

    if work_dir is None:
        raise SystemExit("必须提供 --work-dir 或有效的 --batch 目录路径")
    resolved_work = work_dir.resolve()
    if not resolved_work.is_dir():
        raise SystemExit(f"工作目录不存在：{resolved_work}")
    batch_dirs = sorted(
        d for d in resolved_work.glob("batch_*")
        if d.is_dir() and (d / "manifest.json").is_file()
    )
    if not batch_dirs:
        raise SystemExit(f"工作目录下没有找到 batch_*/manifest.json：{resolved_work}")
    return resolved_work, batch_dirs


def _load_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))


def _validate_item_windows(
    manifest_item: dict[str, Any],
    result_item: dict[str, Any],
    *,
    rules: list[dict[str, str]],
    menu: dict[str, Any] | None,
    actual_model: str,
) -> tuple[video_probe.VideoTechnicalInfo, video_probe.AudioStats, list[classifier.VideoClipSegment]]:
    info = _tech_info_from_dict(manifest_item.get("technical") or {})
    audio_stats = _audio_stats_from_dict(manifest_item.get("audio_stats") or {})
    manifest_windows = manifest_item.get("windows") or []
    if not manifest_windows:
        raise classifier.VideoClassificationError("missing_windows", "manifest 缺少窗口定义")

    raw_windows = result_item.get("windows")
    if not isinstance(raw_windows, list):
        raise classifier.VideoClassificationError("invalid_result", "results 缺少 windows 数组")

    by_win_idx: dict[int, dict[str, Any]] = {}
    for w in raw_windows:
        if isinstance(w, dict) and "window_index" in w:
            try:
                by_win_idx[int(w["window_index"])] = w
            except (TypeError, ValueError):
                continue

    all_segments: list[classifier.VideoClipSegment] = []
    all_dirty: list[classifier.DirtyRange] = []
    scene_cuts_set: set[float] = {float(c) for c in (manifest_item.get("scene_cuts") or [])}
    for m_win in manifest_windows:
        for c in (m_win.get("scene_cuts") or []):
            scene_cuts_set.add(float(c))
    scene_cuts = sorted(scene_cuts_set)

    for m_win in manifest_windows:
        win_idx = int(m_win["window_index"])
        r_win = by_win_idx.get(win_idx)
        if r_win is None:
            raise classifier.VideoClassificationError("missing_window", f"缺少窗口 window_index={win_idx} 的识别结果")
        win_analysis = classifier.validate_window_payload(
            r_win,
            rules=rules,
            window_start=float(m_win["start_sec"]),
            window_end=float(m_win["end_sec"]),
            prefilter_bad_ranges=m_win.get("prefilter_bad_ranges") or [],
            audio_stats=audio_stats,
            menu=menu,
            actual_model=actual_model,
        )
        all_dirty.extend(win_analysis.dirty_ranges)
        classifier.append_non_overlapping_segments(
            all_segments,
            win_analysis.segments,
            scene_cuts=scene_cuts,
            dirty_ranges=all_dirty,
            duration_sec=info.duration_sec,
        )

    if not all_segments:
        raise classifier.VideoClassificationError("invalid_result", "窗口校验后未产生任何有效切片")
    return info, audio_stats, all_segments


def import_batches(
    db,
    settings: Settings,
    *,
    merchant_id: str,
    scheme_id: str,
    work_dir: str | Path | None = None,
    batch: str | None = None,
    dry_run: bool = False,
    model_label: str = "orca-antigravity-local",
    cleanup_source_proxies: bool = False,
) -> dict[str, Any]:
    started_at = time.monotonic()
    if not isinstance(db, ScopedDatabase) or db.merchant_id != merchant_id:
        raise ValueError("db 必须是绑定当前 merchant_id 的 ScopedDatabase 实例")

    scheme = store.get_scheme(db, scheme_id)
    folder = store.get_folder(db, scheme["folder_id"])
    source_root = Path(folder["source_root"])
    directory = store.scheme_directory(settings, scheme)
    rules = classifier.active_rules_for_scheme(scheme)
    menu = scheme.get("menu")
    rule_sig = store.scheme_rule_signature(scheme)

    resolved_work, batch_dirs = _discover_batch_dirs(
        Path(work_dir) if work_dir is not None else None,
        batch,
    )

    duplicates_path = resolved_work / "duplicates.json"
    duplicates_items: list[dict[str, Any]] = []
    if duplicates_path.is_file():
        dup_payload = _load_json(duplicates_path)
        if isinstance(dup_payload, dict) and isinstance(dup_payload.get("items"), list):
            duplicates_items = [d for d in dup_payload["items"] if isinstance(d, dict)]

    counters = store.empty_counters()
    errors: list[dict[str, str]] = []
    dry_run_clips: list[dict[str, Any]] = []
    processed_shas: set[str] = set()
    imported_files: list[str] = []
    proxy_transcode_sec = 0.0
    proxy_from_local_cache = 0
    proxy_from_source_fallback = 0
    cleaned_source_proxies = 0
    run_id: str | None = None

    if not dry_run:
        run_doc, created = store.create_run(
            db,
            scheme,
            request_id=f"vimport_{uuid.uuid4().hex[:12]}",
        )
        run_id = str(run_doc["_id"])
        db[store.RUN_COLLECTION].update_one(
            {"_id": run_id},
            {"$set": {"status": "running", "started_at": store.now()}},
        )

    try:
        for batch_dir in batch_dirs:
            batch_id = batch_dir.name
            manifest_path = batch_dir / "manifest.json"
            results_path = batch_dir / "results.json"

            try:
                manifest = _load_json(manifest_path)
            except Exception as exc:  # noqa: BLE001
                msg = f"{batch_id}/manifest.json 读取失败：{exc}"
                print(f"[ERROR] {msg}", file=sys.stderr)
                errors.append({"batch_id": batch_id, "relative_path": "", "error": msg})
                counters["errors"] += 1
                continue

            manifest_items = manifest.get("items") or []
            counters["scanned"] += len(manifest_items)
            if manifest.get("scheme_id") and manifest.get("scheme_id") != scheme_id:
                msg = f"{batch_id} 的 scheme_id={manifest.get('scheme_id')} 与目标方案 {scheme_id} 不一致"
                print(f"[ERROR] {msg}", file=sys.stderr)
                errors.append({"batch_id": batch_id, "relative_path": "", "error": msg})
                counters["errors"] += len(manifest_items)
                continue

            if not results_path.is_file():
                msg = f"{batch_id}/results.json 不存在，跳过该批次"
                print(f"[ERROR] {msg}", file=sys.stderr)
                errors.append({"batch_id": batch_id, "relative_path": "", "error": msg})
                counters["errors"] += len(manifest_items)
                continue

            try:
                results_payload = _load_json(results_path)
            except Exception as exc:  # noqa: BLE001
                msg = f"{batch_id}/results.json JSON 解析失败：{exc}"
                print(f"[ERROR] {msg}", file=sys.stderr)
                errors.append({"batch_id": batch_id, "relative_path": "", "error": msg})
                counters["errors"] += len(manifest_items)
                continue

            raw_items = results_payload.get("items") if isinstance(results_payload, dict) else None
            if not isinstance(raw_items, list):
                msg = f"{batch_id}/results.json 缺少 items 数组"
                print(f"[ERROR] {msg}", file=sys.stderr)
                errors.append({"batch_id": batch_id, "relative_path": "", "error": msg})
                counters["errors"] += len(manifest_items)
                continue

            batch_model = str((results_payload.get("model") or "") if isinstance(results_payload, dict) else "").strip()
            resolved_model = batch_model or model_label or "orca-antigravity-local"

            result_by_key: dict[str, dict[str, Any]] = {}
            for r_item in raw_items:
                if not isinstance(r_item, dict):
                    continue
                fkey = str(r_item.get("file_key") or "").strip()
                if not fkey and r_item.get("relative_path"):
                    fkey = store.path_key(str(r_item["relative_path"]))
                if fkey:
                    result_by_key[fkey] = r_item

            for m_item in manifest_items:
                rel_path = str(m_item.get("relative_path") or "")
                fkey = str(m_item.get("file_key") or store.path_key(rel_path))
                r_item = result_by_key.get(fkey)
                if r_item is None:
                    msg = f"results.json 缺少该视频的识别结果"
                    print(f"[ERROR] {rel_path}: {msg}", file=sys.stderr)
                    errors.append({"batch_id": batch_id, "relative_path": rel_path, "error": msg})
                    counters["errors"] += 1
                    if run_id:
                        store.record_run_error(db, run_id, rel_path, msg)
                    continue

                item_model = str(r_item.get("model") or "").strip() or resolved_model
                try:
                    info, audio_stats, segments = _validate_item_windows(
                        m_item,
                        r_item,
                        rules=rules,
                        menu=menu,
                        actual_model=item_model,
                    )
                except Exception as exc:  # noqa: BLE001
                    msg = str(exc)
                    print(f"[ERROR] {rel_path}: {msg}", file=sys.stderr)
                    errors.append({"batch_id": batch_id, "relative_path": rel_path, "error": msg})
                    counters["errors"] += 1
                    if run_id:
                        store.record_run_error(db, run_id, rel_path, msg)
                    continue

                if dry_run:
                    counters["processed"] += 1
                    processed_shas.add(str(m_item.get("source_sha256") or ""))
                    for seg in segments:
                        counters["clips_created"] += 1
                        if seg.decision == "pass":
                            counters["passed_clips"] += 1
                        elif seg.decision == "fail":
                            counters["failed_clips"] += 1
                        elif seg.decision == "uncertain":
                            counters["uncertain_clips"] += 1
                        dry_run_clips.append(
                            {
                                "relative_path": rel_path,
                                "start_sec": seg.start_sec,
                                "end_sec": seg.end_sec,
                                "category": seg.category,
                                "name_zh": seg.name_zh,
                                "name_en": seg.name_en,
                                "naming_status": seg.naming_status,
                                "decision": seg.decision,
                                "model": item_model,
                            }
                        )
                    imported_files.append(rel_path)
                    continue

                source_path = source_root / rel_path
                local_source_proxy = _resolve_source_proxy_path(m_item, batch_dir)
                entry = SourceEntry(
                    relative_path=rel_path,
                    name=str(m_item.get("original_name") or Path(rel_path).name),
                    size=int(m_item.get("size") or 0),
                    mtime_ns=int(m_item.get("mtime_ns") or 0),
                    absolute_path=str(source_path),
                )
                tech_dict = dict(m_item.get("technical") or asdict(info))
                audio_dict = dict(m_item.get("audio_stats") or asdict(audio_stats))
                fast_hash = str(m_item.get("fast_hash") or "")
                sha256 = str(m_item.get("source_sha256") or "")

                try:
                    prepared_media: list[tuple[str, str, str, str, dict[str, Any], classifier.VideoClipSegment]] = []
                    for seg in segments:
                        clip_id = store.new_id("vclip")
                        short_id = clip_id.split("_")[-1][:8]
                        rep_jpeg = _pick_cached_representative_jpeg(
                            m_item,
                            source_path,
                            info,
                            start_sec=seg.start_sec,
                            end_sec=seg.end_sec,
                            source_proxy_path=local_source_proxy,
                        )
                        thumb_path = video_probe.write_thumbnail_jpeg(directory, clip_id, rep_jpeg)
                        thumb_full = directory / thumb_path
                        try:
                            vis_features = similarity.extract_features(thumb_full.read_bytes())
                        except Exception:  # noqa: BLE001
                            vis_features = {}
                        t_proxy = time.monotonic()
                        proxy_path = video_probe.transcode_proxy_clip(
                            source_path,
                            directory,
                            clip_id,
                            info,
                            start_sec=seg.start_sec,
                            end_sec=seg.end_sec,
                            source_proxy_path=local_source_proxy,
                            hw_encoder=settings.video_proxy_hw_encoder,
                            timeout_seconds=settings.video_filter_ffmpeg_timeout_seconds,
                        )
                        proxy_transcode_sec += time.monotonic() - t_proxy
                        if local_source_proxy is not None:
                            proxy_from_local_cache += 1
                        else:
                            proxy_from_source_fallback += 1
                        prepared_media.append((clip_id, short_id, thumb_path, proxy_path, vis_features, seg))
                except Exception as exc:  # noqa: BLE001
                    msg = f"生成缩略图或代理视频失败：{exc}"
                    print(f"[ERROR] {rel_path}: {msg}", file=sys.stderr)
                    errors.append({"batch_id": batch_id, "relative_path": rel_path, "error": msg})
                    counters["errors"] += 1
                    store.upsert_file(
                        db,
                        scheme,
                        entry,
                        size=entry.size,
                        mtime_ns=entry.mtime_ns,
                        fast_hash=fast_hash,
                        source_sha256=sha256,
                        tech_info=tech_dict,
                        status="error",
                        error=msg,
                        rule_signature=rule_sig,
                    )
                    if run_id:
                        store.record_run_error(db, run_id, rel_path, msg)
                    continue

                file_doc = store.upsert_file(
                    db,
                    scheme,
                    entry,
                    size=entry.size,
                    mtime_ns=entry.mtime_ns,
                    fast_hash=fast_hash,
                    source_sha256=sha256,
                    tech_info=tech_dict,
                    status="running",
                    rule_signature=rule_sig,
                )
                db[store.CLIP_COLLECTION].delete_many({"scheme_id": scheme_id, "file_id": file_doc["_id"]})

                for clip_id, short_id, thumb_path, proxy_path, vis_features, seg in prepared_media:
                    store.save_clip(
                        db,
                        scheme,
                        file_doc,
                        clip_id=clip_id,
                        short_id=short_id,
                        segment=seg,
                        decision=seg.decision,
                        error=None,
                        proxy_path=proxy_path,
                        thumbnail_path=thumb_path,
                        visual_features=vis_features,
                        audio_stats=audio_dict,
                        actual_model=item_model,
                        token_usage={},
                    )
                    counters["clips_created"] += 1
                    if seg.decision == "pass":
                        counters["passed_clips"] += 1
                    elif seg.decision == "fail":
                        counters["failed_clips"] += 1
                    elif seg.decision == "uncertain":
                        counters["uncertain_clips"] += 1

                store.upsert_file(
                    db,
                    scheme,
                    entry,
                    size=entry.size,
                    mtime_ns=entry.mtime_ns,
                    fast_hash=fast_hash,
                    source_sha256=sha256,
                    tech_info=tech_dict,
                    status="processed",
                    rule_signature=rule_sig,
                )
                counters["processed"] += 1
                processed_shas.add(sha256)
                imported_files.append(rel_path)
                if (
                    cleanup_source_proxies
                    and local_source_proxy is not None
                    and files._is_inside(resolved_work, local_source_proxy)
                    and os.path.exists(files.long_path(local_source_proxy))
                ):
                    try:
                        os.unlink(files.long_path(local_source_proxy))
                        cleaned_source_proxies += 1
                    except OSError:
                        pass

            if cleanup_source_proxies:
                p_dir = batch_dir / "p"
                if p_dir.is_dir():
                    try:
                        if not any(p_dir.iterdir()):
                            p_dir.rmdir()
                    except OSError:
                        pass

        # Sync duplicates.json records if primary exists as processed.
        for dup in duplicates_items:
            dup_rel = str(dup.get("relative_path") or "")
            dup_sha = str(dup.get("source_sha256") or "")
            if not dup_rel or not dup_sha:
                continue
            counters["scanned"] += 1
            if dry_run:
                in_db = bool(dup.get("duplicate_of_in_db")) or (
                    db[store.FILE_COLLECTION].find_one(
                        {"scheme_id": scheme_id, "source_sha256": dup_sha, "status": "processed"}
                    )
                    is not None
                )
                if in_db or dup_sha in processed_shas:
                    counters["dedup_skipped"] += 1
                continue

            primary = None
            if dup.get("duplicate_of_file_id"):
                primary = db[store.FILE_COLLECTION].find_one(
                    {"_id": dup["duplicate_of_file_id"], "status": "processed"}
                )
            if primary is None:
                primary = db[store.FILE_COLLECTION].find_one(
                    {"scheme_id": scheme_id, "source_sha256": dup_sha, "status": "processed"}
                )
            if primary is None:
                continue

            dup_entry = SourceEntry(
                relative_path=dup_rel,
                name=str(dup.get("original_name") or Path(dup_rel).name),
                size=int(dup.get("size") or 0),
                mtime_ns=int(dup.get("mtime_ns") or 0),
                absolute_path=str(source_root / dup_rel),
            )
            store.upsert_file(
                db,
                scheme,
                dup_entry,
                size=dup_entry.size,
                mtime_ns=dup_entry.mtime_ns,
                fast_hash=str(dup.get("fast_hash") or ""),
                source_sha256=dup_sha,
                tech_info=dup.get("tech_info") or primary.get("tech_info") or {},
                status="dedup_skipped",
                duplicate_of_file_id=primary["_id"],
                duplicate_of_rel_path=primary["relative_path"],
                rule_signature=rule_sig,
            )
            store.register_duplicate_source_path(db, primary["_id"], dup_entry.relative_path)
            counters["dedup_skipped"] += 1

        groups_assigned = 0
        if not dry_run:
            groups_assigned = store.assign_clip_groups(db, scheme_id)
    finally:
        if run_id:
            db[store.RUN_COLLECTION].update_one(
                {"_id": run_id},
                {
                    "$set": {
                        "status": "succeeded",
                        "error": None,
                        "counters": counters,
                        "current_file": "",
                        "finished_at": store.now(),
                    }
                },
            )
            store.release_scheme_run(db, scheme_id, run_id)

    elapsed_sec = round(time.monotonic() - started_at, 3)
    summary: dict[str, Any] = {
        "dry_run": dry_run,
        "merchant_id": merchant_id,
        "scheme_id": scheme_id,
        "work_dir": str(resolved_work),
        "batches_checked": [b.name for b in batch_dirs],
        "run_id": run_id,
        "counters": counters,
        "groups_assigned": groups_assigned,
        "imported_files": imported_files,
        "proxy_from_local_cache": proxy_from_local_cache,
        "proxy_from_source_fallback": proxy_from_source_fallback,
        "cleaned_source_proxies": cleaned_source_proxies,
        "proxy_transcode_sec": round(proxy_transcode_sec, 3),
        "elapsed_sec": elapsed_sec,
        "errors": errors,
    }
    if dry_run:
        summary["dry_run_clips"] = dry_run_clips
    return summary


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Validate and import Orca worker video results into local MongoDB."
    )
    parser.add_argument(
        "--env-file",
        default=str(BACKEND_DIR / ".env.local"),
        help="环境配置文件路径，默认 backend/.env.local",
    )
    parser.add_argument("--merchant-id", required=True, help="商户 ID")
    parser.add_argument("--scheme-id", required=True, help="视频筛选方案 ID")
    parser.add_argument("--work-dir", default=None, help="备料工作目录（含 batch_*/manifest.json）")
    parser.add_argument("--batch", default=None, help="可选：仅导入指定批次（如 batch_001 或批次目录路径）")
    parser.add_argument("--dry-run", action="store_true", help="仅执行校验并输出摘要，不写库不转码")
    parser.add_argument(
        "--cleanup-source-proxies",
        action="store_true",
        default=False,
        help="导入成功后删除备料目录中的整片代理缓存（batch_*/p/*.mp4），默认保留",
    )
    parser.add_argument(
        "--model-label",
        default="orca-antigravity-local",
        help="results.json 未指定 model 时的兜底模型标签（默认 orca-antigravity-local）",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    configure_env_file(args.env_file)
    settings = get_settings()
    client = create_client(settings.mongodb_uri)
    try:
        db = ScopedDatabase(get_database(client, settings.mongodb_database), args.merchant_id)
        summary = import_batches(
            db,
            settings,
            merchant_id=args.merchant_id,
            scheme_id=args.scheme_id,
            work_dir=args.work_dir,
            batch=args.batch,
            dry_run=bool(args.dry_run),
            model_label=args.model_label,
            cleanup_source_proxies=bool(args.cleanup_source_proxies),
        )
    finally:
        client.close()
    print(json.dumps(summary, ensure_ascii=False, indent=2))
    return 1 if summary["errors"] and summary["counters"]["processed"] == 0 else 0


if __name__ == "__main__":
    raise SystemExit(main())
