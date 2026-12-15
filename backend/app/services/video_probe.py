"""Read-only video probing, prefiltering, frame extraction, and two-stage transcoding.

Every operation against a source path is strictly read-only (``stat``, ``rb``
hashing, ``ffprobe``, and ``ffmpeg -i``). All generated artifacts (proxy MP4s,
cover JPEGs, original-master/1080p export clips, and temp frames) write only to
validated local fixed-disk directories.
"""

from __future__ import annotations

import base64
import hashlib
import io
import json
import logging
import math
import os
import re
import shutil
import subprocess
import tempfile
import threading
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import cv2
import numpy as np
from PIL import Image, ImageDraw, ImageFont

from app.services import material_filter_files as files
from app.services.material_filter_files import MaterialFilterFileError, SourceEntry

SUPPORTED_VIDEO_SUFFIXES = frozenset({".mp4", ".mov", ".mkv", ".webm", ".avi"})
HDR_TRANSFERS = frozenset({"arib-std-b67", "smpte2084", "smpte428"})

_FAST_HASH_CHUNK = 64 * 1024
_SHA_CHUNK = 4 * 1024 * 1024
_MEAN_VOLUME_RE = re.compile(r"mean_volume:\s*([-\d.]+)\s*dB")
_MAX_VOLUME_RE = re.compile(r"max_volume:\s*([-\d.]+)\s*dB")
_SILENCE_START_RE = re.compile(r"silence_start:\s*([-\d.]+)")
_SILENCE_END_RE = re.compile(r"silence_end:\s*([-\d.]+)")
_SILENCE_DUR_RE = re.compile(r"silence_duration:\s*([-\d.]+)")

logger = logging.getLogger(__name__)
_HW_ENCODER_CANDIDATES = ("h264_qsv", "h264_nvenc", "h264_amf", "h264_mf")
_PROXY_ENCODER_ALIASES = {
    "auto": _HW_ENCODER_CANDIDATES,
    "qsv": ("h264_qsv",),
    "h264_qsv": ("h264_qsv",),
    "nvenc": ("h264_nvenc",),
    "h264_nvenc": ("h264_nvenc",),
    "amf": ("h264_amf",),
    "h264_amf": ("h264_amf",),
    "mf": ("h264_mf",),
    "h264_mf": ("h264_mf",),
}
_PROXY_ENCODER_OFF = frozenset({"off", "none", "false", "0", "cpu", "sw", "libx264"})
_PROXY_ENCODER_LOCK = threading.Lock()
_PROXY_ENCODER_CACHE: dict[str, str] = {}


@dataclass(frozen=True)
class VideoTechnicalInfo:
    duration_sec: float
    codec_name: str
    pix_fmt: str
    color_transfer: str
    color_primaries: str
    color_space: str
    is_hdr: bool
    raw_width: int
    raw_height: int
    rotation: int
    width: int
    height: int
    orientation: str
    aspect_ratio: str
    fps: float
    fps_str: str
    has_audio: bool
    audio_codec: str


@dataclass(frozen=True)
class SampledFrame:
    timestamp_sec: float
    jpeg_bytes: bytes
    mean_luma: float
    p95_luma: float
    overexposed_ratio: float
    laplacian_var: float
    motion_shift: float
    hist_diff: float
    bad_reasons: tuple[str, ...]


@dataclass(frozen=True)
class AudioStats:
    has_audio: bool
    mean_volume_db: float | None
    max_volume_db: float | None
    silence_duration_sec: float
    silence_ratio: float
    suggested_audio_type: str | None


@dataclass(frozen=True)
class PrefilterAnalysis:
    frames: list[SampledFrame]
    bad_ranges: list[dict[str, Any]]
    scene_cuts: list[float]
    audio_stats: AudioStats


def is_supported_video(name: str) -> bool:
    return Path(name).suffix.lower() in SUPPORTED_VIDEO_SUFFIXES


def scan_video_source(
    source_root: str | Path,
    *,
    recursive: bool = True,
    subpath_filter: str = "",
    max_files: int = 2000,
) -> list[SourceEntry]:
    """Read-only enumeration of supported video files under ``source_root``."""
    root = Path(source_root)
    if not root.is_dir():
        raise MaterialFilterFileError("source_unavailable", f"来源目录不存在或不是文件夹：{root}", 422)

    normalized_sub = str(subpath_filter or "").strip().replace("\\", "/").strip("/")
    sub_prefix = normalized_sub.casefold() if normalized_sub else ""
    entries: list[SourceEntry] = []

    def walk(directory: Path, prefix: str) -> None:
        try:
            with os.scandir(directory) as iterator:
                items = sorted(iterator, key=lambda item: item.name.casefold())
        except OSError as exc:
            raise MaterialFilterFileError("source_unreadable", f"无法读取来源目录：{exc}", 422) from exc
        for item in items:
            if item.name.startswith("."):
                continue
            relative = f"{prefix}/{item.name}" if prefix else item.name
            try:
                if item.is_dir(follow_symlinks=False):
                    if recursive:
                        walk(Path(item.path), relative)
                    continue
                if not item.is_file(follow_symlinks=False) or not is_supported_video(item.name):
                    continue
                if sub_prefix:
                    rel_cf = relative.casefold()
                    if not (rel_cf == sub_prefix or rel_cf.startswith(sub_prefix + "/")):
                        continue
                stat = item.stat(follow_symlinks=False)
            except OSError:
                continue
            entries.append(
                SourceEntry(
                    relative_path=relative,
                    name=item.name,
                    size=int(stat.st_size),
                    mtime_ns=int(stat.st_mtime_ns),
                    absolute_path=str(item.path),
                )
            )
            if len(entries) > max_files:
                raise MaterialFilterFileError(
                    "source_too_large",
                    f"来源视频超过单次上限 {max_files} 条，请设置子目录过滤或缩小范围",
                    422,
                )

    walk(root, "")
    return entries


