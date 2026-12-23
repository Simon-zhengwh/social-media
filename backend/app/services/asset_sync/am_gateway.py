"""Unified AM Console AJAX gateway and Orca browser cookie reader for UAT -> Prod sync."""

from __future__ import annotations

import json
import subprocess
from typing import Any
from urllib.parse import quote, urlsplit

import httpx

from app.services.asset_sync.errors import (
    MediaMigrationError,
    sanitize_text,
    validate_base_url,
    validate_cookie,
)

MEDIA_PAGE_LIMIT = 100
CLIP_PAGE_LIMIT = 200
TEMPLATE_PAGE_LIMIT = 100
MERCHANT_PAGE_LIMIT = 100
MAX_TAGS = 5
MAX_KEYWORDS = 40

CONNECTION_ERRORS = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.RemoteProtocolError,
    httpx.PoolTimeout,
)


def create_am_client(
    base_url: str,
    cookie: str,
    transport: httpx.BaseTransport | None = None,
    *,
    timeout: float = 120.0,
) -> httpx.Client:
    """HTTP client carrying AM Console session cookie, mirroring console AJAX requests."""
    return httpx.Client(
        base_url=base_url.rstrip("/"),
        headers={
            "Cookie": cookie,
            "Accept": "application/json",
            "Origin": base_url.rstrip("/"),
        },
        timeout=timeout,
        follow_redirects=True,
        transport=transport,
    )


def create_clean_client(
    transport: httpx.BaseTransport | None = None,
    *,
    timeout: float = 180.0,
) -> httpx.Client:
    """Cookie-free HTTP client for CDN downloads and Azure Blob SAS transfers."""
    return httpx.Client(
        timeout=timeout,
        follow_redirects=True,
        transport=transport,
    )


def _extract_error_detail(response: httpx.Response) -> str:
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                return sanitize_text(err.get("message") or err.get("code") or "", max_len=160)
            if payload.get("message"):
                return sanitize_text(payload.get("message"), max_len=160)
    except (ValueError, AttributeError):
        pass
    return ""


def reject_auth(response: httpx.Response, *, label: str, prefix: str) -> None:
    if response.status_code not in {401, 403}:
        return
    detail = _extract_error_detail(response)
    suffix = f"：{detail}" if detail else ""
    if response.status_code == 401:
        raise MediaMigrationError(
            f"{prefix}_cookie_invalid",
            f"{label} Cookie 无效或已过期（HTTP 401{suffix}）",
            401,
        )
    raise MediaMigrationError(
        f"{prefix}_access_rejected",
        f"{label} 拒绝访问该商户或接口（HTTP 403{suffix}）",
        403,
    )


def _request_json(
    client: httpx.Client,
    method: str,
    path: str,
    *,
    label: str,
    prefix: str,
    action: str,
    json_body: dict[str, Any] | None = None,
    params: dict[str, Any] | None = None,
    expected_statuses: tuple[int, ...] = (200, 201),
    allow_statuses: tuple[int, ...] = (),
) -> tuple[int, Any]:
    try:
        response = client.request(method, path, json=json_body, params=params)
    except CONNECTION_ERRORS as exc:
        raise MediaMigrationError(
            f"{prefix}_unavailable",
            f"无法连接 {label}（{action}：{exc.__class__.__name__}）",
            502,
        ) from exc

    if response.status_code in allow_statuses:
        try:
            return response.status_code, response.json()
        except ValueError:
            return response.status_code, None

    reject_auth(response, label=label, prefix=prefix)

    if response.status_code not in expected_statuses:
        detail = _extract_error_detail(response)
        suffix = f"：{detail}" if detail else ""
        raise MediaMigrationError(
            f"{prefix}_{action}_failed",
            f"{label} {action} 失败（HTTP {response.status_code}{suffix}）",
            502 if response.status_code >= 500 else 422,
        )

    if response.status_code == 204 or not response.content:
        return response.status_code, {}

    try:
        return response.status_code, response.json()
    except ValueError as exc:
        raise MediaMigrationError(
            f"{prefix}_invalid_response",
            f"{label} {action} 响应不是有效 JSON",
            502,
        ) from exc


