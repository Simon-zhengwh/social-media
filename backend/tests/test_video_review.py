from __future__ import annotations

import copy
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from app.config import Settings
from app.routes import video_review as video_review_route
from app.services import video_review as service
from app.services.object_store import LocalObjectStore


class _FakeCursor(list):
    def sort(self, key: str, direction: int = 1) -> "_FakeCursor":
        super().sort(key=lambda doc: (doc.get(key) is None, doc.get(key)), reverse=(direction < 0))
        return self

    def limit(self, n: int) -> "_FakeCursor":
        return _FakeCursor(self[:n])


class _FakeCollection:
    def __init__(self) -> None:
        self.docs: dict[str, dict[str, Any]] = {}

    def _matches(self, doc: dict[str, Any], query: dict[str, Any] | None) -> bool:
        if not query:
            return True
        for key, value in query.items():
            if doc.get(key) != value:
                return False
        return True

    def find(self, query: dict[str, Any] | None = None) -> _FakeCursor:
        return _FakeCursor(copy.deepcopy(doc) for doc in self.docs.values() if self._matches(doc, query))

    def find_one(self, query: dict[str, Any] | None = None) -> dict[str, Any] | None:
        for doc in self.docs.values():
            if self._matches(doc, query):
                return copy.deepcopy(doc)
        return None

    def insert_one(self, doc: dict[str, Any]) -> None:
        self.docs[str(doc["_id"])] = copy.deepcopy(doc)

    def replace_one(self, query: dict[str, Any], replacement: dict[str, Any], upsert: bool = False) -> None:
        target = self.find_one(query)
        if target is not None:
            self.docs[str(target["_id"])] = copy.deepcopy(replacement)
        elif upsert:
            self.docs[str(replacement["_id"])] = copy.deepcopy(replacement)

    def update_one(self, query: dict[str, Any], update: dict[str, Any]) -> None:
        for doc_id, doc in self.docs.items():
            if self._matches(doc, query):
                if "$set" in update:
                    doc.update(copy.deepcopy(update["$set"]))
                return

    def delete_one(self, query: dict[str, Any]):
        for doc_id, doc in list(self.docs.items()):
            if self._matches(doc, query):
                del self.docs[doc_id]
                return type("DeleteResult", (), {"deleted_count": 1})()
        return type("DeleteResult", (), {"deleted_count": 0})()

    def count_documents(self, query: dict[str, Any] | None = None) -> int:
        return sum(1 for doc in self.docs.values() if self._matches(doc, query))

    def create_index(self, *args: Any, **kwargs: Any) -> None:
        return None


class _FakeDb:
    def __init__(self) -> None:
        self.video_review_batches = _FakeCollection()
        self.video_review_versions = _FakeCollection()
        self.video_review_feedback = _FakeCollection()

    def __getitem__(self, name: str) -> _FakeCollection:
        return getattr(self, name)


