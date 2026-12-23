"""4-module UAT -> Prod synchronization orchestration engine, SSE event bus, and reports."""

from __future__ import annotations

import json
import logging
import threading
import time
from typing import Any, Iterator
from urllib.parse import quote
import uuid

import httpx
from pymongo.errors import PyMongoError

from app.config import Settings
from app.services.asset_sync import am_gateway as gw
from app.services.asset_sync import file_logger
from app.services.asset_sync import ledger
from app.services.asset_sync import sync_brand, sync_images, sync_templates, sync_videos
from app.services.asset_sync.errors import (
    ACTIVE_STATUSES,
    DEFAULT_PROD_BASE_URL,
    DEFAULT_UAT_BASE_URL,
    JOB_COLLECTION,
    MODULE_ORDER,
    MONGO_UNAVAILABLE_MESSAGE,
    MediaMigrationError,
    MigrationSpec,
    now,
    sanitize_text,
)
from app.time_utils import utc_iso

logger = logging.getLogger(__name__)

SSE_HEARTBEAT_SECONDS = 15.0

# In-memory coordination for live jobs only (cookies & cancel signals never touch MongoDB).
_jobs: dict[str, dict[str, Any]] = {}
_jobs_lock = threading.Lock()


class _JobEventBus:
    """Thread-safe condition variable broadcasting live SSE events for one running job."""

    def __init__(self) -> None:
        self._cond = threading.Condition()
        self._events: list[tuple[int, str, dict[str, Any]]] = []
        self._latest_progress: dict[str, Any] | None = None
        self._seq = 0
        self._closed = False

    def publish(self, event_name: str, payload: dict[str, Any]) -> None:
        with self._cond:
            self._seq += 1
            if event_name == "progress":
                self._latest_progress = payload
            self._events.append((self._seq, event_name, payload))
            # Cap in-memory event history to keep RAM bounded on 1,000+ video runs;
            # full logs remain queryable in MongoDB.
            if len(self._events) > 2500:
                self._events = self._events[-2000:]
            self._cond.notify_all()

    def snapshot_cursor(self) -> tuple[int, dict[str, Any] | None, bool]:
        """Return current bus cursor, latest progress payload (if any), and closed flag."""
        with self._cond:
            return self._seq, self._latest_progress, self._closed

    def close(self) -> None:
        with self._cond:
            self._closed = True
            self._cond.notify_all()

    def wait_next(self, cursor: int, timeout: float) -> tuple[list[tuple[int, str, dict[str, Any]]], bool]:
        with self._cond:
            pending = [ev for ev in self._events if ev[0] > cursor]
            if pending or self._closed:
                return pending, self._closed
            self._cond.wait(timeout=timeout)
            pending = [ev for ev in self._events if ev[0] > cursor]
            return pending, self._closed


def _mongo_error(exc: PyMongoError) -> MediaMigrationError:
    return MediaMigrationError("mongo_unavailable", MONGO_UNAVAILABLE_MESSAGE, 503)


def defaults(settings: Settings) -> dict[str, Any]:
    return {
        "uat_base_url": (settings.am_base_url or "").strip().rstrip("/") or DEFAULT_UAT_BASE_URL,
        "prod_base_url": DEFAULT_PROD_BASE_URL,
        "am_upload_max_body_bytes": int(settings.am_upload_max_body_bytes),
        "asset_sync_min_free_gb": float(getattr(settings, "asset_sync_min_free_gb", 5.0) or 5.0),
        "asset_sync_video_block_mb": int(getattr(settings, "asset_sync_video_block_mb", 8) or 8),
        "asset_sync_log_dir": str(settings.asset_sync_log_path),
        "default_allow_transcode_unsupported": True,
    }


