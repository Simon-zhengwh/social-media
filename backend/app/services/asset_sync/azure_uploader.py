"""Dual-mode Azure BlockBlob uploader: Azure cloud copy first, local streaming fallback.

Primary path (zero local video bandwidth):
* HEAD the UAT public HTTPS source URL for Content-Length & Accept-Ranges.
* <= 256 MiB: single ``Put Blob From URL`` (``x-ms-copy-source`` + ``Content-Length: 0``).
* > 256 MiB with Range support: chunked ``Put Block From URL`` (32-64 MiB blocks,
  2-3 concurrent workers, 3 retries/block) + ``Put Block List``.

Automatic fallback path (if HEAD fails or Azure rejects Put Blob/Block From URL):
* Verify local disk free space >= ``asset_sync_min_free_gb``.
* Stream-download to a short temp path (avoids Windows MAX_PATH).
* <= 64 MiB: single streaming BlockBlob PUT.
* > 64 MiB: 8 MiB ``Put Block`` (2-3 concurrent workers, 3 retries/block) + ``Put Block List``.
* Monitor 2-hour SAS ``expires_at`` (15-min safety margin + 403 renewal once).
* Always unlink temp files inside ``finally`` so disk peak <= 1 video.
"""

from __future__ import annotations

import base64
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import hashlib
import os
from pathlib import Path
import re
import shutil
import tempfile
import threading
import time
from typing import Any, Callable, Iterator
from urllib.parse import quote, urlsplit

import httpx

from app.config import Settings
from app.services.asset_sync.am_gateway import CONNECTION_ERRORS
from app.services.asset_sync.errors import MediaMigrationError, sanitize_text

AZURE_API_VERSION = "2021-12-02"
CLOUD_COPY_SINGLE_PUT_MAX_BYTES = 256 * 1024 * 1024  # 256 MiB
LOCAL_SINGLE_PUT_MAX_BYTES = 64 * 1024 * 1024  # 64 MiB
DOWNLOAD_CHUNK_BYTES = 1024 * 1024  # 1 MiB stream read
SAS_RENEW_MARGIN_SECONDS = 15 * 60
RETRY_BACKOFF_SECONDS = (1.0, 3.0, 8.0)

_CONTENT_RANGE_TOTAL_RE = re.compile(r"bytes\s+\d+-\d+/(\d+)", re.IGNORECASE)

ProgressCallback = Callable[[int, str], None]
CancelCheck = Callable[[], bool]
SasRenewer = Callable[[], tuple[str, str, datetime | None]]
WarnCallback = Callable[[str], None]


class CloudCopyFallbackError(Exception):
    """Raised when Azure server-side copy cannot be used and local fallback should run."""


class SasExpiredError(Exception):
    """Raised when an Azure SAS token is near expiry or returns HTTP 403."""


@dataclass
class RemoteProbe:
    content_length: int | None
    accept_ranges: bool
    content_type: str
    is_https: bool


@dataclass
class ImageHeaderProbe:
    content_length: int
    header_bytes: bytes
    content_type: str
    is_https: bool


@dataclass
class TransferResult:
    mode: str  # "cloud_copy" | "local_stream"
    upload_reference: str
    size_bytes: int
    sha256: str | None = None
    fallback_reason: str | None = None


