from __future__ import annotations

import hashlib
import subprocess
from pathlib import Path

import cv2
import numpy as np
import pytest

from app.services import video_probe


def test_parse_ffprobe_payload_handles_rotation_and_hdr():
    payload = {
        "format": {"duration": "115.770000"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "hevc",
                "pix_fmt": "yuv420p10le",
                "width": 1920,
                "height": 1080,
                "color_transfer": "arib-std-b67",
                "color_primaries": "bt2020",
                "color_space": "bt2020nc",
                "avg_frame_rate": "30/1",
                "side_data_list": [{"side_data_type": "Display Matrix", "rotation": -90}],
            },
            {"codec_type": "audio", "codec_name": "aac"},
        ],
    }
    info = video_probe.parse_ffprobe_payload(payload)
    assert info.width == 1080
    assert info.height == 1920
    assert info.raw_width == 1920
    assert info.raw_height == 1080
    assert info.rotation == -90
    assert info.orientation == "portrait"
    assert info.aspect_ratio == "9:16"
    assert info.is_hdr is True
    assert info.fps == 30.0
    assert info.has_audio is True


def test_parse_ffprobe_payload_handles_sony_4k_60fps_no_audio():
    payload = {
        "format": {"duration": "6.006"},
        "streams": [
            {
                "codec_type": "video",
                "codec_name": "h264",
                "pix_fmt": "yuv422p10le",
                "width": 3840,
                "height": 2160,
                "color_transfer": "bt709",
                "r_frame_rate": "60000/1001",
                "tags": {"rotate": "90"},
            }
        ],
    }
    info = video_probe.parse_ffprobe_payload(payload)
    assert info.width == 2160
    assert info.height == 3840
    assert info.orientation == "portrait"
    assert info.is_hdr is False
    assert info.fps == 59.94
    assert info.has_audio is False


def test_target_sizes_preserve_orientation_and_cap_at_1080p():
    assert video_probe.compute_hd_target_size(3840, 2160) == (1920, 1080)
    assert video_probe.compute_hd_target_size(2160, 3840) == (1080, 1920)
    assert video_probe.compute_hd_target_size(1280, 720) == (1280, 720)
    assert video_probe.compute_hd_target_size(2160, 2160) == (1080, 1080)
    assert video_probe.compute_export_target_size(3840, 2160, quality="original") == (3840, 2160)
    assert video_probe.compute_export_target_size(2160, 3840, quality="original") == (2160, 3840)
    assert video_probe.compute_export_target_size(3840, 2160, quality="1080p") == (1920, 1080)
    assert video_probe.compute_export_target_size(2160, 3840, quality="1080p") == (1080, 1920)
    assert video_probe.compute_proxy_target_size(3840, 2160, max_short_side=480) == (854, 480)
    assert video_probe.compute_proxy_target_size(2160, 3840, max_short_side=480) == (480, 854)


def test_build_hd_export_command_includes_hdr_tonemap_yuv420p_aac_and_no_copy():
    info = video_probe.VideoTechnicalInfo(
        duration_sec=20.0,
        codec_name="hevc",
        pix_fmt="yuv420p10le",
        color_transfer="arib-std-b67",
        color_primaries="",
        color_space="",
        is_hdr=True,
        raw_width=3840,
        raw_height=2160,
        rotation=90,
        width=2160,
        height=3840,
        orientation="portrait",
        aspect_ratio="9:16",
        fps=59.94,
        fps_str="60000/1001",
        has_audio=True,
        audio_codec="pcm_s16be",
    )
    cmd = video_probe.build_hd_export_command("in.mp4", "out.mp4", info, start_sec=2.5, end_sec=8.0)
    joined = " ".join(cmd)
    assert "-c copy" not in joined
    assert "-c:v copy" not in joined
    assert "libx264" in cmd
    assert cmd[cmd.index("-preset") + 1] == "medium"
    assert cmd[cmd.index("-crf") + 1] == "15"
    assert "yuv420p" in cmd
    assert cmd[cmd.index("-color_primaries") + 1] == "bt709"
    assert cmd[cmd.index("-color_trc") + 1] == "bt709"
    assert cmd[cmd.index("-colorspace") + 1] == "bt709"
    assert "aac" in cmd
    assert cmd[cmd.index("-b:a") + 1] == "320k"
    assert "+faststart" in cmd
    vf = cmd[cmd.index("-vf") + 1]
    assert "tonemap=tonemap=hable" in vf
    assert "scale=2160:3840" in vf

    cmd_1080 = video_probe.build_hd_export_command(
        "in.mp4", "out.mp4", info, start_sec=2.5, end_sec=8.0, quality="1080p"
    )
    assert cmd_1080[cmd_1080.index("-preset") + 1] == "fast"
    assert cmd_1080[cmd_1080.index("-crf") + 1] == "19"
    assert cmd_1080[cmd_1080.index("-b:a") + 1] == "192k"
    assert "scale=1080:1920" in cmd_1080[cmd_1080.index("-vf") + 1]

    no_audio_info = video_probe.VideoTechnicalInfo(**{**info.__dict__, "has_audio": False, "is_hdr": False})
    cmd2 = video_probe.build_hd_export_command("in.mp4", "out.mp4", no_audio_info, start_sec=0.0, end_sec=3.0)
    assert "-an" in cmd2
    assert "tonemap" not in cmd2[cmd2.index("-vf") + 1]
    assert "scale=2160:3840" in cmd2[cmd2.index("-vf") + 1]