# --- Auth, Identity & Merchants -------------------------------------------


def get_user_identity(
    client: httpx.Client,
    *,
    label: str,
    prefix: str,
) -> dict[str, Any]:
    _, payload = _request_json(
        client,
        "GET",
        "/ajax/user/identity",
        label=label,
        prefix=prefix,
        action="identity",
    )
    if not isinstance(payload, dict):
        raise MediaMigrationError(f"{prefix}_invalid_response", f"{label} 用户信息格式异常", 502)
    first = str(payload.get("first_name") or "").strip()
    last = str(payload.get("last_name") or "").strip()
    full_name = " ".join(part for part in (first, last) if part)
    display_name = (
        str(payload.get("user_name") or "").strip()
        or full_name
        or str(payload.get("email") or "").strip()
        or str(payload.get("id") or "").strip()
    )
    return {
        "id": str(payload.get("id") or "").strip(),
        "email": str(payload.get("email") or "").strip(),
        "user_name": display_name,
        "first_name": first,
        "last_name": last,
        "roles": list(payload.get("roles") or []),
    }


def search_merchants(
    client: httpx.Client,
    *,
    label: str,
    prefix: str,
    keyword: str = "",
    max_pages: int = 20,
) -> list[dict[str, str]]:
    """Load ACTIVE merchants via image-tools search, falling back to /ajax/merchant/search on 403."""
    endpoint = "/ajax/image-tools/merchant/search"
    merchants: list[dict[str, str]] = []
    seen: set[str] = set()
    skip = 0
    for _ in range(max_pages):
        body: dict[str, Any] = {"skip": skip, "limit": MERCHANT_PAGE_LIMIT}
        if keyword.strip():
            body["keyword"] = keyword.strip()
        status_code, payload = _request_json(
            client,
            "PUT",
            endpoint,
            label=label,
            prefix=prefix,
            action="merchant_search",
            json_body=body,
            allow_statuses=(403,) if endpoint == "/ajax/image-tools/merchant/search" else (),
        )
        if status_code == 403 and endpoint == "/ajax/image-tools/merchant/search":
            endpoint = "/ajax/merchant/search"
            skip = 0
            body["skip"] = 0
            merchants.clear()
            seen.clear()
            _, payload = _request_json(
                client,
                "PUT",
                endpoint,
                label=label,
                prefix=prefix,
                action="merchant_search",
                json_body=body,
            )
        if not isinstance(payload, dict):
            break
        raw_list = payload.get("merchants")
        if not isinstance(raw_list, list) or not raw_list:
            break
        added = 0
        for entry in raw_list:
            if not isinstance(entry, dict):
                continue
            mid = str(entry.get("merchant_id") or entry.get("id") or "").strip()
            name = str(entry.get("name") or "").strip()
            if not mid or mid in seen:
                continue
            seen.add(mid)
            merchants.append({"merchant_id": mid, "name": name or mid})
            added += 1
        total = int(payload.get("total") or 0)
        skip += len(raw_list)
        if added == 0 or (total and len(seen) >= total) or len(raw_list) < MERCHANT_PAGE_LIMIT:
            break
    return merchants


def get_merchant_access(
    client: httpx.Client,
    merchant_id: str,
    *,
    label: str,
    prefix: str,
) -> dict[str, str]:
    safe_id = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "GET",
        f"/ajax/merchant/{safe_id}/access",
        label=label,
        prefix=prefix,
        action="merchant_access",
    )
    if not isinstance(payload, dict):
        raise MediaMigrationError(f"{prefix}_invalid_response", f"{label} 商户权限响应格式异常", 502)
    return {
        "user_id": str(payload.get("user_id") or "").strip(),
        "user_name": str(payload.get("user_name") or "").strip(),
        "merchant_id": str(payload.get("merchant_id") or merchant_id).strip(),
        "merchant_name": str(payload.get("merchant_name") or "").strip(),
    }


