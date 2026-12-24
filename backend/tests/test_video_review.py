from __future__ import annotations

import copy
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
