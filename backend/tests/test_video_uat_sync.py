from __future__ import annotations

import json
import random
import subprocess
import time
from pathlib import Path

import httpx
import mongomock
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.middleware import merchant_context_middleware
from app.routes import merchant_context, video_material_filters as routes
from app.services import maintenance
from app.services import video_filter_uat_sync as uat_sync
from app.services import video_filters as store
from app.services import video_probe
from app.services.material_filter_files import MaterialFilterFileError, SourceEntry
from app.services.material_filter_uat_sync import SyncError
from app.services.object_store import LocalObjectStore
from app.services.scoped_db import ScopedDatabase
from app.services.video_filters import VideoFilterError

ORIGIN = "http://127.0.0.1:5173"
WRITE_HEADERS = {"Origin": ORIGIN, "X-Media-Request": "1"}


def _make_test_mp4(path: Path, *, duration: float = 2.0, width: int = 320, height: int = 240) -> None:
    cmd = [
        "ffmpeg", "-y",
        "-f", "lavfi", "-i", f"testsrc=duration={duration}:size={width}x{height}:rate=24",
        "-f", "lavfi", "-i", f"sine=frequency=440:duration={duration}",
        "-c:v", "libx264", "-preset", "ultrafast", "-pix_fmt", "yuv420p",
        "-c:a", "aac", "-shortest",
        str(path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=30)
    assert proc.returncode == 0, proc.stderr


@pytest.fixture
def db() -> ScopedDatabase:
    return ScopedDatabase(mongomock.MongoClient().db, "merchant-a")


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    return Settings(
        storage_dir=str(tmp_path / "storage"),
        am_bypass_local=True,
        social_media_origin=ORIGIN,
        core_ai_api_key="test-key",
        video_filter_uat_am_base_url="https://am.uat.test",
    )


def _setup_scheme_with_clip(
    db: ScopedDatabase,
    settings: Settings,
    tmp_path: Path,
    *,
    clip_id: str = "vclip_abcdef1234567890",
    picked: bool = True,
    decision: str = "pass",
    display_name: str = "沸腾水煮鱼_Boiled Fish",
    category: str = "菜品食物",
    orientation: str = "portrait",
    make_file: bool = True,
) -> tuple[dict, dict]:
    src_dir = tmp_path / "source_videos"
    src_dir.mkdir(parents=True, exist_ok=True)
    video_path = src_dir / f"{clip_id}.mp4"
    if make_file:
        _make_test_mp4(video_path, duration=2.0, width=240 if orientation == "portrait" else 320, height=320 if orientation == "portrait" else 240)
        tech_info = video_probe.probe_video(video_path)
        size = video_path.stat().st_size
        tech_dict = {
            "duration_sec": tech_info.duration_sec,
            "codec_name": tech_info.codec_name,
            "pix_fmt": tech_info.pix_fmt,
            "color_transfer": tech_info.color_transfer,
            "color_primaries": tech_info.color_primaries,
            "color_space": tech_info.color_space,
            "is_hdr": tech_info.is_hdr,
            "raw_width": tech_info.raw_width,
            "raw_height": tech_info.raw_height,
            "rotation": tech_info.rotation,
            "width": tech_info.width,
            "height": tech_info.height,
            "orientation": tech_info.orientation,
            "aspect_ratio": tech_info.aspect_ratio,
            "fps": tech_info.fps,
            "fps_str": tech_info.fps_str,
            "has_audio": tech_info.has_audio,
            "audio_codec": tech_info.audio_codec,
        }
    else:
        size = 50_000_000
        tech_dict = {
            "duration_sec": 6.0,
            "codec_name": "h264",
            "pix_fmt": "yuv420p",
            "color_transfer": "bt709",
            "is_hdr": False,
            "raw_width": 2160 if orientation == "portrait" else 3840,
            "raw_height": 3840 if orientation == "portrait" else 2160,
            "rotation": 0,
            "width": 2160 if orientation == "portrait" else 3840,
            "height": 3840 if orientation == "portrait" else 2160,
            "orientation": orientation,
            "aspect_ratio": "9:16" if orientation == "portrait" else "16:9",
            "fps": 30.0,
            "has_audio": True,
            "audio_codec": "aac",
        }

    folder = db[store.FOLDER_COLLECTION].find_one({"source_root": str(src_dir)})
    if not folder:
        folder, _ = store.add_folder(db, str(src_dir), readable_check=lambda _: None)
    scheme = db[store.SCHEME_COLLECTION].find_one({"folder_id": folder["_id"]})
    if not scheme:
        scheme = store.create_scheme(db, settings, folder, name="测试视频方案")

    entry = SourceEntry(
        relative_path=video_path.name,
        name=video_path.name,
        size=size,
        mtime_ns=1,
        absolute_path=str(video_path),
    )
    file_doc = store.upsert_file(
        db,
        scheme,
        entry,
        size=size,
        mtime_ns=1,
        fast_hash=f"fast_{clip_id}",
        source_sha256=f"sha_{clip_id}",
        tech_info=tech_dict,
        status="processed",
    )
    clip_doc = {
        "_id": clip_id,
        "short_id": clip_id[-8:],
        "scheme_id": scheme["_id"],
        "folder_id": folder["_id"],
        "file_id": file_doc["_id"],
        "source_rel_path": video_path.name,
        "original_name": video_path.name,
        "source_sha256": f"sha_{clip_id}",
        "source_size": size,
        "duplicate_source_paths": [],
        "start_sec": 0.0,
        "end_sec": float(tech_dict["duration_sec"]),
        "duration_sec": float(tech_dict["duration_sec"]),
        "category": category,
        "naming_status": "matched",
        "selected_menu_id": "menu_1",
        "candidate_menu_ids": [],
        "name_zh": "沸腾水煮鱼",
        "name_en": "Boiled Fish in Chili Oil",
        "display_name": display_name,
        "tags_zh": ["水煮鱼", "麻辣", "红油", "花椒"],
        "tags_en": ["boiled fish", "chili oil", "sichuan"],
        "summary": "热油浇淋水煮鱼。",
        "actions": ["浇热油", "冒热气"],
        "shot_size": "特写",
        "camera_motion": "推近",
        "camera_angle": "高斜拍",
        "mood_lighting": ["暖光烟火气"],
        "suggested_roles": ["核心菜品展示", "Hook 吸睛开头"],
        "quality_score": 5,
        "audio_type": "烹饪现场声",
        "orientation": orientation,
        "aspect_ratio": tech_dict["aspect_ratio"],
        "width": tech_dict["width"],
        "height": tech_dict["height"],
        "fps": tech_dict["fps"],
        "codec_name": tech_dict["codec_name"],
        "pix_fmt": tech_dict["pix_fmt"],
        "is_hdr": tech_dict["is_hdr"],
        "color_transfer": tech_dict["color_transfer"],
        "rotation": 0,
        "rules": [],
        "decision": decision,
        "model_decision": decision,
        "human_decision": None,
        "effective_decision": decision,
        "manual_pick": picked,
        "picked_at": uat_sync.now() if picked else None,
        "group_id": "vgrp_fish",
        "group_title": "沸腾水煮鱼",
        "created_at": uat_sync.now(),
        "updated_at": uat_sync.now(),
    }
    db[store.CLIP_COLLECTION].insert_one(clip_doc)
    return scheme, clip_doc


def _wait(db: ScopedDatabase, sync_id: str, timeout: float = 15.0) -> dict:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        doc = uat_sync.get_sync(db, sync_id)
        if doc["status"] not in {"queued", "running"}:
            return doc
        time.sleep(0.05)
    raise AssertionError("video UAT sync did not finish in time")


def test_metadata_builders_enforce_am_limits():
    clip = {
        "_id": "vclip_1234567890abcdef",
        "display_name": '红烧肉:特写/爆香*<>? ' + ("长菜名" * 80),
        "category": "菜品食物",
        "orientation": "portrait",
        "suggested_roles": ["核心菜品展示", "Hook 吸睛开头"],
        "actions": ["淋汁", "冒热气"],
        "mood_lighting": ["暖光"],
        "tags_zh": ["红烧肉", "五花肉", "特写", "素材筛选"],
        "tags_en": ["Braised Pork", "Pork Belly", "Braised Pork"],
        "name_zh": "红烧肉",
        "name_en": "Braised Pork Belly",
        "shot_size": "特写",
        "camera_motion": "推近",
        "camera_angle": "高斜拍",
        "audio_type": "烹饪现场声",
    }
    fname = uat_sync.build_am_filename(clip)
    assert fname.endswith("_Sabcdef.mp4")
    assert len(fname) <= 200
    assert not any(ch in fname for ch in '<>:"/\\|?*#%')

    tags = uat_sync.build_am_tags(clip)
    assert len(tags) == 5
    assert tags == ["菜品食物", "竖屏", "核心菜品展示", "淋汁", "红烧肉"]

    kws_normal = uat_sync.build_am_keywords(clip)
    assert "sabcdef" in kws_normal
    assert "竖屏" in kws_normal and "portrait" in kws_normal
    assert "红烧肉" in kws_normal and "braised pork belly" in kws_normal

    # Too many tags/keywords still capped at 5 / 40, lowercase deduplicated, <= 80 chars.
    big_clip = {
        **clip,
        "tags_zh": [f"中文标签{i}" for i in range(30)],
        "tags_en": ["LONG_KEYWORD_" + ("X" * 90), "Braised Pork", *[f"EnTag_{i}" for i in range(30)]],
    }
    assert len(uat_sync.build_am_tags(big_clip)) <= 5
    kws = uat_sync.build_am_keywords(big_clip)
    assert len(kws) == 40
    assert all(len(k) <= 80 for k in kws)
    assert all(k == k.lower() for k in kws)
    assert len(kws) == len(set(kws))


def test_select_curated_clips_balances_quotas_dishes_orientations_and_is_deterministic():
    clips: list[dict] = []
    # 40 菜品食物 across 30 distinct dishes (with both portrait & landscape).
    for i in range(40):
        dish_idx = i % 30
        clips.append(
            {
                "_id": f"vclip_food_{i:03d}",
                "category": "菜品食物",
                "group_id": f"grp_dish_{dish_idx:02d}",
                "name_zh": f"菜品{dish_idx:02d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5 if i < 20 else 4,
                "actions": ["冒热气"] if i % 3 == 0 else [],
                "duration_sec": 4.0 + (i % 5),
                "width": 2160,
                "height": 3840,
            }
        )
    # 20 后厨烹饪
    for i in range(20):
        clips.append(
            {
                "_id": f"vclip_kit_{i:03d}",
                "category": "后厨烹饪",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5 if i < 10 else 3,
                "actions": ["翻炒"],
                "duration_sec": 5.0,
                "width": 1920,
                "height": 1080,
            }
        )
    # 12 餐厅环境
    for i in range(12):
        clips.append(
            {
                "_id": f"vclip_env_{i:03d}",
                "category": "餐厅环境",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 4,
                "actions": [],
                "duration_sec": 6.0,
                "width": 1920,
                "height": 1080,
            }
        )
    # 8 门头街景
    for i in range(8):
        clips.append(
            {
                "_id": f"vclip_ext_{i:03d}",
                "category": "门头街景",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 4,
                "actions": [],
                "duration_sec": 7.0,
                "width": 1920,
                "height": 1080,
            }
        )

    picked = uat_sync.select_curated_clips(clips, count=50)
    assert len(picked) == 50

    by_cat: dict[str, list[dict]] = {}
    for c in picked:
        by_cat.setdefault(c["category"], []).append(c)
    assert len(by_cat["菜品食物"]) == 25
    assert len(by_cat["后厨烹饪"]) == 12
    assert len(by_cat["餐厅环境"]) == 8
    assert len(by_cat["门头街景"]) == 5

    # Dish coverage: 25 food clips must cover 25 distinct dishes before repeating any dish!
    food_dishes = {c["group_id"] for c in by_cat["菜品食物"]}
    assert len(food_dishes) == 25

    # Orientation balance across the 50 clips.
    portraits = sum(1 for c in picked if c["orientation"] == "portrait")
    landscapes = sum(1 for c in picked if c["orientation"] == "landscape")
    assert portraits >= 20 and landscapes >= 20

    # Deterministic regardless of input shuffle.
    shuffled = list(clips)
    random.Random(42).shuffle(shuffled)
    picked2 = uat_sync.select_curated_clips(shuffled, count=50)
    assert [c["_id"] for c in picked] == [c["_id"] for c in picked2]


def test_select_curated_clips_backfills_category_shortfall():
    clips: list[dict] = []
    for i in range(45):
        clips.append(
            {
                "_id": f"vclip_f_{i:03d}",
                "category": "菜品食物",
                "group_id": f"grp_{i:03d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5,
                "actions": ["浇汁"],
                "duration_sec": 4.0,
            }
        )
    for i in range(10):
        clips.append(
            {
                "_id": f"vclip_k_{i:03d}",
                "category": "后厨烹饪",
                "orientation": "landscape",
                "quality_score": 4,
                "actions": ["颠锅"],
                "duration_sec": 5.0,
            }
        )
    # 餐厅环境=2, 门头街景=0 -> deficit of 13 backfilled from remaining high-score clips.
    for i in range(2):
        clips.append(
            {
                "_id": f"vclip_e_{i:03d}",
                "category": "餐厅环境",
                "orientation": "portrait",
                "quality_score": 4,
                "duration_sec": 6.0,
            }
        )
    picked = uat_sync.select_curated_clips(clips, count=50)
    assert len(picked) == 50
    assert len({c["_id"] for c in picked}) == 50


def test_three_step_upload_pipeline_and_no_cookie_on_azure_put(db, settings, tmp_path):
    scheme, clip = _setup_scheme_with_clip(db, settings, tmp_path, picked=True)
    calls: list[dict] = []
    secret_cookie = "super-secret-am-session-token-xyz"

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        body = request.read()
        calls.append(
            {
                "method": request.method,
                "url": url,
                "headers": dict(request.headers),
                "body": body,
            }
        )
        if request.method == "POST" and url.endswith("/ajax/media-library/large-file/init-upload"):
            return httpx.Response(
                200,
                json={
                    "upload_reference": "ref_001",
                    "upload_url": "https://blob.azure.test/container/video.mp4?sig=abc",
                },
            )
        if request.method == "PUT" and "blob.azure.test" in url:
            return httpx.Response(201)
        if request.method == "PUT" and url.endswith("/ajax/media-library/large-file/complete-upload"):
            return httpx.Response(
                200,
                json={
                    "media_library": {
                        "id": "am_media_999",
                        "url": "https://cdn.uat.test/am_media_999.mp4",
                        "thumbnail_image_url": "https://cdn.uat.test/am_media_999.jpg",
                    }
                },
            )
        return httpx.Response(404)

    keep_dir = tmp_path / "kept_exports"
    sync_doc = uat_sync.start_sync(
        db,
        settings,
        scheme,
        cookie=secret_cookie,
        scope="picked",
        limit=10,
        keep_exported_dir=str(keep_dir),
        transport=httpx.MockTransport(handler),
    )
    finished = _wait(db, sync_doc["_id"])
    assert finished["status"] == "succeeded"
    assert finished["counters"]["uploaded"] == 1
    assert finished["counters"]["failed"] == 0

    # Verify 3 steps in exact order.
    assert len(calls) == 3
    init_call, azure_call, complete_call = calls

    assert init_call["headers"]["cookie"] == f"AMSessionId={secret_cookie}"
    init_json = json.loads(init_call["body"].decode("utf-8"))
    assert init_json["category"] == "MEDIA_LIBRARY"
    assert init_json["merchant_id"] == "merchant-a"
    assert init_json["media_library_format"] == "MP4"
    assert init_json["filename"].endswith(f"_{uat_sync.source_short_code(clip)}.mp4")

    # Azure Blob PUT must NOT carry Cookie header!
    assert "cookie" not in {k.lower() for k in azure_call["headers"]}
    assert azure_call["headers"]["x-ms-blob-type"] == "BlockBlob"
    assert azure_call["headers"]["content-type"] == "video/mp4"
    assert int(azure_call["headers"]["content-length"]) == len(azure_call["body"])
    assert len(azure_call["body"]) > 0

    assert complete_call["headers"]["cookie"] == f"AMSessionId={secret_cookie}"
    complete_json = json.loads(complete_call["body"].decode("utf-8"))
    assert complete_json["upload_reference"] == "ref_001"
    assert len(complete_json["tags"]) <= 5
    assert 0 < len(complete_json["keywords"]) <= 40

    # Verify MongoDB writeback on clip and zero cookie persistence in sync doc.
    updated_clip = store.get_clip(db, clip["_id"])
    assert updated_clip["uat_am_media_library_id"] == "am_media_999"
    assert updated_clip["uat_am_media_url"] == "https://cdn.uat.test/am_media_999.mp4"
    assert updated_clip["uat_am_thumbnail_url"] == "https://cdn.uat.test/am_media_999.jpg"
    assert updated_clip["uat_synced_at"] is not None
    assert updated_clip["uat_sync_error"] is None
    assert updated_clip["uat_sync_tags"] == complete_json["tags"]
    assert updated_clip["uat_sync_keywords_count"] == len(complete_json["keywords"])

    raw_sync_dump = json.dumps(db[uat_sync.SYNC_COLLECTION].find_one({"_id": sync_doc["_id"]}), default=str)
    assert secret_cookie not in raw_sync_dump
    assert "AMSessionId" not in raw_sync_dump
    assert (keep_dir / init_json["filename"]).is_file()


def test_sync_cleans_up_temp_mp4_when_keep_dir_not_set_and_skips_already_synced(db, settings, tmp_path):
    scheme, clip1 = _setup_scheme_with_clip(db, settings, tmp_path, clip_id="vclip_first_000001", picked=True)
    _, clip2 = _setup_scheme_with_clip(db, settings, tmp_path, clip_id="vclip_second_000002", picked=True)
    db[store.CLIP_COLLECTION].update_one(
        {"_id": clip1["_id"]}, {"$set": {"uat_am_media_library_id": "already_synced_1"}}
    )

    uploaded_files: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/init-upload"):
            payload = json.loads(request.read().decode("utf-8"))
            uploaded_files.append(payload["filename"])
            return httpx.Response(200, json={"upload_reference": "r2", "upload_url": "https://blob.azure.test/v2"})
        if request.method == "PUT" and "blob.azure.test" in url:
            request.read()
            return httpx.Response(201)
        if request.method == "PUT" and url.endswith("/complete-upload"):
            return httpx.Response(200, json={"media_library": {"id": "am_2", "url": "https://cdn.test/2.mp4"}})
        return httpx.Response(404)

    doc = uat_sync.start_sync(
        db,
        settings,
        scheme,
        cookie="AMSessionId=ok",
        scope="picked",
        limit=10,
        send_keywords=False,
        transport=httpx.MockTransport(handler),
    )
    finished = _wait(db, doc["_id"])
    assert finished["status"] == "succeeded"
    assert finished["counters"]["uploaded"] == 1
    assert len(uploaded_files) == 1
    assert uploaded_files[0].endswith(f"_{uat_sync.source_short_code(clip2)}.mp4")

    # Idempotency: clip1 kept its existing id, clip2 got new id, no leftover temp mp4s.
    assert store.get_clip(db, clip1["_id"])["uat_am_media_library_id"] == "already_synced_1"
    assert store.get_clip(db, clip2["_id"])["uat_am_media_library_id"] == "am_2"
    assert store.get_clip(db, clip2["_id"])["uat_sync_keywords_count"] == 0

    stage_parent = store.scheme_directory(settings, scheme) / ".uat_sync_tmp"
    assert list(stage_parent.rglob("*.mp4")) == []


@pytest.mark.parametrize("status_code", [401, 403])
def test_auth_error_stops_immediately_without_processing_remaining_clips(db, settings, tmp_path, status_code):
    scheme, c1 = _setup_scheme_with_clip(db, settings, tmp_path, clip_id="vclip_auth_000001", picked=True)
    _, c2 = _setup_scheme_with_clip(db, settings, tmp_path, clip_id="vclip_auth_000002", picked=True)
    requests_seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests_seen.append(str(request.url))
        return httpx.Response(status_code, json={"error": {"message": "session expired"}})

    doc = uat_sync.start_sync(
        db,
        settings,
        scheme,
        cookie="AMSessionId=bad-cookie",
        scope="picked",
        transport=httpx.MockTransport(handler),
    )
    finished = _wait(db, doc["_id"])
    assert finished["status"] == "failed"
    assert finished["counters"]["failed"] == 1
    assert finished["counters"]["done"] == 1
    assert len(requests_seen) == 1
    assert str(status_code) in (finished["error"] or "")
    assert "bad-cookie" not in (finished["error"] or "")
    assert store.get_clip(db, c1["_id"]).get("uat_sync_error")
    assert store.get_clip(db, c2["_id"]).get("uat_sync_error") is None


def test_dry_run_has_zero_side_effects_and_zero_network_calls(db, settings, tmp_path, monkeypatch):
    scheme, clip = _setup_scheme_with_clip(
        db, settings, tmp_path, clip_id="vclip_dry_123456", picked=False, decision="pass", make_file=False
    )

    def fail_if_called(*args, **kwargs):
        raise AssertionError("dry_run must not read SMB or export video")

    monkeypatch.setattr(video_probe, "export_video_clip", fail_if_called)

    plan = uat_sync.plan_sync(db, settings, scheme, scope="curated", limit=50)
    assert plan["total"] == 1
    assert plan["category_counts"] == {"菜品食物": 1}
    assert plan["orientation_counts"] == {"portrait": 1}
    assert plan["estimated_total_bytes"] == 50_000_000
    assert plan["items"][0]["filename"].endswith(f"_{uat_sync.source_short_code(clip)}.mp4")

    # API-level dry_run works without cookie and leaves clips untouched.
    sync_doc = uat_sync.start_sync(db, settings, scheme, cookie="", scope="curated", limit=50, dry_run=True)
    assert sync_doc["status"] == "succeeded"
    assert sync_doc["dry_run"] is True
    assert sync_doc["counters"]["total"] == 1
    assert store.get_clip(db, clip["_id"]).get("uat_am_media_library_id") is None


def test_export_video_clip_stages_and_cleans_temp_source(tmp_path):
    src = tmp_path / "src.mp4"
    _make_test_mp4(src, duration=2.0, width=320, height=240)
    out_dir = tmp_path / "out"
    stage_dir = tmp_path / "stage"

    out_path, mode, info = video_probe.export_video_clip(
        src,
        out_dir,
        "clipped.mp4",
        start_sec=0.0,
        end_sec=2.0,
        quality="original",
        temp_dir=stage_dir,
        stage_source_locally=True,
    )
    assert out_path.is_file()
    assert mode == "stream_copy"
    assert info.width == 320
    assert list(stage_dir.iterdir()) == []


def test_api_routes_dry_run_poll_and_clip_out(monkeypatch, tmp_path: Path):
    raw = mongomock.MongoClient().db
    raw.merchants.insert_one({"_id": "m1", "name": "Duoyi"})
    maintenance.initialize(raw)
    settings = Settings(
        storage_dir=str(tmp_path / "storage"),
        am_bypass_local=True,
        social_media_origin=ORIGIN,
        core_ai_api_key="test-key",
    )
    monkeypatch.setattr("app.services.material_filter_files.check_source_readable", lambda _: None)

    web = FastAPI()
    web.state.raw_db = raw
    web.state.db = raw
    web.state.settings = settings
    web.state.local_store = LocalObjectStore(settings.storage_path / "objects")
    web.middleware("http")(merchant_context_middleware)
    router = APIRouter(prefix="/api/merchants/{merchant_id}")
    router.include_router(merchant_context.router)
    router.include_router(routes.router)
    web.include_router(router)

    @web.exception_handler(VideoFilterError)
    async def _vf_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    @web.exception_handler(SyncError)
    async def _sync_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    @web.exception_handler(MaterialFilterFileError)
    async def _mff_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    scoped = ScopedDatabase(raw, "m1")
    scheme, clip = _setup_scheme_with_clip(
        scoped, settings, tmp_path, clip_id="vclip_route_987654", picked=True, make_file=False
    )

    client = TestClient(web)
    res = client.post(
        f"/api/merchants/m1/video-material-filters/schemes/{scheme['_id']}/sync-uat",
        json={"scope": "curated", "limit": 50, "dry_run": True},
        headers=WRITE_HEADERS,
    )
    assert res.status_code == 202, res.text
    sync_payload = res.json()
    assert sync_payload["status"] == "succeeded"
    assert sync_payload["counters"]["total"] == 1
    assert sync_payload["items"][0]["filename"].endswith(f"_{uat_sync.source_short_code(clip)}.mp4")

    poll = client.get(f"/api/merchants/m1/video-material-filters/syncs/{sync_payload['id']}")
    assert poll.status_code == 200
    assert poll.json()["id"] == sync_payload["id"]

    # Missing cookie on real upload returns 422.
    bad = client.post(
        f"/api/merchants/m1/video-material-filters/schemes/{scheme['_id']}/sync-uat",
        json={"scope": "curated", "limit": 50, "dry_run": False, "cookie": ""},
        headers=WRITE_HEADERS,
    )
    assert bad.status_code == 422
    assert bad.json()["error"]["code"] == "uat_cookie_required"

    # clip_out exposes uat_am_* fields.
    scoped[store.CLIP_COLLECTION].update_one(
        {"_id": clip["_id"]},
        {
            "$set": {
                "uat_am_media_library_id": "am_route_1",
                "uat_am_media_url": "https://cdn.uat.test/r1.mp4",
                "uat_synced_at": uat_sync.now(),
            }
        },
    )
    clips_res = client.get(f"/api/merchants/m1/video-material-filters/schemes/{scheme['_id']}/clips")
    assert clips_res.status_code == 200
    c_out = clips_res.json()["items"][0]
    assert c_out["uat_am_media_library_id"] == "am_route_1"
    assert c_out["uat_am_media_url"] == "https://cdn.uat.test/r1.mp4"
    assert c_out["uat_synced_at"] is not None


def test_mark_interrupted_releases_stale_video_syncs(db):
    db[uat_sync.SYNC_COLLECTION].insert_one(
        {"_id": "stale_partial", "status": "running", "counters": {"uploaded": 5}, "current": "x"}
    )
    db[uat_sync.SYNC_COLLECTION].insert_one(
        {"_id": "stale_queued", "status": "queued", "counters": {"uploaded": 0}, "current": ""}
    )
    db[uat_sync.SYNC_COLLECTION].raw.insert_one(
        {"_id": "other_merchant", "merchant_id": "other", "status": "running"}
    )
    assert uat_sync.mark_interrupted(db) == 2
    assert uat_sync.get_sync(db, "stale_partial")["status"] == "partial"
    assert uat_sync.get_sync(db, "stale_queued")["status"] == "failed"
    assert db[uat_sync.SYNC_COLLECTION].raw.find_one({"_id": "other_merchant"})["status"] == "running"


def test_select_curated_clips_demotes_unconfirmed_names():
    clips: list[dict] = []
    # 25 clearly named dishes (Q4, no actions -> lower rank than Q5 unconfirmed unless demoted)
    for i in range(25):
        clips.append(
            {
                "_id": f"vclip_clear_{i:03d}",
                "category": "菜品食物",
                "group_id": f"grp_clear_{i:02d}",
                "naming_status": "matched" if i < 20 else "generated",
                "name_zh": f"清晰菜品{i:02d}",
                "display_name": f"清晰菜品{i:02d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 4,
                "duration_sec": 5.0,
            }
        )
    # 1 manually renamed clip that still carries naming_status="ambiguous" (display_name has no 待确认)
    clips.append(
        {
            "_id": "vclip_renamed_ambig",
            "category": "菜品食物",
            "group_id": "grp_renamed",
            "naming_status": "ambiguous",
            "name_zh": "水煮牛肉",
            "display_name": "水煮牛肉",
            "orientation": "portrait",
            "quality_score": 5,
            "actions": ["浇热油"],
            "duration_sec": 4.0,
        }
    )
    # 10 high-score Q5 unconfirmed clips (菜名待确认 / 待确认 / name_status=ambiguous without rename)
    for i in range(10):
        clip = {
            "_id": f"vclip_unconf_{i:03d}",
            "category": "菜品食物",
            "group_id": f"grp_unconf_{i:02d}",
            "orientation": "portrait" if i % 2 == 0 else "landscape",
            "quality_score": 5,
            "actions": ["冒热气"],
            "duration_sec": 3.0,
        }
        if i < 6:
            clip["naming_status"] = "ambiguous"
            clip["name_zh"] = f"红油牛肉{i}"
            clip["display_name"] = f"红油牛肉{i}（菜名待确认）"
        elif i < 8:
            clip["naming_status"] = "generated"
            clip["name_zh"] = f"未知菜{i}（待确认）"
            clip["display_name"] = f"未知菜{i}（待确认）"
        else:
            clip["name_status"] = "ambiguous"
            clip["name_zh"] = f"疑似水煮鱼{i}"
            clip["display_name"] = ""
        clips.append(clip)

    # Other categories to fill 50
    for cat, cnt in [("后厨烹饪", 12), ("餐厅环境", 8), ("门头街景", 5)]:
        for i in range(cnt):
            clips.append(
                {
                    "_id": f"vclip_{cat}_{i:02d}",
                    "category": cat,
                    "display_name": f"{cat}{i:02d}",
                    "orientation": "portrait" if i % 2 == 0 else "landscape",
                    "quality_score": 4,
                    "duration_sec": 5.0,
                }
            )

    picked = uat_sync.select_curated_clips(clips, count=50)
    assert len(picked) == 50
    food_picks = [c for c in picked if c["category"] == "菜品食物"]
    assert len(food_picks) == 25
    assert all(not c["_id"].startswith("vclip_unconf_") for c in food_picks)
    assert any(c["_id"] == "vclip_renamed_ambig" for c in food_picks)

    # When confirmed dishes are insufficient, unconfirmed clips backfill at the lowest priority.
    few_clips = [c for c in clips if c["category"] == "菜品食物"][:5] + [
        c for c in clips if c["_id"].startswith("vclip_unconf_")
    ]
    picked_few = uat_sync.select_curated_clips(few_clips, count=10)
    assert len(picked_few) == 10
    confirmed_ids = [c["_id"] for c in picked_few[:5]]
    assert all(cid.startswith("vclip_clear_") for cid in confirmed_ids)


def test_select_curated_clips_diversifies_environment_subscenes():
    clips: list[dict] = []
    # 6 top-score Q5 Michelin honor wall clips with different group_ids
    for i in range(6):
        clips.append(
            {
                "_id": f"vclip_mich_{i:02d}",
                "category": "餐厅环境",
                "group_id": f"grp_mich_{i:02d}",
                "display_name": f"米其林2025奖牌与证书展示墙_{i}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5,
                "actions": ["镜头推近"],
                "duration_sec": 4.0,
            }
        )
    # Diverse Q3-Q4 environment sub-scenes
    diverse_specs = [
        ("vclip_env_sun", "向日葵壁画绿植与窗景", 4, "landscape"),
        ("vclip_env_ent", "前台绿植红绸带与迎宾区", 4, "portrait"),
        ("vclip_env_lamp", "彩色玻璃壁灯特写", 4, "portrait"),
        ("vclip_env_niche", "餐厅壁龛瓷器装饰墙", 4, "landscape"),
        ("vclip_env_mural", "拱形壁画与镜面墙饰短景", 4, "landscape"),
        ("vclip_env_booth", "空卡座拉出至木框青瓷摆件", 4, "landscape"),
        ("vclip_env_bar", "吧台酒架陈列", 3, "portrait"),
    ]
    for cid, dname, q, orient in diverse_specs:
        clips.append(
            {
                "_id": cid,
                "category": "餐厅环境",
                "group_id": f"grp_{cid}",
                "display_name": dname,
                "orientation": orient,
                "quality_score": q,
                "duration_sec": 5.0,
            }
        )

    # Fill other categories for a 50-clip selection
    for i in range(25):
        clips.append(
            {
                "_id": f"vclip_food_{i:02d}",
                "category": "菜品食物",
                "group_id": f"grp_food_{i:02d}",
                "display_name": f"招牌菜_{i:02d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5,
                "duration_sec": 4.0,
            }
        )
    for i in range(12):
        clips.append(
            {
                "_id": f"vclip_kit_{i:02d}",
                "category": "后厨烹饪",
                "display_name": f"后厨猛火_{i:02d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 5,
                "duration_sec": 4.0,
            }
        )
    for i in range(5):
        clips.append(
            {
                "_id": f"vclip_ext_{i:02d}",
                "category": "门头街景",
                "display_name": f"门头街景_{i:02d}",
                "orientation": "portrait" if i % 2 == 0 else "landscape",
                "quality_score": 4,
                "duration_sec": 5.0,
            }
        )

    picked = uat_sync.select_curated_clips(clips, count=50)
    env_picks = [c for c in picked if c["category"] == "餐厅环境"]
    assert len(env_picks) == 8
    michelin_picks = [c for c in env_picks if "米其林" in c["display_name"]]
    assert len(michelin_picks) == 1
    env_ids = {c["_id"] for c in env_picks}
    for cid, *_ in diverse_specs:
        assert cid in env_ids


def test_cli_orca_auto_reads_am_session_cookie(monkeypatch):
    from scripts import sync_videos_to_uat as cli

    commands_seen: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands_seen.append(list(cmd))
        if cmd[:3] == ["orca", "tab", "list"]:
            payload = {
                "result": {
                    "tabs": [
                        {"browserPageId": "page_other", "url": "https://example.com/"},
                        {"browserPageId": "page_am", "url": "https://am.connexup-uat.net/media-library"},
                    ]
                }
            }
        elif cmd[:3] == ["orca", "cookie", "get"]:
            assert "--page" in cmd and "page_am" in cmd
            payload = {
                "result": {
                    "cookies": [
                        {"name": "other", "value": "123"},
                        {"name": "AMSessionId", "value": "orca-secret-session"},
                    ]
                }
            }
        else:
            raise AssertionError(f"unexpected command: {cmd}")
        return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.delenv("AM_UAT_COOKIE", raising=False)

    cookie = cli._resolve_cookie(
        "",
        "",
        orca_auto=True,
        am_base="https://am.connexup-uat.net",
    )
    assert cookie == "AMSessionId=orca-secret-session"
    assert len(commands_seen) == 2

    # Explicit --cookie skips Orca lookup.
    commands_seen.clear()
    explicit = cli._resolve_cookie(
        "manual-token",
        "",
        orca_auto=True,
        am_base="https://am.connexup-uat.net",
    )
    assert explicit == "manual-token"
    assert commands_seen == []


def test_cli_orca_auto_falls_back_to_worktree_all_and_ignores_stderr(monkeypatch):
    from scripts import sync_videos_to_uat as cli

    commands_seen: list[list[str]] = []

    def fake_run(cmd, **_kwargs):
        commands_seen.append(list(cmd))
        if cmd == ["orca", "tab", "list", "--json"]:
            payload = {"result": {"tabs": [{"browserPageId": "p1", "url": "https://other.local/"}]}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="warning: noisy stderr\n")
        if cmd == ["orca", "tab", "list", "--worktree", "all", "--json"]:
            payload = {
                "result": {
                    "tabs": [
                        {"browserPageId": "page_am_other_wt", "url": "https://am.connexup-uat.net/media-library"}
                    ]
                }
            }
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="debug: stderr noise")
        if cmd[:3] == ["orca", "cookie", "get"]:
            assert "page_am_other_wt" in cmd
            payload = {"result": {"cookies": [{"name": "AMSessionId", "value": "wt-all-session"}]}}
            return subprocess.CompletedProcess(cmd, 0, stdout=json.dumps(payload), stderr="info: ok")
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(cli.subprocess, "run", fake_run)
    monkeypatch.delenv("AM_UAT_COOKIE", raising=False)

    cookie = cli._resolve_cookie("", "", orca_auto=True, am_base="https://am.connexup-uat.net")
    assert cookie == "AMSessionId=wt-all-session"
    assert commands_seen == [
        ["orca", "tab", "list", "--json"],
        ["orca", "tab", "list", "--worktree", "all", "--json"],
        ["orca", "cookie", "get", "--page", "page_am_other_wt", "--json"],
    ]


