"""MongoDB persistence for image ledger, unified asset ledger, jobs, job items, and logs."""

from __future__ import annotations

from typing import Any

from pymongo.errors import PyMongoError

from app.services.asset_sync.errors import (
    ACTIVE_STATUSES,
    ASSET_ITEM_COLLECTION,
    INTERRUPTED_MESSAGE,
    ITEM_COLLECTION,
    JOB_COLLECTION,
    JOB_ITEM_COLLECTION,
    LOG_COLLECTION,
    MONGO_UNAVAILABLE_MESSAGE,
    MediaMigrationError,
    MigrationSpec,
    now,
    sanitize_text,
)
from app.time_utils import utc_iso


def _mongo_error(exc: PyMongoError) -> MediaMigrationError:
    return MediaMigrationError("mongo_unavailable", MONGO_UNAVAILABLE_MESSAGE, 503)


def strip_internal(item: dict[str, Any]) -> dict[str, Any]:
    return {k: v for k, v in item.items() if not str(k).startswith("_")}


# --- Module A image ledger (`media_migration_items`) ----------------------


def load_image_ledger(db, scope: dict[str, str]) -> dict[str, dict[str, Any]]:
    try:
        rows = list(db[ITEM_COLLECTION].find(scope))
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    return {str(row.get("source_media_id") or ""): row for row in rows if row.get("source_media_id")}