@pytest.fixture
def client(tmp_path: Path):
    db = _FakeDb()
    settings = Settings(storage_dir=str(tmp_path / "storage"), max_video_review_bytes=1_000_000)
    store = LocalObjectStore(settings.storage_path / "objects")
    app = FastAPI()
    app.state.db = db
    app.state.store = store
    app.state.settings = settings
    app.state.merchant_id = "merchant-1"

    @app.exception_handler(service.VideoReviewError)
    async def _handle(_, exc: service.VideoReviewError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(video_review_route.router, prefix="/api/merchants/{merchant_id}")
    return TestClient(app)


def test_batch_upsert_version_upload_feedback_and_export(client: TestClient):
    # 1. Upsert batch
    resp = client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "nye-2027-v2",
            "title": "2027 跨年视频 v2",
            "description": "最新极简规范",
            "items": [
                {
                    "item_id": "nye-v2-01",
                    "order": 1,
                    "title": "01 · SJ_POV",
                    "platform": "IG Reels",
                    "script_text": "开场举杯",
                }
            ],
        },
    )
    assert resp.status_code == 200
    batch = resp.json()
    assert batch["slug"] == "nye-2027-v2"
    assert batch["item_count"] == 1

    # 2. Idempotent upsert keeps existing data and adds item 2
    resp2 = client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "nye-2027-v2",
            "title": "2027 跨年视频 v2（更新）",
            "items": [
                {"item_id": "nye-v2-01", "order": 1, "title": "01 · SJ_POV", "platform": "IG Reels"},
                {"item_id": "nye-v2-02", "order": 2, "title": "02 · SJ_PAUSE3", "platform": "TikTok"},
            ],
        },
    )
    assert resp2.status_code == 200
    assert resp2.json()["item_count"] == 2

    # 3. Upload v1 and v2
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 1024
    v1_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/nye-2027-v2/items/nye-v2-01/versions",
        data={
            "label": "v1 初版",
            "change_note": "初版成片",
            "duration_sec": "18.5",
            "width": "1080",
            "height": "1920",
        },
        files={"video": ("v1.mp4", fake_mp4, "video/mp4")},
    )
    assert v1_resp.status_code == 201
    v1 = v1_resp.json()
    assert v1["version"] == 1
    assert v1["label"] == "v1 初版"
    assert "/media" in v1["video_url"]

    v2_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/nye-2027-v2/items/nye-v2-01/versions",
        data={"label": "v2 优化版", "duration_sec": "18.2", "width": "1080", "height": "1920"},
        files={"video": ("v2.mp4", fake_mp4, "video/mp4")},
    )
    assert v2_resp.status_code == 201
    v2 = v2_resp.json()
    assert v2["version"] == 2

    # Replace v1 keeps version number 1 and id
    v1_replace = client.post(
        "/api/merchants/merchant-1/video-review/batches/nye-2027-v2/items/nye-v2-01/versions",
        data={"label": "v1 覆盖", "replace_version": "1", "duration_sec": "18.6"},
        files={"video": ("v1_new.mp4", fake_mp4, "video/mp4")},
    )
    assert v1_replace.status_code == 201
    assert v1_replace.json()["id"] == v1["id"]
    assert v1_replace.json()["version"] == 1

    # Local playback endpoint serves bytes with video/mp4
    media_resp = client.get(v2["video_url"])
    assert media_resp.status_code == 200
    assert media_resp.headers["content-type"].startswith("video/mp4")

    # 4. Feedback CRUD
    fb1_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/nye-2027-v2/items/nye-v2-01/feedback",
        json={
            "version_id": v2["id"],
            "timestamp_sec": 8.44,
            "author_name": "小李",
            "category_tags": ["字幕/配色", "字幕/配色"],
            "scope": "long_term_rule",
            "comment": "所有标题字号再大 10%",
        },
    )
    assert fb1_resp.status_code == 201
    fb1 = fb1_resp.json()
    assert fb1["timestamp_sec"] == 8.4
    assert fb1["category_tags"] == ["字幕/配色"]
    assert fb1["scope"] == "long_term_rule"

    fb2_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/nye-2027-v2/items/nye-v2-01/feedback",
        json={
            "version_id": v1["id"],
            "timestamp_sec": 2.1,
            "author_name": "小王",
            "category_tags": ["运镜/节奏"],
            "scope": "this_video",
            "comment": "开场稍微快半拍",
        },
    )
    assert fb2_resp.status_code == 201
    fb2 = fb2_resp.json()

    # List batches reflects counts
    batches_resp = client.get("/api/merchants/merchant-1/video-review/batches")
    assert batches_resp.status_code == 200
    summary = batches_resp.json()["items"][0]
    assert summary["item_count"] == 2
    assert summary["version_count"] == 2
    assert summary["open_feedback_count"] == 2
    assert summary["long_term_rule_count"] == 1

    # Patch feedback status
    patch_resp = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{fb2['id']}",
        json={"status": "resolved"},
    )
    assert patch_resp.status_code == 200
    assert patch_resp.json()["status"] == "resolved"

    # Export batch JSON + long_term_rules
    exp_resp = client.get("/api/merchants/merchant-1/video-review/batches/nye-2027-v2/export")
    assert exp_resp.status_code == 200
    exp = exp_resp.json()
    assert exp["stats"]["total_feedback_count"] == 2
    assert exp["stats"]["open_feedback_count"] == 1
    assert exp["stats"]["resolved_feedback_count"] == 1
    assert exp["stats"]["long_term_rule_count"] == 1
    assert exp["long_term_rules"][0]["id"] == fb1["id"]
    assert [f["timestamp_sec"] for f in exp["items"][0]["feedback"]] == [2.1, 8.4]

    # Cross-batch rules export
    rules_resp = client.get("/api/merchants/merchant-1/video-review/export-rules")
    assert rules_resp.status_code == 200
    assert rules_resp.json()["total_rules"] == 1

    # Delete feedback
    del_resp = client.delete(f"/api/merchants/merchant-1/video-review/feedback/{fb2['id']}")
    assert del_resp.status_code == 200
    exp_after = client.get("/api/merchants/merchant-1/video-review/batches/nye-2027-v2/export").json()
    assert exp_after["stats"]["total_feedback_count"] == 1


def test_upload_rejects_oversize_and_bad_format(client: TestClient):
    client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "test-batch",
            "title": "Test",
            "items": [{"item_id": "item-1", "title": "Item 1"}],
        },
    )
    bad_ext = client.post(
        "/api/merchants/merchant-1/video-review/batches/test-batch/items/item-1/versions",
        files={"video": ("notes.txt", b"hello", "text/plain")},
    )
    assert bad_ext.status_code == 415

    too_big = client.post(
        "/api/merchants/merchant-1/video-review/batches/test-batch/items/item-1/versions",
        files={"video": ("big.mp4", b"0" * 1_100_000, "video/mp4")},
    )
    assert too_big.status_code == 413


