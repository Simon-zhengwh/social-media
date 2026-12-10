"""Background incremental scan, deduplication, prefiltering, AI slicing, and proxy runner."""

from __future__ import annotations

import hashlib
import json
import logging
import threading
from dataclasses import asdict
from pathlib import Path
from typing import Any

from app.config import Settings
from app.services import material_filter_files as files
from app.services import material_similarity as similarity
from app.services import video_classifier as classifier
from app.services import video_filters as store
from app.services import video_probe
from app.services.material_filter_files import MaterialFilterFileError

logger = logging.getLogger(__name__)

_gate_lock = threading.Lock()
_gate: tuple[int, threading.BoundedSemaphore] | None = None
_active_runs: dict[str, threading.Event] = {}
_active_lock = threading.Lock()


def _model_semaphore(limit: int) -> threading.BoundedSemaphore:
    global _gate
    size = max(1, int(limit or 1))
    with _gate_lock:
        if _gate is None or _gate[0] != size:
            _gate = (size, threading.BoundedSemaphore(size))
        return _gate[1]


def _scheme_rule_signature(scheme: dict[str, Any]) -> str:
    return store.scheme_rule_signature(scheme)


def start_run(
    db,
    settings: Settings,
    client,
    scheme: dict[str, Any],
    *,
    request_id: str = "",
    limit: int | None = None,
    subpath_filter: str = "",
) -> dict[str, Any]:
    run, created = store.create_run(
        db,
        scheme,
        request_id=request_id,
        limit=limit,
        subpath_filter=subpath_filter,
    )
    if created:
        _spawn(db, settings, client, str(run["_id"]))
    return store.get_run(db, str(run["_id"]))


def resume_run(db, settings: Settings, client, run_id: str) -> dict[str, Any]:
    run = store.get_run(db, run_id)
    if run["status"] not in {"interrupted", "queued"}:
        raise store.VideoFilterError("run_not_resumable", "只有中断或排队的视频任务可以继续", 409)
    scheme = store.get_scheme(db, run["scheme_id"])
    claimed = db[store.SCHEME_COLLECTION].find_one_and_update(
        {"_id": scheme["_id"], "active_run_id": None},
        {"$set": {"active_run_id": run_id}},
    )
    if not claimed:
        raise store.VideoFilterError("scheme_busy", "该方案已有视频任务在运行", 409)
    db[store.RUN_COLLECTION].update_one(
        {"_id": run_id}, {"$set": {"status": "queued", "error": None}}
    )
    _spawn(db, settings, client, run_id, resume=True)
    return store.get_run(db, run_id)


def retry_failed(db, settings: Settings, client, scheme: dict[str, Any]) -> dict[str, Any]:
    return start_run(db, settings, client, scheme, request_id=store.new_id("vretry"))


def stop_run(run_id: str) -> None:
    with _active_lock:
        event = _active_runs.get(run_id)
    if event:
        event.set()


def _spawn(db, settings: Settings, client, run_id: str, *, resume: bool = False) -> None:
    event = threading.Event()
    with _active_lock:
        _active_runs[run_id] = event
    thread = threading.Thread(
        target=_guarded_run,
        args=(db, settings, client, run_id, event, resume),
        name=f"video-filter-{run_id}",
        daemon=True,
    )
    thread.start()


def _guarded_run(db, settings, client, run_id: str, event: threading.Event, resume: bool) -> None:
    try:
        run_scan(db, settings, client, run_id, resume=resume, stop_event=event)
    except Exception:  # noqa: BLE001
        logger.exception("video filter run %s crashed", run_id)
        try:
            run = db[store.RUN_COLLECTION].find_one({"_id": run_id}) or {}
            db[store.RUN_COLLECTION].update_one(
                {"_id": run_id},
                {"$set": {"status": "failed", "error": "视频扫描任务异常结束", "finished_at": store.now()}},
            )
            if run.get("scheme_id"):
                store.release_scheme_run(db, run["scheme_id"], run_id)
        except Exception:  # noqa: BLE001
            logger.exception("could not finalize crashed video filter run %s", run_id)
    finally:
        with _active_lock:
            _active_runs.pop(run_id, None)


def _pick_representative_jpeg(
    source_path: str,
    info: video_probe.VideoTechnicalInfo,
    frames: list[video_probe.SampledFrame],
    *,
    start_sec: float,
    end_sec: float,
) -> bytes:
    mid = (start_sec + end_sec) / 2.0
    in_range = [f for f in frames if start_sec - 0.5 <= f.timestamp_sec <= end_sec + 0.5]
    candidates = in_range or frames
    if candidates:
        best = min(
            candidates,
            key=lambda f: (
                1 if f.bad_reasons else 0,
                abs(f.timestamp_sec - mid),
                -f.laplacian_var,
            ),
        )
        return best.jpeg_bytes
    return video_probe.extract_single_frame_jpeg(source_path, info, timestamp_sec=mid, max_side=768)