def parse_expires_at(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    raw = str(value or "").strip()
    if not raw:
        return None
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        parsed = datetime.fromisoformat(raw)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _sas_expiring(expires_at: datetime | None) -> bool:
    if expires_at is None:
        return False
    return datetime.now(timezone.utc) + timedelta(seconds=SAS_RENEW_MARGIN_SECONDS) >= expires_at


def _append_query(url: str, extra: str) -> str:
    separator = "&" if "?" in url else "?"
    return f"{url}{separator}{extra}"


def _block_id_b64(index: int) -> str:
    return base64.b64encode(f"{index:08d}".encode("ascii")).decode("ascii")


def _block_list_xml(block_ids: list[str]) -> bytes:
    entries = "".join(f"<Latest>{bid}</Latest>" for bid in block_ids)
    return f'<?xml version="1.0" encoding="utf-8"?><BlockList>{entries}</BlockList>'.encode("utf-8")


def resolve_temp_root(settings: Settings) -> Path:
    configured = str(getattr(settings, "asset_sync_temp_dir", "") or "").strip()
    root = Path(configured) if configured else Path(tempfile.gettempdir())
    root.mkdir(parents=True, exist_ok=True)
    return root


def check_disk_space(settings: Settings, *, required_bytes: int = 0) -> None:
    root = resolve_temp_root(settings)
    min_gb = max(0.5, float(getattr(settings, "asset_sync_min_free_gb", 5.0) or 5.0))
    min_bytes = max(int(min_gb * (1024**3)), int(required_bytes * 1.15))
    usage = shutil.disk_usage(root)
    if usage.free < min_bytes:
        free_gb = usage.free / (1024**3)
        need_gb = min_bytes / (1024**3)
        raise MediaMigrationError(
            "insufficient_disk_space",
            f"本机临时目录 {root} 可用空间仅 {free_gb:.2f} GB，低于安全阈值 {need_gb:.2f} GB，已中止下载",
            507,
        )


def _check_cancelled(cancel_check: CancelCheck | None) -> None:
    if cancel_check is not None and cancel_check():
        raise MediaMigrationError("sync_cancelled", "同步已取消", 499)


def probe_remote_source(client: httpx.Client, source_url: str) -> RemoteProbe:
    """Send a cookie-free HEAD request to inspect size and Range capability."""
    url = str(source_url or "").strip()
    parts = urlsplit(url)
    is_https = parts.scheme.lower() == "https" and bool(parts.netloc)
    if not parts.netloc or parts.scheme.lower() not in {"http", "https"}:
        raise CloudCopyFallbackError("源 URL 不是有效的 HTTP(S) 地址")
    try:
        res = client.head(url)
    except CONNECTION_ERRORS as exc:
        raise CloudCopyFallbackError(f"HEAD 探测连接失败：{exc.__class__.__name__}") from exc
    if res.status_code >= 400:
        raise CloudCopyFallbackError(f"HEAD 探测返回 HTTP {res.status_code}")

    length: int | None = None
    raw_len = res.headers.get("content-length")
    if raw_len and raw_len.strip().isdigit():
        length = int(raw_len.strip())
    accept_ranges = "bytes" in str(res.headers.get("accept-ranges") or "").lower()
    content_type = str(res.headers.get("content-type") or "").split(";")[0].strip()
    return RemoteProbe(
        content_length=length,
        accept_ranges=accept_ranges,
        content_type=content_type,
        is_https=is_https,
    )


def probe_image_header(client: httpx.Client, source_url: str) -> ImageHeaderProbe | None:
    """Probe remote image length + first 16 magic bytes via HEAD and Range GET."""
    url = str(source_url or "").strip()
    parts = urlsplit(url)
    if parts.scheme.lower() != "https" or not parts.netloc:
        return None
    length: int | None = None
    content_type = ""
    try:
        head_res = client.head(url)
        if head_res.status_code < 400:
            raw_len = head_res.headers.get("content-length")
            if raw_len and raw_len.strip().isdigit():
                length = int(raw_len.strip())
            content_type = str(head_res.headers.get("content-type") or "").split(";")[0].strip()
    except CONNECTION_ERRORS:
        pass

    data = b""
    try:
        with client.stream("GET", url, headers={"Range": "bytes=0-15"}) as range_res:
            if range_res.status_code not in {200, 206}:
                return None
            if length is None:
                cr = str(range_res.headers.get("content-range") or "")
                match = _CONTENT_RANGE_TOTAL_RE.search(cr)
                if match:
                    length = int(match.group(1))
                elif range_res.status_code == 200:
                    raw_len = range_res.headers.get("content-length")
                    if raw_len and raw_len.strip().isdigit():
                        length = int(raw_len.strip())
            buf = bytearray()
            for chunk in range_res.iter_bytes(64):
                if not chunk:
                    continue
                buf.extend(chunk)
                if len(buf) >= 16:
                    break
            data = bytes(buf[:16])
    except CONNECTION_ERRORS:
        return None
    if len(data) < 12 or not length or length <= 0:
        return None
    return ImageHeaderProbe(
        content_length=length,
        header_bytes=data,
        content_type=content_type,
        is_https=True,
    )


def _put_blob_from_url(
    client: httpx.Client,
    *,
    upload_url: str,
    source_url: str,
    content_type: str,
    on_progress: ProgressCallback | None = None,
) -> None:
    if on_progress:
        on_progress(15, "Azure 云端直拉中 (Put Blob From URL)")
    headers = {
        "x-ms-version": AZURE_API_VERSION,
        "x-ms-blob-type": "BlockBlob",
        "x-ms-copy-source": source_url,
        "x-ms-blob-content-type": content_type,
        "Content-Length": "0",
    }
    try:
        res = client.put(upload_url, headers=headers)
    except CONNECTION_ERRORS as exc:
        raise CloudCopyFallbackError(f"Put Blob From URL 连接异常：{exc.__class__.__name__}") from exc
    if res.status_code not in {200, 201}:
        raise CloudCopyFallbackError(
            f"Put Blob From URL 返回 HTTP {res.status_code}：{sanitize_text(res.text, max_len=140)}"
        )
    if on_progress:
        on_progress(100, "Azure 云端直拉完成")


def _put_block_from_url_single(
    client: httpx.Client,
    *,
    upload_url: str,
    source_url: str,
    block_id: str,
    start: int,
    end: int,
    cancel_check: CancelCheck | None = None,
    abort: threading.Event | None = None,
) -> None:
    block_url = _append_query(upload_url, f"comp=block&blockid={quote(block_id, safe='')}")
    headers = {
        "x-ms-version": AZURE_API_VERSION,
        "x-ms-copy-source": source_url,
        "x-ms-source-range": f"bytes={start}-{end}",
        "Content-Length": "0",
    }
    last_err = ""
    for attempt in range(len(RETRY_BACKOFF_SECONDS) + 1):
        if abort is not None and abort.is_set():
            return
        _check_cancelled(cancel_check)
        try:
            res = client.put(block_url, headers=headers)
        except CONNECTION_ERRORS as exc:
            last_err = f"Put Block From URL 连接异常：{exc.__class__.__name__}"
        else:
            if res.status_code in {200, 201}:
                return
            if res.status_code == 403:
                raise SasExpiredError("Azure Put Block From URL 返回 HTTP 403")
            last_err = f"Put Block From URL 返回 HTTP {res.status_code}：{sanitize_text(res.text, max_len=120)}"
            if 400 <= res.status_code < 500 and res.status_code not in {408, 429}:
                # Deterministic 4xx (e.g. source not accessible by Azure) -> fall back immediately.
                raise CloudCopyFallbackError(last_err)
        if attempt < len(RETRY_BACKOFF_SECONDS):
            delay = RETRY_BACKOFF_SECONDS[attempt]
            if abort is not None:
                if abort.wait(delay):
                    return
            else:
                time.sleep(delay)
    raise CloudCopyFallbackError(last_err or "Put Block From URL 分块失败")


def _commit_block_list(
    client: httpx.Client,
    *,
    upload_url: str,
    block_ids: list[str],
    content_type: str,
) -> None:
    commit_url = _append_query(upload_url, "comp=blocklist")
    body = _block_list_xml(block_ids)
    headers = {
        "x-ms-version": AZURE_API_VERSION,
        "Content-Type": "application/xml",
        "x-ms-blob-content-type": content_type,
        "Content-Length": str(len(body)),
    }
    try:
        res = client.put(commit_url, headers=headers, content=body)
    except CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            "azure_commit_failed", f"提交 Azure BlockList 失败：{exc.__class__.__name__}", 502
        ) from exc
    if res.status_code == 403:
        raise SasExpiredError("Azure Put Block List 返回 HTTP 403")
    if res.status_code not in {200, 201}:
        raise MediaMigrationError(
            "azure_commit_failed",
            f"提交 Azure BlockList 失败（HTTP {res.status_code}）：{sanitize_text(res.text, max_len=160)}",
            502,
        )