def test_range_feedback_validation_and_authenticated_actor_binding(tmp_path: Path):
    from starlette.middleware.base import BaseHTTPMiddleware

    db = _FakeDb()
    settings = Settings(
        storage_dir=str(tmp_path / "storage"),
        am_base_url="https://am.connexup-uat.net",
        max_video_review_bytes=1_000_000,
    )
    store = LocalObjectStore(settings.storage_path / "objects")
    current_actor: dict[str, Any] = {
        "user_id": "emp-42",
        "user_name": "Simon Zheng",
        "email": "simon@connexup.net",
        "authenticated": True,
    }

    app = FastAPI()
    app.state.db = db
    app.state.store = store
    app.state.settings = settings
    app.state.merchant_id = "merchant-1"

    class _InjectActor(BaseHTTPMiddleware):
        async def dispatch(self, request, call_next):
            request.state.actor = dict(current_actor)
            return await call_next(request)

    app.add_middleware(_InjectActor)

    @app.exception_handler(service.VideoReviewError)
    async def _handle(_, exc: service.VideoReviewError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(video_review_route.router, prefix="/api/merchants/{merchant_id}")
    client = TestClient(app)

    client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "range-batch",
            "title": "Range Batch",
            "items": [{"item_id": "clip-1", "title": "Clip 1"}],
        },
    )
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 1024
    v1 = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/versions",
        data={"label": "v1", "duration_sec": "12.0"},
        files={"video": ("clip.mp4", fake_mp4, "video/mp4")},
    ).json()

    # Batch responses expose authenticated viewer
    batches = client.get("/api/merchants/merchant-1/video-review/batches").json()
    assert batches["viewer"]["authenticated"] is True
    assert batches["viewer"]["user_id"] == "emp-42"
    assert batches["viewer"]["user_name"] == "Simon Zheng"
    assert batches["viewer"]["login_url"] == "https://am.connexup-uat.net/"

    # Authenticated user overrides spoofed author_name and saves range end_sec
    fb_range = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={
            "version_id": v1["id"],
            "timestamp_sec": 3.04,
            "end_sec": 6.54,
            "author_name": "伪造昵称",
            "comment": "这段转场太急",
        },
    )
    assert fb_range.status_code == 201
    created = fb_range.json()
    assert created["author_id"] == "emp-42"
    assert created["author_name"] == "Simon Zheng"
    assert created["author_is_authenticated"] is True
    assert created["timestamp_sec"] == 3.0
    assert created["end_sec"] == 6.5
    assert created["is_range"] is True
    assert created["timecode_label"] == "00:03.0 - 00:06.5"

    # end_sec equal to timestamp_sec collapses to single point (null)
    fb_eq = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={
            "version_id": v1["id"],
            "timestamp_sec": 5.0,
            "end_sec": 5.0,
            "comment": "单点意见",
        },
    )
    assert fb_eq.status_code == 201
    assert fb_eq.json()["end_sec"] is None
    assert fb_eq.json()["is_range"] is False
    assert fb_eq.json()["timecode_label"] == "00:05.0"

    # Invalid ranges rejected
    bad_order = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={"version_id": v1["id"], "timestamp_sec": 6.0, "end_sec": 4.0, "comment": "bad"},
    )
    assert bad_order.status_code == 400
    over_duration = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={"version_id": v1["id"], "timestamp_sec": 2.0, "end_sec": 15.0, "comment": "too long"},
    )
    assert over_duration.status_code == 400

    # Patch end_sec on existing feedback
    patched = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{created['id']}",
        json={"end_sec": 8.2},
    )
    assert patched.status_code == 200
    assert patched.json()["end_sec"] == 8.2
    assert patched.json()["timecode_label"] == "00:03.0 - 00:08.2"

    # Export carries range and author authentication metadata
    exported = client.get("/api/merchants/merchant-1/video-review/batches/range-batch/export").json()
    exp_fb = exported["items"][0]["feedback"][0]
    assert exp_fb["is_range"] is True
    assert exp_fb["end_sec"] == 8.2
    assert exp_fb["author_id"] == "emp-42"
    assert exp_fb["author_is_authenticated"] is True

    # Unauthenticated visitor falls back to explicit nickname
    current_actor.clear()
    current_actor.update({"user_id": "anonymous", "user_name": "访客", "email": "", "authenticated": False})
    missing_name = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={"version_id": v1["id"], "timestamp_sec": 1.0, "comment": "no name"},
    )
    assert missing_name.status_code == 400
    guest_ok = client.post(
        "/api/merchants/merchant-1/video-review/batches/range-batch/items/clip-1/feedback",
        json={"version_id": v1["id"], "timestamp_sec": 1.0, "author_name": "小周", "comment": "guest ok"},
    )
    assert guest_ok.status_code == 201
    assert guest_ok.json()["author_id"] == "anonymous"
    assert guest_ok.json()["author_name"] == "小周"
    assert guest_ok.json()["author_is_authenticated"] is False


def test_remote_media_proxy_adds_accept_ranges_and_forwards_range(tmp_path: Path, monkeypatch):
    import httpx

    db = _FakeDb()
    settings = Settings(storage_dir=str(tmp_path / "storage"), max_video_review_bytes=1_000_000)
    store = LocalObjectStore(settings.storage_path / "objects")
    db.video_review_versions.insert_one({
        "_id": "vrv_remote",
        "batch_id": "vrb_1",
        "item_id": "clip-1",
        "version": 1,
        "object_key": "artifacts/video-review/vrb_1/clip-1/v1.mp4",
        "video_url": "https://blob.example.test/v1.mp4",
    })
    seen: list[dict[str, str]] = []

    class _FakeUpstreamStream:
        def __init__(self, status_code: int, headers: dict[str, str], body: bytes) -> None:
            self.status_code = status_code
            self.headers = httpx.Headers(headers)
            self._body = body

        async def aiter_bytes(self, chunk_size: int = 262144):
            yield self._body

        async def aclose(self) -> None:
            return None

    class _FakeAsyncClient:
        def __init__(self, *args, **kwargs) -> None:
            pass

        def build_request(self, method: str, url: str, headers: dict[str, str] | None = None):
            seen.append({"method": method, "url": url, **(headers or {})})
            return {"method": method, "url": url, "headers": headers or {}}

        async def send(self, request, stream: bool = False):
            if "Range" in request["headers"]:
                return _FakeUpstreamStream(
                    206,
                    {"content-type": "video/mp4", "content-length": "4", "content-range": "bytes 0-3/10"},
                    b"ftyp",
                )
            return _FakeUpstreamStream(
                200,
                {"content-type": "video/mp4", "content-length": "10"},
                b"0000ftyp00",
            )

        async def head(self, url: str, headers: dict[str, str] | None = None):
            seen.append({"method": "HEAD", "url": url, **(headers or {})})
            return _FakeUpstreamStream(200, {"content-type": "video/mp4", "content-length": "10"}, b"")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(video_review_route.httpx, "AsyncClient", _FakeAsyncClient)

    app = FastAPI()
    app.state.db = db
    app.state.store = store
    app.state.settings = settings
    app.state.merchant_id = "merchant-1"
    app.include_router(video_review_route.router, prefix="/api/merchants/{merchant_id}")
    client = TestClient(app)

    head_resp = client.head("/api/merchants/merchant-1/video-review/versions/vrv_remote/media")
    assert head_resp.status_code == 200
    assert head_resp.headers["accept-ranges"] == "bytes"
    assert seen[-1]["x-ms-version"] == "2020-10-02"

    range_resp = client.get(
        "/api/merchants/merchant-1/video-review/versions/vrv_remote/media",
        headers={"Range": "bytes=0-3"},
    )
    assert range_resp.status_code == 206
    assert range_resp.headers["accept-ranges"] == "bytes"
    assert range_resp.headers["content-range"] == "bytes 0-3/10"
    assert range_resp.content == b"ftyp"


