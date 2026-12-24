from __future__ import annotations

import mongomock
import pytest
from fastapi import FastAPI, Request
from fastapi.testclient import TestClient

from types import SimpleNamespace

from app.config import Settings
from app.middleware import merchant_context_middleware
from app.services import maintenance
from app.services.am_client import AMClientError


class FakeAM:
    def profile(self, cookie, merchant_id):
        return {"merchant_id": merchant_id, "brand": {"canonical_name": "Merchant"}, "locations": []}


def _app(imported_merchant_ids=("m1",)):
    app = FastAPI()
    raw = mongomock.MongoClient().db
    if imported_merchant_ids:
        raw.merchants.insert_many(
            {"_id": merchant_id, "name": f"Imported {merchant_id}"}
            for merchant_id in imported_merchant_ids
        )
    maintenance.initialize(raw)
    app.state.raw_db = raw
    app.state.settings = Settings(social_media_origin="https://social-media.connexup-uat.net")
    app.state.am = FakeAM()
    app.middleware("http")(merchant_context_middleware)

    @app.get("/api/merchants/{merchant_id}/probe")
    def probe(merchant_id: str, request: Request):
        return {
            "merchant_id": request.state.merchant_id,
            "db_merchant": request.state.db.merchant_id,
            "merchant_name": request.state.merchant_context["merchant_name"],
        }

    @app.post("/api/merchants/{merchant_id}/probe")
    def write_probe(merchant_id: str, request: Request):
        request.state.db.assets.insert_one({"_id": "a", "name": merchant_id})
        return {"ok": True}

    return app, raw


def test_middleware_opens_the_workspace_without_an_am_session_and_still_guards_writes():
    app, raw = _app()
    client = TestClient(app)
    opened = client.get("/api/merchants/m1/probe")
    assert opened.status_code == 200
    assert opened.json()["merchant_id"] == "m1"
    assert client.post("/api/merchants/m1/probe").status_code == 403
    assert client.post(
        "/api/merchants/m1/probe",
        headers={"Origin": "https://evil.connexup-uat.net", "X-Media-Request": "1"},
    ).status_code == 403
    assert client.post(
        "/api/merchants/m1/probe",
        headers={"Origin": "https://social-media.connexup-uat.net"},
    ).status_code == 403
    assert client.post(
        "/api/merchants/m1/probe",
        headers={
            "Origin": "https://social-media.connexup-uat.net",
            "X-Media-Request": "1",
        },
    ).status_code == 200
    assert raw.assets.find_one({"_id": "a"})["merchant_id"] == "m1"


def test_uat_merchant_name_comes_from_the_imported_catalog():
    app, _ = _app()

    response = TestClient(app).get(
        "/api/merchants/m1/probe",
        headers={"Cookie": "AMSessionId=good"},
    )

    assert response.status_code == 200
    assert response.json()["merchant_name"] == "Imported m1"


def test_profileless_merchant_can_reach_asset_routes_without_loading_a_brand_profile():
    app, _ = _app()

    class ProfilelessAM(FakeAM):
        def profile(self, cookie, merchant_id):
            raise AssertionError("asset requests must not require a brand profile")

    app.state.am = ProfilelessAM()

    @app.post("/api/merchants/m1/assets")
    def asset_probe(request: Request):
        return {"profile": request.state.merchant_profile}

    response = TestClient(app).post(
        "/api/merchants/m1/assets",
        headers={
            "Cookie": "AMSessionId=good",
            "Origin": "https://social-media.connexup-uat.net",
            "X-Media-Request": "1",
        },
    )

    assert response.status_code == 200
    assert response.json() == {"profile": None}


def test_unimported_am_merchant_cannot_be_opened_directly():
    app, raw = _app(imported_merchant_ids=())
    client = TestClient(app)

    response = client.get(
        "/api/merchants/m1/probe",
        headers={"Cookie": "AMSessionId=good"},
    )

    assert response.status_code == 404
    assert response.json()["error"]["code"] == "merchant_not_imported"
    assert raw.merchants.count_documents({"_id": "m1"}) == 0


