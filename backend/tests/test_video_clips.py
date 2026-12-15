from __future__ import annotations

from pathlib import Path
import time

from fastapi import APIRouter, FastAPI
from fastapi.responses import JSONResponse
from fastapi.testclient import TestClient
import mongomock

from app.config import Settings
from app.middleware import merchant_context_middleware
from app.routes import merchant_context, video_clips as routes
from app.services import maintenance
from app.services import video_clips as service
from app.services.object_store import LocalObjectStore
from app.services.video_clips import VideoClipError

ORIGIN = "http://127.0.0.1:5173"
WRITE_HEADERS = {"Origin": ORIGIN, "X-Media-Request": "1"}


def _full_dimensions(**overrides: str) -> dict[str, str]:
    base = {
        "subject": "红油水煮鱼 Crispy Fish",
        "action": "热油泼淋冒热气",
        "scene": "暖光中餐桌面",
        "framing": "特写",
        "movement": "缓慢推近",
        "composition": "居中饱满",
        "mood": "诱人烟火气",
        "angle": "高斜拍 45度",
        "subject_motion": "汤汁微沸",
        "lighting": "暖色顶光均匀",
        "focus": "主体锐利清晰",
        "occlusion": "无遮挡",
        "stability": "稳定流畅",
        "people": "采样未见",
        "text": "采样未见",
        "crop": "主体居中可固定竖裁",
    }
    base.update(overrides)
    return base


def _sample_clip(**overrides):
    doc = {
        "_id": "clip_c7949_01",
        "media_id": "C7949",
        "start_sec": 0.5,
        "end_sec": 4.2,
        "cover_sec": 1.6,
        "roles": ["DISPLAY"],
        "summary": "红油水煮鱼特写，热气腾腾",
        "limits": ["画面边缘带蟹腿需避开"],
        "vertical_crop": "FIXED_CROP",
        "dimensions": _full_dimensions(),
        "group_id": "grp_c7949_01",
        "status": "REVIEW_NEEDED",
        "reason": "右下角疑似有空桌需核对",
        "media_name": "C7949.MP4",
        "video_duration_sec": 10.0,
        "orientation": "landscape",
        "proxy_video_path": "",
        "cover_image_path": "",
        "batch_tag": "pilot10",
    }
    doc.update(overrides)
    return doc


def _build_client(tmp_path: Path, *, local: bool = True) -> tuple[TestClient, object]:
    raw = mongomock.MongoClient().db
    raw.merchants.insert_one({"_id": "m1", "name": "SeeJoy"})
    raw.merchants.insert_one({"_id": "m2", "name": "Other"})
    maintenance.initialize(raw)
    settings = Settings(
        storage_dir=str(tmp_path / "storage"),
        am_bypass_local=local,
        social_media_origin=ORIGIN if local else "https://social-media.connexup-uat.net",
        core_ai_api_key="test-key",
    )
    web = FastAPI()
    web.state.raw_db = raw
    web.state.db = raw
    web.state.settings = settings
    web.state.am = object()
    web.state.local_store = LocalObjectStore(settings.storage_path / "objects")
    web.middleware("http")(merchant_context_middleware)
    router = APIRouter(prefix="/api/merchants/{merchant_id}")
    router.include_router(merchant_context.router)
    router.include_router(routes.router)
    web.include_router(router)

    @web.exception_handler(VideoClipError)
    async def _handle(_, exc: VideoClipError):
        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    return TestClient(web), raw


def test_compute_search_tokens_positive_only_and_placeholder_filtering():
    dims = _full_dimensions(
        subject="锅包肉 Crispy Pork",
        action="采样未见",
        scene="中餐桌 未知",
        mood="不适用 诱人",
        occlusion="蟹腿遮挡",
    )
    tokens = service.compute_search_tokens("酸甜锅包肉端上桌", dims)

    # Positive Chinese unigrams + adjacent bigrams
    for expected in ("酸", "甜", "锅", "包", "肉", "酸甜", "锅包", "包肉", "中餐", "餐桌", "诱人"):
        assert expected in tokens
    # Positive English lowercased whole words
    assert "crispy" in tokens
    assert "pork" in tokens
    # Placeholders must be stripped completely
    for forbidden in ("采样", "未见", "未知", "不适", "适用", "采", "未", "知", "适"):
        assert forbidden not in tokens
    # Non-positive dimension values must NOT be tokenized
    assert "蟹腿" not in tokens
    assert "遮挡" not in tokens