def test_collapse_legacy_segments_rules_and_real_uat_samples():
    # len <= 1 preserved
    assert service.collapse_legacy_segments([]) == []
    assert service.collapse_legacy_segments([{"start_sec": 5.2, "end_sec": None}]) == [
        {"start_sec": 5.2, "end_sec": None}
    ]
    assert service.collapse_legacy_segments([{"start_sec": 2.2, "end_sec": 4.0}]) == [
        {"start_sec": 2.2, "end_sec": 4.0}
    ]

    # Exactly 1 range + stray points -> keep only that range (3 real UAT records)
    assert service.collapse_legacy_segments(
        [{"start_sec": 2.1, "end_sec": None}, {"start_sec": 2.2, "end_sec": 4.0}]
    ) == [{"start_sec": 2.2, "end_sec": 4.0}]
    assert service.collapse_legacy_segments(
        [{"start_sec": 0.0, "end_sec": None}, {"start_sec": 1.0, "end_sec": 2.0}]
    ) == [{"start_sec": 1.0, "end_sec": 2.0}]
    assert service.collapse_legacy_segments(
        [{"start_sec": 6.3, "end_sec": 7.1}, {"start_sec": 7.7, "end_sec": None}]
    ) == [{"start_sec": 6.3, "end_sec": 7.1}]

    # Multiple ranges (with or without stray points) -> span [min(r.start_sec), max(r.end_sec)]
    assert service.collapse_legacy_segments(
        [
            {"start_sec": 0.5, "end_sec": None},
            {"start_sec": 2.0, "end_sec": 4.0},
            {"start_sec": 8.5, "end_sec": 10.2},
            {"start_sec": 12.0, "end_sec": None},
        ]
    ) == [{"start_sec": 2.0, "end_sec": 10.2}]

    # All points -> span [min, max]; identical points stay single point
    assert service.collapse_legacy_segments(
        [
            {"start_sec": 11.2, "end_sec": None},
            {"start_sec": 1.4, "end_sec": None},
            {"start_sec": 5.0, "end_sec": None},
        ]
    ) == [{"start_sec": 1.4, "end_sec": 11.2}]
    assert service.collapse_legacy_segments(
        [{"start_sec": 3.5, "end_sec": None}, {"start_sec": 3.5, "end_sec": None}]
    ) == [{"start_sec": 3.5, "end_sec": None}]