def verify_auth(
    payload: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Verify UAT and/or Prod session cookies and fetch selectable merchant lists."""
    side = str(payload.get("side") or "both").strip().lower()
    keyword = str(payload.get("keyword") or "").strip()
    result: dict[str, Any] = {}

    if side in {"both", "uat"} and (payload.get("uat_cookie") or side == "uat"):
        result["uat"] = gw.verify_side_auth(
            base_url=str(payload.get("uat_base_url") or ""),
            cookie=str(payload.get("uat_cookie") or ""),
            label="UAT",
            prefix="uat",
            keyword=keyword,
            transport=transport,
        )
    if side in {"both", "prod"} and (payload.get("prod_cookie") or side == "prod"):
        result["prod"] = gw.verify_side_auth(
            base_url=str(payload.get("prod_base_url") or ""),
            cookie=str(payload.get("prod_cookie") or ""),
            label="Prod",
            prefix="prod",
            keyword=keyword,
            transport=transport,
        )
    if not result:
        raise MediaMigrationError("cookie_required", "请至少提供一侧的 AM Console Cookie 进行校验")
    return result


def read_orca_cookie(base_url: str) -> dict[str, Any]:
    return gw.read_orca_cookie(base_url)


def template_tagging_status(
    payload: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    return sync_templates.get_template_tagging_status(
        prod_base_url=str(payload.get("prod_base_url") or ""),
        prod_merchant_id=str(payload.get("prod_merchant_id") or ""),
        prod_cookie=str(payload.get("prod_cookie") or ""),
        transport=transport,
    )


def _check_merchant_access_pair(
    uat_client: httpx.Client,
    prod_client: httpx.Client,
    spec: MigrationSpec,
) -> dict[str, Any]:
    """Validate write access on both sides via /ajax/merchant/:id/access and compare names.

    If a synthetic test transport returns 404 for the access endpoint, fall back to the
    operator-provided merchant names while still strictly enforcing 401/403 rejections.
    """
    uat_name = spec.uat_merchant_name
    prod_name = spec.prod_merchant_name
    uat_verified = False
    prod_verified = False

    for client, merchant_id, label, prefix in (
        (uat_client, spec.uat_merchant_id, "UAT", "uat"),
        (prod_client, spec.prod_merchant_id, "Prod", "prod"),
    ):
        try:
            res = client.get(f"/ajax/merchant/{quote(merchant_id.strip(), safe='')}/access")
        except gw.CONNECTION_ERRORS as exc:
            raise MediaMigrationError(
                f"{prefix}_unavailable",
                f"无法连接 {label}（校验商户权限：{exc.__class__.__name__}）",
                502,
            ) from exc
        if res.status_code == 404:
            continue
        gw.reject_auth(res, label=label, prefix=prefix)
        if res.status_code == 200:
            try:
                body = res.json()
            except ValueError:
                body = {}
            resolved_name = str((body or {}).get("merchant_name") or "").strip()
            if prefix == "uat":
                uat_verified = True
                if resolved_name:
                    uat_name = resolved_name
                    spec.uat_merchant_name = resolved_name
            else:
                prod_verified = True
                if resolved_name:
                    prod_name = resolved_name
                    spec.prod_merchant_name = resolved_name

    name_mismatch = False
    if uat_name and prod_name and uat_name.strip().casefold() != prod_name.strip().casefold():
        name_mismatch = True

    return {
        "uat_merchant_id": spec.uat_merchant_id,
        "uat_merchant_name": uat_name,
        "uat_access_verified": uat_verified,
        "prod_merchant_id": spec.prod_merchant_id,
        "prod_merchant_name": prod_name,
        "prod_access_verified": prod_verified,
        "name_mismatch": name_mismatch,
    }


def _aggregate_counters(module_plans: dict[str, dict[str, Any]]) -> dict[str, int]:
    totals = {
        "uat_total": 0,
        "prod_total": 0,
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "skipped_same_name": 0,
        "skipped_duplicate_hash": 0,
        "skipped_overwrite_guard": 0,
        "uploaded": 0,
        "updated": 0,
        "metadata_updated": 0,
        "clips_refreshed": 0,
        "compressed": 0,
        "failed": 0,
        "done": 0,
    }
    for plan_data in module_plans.values():
        c = plan_data.get("counters") or {}
        for key in totals:
            totals[key] += int(c.get(key) or 0)
    return totals


def plan_all(
    settings: Settings,
    db,
    spec: MigrationSpec,
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    module_plans: dict[str, dict[str, Any]] = {}
    with gw.create_am_client(spec.uat_base_url, spec.uat_cookie, transport) as uat_client, (
        gw.create_am_client(spec.prod_base_url, spec.prod_cookie, transport)
    ) as prod_client:
        merchant_check = _check_merchant_access_pair(uat_client, prod_client, spec)
        for mod in MODULE_ORDER:
            if not spec.modules[mod]["enabled"]:
                continue
            if mod == "images":
                module_plans[mod] = sync_images.plan_images(
                    settings, db, spec, uat_client=uat_client, prod_client=prod_client
                )
            elif mod == "videos":
                module_plans[mod] = sync_videos.plan_videos(
                    settings, db, spec, uat_client=uat_client, prod_client=prod_client
                )
            elif mod == "templates":
                module_plans[mod] = sync_templates.plan_templates(
                    settings, db, spec, uat_client=uat_client, prod_client=prod_client
                )
            elif mod == "brand_style":
                module_plans[mod] = sync_brand.plan_brand_style(
                    settings, db, spec, uat_client=uat_client, prod_client=prod_client
                )

    totals = _aggregate_counters(module_plans)
    public_modules: dict[str, Any] = {}
    flat_items: list[dict[str, Any]] = []
    for mod, pdata in module_plans.items():
        mod_public = {
            "module": mod,
            "counters": dict(pdata.get("counters") or {}),
            "warnings": list(pdata.get("warnings") or []),
            "items": list(pdata.get("items") or []),
        }
        if "settings_diff" in pdata:
            mod_public["settings_diff"] = pdata["settings_diff"]
        if "clip_status_counts" in pdata:
            mod_public["clip_status_counts"] = pdata["clip_status_counts"]
        public_modules[mod] = mod_public
        flat_items.extend(mod_public["items"])

    # Maintain top-level V1 fields while adding full V2 multi-module preview data.
    return {
        "schema_version": 2,
        "merchant_check": merchant_check,
        "uat_total": totals["uat_total"],
        "prod_total": totals["prod_total"],
        "planned": totals["planned"],
        "pending_refresh": totals["pending_refresh"],
        "skipped_ledger": totals["skipped_ledger"],
        "skipped_target_deleted": totals["skipped_target_deleted"],
        "skipped_same_name": totals["skipped_same_name"],
        "summary": totals,
        "modules": public_modules,
        "brand_settings_diff": (module_plans.get("brand_style") or {}).get("settings_diff"),
        "items": flat_items,
        "_module_plans": module_plans,
    }


def public_preview(result: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in result.items() if not str(k).startswith("_")}


def preview(
    settings: Settings,
    db,
    payload: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    spec = MigrationSpec(payload)
    return public_preview(plan_all(settings, db, spec, transport=transport))


# --- Job lifecycle --------------------------------------------------------


def _initial_module_states(spec: MigrationSpec) -> dict[str, dict[str, Any]]:
    states: dict[str, dict[str, Any]] = {}
    for mod in MODULE_ORDER:
        if spec.modules[mod]["enabled"]:
            states[mod] = {
                "status": "queued",
                "counters": {},
                "started_at": None,
                "finished_at": None,
                "error": None,
            }
    return states


def start_job(
    settings: Settings,
    db,
    payload: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    spec = MigrationSpec(payload)
    with _jobs_lock:
        try:
            active = db[JOB_COLLECTION].find_one(
                {"status": {"$in": list(ACTIVE_STATUSES)}, **spec.scope}
            )
        except PyMongoError as exc:
            raise _mongo_error(exc) from exc
        if active is not None:
            return ledger.serialize_job(active)

        job_id = f"mmig_{uuid.uuid4().hex[:12]}"
        bus = _JobEventBus()
        job_log = file_logger.JobFileLogger(settings, job_id)
        job: dict[str, Any] = {
            "job_id": job_id,
            "status": "queued",
            "log_file": job_log.log_file_path,
            "module_states": _initial_module_states(spec),
            "counters": {
                "uat_total": 0,
                "prod_total": 0,
                "planned": 0,
                "pending_refresh": 0,
                "skipped_ledger": 0,
                "skipped_target_deleted": 0,
                "skipped_same_name": 0,
                "skipped_duplicate_hash": 0,
                "skipped_overwrite_guard": 0,
                "uploaded": 0,
                "updated": 0,
                "metadata_updated": 0,
                "clips_refreshed": 0,
                "compressed": 0,
                "failed": 0,
                "done": 0,
            },
            "summary_stats": {},
            "current": "",
            "current_module": "",
            "current_step": "",
            "current_progress_pct": 0,
            "last_log_seq": 0,
            "error": None,
            "items": [],
            "created_at": now(),
            "started_at": None,
            "finished_at": None,
            "cancel_requested": False,
            "_spec": spec,
            "_bus": bus,
            "_file_logger": job_log,
            "_log_lock": threading.Lock(),
        }
        _jobs[job_id] = job
        ledger.save_job_doc(db, job_id, ledger.build_job_persist_doc(job))

    threading.Thread(
        target=_guarded_run,
        args=(settings, db, job, transport),
        name=f"asset-sync-{job_id}",
        daemon=True,
    ).start()
    return get_job(db, job_id)


def retry_failed_job(
    settings: Settings,
    db,
    job_id: str,
    payload: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    """Start a targeted retry job containing only the failed (module, source_id) items."""
    try:
        orig = db[JOB_COLLECTION].find_one({"_id": str(job_id or "").strip()})
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    if orig is None:
        raise MediaMigrationError("job_not_found", "原同步任务不存在", 404)

    failed_map = ledger.load_failed_job_items(db, str(orig["_id"]))
    if not failed_map:
        raise MediaMigrationError("no_failed_items", "该任务没有需要重试的失败项", 422)

    orig_modules = dict(orig.get("modules") or {})
    retry_modules: dict[str, dict[str, Any]] = {}
    for mod in MODULE_ORDER:
        base_cfg = dict(orig_modules.get(mod) or {})
        base_cfg["enabled"] = mod in failed_map
        if "limit" in base_cfg:
            base_cfg["limit"] = 0
        retry_modules[mod] = base_cfg

    # Always lock scope (URLs & merchant IDs) to the original job so retrying a
    # historical job can never accidentally cross-write into another merchant.
    retry_payload: dict[str, Any] = {
        "uat_base_url": str(orig.get("uat_base_url") or ""),
        "uat_merchant_id": str(orig.get("uat_merchant_id") or ""),
        "uat_merchant_name": str(orig.get("uat_merchant_name") or ""),
        "uat_cookie": payload.get("uat_cookie") or "",
        "prod_base_url": str(orig.get("prod_base_url") or ""),
        "prod_merchant_id": str(orig.get("prod_merchant_id") or ""),
        "prod_merchant_name": str(orig.get("prod_merchant_name") or ""),
        "prod_cookie": payload.get("prod_cookie") or "",
        "force": bool(payload.get("force", orig.get("force", False))),
        "reupload_deleted": bool(payload.get("reupload_deleted", orig.get("reupload_deleted", False))),
        "prefer_cloud_copy": bool(payload.get("prefer_cloud_copy", orig.get("prefer_cloud_copy", True))),
        "skip_same_name": bool(payload.get("skip_same_name", orig.get("skip_same_name", False))),
        "trigger_mode": "retry_failed",
        "modules": retry_modules,
        "selected_items": failed_map,
    }
    return start_job(settings, db, retry_payload, transport=transport)


def get_job(
    db,
    job_id: str,
    *,
    after_seq: int | None = None,
    include_items: bool = True,
) -> dict[str, Any]:
    clean_id = str(job_id or "").strip()
    try:
        document = db[JOB_COLLECTION].find_one({"_id": clean_id})
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    if document is None:
        raise MediaMigrationError("job_not_found", "同步任务不存在", 404)

    items_override: list[dict[str, Any]] | None = None
    if include_items:
        v2_items, total_v2 = ledger.list_job_items(db, clean_id, skip=0, limit=500)
        if total_v2 > 0 or int(document.get("schema_version") or 1) >= 2:
            items_override = v2_items

    logs: list[dict[str, Any]] | None = None
    if after_seq is not None:
        logs = ledger.list_logs(db, clean_id, after_seq=after_seq, limit=500)

    return ledger.serialize_job(document, items_override=items_override, logs=logs)


def get_job_items(
    db,
    job_id: str,
    *,
    module: str = "",
    status: str = "",
    skip: int = 0,
    limit: int = 200,
) -> dict[str, Any]:
    clean_id = str(job_id or "").strip()
    try:
        exists = db[JOB_COLLECTION].find_one({"_id": clean_id}, {"_id": 1, "items": 1, "schema_version": 1})
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    if exists is None:
        raise MediaMigrationError("job_not_found", "同步任务不存在", 404)

    items, total = ledger.list_job_items(
        db, clean_id, module=module, status=status, skip=skip, limit=limit
    )
    if total == 0 and int(exists.get("schema_version") or 1) == 1 and exists.get("items"):
        raw = [ledger.strip_internal(i) for i in exists.get("items") or [] if isinstance(i, dict)]
        total = len(raw)
        items = raw[skip : skip + limit]
    return {"job_id": clean_id, "total": total, "skip": skip, "limit": limit, "items": items}


def get_job_logs(
    db,
    job_id: str,
    *,
    after_seq: int = 0,
    module: str = "",
    level: str = "",
    status: str = "",
    limit: int = 500,
) -> dict[str, Any]:
    clean_id = str(job_id or "").strip()
    try:
        exists = db[JOB_COLLECTION].find_one({"_id": clean_id}, {"_id": 1})
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    if exists is None:
        raise MediaMigrationError("job_not_found", "同步任务不存在", 404)
    logs = ledger.list_logs(
        db,
        clean_id,
        after_seq=after_seq,
        module=module,
        level=level,
        status=status,
        limit=limit,
    )
    last_seq = logs[-1]["seq"] if logs else after_seq
    return {"job_id": clean_id, "after_seq": after_seq, "last_seq": last_seq, "logs": logs}


def list_jobs(
    db,
    *,
    uat_merchant_id: str = "",
    prod_merchant_id: str = "",
    limit: int = 20,
) -> dict[str, Any]:
    query: dict[str, Any] = {}
    if uat_merchant_id.strip():
        query["uat_merchant_id"] = uat_merchant_id.strip()
    if prod_merchant_id.strip():
        query["prod_merchant_id"] = prod_merchant_id.strip()
    bounded = max(1, min(int(limit or 20), 100))
    try:
        documents = list(
            db[JOB_COLLECTION].find(query).sort("created_at", -1).limit(bounded)
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    return {"jobs": [ledger.serialize_job_summary(doc) for doc in documents]}


def cancel_job(db, job_id: str) -> dict[str, Any]:
    clean_id = str(job_id or "").strip()
    with _jobs_lock:
        job = _jobs.get(clean_id)
    if job is not None and job["status"] in ACTIVE_STATUSES:
        job["cancel_requested"] = True
    return get_job(db, clean_id)


def mark_interrupted(db) -> int:
    return ledger.mark_interrupted(db)


def reset_jobs() -> None:
    with _jobs_lock:
        for job in _jobs.values():
            bus = job.get("_bus")
            if isinstance(bus, _JobEventBus):
                bus.close()
        _jobs.clear()


def build_job_report(db, job_id: str) -> dict[str, Any]:
    """Generate a sanitized JSON export report (zero cookies, zero SAS URLs)."""
    clean_id = str(job_id or "").strip()
    job = get_job(db, clean_id, include_items=False)
    all_items: list[dict[str, Any]] = []
    skip = 0
    while True:
        batch, total = ledger.list_job_items(db, clean_id, skip=skip, limit=500)
        if not batch:
            break
        all_items.extend(batch)
        skip += len(batch)
        if len(all_items) >= total:
            break

    # Backward compatibility for legacy V1 jobs whose items live embedded on the job doc.
    if not all_items:
        legacy_job = get_job(db, clean_id, include_items=True)
        all_items = [
            item for item in (legacy_job.get("items") or []) if isinstance(item, dict)
        ]

    id_mappings: dict[str, list[dict[str, Any]]] = {mod: [] for mod in MODULE_ORDER}
    failures: list[dict[str, Any]] = []
    for item in all_items:
        mod = str(item.get("module") or "images")
        st = str(item.get("status") or "")
        if st == "failed":
            failures.append(
                {
                    "module": mod,
                    "source_id": item.get("source_id"),
                    "name": item.get("name"),
                    "error": sanitize_text(item.get("error") or "", max_len=400),
                }
            )
        elif item.get("prod_media_id") and st in {
            "uploaded",
            "updated",
            "metadata_updated",
            "clips_refreshed",
        }:
            id_mappings.setdefault(mod, []).append(
                {
                    "source_id": item.get("source_id"),
                    "prod_id": item.get("prod_media_id"),
                    "name": item.get("name"),
                    "status": st,
                }
            )

    logs = ledger.list_logs(db, clean_id, after_seq=0, limit=2000)

    duration_sec: float | None = None
    try:
        doc = db[JOB_COLLECTION].find_one({"_id": clean_id}, {"started_at": 1, "finished_at": 1})
        if doc and doc.get("started_at") and doc.get("finished_at"):
            duration_sec = round((doc["finished_at"] - doc["started_at"]).total_seconds(), 2)
    except PyMongoError:
        pass

    return {
        "exported_at": utc_iso(now()),
        "job_id": job["job_id"],
        "trigger_mode": job.get("trigger_mode") or "",
        "log_file": job.get("log_file") or "",
        "status": job["status"],
        "uat_base_url": job["uat_base_url"],
        "uat_merchant_id": job["uat_merchant_id"],
        "uat_merchant_name": job["uat_merchant_name"],
        "prod_base_url": job["prod_base_url"],
        "prod_merchant_id": job["prod_merchant_id"],
        "prod_merchant_name": job["prod_merchant_name"],
        "created_at": job["created_at"],
        "started_at": job["started_at"],
        "finished_at": job["finished_at"],
        "duration_sec": duration_sec,
        "modules": job["modules"],
        "module_states": job["module_states"],
        "counters": job["counters"],
        "error": sanitize_text(job.get("error") or "", max_len=500) if job.get("error") else None,
        "failures": failures,
        "id_mappings": id_mappings,
        "logs_count": len(logs),
        "logs": logs,
    }


def _sse_frame(event_name: str, data: dict[str, Any]) -> str:
    body = json.dumps(data, ensure_ascii=False, default=str)
    return f"event: {event_name}\ndata: {body}\n\n"


def iter_sse_events(db, job_id: str, *, after_seq: int = 0) -> Iterator[str]:
    """Stream SSE events (`log`, `progress`, `module_done`, `job_done`) with 15s heartbeat."""
    clean_id = str(job_id or "").strip()
    job_doc = get_job(db, clean_id, include_items=False)

    with _jobs_lock:
        live = _jobs.get(clean_id)
    bus = live.get("_bus") if live else None

    # Capture bus cursor BEFORE reading DB backlog so no live events are missed
    # and stale historical progress events from the memory ring are not replayed.
    cursor = 0
    latest_progress: dict[str, Any] | None = None
    if isinstance(bus, _JobEventBus):
        cursor, latest_progress, _ = bus.snapshot_cursor()

    # 1) Replay any persisted logs after `after_seq`.
    last_log_seq = max(0, int(after_seq))
    backlog = ledger.list_logs(db, clean_id, after_seq=last_log_seq, limit=1000)
    for entry in backlog:
        last_log_seq = max(last_log_seq, int(entry["seq"]))
        yield _sse_frame("log", entry)

    # If the job already finished before SSE connected, emit final job_done and close.
    if job_doc["status"] not in ACTIVE_STATUSES:
        yield _sse_frame("job_done", job_doc)
        return

    if not isinstance(bus, _JobEventBus):
        # Job exists in DB but not in this process's live map: poll DB briefly until settled.
        while True:
            time.sleep(1.5)
            fresh_logs = ledger.list_logs(db, clean_id, after_seq=last_log_seq, limit=200)
            for entry in fresh_logs:
                last_log_seq = max(last_log_seq, int(entry["seq"]))
                yield _sse_frame("log", entry)
            current = get_job(db, clean_id, include_items=False)
            yield _sse_frame("progress", current)
            if current["status"] not in ACTIVE_STATUSES:
                yield _sse_frame("job_done", current)
                return

    # Emit at most one latest progress snapshot upon subscription.
    if latest_progress is not None:
        yield _sse_frame("progress", latest_progress)

    while True:
        events, closed = bus.wait_next(cursor, timeout=SSE_HEARTBEAT_SECONDS)
        if not events:
            if closed:
                final_doc = get_job(db, clean_id, include_items=False)
                yield _sse_frame("job_done", final_doc)
                return
            yield ": heartbeat\n\n"
            continue

        for ev_seq, ev_name, ev_payload in events:
            cursor = ev_seq
            if ev_name == "log":
                log_seq = int(ev_payload.get("seq") or 0)
                if log_seq <= last_log_seq:
                    continue
                last_log_seq = log_seq
            yield _sse_frame(ev_name, ev_payload)
            if ev_name == "job_done":
                return

        if closed:
            final_doc = get_job(db, clean_id, include_items=False)
            yield _sse_frame("job_done", final_doc)
            return


# --- Background worker runner ---------------------------------------------


def _guarded_run(
    settings: Settings,
    db,
    job: dict[str, Any],
    transport: httpx.BaseTransport | None,
) -> None:
    bus: _JobEventBus = job["_bus"]
    flog: file_logger.JobFileLogger | None = job.get("_file_logger")
    try:
        run_job(settings, db, job, transport=transport)
    except MediaMigrationError as exc:
        job["status"] = "failed"
        job["error"] = exc.message
        _emit_job_log(
            db,
            job,
            level="error",
            module="system",
            action="job_failed",
            status="failed",
            detail=exc.message,
        )
    except Exception as exc:  # noqa: BLE001
        logger.exception("asset sync job failed: %s", job["job_id"])
        job["status"] = "failed"
        job["error"] = f"同步中断：{exc.__class__.__name__}"
        if flog is not None:
            flog.write_exception("system", "job_failed", exc)
        _emit_job_log(
            db,
            job,
            level="error",
            module="system",
            action="job_failed",
            status="failed",
            detail=job["error"],
        )
    finally:
        job["current"] = ""
        job["current_step"] = ""
        job["finished_at"] = now()
        ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
        if flog is not None:
            duration_sec: float | None = None
            if job.get("started_at") and job.get("finished_at"):
                duration_sec = round((job["finished_at"] - job["started_at"]).total_seconds(), 2)
            try:
                failed_rows, _ = ledger.list_job_items(
                    db, job["job_id"], status="failed", skip=0, limit=50
                )
            except Exception:  # noqa: BLE001
                failed_rows = []
            flog.write_summary(
                status=str(job.get("status") or ""),
                duration_sec=duration_sec,
                module_states=job.get("module_states") or {},
                failures=failed_rows,
                error=job.get("error"),
            )
            flog.close()
        try:
            final_view = get_job(db, job["job_id"], include_items=False)
        except Exception:  # noqa: BLE001
            final_view = {"job_id": job["job_id"], "status": job["status"], "error": job["error"]}
        # Scrub in-memory session cookies immediately and evict finished job from _jobs.
        spec_obj = job.get("_spec")
        if spec_obj is not None:
            spec_obj.uat_cookie = ""
            spec_obj.prod_cookie = ""
        bus.publish("job_done", final_view)
        bus.close()
        with _jobs_lock:
            _jobs.pop(job["job_id"], None)


def _emit_job_log(
    db,
    job: dict[str, Any],
    *,
    level: str,
    module: str,
    action: str,
    source_id: str = "",
    name: str = "",
    status: str = "ok",
    duration_ms: int | None = None,
    detail: str = "",
    prod_id: str = "",
    mode: str = "",
    size_bytes: int | None = None,
) -> None:
    with job["_log_lock"]:
        job["last_log_seq"] = int(job.get("last_log_seq") or 0) + 1
        seq = job["last_log_seq"]
    serialized = ledger.append_log(
        db,
        job_id=job["job_id"],
        seq=seq,
        level=level,
        module=module,
        action=action,
        source_id=source_id,
        name=name,
        status=status,
        duration_ms=duration_ms,
        detail=detail,
        prod_id=prod_id,
    )
    flog: file_logger.JobFileLogger | None = job.get("_file_logger")
    if flog is not None:
        flog.write_event(serialized, mode=mode, size_bytes=size_bytes)
    job["_bus"].publish("log", serialized)


def _refresh_overall_counters(job: dict[str, Any]) -> None:
    states = job.get("module_states") or {}
    totals = {
        "uat_total": 0,
        "prod_total": 0,
        "planned": 0,
        "pending_refresh": 0,
        "skipped_ledger": 0,
        "skipped_target_deleted": 0,
        "skipped_same_name": 0,
        "skipped_duplicate_hash": 0,
        "skipped_overwrite_guard": 0,
        "uploaded": 0,
        "updated": 0,
        "metadata_updated": 0,
        "clips_refreshed": 0,
        "compressed": 0,
        "failed": 0,
        "done": 0,
    }
    for st in states.values():
        c = st.get("counters") or {}
        for key in totals:
            totals[key] += int(c.get(key) or 0)
    job["counters"] = totals


def run_job(
    settings: Settings,
    db,
    job: dict[str, Any],
    *,
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    spec: MigrationSpec = job["_spec"]
    job["status"] = "running"
    job["started_at"] = now()
    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))

    enabled_modules = [mod for mod in MODULE_ORDER if spec.modules[mod]["enabled"]]
    flog: file_logger.JobFileLogger | None = job.get("_file_logger")
    if flog is not None:
        flog.write_header(
            trigger_mode=spec.trigger_mode,
            uat_base_url=spec.uat_base_url,
            uat_merchant_id=spec.uat_merchant_id,
            uat_merchant_name=spec.uat_merchant_name,
            prod_base_url=spec.prod_base_url,
            prod_merchant_id=spec.prod_merchant_id,
            prod_merchant_name=spec.prod_merchant_name,
            modules=spec.public_modules(),
            force=spec.force,
            reupload_deleted=spec.reupload_deleted,
            prefer_cloud_copy=spec.prefer_cloud_copy,
        )
    _emit_job_log(
        db,
        job,
        level="info",
        module="system",
        action="job_started",
        status="ok",
        detail=f"开始同步任务（{spec.trigger_mode}）：启用模块 {', '.join(enabled_modules)}",
    )

    last_progress_emit = 0.0

    def _make_progress_cb(mod: str):
        def _cb(item_name: str, pct: int, step: str) -> None:
            nonlocal last_progress_emit
            job["current"] = item_name
            job["current_module"] = mod
            job["current_step"] = step
            job["current_progress_pct"] = max(0, min(100, int(pct)))
            now_t = time.monotonic()
            if now_t - last_progress_emit >= 0.4 or pct in {0, 100}:
                last_progress_emit = now_t
                _refresh_overall_counters(job)
                ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                job["_bus"].publish(
                    "progress",
                    {
                        "job_id": job["job_id"],
                        "status": job["status"],
                        "current_module": mod,
                        "current": item_name,
                        "current_step": step,
                        "current_progress_pct": job["current_progress_pct"],
                        "counters": dict(job["counters"]),
                        "module_states": ledger.serialize_module_states(job.get("module_states")),
                    },
                )

        return _cb

    def _cancel_check() -> bool:
        return bool(job.get("cancel_requested"))

    def _emit(**kwargs) -> None:
        _emit_job_log(db, job, **kwargs)

    with gw.create_am_client(spec.uat_base_url, spec.uat_cookie, transport) as uat_client, (
        gw.create_am_client(spec.prod_base_url, spec.prod_cookie, transport)
    ) as prod_client, gw.create_clean_client(transport) as clean_client:
        _check_merchant_access_pair(uat_client, prod_client, spec)

        for mod in enabled_modules:
            if _cancel_check():
                job["status"] = "cancelled"
                break

            mod_state = job["module_states"][mod]
            mod_state["status"] = "running"
            mod_state["started_at"] = now()
            job["current_module"] = mod
            job["current_step"] = f"正在对比 {mod}…"
            job["current_progress_pct"] = 0
            ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
            _emit(
                level="info",
                module=mod,
                action="module_started",
                status="ok",
                detail=f"开始处理模块 {mod}",
            )

            try:
                if mod == "images":
                    plan_res = sync_images.plan_images(
                        settings, db, spec, uat_client=uat_client, prod_client=prod_client
                    )
                    if not spec.is_v2:
                        job["items"] = plan_res["_items"]
                    mod_state["counters"] = plan_res["counters"]
                    _refresh_overall_counters(job)
                    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                    run_res = sync_images.run_images(
                        settings,
                        db,
                        spec,
                        job_id=job["job_id"],
                        plan_result=plan_res,
                        prod_client=prod_client,
                        download_client=clean_client,
                        emit_log=_emit,
                        on_progress=_make_progress_cb(mod),
                        cancel_check=_cancel_check,
                    )
                elif mod == "videos":
                    plan_res = sync_videos.plan_videos(
                        settings, db, spec, uat_client=uat_client, prod_client=prod_client
                    )
                    mod_state["counters"] = plan_res["counters"]
                    _refresh_overall_counters(job)
                    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                    run_res = sync_videos.run_videos(
                        settings,
                        db,
                        spec,
                        job_id=job["job_id"],
                        plan_result=plan_res,
                        prod_client=prod_client,
                        clean_client=clean_client,
                        emit_log=_emit,
                        on_progress=_make_progress_cb(mod),
                        cancel_check=_cancel_check,
                    )
                elif mod == "templates":
                    plan_res = sync_templates.plan_templates(
                        settings, db, spec, uat_client=uat_client, prod_client=prod_client
                    )
                    mod_state["counters"] = plan_res["counters"]
                    _refresh_overall_counters(job)
                    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                    run_res = sync_templates.run_templates(
                        settings,
                        db,
                        spec,
                        job_id=job["job_id"],
                        plan_result=plan_res,
                        prod_client=prod_client,
                        clean_client=clean_client,
                        emit_log=_emit,
                        on_progress=_make_progress_cb(mod),
                        cancel_check=_cancel_check,
                    )
                elif mod == "brand_style":
                    plan_res = sync_brand.plan_brand_style(
                        settings, db, spec, uat_client=uat_client, prod_client=prod_client
                    )
                    mod_state["counters"] = plan_res["counters"]
                    _refresh_overall_counters(job)
                    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                    run_res = sync_brand.run_brand_style(
                        settings,
                        db,
                        spec,
                        job_id=job["job_id"],
                        plan_result=plan_res,
                        prod_client=prod_client,
                        clean_client=clean_client,
                        emit_log=_emit,
                        on_progress=_make_progress_cb(mod),
                        cancel_check=_cancel_check,
                    )
                else:
                    run_res = {"counters": {}}

                mod_counters = dict(run_res.get("counters") or {})
                mod_state["counters"] = mod_counters
                mod_failed = int(mod_counters.get("failed") or 0)
                mod_succeeded = (
                    int(mod_counters.get("uploaded") or 0)
                    + int(mod_counters.get("updated") or 0)
                    + int(mod_counters.get("metadata_updated") or 0)
                    + int(mod_counters.get("clips_refreshed") or 0)
                )
                if _cancel_check():
                    mod_state["status"] = "cancelled"
                elif mod_failed == 0:
                    mod_state["status"] = "succeeded"
                elif mod_succeeded > 0:
                    mod_state["status"] = "partial"
                else:
                    mod_state["status"] = "failed"
                mod_state["finished_at"] = now()
                _refresh_overall_counters(job)
                ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                job["_bus"].publish(
                    "module_done",
                    {
                        "job_id": job["job_id"],
                        "module": mod,
                        "status": mod_state["status"],
                        "counters": mod_counters,
                    },
                )
                _emit(
                    level="info" if mod_failed == 0 else "warn",
                    module=mod,
                    action="module_done",
                    status="ok" if mod_failed == 0 else "failed",
                    detail=f"模块 {mod} 完成：成功 {mod_succeeded}，失败 {mod_failed}",
                )
            except MediaMigrationError as exc:
                mod_state["status"] = "failed"
                mod_state["error"] = exc.message
                mod_state["finished_at"] = now()
                _refresh_overall_counters(job)
                ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
                job["_bus"].publish(
                    "module_done",
                    {
                        "job_id": job["job_id"],
                        "module": mod,
                        "status": "failed",
                        "error": exc.message,
                        "counters": dict(mod_state.get("counters") or {}),
                    },
                )
                raise

    if _cancel_check():
        job["status"] = "cancelled"
        job["error"] = "用户已手动停止同步"
    else:
        counters = job["counters"]
        total_failed = int(counters.get("failed") or 0)
        total_ok = (
            int(counters.get("uploaded") or 0)
            + int(counters.get("updated") or 0)
            + int(counters.get("metadata_updated") or 0)
            + int(counters.get("clips_refreshed") or 0)
        )
        if total_failed == 0:
            job["status"] = "succeeded"
            job["error"] = None
        elif total_ok > 0:
            job["status"] = "partial"
            job["error"] = f"{total_failed} 项同步失败，可使用「重试失败项」单独补传"
        else:
            job["status"] = "failed"
            job["error"] = f"{total_failed} 项同步失败"

    _emit(
        level="info" if job["status"] == "succeeded" else "warn",
        module="system",
        action="job_done",
        status="ok" if job["status"] == "succeeded" else "failed",
        detail=f"任务结束（{job['status']}）",
    )
    ledger.save_job_doc(db, job["job_id"], ledger.build_job_persist_doc(job))
    return get_job(db, job["job_id"])