def test_batch_upsert_validation_and_replace_existing(tmp_path: Path):
    client, _ = _build_client(tmp_path)

    # Invalid time range: cover_sec >= end_sec
    bad_time = _sample_clip(start_sec=1.0, cover_sec=4.2, end_sec=4.2)
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [bad_time]},
    )
    assert resp.status_code == 422

    # Invalid roles enum
    bad_role = _sample_clip(roles=["INVALID_ROLE"])
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [bad_role]},
    )
    assert resp.status_code == 422

    # Empty roles array rejected
    empty_roles = _sample_clip(roles=[])
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [empty_roles]},
    )
    assert resp.status_code == 422

    # More than 2 roles rejected
    too_many_roles = _sample_clip(roles=["DISPLAY", "OPENING", "DETAIL"])
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [too_many_roles]},
    )
    assert resp.status_code == 422

    # Missing both roles and legacy role rejected
    no_roles = _sample_clip()
    no_roles.pop("roles")
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [no_roles]},
    )
    assert resp.status_code == 422

    # Invalid vertical_crop enum
    bad_crop = _sample_clip(vertical_crop="BAD_CROP")
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [bad_crop]},
    )
    assert resp.status_code == 422

    # Valid batch insert: 1 role, 2 roles (primary+secondary), and deduplicated roles preserving order
    c1 = _sample_clip(
        _id="clip_1",
        media_id="C7949",
        start_sec=0.0,
        cover_sec=1.0,
        end_sec=3.0,
        roles=["DISPLAY"],
        status="APPROVED",
    )
    c2 = _sample_clip(
        _id="clip_2",
        media_id="C7949",
        start_sec=3.0,
        cover_sec=4.0,
        end_sec=6.0,
        roles=["DISPLAY", "OPENING", "DISPLAY"],
        status="REVIEW_NEEDED",
    )
    c3 = _sample_clip(
        _id="clip_3",
        media_id="C8001",
        start_sec=0.0,
        cover_sec=0.5,
        end_sec=2.5,
        roles=["DETAIL", "DETAIL"],
        status="EXCLUDED",
        media_name="C8001.MP4",
    )
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [c1, c2, c3]},
    )
    assert resp.status_code == 200
    body = resp.json()
    assert body["upserted_count"] == 3
    assert set(body["replaced_media_ids"]) == {"C7949", "C8001"}
    by_id = {item["_id"]: item for item in body["items"]}
    assert by_id["clip_1"]["roles"] == ["DISPLAY"]
    assert by_id["clip_2"]["roles"] == ["DISPLAY", "OPENING"]
    assert by_id["clip_3"]["roles"] == ["DETAIL"]
    assert "role" not in by_id["clip_1"]
    assert "role" not in by_id["clip_2"]

    # Replace only C7949 with a single new clip; C8001 must remain untouched
    c1_new = _sample_clip(_id="clip_1_v2", media_id="C7949", start_sec=0.2, cover_sec=1.2, end_sec=3.5, status="APPROVED")
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [c1_new]},
    )
    assert resp.status_code == 200

    search_resp = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={},
    )
    assert search_resp.status_code == 200
    search_data = search_resp.json()
    ids = {item["_id"] for item in search_data["items"]}
    assert ids == {"clip_1_v2", "clip_3"}
    assert search_data["counts"] == {
        "ALL": 2,
        "REVIEW_NEEDED": 0,
        "APPROVED": 1,
        "EXCLUDED": 1,
    }


