from __future__ import annotations

import hashlib
import logging
import re
import threading
import time
from http.cookies import SimpleCookie
from urllib.parse import unquote

from fastapi import Request
from fastapi.responses import JSONResponse

from app.config import local_bypass_enabled
from app.services import maintenance, merchant_profile
from app.services.am_client import AMClientError
from app.services.media_object_store import create_merchant_store
from app.services.scoped_db import ScopedDatabase

MERCHANT_PATH = re.compile(r"^/api/merchants/([^/]+)(?:/|$)")
WRITE_METHODS = frozenset({"POST", "PUT", "PATCH", "DELETE"})
LOCAL_ORIGINS = frozenset({"http://127.0.0.1:5173", "http://localhost:5173"})
# Any visitor may open a merchant workspace; when a valid AMSessionId cookie is present,
# AM /ajax/user/identity resolves the real employee identity on demand.
ANONYMOUS_ACTOR = {"user_id": "anonymous", "user_name": "访客", "email": "", "authenticated": False}
AM_SESSION_COOKIE = "AMSessionId"
IDENTITY_CACHE_TTL_SECONDS = 60.0
IDENTITY_MISS_TTL_SECONDS = 15.0
IDENTITY_CACHE_MAX_SIZE = 256
_identity_cache: dict[str, tuple[float, dict[str, object] | None]] = {}
_identity_cache_lock = threading.Lock()
logger = logging.getLogger(__name__)


def _extract_am_session_id(cookie: str) -> str | None:
    if not cookie or AM_SESSION_COOKIE not in cookie:
        return None
    jar = SimpleCookie()
    try:
        jar.load(cookie)
    except Exception:  # noqa: BLE001
        match = re.search(r"(?:^|;\s*)AMSessionId=([^;\s]+)", cookie)
        return match.group(1).strip() if match else None
    morsel = jar.get(AM_SESSION_COOKIE)
    value = morsel.value.strip() if morsel is not None else ""
    return value or None


def _format_identity_actor(payload: dict[str, object] | None) -> dict[str, object] | None:
    if not isinstance(payload, dict):
        return None
    user_id = str(payload.get("id") or "").strip()
    if not user_id:
        return None
    first_name = str(payload.get("first_name") or "").strip()
    last_name = str(payload.get("last_name") or "").strip()
    email = str(payload.get("email") or "").strip()
    full_name = f"{first_name} {last_name}".strip()
    if not full_name and email:
        full_name = email.split("@", 1)[0].strip() or email
    user_name = full_name or user_id
    return {
        "user_id": user_id,
        "user_name": user_name,
        "email": email,
        "authenticated": True,
    }


def _resolve_am_actor(am_client: object, cookie: str) -> dict[str, object] | None:
    identity_fn = getattr(am_client, "identity", None)
    if not callable(identity_fn):
        return None
    session_id = _extract_am_session_id(cookie)
    if not session_id:
        return None
    cache_key = hashlib.sha256(session_id.encode("utf-8")).hexdigest()
    now = time.monotonic()
    with _identity_cache_lock:
        cached = _identity_cache.get(cache_key)
        if cached is not None and cached[0] > now:
            return dict(cached[1]) if cached[1] is not None else None
    try:
        resolved = _format_identity_actor(identity_fn(cookie))
    except AMClientError as exc:
        logger.warning("Optional AM identity unavailable: code=%s", exc.code)
        return None
    ttl = IDENTITY_CACHE_TTL_SECONDS if resolved is not None else IDENTITY_MISS_TTL_SECONDS
    with _identity_cache_lock:
        if len(_identity_cache) >= IDENTITY_CACHE_MAX_SIZE:
            expired = [key for key, (exp, _) in _identity_cache.items() if exp <= now]
            for key in expired:
                _identity_cache.pop(key, None)
            if len(_identity_cache) >= IDENTITY_CACHE_MAX_SIZE:
                _identity_cache.pop(next(iter(_identity_cache)))
        _identity_cache[cache_key] = (now + ttl, resolved)
    return dict(resolved) if resolved is not None else None


def clear_identity_cache() -> None:
    with _identity_cache_lock:
        _identity_cache.clear()


