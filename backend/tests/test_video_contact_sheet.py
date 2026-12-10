from __future__ import annotations

import io
from pathlib import Path

import numpy as np
from PIL import Image

from app.services import video_contact_sheet as vcs
from app.services import video_probe


def _sample_frame(ts: float, *, width: int = 640, height: int = 360, color: tuple[int, int, int] = (80, 120, 180)) -> video_probe.SampledFrame:
    arr = np.zeros((height, width, 3), dtype=np.uint8)
    arr[:, :] = color
    arr[40:120, 60:220] = (210, 90, 40)
    buf = io.BytesIO()
    Image.fromarray(arr).save(buf, format="JPEG", quality=85)
    return video_probe.SampledFrame(
        timestamp_sec=ts,
        jpeg_bytes=buf.getvalue(),
        mean_luma=110.0,
        p95_luma=200.0,
        overexposed_ratio=0.0,
        laplacian_var=120.0,
        motion_shift=1.0,
        hist_diff=0.05,
        bad_reasons=(),
    )


def _tech_info(*, width: int = 1920, height: int = 1080, orientation: str = "landscape") -> video_probe.VideoTechnicalInfo:
    return video_probe.VideoTechnicalInfo(
        duration_sec=24.0,
        codec_name="h264",
        pix_fmt="yuv420p",
        color_transfer="bt709",
        color_primaries="bt709",
        color_space="bt709",
        is_hdr=False,
        raw_width=width,
        raw_height=height,
        rotation=0,
        width=width,
        height=height,
        orientation=orientation,
        aspect_ratio="16:9" if orientation == "landscape" else "9:16",
        fps=30.0,
        fps_str="30/1",
        has_audio=True,
        audio_codec="aac",
    )


def _audio_stats(*, has_audio: bool = True) -> video_probe.AudioStats:
    return video_probe.AudioStats(
        has_audio=has_audio,
        mean_volume_db=-18.5 if has_audio else None,
        max_volume_db=-2.0 if has_audio else None,
        silence_duration_sec=1.2 if has_audio else 24.0,
        silence_ratio=0.05 if has_audio else 1.0,
        suggested_audio_type=None if has_audio else "无声",
    )


def test_build_contact_sheet_6_frames_uses_single_3x2_grid_and_stamps_timestamp():
    frames = [_sample_frame(0.5 + i) for i in range(6)]
    pages = vcs.build_window_contact_sheets(
        frames,
        file_name="川菜水煮鱼.mp4",
        window_start=0.0,
        window_end=6.0,
        info=_tech_info(width=1920, height=1080, orientation="landscape"),
        audio_stats=_audio_stats(has_audio=True),
    )
    assert len(pages) == 1
    page = pages[0]
    assert page.cols == 3
    assert page.rows == 2
    assert page.frame_count == 6
    assert page.timestamps_sec == [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]
    assert 1400 <= page.width <= 1500
    assert "川菜水煮鱼.mp4" in page.header_text
    assert "窗口 0.0s–6.0s" in page.header_text
    assert "6 帧" in page.header_text
    assert "横屏 1920x1080" in page.header_text

    with Image.open(io.BytesIO(page.jpeg_bytes)) as img:
        assert img.size == (page.width, page.height)
        # Verify yellow timestamp pixels exist in the top-left badge of the first cell.
        badge_crop = np.array(img.crop((10, vcs.HEADER_HEIGHT + 10, 140, vcs.HEADER_HEIGHT + 45)))
        yellow_mask = (badge_crop[:, :, 0] > 200) & (badge_crop[:, :, 1] > 190) & (badge_crop[:, :, 2] < 140)
        assert int(yellow_mask.sum()) > 20


def test_build_contact_sheet_splits_24_frames_into_ordered_pages_and_supports_3x4():
    frames = [_sample_frame(0.5 + i) for i in range(24)]
    pages_3x3 = vcs.build_window_contact_sheets(
        frames,
        file_name="long_take.mov",
        window_start=0.0,
        window_end=24.0,
        info=_tech_info(),
        audio_stats=_audio_stats(has_audio=False),
        cols=3,
        max_rows=3,
    )
    assert len(pages_3x3) == 3
    assert [(p.sheet_index, p.total_sheets, p.rows, p.frame_count) for p in pages_3x3] == [
        (1, 3, 3, 9),
        (2, 3, 3, 9),
        (3, 3, 2, 6),
    ]
    assert "无音轨" in pages_3x3[0].header_text
    assert "图 1/3" in pages_3x3[0].header_text
    assert "图 3/3" in pages_3x3[2].header_text

    pages_3x4 = vcs.build_window_contact_sheets(
        frames,
        file_name="long_take.mov",
        window_start=0.0,
        window_end=24.0,
        info=_tech_info(),
        audio_stats=_audio_stats(has_audio=True),
        cols=3,
        max_rows=4,
    )
    assert len(pages_3x4) == 2
    assert [(p.rows, p.frame_count) for p in pages_3x4] == [(4, 12), (4, 12)]


def test_write_window_contact_sheets_handles_portrait_and_writes_jpegs(tmp_path: Path):
    frames = [_sample_frame(0.5 + i, width=360, height=640) for i in range(4)]
    records = vcs.write_window_contact_sheets(
        tmp_path / "sheets",
        window_index=0,
        frames=frames,
        file_name="portrait.mp4",
        window_start=0.0,
        window_end=4.0,
        info=_tech_info(width=1080, height=1920, orientation="portrait"),
        audio_stats=_audio_stats(),
    )
    assert len(records) == 1
    rec = records[0]
    sheet_path = Path(rec["path"])
    assert sheet_path.is_file()
    assert sheet_path.name == "w00_s01.jpg"
    assert rec["rows"] == 2
    assert rec["height"] > rec["width"]
    assert "竖屏 1080x1920" in rec["header_text"]