def test_search_positive_tokens_filters_and_merchant_isolation(tmp_path: Path):
    client, _ = _build_client(tmp_path)

    video_file = tmp_path / "C7949.mp4"
    cover_file = tmp_path / "cover.jpg"
    video_file.write_bytes(b"0123456789abcdefghijklmnopqrstuvwxyz" * 4)
    cover_file.write_bytes(b"\xff\xd8\xff\xe0FAKEJPEG")

    c1 = _sample_clip(
        _id="clip_a",
        media_id="C7949",
        summary="红油水煮鱼特写",
        limits=["不要带蟹腿"],
        reason="右下角疑似有空桌",
        roles=["DETAIL", "OPENING"],
        vertical_crop="TRACK_CROP",
        status="REVIEW_NEEDED",
        group_id="grp_fish_1",
        proxy_video_path=str(video_file),
        cover_image_path=str(cover_file),
        batch_tag="pilot10",
    )
    c2 = _sample_clip(
        _id="clip_b",
        media_id="C8002",
        media_name="C8002.MP4",
        summary="外景门头航拍",
        dimensions=_full_dimensions(subject="门店招牌", action="慢摇展示", scene="傍晚街景", mood="温暖高级"),
        limits=[],
        reason=None,
        roles=["OPENING"],
        vertical_crop="NATIVE_VERTICAL",
        status="APPROVED",
        group_id="grp_store_1",
        batch_tag="pilot20",
    )
    client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [c1, c2]},
    )

    # Empty POST body should succeed with 200
    empty_resp = client.post("/api/merchants/m1/video-clips/search", headers=WRITE_HEADERS)
    assert empty_resp.status_code == 200
    assert len(empty_resp.json()["items"]) == 2
    assert empty_resp.json()["counts"] == {
        "ALL": 2,
        "REVIEW_NEEDED": 1,
        "APPROVED": 1,
        "EXCLUDED": 0,
    }

    # Positive search_tokens match works (English word in dimensions.subject)
    res_crispy = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "crispy"},
    ).json()
    assert [i["_id"] for i in res_crispy["items"]] == ["clip_a"]
    assert res_crispy["items"][0]["proxy_video_url"] == "/api/merchants/m1/video-clips/media/clip_a/video"
    assert res_crispy["items"][0]["cover_image_url"] == "/api/merchants/m1/video-clips/media/clip_a/cover"

    # Negative words in limits / reason MUST NOT match search_tokens
    res_crab = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "蟹腿"},
    ).json()
    assert res_crab["items"] == []

    res_empty_table = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "空桌"},
    ).json()
    assert res_empty_table["items"] == []

    # Filtering by secondary role roles[1] matches both clip_a (secondary OPENING) and clip_b (primary OPENING)
    assert [
        i["_id"]
        for i in client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"roles": ["OPENING"]},
        ).json()["items"]
    ] == ["clip_a", "clip_b"]

    # Keyword + secondary role intersection (search_tokens + roles)
    assert [
        i["_id"]
        for i in client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"query": "crispy", "roles": ["OPENING"]},
        ).json()["items"]
    ] == ["clip_a"]

    assert (
        client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"query": "crispy", "roles": ["CONTEXT"]},
        ).json()["items"]
        == []
    )

    # Filtering by legacy role param, vertical_crop, batch_tag, status, group_id, media_name
    assert [
        i["_id"]
        for i in client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"role": "OPENING", "vertical_crop": "NATIVE_VERTICAL", "batch_tag": "pilot20"},
        ).json()["items"]
    ] == ["clip_b"]

    assert [
        i["_id"]
        for i in client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"query": "grp_store_1"},
        ).json()["items"]
    ] == ["clip_b"]

    # Merchant isolation: m2 sees 0 items
    m2_res = client.post(
        "/api/merchants/m2/video-clips/search",
        headers=WRITE_HEADERS,
        json={},
    ).json()
    assert m2_res["items"] == []
    assert m2_res["counts"]["ALL"] == 0


