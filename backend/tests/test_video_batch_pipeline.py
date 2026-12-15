from __future__ import annotations

import json
import subprocess
from pathlib import Path

import mongomock
import pytest
from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient

from app.config import Settings
from app.middleware import merchant_context_middleware
from app.routes import merchant_context, video_material_filters as routes
from app.services import maintenance
from app.services import video_filters as store
from app.services import video_probe
from app.services.material_filter_files import MaterialFilterFileError
from app.services.object_store import LocalObjectStore
from app.services.scoped_db import ScopedDatabase
from app.services.video_filters import VideoFilterError
from scripts.import_video_results import import_batches
from scripts.prepare_video_batches import prepare_batches

ORIGIN = "http://127.0.0.1:5173"


def _make_mp4(path: Path, *, duration: float = 4.0, width: int = 320, height: int = 240) -> None:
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


def _setup_env(tmp_path: Path, *, merchant_id: str = "m_duoyi"):
    raw = mongomock.MongoClient().db
    raw.merchants.insert_one({"_id": merchant_id, "name": "Duoyi"})
    maintenance.initialize(raw)
    settings = Settings(
        storage_dir=str(tmp_path / "storage"),
        am_bypass_local=True,
        social_media_origin=ORIGIN,
    )
    scoped_db = ScopedDatabase(raw, merchant_id)

    src_root = tmp_path / "smb_src"
    (src_root / "env").mkdir(parents=True)
    (src_root / "dishes").mkdir(parents=True)
    (src_root / "dup_dir").mkdir(parents=True)

    v1 = src_root / "env" / "hall.mp4"
    v2 = src_root / "dishes" / "fish.mp4"
    v2_dup = src_root / "dup_dir" / "fish_copy.mp4"
    _make_mp4(v1, duration=4.0)
    _make_mp4(v2, duration=6.0)
    v2_dup.write_bytes(v2.read_bytes())

    folder, _ = store.add_folder(scoped_db, str(src_root), readable_check=lambda _: None)
    menu = {
        "merchant_id": merchant_id,
        "menu_version": "v-test-1",
        "name_format": "zh_en",
        "items": [
            {"id": "dish_beef", "zh": "水煮牛肉", "en": "Boiled Beef"},
            {"id": "dish_lamb", "zh": "水煮羊肉", "en": "Boiled Lamb"},
            {"id": "dish_fish", "zh": "青花椒鱼", "en": "Green Peppercorn Fish"},
        ],
        "ambiguity_groups": [
            {"menu_ids": ["dish_beef", "dish_lamb"], "reason": "牛羊肉外观相近"}
        ],
    }
    scheme = store.create_scheme(
        scoped_db,
        settings,
        folder,
        name="离线测试方案",
        output_root=str(tmp_path / "out_root"),
        menu=menu,
    )
    return raw, scoped_db, settings, src_root, folder, scheme


def _build_api_client(raw, settings: Settings) -> TestClient:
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

    @web.exception_handler(MaterialFilterFileError)
    async def _mff_err(_, exc):
        return JSONResponse(status_code=exc.status_code, content={"error": {"code": exc.code, "message": exc.message}})

    return TestClient(web)


def _valid_segment(start: float, end: float, *, category: str = "菜品食物", menu_id: str | None = "dish_fish", naming_status: str = "matched") -> dict:
    return {
        "start_sec": start,
        "end_sec": end,
        "category": category,
        "naming_status": naming_status,
        "selected_menu_id": menu_id,
        "candidate_menu_ids": [menu_id] if menu_id else [],
        "name_zh": "青花椒鱼" if category == "菜品食物" else "餐厅热菜出餐",
        "name_en": "Green Peppercorn Fish" if naming_status == "matched" else None,
        "tags_zh": ["鱼片", "青花椒"],
        "tags_en": ["fish", "peppercorn"],
        "summary": "热气腾腾的镜头画面。",
        "actions": ["冒热气"],
        "shot_size": "特写",
        "camera_motion": "推近",
        "camera_angle": "高斜拍",
        "mood_lighting": ["暖光烟火气"],
        "suggested_roles": ["核心菜品展示"],
        "quality_score": 5,
        "audio_type": "烹饪现场声",
        "rules": [
            {"id": "empty_seating_scene", "verdict": "pass", "reason": "画面无空座。"},
            {"id": "crab_legs", "verdict": "pass", "reason": "未出现螃蟹腿。"},
        ],
    }


