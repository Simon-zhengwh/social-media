"""Structured, sanitized, real-time flushed disk logging for UAT -> Prod asset sync.

Writes two synchronized log destinations (plus standard Python logger ``social_media.asset_sync``):
1. Per-job log file: ``<log_dir>/job_<job_id>_<YYYYMMDD_HHMMSS>.log`` (immediate flush per line).
2. Global rotating log: ``<log_dir>/asset-sync.log`` (10 MiB x 5 backups).

Every line passes through ``sanitize_text`` so AMSessionId cookies and Azure SAS signatures
can never reach disk or console logs.
"""

from __future__ import annotations

from datetime import datetime, timezone
import logging
from logging.handlers import RotatingFileHandler
from pathlib import Path
import threading
import traceback
from typing import Any

from app.config import Settings
from app.services.asset_sync.errors import MODULE_ORDER, sanitize_text

ROTATING_LOG_NAME = "asset-sync.log"
ROTATING_MAX_BYTES = 10 * 1024 * 1024  # 10 MiB
ROTATING_BACKUP_COUNT = 5

_sync_logger = logging.getLogger("social_media.asset_sync")
_sync_logger.setLevel(logging.INFO)
_rotating_lock = threading.Lock()
_rotating_handler: RotatingFileHandler | None = None
_rotating_path: Path | None = None


def resolve_log_dir(settings: Settings) -> Path:
    log_dir = settings.asset_sync_log_path
    log_dir.mkdir(parents=True, exist_ok=True)
    return log_dir


def ensure_rotating_logger(settings: Settings) -> Path:
    """Attach (or retarget) the 10 MiB x 5 RotatingFileHandler on ``social_media.asset_sync``."""
    global _rotating_handler, _rotating_path
    log_dir = resolve_log_dir(settings)
    target = (log_dir / ROTATING_LOG_NAME).resolve()
    with _rotating_lock:
        if _rotating_handler is not None and _rotating_path == target:
            return target
        if _rotating_handler is not None:
            _sync_logger.removeHandler(_rotating_handler)
            try:
                _rotating_handler.close()
            except OSError:
                pass
            _rotating_handler = None
        handler = RotatingFileHandler(
            filename=str(target),
            maxBytes=ROTATING_MAX_BYTES,
            backupCount=ROTATING_BACKUP_COUNT,
            encoding="utf-8",
            delay=False,
        )
        handler.setFormatter(logging.Formatter("%(message)s"))
        _sync_logger.addHandler(handler)
        _rotating_handler = handler
        _rotating_path = target
    return target


def _utc_stamp(ts: str | None = None) -> str:
    if ts:
        return str(ts)
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _emit_to_python_logger(level: str, line: str) -> None:
    lvl = level.lower()
    if lvl == "error":
        _sync_logger.error("%s", line)
    elif lvl == "warn":
        _sync_logger.warning("%s", line)
    else:
        _sync_logger.info("%s", line)