def test_review_updates_status_roles_tokens_and_timestamp(tmp_path: Path):
    client, raw = _build_client(tmp_path)
    clip = _sample_clip(_id="clip_rev", summary="初版描述", status="REVIEW_NEEDED", reason="需确认")
    upserted = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [clip]},
    ).json()["items"][0]
    old_updated = upserted["updated_time"]
    time.sleep(0.02)

    reviewed = client.put(
        "/api/merchants/m1/video-clips/clip_rev/review",
        headers=WRITE_HEADERS,
        json={
            "status": "APPROVED",
            "reason": None,
            "roles": ["DISPLAY", "OPENING", "DISPLAY"],
            "summary": "酸菜鱼端盘展示",
            "dimensions": {"subject": "酸菜鱼 Sauerkraut Fish"},
            "limits": ["尾部略晃"],
        },
    )
    assert reviewed.status_code == 200
    data = reviewed.json()
    assert data["status"] == "APPROVED"
    assert data["reason"] is None
    assert data["roles"] == ["DISPLAY", "OPENING"]
    assert "role" not in data
    assert data["summary"] == "酸菜鱼端盘展示"
    assert data["dimensions"]["subject"] == "酸菜鱼 Sauerkraut Fish"
    assert data["dimensions"]["framing"] == "特写"  # untouched dimension preserved
    assert data["updated_time"] != old_updated
    assert "酸菜" in data["search_tokens"]
    assert "sauerkraut" in data["search_tokens"]
    assert "尾部" not in data["search_tokens"]  # limits excluded

    stored = raw.media_video_clips.find_one({"_id": "clip_rev"})
    assert stored["roles"] == ["DISPLAY", "OPENING"]
    assert "role" not in stored

    # Invalid review roles rejected (>2 and empty)
    bad_many = client.put(
        "/api/merchants/m1/video-clips/clip_rev/review",
        headers=WRITE_HEADERS,
        json={"roles": ["DISPLAY", "OPENING", "RESULT"]},
    )
    assert bad_many.status_code == 422

    bad_empty = client.put(
        "/api/merchants/m1/video-clips/clip_rev/review",
        headers=WRITE_HEADERS,
        json={"roles": []},
    )
    assert bad_empty.status_code == 422


def test_legacy_role_input_and_document_compatibility(tmp_path: Path):
    client, raw = _build_client(tmp_path)

    # 1) batch-upsert with legacy `role` only -> normalized to `roles: [role]` and no `role` stored
    legacy_input = _sample_clip(_id="clip_legacy_in", media_id="C9001", media_name="C9001.MP4")
    legacy_input.pop("roles")
    legacy_input["role"] = "RESULT"
    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [legacy_input]},
    )
    assert resp.status_code == 200
    out = resp.json()["items"][0]
    assert out["roles"] == ["RESULT"]
    assert "role" not in out
    stored_in = raw.media_video_clips.find_one({"_id": "clip_legacy_in"})
    assert stored_in["roles"] == ["RESULT"]
    assert "role" not in stored_in

    # 2) batch-upsert with both `roles` and `role` -> prefers `roles`
    both_input = _sample_clip(
        _id="clip_both_in",
        media_id="C9002",
        media_name="C9002.MP4",
        roles=["MOVEMENT", "TRANSITION"],
        role="OPENING",
    )
    resp_both = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [both_input]},
    )
    assert resp_both.status_code == 200
    assert resp_both.json()["items"][0]["roles"] == ["MOVEMENT", "TRANSITION"]

    # 3) Legacy DB document that only has `role` (no `roles`)
    raw.media_video_clips.insert_one(
        {
            "_id": "clip_legacy_doc",
            "merchant_id": "m1",
            "media_id": "C9003",
            "start_sec": 0.0,
            "end_sec": 3.0,
            "cover_sec": 1.0,
            "role": "CONTEXT",
            "summary": "门店大堂全景",
            "limits": [],
            "vertical_crop": "LANDSCAPE_ONLY",
            "dimensions": _full_dimensions(subject="门店大堂", action="慢摇", scene="餐厅全景", mood="明亮"),
            "search_tokens": service.compute_search_tokens("门店大堂全景", _full_dimensions(subject="门店大堂")),
            "group_id": "grp_legacy",
            "status": "REVIEW_NEEDED",
            "reason": None,
            "updated_time": "2026-01-01T00:00:00Z",
            "deleted_time": None,
            "media_name": "C9003.MP4",
            "video_duration_sec": 8.0,
            "orientation": "landscape",
            "proxy_video_path": "",
            "cover_image_path": "",
            "batch_tag": "legacy",
        }
    )

    # Search without query using `roles` finds legacy doc and outputs normalized `roles`
    search_legacy = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"roles": ["CONTEXT"]},
    )
    assert search_legacy.status_code == 200
    items = search_legacy.json()["items"]
    assert [i["_id"] for i in items] == ["clip_legacy_doc"]
    assert items[0]["roles"] == ["CONTEXT"]
    assert "role" not in items[0]

    # Search with keyword + roles also finds legacy doc
    search_kw_legacy = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "大堂", "roles": ["CONTEXT"]},
    )
    assert [i["_id"] for i in search_kw_legacy.json()["items"]] == ["clip_legacy_doc"]

    # Review with legacy `role` input updates `roles` and `$unset`s `role` in MongoDB
    rev_legacy = client.put(
        "/api/merchants/m1/video-clips/clip_legacy_doc/review",
        headers=WRITE_HEADERS,
        json={"role": "OPENING", "status": "APPROVED"},
    )
    assert rev_legacy.status_code == 200
    assert rev_legacy.json()["roles"] == ["OPENING"]
    assert "role" not in rev_legacy.json()
    stored_legacy = raw.media_video_clips.find_one({"_id": "clip_legacy_doc"})
    assert stored_legacy["roles"] == ["OPENING"]
    assert "role" not in stored_legacy