def verify_side_auth(
    *,
    base_url: str,
    cookie: str,
    label: str,
    prefix: str,
    keyword: str = "",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    clean_url = validate_base_url(base_url, f"{label} 地址")
    clean_cookie = validate_cookie(cookie, label)
    with create_am_client(clean_url, clean_cookie, transport) as client:
        identity = get_user_identity(client, label=label, prefix=prefix)
        merchants = search_merchants(client, label=label, prefix=prefix, keyword=keyword)
    return {
        "ok": True,
        "base_url": clean_url,
        "user": identity,
        "merchants": merchants,
        "total_merchants": len(merchants),
    }


# --- Orca Cookie Extraction -----------------------------------------------


def _run_orca_json(command: list[str]) -> tuple[Any | None, str | None]:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=20,
        )
    except FileNotFoundError:
        return None, "未检测到本机 Orca CLI，请手动粘贴 AM Console Cookie"
    except subprocess.TimeoutExpired:
        return None, "读取 Orca 浏览器超时，请确认 Orca 正在运行或手动粘贴 Cookie"
    except OSError as exc:
        return None, f"调用 Orca CLI 失败（{exc.__class__.__name__}），请手动粘贴 Cookie"
    if result.returncode != 0:
        detail = sanitize_text((result.stderr or result.stdout or "").strip(), max_len=160)
        return None, f"Orca 读取失败：{detail or '请确认 Orca 已运行并登录 AM Console'}"
    stdout = (result.stdout or "").strip()
    try:
        return json.loads(stdout), None
    except ValueError:
        return None, "Orca 返回非 JSON 输出，请手动粘贴 Cookie"


def _match_tab_pages(payload: Any, host: str) -> list[str]:
    tabs = (payload or {}).get("result", {}).get("tabs") or []
    matched: list[str] = []
    for tab in tabs:
        if not isinstance(tab, dict):
            continue
        url = str(tab.get("url") or "")
        tab_host = (urlsplit(url).hostname or "").casefold()
        if host and (tab_host == host or host in url.casefold()):
            page_id = str(tab.get("browserPageId") or "").strip()
            if page_id and page_id not in matched:
                matched.append(page_id)
    return matched


def read_orca_cookie(base_url: str) -> dict[str, Any]:
    """Read AMSessionId from an open Orca browser tab matching ``base_url``.

    Never raises HTTP 500 when Orca is unavailable or no matching tab exists; returns
    a clear user-friendly message instead.
    """
    clean_url = validate_base_url(base_url, "AM 地址")
    host = (urlsplit(clean_url).hostname or "").casefold()

    payload, err = _run_orca_json(["orca", "tab", "list", "--json"])
    if err:
        return {"found": False, "cookie": "", "cookie_preview": "", "message": err}

    matched_pages = _match_tab_pages(payload, host)
    if not matched_pages:
        fallback_payload, fallback_err = _run_orca_json(
            ["orca", "tab", "list", "--worktree", "all", "--json"]
        )
        if not fallback_err:
            matched_pages = _match_tab_pages(fallback_payload, host)

    if not matched_pages:
        return {
            "found": False,
            "cookie": "",
            "cookie_preview": "",
            "message": f"未在 Orca 浏览器中找到打开 {host} 的标签页，请先登录该环境或手动粘贴 Cookie",
        }

    for page_id in matched_pages:
        cookies_payload, cookie_err = _run_orca_json(
            ["orca", "cookie", "get", "--page", page_id, "--json"]
        )
        if cookie_err:
            continue
        for cookie in (cookies_payload or {}).get("result", {}).get("cookies") or []:
            if not isinstance(cookie, dict):
                continue
            if cookie.get("name") == "AMSessionId":
                token = str(cookie.get("value") or "").strip()
                if token:
                    masked = f"{token[:6]}…{token[-4:]}" if len(token) > 12 else "***"
                    return {
                        "found": True,
                        "cookie": f"AMSessionId={token}",
                        "cookie_preview": f"AMSessionId={masked}",
                        "message": f"已从 Orca 读取 {host} 的登录会话",
                    }

    return {
        "found": False,
        "cookie": "",
        "cookie_preview": "",
        "message": f"已找到 {host} 标签页，但未读取到 AMSessionId，请先在该标签页完成登录",
    }