def test_sync_uses_short_temp_export_path_under_deep_storage_and_long_dish_name(
    db, tmp_path: Path, monkeypatch
):
    deep_storage = (
        tmp_path
        / ("deep_dir_segment_" + "a" * 35)
        / ("nested_workspace_" + "b" * 35)
        / ("merchant_output_" + "c" * 35)
        / ("scheme_archive_" + "d" * 35)
    )
    assert len(str(deep_storage)) >= 180
    deep_settings = Settings(
        storage_dir=str(deep_storage),
        am_bypass_local=True,
        social_media_origin=ORIGIN,
        core_ai_api_key="test-key",
        video_filter_uat_am_base_url="https://am.uat.test",
    )
    long_dish_name = (
        "夫妻肺片_OX Tongue & Tripe w. Roasted Chilli Peanut Sauce_"
        + "川味经典招牌红油拌菜超长中英文双语名称测试_" * 4
    )
    assert len(long_dish_name) >= 120

    scheme, clip = _setup_scheme_with_clip(
        db,
        deep_settings,
        tmp_path,
        clip_id="vclip_maxpath_fb45bf",
        picked=True,
        display_name=long_dish_name,
        make_file=True,
    )

    observed_export_paths: list[Path] = []
    observed_temp_dirs: list[Path] = []
    real_export = video_probe.export_video_clip

    def spy_export(source_path, output_dir, file_name, *args, **kwargs):
        out_path = Path(output_dir) / file_name
        observed_export_paths.append(out_path)
        if kwargs.get("temp_dir") is not None:
            observed_temp_dirs.append(Path(kwargs["temp_dir"]))
        return real_export(source_path, output_dir, file_name, *args, **kwargs)

    monkeypatch.setattr(video_probe, "export_video_clip", spy_export)

    init_filenames: list[str] = []
    complete_filenames: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/init-upload"):
            init_filenames.append(json.loads(request.read().decode("utf-8"))["filename"])
            return httpx.Response(200, json={"upload_reference": "ref_lp", "upload_url": "https://blob.azure.test/lp"})
        if request.method == "PUT" and "blob.azure.test" in url:
            request.read()
            return httpx.Response(201)
        if request.method == "PUT" and url.endswith("/complete-upload"):
            complete_filenames.append(json.loads(request.read().decode("utf-8"))["filename"])
            return httpx.Response(200, json={"media_library": {"id": "am_lp_1", "url": "https://cdn.test/lp.mp4"}})
        return httpx.Response(404)

    doc = uat_sync.start_sync(
        db,
        deep_settings,
        scheme,
        cookie="AMSessionId=ok",
        scope="picked",
        limit=10,
        transport=httpx.MockTransport(handler),
    )
    finished = _wait(db, doc["_id"])
    assert finished["status"] == "succeeded", finished
    assert finished["counters"]["uploaded"] == 1

    assert len(observed_export_paths) == 1
    assert len(str(observed_export_paths[0])) < 180
    assert observed_export_paths[0].name == "h_fb45bf.mp4"
    assert len(observed_temp_dirs) == 1
    assert len(str(observed_temp_dirs[0])) < 160
    assert not observed_temp_dirs[0].exists()

    expected_am_name = uat_sync.build_am_filename(clip)
    assert init_filenames == [expected_am_name]
    assert complete_filenames == [expected_am_name]
    assert "夫妻肺片" in expected_am_name
    assert expected_am_name.endswith(f"_{uat_sync.source_short_code(clip)}.mp4")