def test_ensure_indexes_rebuilds_legacy_role_index():
    from app.main import _initialize_indexes

    raw = mongomock.MongoClient().db
    # Seed legacy indexes (old single-value role index + old primary filter index)
    raw.media_video_clips.create_index(
        [("merchant_id", 1), ("deleted_time", 1), ("status", 1), ("role", 1), ("vertical_crop", 1), ("updated_time", -1)],
        name="idx_legacy_role",
    )
    raw.media_video_clips.create_index(
        [("merchant_id", 1), ("deleted_time", 1), ("status", 1), ("updated_time", -1)]
    )

    _initialize_indexes(raw)
    # Re-running is idempotent
    service.ensure_indexes(raw)

    index_keys = {
        tuple((k, int(v)) for k, v in idx["key"].items())
        for idx in raw.media_video_clips.list_indexes()
        if idx["name"] != "_id_"
    }
    assert tuple(service.PRIMARY_FILTER_INDEX_KEYS) in index_keys
    assert (("merchant_id", 1), ("search_tokens", 1)) in index_keys
    # Legacy single-value `role` index was dropped
    assert not any("role" in {k for k, _ in key_spec} for key_spec in index_keys)


def test_media_endpoint_supports_http_range_and_cover(tmp_path: Path):
    client, _ = _build_client(tmp_path)
    video_bytes = b"ABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789" * 10
    cover_bytes = b"\xff\xd8\xff\xe0COVERDATA"
    video_file = tmp_path / "proxy.mp4"
    cover_file = tmp_path / "cover.jpg"
    video_file.write_bytes(video_bytes)
    cover_file.write_bytes(cover_bytes)

    clip = _sample_clip(
        _id="clip_media",
        proxy_video_path=str(video_file),
        cover_image_path=str(cover_file),
    )
    client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [clip]},
    )

    # Full cover image
    cover_resp = client.get("/api/merchants/m1/video-clips/media/clip_media/cover")
    assert cover_resp.status_code == 200
    assert cover_resp.content == cover_bytes
    assert cover_resp.headers["content-type"].startswith("image/jpeg")

    # Video Range request -> HTTP 206 Partial Content
    range_resp = client.get(
        "/api/merchants/m1/video-clips/media/clip_media/video",
        headers={"Range": "bytes=0-15"},
    )
    assert range_resp.status_code == 206
    assert range_resp.headers.get("accept-ranges") == "bytes"
    assert range_resp.headers.get("content-range") == f"bytes 0-15/{len(video_bytes)}"
    assert range_resp.content == video_bytes[:16]

    # Invalid kind -> 400
    bad_kind = client.get("/api/merchants/m1/video-clips/media/clip_media/audio")
    assert bad_kind.status_code == 400