# --- Media Library (Images & Videos) --------------------------------------


def search_media_library(
    client: httpx.Client,
    merchant_id: str,
    *,
    media_type: str,
    label: str,
    prefix: str,
) -> list[dict[str, Any]]:
    """Fetch all IMAGE or VIDEO items for one merchant, paged at limit=100."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    skip = 0
    target_type = media_type.strip().upper()
    while True:
        _, payload = _request_json(
            client,
            "PUT",
            "/ajax/media-library/search",
            label=label,
            prefix=prefix,
            action="media_search",
            json_body={
                "merchant_id": merchant_id,
                "media_library_type": target_type,
                "skip": skip,
                "limit": MEDIA_PAGE_LIMIT,
            },
        )
        raw_list = payload.get("media_libraries") if isinstance(payload, dict) else None
        if not isinstance(raw_list, list) or not raw_list:
            break
        fresh: list[dict[str, Any]] = []
        for item in raw_list:
            if not isinstance(item, dict):
                continue
            source_id = str(item.get("id") or "").strip()
            kind = str(item.get("media_library_type") or target_type).strip().upper()
            url = str(item.get("url") or "").strip()
            if kind != target_type or not source_id or not url:
                continue
            if source_id in seen:
                continue
            seen.add(source_id)
            fresh.append(item)
        if not fresh:
            break
        items.extend(fresh)
        try:
            total = int(payload.get("total") or 0) if isinstance(payload, dict) else 0
        except (TypeError, ValueError):
            total = 0
        skip += max(len(raw_list), len(fresh))
        if total and len(seen) >= total:
            break
    return items


def get_media_library_item(
    client: httpx.Client,
    merchant_id: str,
    media_id: str,
    *,
    label: str,
    prefix: str,
) -> dict[str, Any] | None:
    safe_id = quote(media_id.strip(), safe="")
    status_code, payload = _request_json(
        client,
        "GET",
        f"/ajax/media-library/get/{safe_id}",
        label=label,
        prefix=prefix,
        action="media_get",
        params={"merchant_id": merchant_id},
        allow_statuses=(404,),
    )
    if status_code == 404 or not isinstance(payload, dict):
        return None
    media = payload.get("media_library")
    return media if isinstance(media, dict) else None


def upload_media_image(
    client: httpx.Client,
    merchant_id: str,
    *,
    filename: str,
    file_base64: str,
    media_format: str,
    tags: list[str],
    preserve_original: bool = True,
    max_body_bytes: int = 0,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "category": "MEDIA_LIBRARY",
        "merchant_id": merchant_id,
        "filename": filename,
        "file_base64": file_base64,
        "media_library_type": "IMAGE",
        "media_library_format": media_format,
        "tags": list(tags or [])[:MAX_TAGS],
        "preserve_original": bool(preserve_original),
    }
    if max_body_bytes > 0:
        encoded_size = len(json.dumps(body).encode("utf-8"))
        if encoded_size > max_body_bytes:
            raise MediaMigrationError(
                "upload_body_too_large",
                f"上传请求体 {encoded_size / 1_048_576:.2f} MB 超过上限 {max_body_bytes / 1_048_576:.2f} MB",
            )
    _, payload = _request_json(
        client,
        "POST",
        "/ajax/media-library/upload",
        label="Prod",
        prefix="prod",
        action="upload",
        json_body=body,
        expected_statuses=(200, 201),
    )
    media = payload.get("media_library") if isinstance(payload, dict) else None
    if not isinstance(media, dict) or not str(media.get("id") or "").strip():
        raise MediaMigrationError("prod_invalid_response", "Prod 上传响应缺少 media_library.id", 502)
    return media


def update_media_name(
    client: httpx.Client,
    merchant_id: str,
    media_id: str,
    name: str,
) -> dict[str, Any]:
    safe_id = quote(media_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "PUT",
        f"/ajax/media-library/{safe_id}/name",
        label="Prod",
        prefix="prod",
        action="update_name",
        json_body={"merchant_id": merchant_id, "name": name},
        expected_statuses=(200,),
    )
    media = payload.get("media_library") if isinstance(payload, dict) else None
    return media if isinstance(media, dict) else {}


def update_media_tags(
    client: httpx.Client,
    merchant_id: str,
    media_id: str,
    tags: list[str],
) -> dict[str, Any]:
    safe_id = quote(media_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "PUT",
        f"/ajax/media-library/{safe_id}/tags",
        label="Prod",
        prefix="prod",
        action="update_tags",
        json_body={"merchant_id": merchant_id, "tags": list(tags or [])[:MAX_TAGS]},
        expected_statuses=(200,),
    )
    media = payload.get("media_library") if isinstance(payload, dict) else None
    return media if isinstance(media, dict) else {}


# --- Large Video Upload & 16D Video Clips ---------------------------------


def initiate_large_file_upload(
    client: httpx.Client,
    merchant_id: str,
    *,
    filename: str,
    media_format: str = "MP4",
) -> dict[str, Any]:
    _, payload = _request_json(
        client,
        "POST",
        "/ajax/media-library/large-file/init-upload",
        label="Prod",
        prefix="prod",
        action="init_upload",
        json_body={
            "category": "MEDIA_LIBRARY",
            "merchant_id": merchant_id,
            "filename": filename,
            "media_library_format": media_format,
        },
        expected_statuses=(200, 201),
    )
    if not isinstance(payload, dict):
        raise MediaMigrationError("prod_invalid_response", "Prod init-upload 响应格式异常", 502)
    upload_reference = str(payload.get("upload_reference") or "").strip()
    upload_url = str(payload.get("upload_url") or "").strip()
    if not upload_reference or not upload_url:
        raise MediaMigrationError(
            "prod_invalid_response", "Prod init-upload 缺少 upload_reference 或 upload_url", 502
        )
    return {
        "upload_reference": upload_reference,
        "upload_url": upload_url,
        "expires_at": payload.get("expires_at"),
    }


def complete_large_file_upload(
    client: httpx.Client,
    merchant_id: str,
    *,
    upload_reference: str,
    filename: str,
    tags: list[str],
    keywords: list[str] | None = None,
    preview_video_key: str | None = None,
) -> dict[str, Any]:
    body: dict[str, Any] = {
        "category": "MEDIA_LIBRARY",
        "merchant_id": merchant_id,
        "upload_reference": upload_reference,
        "filename": filename,
        "tags": list(tags or [])[:MAX_TAGS],
    }
    if keywords is not None:
        body["keywords"] = list(keywords)[:MAX_KEYWORDS]
    if preview_video_key:
        body["preview_video_key"] = preview_video_key
    _, payload = _request_json(
        client,
        "PUT",
        "/ajax/media-library/large-file/complete-upload",
        label="Prod",
        prefix="prod",
        action="complete_upload",
        json_body=body,
        expected_statuses=(200, 201),
    )
    media = (
        payload.get("media_library")
        if isinstance(payload, dict) and isinstance(payload.get("media_library"), dict)
        else payload
    )
    if not isinstance(media, dict) or not str(media.get("id") or "").strip():
        raise MediaMigrationError(
            "prod_invalid_response", "Prod complete-upload 响应缺少 media_library.id", 502
        )
    return media


def search_video_clips(
    client: httpx.Client,
    merchant_id: str,
    *,
    label: str,
    prefix: str,
    media_id: str | None = None,
    status: str | None = None,
) -> tuple[list[dict[str, Any]], dict[str, int]]:
    """Fetch all non-deleted video clips (APPROVED / REVIEW_NEEDED / EXCLUDED when status=None)."""
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    status_counts: dict[str, int] = {}
    skip = 0
    while True:
        body: dict[str, Any] = {
            "merchant_id": merchant_id,
            "status": status,
            "skip": skip,
            "limit": CLIP_PAGE_LIMIT,
        }
        if media_id:
            body["media_id"] = media_id
        _, payload = _request_json(
            client,
            "PUT",
            "/ajax/media-library/video-clips/search",
            label=label,
            prefix=prefix,
            action="video_clips_search",
            json_body=body,
        )
        if not isinstance(payload, dict):
            break
        if isinstance(payload.get("status_counts"), dict):
            status_counts = {
                str(k): int(v or 0) for k, v in payload["status_counts"].items()
            }
        raw_list = payload.get("items")
        if not isinstance(raw_list, list) or not raw_list:
            break
        fresh = []
        for clip in raw_list:
            if not isinstance(clip, dict):
                continue
            cid = str(clip.get("id") or "").strip()
            if not cid or cid in seen:
                continue
            seen.add(cid)
            fresh.append(clip)
        if not fresh:
            break
        items.extend(fresh)
        total = int(payload.get("total") or 0)
        skip += max(len(raw_list), len(fresh))
        if total and len(seen) >= total:
            break
    return items, status_counts


def batch_upsert_video_clips(
    client: httpx.Client,
    merchant_id: str,
    clips: list[dict[str, Any]],
) -> int:
    _, payload = _request_json(
        client,
        "POST",
        "/ajax/media-library/video-clips/batch-upsert",
        label="Prod",
        prefix="prod",
        action="batch_upsert_clips",
        json_body={"merchant_id": merchant_id, "clips": clips},
        expected_statuses=(200, 201),
    )
    if isinstance(payload, dict):
        return int(payload.get("upserted") or len(clips))
    return len(clips)


# --- Poster Templates -----------------------------------------------------


def search_poster_templates(
    client: httpx.Client,
    merchant_id: str,
    *,
    label: str,
    prefix: str,
) -> list[dict[str, Any]]:
    safe_mid = quote(merchant_id.strip(), safe="")
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    skip = 0
    while True:
        _, payload = _request_json(
            client,
            "GET",
            f"/ajax/merchants/{safe_mid}/poster-templates",
            label=label,
            prefix=prefix,
            action="poster_templates_search",
            params={"skip": skip, "limit": TEMPLATE_PAGE_LIMIT},
        )
        if not isinstance(payload, dict):
            break
        raw_list = payload.get("templates")
        if not isinstance(raw_list, list) or not raw_list:
            break
        fresh = []
        for tpl in raw_list:
            if not isinstance(tpl, dict):
                continue
            tid = str(tpl.get("id") or "").strip()
            if not tid or tid in seen:
                continue
            seen.add(tid)
            fresh.append(tpl)
        if not fresh:
            break
        items.extend(fresh)
        total = int(payload.get("total") or 0)
        skip += max(len(raw_list), len(fresh))
        if total and len(seen) >= total:
            break
    return items


def initiate_poster_template_upload(
    client: httpx.Client,
    merchant_id: str,
    *,
    file_name: str,
    content_type: str,
    size_bytes: int,
) -> dict[str, str]:
    safe_mid = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "POST",
        f"/ajax/merchants/{safe_mid}/poster-templates/uploads",
        label="Prod",
        prefix="prod",
        action="template_init_upload",
        json_body={
            "file_name": file_name,
            "content_type": content_type,
            "bytes": int(size_bytes),
        },
        expected_statuses=(200, 201),
    )
    if not isinstance(payload, dict):
        raise MediaMigrationError("prod_invalid_response", "Prod 模板上传初始化响应格式异常", 502)
    file_ref = str(payload.get("file_ref") or "").strip()
    upload_url = str(payload.get("upload_url") or "").strip()
    if not file_ref or not upload_url:
        raise MediaMigrationError(
            "prod_invalid_response", "Prod 模板上传初始化缺少 file_ref 或 upload_url", 502
        )
    return {"file_ref": file_ref, "upload_url": upload_url}


def complete_poster_template_upload(
    client: httpx.Client,
    merchant_id: str,
    file_ref: str,
) -> dict[str, Any]:
    safe_mid = quote(merchant_id.strip(), safe="")
    safe_ref = quote(file_ref.strip(), safe="")
    _, payload = _request_json(
        client,
        "POST",
        f"/ajax/merchants/{safe_mid}/poster-templates/uploads/{safe_ref}/complete",
        label="Prod",
        prefix="prod",
        action="template_complete_upload",
        expected_statuses=(200, 201),
    )
    if not isinstance(payload, dict) or not str(payload.get("file_id") or "").strip():
        raise MediaMigrationError(
            "prod_invalid_response", "Prod 模板上传完成响应缺少 file_id", 502
        )
    return {
        "file_id": str(payload["file_id"]).strip(),
        "width": int(payload.get("width") or 0),
        "height": int(payload.get("height") or 0),
    }


def create_poster_template(
    client: httpx.Client,
    merchant_id: str,
    *,
    name: str,
    file_id: str,
    width: int,
    height: int,
) -> dict[str, Any]:
    safe_mid = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "POST",
        f"/ajax/merchants/{safe_mid}/poster-templates",
        label="Prod",
        prefix="prod",
        action="template_create",
        json_body={
            "name": name,
            "file_id": file_id,
            "width": int(width),
            "height": int(height),
        },
        expected_statuses=(200, 201),
    )
    if not isinstance(payload, dict) or not str(payload.get("id") or "").strip():
        raise MediaMigrationError("prod_invalid_response", "Prod 创建模板响应缺少 id", 502)
    return payload


# --- Brand Style (poster_settings + poster_styles) ------------------------


def get_poster_settings(
    client: httpx.Client,
    merchant_id: str,
    *,
    label: str,
    prefix: str,
) -> dict[str, Any]:
    safe_mid = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "GET",
        f"/ajax/merchants/{safe_mid}/poster-settings",
        label=label,
        prefix=prefix,
        action="poster_settings_get",
    )
    return payload if isinstance(payload, dict) else {}


def save_poster_settings(
    client: httpx.Client,
    merchant_id: str,
    body: dict[str, Any],
) -> dict[str, Any]:
    safe_mid = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "PUT",
        f"/ajax/merchants/{safe_mid}/poster-settings",
        label="Prod",
        prefix="prod",
        action="poster_settings_save",
        json_body=body,
        expected_statuses=(200,),
    )
    return payload if isinstance(payload, dict) else {}


def search_poster_styles(
    client: httpx.Client,
    merchant_id: str,
    *,
    label: str,
    prefix: str,
) -> list[dict[str, Any]]:
    safe_mid = quote(merchant_id.strip(), safe="")
    _, payload = _request_json(
        client,
        "GET",
        f"/ajax/merchants/{safe_mid}/poster-styles",
        label=label,
        prefix=prefix,
        action="poster_styles_search",
    )
    if not isinstance(payload, dict):
        return []
    styles = payload.get("styles")
    return [s for s in styles if isinstance(s, dict)] if isinstance(styles, list) else []


def create_poster_style(
    client: httpx.Client,
    merchant_id: str,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    safe_mid = quote(merchant_id.strip(), safe="")
    status_code, payload = _request_json(
        client,
        "POST",
        f"/ajax/merchants/{safe_mid}/poster-styles",
        label="Prod",
        prefix="prod",
        action="poster_style_create",
        json_body=body,
        expected_statuses=(200, 201),
        allow_statuses=(409,),
    )
    return status_code, payload if isinstance(payload, dict) else {}


def update_poster_style(
    client: httpx.Client,
    merchant_id: str,
    style_id: str,
    body: dict[str, Any],
) -> tuple[int, dict[str, Any]]:
    safe_mid = quote(merchant_id.strip(), safe="")
    safe_sid = quote(style_id.strip(), safe="")
    status_code, payload = _request_json(
        client,
        "PUT",
        f"/ajax/merchants/{safe_mid}/poster-styles/{safe_sid}",
        label="Prod",
        prefix="prod",
        action="poster_style_update",
        json_body=body,
        expected_statuses=(200,),
        allow_statuses=(409,),
    )
    return status_code, payload if isinstance(payload, dict) else {}