def test_plan_a_source_code_multipart_naming_and_timeout_constant():
    assert uat_sync.BLOB_UPLOAD_TIMEOUT_SECONDS == 1800.0

    # 1. Priority: source_sha256 hex (raw or fast:<hex>) -> file_id tail 6 -> sha1(source_rel_path)[:6]
    assert uat_sync.source_short_code({"source_sha256": "A3F9C2deadbeef", "file_id": "vfile_999999"}) == "Sa3f9c2"
    assert uat_sync.source_short_code({"source_sha256": "fast:b1c2d3e4f500", "file_id": "vfile_999999"}) == "Sb1c2d3"
    assert uat_sync.source_short_code({"source_sha256": "", "file_id": "vfile_001122aabbcc"}) == "Saabbcc"
    rel_code = uat_sync.source_short_code({"source_sha256": "", "file_id": "", "source_rel_path": "kitchen/beef.mp4"})
    assert rel_code.startswith("S") and len(rel_code) == 7

    # 2. Single vs multi-part formatting, zero padding at >=10, forbidden char stripping & <=200 limit
    base_clip = {
        "_id": "vclip_11111111",
        "source_sha256": "a3f9c28899aabbcc",
        "display_name": "葱花/小料#备制?100%特写",
        "name_zh": "葱花小料备制",
        "category": "后厨烹饪",
        "orientation": "landscape",
    }
    single = uat_sync.build_am_filename(base_clip)
    assert single == "葱花小料备制100特写_Sa3f9c2.mp4"
    assert not any(ch in single for ch in "/#?%")

    part2 = uat_sync.build_am_filename(base_clip, part_index=2, part_total=4)
    assert part2 == "葱花小料备制100特写_Sa3f9c2_(2of4).mp4"

    part_padded = uat_sync.build_am_filename(base_clip, part_index=1, part_total=12)
    assert part_padded == "葱花小料备制100特写_Sa3f9c2_(01of12).mp4"

    long_clip = {**base_clip, "display_name": "超长菜名" * 80}
    long_name = uat_sync.build_am_filename(long_clip, part_index=11, part_total=12)
    assert len(long_name) <= 200
    assert long_name.endswith("_Sa3f9c2_(11of12).mp4")

    # 3. Keywords include lowercase source code even under 40-item cap
    kws = uat_sync.build_am_keywords({**base_clip, "tags_zh": [f"标签{i}" for i in range(50)]})
    assert "sa3f9c2" in kws
    assert len(kws) == 40