@pytest.mark.parametrize("has_profile", [True, False])
def test_context_uses_a_profile_only_when_available(has_profile):
    from app.routes.merchant_context import router

    app, _ = _app()

    class ProfilelessAM(FakeAM):
        def profile(self, cookie, merchant_id):
            if not has_profile:
                raise AMClientError(404, "RESTAURANT_BRAND_PROFILE_NOT_FOUND", "no profile")
            return super().profile(cookie, merchant_id)

    app.state.am = ProfilelessAM()
    app.include_router(router, prefix="/api/merchants/{merchant_id}")
    response = TestClient(app).get(
        "/api/merchants/m1/context", headers={"Cookie": "AMSessionId=good"},
    )
    assert response.status_code == 200
    profile = response.json()["profile"]
    if has_profile:
        assert profile["name"] == "Merchant"
    else:
        assert profile is None
    assert response.json()["merchant"]["merchant_name"] == "Imported m1"


def test_middleware_returns_503_when_maintenance_enabled():
    app, raw = _app()
    maintenance.enable(raw)
    response = TestClient(app).post(
        "/api/merchants/m1/probe",
        headers={
            "Cookie": "AMSessionId=good",
            "Origin": "https://social-media.connexup-uat.net",
            "X-Media-Request": "1",
        },
    )
    assert response.status_code == 503
    assert raw.assets.count_documents({}) == 0


def test_profile_outage_does_not_block_the_merchant_workspace(caplog):
    from app.routes.merchant_context import router

    app, _ = _app()

    class UnavailableProfileAM(FakeAM):
        def profile(self, cookie, merchant_id):
            raise AMClientError(503, "profile_unavailable", "temporarily unavailable")

    app.state.am = UnavailableProfileAM()
    app.include_router(router, prefix="/api/merchants/{merchant_id}")
    response = TestClient(app).get("/api/merchants/m1/context", headers={"Cookie": "AMSessionId=good"})
    assert response.status_code == 200
    assert response.json()["profile"] is None
    assert "profile_unavailable" in caplog.text


@pytest.mark.parametrize(("method", "path", "wants_profile"), [
    ("POST", "/api/merchants/m1/prompts/optimize", True),
    ("POST", "/api/merchants/m1/whole-image/tasks", True),
    ("GET", "/api/merchants/m1/whole-image/tasks", False),
    ("GET", "/api/merchants/m1/brands", True),
])
@pytest.mark.parametrize("has_profile", [True, False])
def test_merchant_requests_load_optional_profiles(method, path, wants_profile, has_profile):
    app, _ = _app()

    class ProfileAM(FakeAM):
        def profile(self, cookie, merchant_id):
            assert wants_profile, "listing historical tasks must not load current profiles"
            if not has_profile:
                raise AMClientError(404, "RESTAURANT_BRAND_PROFILE_NOT_FOUND", "no profile")
            return super().profile(cookie, merchant_id)

    app.state.am = ProfileAM()

    def probe(request: Request):
        return {"profile": request.state.merchant_profile}

    app.add_api_route(path, probe, methods=[method])
    response = TestClient(app).request(method, path, headers={
        "Cookie": "AMSessionId=good", "Origin": "https://social-media.connexup-uat.net", "X-Media-Request": "1",
    })
    assert response.status_code == 200
    if wants_profile and has_profile:
        assert response.json()["profile"]["name"] == "Merchant"
    else:
        assert response.json()["profile"] is None

def _bypass_app(origin: str = "http://127.0.0.1:5173", bypass: bool = True, merchant: str = "local-merchant"):
    app = FastAPI()
    raw = mongomock.MongoClient().db
    maintenance.initialize(raw)
    raw.merchant_profiles.insert_one(
        {
            "_id": merchant,
            "source": {
                "brand": {"canonical_name": "SEE JOY", "positioning": "LOCAL_BACKGROUND"},
                "locations": [{"place_id": "p1", "name": "One", "core_highlights": ["hot pot"]}],
            },
        }
    )
    raw.merchants.insert_one({"_id": merchant, "name": "SEE JOY喜聚"})
    app.state.raw_db = raw
    app.state.settings = Settings(
        social_media_origin=origin,
        am_bypass_local=bypass,
        am_bypass_merchant_id=merchant,
    )
    app.state.am = FakeAM()
    app.state.local_store = SimpleNamespace(name="local")
    app.middleware("http")(merchant_context_middleware)

    @app.get("/api/merchants/{merchant_id}/probe")
    def probe(merchant_id: str, request: Request):
        return {
            "merchant_id": request.state.merchant_id,
            "user_id": request.state.merchant_context["user_id"],
            "merchant_name": request.state.merchant_context["merchant_name"],
            "store": getattr(request.state.store, "name", "am"),
        }

    @app.get("/api/merchants/{merchant_id}/brands")
    def brands(merchant_id: str, request: Request):
        return {"profile": request.state.merchant_profile}

    @app.post("/api/merchants/{merchant_id}/probe")
    def write_probe(merchant_id: str, request: Request):
        return {"ok": True}

    return app, raw


