from __future__ import annotations

import csv
import io
import json
import subprocess
import time
from pathlib import Path

import mongomock
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.middleware import merchant_context_middleware
from app.routes import merchant_context, video_material_filters as routes
from app.services import maintenance
from app.services.material_filter_files import MaterialFilterFileError
from app.services.object_store import LocalObjectStore
from app.services.video_filters import VideoFilterError

ORIGIN = "http://127.0.0.1:5173"
WRITE_HEADERS = {"Origin": ORIGIN, "X-Media-Request": "1"}


def _make_test_mp4(path: Path, *, duration: float = 3.0, width: int = 320, height: int = 240, rotation: int = 0) -> None:
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={width}x{height}:rate=24",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        str(path),
    ]
    if rotation:
        cmd = [
            "ffmpeg", "-y",
            "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={width}x{height}:rate=24",
            "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
            "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
            "-c:a", "aac", "-shortest",
            "-metadata:s:v:0", f"rotate={rotation}",
            str(path),
        ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


class FakeVideoCoreAI:
    def __init__(self):
        self.calls = 0

    def chat_json_detail(self, messages, *, model=None, timeout_seconds=None):
        self.calls += 1
        return (
            {
                "dirty_ranges": [],
                "segments": [
                    {
                        "start_sec": 0.0,
                        "end_sec": 3.0,
                        "category": "菜品食物",
                        "naming_status": "generated",
                        "selected_menu_id": None,
                        "candidate_menu_ids": [],
                        "name_zh": "水煮鱼特写",
                        "name_en": None,
                        "tags_zh": ["鱼片", "红油", "花椒"],
                        "tags_en": ["boiled fish", "chili oil"],
                        "summary": "红油水煮鱼特写镜头。",
                        "actions": ["冒热气"],
                        "shot_size": "特写",
                        "camera_motion": "推近",
                        "camera_angle": "高斜拍",
                        "mood_lighting": ["暖光烟火气"],
                        "suggested_roles": ["核心菜品展示"],
                        "quality_score": 5,
                        "audio_type": "烹饪现场声",
                        "rules": [
                            {"id": "empty_seating_scene", "verdict": "pass", "reason": "画面为菜品特写，无空座。"},
                            {"id": "crab_legs", "verdict": "pass", "reason": "未见螃蟹腿。"},
                        ],
                    }
                ],
            },
            {"prompt_tokens": 100, "completion_tokens": 50, "total_tokens": 150},
        )


class FakeAM:
    def profile(self, cookie, merchant_id):
        return {"merchant_id": merchant_id, "brand": {"canonical_name": "Duoyi"}, "locations": []}


def _build(monkeypatch, tmp_path: Path, *, local: bool = True):
    raw = mongomock.MongoClient().db
    raw.merchants.insert_one({"_id": "m1", "name": "Duoyi"})
    maintenance.initialize(raw)
    settings = Settings(
        storage_dir=str(tmp_path / "storage"),
        am_bypass_local=local,
        social_media_origin=ORIGIN if local else "https://social-media.connexup-uat.net",
        core_ai_api_key="test-key",
        video_filter_model="gpt-6-luna",
        video_filter_concurrency=1,
    )
    monkeypatch.setattr("app.services.material_filter_files.check_source_readable", lambda _: None)
    web = FastAPI()
    web.state.raw_db = raw
    web.state.db = raw
    web.state.settings = settings
    web.state.am = FakeAM()
    web.state.core_ai = FakeVideoCoreAI()
    web.state.local_store = LocalObjectStore(settings.storage_path / "objects")
    web.middleware("http")(merchant_context_middleware)
    router = APIRouter(prefix="/api/merchants/{merchant_id}")
    router.include_router(merchant_context.router)
    router.include_router(routes.router)
    web.include_router(router)

    @web.exception_handler(VideoFilterError)
    async def _vf_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    @web.exception_handler(MaterialFilterFileError)
    async def _mff_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    return web, raw, settings


def test_video_material_filters_blocked_outside_local_mode(monkeypatch, tmp_path: Path):
    web, _, _ = _build(monkeypatch, tmp_path, local=False)
    client = TestClient(web)
    ctx = client.get("/api/merchants/m1/context")
    assert ctx.status_code == 200
    assert ctx.json()["features"]["video_material_filters"] is False

    res = client.get("/api/merchants/m1/video-material-filters/folders")
    assert res.status_code == 403
    assert res.json()["error"]["code"] == "video_material_filters_local_only"


def test_end_to_end_scan_dedup_proxy_pick_and_hd_export(monkeypatch, tmp_path: Path):
    web, raw, _ = _build(monkeypatch, tmp_path, local=True)
    client = TestClient(web)

    src_dir = tmp_path / "source_videos"
    (src_dir / "dir_a").mkdir(parents=True)
    (src_dir / "dir_b").mkdir(parents=True)
    vid_a = src_dir / "dir_a" / "dish_1.mp4"
    vid_b = src_dir / "dir_b" / "dish_1_copy.mp4"
    _make_test_mp4(vid_a, duration=3.0, width=320, height=240)
    vid_b.write_bytes(vid_a.read_bytes())

    folder_res = client.post(
        "/api/merchants/m1/video-material-filters/folders",
        json={"input": str(src_dir)},
        headers=WRITE_HEADERS,
    )
    assert folder_res.status_code == 201, folder_res.text
    folder_id = folder_res.json()["id"]

    defaults_res = client.get("/api/merchants/m1/video-material-filters/defaults")
    assert defaults_res.status_code == 200
    assert all(p["enabled"] is False for p in defaults_res.json()["pitfalls"])

    scheme_res = client.post(
        f"/api/merchants/m1/video-material-filters/folders/{folder_id}/schemes",
        json={"name": "朵颐试跑方案", "recursive": True},
        headers=WRITE_HEADERS,
    )
    assert scheme_res.status_code == 201, scheme_res.text
    assert all(p["enabled"] is False for p in scheme_res.json()["pitfalls"])
    scheme_id = scheme_res.json()["id"]

    run_res = client.post(
        f"/api/merchants/m1/video-material-filters/schemes/{scheme_id}/runs",
        json={"request_id": "run-1"},
        headers=WRITE_HEADERS,
    )
    assert run_res.status_code == 202, run_res.text
    run_id = run_res.json()["id"]

    deadline = time.monotonic() + 30.0
    run_state = None
    while time.monotonic() < deadline:
        run_state = client.get(f"/api/merchants/m1/video-material-filters/runs/{run_id}").json()
        if run_state["status"] in {"succeeded", "failed", "interrupted"}:
            break
        time.sleep(0.2)
    assert run_state and run_state["status"] == "succeeded", run_state
    # Dedup skipped the exact copy in dir_b; model was called only once.
    assert web.state.core_ai.calls == 1
    assert run_state["counters"]["scanned"] == 2
    assert run_state["counters"]["processed"] == 1
    assert run_state["counters"]["dedup_skipped"] == 1

    clips_page = client.get(
        f"/api/merchants/m1/video-material-filters/schemes/{scheme_id}/clips",
        params={"status": "pass", "category": "菜品食物", "orientation": "landscape", "role": "核心菜品展示"},
    ).json()
    assert clips_page["total"] == 1
    clip = clips_page["items"][0]
    assert clip["duplicate_source_paths"] == ["dir_b/dish_1_copy.mp4"]
    assert clip["group_id"]

    # Proxy video & thumbnail endpoints serve valid bytes.
    thumb = client.get(clip["thumbnail_url"])
    assert thumb.status_code == 200
    assert thumb.headers["content-type"] == "image/jpeg"
    proxy = client.get(clip["proxy_url"])
    assert proxy.status_code == 200
    assert proxy.headers["content-type"] == "video/mp4"

    # Pick and export HD package.
    pick_res = client.post(
        f"/api/merchants/m1/video-material-filters/clips/{clip['id']}/pick",
        json={"picked": True},
        headers=WRITE_HEADERS,
    )
    assert pick_res.status_code == 200
    assert pick_res.json()["manual_pick"] is True

    exp_res = client.post(
        f"/api/merchants/m1/video-material-filters/schemes/{scheme_id}/export-picked",
        headers=WRITE_HEADERS,
    )
    assert exp_res.status_code == 200, exp_res.text
    exp = exp_res.json()
    assert exp["count"] == 1
    assert exp["export_quality"] == "original"
    catalog = json.loads(Path(exp["catalog_path"]).read_text(encoding="utf-8"))
    assert catalog["total_clips"] == 1
    assert catalog["export_quality"] == "original"
    c0 = catalog["clips"][0]
    assert c0["export_quality"] == "original"
    assert c0["export_mode"] == "stream_copy"
    assert c0["dimension_1_content"]["category"] == "菜品食物"
    assert c0["dimension_2_actions"] == ["冒热气"]
    assert c0["dimension_4_editing_and_tech"]["export_quality"] == "original"
    assert c0["dimension_4_editing_and_tech"]["export_mode"] == "stream_copy"
    assert c0["dimension_4_editing_and_tech"]["pix_fmt"] == "yuv420p"
    assert c0["dimension_4_editing_and_tech"]["codec_name"] == "h264"
    assert c0["dimension_4_editing_and_tech"]["audio_codec"] == "aac"
    assert c0["dimension_4_editing_and_tech"]["duplicate_source_paths"] == ["dir_b/dish_1_copy.mp4"]

    manifest_bytes = Path(exp["manifest_path"]).read_bytes()
    assert manifest_bytes.startswith(b"\xef\xbb\xbf")
    rows = list(csv.reader(io.StringIO(manifest_bytes.decode("utf-8-sig"))))
    assert len(rows) == 2