def test_single_anchor_strict_validation_legacy_collapse_and_export(tmp_path: Path):
    db = _FakeDb()
    settings = Settings(storage_dir=str(tmp_path / "storage"), max_video_review_bytes=1_000_000)
    store = LocalObjectStore(settings.storage_path / "objects")
    app = FastAPI()
    app.state.db = db
    app.state.store = store
    app.state.settings = settings
    app.state.merchant_id = "merchant-1"

    @app.exception_handler(service.VideoReviewError)
    async def _handle(_, exc: service.VideoReviewError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(video_review_route.router, prefix="/api/merchants/{merchant_id}")
    client = TestClient(app)

    batch = client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "single-anchor",
            "title": "Single Anchor Batch",
            "items": [{"item_id": "clip-1", "title": "Clip 1"}],
        },
    ).json()
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 1024
    v1 = client.post(
        "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/versions",
        data={"label": "v1", "duration_sec": "16.0"},
        files={"video": ("clip.mp4", fake_mp4, "video/mp4")},
    ).json()

    # 1. Reject POST with len(segments) > 1 (ranges, points, or mixed)
    for bad_segments in (
        [{"start_sec": 2.1, "end_sec": None}, {"start_sec": 2.2, "end_sec": 4.0}],
        [{"start_sec": 2.0, "end_sec": 4.0}, {"start_sec": 8.5, "end_sec": 10.2}],
        [{"start_sec": 1.0}, {"start_sec": 5.0}],
    ):
        rejected = client.post(
            "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/feedback",
            json={
                "version_id": v1["id"],
                "segments": bad_segments,
                "author_name": "小陈",
                "comment": "多锚点应被拒绝",
            },
        )
        assert rejected.status_code == 400
        err = rejected.json()["error"]
        assert err["code"] == "too_many_segments"
        assert "一条评论只能选择全篇、单个时间点或单个时间区间" in err["message"]

    # 2. Valid create: overall, single point, and single range
    overall_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/feedback",
        json={
            "version_id": v1["id"],
            "segments": [],
            "author_name": "小周",
            "comment": "全篇意见",
        },
    )
    assert overall_resp.status_code == 201
    overall = overall_resp.json()
    assert overall["is_overall"] is True
    assert overall["timestamp_sec"] is None
    assert overall["end_sec"] is None
    assert overall["segments"] == []
    assert overall["segment_count"] == 0
    assert overall["is_multi_segment"] is False
    assert overall["timecode_label"] == "全篇"

    point_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/feedback",
        json={
            "version_id": v1["id"],
            "segments": [{"start_sec": 13.54, "end_sec": None}],
            "author_name": "小赵",
            "comment": "单帧意见",
        },
    )
    assert point_resp.status_code == 201
    point = point_resp.json()
    assert point["timestamp_sec"] == 13.5
    assert point["end_sec"] is None
    assert point["is_range"] is False
    assert point["segments"] == [{"start_sec": 13.5, "end_sec": None}]
    assert point["segment_count"] == 1
    assert point["is_multi_segment"] is False
    assert point["timecode_labels"] == ["00:13.5"]
    assert point["timecode_label"] == "00:13.5"

    range_resp = client.post(
        "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/feedback",
        json={
            "version_id": v1["id"],
            "segments": [{"start_sec": 2.08, "end_sec": 4.02}],
            "author_name": "小陈",
            "scope": "long_term_rule",
            "comment": "单区间意见",
        },
    )
    assert range_resp.status_code == 201
    single_range = range_resp.json()
    assert single_range["timestamp_sec"] == 2.1
    assert single_range["end_sec"] == 4.0
    assert single_range["is_range"] is True
    assert single_range["segments"] == [{"start_sec": 2.1, "end_sec": 4.0}]
    assert single_range["segment_count"] == 1
    assert single_range["is_multi_segment"] is False
    assert single_range["timecode_labels"] == ["00:02.1 - 00:04.0"]
    assert single_range["timecode_label"] == "00:02.1 - 00:04.0"

    # 3. Strict validation for single segment edge cases
    for payload in (
        {"segments": [{"start_sec": 5.0, "end_sec": 5.0}]},
        {"segments": [{"start_sec": 5.0, "end_sec": 5.04}]},
        {"segments": [{"start_sec": 7.0, "end_sec": 6.0}]},
        {"segments": [{"start_sec": 12.0, "end_sec": 18.0}]},
        {"end_sec": 3.0},
    ):
        bad = client.post(
            "/api/merchants/merchant-1/video-review/batches/single-anchor/items/clip-1/feedback",
            json={"version_id": v1["id"], "author_name": "A", "comment": "bad", **payload},
        )
        assert bad.status_code == 400

    # 4. PATCH rejects len(segments) > 1, allows overall / single point / single range transitions
    bad_patch = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{single_range['id']}",
        json={
            "segments": [
                {"start_sec": 1.0, "end_sec": 2.5},
                {"start_sec": 9.0, "end_sec": 11.0},
            ]
        },
    )
    assert bad_patch.status_code == 400
    assert bad_patch.json()["error"]["code"] == "too_many_segments"

    to_overall = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{single_range['id']}",
        json={"segments": []},
    )
    assert to_overall.status_code == 200
    assert to_overall.json()["is_overall"] is True
    assert to_overall.json()["segments"] == []

    to_range = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{single_range['id']}",
        json={"segments": [{"start_sec": 1.0, "end_sec": 2.5}]},
    )
    assert to_range.status_code == 200
    assert to_range.json()["segments"] == [{"start_sec": 1.0, "end_sec": 2.5}]
    assert to_range.json()["timestamp_sec"] == 1.0
    assert to_range.json()["end_sec"] == 2.5

    # 5. Legacy DB documents (multi-segment & no-segments) collapse cleanly on read & export
    legacy_docs = [
        {
            "_id": "vrf_uat_case_1",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 2.1,
            "end_sec": None,
            "segments": [
                {"start_sec": 2.1, "end_sec": None},
                {"start_sec": 2.2, "end_sec": 4.0},
            ],
            "author_name": "真实审片人",
            "category_tags": [],
            "scope": "this_video",
            "comment": "保留真实文字1",
            "status": "open",
        },
        {
            "_id": "vrf_uat_case_2",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 0.0,
            "end_sec": None,
            "segments": [
                {"start_sec": 0.0, "end_sec": None},
                {"start_sec": 1.0, "end_sec": 2.0},
            ],
            "author_name": "真实审片人",
            "category_tags": [],
            "scope": "long_term_rule",
            "comment": "保留真实文字2",
            "status": "open",
        },
        {
            "_id": "vrf_uat_case_3",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 6.3,
            "end_sec": 7.1,
            "segments": [
                {"start_sec": 6.3, "end_sec": 7.1},
                {"start_sec": 7.7, "end_sec": None},
            ],
            "author_name": "真实审片人",
            "category_tags": [],
            "scope": "this_video",
            "comment": "保留真实文字3",
            "status": "open",
        },
        {
            "_id": "vrf_legacy_multi_ranges",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 2.0,
            "end_sec": 3.0,
            "segments": [
                {"start_sec": 2.0, "end_sec": 3.0},
                {"start_sec": 8.0, "end_sec": 10.5},
            ],
            "author_name": "历史同事",
            "category_tags": [],
            "scope": "this_video",
            "comment": "多区间历史记录",
            "status": "open",
        },
        {
            "_id": "vrf_legacy_multi_points",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 3.0,
            "end_sec": None,
            "segments": [
                {"start_sec": 3.0, "end_sec": None},
                {"start_sec": 7.5, "end_sec": None},
            ],
            "author_name": "历史同事",
            "category_tags": [],
            "scope": "this_video",
            "comment": "多单点历史记录",
            "status": "open",
        },
        {
            "_id": "vrf_legacy_no_segments",
            "batch_id": batch["id"],
            "item_id": "clip-1",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 3.2,
            "end_sec": 4.8,
            "author_name": "历史同事",
            "category_tags": [],
            "scope": "this_video",
            "comment": "历史无 segments 记录",
            "status": "open",
        },
    ]
    for doc in legacy_docs:
        db.video_review_feedback.insert_one(doc)

    # Verify across /batches/{ref}, /videos, /batches/{ref}/export, /export, /export-rules
    for url in (
        "/api/merchants/merchant-1/video-review/batches/single-anchor",
        "/api/merchants/merchant-1/video-review/videos",
    ):
        resp_body = client.get(url).json()
        by_id = {row["id"]: row for row in resp_body["feedback"]}
        assert all(len(row["segments"]) <= 1 for row in resp_body["feedback"])
        assert all(row["is_multi_segment"] is False for row in resp_body["feedback"])
        assert by_id["vrf_uat_case_1"]["segments"] == [{"start_sec": 2.2, "end_sec": 4.0}]
        assert by_id["vrf_uat_case_1"]["timecode_label"] == "00:02.2 - 00:04.0"
        assert by_id["vrf_uat_case_2"]["segments"] == [{"start_sec": 1.0, "end_sec": 2.0}]
        assert by_id["vrf_uat_case_3"]["segments"] == [{"start_sec": 6.3, "end_sec": 7.1}]
        assert by_id["vrf_legacy_multi_ranges"]["segments"] == [{"start_sec": 2.0, "end_sec": 10.5}]
        assert by_id["vrf_legacy_multi_points"]["segments"] == [{"start_sec": 3.0, "end_sec": 7.5}]
        assert by_id["vrf_legacy_no_segments"]["segments"] == [{"start_sec": 3.2, "end_sec": 4.8}]

    for exp_url in (
        "/api/merchants/merchant-1/video-review/batches/single-anchor/export",
        "/api/merchants/merchant-1/video-review/export",
    ):
        exp = client.get(exp_url).json()
        rows = exp["items"][0]["feedback"]
        assert all(len(row["segments"]) <= 1 for row in rows)
        by_id = {row["id"]: row for row in rows}
        assert by_id["vrf_uat_case_1"]["segments"] == [{"start_sec": 2.2, "end_sec": 4.0}]
        assert by_id["vrf_uat_case_2"]["segments"] == [{"start_sec": 1.0, "end_sec": 2.0}]
        assert by_id["vrf_uat_case_3"]["segments"] == [{"start_sec": 6.3, "end_sec": 7.1}]

    rules = client.get("/api/merchants/merchant-1/video-review/export-rules").json()
    assert rules["total_rules"] == 2
    assert all(len(r["segments"]) <= 1 for r in rules["long_term_rules"])
    rules_by_id = {r["id"]: r for r in rules["long_term_rules"]}
    assert rules_by_id["vrf_uat_case_2"]["segments"] == [{"start_sec": 1.0, "end_sec": 2.0}]

    # 6. In-place PATCH cleanup preserves comment, author_name, status, scope
    cleaned = client.patch(
        "/api/merchants/merchant-1/video-review/feedback/vrf_uat_case_1",
        json={"segments": [{"start_sec": 2.2, "end_sec": 4.0}]},
    )
    assert cleaned.status_code == 200
    cleaned_body = cleaned.json()
    assert cleaned_body["segments"] == [{"start_sec": 2.2, "end_sec": 4.0}]
    assert cleaned_body["comment"] == "保留真实文字1"
    assert cleaned_body["author_name"] == "真实审片人"
    assert cleaned_body["status"] == "open"
    assert cleaned_body["scope"] == "this_video"
    raw_cleaned = db.video_review_feedback.find_one({"_id": "vrf_uat_case_1"})
    assert raw_cleaned is not None
    assert raw_cleaned["segments"] == [{"start_sec": 2.2, "end_sec": 4.0}]
    assert raw_cleaned["timestamp_sec"] == 2.2
    assert raw_cleaned["end_sec"] == 4.0