def _put_blocks_from_url(
    client: httpx.Client,
    *,
    upload_url: str,
    source_url: str,
    total_size: int,
    content_type: str,
    block_size: int,
    expires_at: datetime | None,
    on_progress: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> None:
    ranges: list[tuple[int, str, int, int]] = []
    offset = 0
    idx = 0
    while offset < total_size:
        end = min(total_size - 1, offset + block_size - 1)
        ranges.append((idx, _block_id_b64(idx), offset, end))
        offset = end + 1
        idx += 1

    total_blocks = len(ranges)
    completed = 0
    abort = threading.Event()

    def _run_one(entry: tuple[int, str, int, int]) -> None:
        _, bid, start, end = entry
        if abort.is_set():
            return
        _check_cancelled(cancel_check)
        if _sas_expiring(expires_at):
            raise SasExpiredError("Azure SAS 临近过期")
        _put_block_from_url_single(
            client,
            upload_url=upload_url,
            source_url=source_url,
            block_id=bid,
            start=start,
            end=end,
            cancel_check=cancel_check,
            abort=abort,
        )

    pool = ThreadPoolExecutor(max_workers=3)
    futures = [pool.submit(_run_one, entry) for entry in ranges]
    try:
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception:
                abort.set()
                for pending in futures:
                    pending.cancel()
                raise
            completed += 1
            if on_progress:
                pct = min(98, int(round((completed / total_blocks) * 95)))
                on_progress(pct, f"Azure 云端分块直拉 {completed}/{total_blocks} 块")
    finally:
        abort.set()
        pool.shutdown(wait=True, cancel_futures=True)

    _check_cancelled(cancel_check)
    _commit_block_list(
        client,
        upload_url=upload_url,
        block_ids=[entry[1] for entry in ranges],
        content_type=content_type,
    )
    if on_progress:
        on_progress(100, f"Azure 云端分块直拉完成 ({total_blocks} 块)")


def _download_to_file(
    client: httpx.Client,
    *,
    source_url: str,
    dest_path: Path,
    on_progress: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> tuple[int, str]:
    """Stream-download a remote file to local disk with retries and Content-Length check."""
    last_error = ""
    for attempt in range(len(RETRY_BACKOFF_SECONDS) + 1):
        _check_cancelled(cancel_check)
        hasher = hashlib.sha256()
        written = 0
        expected_len: int | None = None
        try:
            with client.stream("GET", source_url) as response:
                if response.status_code >= 400:
                    raise MediaMigrationError(
                        "download_failed",
                        f"源视频下载失败（HTTP {response.status_code}）",
                        502,
                    )
                raw_len = response.headers.get("content-length")
                if raw_len and raw_len.strip().isdigit():
                    expected_len = int(raw_len.strip())
                with open(dest_path, "wb") as handle:
                    for chunk in response.iter_bytes(DOWNLOAD_CHUNK_BYTES):
                        _check_cancelled(cancel_check)
                        if not chunk:
                            continue
                        handle.write(chunk)
                        hasher.update(chunk)
                        written += len(chunk)
                        if on_progress and expected_len and expected_len > 0:
                            pct = min(49, int(round((written / expected_len) * 48)))
                            mb_done = written / 1_048_576
                            mb_all = expected_len / 1_048_576
                            on_progress(pct, f"本机流式下载中 {mb_done:.1f}/{mb_all:.1f} MB")
            if expected_len is not None and written != expected_len:
                raise IOError(f"下载字节不完整：{written}/{expected_len}")
            if written <= 0:
                raise MediaMigrationError("download_failed", "下载到的文件为空", 502)
            return written, hasher.hexdigest()
        except MediaMigrationError:
            raise
        except (*CONNECTION_ERRORS, IOError) as exc:
            last_error = f"流式下载中断：{exc.__class__.__name__}"
            if attempt < len(RETRY_BACKOFF_SECONDS):
                time.sleep(RETRY_BACKOFF_SECONDS[attempt])
                continue
    raise MediaMigrationError("download_failed", last_error or "源视频下载失败", 502)


def _iter_file_bytes(path: Path, chunk_size: int = DOWNLOAD_CHUNK_BYTES) -> Iterator[bytes]:
    with open(path, "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            yield chunk


def _upload_file_single(
    client: httpx.Client,
    *,
    upload_url: str,
    file_path: Path,
    file_size: int,
    content_type: str,
    on_progress: ProgressCallback | None = None,
) -> None:
    if on_progress:
        on_progress(65, f"本机上传中 ({file_size / 1_048_576:.1f} MB)")
    headers = {
        "x-ms-version": AZURE_API_VERSION,
        "x-ms-blob-type": "BlockBlob",
        "Content-Type": content_type,
        "Content-Length": str(file_size),
    }
    try:
        res = client.put(upload_url, headers=headers, content=_iter_file_bytes(file_path))
    except CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            "azure_upload_failed", f"上传 Azure Blob 失败：{exc.__class__.__name__}", 502
        ) from exc
    if res.status_code == 403:
        raise SasExpiredError("Azure Put Blob 返回 HTTP 403")
    if res.status_code not in {200, 201}:
        raise MediaMigrationError(
            "azure_upload_failed",
            f"上传 Azure Blob 失败（HTTP {res.status_code}）：{sanitize_text(res.text, max_len=160)}",
            502,
        )
    if on_progress:
        on_progress(100, "本机上传完成")


def _upload_block_local(
    client: httpx.Client,
    *,
    upload_url: str,
    file_path: Path,
    block_id: str,
    offset: int,
    length: int,
    cancel_check: CancelCheck | None = None,
    abort: threading.Event | None = None,
) -> None:
    block_url = _append_query(upload_url, f"comp=block&blockid={quote(block_id, safe='')}")
    last_err = ""
    for attempt in range(len(RETRY_BACKOFF_SECONDS) + 1):
        if abort is not None and abort.is_set():
            return
        _check_cancelled(cancel_check)
        with open(file_path, "rb") as handle:
            handle.seek(offset)
            data = handle.read(length)
        headers = {
            "x-ms-version": AZURE_API_VERSION,
            "Content-Type": "application/octet-stream",
            "Content-Length": str(len(data)),
        }
        try:
            res = client.put(block_url, headers=headers, content=data)
        except CONNECTION_ERRORS as exc:
            last_err = f"分块上传连接异常：{exc.__class__.__name__}"
        else:
            if res.status_code in {200, 201}:
                return
            if res.status_code == 403:
                raise SasExpiredError("Azure Put Block 返回 HTTP 403")
            last_err = f"分块上传返回 HTTP {res.status_code}：{sanitize_text(res.text, max_len=120)}"
        if attempt < len(RETRY_BACKOFF_SECONDS):
            delay = RETRY_BACKOFF_SECONDS[attempt]
            if abort is not None:
                if abort.wait(delay):
                    return
            else:
                time.sleep(delay)
    raise MediaMigrationError("azure_upload_failed", last_err or "Azure 分块上传失败", 502)


def _upload_file_chunked(
    client: httpx.Client,
    *,
    upload_url: str,
    file_path: Path,
    file_size: int,
    content_type: str,
    block_size: int,
    expires_at: datetime | None,
    on_progress: ProgressCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> None:
    chunks: list[tuple[int, str, int, int]] = []
    offset = 0
    idx = 0
    while offset < file_size:
        length = min(block_size, file_size - offset)
        chunks.append((idx, _block_id_b64(idx), offset, length))
        offset += length
        idx += 1

    total_blocks = len(chunks)
    completed = 0
    abort = threading.Event()

    def _run_block(entry: tuple[int, str, int, int]) -> None:
        _, bid, off, length = entry
        if abort.is_set():
            return
        _check_cancelled(cancel_check)
        if _sas_expiring(expires_at):
            raise SasExpiredError("Azure SAS 临近过期")
        _upload_block_local(
            client,
            upload_url=upload_url,
            file_path=file_path,
            block_id=bid,
            offset=off,
            length=length,
            cancel_check=cancel_check,
            abort=abort,
        )

    pool = ThreadPoolExecutor(max_workers=3)
    futures = [pool.submit(_run_block, entry) for entry in chunks]
    try:
        for fut in as_completed(futures):
            try:
                fut.result()
            except Exception:
                abort.set()
                for pending in futures:
                    pending.cancel()
                raise
            completed += 1
            if on_progress:
                pct = min(98, 50 + int(round((completed / total_blocks) * 48)))
                mb_done = min(file_size, completed * block_size) / 1_048_576
                mb_all = file_size / 1_048_576
                on_progress(
                    pct,
                    f"分块上传 {completed}/{total_blocks} 块 ({mb_done:.0f}/{mb_all:.0f} MB)",
                )
    finally:
        abort.set()
        pool.shutdown(wait=True, cancel_futures=True)

    _check_cancelled(cancel_check)
    _commit_block_list(
        client,
        upload_url=upload_url,
        block_ids=[entry[1] for entry in chunks],
        content_type=content_type,
    )
    if on_progress:
        on_progress(100, f"分块上传完成 ({total_blocks} 块)")


def upload_bytes_to_azure(
    client: httpx.Client,
    *,
    upload_url: str,
    data: bytes,
    content_type: str,
) -> None:
    """Direct single-PUT upload of in-memory bytes (e.g. poster template <= 20 MiB)."""
    headers = {
        "x-ms-version": AZURE_API_VERSION,
        "x-ms-blob-type": "BlockBlob",
        "Content-Type": content_type,
        "Content-Length": str(len(data)),
    }
    try:
        res = client.put(upload_url, headers=headers, content=data)
    except CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            "azure_upload_failed", f"上传 Azure Blob 失败：{exc.__class__.__name__}", 502
        ) from exc
    if res.status_code not in {200, 201}:
        raise MediaMigrationError(
            "azure_upload_failed",
            f"上传 Azure Blob 失败（HTTP {res.status_code}）：{sanitize_text(res.text, max_len=160)}",
            502,
        )


def try_cloud_copy_small_blob(
    client: httpx.Client,
    *,
    source_url: str,
    upload_url: str,
    content_type: str,
) -> tuple[bool, str | None]:
    """Attempt single Put Blob From URL for small assets like poster templates."""
    try:
        _put_blob_from_url(
            client,
            upload_url=upload_url,
            source_url=source_url,
            content_type=content_type,
        )
        return True, None
    except CloudCopyFallbackError as exc:
        return False, str(exc)


def transfer_remote_to_azure(
    client: httpx.Client,
    settings: Settings,
    *,
    source_url: str,
    upload_reference: str,
    upload_url: str,
    content_type: str,
    expires_at: Any = None,
    prefer_cloud_copy: bool = True,
    short_prefix: str = "v",
    short_id: str = "item",
    suffix: str = ".mp4",
    renew_sas: SasRenewer | None = None,
    on_progress: ProgressCallback | None = None,
    on_warn: WarnCallback | None = None,
    cancel_check: CancelCheck | None = None,
) -> TransferResult:
    """Transfer a remote video/file from UAT CDN to Prod Azure SAS URL.

    Tries Azure server-side copy first when ``prefer_cloud_copy`` is True, and
    seamlessly falls back to local short-path streaming + chunked Put Block on any
    cloud-copy rejection or HEAD failure.
    """
    current_ref = upload_reference
    current_url = upload_url
    current_exp = parse_expires_at(expires_at)
    fallback_reason: str | None = None

    cloud_block_mb = max(4, min(64, int(getattr(settings, "asset_sync_cloud_copy_block_mb", 32) or 32)))
    cloud_block_bytes = cloud_block_mb * 1024 * 1024
    local_block_mb = max(4, min(32, int(getattr(settings, "asset_sync_video_block_mb", 8) or 8)))
    local_block_bytes = local_block_mb * 1024 * 1024

    probed_size: int | None = None

    if prefer_cloud_copy:
        for sas_attempt in range(2):
            try:
                probe = probe_remote_source(client, source_url)
                probed_size = probe.content_length
                if not probe.is_https:
                    raise CloudCopyFallbackError("源地址非 HTTPS，无法使用 Azure 云端直拉")
                if probe.content_length is not None and probe.content_length > CLOUD_COPY_SINGLE_PUT_MAX_BYTES:
                    if not probe.accept_ranges:
                        raise CloudCopyFallbackError(
                            f"文件体积 {probe.content_length / 1_048_576:.1f} MB 超过 256 MiB 且源端不支持 Range"
                        )
                    _put_blocks_from_url(
                        client,
                        upload_url=current_url,
                        source_url=source_url,
                        total_size=probe.content_length,
                        content_type=content_type,
                        block_size=cloud_block_bytes,
                        expires_at=current_exp,
                        on_progress=on_progress,
                        cancel_check=cancel_check,
                    )
                else:
                    _put_blob_from_url(
                        client,
                        upload_url=current_url,
                        source_url=source_url,
                        content_type=content_type,
                        on_progress=on_progress,
                    )
                return TransferResult(
                    mode="cloud_copy",
                    upload_reference=current_ref,
                    size_bytes=int(probe.content_length or 0),
                    sha256=None,
                )
            except SasExpiredError:
                if sas_attempt == 0 and renew_sas is not None:
                    if on_warn:
                        on_warn("Azure SAS 临期或失效，正在自动续期并重试云端直拉")
                    current_ref, current_url, current_exp = renew_sas()
                    continue
                fallback_reason = "Azure SAS 过期且续期失败"
                break
            except CloudCopyFallbackError as exc:
                fallback_reason = str(exc)
                if on_warn:
                    on_warn(f"Azure 云端直拉回退本机流式中转：{fallback_reason}")
                break

    # Local streaming fallback path
    _check_cancelled(cancel_check)
    check_disk_space(settings, required_bytes=int(probed_size or 0))
    temp_root = resolve_temp_root(settings)
    stage_dir = Path(tempfile.mkdtemp(prefix="asy_", dir=str(temp_root)))
    clean_suffix = suffix if suffix.startswith(".") else f".{suffix or 'mp4'}"
    safe_short = re.sub(r"[^a-zA-Z0-9]", "", short_id)[:8] or "file"
    temp_file = stage_dir / f"{short_prefix}_{safe_short}{clean_suffix[:8]}"

    try:
        file_size, sha256 = _download_to_file(
            client,
            source_url=source_url,
            dest_path=temp_file,
            on_progress=on_progress,
            cancel_check=cancel_check,
        )
        for sas_attempt in range(2):
            _check_cancelled(cancel_check)
            if _sas_expiring(current_exp) and renew_sas is not None and sas_attempt == 0:
                if on_warn:
                    on_warn("Azure SAS 临近 2 小时有效期，已自动续期")
                current_ref, current_url, current_exp = renew_sas()
            try:
                if file_size <= LOCAL_SINGLE_PUT_MAX_BYTES:
                    _upload_file_single(
                        client,
                        upload_url=current_url,
                        file_path=temp_file,
                        file_size=file_size,
                        content_type=content_type,
                        on_progress=on_progress,
                    )
                else:
                    _upload_file_chunked(
                        client,
                        upload_url=current_url,
                        file_path=temp_file,
                        file_size=file_size,
                        content_type=content_type,
                        block_size=local_block_bytes,
                        expires_at=current_exp,
                        on_progress=on_progress,
                        cancel_check=cancel_check,
                    )
                return TransferResult(
                    mode="local_stream",
                    upload_reference=current_ref,
                    size_bytes=file_size,
                    sha256=sha256,
                    fallback_reason=fallback_reason,
                )
            except SasExpiredError:
                if sas_attempt == 0 and renew_sas is not None:
                    if on_warn:
                        on_warn("Azure 上传遇 403/临期，正在自动续期 SAS 并重试上传")
                    current_ref, current_url, current_exp = renew_sas()
                    continue
                raise MediaMigrationError("azure_sas_expired", "Azure 上传签名已过期且续期失败", 502)
    finally:
        try:
            if temp_file.exists():
                os.unlink(temp_file)
        except OSError:
            pass
        shutil.rmtree(stage_dir, ignore_errors=True)