def test_build_hd_export_command_three_tier_paths_and_1080p_compat():
    compatible_4k = video_probe.VideoTechnicalInfo(
        duration_sec=6.006,
        codec_name="h264",
        pix_fmt="yuv420p",
        color_transfer="bt709",
        color_primaries="bt709",
        color_space="bt709",
        is_hdr=False,
        raw_width=3840,
        raw_height=2160,
        rotation=0,
        width=3840,
        height=2160,
        orientation="landscape",
        aspect_ratio="16:9",
        fps=59.94,
        fps_str="60000/1001",
        has_audio=True,
        audio_codec="aac",
    )
    assert video_probe.can_copy_video_stream(compatible_4k) is True

    # Path A: untrimmed h264 yuv420p rot=0 + aac -> full stream copy
    assert video_probe.determine_export_mode(compatible_4k, start_sec=0.0, end_sec=6.006) == "stream_copy"
    cmd_a = video_probe.build_hd_export_command("in.mp4", "out.mp4", compatible_4k, start_sec=0.0, end_sec=6.0)
    assert "-c" in cmd_a and cmd_a[cmd_a.index("-c") + 1] == "copy"
    assert "-map" in cmd_a and "0:a:0?" in cmd_a
    assert "-vf" not in cmd_a
    assert "+faststart" in cmd_a

    # Path A without audio
    silent_4k = video_probe.VideoTechnicalInfo(**{**compatible_4k.__dict__, "has_audio": False, "audio_codec": ""})
    cmd_a_silent = video_probe.build_hd_export_command("in.mp4", "out.mp4", silent_4k, start_sec=0.0, end_sec=6.006)
    assert cmd_a_silent[cmd_a_silent.index("-c") + 1] == "copy"
    assert "0:a:0?" not in cmd_a_silent

    # Path B: untrimmed h264 yuv420p rot=0 + pcm_s16be -> video copy + aac 320k
    sony_pcm_4k = video_probe.VideoTechnicalInfo(**{**compatible_4k.__dict__, "audio_codec": "pcm_s16be"})
    assert video_probe.determine_export_mode(sony_pcm_4k, start_sec=0.0, end_sec=6.006) == "video_copy_audio_aac"
    cmd_b = video_probe.build_hd_export_command("in.mp4", "out.mp4", sony_pcm_4k, start_sec=0.0, end_sec=6.0)
    assert cmd_b[cmd_b.index("-c:v") + 1] == "copy"
    assert cmd_b[cmd_b.index("-c:a") + 1] == "aac"
    assert cmd_b[cmd_b.index("-b:a") + 1] == "320k"
    assert "-vf" not in cmd_b
    assert "+faststart" in cmd_b

    # Path C: trimmed clip -> master_reencode preserving native 4K resolution & CRF 15 + bt709
    assert video_probe.determine_export_mode(sony_pcm_4k, start_sec=0.5, end_sec=4.5) == "master_reencode"
    cmd_c_trim = video_probe.build_hd_export_command("in.mp4", "out.mp4", sony_pcm_4k, start_sec=0.5, end_sec=4.5)
    assert cmd_c_trim[cmd_c_trim.index("-c:v") + 1] == "libx264"
    assert cmd_c_trim[cmd_c_trim.index("-crf") + 1] == "15"
    assert "scale=3840:2160" in cmd_c_trim[cmd_c_trim.index("-vf") + 1]
    assert "-r" not in cmd_c_trim

    # Path C: rotated or 10-bit 4:2:2 even if untrimmed
    rot_4k = video_probe.VideoTechnicalInfo(
        **{**sony_pcm_4k.__dict__, "rotation": 90, "width": 2160, "height": 3840, "orientation": "portrait"}
    )
    assert video_probe.can_copy_video_stream(rot_4k) is False
    assert video_probe.determine_export_mode(rot_4k, start_sec=0.0, end_sec=6.006) == "master_reencode"
    cmd_c_rot = video_probe.build_hd_export_command("in.mp4", "out.mp4", rot_4k, start_sec=0.0, end_sec=6.006)
    assert "scale=2160:3840" in cmd_c_rot[cmd_c_rot.index("-vf") + 1]

    tenbit_4k = video_probe.VideoTechnicalInfo(**{**compatible_4k.__dict__, "pix_fmt": "yuv422p10le"})
    assert video_probe.can_copy_video_stream(tenbit_4k) is False
    assert video_probe.determine_export_mode(tenbit_4k, start_sec=0.0, end_sec=6.006) == "master_reencode"

    # 1080p compatibility mode: downscales 4K to 1920x1080 instead of stream copy
    assert video_probe.determine_export_mode(compatible_4k, start_sec=0.0, end_sec=6.006, quality="1080p") == "master_reencode"
    cmd_1080 = video_probe.build_hd_export_command(
        "in.mp4", "out.mp4", compatible_4k, start_sec=0.0, end_sec=6.006, quality="1080p"
    )
    assert "scale=1920:1080" in cmd_1080[cmd_1080.index("-vf") + 1]
    assert cmd_1080[cmd_1080.index("-crf") + 1] == "19"