def test_flat_videos_endpoint_merges_batches_sorts_desc_and_exports(client: TestClient):
    # Create two separate batches with out-of-order numbered items plus non-numeric items
    client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "batch-old",
            "title": "旧批次",
            "items": [
                {"item_id": "001", "order": 1, "title": "001", "platform": "IG Reels"},
                {"item_id": "010", "order": 2, "title": "010", "platform": "TikTok"},
                {"item_id": "alpha", "order": 3, "title": "宣传片 A", "platform": "IG Reels"},
            ],
        },
    )
    client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "batch-new",
            "title": "新批次",
            "items": [
                {"item_id": "002", "order": 1, "title": "002", "platform": "IG Reels"},
                {"item_id": "013", "order": 2, "title": "013", "platform": "TikTok"},
                {"item_id": "beta", "order": 3, "title": "宣传片 B", "platform": "TikTok"},
            ],
        },
    )

    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 256
    # Upload 2 versions on 001 (from batch-old)
    v1_001 = client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-old/items/001/versions",
        data={"label": "v1", "duration_sec": "15.2"},
        files={"video": ("001_v1.mp4", fake_mp4, "video/mp4")},
    ).json()
    v2_001 = client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-old/items/001/versions",
        data={"label": "v2", "duration_sec": "15.0"},
        files={"video": ("001_v2.mp4", fake_mp4, "video/mp4")},
    ).json()
    # Upload 1 version on 013 (from batch-new)
    v1_013 = client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-new/items/013/versions",
        data={"label": "v1", "duration_sec": "14.7"},
        files={"video": ("013_v1.mp4", fake_mp4, "video/mp4")},
    ).json()
    # Upload older/newer versions on non-numeric items to verify created_at DESC tie-break
    client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-old/items/alpha/versions",
        data={"label": "v1", "duration_sec": "10.0"},
        files={"video": ("alpha.mp4", fake_mp4, "video/mp4")},
    )
    client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-new/items/beta/versions",
        data={"label": "v1", "duration_sec": "12.0"},
        files={"video": ("beta.mp4", fake_mp4, "video/mp4")},
    )

    # Feedback across both batches (open, resolved, long_term_rule)
    fb_open = client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-old/items/001/feedback",
        json={
            "version_id": v2_001["id"],
            "timestamp_sec": 3.2,
            "author_name": "小李",
            "scope": "long_term_rule",
            "comment": "字幕统一加大",
        },
    ).json()
    fb_resolved = client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-old/items/001/feedback",
        json={
            "version_id": v1_001["id"],
            "timestamp_sec": 1.0,
            "author_name": "小王",
            "comment": "已修好",
        },
    ).json()
    client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{fb_resolved['id']}",
        json={"status": "resolved"},
    )
    client.post(
        "/api/merchants/merchant-1/video-review/batches/batch-new/items/013/feedback",
        json={
            "version_id": v1_013["id"],
            "timestamp_sec": 5.5,
            "author_name": "小陈",
            "comment": "结尾再停 0.5s",
        },
    )

    # 1. Verify GET /videos flattens, sorts numerically DESC then non-numeric created_at DESC
    resp = client.get("/api/merchants/merchant-1/video-review/videos")
    assert resp.status_code == 200
    data = resp.json()
    assert data["total_count"] == 6
    assert data["version_count"] == 5
    assert data["open_feedback_count"] == 2
    assert data["total_feedback_count"] == 3
    assert data["long_term_rule_count"] == 1
    assert "viewer" in data

    ordered_ids = [item["item_id"] for item in data["items"]]
    assert ordered_ids == ["013", "010", "002", "001", "beta", "alpha"]

    by_id = {item["item_id"]: item for item in data["items"]}
    assert by_id["001"]["batch_slug"] == "batch-old"
    assert len(by_id["001"]["versions"]) == 2
    assert [v["version"] for v in by_id["001"]["versions"]] == [2, 1]
    assert by_id["001"]["open_feedback_count"] == 1
    assert by_id["001"]["total_feedback_count"] == 2
    assert by_id["001"]["long_term_rule_count"] == 1
    assert by_id["001"]["open_long_term_rule_count"] == 1
    assert by_id["013"]["batch_slug"] == "batch-new"
    assert by_id["013"]["open_feedback_count"] == 1
    assert by_id["013"]["open_long_term_rule_count"] == 0
    assert by_id["002"]["open_feedback_count"] == 0
    assert len(data["feedback"]) == 3

    # 2. Verify GET /export returns all videos + long_term_rules
    exp_all = client.get("/api/merchants/merchant-1/video-review/export")
    assert exp_all.status_code == 200
    body_all = exp_all.json()
    assert body_all["schema_version"] == "video_review_videos_export.v1"
    assert body_all["filter_item_id"] is None
    assert [i["item_id"] for i in body_all["items"]] == ["013", "010", "002", "001", "beta", "alpha"]
    assert body_all["stats"] == {
        "item_count": 6,
        "version_count": 5,
        "total_feedback_count": 3,
        "open_feedback_count": 2,
        "resolved_feedback_count": 1,
        "long_term_rule_count": 1,
    }
    assert len(body_all["long_term_rules"]) == 1
    assert body_all["long_term_rules"][0]["id"] == fb_open["id"]

    # 3. Verify GET /export?item_id=001 filters cleanly to single video
    exp_one = client.get("/api/merchants/merchant-1/video-review/export?item_id=001")
    assert exp_one.status_code == 200
    body_one = exp_one.json()
    assert body_one["filter_item_id"] == "001"
    assert [i["item_id"] for i in body_one["items"]] == ["001"]
    assert body_one["stats"] == {
        "item_count": 1,
        "version_count": 2,
        "total_feedback_count": 2,
        "open_feedback_count": 1,
        "resolved_feedback_count": 1,
        "long_term_rule_count": 1,
    }
    assert [f["timestamp_sec"] for f in body_one["items"][0]["feedback"]] == [1.0, 3.2]

    # Unknown item_id returns 404
    missing = client.get("/api/merchants/merchant-1/video-review/export?item_id=nonexistent")
    assert missing.status_code == 404