def run_scan(
    db,
    settings: Settings,
    client,
    run_id: str,
    *,
    resume: bool = False,
    stop_event: threading.Event | None = None,
) -> dict[str, Any]:
    run = store.get_run(db, run_id)
    if run["status"] == "interrupted" and not resume:
        return run
    if run["status"] not in {"queued", "running", "interrupted"}:
        return run

    scheme = store.get_scheme(db, run["scheme_id"])
    folder = store.get_folder(db, scheme["folder_id"])
    source_root = folder["source_root"]
    directory = store.scheme_directory(settings, scheme)
    counters = dict(run.get("counters") or {})
    for key, val in store.empty_counters().items():
        counters.setdefault(key, val)

    db[store.RUN_COLLECTION].update_one(
        {"_id": run_id},
        {"$set": {"status": "running", "started_at": run.get("started_at") or store.now()}},
    )

    try:
        entries = video_probe.scan_video_source(
            source_root,
            recursive=bool(scheme.get("recursive", True)),
            subpath_filter=run.get("subpath_filter") or scheme.get("subpath_filter") or "",
            max_files=settings.video_filter_max_files_per_run,
        )
    except MaterialFilterFileError as exc:
        db[store.RUN_COLLECTION].update_one(
            {"_id": run_id},
            {"$set": {"status": "failed", "error": exc.message, "finished_at": store.now()}},
        )
        store.release_scheme_run(db, scheme["_id"], run_id)
        return store.get_run(db, run_id)

    counters["scanned"] = len(entries)
    store.set_run_progress(db, run_id, counters)

    processor = _VideoProcessor(db, settings, client, scheme, counters, run_id)
    finished_status = "succeeded"
    error: str | None = None

    try:
        for entry in entries:
            if stop_event is not None and stop_event.is_set():
                finished_status = "interrupted"
                error = "任务被中断，可稍后继续"
                break
            if run.get("limit") and processor.evaluated >= int(run["limit"]):
                break
            store.set_run_progress(db, run_id, counters, current_file=entry.relative_path)
            try:
                processor.process(entry, directory)
            except Exception as exc:  # noqa: BLE001
                logger.exception("video filter item failed: %s", entry.relative_path)
                store.record_run_error(db, run_id, entry.relative_path, str(exc))
                counters["errors"] += 1
            finally:
                store.set_run_progress(db, run_id, counters, current_file=entry.relative_path)

        store.assign_clip_groups(db, scheme["_id"])
    finally:
        db[store.RUN_COLLECTION].update_one(
            {"_id": run_id},
            {
                "$set": {
                    "status": finished_status,
                    "error": error,
                    "counters": counters,
                    "current_file": "",
                    "finished_at": store.now(),
                }
            },
        )
        store.release_scheme_run(db, scheme["_id"], run_id)
    return store.get_run(db, run_id)


def recheck_file_for_clip(db, settings: Settings, client, scheme: dict[str, Any], clip: dict[str, Any]) -> list[dict[str, Any]]:
    """Re-run analysis for one clip's source video file."""
    file_doc = db[store.FILE_COLLECTION].find_one({"_id": clip["file_id"]})
    if not file_doc:
        raise store.VideoFilterError("file_not_found", "找不到对应的原视频记录", 404)
    folder = store.get_folder(db, scheme["folder_id"])
    source_path = Path(folder["source_root"]) / file_doc["relative_path"]
    if not source_path.is_file():
        raise store.VideoFilterError("source_missing", f"原视频不存在或不可读：{file_doc['relative_path']}", 404)
    stat = source_path.stat()
    entry = files.SourceEntry(
        relative_path=file_doc["relative_path"],
        name=file_doc["original_name"],
        size=int(stat.st_size),
        mtime_ns=int(stat.st_mtime_ns),
        absolute_path=str(source_path),
    )
    counters = store.empty_counters()
    processor = _VideoProcessor(db, settings, client, scheme, counters, run_id="")
    created = processor.process(entry, store.scheme_directory(settings, scheme), force=True)
    store.assign_clip_groups(db, scheme["_id"])
    return created