def test_nullable_group_id_upsert_review_and_exclude_group_ids(tmp_path: Path):
    client, raw = _build_client(tmp_path)

    # 1) batch-upsert: omitted, None, blank string, and EXCLUDED all normalize group_id to None
    omitted_group = _sample_clip(_id="clip_g_omit", media_id="M1", media_name="M1.MP4", status="APPROVED")
    omitted_group.pop("group_id")

    null_group = _sample_clip(
        _id="clip_g_null",
        media_id="M2",
        media_name="M2.MP4",
        group_id=None,
        status="APPROVED",
        summary="清蒸鲈鱼特写",
    )
    blank_group = _sample_clip(
        _id="clip_g_blank",
        media_id="M3",
        media_name="M3.MP4",
        group_id="   ",
        status="REVIEW_NEEDED",
    )
    excluded_with_group = _sample_clip(
        _id="clip_g_excl",
        media_id="M4",
        media_name="M4.MP4",
        group_id="grp_should_clear",
        status="EXCLUDED",
    )
    mutex_a = _sample_clip(
        _id="clip_g_a",
        media_id="M5",
        media_name="M5.MP4",
        group_id=" grp_mutex_a ",
        status="APPROVED",
    )
    mutex_b = _sample_clip(
        _id="clip_g_b",
        media_id="M6",
        media_name="M6.MP4",
        group_id="grp_mutex_b",
        status="APPROVED",
    )

    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={
            "replace_existing": True,
            "clips": [
                omitted_group,
                null_group,
                blank_group,
                excluded_with_group,
                mutex_a,
                mutex_b,
            ],
        },
    )
    assert resp.status_code == 200
    by_id = {item["_id"]: item for item in resp.json()["items"]}
    assert by_id["clip_g_omit"]["group_id"] is None
    assert by_id["clip_g_null"]["group_id"] is None
    assert by_id["clip_g_blank"]["group_id"] is None
    assert by_id["clip_g_excl"]["group_id"] is None
    assert by_id["clip_g_a"]["group_id"] == "grp_mutex_a"
    assert by_id["clip_g_b"]["group_id"] == "grp_mutex_b"

    for cid in ("clip_g_omit", "clip_g_null", "clip_g_blank", "clip_g_excl"):
        stored = raw.media_video_clips.find_one({"_id": cid})
        assert stored["group_id"] is None

    # Insert a legacy doc with empty string group_id and another missing group_id
    raw.media_video_clips.insert_one(
        {
            "_id": "clip_g_legacy_empty",
            "merchant_id": "m1",
            "media_id": "M7",
            "media_name": "M7.MP4",
            "start_sec": 0.0,
            "end_sec": 2.0,
            "cover_sec": 0.5,
            "roles": ["DISPLAY"],
            "summary": "历史空串组号",
            "limits": [],
            "vertical_crop": "FIXED_CROP",
            "dimensions": _full_dimensions(),
            "search_tokens": service.compute_search_tokens("历史空串组号", _full_dimensions()),
            "group_id": "",
            "status": "APPROVED",
            "reason": None,
            "updated_time": "2026-01-01T00:00:00Z",
            "deleted_time": None,
            "video_duration_sec": 5.0,
            "orientation": "landscape",
            "proxy_video_path": "",
            "cover_image_path": "",
            "batch_tag": None,
        }
    )

    # 2) POST /search returns group_id: None normally and keyword search works with None group_id
    kw_resp = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "清蒸鲈鱼"},
    )
    assert kw_resp.status_code == 200
    assert [i["_id"] for i in kw_resp.json()["items"]] == ["clip_g_null"]
    assert kw_resp.json()["items"][0]["group_id"] is None

    # 3) exclude_group_ids must ONLY exclude matching non-empty group_id and NEVER drop group_id: None / ""
    excl_resp = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"exclude_group_ids": ["grp_mutex_a", None, "", "   "]},
    )
    assert excl_resp.status_code == 200
    excl_items = excl_resp.json()["items"]
    excl_ids = {item["_id"] for item in excl_items}
    assert "clip_g_a" not in excl_ids
    assert {
        "clip_g_omit",
        "clip_g_null",
        "clip_g_blank",
        "clip_g_excl",
        "clip_g_b",
        "clip_g_legacy_empty",
    }.issubset(excl_ids)
    legacy_out = next(item for item in excl_items if item["_id"] == "clip_g_legacy_empty")
    assert legacy_out["group_id"] is None

    # 4) review: clearing group_id via null / blank string, and status=EXCLUDED clears group_id
    clear_via_null = client.put(
        "/api/merchants/m1/video-clips/clip_g_a/review",
        headers=WRITE_HEADERS,
        json={"group_id": None},
    )
    assert clear_via_null.status_code == 200
    assert clear_via_null.json()["group_id"] is None
    assert raw.media_video_clips.find_one({"_id": "clip_g_a"})["group_id"] is None

    set_then_blank = client.put(
        "/api/merchants/m1/video-clips/clip_g_a/review",
        headers=WRITE_HEADERS,
        json={"group_id": "grp_restored"},
    )
    assert set_then_blank.status_code == 200
    assert set_then_blank.json()["group_id"] == "grp_restored"

    cleared_blank = client.put(
        "/api/merchants/m1/video-clips/clip_g_a/review",
        headers=WRITE_HEADERS,
        json={"group_id": "   "},
    )
    assert cleared_blank.status_code == 200
    assert cleared_blank.json()["group_id"] is None

    excl_review = client.put(
        "/api/merchants/m1/video-clips/clip_g_b/review",
        headers=WRITE_HEADERS,
        json={"status": "EXCLUDED"},
    )
    assert excl_review.status_code == 200
    assert excl_review.json()["status"] == "EXCLUDED"
    assert excl_review.json()["group_id"] is None
    assert raw.media_video_clips.find_one({"_id": "clip_g_b"})["group_id"] is None