def find_image_ledgers_by_source_key(
    db, scope: dict[str, str], source_key: str
) -> list[dict[str, Any]]:
    """Return all uploaded image ledger rows matching ``source_key``, newest first."""
    clean_key = str(source_key or "").strip()
    if not clean_key:
        return []
    try:
        return list(
            db[ITEM_COLLECTION]
            .find({**scope, "source_key": clean_key, "status": "uploaded"})
            .sort([("updated_at", -1)])
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


def find_image_ledger_by_source_key(
    db, scope: dict[str, str], source_key: str
) -> dict[str, Any] | None:
    rows = find_image_ledgers_by_source_key(db, scope, source_key)
    return rows[0] if rows else None


def find_image_ledger_by_sha256(
    db, scope: dict[str, str], sha256: str
) -> dict[str, Any] | None:
    clean_sha = str(sha256 or "").strip()
    if not clean_sha:
        return None
    try:
        return db[ITEM_COLLECTION].find_one(
            {**scope, "sha256": clean_sha, "status": "uploaded"}
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


def record_image_item(
    db,
    scope: dict[str, str],
    *,
    source_media_id: str,
    status: str,
    job_id: str,
    name: str = "",
    media_format: str = "",
    tags: list[str] | None = None,
    source_key: str = "",
    prod_media_id: str = "",
    prod_key: str = "",
    uploaded_filename: str = "",
    sha256: str = "",
    size: int = 0,
    compressed: bool = False,
    origin: str = "media_image",
    synced_name: str | None = None,
    synced_prod_name: str | None = None,
    synced_tags: list[str] | None = None,
    target_deleted_seen_at=None,
    error: str | None = None,
) -> None:
    stamp = now()
    fields: dict[str, Any] = {
        "source_media_id": source_media_id,
        "status": status,
        "name": name,
        "format": media_format,
        "tags": list(tags or []),
        "prod_media_id": prod_media_id,
        "uploaded_filename": uploaded_filename,
        "sha256": sha256,
        "bytes": int(size),
        "compressed": bool(compressed),
        "origin": origin,
        "error": sanitize_text(error, max_len=400) if error else None,
        "last_job_id": job_id,
        "updated_at": stamp,
    }
    if source_key:
        fields["source_key"] = source_key
    if prod_key:
        fields["prod_key"] = prod_key
    if synced_name is not None:
        fields["synced_name"] = synced_name
    if synced_prod_name is not None:
        fields["synced_prod_name"] = synced_prod_name
    if synced_tags is not None:
        fields["synced_tags"] = list(synced_tags)
    if target_deleted_seen_at is not None:
        fields["target_deleted_seen_at"] = target_deleted_seen_at
    if status == "uploaded":
        fields["uploaded_at"] = stamp
    try:
        db[ITEM_COLLECTION].update_one(
            {**scope, "source_media_id": source_media_id},
            {"$set": fields},
            upsert=True,
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


def update_image_ledger_fields(
    db, scope: dict[str, str], source_media_id: str, updates: dict[str, Any]
) -> None:
    if not updates:
        return
    payload = dict(updates)
    payload["updated_at"] = now()
    try:
        db[ITEM_COLLECTION].update_one(
            {**scope, "source_media_id": source_media_id},
            {"$set": payload},
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


# --- Unified asset ledger (`asset_sync_items`) ----------------------------


def load_asset_ledger(
    db, scope: dict[str, str], asset_type: str
) -> dict[str, dict[str, Any]]:
    try:
        rows = list(db[ASSET_ITEM_COLLECTION].find({**scope, "asset_type": asset_type}))
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    return {str(row.get("source_id") or ""): row for row in rows if row.get("source_id")}


def record_asset_item(
    db,
    scope: dict[str, str],
    *,
    asset_type: str,
    source_id: str,
    fields: dict[str, Any],
) -> None:
    stamp = now()
    payload = dict(fields)
    if payload.get("error"):
        payload["error"] = sanitize_text(payload["error"], max_len=400)
    payload["asset_type"] = asset_type
    payload["source_id"] = source_id
    payload["updated_at"] = stamp
    if payload.get("status") == "uploaded" and "uploaded_at" not in payload:
        payload["uploaded_at"] = stamp
    try:
        db[ASSET_ITEM_COLLECTION].update_one(
            {**scope, "asset_type": asset_type, "source_id": source_id},
            {"$set": payload},
            upsert=True,
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


# --- Job items (`media_migration_job_items`) ------------------------------


def upsert_job_item(
    db,
    job_id: str,
    module: str,
    seq: int,
    item: dict[str, Any],
) -> None:
    clean = strip_internal(item)
    if clean.get("error"):
        clean["error"] = sanitize_text(clean["error"], max_len=400)
    if clean.get("reason"):
        clean["reason"] = sanitize_text(clean["reason"], max_len=400)
    source_id = str(clean.get("source_id") or f"item_{seq}")
    doc = {
        **clean,
        "job_id": job_id,
        "module": module,
        "seq": int(seq),
        "source_id": source_id,
        "updated_at": now(),
    }
    try:
        db[JOB_ITEM_COLLECTION].update_one(
            {"job_id": job_id, "module": module, "source_id": source_id},
            {"$set": doc},
            upsert=True,
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


def list_job_items(
    db,
    job_id: str,
    *,
    module: str = "",
    status: str = "",
    skip: int = 0,
    limit: int = 200,
) -> tuple[list[dict[str, Any]], int]:
    query: dict[str, Any] = {"job_id": job_id}
    if module.strip():
        query["module"] = module.strip()
    if status.strip():
        if status == "skipped":
            query["status"] = {
                "$in": [
                    "skipped_ledger",
                    "skipped_same_name",
                    "skipped_target_deleted",
                    "skipped_duplicate_hash",
                    "skipped_overwrite_guard",
                ]
            }
        elif status == "succeeded":
            query["status"] = {"$in": ["uploaded", "updated", "metadata_updated", "clips_refreshed"]}
        else:
            query["status"] = status.strip()
    try:
        total = db[JOB_ITEM_COLLECTION].count_documents(query)
        rows = list(
            db[JOB_ITEM_COLLECTION]
            .find(query)
            .sort([("module", 1), ("seq", 1)])
            .skip(max(0, int(skip)))
            .limit(max(1, min(int(limit), 1000)))
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    serialized: list[dict[str, Any]] = []
    for row in rows:
        item = {k: v for k, v in row.items() if k != "_id"}
        if "updated_at" in item:
            item["updated_at"] = utc_iso(item["updated_at"])
        serialized.append(item)
    return serialized, int(total)


def load_failed_job_items(db, job_id: str) -> dict[str, list[str]]:
    """Collect failed (module, source_id) entries from either V2 job_items or V1 embedded items."""
    failed: dict[str, list[str]] = {}
    try:
        rows = list(db[JOB_ITEM_COLLECTION].find({"job_id": job_id, "status": "failed"}).sort("seq", 1))
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    for row in rows:
        mod = str(row.get("module") or "images")
        sid = str(row.get("source_id") or "").strip()
        if sid:
            failed.setdefault(mod, []).append(sid)
    if failed:
        return failed
    # Fallback for legacy V1 jobs with embedded items.
    try:
        job_doc = db[JOB_COLLECTION].find_one({"_id": job_id})
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    if job_doc:
        for item in job_doc.get("items") or []:
            if isinstance(item, dict) and item.get("status") == "failed":
                sid = str(item.get("source_id") or "").strip()
                if sid:
                    failed.setdefault("images", []).append(sid)
    return failed


# --- Logs (`media_migration_logs`) ----------------------------------------


def append_log(
    db,
    *,
    job_id: str,
    seq: int,
    level: str,
    module: str,
    action: str,
    source_id: str = "",
    name: str = "",
    status: str = "ok",
    duration_ms: int | None = None,
    detail: str = "",
    prod_id: str = "",
) -> dict[str, Any]:
    ts = now()
    entry: dict[str, Any] = {
        "job_id": job_id,
        "seq": int(seq),
        "ts": ts,
        "level": level if level in {"info", "warn", "error"} else "info",
        "module": module,
        "action": action,
        "source_id": str(source_id or ""),
        "name": sanitize_text(name, max_len=200),
        "status": status,
        "duration_ms": int(duration_ms) if duration_ms is not None else None,
        "detail": sanitize_text(detail, max_len=500),
        "prod_id": str(prod_id or ""),
    }
    try:
        db[LOG_COLLECTION].update_one(
            {"job_id": job_id, "seq": int(seq)},
            {"$set": entry},
            upsert=True,
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    return serialize_log(entry)


def serialize_log(doc: dict[str, Any]) -> dict[str, Any]:
    return {
        "job_id": str(doc.get("job_id") or ""),
        "seq": int(doc.get("seq") or 0),
        "ts": utc_iso(doc.get("ts")),
        "level": str(doc.get("level") or "info"),
        "module": str(doc.get("module") or "system"),
        "action": str(doc.get("action") or ""),
        "source_id": str(doc.get("source_id") or ""),
        "name": str(doc.get("name") or ""),
        "status": str(doc.get("status") or "ok"),
        "duration_ms": doc.get("duration_ms"),
        "detail": str(doc.get("detail") or ""),
        "prod_id": str(doc.get("prod_id") or ""),
    }


def list_logs(
    db,
    job_id: str,
    *,
    after_seq: int = 0,
    module: str = "",
    level: str = "",
    status: str = "",
    limit: int = 500,
) -> list[dict[str, Any]]:
    query: dict[str, Any] = {"job_id": job_id, "seq": {"$gt": max(0, int(after_seq))}}
    if module.strip():
        query["module"] = module.strip()
    if level.strip():
        query["level"] = level.strip()
    if status.strip():
        query["status"] = status.strip()
    try:
        rows = list(
            db[LOG_COLLECTION]
            .find(query)
            .sort("seq", 1)
            .limit(max(1, min(int(limit), 2000)))
        )
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc
    return [serialize_log(row) for row in rows]


# --- Jobs (`media_migration_jobs`) ----------------------------------------


def save_job_doc(db, job_id: str, doc: dict[str, Any]) -> None:
    try:
        db[JOB_COLLECTION].update_one({"_id": job_id}, {"$set": doc}, upsert=True)
    except PyMongoError as exc:
        raise _mongo_error(exc) from exc


def build_job_persist_doc(job: dict[str, Any]) -> dict[str, Any]:
    """Persistable job record. Cookies, cancel flags, and SAS URLs are strictly excluded."""
    spec: MigrationSpec = job["_spec"]
    doc: dict[str, Any] = {
        "schema_version": 2,
        "status": job["status"],
        **spec.scope,
        "uat_merchant_name": spec.uat_merchant_name,
        "prod_merchant_name": spec.prod_merchant_name,
        "skip_same_name": spec.skip_same_name,
        "force": spec.force,
        "reupload_deleted": spec.reupload_deleted,
        "prefer_cloud_copy": spec.prefer_cloud_copy,
        "trigger_mode": spec.trigger_mode,
        "log_file": str(job.get("log_file") or ""),
        "limit": spec.limit,
        "modules": spec.public_modules(),
        "module_states": job.get("module_states") or {},
        "counters": dict(job.get("counters") or {}),
        "summary_stats": dict(job.get("summary_stats") or {}),
        "current": sanitize_text(job.get("current") or "", max_len=240),
        "current_module": str(job.get("current_module") or ""),
        "current_step": sanitize_text(job.get("current_step") or "", max_len=240),
        "current_progress_pct": int(job.get("current_progress_pct") or 0),
        "last_log_seq": int(job.get("last_log_seq") or 0),
        "error": sanitize_text(job["error"], max_len=500) if job.get("error") else None,
        "created_at": job["created_at"],
        "started_at": job.get("started_at"),
        "finished_at": job.get("finished_at"),
    }
    # Keep a small preview slice for V1 callers (<= 200 items) without bloating the job doc.
    if not spec.is_v2 and isinstance(job.get("items"), list):
        doc["items"] = [strip_internal(item) for item in job["items"][:200]]
    return doc


def serialize_module_states(raw: Any) -> dict[str, Any]:
    if not isinstance(raw, dict):
        return {}
    result: dict[str, Any] = {}
    for mod, state in raw.items():
        if not isinstance(state, dict):
            continue
        result[str(mod)] = {
            "status": str(state.get("status") or "pending"),
            "counters": dict(state.get("counters") or {}),
            "started_at": utc_iso(state.get("started_at")),
            "finished_at": utc_iso(state.get("finished_at")),
            "error": state.get("error"),
        }
    return result


_serialize_module_states = serialize_module_states


def serialize_job(
    document: dict[str, Any],
    *,
    items_override: list[dict[str, Any]] | None = None,
    logs: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Serialize V1 or V2 job document with backward-compatible fields."""
    schema_version = int(document.get("schema_version") or 1)
    embedded_items = [
        strip_internal(item)
        for item in (document.get("items") or [])
        if isinstance(item, dict)
    ]
    items = items_override if items_override is not None else embedded_items

    result: dict[str, Any] = {
        "job_id": str(document.get("_id") or document.get("job_id") or ""),
        "schema_version": schema_version,
        "status": str(document.get("status") or ""),
        "uat_base_url": str(document.get("uat_base_url") or ""),
        "uat_merchant_id": str(document.get("uat_merchant_id") or ""),
        "uat_merchant_name": str(document.get("uat_merchant_name") or ""),
        "prod_base_url": str(document.get("prod_base_url") or ""),
        "prod_merchant_id": str(document.get("prod_merchant_id") or ""),
        "prod_merchant_name": str(document.get("prod_merchant_name") or ""),
        "skip_same_name": bool(document.get("skip_same_name")),
        "force": bool(document.get("force")),
        "reupload_deleted": bool(document.get("reupload_deleted", False)),
        "prefer_cloud_copy": bool(document.get("prefer_cloud_copy", True)),
        "trigger_mode": str(document.get("trigger_mode") or ""),
        "log_file": str(document.get("log_file") or ""),
        "limit": int(document.get("limit") or 0),
        "modules": dict(document.get("modules") or {}),
        "module_states": serialize_module_states(document.get("module_states")),
        "counters": dict(document.get("counters") or {}),
        "summary_stats": dict(document.get("summary_stats") or {}),
        "current": str(document.get("current") or ""),
        "current_module": str(document.get("current_module") or ""),
        "current_step": str(document.get("current_step") or ""),
        "current_progress_pct": int(document.get("current_progress_pct") or 0),
        "last_log_seq": int(document.get("last_log_seq") or 0),
        "error": document.get("error"),
        "items": items,
        "created_at": utc_iso(document.get("created_at")),
        "started_at": utc_iso(document.get("started_at")),
        "finished_at": utc_iso(document.get("finished_at")),
    }
    if logs is not None:
        result["logs"] = logs
    return result


def serialize_job_summary(document: dict[str, Any]) -> dict[str, Any]:
    summary = serialize_job(document)
    summary.pop("items", None)
    summary.pop("current", None)
    summary.pop("logs", None)
    return summary


def mark_interrupted(db) -> int:
    """Release V1 & V2 active jobs whose worker died on backend restart."""
    jobs = list(db[JOB_COLLECTION].find({"status": {"$in": list(ACTIVE_STATUSES)}}))
    stamp = now()
    for document in jobs:
        counters = document.get("counters") or {}
        uploaded = int(counters.get("uploaded") or 0) + int(counters.get("updated") or 0)
        module_states = document.get("module_states")
        updates: dict[str, Any] = {
            "status": "partial" if uploaded > 0 else "failed",
            "current": "",
            "current_step": "",
            "error": INTERRUPTED_MESSAGE,
            "finished_at": stamp,
        }
        if isinstance(module_states, dict):
            next_states = {}
            for mod, st in module_states.items():
                if isinstance(st, dict) and st.get("status") in ACTIVE_STATUSES:
                    st_copy = dict(st)
                    st_copy["status"] = "interrupted"
                    st_copy["finished_at"] = stamp
                    next_states[mod] = st_copy
                else:
                    next_states[mod] = st
            updates["module_states"] = next_states
        db[JOB_COLLECTION].update_one(
            {"_id": document["_id"], "status": {"$in": list(ACTIVE_STATUSES)}},
            {"$set": updates},
        )
    return len(jobs)