def test_transcode_hd_clip_executes_three_export_paths(tmp_path: Path):
    # Path A: stream_copy
    src_a = tmp_path / "src_aac.mp4"
    proc_a = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2.0:size=640x360:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src_a),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc_a.returncode == 0, proc_a.stderr
    info_a = video_probe.probe_video(src_a)
    out_a = video_probe.transcode_hd_clip(
        src_a, tmp_path / "out", "path_a.mp4", info_a, start_sec=0.0, end_sec=info_a.duration_sec
    )
    probe_a = video_probe.probe_video(out_a)
    assert (probe_a.width, probe_a.height) == (640, 360)
    assert probe_a.codec_name == "h264"
    assert probe_a.audio_codec == "aac"

    # Path B: video_copy_audio_aac (pcm_s16be in .mov)
    src_b = tmp_path / "src_pcm.mov"
    proc_b = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2.0:size=640x360:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.0",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "pcm_s16be", "-shortest", str(src_b),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc_b.returncode == 0, proc_b.stderr
    info_b = video_probe.probe_video(src_b)
    assert info_b.audio_codec == "pcm_s16be"
    out_b = video_probe.transcode_hd_clip(
        src_b, tmp_path / "out", "path_b.mp4", info_b, start_sec=0.0, end_sec=info_b.duration_sec
    )
    probe_b = video_probe.probe_video(out_b)
    assert (probe_b.width, probe_b.height) == (640, 360)
    assert probe_b.codec_name == "h264"
    assert probe_b.audio_codec == "aac"

    # Path C: master_reencode with rotation=90 + trim
    src_c_raw = tmp_path / "src_rot_raw.mp4"
    src_c = tmp_path / "src_rot.mp4"
    proc_c_raw = subprocess.run(
        [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", "testsrc=duration=2.5:size=640x360:rate=24",
            "-f", "lavfi", "-i", "sine=frequency=440:duration=2.5",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest", str(src_c_raw),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc_c_raw.returncode == 0, proc_c_raw.stderr
    proc_c = subprocess.run(
        [
            "ffmpeg", "-y", "-display_rotation:v:0", "90",
            "-i", str(src_c_raw), "-c", "copy", str(src_c),
        ],
        capture_output=True, text=True, timeout=30,
    )
    assert proc_c.returncode == 0, proc_c.stderr
    info_c = video_probe.probe_video(src_c)
    assert info_c.rotation == 90
    assert (info_c.width, info_c.height) == (360, 640)
    out_c = video_probe.transcode_hd_clip(
        src_c, tmp_path / "out", "path_c.mp4", info_c, start_sec=0.4, end_sec=1.6
    )
    probe_c = video_probe.probe_video(out_c)
    assert (probe_c.width, probe_c.height) == (360, 640)
    assert probe_c.rotation == 0
    assert probe_c.codec_name == "h264"
    assert probe_c.pix_fmt == "yuv420p"
    assert probe_c.color_primaries == "bt709"
    assert probe_c.color_transfer == "bt709"
    assert probe_c.color_space == "bt709"
    assert probe_c.audio_codec == "aac"


def test_settings_video_export_quality_defaults_to_original_and_allows_1080p(monkeypatch):
    from app.config import Settings

    monkeypatch.delenv("VIDEO_EXPORT_QUALITY", raising=False)
    assert Settings(_env_file=None).video_export_quality == "original"
    assert video_probe.normalize_video_export_quality(None) == "original"
    monkeypatch.setenv("VIDEO_EXPORT_QUALITY", "1080p")
    assert Settings(_env_file=None).video_export_quality == "1080p"
    assert video_probe.normalize_video_export_quality(None) == "1080p"


def test_scan_video_source_handles_special_chars_and_subpath_filter(tmp_path: Path):
    sub1 = tmp_path / "菜品\uf022后厨 环境"
    sub2 = tmp_path / "other"
    sub1.mkdir()
    sub2.mkdir()
    (sub1 / "clip1.MP4").write_bytes(b"v1")
    (sub1 / "clip2.mov").write_bytes(b"v2")
    (sub1 / "sidecar.XML").write_bytes(b"xml")
    (sub1 / ".hidden.mp4").write_bytes(b"hid")
    (sub2 / "clip3.mkv").write_bytes(b"v3")

    all_entries = video_probe.scan_video_source(tmp_path, recursive=True)
    assert [e.name for e in all_entries] == ["clip3.mkv", "clip1.MP4", "clip2.mov"]

    filtered = video_probe.scan_video_source(tmp_path, recursive=True, subpath_filter="菜品\uf022后厨 环境")
    assert [e.name for e in filtered] == ["clip1.MP4", "clip2.mov"]


def test_fast_hash_and_streaming_sha_detect_middle_change(tmp_path: Path):
    p1 = tmp_path / "a.mp4"
    p2 = tmp_path / "b.mp4"
    payload = b"HEAD" * 30000 + b"MID1" * 30000 + b"TAIL" * 30000
    payload2 = b"HEAD" * 30000 + b"MID2" * 30000 + b"TAIL" * 30000
    p1.write_bytes(payload)
    p2.write_bytes(payload2)

    assert video_probe.compute_fast_hash(p1) != video_probe.compute_fast_hash(p2)
    sha1, _, _ = video_probe.compute_sha256_streaming(p1)
    sha2, _, _ = video_probe.compute_sha256_streaming(p2)
    assert sha1 == hashlib.sha256(payload).hexdigest()
    assert sha1 != sha2


def test_analyze_frame_bytes_detects_black_overexposed_and_scene_cut():
    def _jpg(img: np.ndarray) -> bytes:
        ok, buf = cv2.imencode(".jpg", img)
        assert ok
        return buf.tobytes()

    black = _jpg(np.zeros((128, 128, 3), dtype=np.uint8))
    white = _jpg(np.full((128, 128, 3), 255, dtype=np.uint8))
    rich_a = np.zeros((128, 128, 3), dtype=np.uint8)
    rich_a[:, :, 2] = 200
    cv2.rectangle(rich_a, (20, 20), (100, 100), (40, 220, 40), 3)
    rich_b = np.zeros((128, 128, 3), dtype=np.uint8)
    rich_b[:, :, 0] = 220
    cv2.circle(rich_b, (64, 64), 40, (240, 240, 20), -1)

    m1, g1, h1 = video_probe.analyze_frame_bytes(black)
    assert "black_or_dark" in m1["bad_reasons"]
    m2, g2, h2 = video_probe.analyze_frame_bytes(white, prev_gray=g1, prev_hist=h1)
    assert "overexposed" in m2["bad_reasons"]
    m3, g3, h3 = video_probe.analyze_frame_bytes(_jpg(rich_a), prev_gray=g2, prev_hist=h2)
    assert not m3["bad_reasons"]
    m4, _, _ = video_probe.analyze_frame_bytes(_jpg(rich_b), prev_gray=g3, prev_hist=h3)
    assert m4["hist_diff"] > 0.4


def _make_sample_mp4(path: Path, *, duration: float, width: int = 320, height: int = 240) -> None:
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={width}x{height}:rate=24",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


def test_default_sample_fps_uses_1fps_for_short_and_medium_and_floor_for_ultra_short():
    assert video_probe.default_sample_fps(6.0) == 1.0
    assert video_probe.default_sample_fps(15.0) == 1.0
    assert video_probe.default_sample_fps(90.0) == 1.0
    assert video_probe.default_sample_fps(120.0) == pytest.approx(0.75)
    assert video_probe.default_sample_fps(300.0) == 0.5
    assert video_probe.default_sample_fps(0.8) > 1.0
    assert video_probe.default_sample_fps(1.2) > 1.0


def test_run_local_prefilter_samples_1fps_for_6s_and_keeps_frames_for_ultrashort(tmp_path: Path):
    short_6s = tmp_path / "short_6s.mp4"
    _make_sample_mp4(short_6s, duration=6.0)
    info_6s = video_probe.probe_video(short_6s)
    res_6s = video_probe.run_local_prefilter(short_6s, info_6s)
    assert len(res_6s.frames) == 6
    assert [f.timestamp_sec for f in res_6s.frames] == [0.5, 1.5, 2.5, 3.5, 4.5, 5.5]

    ultra_short = tmp_path / "ultra_08s.mp4"
    _make_sample_mp4(ultra_short, duration=0.8)
    info_us = video_probe.probe_video(ultra_short)
    res_us = video_probe.run_local_prefilter(ultra_short, info_us)
    assert 1 <= len(res_us.frames) <= 2


def test_probe_proxy_video_encoder_caches_and_respects_preference(monkeypatch, tmp_path: Path):
    video_probe.clear_proxy_encoder_cache()
    probe_calls: list[str] = []

    def _fake_probe(enc: str, *, timeout_seconds: int = 10) -> bool:
        probe_calls.append(enc)
        return enc == "h264_nvenc"

    monkeypatch.setattr(video_probe, "_probe_single_hw_encoder", _fake_probe)

    assert video_probe.probe_proxy_video_encoder("auto") == "h264_nvenc"
    assert probe_calls == ["h264_qsv", "h264_nvenc"]

    # Second call hits cache without probing again.
    assert video_probe.probe_proxy_video_encoder("auto") == "h264_nvenc"
    assert probe_calls == ["h264_qsv", "h264_nvenc"]

    # Explicit "off" skips probing and selects libx264.
    assert video_probe.probe_proxy_video_encoder("off") == "libx264"
    assert probe_calls == ["h264_qsv", "h264_nvenc"]

    # Explicit "qsv" fails probe and falls back to libx264.
    assert video_probe.probe_proxy_video_encoder("qsv") == "libx264"
    assert probe_calls == ["h264_qsv", "h264_nvenc", "h264_qsv"]

    # Env var controls default when preference=None.
    video_probe.clear_proxy_encoder_cache()
    monkeypatch.setenv("VIDEO_PROXY_HW_ENCODER", "off")
    assert video_probe.probe_proxy_video_encoder(None) == "libx264"


def test_transcode_source_proxy_falls_back_to_libx264_when_hw_encoder_fails(monkeypatch, tmp_path: Path):
    src = tmp_path / "src.mp4"
    _make_sample_mp4(src, duration=2.0, width=640, height=360)
    info = video_probe.probe_video(src)

    video_probe.clear_proxy_encoder_cache()
    monkeypatch.setattr(video_probe, "probe_proxy_video_encoder", lambda *a, **kw: "h264_qsv")

    real_run = subprocess.run
    seen_encoders: list[str] = []

    def _fake_run(cmd, *args, **kwargs):
        if isinstance(cmd, list) and "-c:v" in cmd:
            enc = cmd[cmd.index("-c:v") + 1]
            seen_encoders.append(enc)
            if enc == "h264_qsv":
                return subprocess.CompletedProcess(cmd, 1, stdout="", stderr="simulated qsv failure")
        return real_run(cmd, *args, **kwargs)

    monkeypatch.setattr(video_probe.subprocess, "run", _fake_run)

    out = tmp_path / "proxy_out.mp4"
    res_path, used_enc = video_probe.transcode_source_proxy(src, out, info)
    assert res_path == out
    assert used_enc == "libx264"
    assert seen_encoders == ["h264_qsv", "libx264"]
    assert out.is_file() and out.stat().st_size > 0
    out_info = video_probe.probe_video(out)
    assert out_info.codec_name == "h264"
    assert out_info.pix_fmt == "yuv420p"


def test_copy_source_to_local_temp_and_remote_detection(tmp_path: Path):
    assert video_probe.is_remote_source_path(r"\\192.168.11.5\movies\a.mp4") is True
    assert video_probe.is_remote_source_path(tmp_path / "a.mp4") is False

    src = tmp_path / "source.mp4"
    payload = b"VIDEO_DATA_" * 10000
    src.write_bytes(payload)
    dest, sha, sz, _ = video_probe.copy_source_to_local_temp(
        src,
        tmp_path / "stage",
        temp_name="staged.mp4",
        compute_sha256=True,
        chunk_size=65536,
    )
    assert dest.is_file()
    assert dest.read_bytes() == payload
    assert sz == len(payload)
    assert sha == hashlib.sha256(payload).hexdigest()