def test_transcript_normalization_search_tokens_has_speech_and_review(tmp_path: Path):
    client, raw = _build_client(tmp_path)

    # 1) Token cap at 350 still holds when transcript is long
    long_transcript = " ".join(f"word{i}" for i in range(420))
    capped_tokens = service.compute_search_tokens(
        "水煮鱼展示",
        _full_dimensions(),
        transcript=long_transcript,
    )
    assert len(capped_tokens) == service.MAX_SEARCH_TOKENS

    # 2) batch-upsert normalization: trimmed text, blank/empty/None/omitted -> None
    c_speech_en = _sample_clip(
        _id="clip_speech_en",
        media_id="S1",
        media_name="S1.MP4",
        summary="门店经理出镜介绍",
        dimensions=_full_dimensions(subject="门店经理", action="微笑介绍", scene="餐厅前厅", mood="亲切专业"),
        transcript="  Welcome to SeeJoy! I'm the manager, try our signature soup.\n欢迎品尝招牌老汤！  ",
        status="APPROVED",
    )
    c_blank = _sample_clip(
        _id="clip_speech_blank",
        media_id="S2",
        media_name="S2.MP4",
        summary="纯空镜桌面",
        transcript="   \n\t  ",
        status="APPROVED",
    )
    c_empty = _sample_clip(
        _id="clip_speech_empty",
        media_id="S3",
        media_name="S3.MP4",
        summary="纯菜品慢摇",
        transcript="",
        status="REVIEW_NEEDED",
    )
    c_omitted = _sample_clip(
        _id="clip_speech_omitted",
        media_id="S4",
        media_name="S4.MP4",
        summary="无口播字段切片",
        status="APPROVED",
    )

    resp = client.post(
        "/api/merchants/m1/video-clips/batch-upsert",
        headers=WRITE_HEADERS,
        json={"replace_existing": True, "clips": [c_speech_en, c_blank, c_empty, c_omitted]},
    )
    assert resp.status_code == 200
    by_id = {item["_id"]: item for item in resp.json()["items"]}
    assert (
        by_id["clip_speech_en"]["transcript"]
        == "Welcome to SeeJoy! I'm the manager, try our signature soup.\n欢迎品尝招牌老汤！"
    )
    for token in ("welcome", "manager", "soup", "招牌", "老汤", "汤"):
        assert token in by_id["clip_speech_en"]["search_tokens"]
    assert by_id["clip_speech_blank"]["transcript"] is None
    assert by_id["clip_speech_empty"]["transcript"] is None
    assert by_id["clip_speech_omitted"]["transcript"] is None
    for cid in ("clip_speech_blank", "clip_speech_empty", "clip_speech_omitted"):
        assert raw.media_video_clips.find_one({"_id": cid})["transcript"] is None

    # Insert a legacy doc without `transcript` field at all
    raw.media_video_clips.insert_one(
        {
            "_id": "clip_legacy_no_transcript",
            "merchant_id": "m1",
            "media_id": "S5",
            "media_name": "S5.MP4",
            "start_sec": 0.0,
            "end_sec": 2.5,
            "cover_sec": 1.0,
            "roles": ["DISPLAY"],
            "summary": "历史旧切片无口播字段",
            "limits": [],
            "vertical_crop": "FIXED_CROP",
            "dimensions": _full_dimensions(),
            "search_tokens": service.compute_search_tokens("历史旧切片无口播字段", _full_dimensions()),
            "group_id": None,
            "status": "APPROVED",
            "reason": None,
            "updated_time": "2026-01-01T00:00:00Z",
            "deleted_time": None,
            "video_duration_sec": 6.0,
            "orientation": "landscape",
            "proxy_video_path": "",
            "cover_image_path": "",
            "batch_tag": None,
        }
    )

    # 3) Search hits English and Chinese keywords from transcript
    for kw in ("welcome", "manager", "soup", "老汤", "招牌老汤"):
        hit = client.post(
            "/api/merchants/m1/video-clips/search",
            headers=WRITE_HEADERS,
            json={"query": kw},
        )
        assert hit.status_code == 200
        assert [i["_id"] for i in hit.json()["items"]] == ["clip_speech_en"]

    # 4) has_speech filter: True / False / None (including legacy doc defaulting to transcript=None)
    speech_true = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"has_speech": True},
    )
    assert speech_true.status_code == 200
    assert [i["_id"] for i in speech_true.json()["items"]] == ["clip_speech_en"]

    speech_false = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"has_speech": False},
    )
    assert speech_false.status_code == 200
    false_items = speech_false.json()["items"]
    assert {i["_id"] for i in false_items} == {
        "clip_speech_blank",
        "clip_speech_empty",
        "clip_speech_omitted",
        "clip_legacy_no_transcript",
    }
    legacy_out = next(i for i in false_items if i["_id"] == "clip_legacy_no_transcript")
    assert legacy_out["transcript"] is None

    speech_all = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={},
    )
    assert speech_all.status_code == 200
    assert len(speech_all.json()["items"]) == 5

    # 5) review updating transcript recomputes search_tokens, and clearing removes transcript tokens
    rev_set = client.put(
        "/api/merchants/m1/video-clips/clip_speech_blank/review",
        headers=WRITE_HEADERS,
        json={"transcript": "  Chef recommends spicy broth 招牌麻辣锅底  "},
    )
    assert rev_set.status_code == 200
    rev_set_data = rev_set.json()
    assert rev_set_data["transcript"] == "Chef recommends spicy broth 招牌麻辣锅底"
    for token in ("chef", "broth", "麻辣", "锅底"):
        assert token in rev_set_data["search_tokens"]

    # Updating summary alone must retain existing transcript tokens
    rev_summary = client.put(
        "/api/merchants/m1/video-clips/clip_speech_blank/review",
        headers=WRITE_HEADERS,
        json={"summary": "主厨推荐桌面镜头"},
    )
    assert rev_summary.status_code == 200
    assert "broth" in rev_summary.json()["search_tokens"]
    assert "主厨" in rev_summary.json()["search_tokens"]

    # Search now hits the newly reviewed transcript clip
    hit_broth = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "broth", "has_speech": True},
    )
    assert [i["_id"] for i in hit_broth.json()["items"]] == ["clip_speech_blank"]

    # Clearing transcript via whitespace normalizes to None and drops old transcript tokens
    rev_clear = client.put(
        "/api/merchants/m1/video-clips/clip_speech_blank/review",
        headers=WRITE_HEADERS,
        json={"transcript": "   "},
    )
    assert rev_clear.status_code == 200
    assert rev_clear.json()["transcript"] is None
    assert "broth" not in rev_clear.json()["search_tokens"]
    assert "麻辣" not in rev_clear.json()["search_tokens"]
    assert raw.media_video_clips.find_one({"_id": "clip_speech_blank"})["transcript"] is None

    # Searching old transcript keyword no longer matches
    hit_after_clear = client.post(
        "/api/merchants/m1/video-clips/search",
        headers=WRITE_HEADERS,
        json={"query": "broth"},
    )
    assert hit_after_clear.json()["items"] == []


def test_non_local_bypass_rejected_with_403(tmp_path: Path):
    client, _ = _build_client(tmp_path, local=False)
    headers = {"Origin": "https://social-media.connexup-uat.net", "X-Media-Request": "1"}
    resp = client.post("/api/merchants/m1/video-clips/search", headers=headers, json={})
    assert resp.status_code == 403