def test_local_bypass_serves_context_and_local_store_without_a_cookie():
    app, _ = _bypass_app()
    client = TestClient(app)
    response = client.get("/api/merchants/local-merchant/probe")
    assert response.status_code == 200
    assert response.json() == {
        "merchant_id": "local-merchant",
        "user_id": "local-dev",
        "merchant_name": "SEE JOY喜聚",
        "store": "local",
    }


def test_local_bypass_uses_the_imported_merchant_name():
    app, raw = _bypass_app()
    raw.merchants.update_one(
        {"_id": "local-merchant"}, {"$set": {"name": "Imported local name"}}
    )

    response = TestClient(app).get("/api/merchants/local-merchant/probe")

    assert response.status_code == 200
    assert response.json()["merchant_name"] == "Imported local name"


def test_local_bypass_uses_only_imported_merchants_and_rejects_unknown_ids():
    app, raw = _bypass_app()
    raw.merchants.insert_many([
        {"_id": "keke", "name": "Keke Food可可小卤"},
        {"_id": "szechuan", "name": "Szechuan Gourmet"},
    ])
    client = TestClient(app)
    assert client.get("/api/merchants/local-merchant/probe").json()["merchant_name"] == "SEE JOY喜聚"
    assert client.get("/api/merchants/keke/probe").json()["merchant_name"] == "Keke Food可可小卤"
    assert client.get("/api/merchants/szechuan/probe").json()["merchant_name"] == "Szechuan Gourmet"
    assert client.get("/api/merchants/unknown/probe").status_code == 404


def test_local_bypass_reads_stored_profile_when_available():
    app, _ = _bypass_app()
    body = TestClient(app).get("/api/merchants/local-merchant/brands").json()["profile"]
    assert body["name"] == "SEE JOY"


def test_local_bypass_allows_the_vite_origin_for_writes():
    app, _ = _bypass_app()
    client = TestClient(app)
    ok = client.post(
        "/api/merchants/local-merchant/probe",
        headers={"Origin": "http://127.0.0.1:5173", "X-Media-Request": "1"},
    )
    assert ok.status_code == 200
    assert client.post("/api/merchants/local-merchant/probe", headers={"Origin": "http://evil.test", "X-Media-Request": "1"}).status_code == 403


def test_the_local_bypass_is_ignored_when_it_is_disabled_or_the_origin_is_public():
    app, _ = _bypass_app(bypass=False)
    disabled = TestClient(app).get("/api/merchants/local-merchant/probe")
    assert disabled.status_code == 200
    assert disabled.json()["user_id"] == "anonymous"

    public, _ = _bypass_app(origin="https://social-media.connexup-uat.net")
    deployed = TestClient(public).get("/api/merchants/local-merchant/probe")
    assert deployed.status_code == 200
    assert deployed.json()["user_id"] == "anonymous"


def test_middleware_resolves_am_identity_cookie_on_video_review_and_caches_it():
    from app.middleware import clear_identity_cache

    clear_identity_cache()
    app, _ = _app()
    calls = []

    class IdentityAM(FakeAM):
        def identity(self, cookie):
            calls.append(cookie)
            if "valid-sess" in cookie:
                return {
                    "id": "u-99",
                    "email": "simon.zheng@connexup.net",
                    "first_name": "Simon",
                    "last_name": "Zheng",
                    "roles": [],
                }
            return None

    app.state.am = IdentityAM()

    @app.get("/api/merchants/{merchant_id}/video-review/batches")
    def vr_batches(request: Request):
        return request.state.actor

    client = TestClient(app)
    # Without AMSessionId cookie -> stays anonymous, zero AM call
    anon = client.get("/api/merchants/m1/video-review/batches").json()
    assert anon["user_id"] == "anonymous"
    assert anon["authenticated"] is False
    assert calls == []

    # With valid AMSessionId cookie -> resolves real user and caches subsequent call
    authed1 = client.get(
        "/api/merchants/m1/video-review/batches",
        headers={"Cookie": "AMSessionId=valid-sess"},
    ).json()
    authed2 = client.get(
        "/api/merchants/m1/video-review/batches",
        headers={"Cookie": "AMSessionId=valid-sess"},
    ).json()
    assert authed1 == {
        "user_id": "u-99",
        "user_name": "Simon Zheng",
        "email": "simon.zheng@connexup.net",
        "authenticated": True,
    }
    assert authed2 == authed1
    assert len(calls) == 1
    clear_identity_cache()