def test_overall_feedback_crud_sorting_export_and_legacy_zero_second_compat(tmp_path: Path):
    db = _FakeDb()
    settings = Settings(storage_dir=str(tmp_path / "storage"), max_video_review_bytes=1_000_000)
    store = LocalObjectStore(settings.storage_path / "objects")
    app = FastAPI()
    app.state.db = db
    app.state.store = store
    app.state.settings = settings
    app.state.merchant_id = "merchant-1"

    @app.exception_handler(service.VideoReviewError)
    async def _handle(_, exc: service.VideoReviewError):
        from fastapi.responses import JSONResponse

        return JSONResponse(
            status_code=exc.status_code,
            content={"error": {"code": exc.code, "message": exc.message}},
        )

    app.include_router(video_review_route.router, prefix="/api/merchants/{merchant_id}")
    client = TestClient(app)

    batch = client.post(
        "/api/merchants/merchant-1/video-review/batches",
        json={
            "slug": "overall-batch",
            "title": "Overall Feedback Batch",
            "items": [{"item_id": "001", "title": "001"}],
        },
    ).json()
    fake_mp4 = b"\x00\x00\x00\x18ftypmp42\x00\x00\x00\x00mp42isom" + b"0" * 256
    v1 = client.post(
        "/api/merchants/merchant-1/video-review/batches/overall-batch/items/001/versions",
        data={"label": "v1", "duration_sec": "15.0"},
        files={"video": ("001.mp4", fake_mp4, "video/mp4")},
    ).json()

    # Legacy DB document explicitly anchored at 0.0s (without segments) must stay timed point, NOT overall
    db.video_review_feedback.insert_one(
        {
            "_id": "vrf_legacy_zero",
            "batch_id": batch["id"],
            "item_id": "001",
            "version_id": v1["id"],
            "version": 1,
            "timestamp_sec": 0.0,
            "end_sec": None,
            "author_name": "历史同事",
            "category_tags": [],
            "scope": "this_video",
            "comment": "第 0 秒首帧太暗",
            "status": "open",
            "created_at": datetime(2026, 12, 24, 10, 0, tzinfo=timezone.utc),
        }
    )

    # Timed point feedback at 4.5s
    fb_timed = client.post(
        "/api/merchants/merchant-1/video-review/batches/overall-batch/items/001/feedback",
        json={
            "version_id": v1["id"],
            "timestamp_sec": 4.5,
            "author_name": "小王",
            "comment": "4.5 秒切换生硬",
        },
    ).json()
    assert fb_timed["is_overall"] is False

    # Overall feedback with explicit empty segments + null timestamp AND long_term_rule scope
    fb_overall_rule = client.post(
        "/api/merchants/merchant-1/video-review/batches/overall-batch/items/001/feedback",
        json={
            "version_id": v1["id"],
            "timestamp_sec": None,
            "end_sec": None,
            "segments": [],
            "author_name": "小李",
            "scope": "long_term_rule",
            "category_tags": ["BGM/声音"],
            "comment": "全片 BGM 降 3dB，以后统一照此执行",
        },
    )
    assert fb_overall_rule.status_code == 201
    overall_rule = fb_overall_rule.json()
    assert overall_rule["is_overall"] is True
    assert overall_rule["scope"] == "long_term_rule"
    assert overall_rule["timestamp_sec"] is None
    assert overall_rule["end_sec"] is None
    assert overall_rule["segments"] == []
    assert overall_rule["timecode_label"] == "全篇"
    assert overall_rule["timecode_labels"] == []

    # Overall feedback with this_video scope (omitted timestamp/segments)
    fb_overall_vid = client.post(
        "/api/merchants/merchant-1/video-review/batches/overall-batch/items/001/feedback",
        json={
            "version_id": v1["id"],
            "author_name": "小陈",
            "scope": "this_video",
            "comment": "整体氛围不错，节奏再紧凑一点",
        },
    )
    assert fb_overall_vid.status_code == 201
    overall_vid = fb_overall_vid.json()
    assert overall_vid["is_overall"] is True
    assert overall_vid["scope"] == "this_video"

    # Mixed sorting across /videos, /batches/{ref}, /batches/{ref}/export, /export:
    # Overall feedback leads, followed by 0.0s legacy point, then 4.5s timed point
    expected_ids = [overall_rule["id"], overall_vid["id"], "vrf_legacy_zero", fb_timed["id"]]

    videos_resp = client.get("/api/merchants/merchant-1/video-review/videos").json()
    assert [row["id"] for row in videos_resp["feedback"]] == expected_ids

    batch_resp = client.get("/api/merchants/merchant-1/video-review/batches/overall-batch").json()
    assert [row["id"] for row in batch_resp["feedback"]] == expected_ids

    batch_exp = client.get("/api/merchants/merchant-1/video-review/batches/overall-batch/export").json()
    assert [row["id"] for row in batch_exp["items"][0]["feedback"]] == expected_ids

    flat_exp = client.get("/api/merchants/merchant-1/video-review/export?item_id=001").json()
    exported_fbs = flat_exp["items"][0]["feedback"]
    assert [row["id"] for row in exported_fbs] == expected_ids
    assert exported_fbs[0]["is_overall"] is True
    assert exported_fbs[0]["segments"] == []
    assert exported_fbs[0]["timestamp_sec"] is None
    assert exported_fbs[2]["id"] == "vrf_legacy_zero"
    assert exported_fbs[2]["is_overall"] is False
    assert exported_fbs[2]["timestamp_sec"] == 0.0
    assert exported_fbs[2]["segments"] == [{"start_sec": 0.0, "end_sec": None}]
    assert exported_fbs[2]["timecode_label"] == "00:00.0"

    # Long-term rules export includes overall long_term_rule cleanly
    rules_exp = client.get("/api/merchants/merchant-1/video-review/export-rules").json()
    assert rules_exp["total_rules"] == 1
    assert rules_exp["long_term_rules"][0]["id"] == overall_rule["id"]
    assert rules_exp["long_term_rules"][0]["is_overall"] is True

    # Toggle overall -> timed -> overall via PATCH
    to_timed = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{overall_vid['id']}",
        json={"timestamp_sec": 2.0, "end_sec": 5.0},
    )
    assert to_timed.status_code == 200
    assert to_timed.json()["is_overall"] is False
    assert to_timed.json()["segments"] == [{"start_sec": 2.0, "end_sec": 5.0}]

    back_overall = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{overall_vid['id']}",
        json={"timestamp_sec": None},
    )
    assert back_overall.status_code == 200
    assert back_overall.json()["is_overall"] is True
    assert back_overall.json()["timestamp_sec"] is None
    assert back_overall.json()["segments"] == []

    # Invalid patch: setting end_sec alone on overall feedback rejected
    bad_patch = client.patch(
        f"/api/merchants/merchant-1/video-review/feedback/{overall_vid['id']}",
        json={"end_sec": 4.0},
    )
    assert bad_patch.status_code == 400

    # Delete overall feedback works cleanly
    del_resp = client.delete(f"/api/merchants/merchant-1/video-review/feedback/{overall_vid['id']}")
    assert del_resp.status_code == 200