def _local_bypass_context(request: Request, merchant_name: str) -> dict[str, object] | None:
    """Return a stand-in merchant context when AM Console is bypassed locally.

    Enabled only through AM_BYPASS_LOCAL and only when this process serves a loopback
    origin, so a deployed host cannot switch the bypass on with a stray environment
    variable. The merchant id still comes from the URL, so every query stays scoped.
    """
    settings = request.app.state.settings
    if not local_bypass_enabled(settings):
        return None
    return {
        "user_id": "local-dev",
        "user_name": "本地开发",
        "email": "",
        "authenticated": True,
        "merchant_name": merchant_name,
    }


def is_local_bypass(request: Request) -> bool:
    """True when this request runs under the local AM bypass."""
    return local_bypass_enabled(getattr(request.app.state, "settings", None))


async def merchant_context_middleware(request: Request, call_next):
    match = MERCHANT_PATH.match(request.url.path)
    if not match:
        return await call_next(request)

    merchant_id = unquote(match.group(1))
    cookie = request.headers.get("cookie", "").strip()
    merchant = request.app.state.raw_db.merchants.find_one({"_id": merchant_id})
    if merchant is None:
        return _error(404, "merchant_not_imported", "商户未导入 social-media")
    merchant_name = str(merchant.get("name") or merchant_id)
    bypass = _local_bypass_context(request, merchant_name)
    merchant_path = request.url.path[match.end(1):]
    # The imported catalog is the only gate: a merchant in it opens for every visitor,
    # whether or not this browser carries an AM Console session.
    actor: dict[str, object] = dict(bypass or ANONYMOUS_ACTOR)
    wants_identity = bypass is None and (
        merchant_path == "/context"
        or (merchant_path.startswith("/video-review") and not merchant_path.endswith("/media"))
    )
    if wants_identity:
        resolved = _resolve_am_actor(request.app.state.am, cookie)
        if resolved is not None:
            actor = resolved
    request.state.merchant_id = merchant_id
    request.state.am_cookie = cookie
    request.state.actor = actor
    request.state.merchant_context = {
        "user_id": actor.get("user_id"),
        "user_name": actor.get("user_name"),
        "merchant_id": merchant_id,
        "merchant_name": merchant_name,
    }
    request.state.merchant_profile = None
    wants_profile = (
        merchant_path == "/context"
        or merchant_path == "/brands" or merchant_path.startswith("/brands/")
        or (request.method.upper() == "POST" and merchant_path in {"/prompts/optimize", "/whole-image/tasks"})
    )
    if wants_profile:
        if bypass is not None:
            request.state.merchant_profile = merchant_profile.stored_profile(request.app.state.raw_db, merchant_id)
        else:
            try:
                request.state.merchant_profile = merchant_profile.project_profile(
                    merchant_profile.load_profile(request.app.state.am, cookie, merchant_id)
                )
            except AMClientError as exc:
                # The profile is prompt decoration, never a gate: a missing AM session or
                # an unreadable profile must not stop the workspace from opening.
                logger.warning("Optional merchant profile unavailable: merchant=%s code=%s", merchant_id, exc.code)
    request.state.db = ScopedDatabase(request.app.state.raw_db, merchant_id)
    if bypass is not None:
        # Local dev keeps files on disk; UAT routes them through AM media storage.
        request.state.store = request.app.state.local_store
    else:
        request.state.store = create_merchant_store(
            request.app.state.settings,
            request.state.db,
            request.app.state.am,
            merchant_id,
        )

    if request.method.upper() in WRITE_METHODS:
        origin = request.headers.get("origin")
        if bypass is not None:
            local_origin = request.app.state.settings.social_media_origin.rstrip("/")
            allowed_origin = origin in LOCAL_ORIGINS or origin == local_origin
        else:
            allowed_origin = origin == request.app.state.settings.social_media_origin
        if not allowed_origin:
            return _error(403, "csrf_origin_rejected", "写请求来源不受信任")
        if request.headers.get("x-media-request") != "1":
            return _error(403, "csrf_header_required", "写请求缺少 X-Media-Request 头")
        try:
            with maintenance.admit(request.app.state.raw_db):
                return await call_next(request)
        except maintenance.MaintenanceError as exc:
            return _error(503, "maintenance_enabled", str(exc))
    return await call_next(request)


def _error(status_code: int, code: str, message: str) -> JSONResponse:
    return JSONResponse(status_code=status_code, content={"error": {"code": code, "message": message}})