def test_prepare_batches_dedup_skip_processed_and_batching(tmp_path: Path):
    raw, db, settings, src_root, _, scheme = _setup_env(tmp_path)
    work_dir = tmp_path / "work"

    summary = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        batch_size=1,
        work_dir=work_dir,
    )
    assert summary["unique_items"] == 2
    assert summary["duplicates_found"] == 1
    # Only the colliding pair (fish.mp4 + fish_copy.mp4) triggered full SHA-256; hall.mp4 stayed on fast:<hash>.
    assert summary["full_sha256_computed"] == 2
    assert summary["total_batches"] == 2
    assert summary["total_contact_sheets"] == 2

    ctx = json.loads((work_dir / "scheme_context.json").read_text(encoding="utf-8"))
    assert [r["id"] for r in ctx["active_rules"]] == ["empty_seating_scene", "crab_legs"]
    assert len(ctx["menu"]["items"]) == 3

    dups = json.loads((work_dir / "duplicates.json").read_text(encoding="utf-8"))
    assert dups["total_duplicates"] == 1
    assert dups["items"][0]["relative_path"] == "dup_dir/fish_copy.mp4"
    assert dups["items"][0]["duplicate_of_rel_path"] == "dishes/fish.mp4"
    assert not dups["items"][0]["source_sha256"].startswith("fast:")

    m1 = json.loads((work_dir / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    m2 = json.loads((work_dir / "batch_002" / "manifest.json").read_text(encoding="utf-8"))
    all_items = {it["relative_path"]: it for it in m1["items"] + m2["items"]}
    assert all_items["env/hall.mp4"]["source_sha256"].startswith("fast:")
    assert not all_items["dishes/fish.mp4"]["source_sha256"].startswith("fast:")
    assert m1["item_count"] == 1
    item1 = m1["items"][0]
    assert Path(item1["frames_dir"]).is_dir()
    assert len(item1["sampled_frames"]) >= 4
    sheet_path = Path(item1["windows"][0]["contact_sheets"][0]["path"])
    assert sheet_path.is_file()

    # --full-sha256 forces streaming SHA-256 on every unique item too.
    work_dir_full = tmp_path / "work_full_sha"
    summary_full = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        full_sha256=True,
        work_dir=work_dir_full,
    )
    assert summary_full["full_sha256_computed"] == 3
    m_full = json.loads((work_dir_full / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    assert all(not it["source_sha256"].startswith("fast:") for it in m_full["items"])

    # Mark dishes/fish.mp4 as processed in DB with matching rule_signature -> skip_processed skips it.
    rule_sig = store.scheme_rule_signature(scheme)
    fish_manifest = all_items["dishes/fish.mp4"]
    from app.services.material_filter_files import SourceEntry

    store.upsert_file(
        db,
        scheme,
        SourceEntry(
            relative_path="dishes/fish.mp4",
            name="fish.mp4",
            size=fish_manifest["size"],
            mtime_ns=fish_manifest["mtime_ns"],
            absolute_path=str(src_root / "dishes" / "fish.mp4"),
        ),
        size=fish_manifest["size"],
        mtime_ns=fish_manifest["mtime_ns"],
        fast_hash=fish_manifest["fast_hash"],
        source_sha256=fish_manifest["source_sha256"],
        tech_info=fish_manifest["technical"],
        status="processed",
        rule_signature=rule_sig,
    )

    work_dir_2 = tmp_path / "work_skip"
    summary_skip = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        skip_processed=True,
        work_dir=work_dir_2,
    )
    assert summary_skip["skipped_processed"] == 1
    assert summary_skip["unique_items"] == 1

    # When rule_signature differs, skip_processed does not skip the changed-rule file.
    db[store.FILE_COLLECTION].update_one(
        {"scheme_id": scheme["_id"], "relative_path": "dishes/fish.mp4"},
        {"$set": {"rule_signature": "old_sig"}},
    )
    work_dir_3 = tmp_path / "work_noskip"
    summary_sig = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        skip_processed=True,
        files_list=["dishes/fish.mp4"],
        work_dir=work_dir_3,
    )
    assert summary_sig["unique_items"] == 1


def test_import_video_results_dry_run_partial_error_and_scoped_db_persist(monkeypatch, tmp_path: Path):
    raw, db, settings, _, _, scheme = _setup_env(tmp_path)
    work_dir = tmp_path / "work_import"
    prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        batch_size=15,
        work_dir=work_dir,
    )

    manifest = json.loads((work_dir / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    by_rel = {it["relative_path"]: it for it in manifest["items"]}
    fish_item = by_rel["dishes/fish.mp4"]
    hall_item = by_rel["env/hall.mp4"]

    # Build results.json:
    # - dishes/fish.mp4: valid menu item + partial dirty range that splits clean segments
    # - env/hall.mp4: intentionally invalid (missing summary) on first run to test partial failure isolation
    bad_results = {
        "batch_id": "batch_001",
        "model": "orca-antigravity-low",
        "items": [
            {
                "file_key": fish_item["file_key"],
                "relative_path": fish_item["relative_path"],
                "windows": [
                    {
                        "window_index": 0,
                        "dirty_ranges": [
                            {"start_sec": 2.4, "end_sec": 3.4, "rule_id": "empty_seating_scene", "verdict": "fail", "reason": "中段闪现空桌"}
                        ],
                        "segments": [
                            {
                                **_valid_segment(0.0, 6.0),
                                "rules": [
                                    {"id": "empty_seating_scene", "verdict": "fail", "reason": "2.4-3.4s 闪现空桌"},
                                    {"id": "crab_legs", "verdict": "pass", "reason": "无蟹腿"},
                                ],
                            }
                        ],
                    }
                ],
            },
            {
                "file_key": hall_item["file_key"],
                "relative_path": hall_item["relative_path"],
                "windows": [
                    {
                        "window_index": 0,
                        "dirty_ranges": [],
                        "segments": [{**_valid_segment(0.0, 4.0, category="餐厅环境", menu_id=None, naming_status="generated"), "summary": ""}],
                    }
                ],
            },
        ],
    }
    (work_dir / "batch_001" / "results.json").write_text(json.dumps(bad_results, ensure_ascii=False), encoding="utf-8")

    # 1. Dry-run validates without writing MongoDB or proxy files.
    dry_summary = import_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_dir,
        dry_run=True,
    )
    assert dry_summary["dry_run"] is True
    assert dry_summary["counters"]["processed"] == 1
    assert dry_summary["counters"]["errors"] == 1
    assert dry_summary["errors"][0]["relative_path"] == "env/hall.mp4"
    # [0.0, 2.0] pass, [2.4, 3.4] fail, [3.8, 6.0] pass -> 3 clips
    assert dry_summary["counters"]["clips_created"] == 3
    assert dry_summary["counters"]["dedup_skipped"] == 1
    assert raw[store.CLIP_COLLECTION].count_documents({}) == 0
    assert raw[store.FILE_COLLECTION].count_documents({}) == 0
    assert raw[store.RUN_COLLECTION].count_documents({}) == 0

    # 2. Real import succeeds for valid fish.mp4 while isolating invalid hall.mp4, without re-reading SMB for thumbnail!
    def _fail_extract(*args, **kwargs):
        raise AssertionError("Should use cached frames_dir instead of re-reading SMB for thumbnail")

    monkeypatch.setattr(video_probe, "extract_single_frame_jpeg", _fail_extract)

    real_summary = import_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_dir,
        dry_run=False,
    )
    assert real_summary["counters"]["processed"] == 1
    assert real_summary["counters"]["errors"] == 1
    assert real_summary["counters"]["clips_created"] == 3
    assert real_summary["counters"]["passed_clips"] == 2
    assert real_summary["counters"]["failed_clips"] == 1
    assert real_summary["counters"]["dedup_skipped"] == 1

    # Verify every Mongo document carries merchant_id via ScopedDatabase.
    clip_docs = list(raw[store.CLIP_COLLECTION].find({"scheme_id": scheme["_id"]}))
    assert len(clip_docs) == 3
    assert all(doc.get("merchant_id") == "m_duoyi" for doc in clip_docs)
    assert all(doc.get("model") == "orca-antigravity-low" for doc in clip_docs)
    assert all(doc.get("group_id") for doc in clip_docs)
    assert all(doc.get("duplicate_source_paths") == ["dup_dir/fish_copy.mp4"] for doc in clip_docs)

    file_docs = list(raw[store.FILE_COLLECTION].find({"scheme_id": scheme["_id"]}))
    assert len(file_docs) == 2
    assert all(doc.get("merchant_id") == "m_duoyi" for doc in file_docs)
    assert {d["status"] for d in file_docs} == {"processed", "dedup_skipped"}

    run_docs = list(raw[store.RUN_COLLECTION].find({"scheme_id": scheme["_id"]}))
    assert len(run_docs) == 1
    assert run_docs[0].get("merchant_id") == "m_duoyi"
    assert run_docs[0]["status"] == "succeeded"
    assert raw[store.SCHEME_COLLECTION].find_one({"_id": scheme["_id"]})["active_run_id"] is None

    # 3. FastAPI /clips, /thumbnail, and /proxy endpoints serve the imported records!
    client = _build_api_client(raw, settings)
    clips_res = client.get(f"/api/merchants/m_duoyi/video-material-filters/schemes/{scheme['_id']}/clips")
    assert clips_res.status_code == 200, clips_res.text
    payload = clips_res.json()
    assert payload["total"] == 3
    assert payload["counts"]["pass"] == 2
    assert payload["counts"]["fail"] == 1

    first_clip = payload["items"][0]
    thumb_res = client.get(first_clip["thumbnail_url"])
    assert thumb_res.status_code == 200
    assert thumb_res.headers["content-type"] == "image/jpeg"
    proxy_res = client.get(first_clip["proxy_url"])
    assert proxy_res.status_code == 200
    assert proxy_res.headers["content-type"] == "video/mp4"


