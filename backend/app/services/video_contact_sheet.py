"""Render readable timestamped contact sheet grids for offline/worker video inspection."""

from __future__ import annotations

import io
import math
from dataclasses import dataclass
from functools import lru_cache
from pathlib import Path
from typing import Any

from PIL import Image, ImageDraw, ImageFont, ImageOps

from app.services import material_filter_files as files
from app.services import video_probe

DEFAULT_COLS = 3
DEFAULT_MAX_ROWS = 3
DEFAULT_CELL_WIDTH = 480
DEFAULT_GAP = 4
DEFAULT_JPEG_QUALITY = 85
HEADER_HEIGHT = 46

_FONT_CANDIDATES = (
    r"C:\Windows\Fonts\msyhbd.ttc",
    r"C:\Windows\Fonts\msyh.ttc",
    r"C:\Windows\Fonts\simhei.ttf",
    r"C:\Windows\Fonts\Dengb.ttf",
    r"C:\Windows\Fonts\Deng.ttf",
    "/usr/share/fonts/opentype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/noto/NotoSansCJK-Bold.ttc",
    "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf",
)


@dataclass(frozen=True)
class ContactSheetPage:
    sheet_index: int
    total_sheets: int
    cols: int
    rows: int
    frame_count: int
    timestamps_sec: list[float]
    width: int
    height: int
    jpeg_bytes: bytes
    header_text: str


@lru_cache(maxsize=32)
def _load_font(size: int) -> ImageFont.FreeTypeFont | ImageFont.ImageFont:
    for candidate in _FONT_CANDIDATES:
        if Path(candidate).is_file():
            try:
                return ImageFont.truetype(candidate, size=size)
            except OSError:
                continue
    try:
        return ImageFont.load_default(size=size)
    except TypeError:
        return ImageFont.load_default()