def compute_fast_hash(path: str | Path, *, size: int | None = None) -> str:
    """Fast fingerprint using size + head/middle/tail 64KB samples (strictly read-only)."""
    target = Path(path)
    file_size = int(size) if size is not None else int(target.stat().st_size)
    hasher = hashlib.sha256()
    hasher.update(f"size:{file_size}:".encode("ascii"))
    with target.open("rb") as handle:
        if file_size <= _FAST_HASH_CHUNK * 3:
            while True:
                chunk = handle.read(_FAST_HASH_CHUNK)
                if not chunk:
                    break
                hasher.update(chunk)
        else:
            hasher.update(handle.read(_FAST_HASH_CHUNK))
            mid = max(0, (file_size // 2) - (_FAST_HASH_CHUNK // 2))
            handle.seek(mid)
            hasher.update(handle.read(_FAST_HASH_CHUNK))
            handle.seek(max(0, file_size - _FAST_HASH_CHUNK))
            hasher.update(handle.read(_FAST_HASH_CHUNK))
    return hasher.hexdigest()


def compute_sha256_streaming(path: str | Path, *, max_bytes: int = 0) -> tuple[str, int, int]:
    """Stream full SHA-256 without loading large videos into memory."""
    target = Path(path)
    before = target.stat()
    if max_bytes and before.st_size > max_bytes:
        raise MaterialFilterFileError(
            "source_too_large",
            f"视频超过读取上限：{target.name}",
            422,
        )
    hasher = hashlib.sha256()
    total = 0
    with target.open("rb") as handle:
        while True:
            chunk = handle.read(_SHA_CHUNK)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes and total > max_bytes:
                raise MaterialFilterFileError(
                    "source_too_large",
                    f"视频超过读取上限：{target.name}",
                    422,
                )
            hasher.update(chunk)
    after = target.stat()
    if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
        raise MaterialFilterFileError(
            "source_changed",
            f"视频在读取过程中发生变化，请稍后重试：{target.name}",
            422,
        )
    return hasher.hexdigest(), int(after.st_size), int(after.st_mtime_ns)


def is_remote_source_path(path: str | Path) -> bool:
    """Return True if ``path`` points to a UNC/SMB share or non-fixed network drive."""
    text = str(path or "").strip()
    if text.startswith("\\\\") or text.startswith("//"):
        return True
    if os.name == "nt":
        drive_type = files._default_drive_type(text)
        return drive_type != files._DRIVE_FIXED
    return False


def copy_source_to_local_temp(
    source_path: str | Path,
    temp_dir: str | Path,
    *,
    temp_name: str | None = None,
    compute_sha256: bool = False,
    max_bytes: int = 0,
    chunk_size: int = _SHA_CHUNK,
) -> tuple[Path, str | None, int, int]:
    """Stream-copy ``source_path`` once in large sequential chunks into a local temp file."""
    src = Path(source_path)
    dest_dir = files.ensure_local_directory(temp_dir)
    suffix = src.suffix.lower() if src.suffix else ".mp4"
    fname = temp_name or f"{uuid.uuid4().hex[:12]}{suffix}"
    dest = dest_dir / fname
    if not files._is_inside(dest_dir, dest):
        raise MaterialFilterFileError("output_traversal", "临时文件名越界", 422)

    before = src.stat()
    if max_bytes and before.st_size > max_bytes:
        raise MaterialFilterFileError(
            "source_too_large",
            f"视频超过读取上限：{src.name}",
            422,
        )

    hasher = hashlib.sha256() if compute_sha256 else None
    total = 0
    buf_size = max(64 * 1024, int(chunk_size))
    try:
        with open(files.long_path(src), "rb") as src_fh, open(files.long_path(dest), "wb") as dst_fh:
            while True:
                chunk = src_fh.read(buf_size)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes and total > max_bytes:
                    raise MaterialFilterFileError(
                        "source_too_large",
                        f"视频超过读取上限：{src.name}",
                        422,
                    )
                dst_fh.write(chunk)
                if hasher is not None:
                    hasher.update(chunk)
        after = src.stat()
        if (before.st_size, before.st_mtime_ns) != (after.st_size, after.st_mtime_ns):
            raise MaterialFilterFileError(
                "source_changed",
                f"视频在读取过程中发生变化，请稍后重试：{src.name}",
                422,
            )
    except Exception:
        if os.path.exists(files.long_path(dest)):
            try:
                os.unlink(files.long_path(dest))
            except OSError:
                pass
        raise
    return dest, (hasher.hexdigest() if hasher is not None else None), int(after.st_size), int(after.st_mtime_ns)


def _parse_fps(raw: str | None) -> float:
    text = str(raw or "").strip()
    if not text or text == "0/0":
        return 0.0
    if "/" in text:
        num_s, den_s = text.split("/", 1)
        try:
            num, den = float(num_s), float(den_s)
            return round(num / den, 3) if den > 0 else 0.0
        except ValueError:
            return 0.0
    try:
        return round(float(text), 3)
    except ValueError:
        return 0.0


def _normalize_rotation(raw: Any) -> int:
    try:
        angle = int(round(float(raw)))
    except (TypeError, ValueError):
        return 0
    angle = angle % 360
    if angle > 180:
        angle -= 360
    return angle


def _extract_rotation(video_stream: dict[str, Any]) -> int:
    for side in video_stream.get("side_data_list") or []:
        if isinstance(side, dict) and "rotation" in side:
            return _normalize_rotation(side["rotation"])
    tags = video_stream.get("tags") or {}
    if "rotate" in tags:
        return _normalize_rotation(tags["rotate"])
    return 0


def compute_orientation(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "landscape"
    if abs(width - height) <= max(2, int(round(max(width, height) * 0.03))):
        return "square"
    return "landscape" if width > height else "portrait"


def compute_aspect_ratio(width: int, height: int) -> str:
    if width <= 0 or height <= 0:
        return "16:9"
    ratio = width / height
    presets = [
        (16 / 9, "16:9"),
        (9 / 16, "9:16"),
        (4 / 3, "4:3"),
        (3 / 4, "3:4"),
        (1.0, "1:1"),
        (4 / 5, "4:5"),
        (5 / 4, "5:4"),
        (21 / 9, "21:9"),
    ]
    for target, label in presets:
        if abs(ratio - target) <= 0.04:
            return label
    divisor = math.gcd(width, height)
    return f"{width // divisor}:{height // divisor}"


def parse_ffprobe_payload(payload: dict[str, Any]) -> VideoTechnicalInfo:
    streams = payload.get("streams") or []
    fmt = payload.get("format") or {}
    video = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "video"), None)
    if not video:
        raise MaterialFilterFileError("video_no_stream", "未检测到有效视频流", 422)
    audio = next((s for s in streams if isinstance(s, dict) and s.get("codec_type") == "audio"), None)

    raw_w = int(video.get("width") or 0)
    raw_h = int(video.get("height") or 0)
    rotation = _extract_rotation(video)
    if abs(rotation) in {90, 270}:
        disp_w, disp_h = raw_h, raw_w
    else:
        disp_w, disp_h = raw_w, raw_h

    duration_raw = video.get("duration") or fmt.get("duration") or 0
    try:
        duration_sec = round(max(0.0, float(duration_raw)), 3)
    except (TypeError, ValueError):
        duration_sec = 0.0

    color_transfer = str(video.get("color_transfer") or "").strip().lower()
    color_primaries = str(video.get("color_primaries") or "").strip().lower()
    color_space = str(video.get("color_space") or "").strip().lower()
    has_dovi = any(
        isinstance(sd, dict) and "DOVI" in str(sd.get("side_data_type") or "").upper()
        for sd in (video.get("side_data_list") or [])
    )
    pix_fmt = str(video.get("pix_fmt") or "").strip().lower()
    is_hdr = color_transfer in HDR_TRANSFERS or has_dovi

    fps_str = str(video.get("avg_frame_rate") or video.get("r_frame_rate") or "0/0").strip()
    fps = _parse_fps(fps_str)
    if fps <= 0 and video.get("r_frame_rate"):
        fps_str = str(video["r_frame_rate"]).strip()
        fps = _parse_fps(fps_str)

    return VideoTechnicalInfo(
        duration_sec=duration_sec,
        codec_name=str(video.get("codec_name") or "").strip().lower(),
        pix_fmt=pix_fmt,
        color_transfer=color_transfer,
        color_primaries=color_primaries,
        color_space=color_space,
        is_hdr=is_hdr,
        raw_width=raw_w,
        raw_height=raw_h,
        rotation=rotation,
        width=disp_w,
        height=disp_h,
        orientation=compute_orientation(disp_w, disp_h),
        aspect_ratio=compute_aspect_ratio(disp_w, disp_h),
        fps=fps,
        fps_str=fps_str,
        has_audio=audio is not None,
        audio_codec=str((audio or {}).get("codec_name") or "").strip().lower(),
    )


def probe_video(path: str | Path, *, timeout_seconds: int = 30) -> VideoTechnicalInfo:
    target = Path(path)
    cmd = [
        "ffprobe",
        "-v",
        "quiet",
        "-print_format",
        "json",
        "-show_format",
        "-show_streams",
        str(target),
    ]
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise MaterialFilterFileError("ffprobe_timeout", f"视频探测超时：{target.name}", 504) from exc
    except OSError as exc:
        raise MaterialFilterFileError("ffprobe_unavailable", f"ffprobe 不可用：{exc}", 500) from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise MaterialFilterFileError(
            "ffprobe_failed",
            f"无法解析视频文件 {target.name}：{proc.stderr.strip()[:240]}",
            422,
        )
    try:
        payload = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise MaterialFilterFileError("ffprobe_invalid_json", "ffprobe 输出无效 JSON", 422) from exc
    return parse_ffprobe_payload(payload)


def _even(value: float) -> int:
    return max(2, int(round(float(value) / 2.0)) * 2)


def compute_hd_target_size(width: int, height: int) -> tuple[int, int]:
    """Cap at 1080p while keeping orientation and never upscaling."""
    w, h = max(2, int(width)), max(2, int(height))
    if w == h:
        side = _even(min(1080, w))
        return side, side
    if w > h:
        if w <= 1920 and h <= 1080:
            return _even(w), _even(h)
        ratio = min(1920.0 / w, 1080.0 / h)
        return _even(w * ratio), _even(h * ratio)
    if w <= 1080 and h <= 1920:
        return _even(w), _even(h)
    ratio = min(1080.0 / w, 1920.0 / h)
    return _even(w * ratio), _even(h * ratio)


def normalize_video_export_quality(quality: str | None = None) -> str:
    """Normalize export quality preset to ``original`` (default) or ``1080p``."""
    raw = quality if quality is not None else os.environ.get("VIDEO_EXPORT_QUALITY", "original")
    norm = str(raw or "original").strip().lower()
    if norm in {"", "original"}:
        return "original"
    if norm == "1080p":
        return "1080p"
    logger.warning("Unknown VIDEO_EXPORT_QUALITY=%r; falling back to original", quality)
    return "original"


def compute_export_target_size(width: int, height: int, *, quality: str = "original") -> tuple[int, int]:
    """Return export dimensions: native even resolution for ``original`` or 1080p cap."""
    if normalize_video_export_quality(quality) == "1080p":
        return compute_hd_target_size(width, height)
    return _even(max(2, int(width))), _even(max(2, int(height)))


def compute_proxy_target_size(width: int, height: int, *, max_short_side: int = 480) -> tuple[int, int]:
    """Scale short side to ``max_short_side`` (even dims) for lightweight web proxy."""
    w, h = max(2, int(width)), max(2, int(height))
    short = min(w, h)
    if short <= max_short_side:
        return _even(w), _even(h)
    ratio = max_short_side / float(short)
    return _even(w * ratio), _even(h * ratio)


def build_hdr_tonemap_filters(info: VideoTechnicalInfo, *, include_colorspace_hint: bool = True) -> list[str]:
    if not info.is_hdr:
        return []
    in_hints = ""
    if include_colorspace_hint and not info.color_primaries:
        trc = info.color_transfer if info.color_transfer in HDR_TRANSFERS else "arib-std-b67"
        in_hints = f":tin={trc}:pin=bt2020:min=bt2020nc"
    return [
        f"zscale=t=linear:npl=100{in_hints}",
        "format=gbrpf32le",
        "zscale=p=bt709",
        "tonemap=tonemap=hable:desat=0",
        "zscale=t=bt709:m=bt709:r=tv",
    ]


def build_video_filter_chain(
    info: VideoTechnicalInfo,
    *,
    target_size: tuple[int, int],
    use_tonemap: bool = True,
) -> str:
    """Build deterministic FFmpeg -vf chain (ffmpeg auto-rotates input by default).

    HDR tonemapping runs at float32 and is extremely slow at 4K, so the scale step
    goes first: downscaling to the tiny proxy target before the tonemap chain is
    10x+ faster and visually indistinguishable at proxy resolution. The export path
    keeps the original order because it works at full resolution with CRF 15.
    """
    w, h = target_size
    parts: list[str] = []
    scale_first = use_tonemap and info.is_hdr and max(info.width, info.height) > 1920
    if scale_first:
        parts.append(f"scale={w}:{h}:flags=bicubic")
        parts.append("setsar=1")
    parts.extend(build_hdr_tonemap_filters(info) if use_tonemap else [])
    if not scale_first:
        parts.append(f"scale={w}:{h}")
        parts.append("setsar=1")
    parts.append("format=yuv420p")
    return ",".join(parts)


def _proxy_encoder_args(video_encoder: str) -> list[str]:
    enc = str(video_encoder or "libx264").strip().lower()
    if enc == "h264_qsv":
        return ["-c:v", "h264_qsv", "-preset", "veryfast", "-global_quality", "26", "-pix_fmt", "nv12"]
    if enc == "h264_nvenc":
        return ["-c:v", "h264_nvenc", "-preset", "p4", "-cq", "26", "-pix_fmt", "yuv420p"]
    if enc == "h264_amf":
        return ["-c:v", "h264_amf", "-quality", "speed", "-rc", "cqp", "-qp_i", "26", "-qp_p", "26", "-pix_fmt", "yuv420p"]
    if enc == "h264_mf":
        return ["-c:v", "h264_mf", "-rate_control", "quality", "-quality", "70", "-pix_fmt", "yuv420p"]
    return ["-c:v", "libx264", "-preset", "veryfast", "-crf", "26", "-pix_fmt", "yuv420p"]


def clear_proxy_encoder_cache() -> None:
    """Clear cached hardware encoder probe results (mainly for tests)."""
    with _PROXY_ENCODER_LOCK:
        _PROXY_ENCODER_CACHE.clear()


def _normalize_hw_encoder_preference(preference: str | None) -> str:
    raw = preference if preference is not None else os.environ.get("VIDEO_PROXY_HW_ENCODER", "auto")
    norm = str(raw or "auto").strip().lower()
    return norm or "auto"


def _probe_single_hw_encoder(encoder: str, *, timeout_seconds: int = 10) -> bool:
    try:
        with tempfile.TemporaryDirectory(prefix="vhwprobe_") as tmp_dir:
            out_path = Path(tmp_dir) / f"{encoder}.mp4"
            cmd = [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "error",
                "-f",
                "lavfi",
                "-i",
                "testsrc=duration=0.1:size=128x128:rate=24",
                "-frames:v",
                "1",
                "-vf",
                "format=yuv420p",
                *_proxy_encoder_args(encoder),
                "-movflags",
                "+faststart",
                str(out_path),
            ]
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
            return proc.returncode == 0 and out_path.is_file() and out_path.stat().st_size > 0
    except (OSError, subprocess.TimeoutExpired):
        return False


def probe_proxy_video_encoder(preference: str | None = None, *, timeout_seconds: int = 10) -> str:
    """Probe and cache the best working H.264 proxy encoder, falling back to ``libx264``."""
    pref = _normalize_hw_encoder_preference(preference)
    with _PROXY_ENCODER_LOCK:
        cached = _PROXY_ENCODER_CACHE.get(pref)
    if cached is not None:
        return cached

    if pref in _PROXY_ENCODER_OFF:
        selected = "libx264"
    else:
        candidates = _PROXY_ENCODER_ALIASES.get(pref)
        if candidates is None:
            logger.warning("Unknown VIDEO_PROXY_HW_ENCODER=%r; falling back to libx264", pref)
            candidates = ()
        selected = "libx264"
        for cand in candidates:
            if _probe_single_hw_encoder(cand, timeout_seconds=timeout_seconds):
                selected = cand
                break

    with _PROXY_ENCODER_LOCK:
        _PROXY_ENCODER_CACHE.setdefault(pref, selected)
        return _PROXY_ENCODER_CACHE[pref]


def build_proxy_command(
    source_path: str | Path,
    output_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    start_sec: float | None = None,
    end_sec: float | None = None,
    max_short_side: int = 480,
    use_tonemap: bool = True,
    video_encoder: str = "libx264",
) -> list[str]:
    size = compute_proxy_target_size(info.width, info.height, max_short_side=max_short_side)
    vf = build_video_filter_chain(info, target_size=size, use_tonemap=use_tonemap)
    cmd = ["ffmpeg", "-y"]
    fine_seek = 0.0
    duration: float | None = None
    if start_sec is not None and end_sec is not None:
        start = max(0.0, float(start_sec))
        duration = max(0.2, float(end_sec) - start)
        pre_seek = max(0.0, start - 1.5)
        fine_seek = max(0.0, start - pre_seek)
        if pre_seek > 0:
            cmd.extend(["-ss", f"{pre_seek:.3f}"])
    cmd.extend(["-i", str(source_path)])
    if fine_seek > 0:
        cmd.extend(["-ss", f"{fine_seek:.3f}"])
    if duration is not None:
        cmd.extend(["-t", f"{duration:.3f}"])
    cmd.extend([
        "-map", "0:v:0",
        "-vf", vf,
        *_proxy_encoder_args(video_encoder),
    ])
    if info.has_audio:
        cmd.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "96k"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd


def build_proxy_slice_command(
    source_proxy_path: str | Path,
    output_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    video_encoder: str = "libx264",
) -> list[str]:
    """Slice a clip proxy directly from an already-normalized local 480p SDR proxy MP4."""
    start = max(0.0, float(start_sec))
    duration = max(0.2, float(end_sec) - start)
    pre_seek = max(0.0, start - 1.5)
    fine_seek = max(0.0, start - pre_seek)
    cmd = ["ffmpeg", "-y"]
    if pre_seek > 0:
        cmd.extend(["-ss", f"{pre_seek:.3f}"])
    cmd.extend(["-i", str(source_proxy_path)])
    if fine_seek > 0:
        cmd.extend(["-ss", f"{fine_seek:.3f}"])
    cmd.extend([
        "-t", f"{duration:.3f}",
        "-map", "0:v:0",
        "-vf", "setsar=1",
        *_proxy_encoder_args(video_encoder),
    ])
    if info.has_audio:
        cmd.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", "96k"])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd


def is_full_untrimmed_clip(info: VideoTechnicalInfo, *, start_sec: float, end_sec: float) -> bool:
    """Return True when [start_sec, end_sec] covers the full source without trimming."""
    if info.duration_sec <= 0:
        return False
    return float(start_sec) <= 0.05 and float(end_sec) >= float(info.duration_sec) - 0.05


def can_copy_video_stream(info: VideoTechnicalInfo) -> bool:
    """Return True when the video stream is already web-compatible SDR H.264 with zero rotation."""
    return (
        str(info.codec_name or "").strip().lower() == "h264"
        and str(info.pix_fmt or "").strip().lower() == "yuv420p"
        and not bool(info.is_hdr)
        and int(info.rotation or 0) == 0
    )


def can_copy_audio_stream(info: VideoTechnicalInfo) -> bool:
    """Return True when source has no audio or already uses AAC audio."""
    return (not bool(info.has_audio)) or str(info.audio_codec or "").strip().lower() == "aac"


def determine_export_mode(
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    quality: str = "original",
) -> str:
    """Choose optimal export strategy: ``stream_copy``, ``video_copy_audio_aac``, or ``master_reencode``."""
    resolved_quality = normalize_video_export_quality(quality)
    if (
        resolved_quality == "original"
        and is_full_untrimmed_clip(info, start_sec=start_sec, end_sec=end_sec)
        and can_copy_video_stream(info)
    ):
        if can_copy_audio_stream(info):
            return "stream_copy"
        return "video_copy_audio_aac"
    return "master_reencode"


def build_hd_export_command(
    source_path: str | Path,
    output_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    quality: str = "original",
    crf: int | None = None,
    use_tonemap: bool = True,
) -> list[str]:
    """Build three-tier lossless / visually-lossless master or 1080p export command."""
    resolved_quality = normalize_video_export_quality(quality)
    mode = determine_export_mode(info, start_sec=start_sec, end_sec=end_sec, quality=resolved_quality)

    if mode == "stream_copy":
        cmd = ["ffmpeg", "-y", "-i", str(source_path), "-map", "0:v:0"]
        if info.has_audio:
            cmd.extend(["-map", "0:a:0?"])
        cmd.extend(["-c", "copy", "-movflags", "+faststart", str(output_path)])
        return cmd

    if mode == "video_copy_audio_aac":
        return [
            "ffmpeg", "-y",
            "-i", str(source_path),
            "-map", "0:v:0",
            "-map", "0:a:0?",
            "-c:v", "copy",
            "-c:a", "aac",
            "-b:a", "320k",
            "-movflags", "+faststart",
            str(output_path),
        ]

    start = max(0.0, float(start_sec))
    duration = max(0.2, float(end_sec) - start)
    pre_seek = max(0.0, start - 1.5)
    fine_seek = max(0.0, start - pre_seek)
    size = compute_export_target_size(info.width, info.height, quality=resolved_quality)
    vf = (
        build_video_filter_chain(info, target_size=size, use_tonemap=use_tonemap)
        + ",setparams=color_primaries=bt709:color_trc=bt709:colorspace=bt709"
    )
    target_crf = (19 if resolved_quality == "1080p" else 15) if crf is None else int(crf)
    preset = "fast" if resolved_quality == "1080p" else "medium"
    audio_bitrate = "192k" if resolved_quality == "1080p" else "320k"

    cmd = ["ffmpeg", "-y"]
    if pre_seek > 0:
        cmd.extend(["-ss", f"{pre_seek:.3f}"])
    cmd.extend(["-i", str(source_path)])
    if fine_seek > 0:
        cmd.extend(["-ss", f"{fine_seek:.3f}"])
    cmd.extend([
        "-t", f"{duration:.3f}",
        "-map", "0:v:0",
        "-vf", vf,
        "-c:v", "libx264",
        "-preset", preset,
        "-crf", str(target_crf),
        "-pix_fmt", "yuv420p",
        "-color_primaries", "bt709",
        "-color_trc", "bt709",
        "-colorspace", "bt709",
    ])
    if info.has_audio:
        cmd.extend(["-map", "0:a:0?", "-c:a", "aac", "-b:a", audio_bitrate])
    else:
        cmd.append("-an")
    cmd.extend(["-movflags", "+faststart", str(output_path)])
    return cmd


def _run_ffmpeg_with_tonemap_fallback(
    cmd_builder,
    *,
    info: VideoTechnicalInfo,
    timeout_seconds: int,
) -> None:
    cmd = cmd_builder(use_tonemap=True)
    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_seconds,
        )
    except subprocess.TimeoutExpired as exc:
        raise MaterialFilterFileError("ffmpeg_timeout", "视频转码超时", 504) from exc
    if proc.returncode == 0:
        return
    if info.is_hdr:
        # Some videos advertise HDR transfer without valid zscale color matrices; retry SDR fallback.
        fallback_cmd = cmd_builder(use_tonemap=False)
        try:
            proc2 = subprocess.run(
                fallback_cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise MaterialFilterFileError("ffmpeg_timeout", "视频转码超时", 504) from exc
        if proc2.returncode == 0:
            return
        raise MaterialFilterFileError("ffmpeg_failed", f"视频转码失败：{proc2.stderr.strip()[-400:]}", 500)
    raise MaterialFilterFileError("ffmpeg_failed", f"视频转码失败：{proc.stderr.strip()[-400:]}", 500)


def _run_proxy_ffmpeg(
    cmd_builder,
    *,
    output_path: Path,
    info: VideoTechnicalInfo,
    hw_encoder: str | None,
    timeout_seconds: int,
) -> str:
    """Run proxy transcode with probed HW encoder and automatic ``libx264`` + tonemap fallback."""
    primary = probe_proxy_video_encoder(hw_encoder)
    if info.is_hdr:
        attempts = (
            [(primary, True), ("libx264", True), (primary, False), ("libx264", False)]
            if primary != "libx264"
            else [("libx264", True), ("libx264", False)]
        )
    else:
        attempts = [(primary, False), ("libx264", False)] if primary != "libx264" else [("libx264", False)]

    last_stderr = ""
    for encoder, use_tm in attempts:
        if os.path.exists(files.long_path(output_path)):
            try:
                os.unlink(files.long_path(output_path))
            except OSError:
                pass
        cmd = cmd_builder(video_encoder=encoder, use_tonemap=use_tm)
        try:
            proc = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
        except subprocess.TimeoutExpired as exc:
            raise MaterialFilterFileError("ffmpeg_timeout", "视频转码超时", 504) from exc
        if proc.returncode == 0 and output_path.is_file() and output_path.stat().st_size > 0:
            return encoder
        last_stderr = proc.stderr.strip()[-400:]
        if encoder != "libx264":
            logger.warning(
                "Hardware proxy encoder %s failed (use_tonemap=%s); falling back: %s",
                encoder,
                use_tm,
                last_stderr,
            )
    raise MaterialFilterFileError("ffmpeg_failed", f"视频转码失败：{last_stderr}", 500)


def transcode_source_proxy(
    source_path: str | Path,
    output_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    max_short_side: int = 480,
    hw_encoder: str | None = None,
    timeout_seconds: int = 300,
) -> tuple[Path, str]:
    """Transcode a whole-video lightweight Web proxy MP4 onto local storage."""
    target = Path(output_path)
    dest_dir = files.ensure_local_directory(target.parent)
    resolved_target = dest_dir / target.name
    temp = dest_dir / f".{uuid.uuid4().hex[:12]}.mp4"
    try:
        used_encoder = _run_proxy_ffmpeg(
            lambda video_encoder, use_tonemap: build_proxy_command(
                source_path,
                temp,
                info,
                max_short_side=max_short_side,
                use_tonemap=use_tonemap,
                video_encoder=video_encoder,
            ),
            output_path=temp,
            info=info,
            hw_encoder=hw_encoder,
            timeout_seconds=timeout_seconds,
        )
        os.replace(files.long_path(temp), files.long_path(resolved_target))
    finally:
        if os.path.exists(files.long_path(temp)):
            try:
                os.unlink(files.long_path(temp))
            except OSError:
                pass
    return resolved_target, used_encoder


def transcode_proxy_clip(
    source_path: str | Path,
    directory: str | Path,
    clip_id: str,
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    source_proxy_path: str | Path | None = None,
    hw_encoder: str | None = None,
    timeout_seconds: int = 300,
) -> str:
    proxies_dir = files.ensure_local_directory(Path(directory) / "proxies")
    name = f"{files.sanitize_output_stem(clip_id, fallback='clip', max_length=60)}.mp4"
    target = proxies_dir / name
    temp = proxies_dir / f".{uuid.uuid4().hex}.mp4"
    try:
        local_proxy = Path(source_proxy_path) if source_proxy_path else None
        sliced_ok = False
        if local_proxy is not None and local_proxy.is_file() and local_proxy.stat().st_size > 0:
            slice_cmd = build_proxy_slice_command(
                local_proxy,
                temp,
                info,
                start_sec=start_sec,
                end_sec=end_sec,
                video_encoder="libx264",
            )
            try:
                proc = subprocess.run(
                    slice_cmd,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_seconds,
                )
                if proc.returncode == 0 and temp.is_file() and temp.stat().st_size > 0:
                    sliced_ok = True
                else:
                    logger.warning(
                        "Local source proxy slice failed for %s; falling back to source: %s",
                        local_proxy,
                        proc.stderr.strip()[-200:],
                    )
            except subprocess.TimeoutExpired as exc:
                raise MaterialFilterFileError("ffmpeg_timeout", "视频转码超时", 504) from exc

        if not sliced_ok:
            _run_proxy_ffmpeg(
                lambda video_encoder, use_tonemap: build_proxy_command(
                    source_path,
                    temp,
                    info,
                    start_sec=start_sec,
                    end_sec=end_sec,
                    use_tonemap=use_tonemap,
                    video_encoder=video_encoder,
                ),
                output_path=temp,
                info=info,
                hw_encoder=hw_encoder,
                timeout_seconds=timeout_seconds,
            )
        os.replace(files.long_path(temp), files.long_path(target))
    finally:
        if os.path.exists(files.long_path(temp)):
            try:
                os.unlink(files.long_path(temp))
            except OSError:
                pass
    return f"proxies/{name}"


def technical_info_from_dict(raw: dict[str, Any]) -> VideoTechnicalInfo:
    """Reconstruct ``VideoTechnicalInfo`` from a persisted ``tech_info`` dict."""
    w = int(raw.get("width") or 0)
    h = int(raw.get("height") or 0)
    return VideoTechnicalInfo(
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
        orientation=str(raw.get("orientation") or "landscape"),
        aspect_ratio=str(raw.get("aspect_ratio") or "16:9"),
        fps=float(raw.get("fps") or 0.0),
        fps_str=str(raw.get("fps_str") or ""),
        has_audio=bool(raw.get("has_audio", True)),
        audio_codec=str(raw.get("audio_codec") or ""),
    )


def transcode_hd_clip(
    source_path: str | Path,
    output_dir: str | Path,
    file_name: str,
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    quality: str = "original",
    timeout_seconds: int = 300,
) -> Path:
    dest_dir = files.ensure_local_directory(output_dir)
    target = dest_dir / file_name
    temp = dest_dir / f".{uuid.uuid4().hex}.mp4"
    try:
        _run_ffmpeg_with_tonemap_fallback(
            lambda use_tonemap: build_hd_export_command(
                source_path,
                temp,
                info,
                start_sec=start_sec,
                end_sec=end_sec,
                quality=quality,
                use_tonemap=use_tonemap,
            ),
            info=info,
            timeout_seconds=timeout_seconds,
        )
        os.replace(files.long_path(temp), files.long_path(target))
    finally:
        if os.path.exists(files.long_path(temp)):
            try:
                os.unlink(files.long_path(temp))
            except OSError:
                pass
    return target


def export_video_clip(
    source_path: str | Path,
    output_dir: str | Path,
    file_name: str,
    info: VideoTechnicalInfo | None = None,
    *,
    start_sec: float,
    end_sec: float,
    quality: str = "original",
    temp_dir: str | Path | None = None,
    stage_source_locally: bool | None = None,
    max_source_bytes: int = 0,
    timeout_seconds: int = 300,
) -> tuple[Path, str, VideoTechnicalInfo]:
    """Export one clip from local or SMB source, staging remote files in 4MB chunks first."""
    src = Path(source_path)
    should_stage = bool(stage_source_locally) if stage_source_locally is not None else is_remote_source_path(src)
    staged_path: Path | None = None
    auto_temp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if should_stage:
            if temp_dir is not None:
                stage_root = files.ensure_local_directory(temp_dir)
            else:
                auto_temp_ctx = tempfile.TemporaryDirectory(prefix="vstage_")
                stage_root = Path(auto_temp_ctx.name)
            suffix = src.suffix.lower() if src.suffix else ".mp4"
            staged_path, _, _, _ = copy_source_to_local_temp(
                src,
                stage_root,
                temp_name=f"{uuid.uuid4().hex[:12]}{suffix}",
                compute_sha256=False,
                max_bytes=max_source_bytes,
                chunk_size=_SHA_CHUNK,
            )
            working_path: Path = staged_path
        else:
            working_path = src

        resolved_info = info if info is not None else probe_video(working_path)
        resolved_quality = normalize_video_export_quality(quality)
        mode = determine_export_mode(
            resolved_info,
            start_sec=start_sec,
            end_sec=end_sec,
            quality=resolved_quality,
        )
        exported_path = transcode_hd_clip(
            working_path,
            output_dir,
            file_name,
            resolved_info,
            start_sec=start_sec,
            end_sec=end_sec,
            quality=resolved_quality,
            timeout_seconds=timeout_seconds,
        )
        return exported_path, mode, resolved_info
    finally:
        if staged_path is not None and os.path.exists(files.long_path(staged_path)):
            try:
                os.unlink(files.long_path(staged_path))
            except OSError:
                pass
        if auto_temp_ctx is not None:
            auto_temp_ctx.cleanup()


def write_thumbnail_jpeg(
    directory: str | Path,
    clip_id: str,
    jpeg_bytes: bytes,
    *,
    max_side: int = 640,
) -> str:
    thumbs_dir = files.ensure_local_directory(Path(directory) / "thumbnails")
    resized = files.build_preview_jpeg(jpeg_bytes, max_side=max_side)
    name = f"{files.sanitize_output_stem(clip_id, fallback='thumb', max_length=60)}.jpg"
    files._atomic_write(thumbs_dir, name, resized)
    return f"thumbnails/{name}"


def extract_single_frame_jpeg(
    source_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    timestamp_sec: float,
    max_side: int = 768,
    timeout_seconds: int = 45,
) -> bytes:
    """Extract one rotated, HDR->SDR tonemapped JPEG frame at ``timestamp_sec``."""
    t = max(0.0, min(float(timestamp_sec), max(0.0, info.duration_sec - 0.05)))
    w, h = compute_proxy_target_size(info.width, info.height, max_short_side=min(max_side, min(info.width, info.height) or max_side))
    if max(w, h) > max_side:
        ratio = max_side / float(max(w, h))
        w, h = _even(round(w * ratio)), _even(round(h * ratio))

    def _cmd(use_tonemap: bool) -> list[str]:
        parts = build_hdr_tonemap_filters(info) if use_tonemap else []
        parts.append(f"scale={w}:{h}")
        parts.append("setsar=1")
        cmd = ["ffmpeg", "-y"]
        if t > 0:
            cmd.extend(["-ss", f"{t:.3f}"])
        cmd.extend(["-i", str(source_path), "-frames:v", "1", "-vf", ",".join(parts), "-f", "image2pipe", "-vcodec", "mjpeg", "-q:v", "3", "pipe:1"])
        return cmd

    for use_tm in ([True, False] if info.is_hdr else [False]):
        proc = subprocess.run(_cmd(use_tm), capture_output=True, timeout=timeout_seconds)
        if proc.returncode == 0 and proc.stdout:
            return proc.stdout
    raise MaterialFilterFileError("frame_extract_failed", "提取视频代表帧失败", 500)


def _parse_audio_stats(stderr: str, *, has_audio: bool, duration_sec: float) -> AudioStats:
    if not has_audio:
        return AudioStats(
            has_audio=False,
            mean_volume_db=None,
            max_volume_db=None,
            silence_duration_sec=duration_sec,
            silence_ratio=1.0,
            suggested_audio_type="无声",
        )
    mean_match = _MEAN_VOLUME_RE.search(stderr)
    max_match = _MAX_VOLUME_RE.search(stderr)
    mean_db = float(mean_match.group(1)) if mean_match else None
    max_db = float(max_match.group(1)) if max_match else None

    silence_total = sum(float(m.group(1)) for m in _SILENCE_DUR_RE.finditer(stderr))
    # Handle trailing silence without silence_end if ffmpeg reports silence_start at end.
    starts = [float(m.group(1)) for m in _SILENCE_START_RE.finditer(stderr)]
    ends = [float(m.group(1)) for m in _SILENCE_END_RE.finditer(stderr)]
    if len(starts) > len(ends) and duration_sec > starts[-1]:
        silence_total += max(0.0, duration_sec - starts[-1])

    ratio = round(min(1.0, silence_total / max(0.1, duration_sec)), 3) if duration_sec > 0 else 0.0
    suggested: str | None = None
    if (max_db is not None and max_db < -50.0) or (mean_db is not None and mean_db < -55.0) or ratio >= 0.92:
        suggested = "无声"
    return AudioStats(
        has_audio=True,
        mean_volume_db=mean_db,
        max_volume_db=max_db,
        silence_duration_sec=round(silence_total, 3),
        silence_ratio=ratio,
        suggested_audio_type=suggested,
    )


def analyze_frame_bytes(
    jpeg_bytes: bytes,
    *,
    prev_gray: np.ndarray | None = None,
    prev_hist: np.ndarray | None = None,
) -> tuple[dict[str, Any], np.ndarray, np.ndarray]:
    """Compute lightweight OpenCV quality & scene-diff metrics on one frame."""
    arr = np.frombuffer(jpeg_bytes, dtype=np.uint8)
    bgr = cv2.imdecode(arr, cv2.IMREAD_COLOR)
    if bgr is None:
        return (
            {
                "mean_luma": 0.0,
                "p95_luma": 0.0,
                "overexposed_ratio": 0.0,
                "laplacian_var": 0.0,
                "motion_shift": 0.0,
                "hist_diff": 0.0,
                "bad_reasons": ("decode_failed",),
            },
            np.zeros((64, 64), dtype=np.float32),
            np.zeros((16, 16), dtype=np.float32),
        )
    small = cv2.resize(bgr, (256, 256), interpolation=cv2.INTER_AREA)
    gray = cv2.cvtColor(small, cv2.COLOR_BGR2GRAY)
    gray_f = gray.astype(np.float32)

    mean_luma = float(np.mean(gray_f))
    p95_luma = float(np.percentile(gray_f, 95))
    overexposed_ratio = float(np.mean(gray >= 248))
    laplacian_var = float(cv2.Laplacian(gray, cv2.CV_64F).var())

    hsv = cv2.cvtColor(small, cv2.COLOR_BGR2HSV)
    hist = cv2.calcHist([hsv], [0, 1], None, [16, 16], [0, 180, 0, 256])
    cv2.normalize(hist, hist)

    motion_shift = 0.0
    hist_diff = 0.0
    if prev_gray is not None and prev_gray.shape == gray_f.shape:
        shift, _ = cv2.phaseCorrelate(prev_gray, gray_f)
        motion_shift = float(math.hypot(shift[0], shift[1]))
    if prev_hist is not None and prev_hist.shape == hist.shape:
        hist_diff = float(cv2.compareHist(prev_hist, hist, cv2.HISTCMP_BHATTACHARYYA))

    reasons: list[str] = []
    if mean_luma < 14.0 or p95_luma < 24.0:
        reasons.append("black_or_dark")
    if mean_luma > 242.0 or overexposed_ratio > 0.85:
        reasons.append("overexposed")
    # Only mark severe defocus when there is midtone contrast range or extreme blur.
    if laplacian_var < 10.0 and mean_luma >= 14.0 and overexposed_ratio <= 0.85:
        reasons.append("severe_blur")

    return (
        {
            "mean_luma": round(mean_luma, 2),
            "p95_luma": round(p95_luma, 2),
            "overexposed_ratio": round(overexposed_ratio, 4),
            "laplacian_var": round(laplacian_var, 2),
            "motion_shift": round(motion_shift, 2),
            "hist_diff": round(hist_diff, 4),
            "bad_reasons": tuple(reasons),
        },
        gray_f,
        hist,
    )


def detect_bad_ranges_and_cuts(
    frames: list[SampledFrame],
    *,
    sample_interval_sec: float,
    duration_sec: float,
) -> tuple[list[dict[str, Any]], list[float]]:
    """Convert per-frame metrics into prefilter bad ranges + physical scene cuts."""
    if not frames:
        return [], []

    bad_flags: list[tuple[int, str]] = []
    scene_cuts: list[float] = []
    total = len(frames)

    for idx, frame in enumerate(frames):
        reasons = list(frame.bad_reasons)
        # Edge shake detection in the first 1.5s or last 1.5s of the video.
        at_edge = frame.timestamp_sec <= 1.5 or (duration_sec - frame.timestamp_sec) <= 1.5
        if at_edge and frame.motion_shift >= 38.0 and frame.laplacian_var < 35.0:
            reasons.append("edge_shake")
        if reasons:
            bad_flags.append((idx, reasons[0]))
        if idx > 0 and frame.hist_diff >= 0.42:
            scene_cuts.append(round(frame.timestamp_sec, 2))

    # Group adjacent bad indices into merged intervals.
    bad_ranges: list[dict[str, Any]] = []
    for idx, reason in bad_flags:
        start = max(0.0, frames[idx].timestamp_sec - sample_interval_sec * 0.5)
        end = min(duration_sec, frames[idx].timestamp_sec + sample_interval_sec * 0.5)
        if bad_ranges and start <= bad_ranges[-1]["end_sec"] + 0.15 and bad_ranges[-1]["reason"] == reason:
            bad_ranges[-1]["end_sec"] = round(max(bad_ranges[-1]["end_sec"], end), 2)
        else:
            bad_ranges.append(
                {
                    "start_sec": round(start, 2),
                    "end_sec": round(end, 2),
                    "rule_id": f"prefilter_{reason}",
                    "verdict": "fail",
                    "reason": _bad_reason_label(reason),
                }
            )
    return bad_ranges, scene_cuts


def _bad_reason_label(reason: str) -> str:
    return {
        "black_or_dark": "本地算法预过滤：黑屏或画面极暗",
        "overexposed": "本地算法预过滤：画面严重过曝",
        "severe_blur": "本地算法预过滤：严重虚焦模糊",
        "edge_shake": "本地算法预过滤：起幅/落幅剧烈抖动废帧",
        "decode_failed": "本地算法预过滤：帧解码异常",
    }.get(reason, "本地算法预过滤：废帧")


def default_sample_fps(duration_sec: float) -> float:
    """Return default prefilter sampling fps (1fps for <=90s, floor boost for <1.5s)."""
    duration = max(0.1, float(duration_sec))
    if duration < 1.5:
        # Ensure ultra-short clips yield at least 1-2 frames instead of sampling empty.
        return min(4.0, max(1.0, round(2.0 / duration, 4)))
    if duration <= 90.0:
        return 1.0
    return max(0.5, min(1.0, 90.0 / duration))


def run_local_prefilter(
    source_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    sample_fps: float | None = None,
    max_side: int = 768,
    timeout_seconds: int = 240,
) -> PrefilterAnalysis:
    """Single-pass read-only FFmpeg extraction of rotated+SDR frames and audio stats."""
    duration = max(0.1, info.duration_sec)
    if sample_fps is None:
        fps = default_sample_fps(duration)
    else:
        fps = max(0.25, float(sample_fps))

    interval = 1.0 / fps
    w, h = compute_proxy_target_size(info.width, info.height, max_short_side=min(max_side, min(info.width, info.height) or max_side))
    if max(w, h) > max_side:
        ratio = max_side / float(max(w, h))
        w, h = _even(round(w * ratio)), _even(round(h * ratio))

    with tempfile.TemporaryDirectory(prefix="vprefilter_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        pattern = str(tmp_path / "frame_%05d.jpg")

        def _extract(use_tonemap: bool) -> subprocess.CompletedProcess[str]:
            vf_parts = build_hdr_tonemap_filters(info) if use_tonemap else []
            vf_parts.extend([f"fps={fps:.4f}", f"scale={w}:{h}", "setsar=1"])
            cmd = [
                "ffmpeg", "-y", "-v", "info", "-i", str(source_path),
                "-map", "0:v:0", "-vf", ",".join(vf_parts), "-q:v", "4", pattern,
            ]
            if info.has_audio:
                cmd.extend(["-map", "0:a:0?", "-af", "volumedetect,silencedetect=n=-40dB:d=0.5", "-f", "null", "-"])
            return subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )

        proc = None
        for use_tm in ([True, False] if info.is_hdr else [False]):
            try:
                proc = _extract(use_tm)
            except subprocess.TimeoutExpired as exc:
                raise MaterialFilterFileError("ffmpeg_prefilter_timeout", "视频采样预处理超时", 504) from exc
            if proc.returncode == 0 and any(tmp_path.glob("frame_*.jpg")):
                break
        if proc is None or proc.returncode != 0:
            stderr_tail = (proc.stderr if proc else "").strip()[-400:]
            raise MaterialFilterFileError("ffmpeg_prefilter_failed", f"视频采样失败：{stderr_tail}", 500)

        audio_stats = _parse_audio_stats(proc.stderr or "", has_audio=info.has_audio, duration_sec=duration)
        frame_files = sorted(tmp_path.glob("frame_*.jpg"))
        sampled: list[SampledFrame] = []
        prev_gray = None
        prev_hist = None
        for index, fpath in enumerate(frame_files):
            raw_bytes = fpath.read_bytes()
            ts = round(min(duration, (index + 0.5) * interval), 2)
            metrics, prev_gray, prev_hist = analyze_frame_bytes(raw_bytes, prev_gray=prev_gray, prev_hist=prev_hist)
            sampled.append(
                SampledFrame(
                    timestamp_sec=ts,
                    jpeg_bytes=raw_bytes,
                    mean_luma=metrics["mean_luma"],
                    p95_luma=metrics["p95_luma"],
                    overexposed_ratio=metrics["overexposed_ratio"],
                    laplacian_var=metrics["laplacian_var"],
                    motion_shift=metrics["motion_shift"],
                    hist_diff=metrics["hist_diff"],
                    bad_reasons=metrics["bad_reasons"],
                )
            )
        if not sampled:
            # Fallback for odd container timestamps on ultra-short clips.
            fallback_times = [round(min(duration * 0.25, 0.2), 2)]
            if duration >= 0.6:
                fallback_times.append(round(max(0.1, duration * 0.75), 2))
            for ts in fallback_times:
                raw_bytes = extract_single_frame_jpeg(source_path, info, timestamp_sec=ts, max_side=max_side)
                metrics, prev_gray, prev_hist = analyze_frame_bytes(raw_bytes, prev_gray=prev_gray, prev_hist=prev_hist)
                sampled.append(
                    SampledFrame(
                        timestamp_sec=ts,
                        jpeg_bytes=raw_bytes,
                        mean_luma=metrics["mean_luma"],
                        p95_luma=metrics["p95_luma"],
                        overexposed_ratio=metrics["overexposed_ratio"],
                        laplacian_var=metrics["laplacian_var"],
                        motion_shift=metrics["motion_shift"],
                        hist_diff=metrics["hist_diff"],
                        bad_reasons=metrics["bad_reasons"],
                    )
                )

    bad_ranges, scene_cuts = detect_bad_ranges_and_cuts(
        sampled, sample_interval_sec=interval, duration_sec=duration
    )
    return PrefilterAnalysis(
        frames=sampled,
        bad_ranges=bad_ranges,
        scene_cuts=scene_cuts,
        audio_stats=audio_stats,
    )


def extract_dense_window_frames(
    source_path: str | Path,
    info: VideoTechnicalInfo,
    *,
    start_sec: float,
    end_sec: float,
    fps: float = 2.0,
    max_side: int = 768,
    timeout_seconds: int = 60,
) -> list[SampledFrame]:
    """On-demand 2fps dense sampling around a suspected dirty boundary."""
    start = max(0.0, float(start_sec))
    end = min(info.duration_sec, float(end_sec))
    if end - start < 0.4:
        return []
    duration = end - start
    interval = 1.0 / fps
    w, h = compute_proxy_target_size(info.width, info.height, max_short_side=min(max_side, min(info.width, info.height) or max_side))
    if max(w, h) > max_side:
        ratio = max_side / float(max(w, h))
        w, h = _even(round(w * ratio)), _even(round(h * ratio))

    with tempfile.TemporaryDirectory(prefix="vdense_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        pattern = str(tmp_path / "dense_%04d.jpg")
        pre_seek = max(0.0, start - 1.0)
        fine_seek = max(0.0, start - pre_seek)

        def _cmd(use_tm: bool) -> list[str]:
            vf_parts = build_hdr_tonemap_filters(info) if use_tm else []
            vf_parts.extend([f"fps={fps:.3f}", f"scale={w}:{h}", "setsar=1"])
            cmd = ["ffmpeg", "-y"]
            if pre_seek > 0:
                cmd.extend(["-ss", f"{pre_seek:.3f}"])
            cmd.extend(["-i", str(source_path)])
            if fine_seek > 0:
                cmd.extend(["-ss", f"{fine_seek:.3f}"])
            cmd.extend(["-t", f"{duration:.3f}", "-vf", ",".join(vf_parts), "-q:v", "4", pattern])
            return cmd

        for use_tm in ([True, False] if info.is_hdr else [False]):
            proc = subprocess.run(
                _cmd(use_tm),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_seconds,
            )
            if proc.returncode == 0 and any(tmp_path.glob("dense_*.jpg")):
                break
        frame_files = sorted(tmp_path.glob("dense_*.jpg"))
        result: list[SampledFrame] = []
        for idx, fpath in enumerate(frame_files):
            ts = round(min(end, start + (idx + 0.5) * interval), 2)
            raw = fpath.read_bytes()
            result.append(
                SampledFrame(
                    timestamp_sec=ts,
                    jpeg_bytes=raw,
                    mean_luma=0.0,
                    p95_luma=0.0,
                    overexposed_ratio=0.0,
                    laplacian_var=0.0,
                    motion_shift=0.0,
                    hist_diff=0.0,
                    bad_reasons=(),
                )
            )
        return result


def stamp_timestamp_jpeg(jpeg_bytes: bytes, timestamp_sec: float, *, max_side: int = 768) -> str:
    """Stamp clear MM:SS.s timestamp on a downscaled copy for the vision model (returns data URL)."""
    with Image.open(io.BytesIO(jpeg_bytes)) as opened:
        image = opened.convert("RGB")
        image.thumbnail((max_side, max_side), Image.Resampling.LANCZOS)
        draw = ImageDraw.Draw(image)
        mins = int(timestamp_sec // 60)
        secs = timestamp_sec - mins * 60
        label = f" {mins:02d}:{secs:04.1f}s "
        font = ImageFont.load_default()
        bbox = draw.textbbox((0, 0), label, font=font)
        tw = bbox[2] - bbox[0]
        th = bbox[3] - bbox[1]
        pad = 6
        draw.rectangle([8, 8, 8 + tw + pad * 2, 8 + th + pad * 2], fill=(16, 16, 16))
        draw.text((8 + pad, 8 + pad), label, fill=(255, 235, 120), font=font)
        buf = io.BytesIO()
        image.save(buf, format="JPEG", quality=82, optimize=True)
        return "data:image/jpeg;base64," + base64.b64encode(buf.getvalue()).decode("ascii")