def test_prepare_batches_fast_hash_collision_different_middle_bytes_keeps_both(monkeypatch, tmp_path: Path):
    raw, db, settings, src_root, _, scheme = _setup_env(tmp_path)
    work_dir = tmp_path / "work_collide"
    # Force compute_fast_hash to collide on all files to verify full SHA-256 disambiguates different files.
    monkeypatch.setattr(video_probe, "compute_fast_hash", lambda *args, **kwargs: "colliding_fast_hash")

    summary = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_dir,
    )
    assert summary["unique_items"] == 2
    assert summary["duplicates_found"] == 1
    assert summary["full_sha256_computed"] == 3
    m = json.loads((work_dir / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    assert len(m["items"]) == 2
    assert all(not it["source_sha256"].startswith("fast:") for it in m["items"])


def test_prepare_batches_stages_smb_once_generates_source_proxy_cleans_tmp_and_concurrent_workers(
    monkeypatch, tmp_path: Path
):
    raw, db, settings, src_root, _, scheme = _setup_env(tmp_path)
    src_root_norm = str(src_root)
    probe_inputs: list[str] = []
    real_probe = video_probe.probe_video

    def _spy_probe(path, *args, **kwargs):
        probe_inputs.append(str(path))
        return real_probe(path, *args, **kwargs)

    monkeypatch.setattr(video_probe, "probe_video", _spy_probe)

    work_w1 = tmp_path / "work_w1"
    s1 = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_w1,
        workers=1,
        hw_encoder="off",
        stage_source_locally=True,
    )
    assert s1["workers"] == 1
    assert s1["staged_local_copies"] == 2
    # Probing ran strictly on local staged temp files under .tmp, never on source_root.
    assert len(probe_inputs) == 2
    assert all(not p.startswith(src_root_norm) for p in probe_inputs)
    assert not (work_w1 / ".tmp").exists() or not any((work_w1 / ".tmp").iterdir())

    work_w2 = tmp_path / "work_w2"
    s2 = prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_w2,
        workers=2,
        hw_encoder="off",
        stage_source_locally=True,
    )
    assert s2["workers"] == 2
    assert s2["unique_items"] == 2
    assert not (work_w2 / ".tmp").exists() or not any((work_w2 / ".tmp").iterdir())

    m1 = json.loads((work_w1 / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    m2 = json.loads((work_w2 / "batch_001" / "manifest.json").read_text(encoding="utf-8"))
    assert [it["relative_path"] for it in m1["items"]] == [it["relative_path"] for it in m2["items"]]
    for it in m2["items"]:
        sp = Path(it["source_proxy_path"])
        assert sp.is_file() and sp.stat().st_size > 0
        sp_info = real_probe(sp)
        assert sp_info.codec_name == "h264"
        assert sp_info.pix_fmt == "yuv420p"

    # Verify temp staged source is deleted even if prefiltering fails mid-flight.
    work_err = tmp_path / "work_err"
    monkeypatch.setattr(
        video_probe,
        "run_local_prefilter",
        lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("boom")),
    )
    with pytest.raises(RuntimeError, match="boom"):
        prepare_batches(
            db,
            settings,
            merchant_id="m_duoyi",
            scheme_id=scheme["_id"],
            work_dir=work_err,
            workers=2,
            stage_source_locally=True,
        )
    assert not (work_err / ".tmp").exists() or not any((work_err / ".tmp").iterdir())


def test_import_batches_slices_from_local_source_proxy_and_legacy_fallback(monkeypatch, tmp_path: Path):
    raw, db, settings, src_root, _, scheme = _setup_env(tmp_path)
    work_dir = tmp_path / "work_slice"
    prepare_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_dir,
        workers=2,
        hw_encoder="off",
    )
    manifest_path = work_dir / "batch_001" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    by_rel = {it["relative_path"]: it for it in manifest["items"]}

    results_payload = {
        "batch_id": "batch_001",
        "model": "orca-antigravity-low",
        "items": [
            {
                "file_key": by_rel["dishes/fish.mp4"]["file_key"],
                "relative_path": "dishes/fish.mp4",
                "windows": [
                    {
                        "window_index": 0,
                        "dirty_ranges": [],
                        "segments": [_valid_segment(0.5, 3.5)],
                    }
                ],
            },
            {
                "file_key": by_rel["env/hall.mp4"]["file_key"],
                "relative_path": "env/hall.mp4",
                "windows": [
                    {
                        "window_index": 0,
                        "dirty_ranges": [],
                        "segments": [_valid_segment(0.0, 3.0, category="餐厅环境", menu_id=None, naming_status="generated")],
                    }
                ],
            },
        ],
    }
    (work_dir / "batch_001" / "results.json").write_text(
        json.dumps(results_payload, ensure_ascii=False), encoding="utf-8"
    )

    # Remove dishes/fish.mp4 source proxy to test legacy fallback on hall=cache vs fish=fallback,
    # AND prove hall.mp4 NEVER accesses src_root/env/hall.mp4 during import!
    (src_root / "env" / "hall.mp4").unlink()
    fish_proxy = Path(by_rel["dishes/fish.mp4"]["source_proxy_path"])
    fish_proxy.unlink()

    summary = import_batches(
        db,
        settings,
        merchant_id="m_duoyi",
        scheme_id=scheme["_id"],
        work_dir=work_dir,
        cleanup_source_proxies=True,
    )
    assert summary["counters"]["processed"] == 2
    assert summary["counters"]["errors"] == 0
    assert summary["proxy_from_local_cache"] == 1
    assert summary["proxy_from_source_fallback"] == 1
    assert summary["cleaned_source_proxies"] == 1
    assert "elapsed_sec" in summary and "proxy_transcode_sec" in summary
    assert not Path(by_rel["env/hall.mp4"]["source_proxy_path"]).exists()

    # Verify generated clip proxy MP4s are valid H.264 yuv420p.
    scheme_dir = store.scheme_directory(settings, scheme)
    for clip in raw[store.CLIP_COLLECTION].find({"scheme_id": scheme["_id"]}):
        clip_proxy = scheme_dir / clip["proxy_path"]
        assert clip_proxy.is_file()
        c_info = video_probe.probe_video(clip_proxy)
        assert c_info.codec_name == "h264"
        assert c_info.pix_fmt == "yuv420p"