class JobFileLogger:
    """Per-job flushed log writer paired with the global rotating asset-sync logger."""

    def __init__(self, settings: Settings, job_id: str) -> None:
        self.job_id = str(job_id)
        self._lock = threading.Lock()
        self._handle = None
        log_dir = resolve_log_dir(settings)
        ensure_rotating_logger(settings)
        stamp = datetime.now(timezone.utc).strftime("%Y%m%d_%H%M%S")
        safe_id = "".join(ch for ch in self.job_id if ch.isalnum() or ch in {"_", "-"}) or "job"
        self.path = (log_dir / f"job_{safe_id}_{stamp}.log").resolve()
        self.log_file_path = str(self.path)
        try:
            self._handle = open(self.path, "a", encoding="utf-8", buffering=1)
        except OSError:
            self._handle = None

    def _write_line(self, level: str, raw_line: str) -> None:
        clean = sanitize_text(raw_line, max_len=2000)
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.write(clean + "\n")
                    self._handle.flush()
                except OSError:
                    pass
        _emit_to_python_logger(level, clean)

    def write_header(
        self,
        *,
        trigger_mode: str,
        uat_base_url: str,
        uat_merchant_id: str,
        uat_merchant_name: str,
        prod_base_url: str,
        prod_merchant_id: str,
        prod_merchant_name: str,
        modules: dict[str, dict[str, Any]],
        force: bool,
        reupload_deleted: bool,
        prefer_cloud_copy: bool,
    ) -> None:
        ts = _utc_stamp()
        enabled_desc: list[str] = []
        for mod in MODULE_ORDER:
            cfg = modules.get(mod) or {}
            if not cfg.get("enabled"):
                continue
            lim = int(cfg.get("limit") or 0)
            enabled_desc.append(f"{mod}(limit={'all' if lim == 0 else lim})")
        uat_label = f"{uat_merchant_name} ({uat_merchant_id})" if uat_merchant_name else uat_merchant_id
        prod_label = f"{prod_merchant_name} ({prod_merchant_id})" if prod_merchant_name else prod_merchant_id
        self._write_line(
            "info",
            f"[{ts}] [INFO] [{self.job_id}] [system] [job_header] "
            f"trigger={trigger_mode} | UAT={uat_base_url} {uat_label} -> Prod={prod_base_url} {prod_label}",
        )
        self._write_line(
            "info",
            f"[{ts}] [INFO] [{self.job_id}] [system] [job_options] "
            f"modules=[{', '.join(enabled_desc)}] | force={force} | "
            f"reupload_deleted={reupload_deleted} | prefer_cloud_copy={prefer_cloud_copy} | "
            f"log_file={self.log_file_path}",
        )

    def write_event(
        self,
        entry: dict[str, Any],
        *,
        mode: str = "",
        size_bytes: int | None = None,
    ) -> None:
        ts = _utc_stamp(entry.get("ts"))
        level = str(entry.get("level") or "info").upper()
        module = str(entry.get("module") or "system")
        action = str(entry.get("action") or "event")
        status = str(entry.get("status") or "ok")
        name = str(entry.get("name") or "").strip()
        source_id = str(entry.get("source_id") or "").strip()
        prod_id = str(entry.get("prod_id") or "").strip()
        duration_ms = entry.get("duration_ms")
        detail = str(entry.get("detail") or "").strip()

        subject = name or source_id or "-"
        if name and source_id and name != source_id:
            subject = f"{name} (source_id={source_id})"
        elif source_id and not name:
            subject = f"source_id={source_id}"

        parts = [f"[{ts}] [{level}] [{self.job_id}] [{module}] [{action}/{status}] {subject}"]
        if mode:
            parts.append(f"mode={mode}")
        if prod_id:
            parts.append(f"prod_id={prod_id}")
        if size_bytes is not None and size_bytes > 0:
            parts.append(f"bytes={int(size_bytes)}")
        if duration_ms is not None:
            parts.append(f"duration={int(duration_ms)}ms")
        if detail:
            parts.append(f"detail={detail}")
        self._write_line(level, " | ".join(parts))

    def write_exception(self, module: str, action: str, exc: BaseException) -> None:
        ts = _utc_stamp()
        tb_lines = traceback.format_exception(type(exc), exc, exc.__traceback__, limit=6)
        compact_tb = " -> ".join(
            line.strip() for line in "".join(tb_lines).splitlines() if line.strip()
        )
        self._write_line(
            "error",
            f"[{ts}] [ERROR] [{self.job_id}] [{module}] [{action}/exception] "
            f"{exc.__class__.__name__}: {exc} | trace={compact_tb}",
        )

    def write_summary(
        self,
        *,
        status: str,
        duration_sec: float | None,
        module_states: dict[str, dict[str, Any]],
        failures: list[dict[str, Any]],
        error: str | None = None,
    ) -> None:
        ts = _utc_stamp()
        dur = f"{duration_sec:.2f}s" if duration_sec is not None else "n/a"
        mod_parts: list[str] = []
        for mod in MODULE_ORDER:
            st = module_states.get(mod)
            if not isinstance(st, dict):
                continue
            c = st.get("counters") or {}
            uploaded = int(c.get("uploaded") or 0)
            updated = (
                int(c.get("updated") or 0)
                + int(c.get("metadata_updated") or 0)
                + int(c.get("clips_refreshed") or 0)
            )
            skipped = (
                int(c.get("skipped_ledger") or 0)
                + int(c.get("skipped_target_deleted") or 0)
                + int(c.get("skipped_same_name") or 0)
                + int(c.get("skipped_duplicate_hash") or 0)
                + int(c.get("skipped_overwrite_guard") or 0)
            )
            failed = int(c.get("failed") or 0)
            mod_parts.append(
                f"{mod}[{st.get('status')}: uploaded={uploaded}, updated={updated}, skipped={skipped}, failed={failed}]"
            )
        summary_line = (
            f"[{ts}] [{'INFO' if status == 'succeeded' else 'WARN'}] [{self.job_id}] [system] [job_summary] "
            f"status={status} | duration={dur} | {' ; '.join(mod_parts) or 'no_modules'} | log_file={self.log_file_path}"
        )
        if error:
            summary_line += f" | error={error}"
        self._write_line("info" if status == "succeeded" else "warn", summary_line)

        if failures:
            preview = failures[:20]
            for idx, item in enumerate(preview, start=1):
                self._write_line(
                    "error",
                    f"[{ts}] [ERROR] [{self.job_id}] [{item.get('module', 'unknown')}] "
                    f"[failure_digest {idx}/{len(failures)}] {item.get('name') or item.get('source_id')} "
                    f"(source_id={item.get('source_id')}) | detail={item.get('error')}",
                )
            if len(failures) > len(preview):
                self._write_line(
                    "warn",
                    f"[{ts}] [WARN] [{self.job_id}] [system] [failure_digest] "
                    f"... 共 {len(failures)} 条失败项（其余请见上方日志或导出 JSON 报告）",
                )

    def close(self) -> None:
        with self._lock:
            if self._handle is not None:
                try:
                    self._handle.flush()
                    self._handle.close()
                except OSError:
                    pass
                self._handle = None