class _VideoProcessor:
    def __init__(
        self,
        db,
        settings: Settings,
        client,
        scheme: dict[str, Any],
        counters: dict[str, int],
        run_id: str,
    ) -> None:
        self.db = db
        self.settings = settings
        self.client = client
        self.scheme = scheme
        self.counters = counters
        self.run_id = run_id
        self.evaluated = 0
        self.semaphore = _model_semaphore(settings.video_filter_concurrency)
        self.rules = classifier.active_rules_for_scheme(scheme)
        self.signature = _scheme_rule_signature(scheme)

    @property
    def scheme_id(self) -> str:
        return str(self.scheme["_id"])

    def _bump(self, **updates: int) -> None:
        for k, v in updates.items():
            self.counters[k] = self.counters.get(k, 0) + v

    def _find_duplicate(self, entry: files.SourceEntry, fast_hash: str, sha256: str, current_key: str) -> dict[str, Any] | None:
        # 1. Cross-subdirectory dedup inside the current scheme.
        same_scheme = self.db[store.FILE_COLLECTION].find_one(
            {
                "scheme_id": self.scheme_id,
                "source_sha256": sha256,
                "status": "processed",
                "path_key": {"$ne": current_key},
            }
        )
        if same_scheme:
            return same_scheme
        # 2. Cross-folder dedup across same-merchant schemes sharing identical rules/menu signature.
        candidates = self.db[store.FILE_COLLECTION].find(
            {
                "source_sha256": sha256,
                "status": "processed",
                "scheme_id": {"$ne": self.scheme_id},
            }
        )
        for cand in candidates:
            other_scheme = self.db[store.SCHEME_COLLECTION].find_one({"_id": cand.get("scheme_id")})
            if other_scheme and _scheme_rule_signature(other_scheme) == self.signature:
                return cand
        return None

    def process(self, entry: files.SourceEntry, directory: Path, *, force: bool = False) -> list[dict[str, Any]]:
        key = store.path_key(entry.relative_path)
        file_doc = store.get_file(self.db, self.scheme_id, key)
        if (
            not force
            and file_doc
            and file_doc.get("status") in {"processed", "dedup_skipped"}
            and file_doc.get("size") == entry.size
            and file_doc.get("mtime_ns") == entry.mtime_ns
        ):
            self._bump(skipped=1)
            return []

        fast_hash = video_probe.compute_fast_hash(entry.absolute_path, size=entry.size)
        # Check fast-hash prefilter before streaming full SHA-256 unless needed.
        sha256, size, mtime_ns = video_probe.compute_sha256_streaming(
            entry.absolute_path, max_bytes=self.settings.video_filter_max_source_bytes
        )

        if (
            not force
            and file_doc
            and file_doc.get("status") in {"processed", "dedup_skipped"}
            and file_doc.get("source_sha256") == sha256
        ):
            store.upsert_file(
                self.db,
                self.scheme,
                entry,
                size=size,
                mtime_ns=mtime_ns,
                fast_hash=fast_hash,
                source_sha256=sha256,
                tech_info=file_doc.get("tech_info") or {},
                status=file_doc["status"],
                duplicate_of_file_id=file_doc.get("duplicate_of_file_id"),
                duplicate_of_rel_path=file_doc.get("duplicate_of_rel_path"),
                rule_signature=self.signature,
            )
            self._bump(skipped=1)
            return []

        if not force:
            dup = self._find_duplicate(entry, fast_hash, sha256, key)
            if dup:
                store.upsert_file(
                    self.db,
                    self.scheme,
                    entry,
                    size=size,
                    mtime_ns=mtime_ns,
                    fast_hash=fast_hash,
                    source_sha256=sha256,
                    tech_info=dup.get("tech_info") or {},
                    status="dedup_skipped",
                    duplicate_of_file_id=dup["_id"],
                    duplicate_of_rel_path=dup["relative_path"],
                    rule_signature=self.signature,
                )
                store.register_duplicate_source_path(self.db, dup["_id"], entry.relative_path)
                self._bump(dedup_skipped=1)
                return []

        info = video_probe.probe_video(entry.absolute_path)
        tech_dict = asdict(info)
        file_doc = store.upsert_file(
            self.db,
            self.scheme,
            entry,
            size=size,
            mtime_ns=mtime_ns,
            fast_hash=fast_hash,
            source_sha256=sha256,
            tech_info=tech_dict,
            status="running",
            rule_signature=self.signature,
        )

        # Remove old clips for this file before re-evaluating (e.g. error retry or recheck).
        self.db[store.CLIP_COLLECTION].delete_many({"scheme_id": self.scheme_id, "file_id": file_doc["_id"]})

        self.evaluated += 1
        prefilter = video_probe.run_local_prefilter(
            entry.absolute_path,
            info,
            max_side=self.settings.video_filter_model_image_max_side,
            timeout_seconds=self.settings.video_filter_ffmpeg_timeout_seconds,
        )

        try:
            with self.semaphore:
                analysis = classifier.analyze_video(
                    self.client,
                    source_path=entry.absolute_path,
                    original_name=entry.name,
                    info=info,
                    prefilter=prefilter,
                    rules=self.rules,
                    menu=self.scheme.get("menu"),
                    model=str(self.scheme.get("model") or self.settings.video_filter_model),
                    fallback_model=self.settings.video_filter_fallback_model,
                    timeout_seconds=self.settings.video_filter_timeout_seconds,
                    max_side=self.settings.video_filter_model_image_max_side,
                )
        except classifier.VideoClassificationError as exc:
            clip_id = store.new_id("vclip")
            thumb_path = None
            if prefilter.frames:
                try:
                    thumb_path = video_probe.write_thumbnail_jpeg(directory, clip_id, prefilter.frames[0].jpeg_bytes)
                except Exception:  # noqa: BLE001
                    thumb_path = None
            err_doc = store.save_clip(
                self.db,
                self.scheme,
                file_doc,
                clip_id=clip_id,
                short_id=clip_id.split("_")[-1][:8],
                segment=None,
                decision="error",
                error=exc.message,
                proxy_path=None,
                thumbnail_path=thumb_path,
                visual_features={},
                audio_stats=asdict(prefilter.audio_stats),
                actual_model=self.scheme.get("model"),
            )
            store.upsert_file(
                self.db,
                self.scheme,
                entry,
                size=size,
                mtime_ns=mtime_ns,
                fast_hash=fast_hash,
                source_sha256=sha256,
                tech_info=tech_dict,
                status="error",
                error=exc.message,
                rule_signature=self.signature,
            )
            if self.run_id:
                store.record_run_error(self.db, self.run_id, entry.relative_path, exc.message)
            self._bump(errors=1)
            return [err_doc]

        saved_clips: list[dict[str, Any]] = []
        usage = analysis.token_usage or {}
        self._bump(
            processed=1,
            prompt_tokens=int(usage.get("prompt_tokens") or 0),
            completion_tokens=int(usage.get("completion_tokens") or 0),
            total_tokens=int(usage.get("total_tokens") or 0),
        )

        for index, seg in enumerate(analysis.segments):
            clip_id = store.new_id("vclip")
            short_id = clip_id.split("_")[-1][:8]
            rep_jpeg = _pick_representative_jpeg(
                entry.absolute_path,
                info,
                prefilter.frames,
                start_sec=seg.start_sec,
                end_sec=seg.end_sec,
            )
            thumb_path = video_probe.write_thumbnail_jpeg(directory, clip_id, rep_jpeg)
            thumb_full = directory / thumb_path
            try:
                vis_features = similarity.extract_features(thumb_full.read_bytes())
            except Exception:  # noqa: BLE001
                vis_features = {}

            proxy_path = video_probe.transcode_proxy_clip(
                entry.absolute_path,
                directory,
                clip_id,
                info,
                start_sec=seg.start_sec,
                end_sec=seg.end_sec,
                hw_encoder=self.settings.video_proxy_hw_encoder,
                timeout_seconds=self.settings.video_filter_ffmpeg_timeout_seconds,
            )

            clip_usage = usage if index == 0 else {}
            doc = store.save_clip(
                self.db,
                self.scheme,
                file_doc,
                clip_id=clip_id,
                short_id=short_id,
                segment=seg,
                decision=seg.decision,
                error=None,
                proxy_path=proxy_path,
                thumbnail_path=thumb_path,
                visual_features=vis_features,
                audio_stats=asdict(prefilter.audio_stats),
                actual_model=analysis.actual_model,
                token_usage=clip_usage,
            )
            saved_clips.append(doc)
            self._bump(clips_created=1)
            if seg.decision == "pass":
                self._bump(passed_clips=1)
            elif seg.decision == "fail":
                self._bump(failed_clips=1)
            elif seg.decision == "uncertain":
                self._bump(uncertain_clips=1)

        store.upsert_file(
            self.db,
            self.scheme,
            entry,
            size=size,
            mtime_ns=mtime_ns,
            fast_hash=fast_hash,
            source_sha256=sha256,
            tech_info=tech_dict,
            status="processed",
            rule_signature=self.signature,
        )
        return saved_clips