def test_import_validate_item_windows_merges_continuous_long_shot_and_trims_overlap():
    from scripts.import_video_results import _validate_item_windows

    rules = [
        {"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""},
        {"id": "crab_legs", "text": "禁蟹腿", "interpretation": ""},
    ]
    manifest_item = {
        "file_key": "long_kitchen.mp4",
        "relative_path": "long_kitchen.mp4",
        "technical": {
            "duration_sec": 105.375,
            "width": 1920,
            "height": 1080,
            "codec_name": "h264",
            "pix_fmt": "yuv420p",
            "fps": 30.0,
            "has_audio": True,
            "audio_codec": "aac",
        },
        "audio_stats": {"has_audio": True, "mean_volume_db": -18.0, "max_volume_db": -2.0, "silence_ratio": 0.0},
        "scene_cuts": [],
        "windows": [
            {"window_index": 0, "start_sec": 0.0, "end_sec": 36.0, "prefilter_bad_ranges": [], "scene_cuts": []},
            {"window_index": 1, "start_sec": 32.0, "end_sec": 68.0, "prefilter_bad_ranges": [], "scene_cuts": []},
            {"window_index": 2, "start_sec": 64.0, "end_sec": 105.38, "prefilter_bad_ranges": [], "scene_cuts": []},
        ],
    }
    result_item = {
        "file_key": "long_kitchen.mp4",
        "relative_path": "long_kitchen.mp4",
        "windows": [
            {
                "window_index": 0,
                "dirty_ranges": [],
                "segments": [
                    {**_valid_segment(0.0, 15.0, category="后厨烹饪", menu_id=None, naming_status="generated"), "name_zh": "现切牛肉前段"},
                    {**_valid_segment(15.0, 36.0, category="后厨烹饪", menu_id=None, naming_status="generated"), "name_zh": "现切牛肉中前段"},
                ],
            },
            {
                "window_index": 1,
                "dirty_ranges": [],
                "segments": [
                    {**_valid_segment(32.0, 50.0, category="后厨烹饪", menu_id=None, naming_status="generated"), "name_zh": "现切牛肉中段"},
                    {**_valid_segment(50.0, 68.0, category="后厨烹饪", menu_id=None, naming_status="generated"), "name_zh": "现切牛肉中后段"},
                ],
            },
            {
                "window_index": 2,
                "dirty_ranges": [],
                "segments": [
                    {**_valid_segment(64.0, 105.38, category="后厨烹饪", menu_id=None, naming_status="generated"), "name_zh": "现切牛肉尾段"},
                ],
            },
        ],
    }

    info, _, segments = _validate_item_windows(
        manifest_item,
        result_item,
        rules=rules,
        menu=None,
        actual_model="test-model",
    )
    assert len(segments) == 1
    assert segments[0].start_sec == 0.0
    assert segments[0].end_sec == 105.38
    assert segments[0].duration_sec == 105.38
    assert video_probe.is_full_untrimmed_clip(info, start_sec=segments[0].start_sec, end_sec=segments[0].end_sec) is True