def test_plan_and_run_sync_assign_consistent_source_code_and_part_numbers(db, settings, tmp_path: Path):
    scheme, first_clip = _setup_scheme_with_clip(
        db,
        settings,
        tmp_path,
        clip_id="vclip_multi_part2",
        picked=True,
        display_name="蒜末入碗",
        make_file=True,
    )
    shared_sha = "e7a41b00112233445566778899aabbcc"
    shared_file_id = first_clip["file_id"]
    # Update first_clip to be the middle pass clip (start_sec=0.7)
    db[store.CLIP_COLLECTION].update_one(
        {"_id": first_clip["_id"]},
        {"$set": {"source_sha256": shared_sha, "start_sec": 0.7, "end_sec": 1.2, "duration_sec": 0.5}},
    )
    # Add earlier pass clip (start_sec=0.0), later pass clip (start_sec=1.5), and an ignored fail clip (1.2-1.5)
    base_doc = store.get_clip(db, first_clip["_id"])
    for cid, dname, s_sec, e_sec, dec, picked in [
        ("vclip_multi_part1", "葱花小料备制", 0.0, 0.7, "pass", True),
        ("vclip_multi_dirty", "中间脏段空桌", 1.2, 1.5, "fail", False),
        ("vclip_multi_part3", "红油浇入小料碗", 1.5, 2.0, "pass", True),
    ]:
        doc = {
            **base_doc,
            "_id": cid,
            "short_id": cid[-8:],
            "display_name": dname,
            "name_zh": dname,
            "start_sec": s_sec,
            "end_sec": e_sec,
            "duration_sec": e_sec - s_sec,
            "decision": dec,
            "model_decision": dec,
            "effective_decision": dec,
            "manual_pick": picked,
        }
        db[store.CLIP_COLLECTION].insert_one(doc)

    # Also add an unrelated single-clip source video to verify search code isolation.
    _, other_clip = _setup_scheme_with_clip(
        db,
        settings,
        tmp_path,
        clip_id="vclip_other_single",
        picked=True,
        display_name="后厨猛火爆炒",
        make_file=True,
    )
    db[store.CLIP_COLLECTION].update_one(
        {"_id": other_clip["_id"]},
        {"$set": {"source_sha256": "99887766554433221100ffeeddccbbaa"}},
    )

    # Dry-run plan_sync produces exact Plan A filenames ordered by start_sec, excluding the fail clip.
    plan = uat_sync.plan_sync(db, settings, scheme, scope="all_passed", limit=20)
    by_id = {it["clip_id"]: it for it in plan["items"]}
    assert by_id["vclip_multi_part1"]["filename"] == "葱花小料备制_Se7a41b_(1of3).mp4"
    assert by_id["vclip_multi_part2"]["filename"] == "蒜末入碗_Se7a41b_(2of3).mp4"
    assert by_id["vclip_multi_part3"]["filename"] == "红油浇入小料碗_Se7a41b_(3of3).mp4"
    assert by_id["vclip_other_single"]["filename"] == "后厨猛火爆炒_S998877.mp4"

    # Searching "Se7a41b" as case-insensitive substring matches all 3 same-source parts and 0 unrelated clips.
    matched_by_search = [it["clip_id"] for it in plan["items"] if "se7a41b" in it["filename"].lower()]
    assert set(matched_by_search) == {"vclip_multi_part1", "vclip_multi_part2", "vclip_multi_part3"}
    for cid in matched_by_search:
        assert "se7a41b" in by_id[cid]["keywords"]

    # Real run_sync uploads the exact same filenames as plan_sync.
    uploaded_names: list[str] = []
    uploaded_keywords: list[list[str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)
        if request.method == "POST" and url.endswith("/init-upload"):
            payload = json.loads(request.read().decode("utf-8"))
            uploaded_names.append(payload["filename"])
            return httpx.Response(200, json={"upload_reference": f"ref_{len(uploaded_names)}", "upload_url": f"https://blob.azure.test/v{len(uploaded_names)}"})
        if request.method == "PUT" and "blob.azure.test" in url:
            request.read()
            return httpx.Response(201)
        if request.method == "PUT" and url.endswith("/complete-upload"):
            payload = json.loads(request.read().decode("utf-8"))
            uploaded_keywords.append(payload.get("keywords") or [])
            return httpx.Response(200, json={"media_library": {"id": f"am_{len(uploaded_keywords)}", "url": "https://cdn.test/v.mp4"}})
        return httpx.Response(404)

    sync_doc = uat_sync.start_sync(
        db,
        settings,
        scheme,
        cookie="AMSessionId=ok",
        scope="all_passed",
        limit=20,
        transport=httpx.MockTransport(handler),
    )
    finished = _wait(db, sync_doc["_id"])
    assert finished["status"] == "succeeded"
    assert set(uploaded_names) == {
        "葱花小料备制_Se7a41b_(1of3).mp4",
        "蒜末入碗_Se7a41b_(2of3).mp4",
        "红油浇入小料碗_Se7a41b_(3of3).mp4",
        "后厨猛火爆炒_S998877.mp4",
    }
    assert sum(1 for kws in uploaded_keywords if "se7a41b" in kws) == 3