def format_timestamp_label(timestamp_sec: float) -> str:
    ts = max(0.0, float(timestamp_sec))
    mins = int(ts // 60)
    secs = ts - mins * 60
    return f"{mins:02d}:{secs:04.1f}s"


def format_orientation_label(orientation: str) -> str:
    return {
        "landscape": "横屏",
        "portrait": "竖屏",
        "square": "方屏",
    }.get(str(orientation or "").strip().lower(), orientation or "横屏")


def format_audio_summary(audio_stats: video_probe.AudioStats) -> str:
    if not audio_stats.has_audio:
        return "无音轨"
    if audio_stats.suggested_audio_type == "无声":
        return "有音轨(近似静音)"
    mean_part = f"{audio_stats.mean_volume_db:.0f}dB" if audio_stats.mean_volume_db is not None else "有声"
    sil_pct = int(round(max(0.0, min(1.0, audio_stats.silence_ratio)) * 100))
    return f"有音轨({mean_part}, 静音{sil_pct}%)"


def _fit_header_text(
    draw: ImageDraw.ImageDraw,
    *,
    file_name: str,
    suffix_text: str,
    max_width: int,
) -> tuple[str, ImageFont.FreeTypeFont | ImageFont.ImageFont]:
    for font_size in (20, 18, 16, 14):
        font = _load_font(font_size)
        candidate = f"{file_name}{suffix_text}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return candidate, font

    font = _load_font(14)
    trimmed = file_name
    while len(trimmed) > 6:
        trimmed = trimmed[:-2]
        candidate = f"{trimmed}...{suffix_text}"
        bbox = draw.textbbox((0, 0), candidate, font=font)
        if (bbox[2] - bbox[0]) <= max_width:
            return candidate, font
    return f"{file_name[:12]}...{suffix_text}", font


def _resolve_cell_height(
    frames: list[video_probe.SampledFrame],
    info: video_probe.VideoTechnicalInfo,
    cell_width: int,
) -> int:
    frame_w = int(info.width or 0)
    frame_h = int(info.height or 0)
    if frame_w <= 0 or frame_h <= 0:
        with Image.open(io.BytesIO(frames[0].jpeg_bytes)) as opened:
            frame_w, frame_h = opened.size
    ratio = float(frame_h) / float(max(1, frame_w))
    raw_h = int(round(cell_width * ratio))
    return max(120, min(900, raw_h))


def build_window_contact_sheets(
    frames: list[video_probe.SampledFrame],
    *,
    file_name: str,
    window_start: float,
    window_end: float,
    info: video_probe.VideoTechnicalInfo,
    audio_stats: video_probe.AudioStats,
    cols: int = DEFAULT_COLS,
    max_rows: int = DEFAULT_MAX_ROWS,
    cell_width: int = DEFAULT_CELL_WIDTH,
    gap: int = DEFAULT_GAP,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> list[ContactSheetPage]:
    """Render one window's frames into one or more readable grid contact sheet JPEGs."""
    if not frames:
        raise ValueError("frames cannot be empty when building contact sheets")
    cols = max(1, int(cols))
    max_rows = max(1, int(max_rows))
    cell_width = max(160, int(cell_width))
    gap = max(0, int(gap))
    per_sheet = cols * max_rows

    cell_height = _resolve_cell_height(frames, info, cell_width)
    chunks = [frames[idx : idx + per_sheet] for idx in range(0, len(frames), per_sheet)]
    total_sheets = len(chunks)
    ts_font_size = max(16, min(22, round(cell_width / 24)))
    ts_font = _load_font(ts_font_size)

    orient_label = format_orientation_label(info.orientation)
    audio_label = format_audio_summary(audio_stats)
    dims_label = f"{info.width}x{info.height}" if info.width and info.height else "未知尺寸"

    pages: list[ContactSheetPage] = []
    for idx, chunk in enumerate(chunks):
        sheet_index = idx + 1
        actual_rows = math.ceil(len(chunk) / cols)
        canvas_w = cols * cell_width + (cols + 1) * gap
        canvas_h = HEADER_HEIGHT + actual_rows * cell_height + (actual_rows + 1) * gap

        canvas = Image.new("RGB", (canvas_w, canvas_h), (18, 18, 22))
        draw = ImageDraw.Draw(canvas)

        # Top title bar.
        draw.rectangle([0, 0, canvas_w, HEADER_HEIGHT], fill=(28, 30, 36))
        draw.line([(0, HEADER_HEIGHT - 1), (canvas_w, HEADER_HEIGHT - 1)], fill=(64, 68, 78), width=1)
        sheet_suffix = f" | 图 {sheet_index}/{total_sheets}" if total_sheets > 1 else ""
        suffix_text = (
            f" | 窗口 {window_start:.1f}s–{window_end:.1f}s | {len(frames)} 帧"
            f" | {orient_label} {dims_label} | {audio_label}{sheet_suffix}"
        )
        header_text, header_font = _fit_header_text(
            draw,
            file_name=file_name,
            suffix_text=suffix_text,
            max_width=max(120, canvas_w - 24),
        )
        hb = draw.textbbox((0, 0), header_text, font=header_font)
        text_h = hb[3] - hb[1]
        draw.text((12, max(6, (HEADER_HEIGHT - text_h) // 2 - hb[1])), header_text, fill=(244, 245, 247), font=header_font)

        for slot, frame in enumerate(chunk):
            row, col = divmod(slot, cols)
            x0 = gap + col * (cell_width + gap)
            y0 = HEADER_HEIGHT + gap + row * (cell_height + gap)
            draw.rectangle([x0, y0, x0 + cell_width - 1, y0 + cell_height - 1], fill=(10, 10, 12))

            with Image.open(io.BytesIO(frame.jpeg_bytes)) as opened:
                rgb = opened.convert("RGB")
                fitted = ImageOps.contain(rgb, (cell_width, cell_height), Image.Resampling.LANCZOS)
                paste_x = x0 + (cell_width - fitted.width) // 2
                paste_y = y0 + (cell_height - fitted.height) // 2
                canvas.paste(fitted, (paste_x, paste_y))

            ts_label = f" {format_timestamp_label(frame.timestamp_sec)} "
            tb = draw.textbbox((0, 0), ts_label, font=ts_font)
            tw = tb[2] - tb[0]
            th = tb[3] - tb[1]
            pad_x, pad_y = 6, 4
            bx0, by0 = x0 + 6, y0 + 6
            bx1 = bx0 + tw + pad_x * 2
            by1 = by0 + th + pad_y * 2
            draw.rectangle([bx0, by0, bx1, by1], fill=(14, 14, 14))
            draw.text((bx0 + pad_x, by0 + pad_y - tb[1]), ts_label, fill=(255, 235, 90), font=ts_font)

        buf = io.BytesIO()
        canvas.save(buf, format="JPEG", quality=jpeg_quality, optimize=True)
        pages.append(
            ContactSheetPage(
                sheet_index=sheet_index,
                total_sheets=total_sheets,
                cols=cols,
                rows=actual_rows,
                frame_count=len(chunk),
                timestamps_sec=[round(float(f.timestamp_sec), 2) for f in chunk],
                width=canvas_w,
                height=canvas_h,
                jpeg_bytes=buf.getvalue(),
                header_text=header_text,
            )
        )
    return pages


def write_window_contact_sheets(
    output_dir: str | Path,
    *,
    window_index: int,
    frames: list[video_probe.SampledFrame],
    file_name: str,
    window_start: float,
    window_end: float,
    info: video_probe.VideoTechnicalInfo,
    audio_stats: video_probe.AudioStats,
    cols: int = DEFAULT_COLS,
    max_rows: int = DEFAULT_MAX_ROWS,
    cell_width: int = DEFAULT_CELL_WIDTH,
    gap: int = DEFAULT_GAP,
    jpeg_quality: int = DEFAULT_JPEG_QUALITY,
) -> list[dict[str, Any]]:
    """Build and atomically write contact sheet JPEGs for one window to ``output_dir``."""
    target_dir = files.ensure_local_directory(output_dir)
    pages = build_window_contact_sheets(
        frames,
        file_name=file_name,
        window_start=window_start,
        window_end=window_end,
        info=info,
        audio_stats=audio_stats,
        cols=cols,
        max_rows=max_rows,
        cell_width=cell_width,
        gap=gap,
        jpeg_quality=jpeg_quality,
    )
    records: list[dict[str, Any]] = []
    for page in pages:
        filename = f"w{window_index:02d}_s{page.sheet_index:02d}.jpg"
        written_path = files._atomic_write(target_dir, filename, page.jpeg_bytes)
        records.append(
            {
                "sheet_index": page.sheet_index,
                "total_sheets": page.total_sheets,
                "path": str(written_path),
                "cols": page.cols,
                "rows": page.rows,
                "frame_count": page.frame_count,
                "timestamps_sec": page.timestamps_sec,
                "width": page.width,
                "height": page.height,
                "size_bytes": len(page.jpeg_bytes),
                "header_text": page.header_text,
            }
        )
    return records
