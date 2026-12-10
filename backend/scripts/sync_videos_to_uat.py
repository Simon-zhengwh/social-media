"""Batch-sync curated, picked, or passed video clips at original quality to AM Console UAT.

Supports ``--dry-run`` for zero-network, zero-SMB, zero-DB-write selection preview and
size estimation, plus real 3-step large-file upload to AM Console Media Library.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

BACKEND_ROOT = Path(__file__).resolve().parents[1]
PROJECT_ROOT = BACKEND_ROOT.parent
if str(BACKEND_ROOT) not in sys.path:
    sys.path.insert(0, str(BACKEND_ROOT))

from app.config import BACKEND_DIR, get_settings  # noqa: E402
from app.db import create_client  # noqa: E402
from app.services import video_filter_uat_sync as uat_sync  # noqa: E402
from app.services import video_filters as store  # noqa: E402
from app.services.material_filter_uat_sync import SyncError, session_cookie  # noqa: E402
from app.services.scoped_db import ScopedDatabase  # noqa: E402


def configure_env_file(env_file: str | Path | None) -> None:
    if env_file is not None and str(env_file).strip():
        candidate = Path(env_file)
        if not candidate.is_file() and not candidate.is_absolute():
            for base in (PROJECT_ROOT, BACKEND_DIR):
                alt = base / candidate
                if alt.is_file():
                    candidate = alt
                    break
        if not candidate.is_file():
            raise SystemExit(f"找不到环境配置文件：{env_file}")
        os.environ["SOCIAL_MEDIA_ENV_FILE"] = str(candidate.resolve())
    elif not os.environ.get("SOCIAL_MEDIA_ENV_FILE"):
        default_env = BACKEND_DIR / ".env.local"
        if default_env.is_file():
            os.environ["SOCIAL_MEDIA_ENV_FILE"] = str(default_env.resolve())
    get_settings.cache_clear()


def _run_json(command: list[str]) -> Any:
    try:
        result = subprocess.run(
            command,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=60,
        )
    except FileNotFoundError as exc:
        raise SystemExit(f"找不到命令：{command[0]}，请确认 Orca CLI 已安装并在 PATH 中。") from exc
    if result.returncode != 0:
        raise SystemExit(f"命令失败：{' '.join(command)}\n{(result.stderr or '').strip()}")
    stdout = (result.stdout or "").strip()
    try:
        return json.loads(stdout)
    except ValueError as exc:
        raise SystemExit(f"命令输出非合法 JSON：{' '.join(command)}") from exc


def _match_tab_pages(payload: Any, host: str) -> list[str]:
    tabs = (payload or {}).get("result", {}).get("tabs") or []
    matched_pages: list[str] = []
    for tab in tabs:
        url = str(tab.get("url") or "")
        tab_host = (urlsplit(url).hostname or "").casefold()
        if host and (tab_host == host or host in url.casefold()):
            page_id = str(tab.get("browserPageId") or "").strip()
            if page_id and page_id not in matched_pages:
                matched_pages.append(page_id)
    return matched_pages


def cookie_from_orca(base_url: str) -> str:
    """Reuse the AM session of an open Orca tab on the AM Console host."""
    host = (urlsplit(base_url).hostname or "").casefold()
    payload = _run_json(["orca", "tab", "list", "--json"])
    matched_pages = _match_tab_pages(payload, host)
    if not matched_pages:
        fallback_payload = _run_json(["orca", "tab", "list", "--worktree", "all", "--json"])
        matched_pages = _match_tab_pages(fallback_payload, host)
    if not matched_pages:
        raise SystemExit(
            f"没有找到打开 {base_url} 的 Orca 标签页，请先在 Orca 浏览器打开 AM Console 并登录。"
        )
    for page_id in matched_pages:
        cookies = _run_json(["orca", "cookie", "get", "--page", page_id, "--json"])
        for cookie in (cookies or {}).get("result", {}).get("cookies") or []:
            if cookie.get("name") == "AMSessionId" and str(cookie.get("value") or "").strip():
                return f"AMSessionId={str(cookie['value']).strip()}"
    raise SystemExit("该标签页没有 AMSessionId 会话，请在浏览器里登录 AM Console 后重试。")


def _resolve_cookie(
    cookie_arg: str,
    cookie_file: str,
    *,
    orca_auto: bool = False,
    am_base: str = "",
) -> str:
    if str(cookie_arg or "").strip():
        return str(cookie_arg).strip()
    if str(cookie_file or "").strip():
        path = Path(cookie_file)
        if not path.is_file():
            raise SystemExit(f"找不到 Cookie 文件：{cookie_file}")
        return path.read_text(encoding="utf-8").strip()
    env_cookie = os.environ.get("AM_UAT_COOKIE", "").strip()
    if env_cookie:
        return env_cookie
    if orca_auto:
        return cookie_from_orca(am_base or uat_sync.DEFAULT_AM_BASE_URL)
    return ""


def _print_dry_run(plan: dict[str, Any], *, scheme: dict[str, Any], merchant_id: str, am_base: str) -> None:
    total = int(plan.get("total") or 0)
    total_bytes = int(plan.get("estimated_total_bytes") or 0)
    total_gb = float(plan.get("estimated_total_gb") or 0.0)
    total_mb = total_bytes / (1024 * 1024)

    print("=" * 72)
    print("视频原画质同步 UAT Media Library — Dry-Run 预演")
    print("=" * 72)
    print(f"商户 ID        : {merchant_id}")
    print(f"筛选方案       : {scheme.get('name')} ({scheme.get('_id')})")
    print(f"选片范围       : {plan.get('scope')} (limit={plan.get('limit')})")
    print(f"目标 AM 地址   : {am_base}")
    print(f"精选条目数     : {total} 条")
    print(f"预估上传体积   : {total_gb:.3f} GB ({total_mb:.1f} MB)")
    print("-" * 72)

    def _fmt_counts(counts: dict[str, int]) -> str:
        return " | ".join(f"{k}: {v}" for k, v in counts.items()) if counts else "(无)"

    print(f"大类分布       : {_fmt_counts(plan.get('category_counts') or {})}")
    print(f"画幅分布       : {_fmt_counts(plan.get('orientation_counts') or {})}")
    print(f"分辨率档位     : {_fmt_counts(plan.get('resolution_counts') or {})}")
    print(f"原画质导出模式 : {_fmt_counts(plan.get('export_mode_counts') or {})}")
    print("-" * 72)

    items = plan.get("items") or []
    for idx, item in enumerate(items, start=1):
        est_mb = int(item.get("estimated_bytes") or 0) / (1024 * 1024)
        tags_str = ", ".join(item.get("tags") or [])
        kw_list = item.get("keywords") or []
        kw_preview = ", ".join(kw_list[:6]) + (" …" if len(kw_list) > 6 else "")
        print(
            f"[{idx:02d}] {item['filename']}  "
            f"({item['category']} | {item['orientation']} | {item['resolution']} [{item['resolution_tier']}] | "
            f"{item['duration_sec']:.1f}s | Q{item['quality_score']} | {item['export_mode']} | ~{est_mb:.1f}MB)"
        )
        print(f"     tags({len(item.get('tags') or [])}): [{tags_str}]")
        print(f"     keywords({len(kw_list)}): [{kw_preview}]")
    print("=" * 72)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="将视频素材筛选通过/精选切片以原画质批量同步至 AM Console UAT 媒体库"
    )
    parser.add_argument("--env-file", default="backend/.env.local", help="环境配置文件路径")
    parser.add_argument("--merchant-id", default="", help="商户 ID（默认读取 AM_BYPASS_MERCHANT_ID）")
    parser.add_argument("--scheme-id", required=True, help="视频筛选方案 ID")
    parser.add_argument(
        "--scope",
        choices=["curated", "picked", "all_passed"],
        default="curated",
        help="选片范围：curated（均衡精选）/ picked（已入选）/ all_passed（全部通过）",
    )
    parser.add_argument("--limit", type=int, default=50, help="最多同步条数（curated 默认 50）")
    parser.add_argument("--dry-run", action="store_true", help="仅预演挑片清单与统计，不读 SMB、不发请求、不改库")
    parser.add_argument("--cookie", default="", help="AMSessionId token 或完整 Cookie 头")
    parser.add_argument("--cookie-file", default="", help="包含 AMSessionId 的文件路径")
    parser.add_argument(
        "--orca-auto",
        action="store_true",
        help="从打开 AM Console 的 Orca 浏览器标签页自动读取 AMSessionId Cookie",
    )
    parser.add_argument("--am-base-url", default="", help="覆盖 AM Console 基地址（默认 https://am.connexup-uat.net）")
    parser.add_argument("--no-keywords", action="store_true", help="complete-upload 不发送 keywords 字段")
    parser.add_argument("--force", action="store_true", help="忽略 uat_am_media_library_id 标记强制重传")
    parser.add_argument("--keep-exported-dir", default="", help="保留原画质导出 MP4 的本地目录（用于复查）")
    args = parser.parse_args(argv)

    configure_env_file(args.env_file)
    settings = get_settings()
    merchant_id = (args.merchant_id or settings.am_bypass_merchant_id or "").strip()
    if not merchant_id:
        raise SystemExit("缺少商户 ID：请传 --merchant-id 或配置 AM_BYPASS_MERCHANT_ID。")

    client = create_client(settings.mongodb_uri)
    try:
        db = ScopedDatabase(client[settings.mongodb_database], merchant_id)
        scheme = store.get_scheme(db, args.scheme_id)
        resolved_base = uat_sync.am_base_url(settings, args.am_base_url)

        if args.dry_run:
            plan = uat_sync.plan_sync(
                db,
                settings,
                scheme,
                scope=args.scope,
                limit=args.limit,
                force=args.force,
                send_keywords=not args.no_keywords,
            )
            _print_dry_run(plan, scheme=scheme, merchant_id=merchant_id, am_base=resolved_base)
            return 0

        raw_cookie = _resolve_cookie(
            args.cookie,
            args.cookie_file,
            orca_auto=args.orca_auto,
            am_base=resolved_base,
        )
        cookie = session_cookie(raw_cookie)
        if not cookie:
            raise SystemExit(
                "缺少 AM 会话 Cookie：请使用 --orca-auto 自动读取，或通过 --cookie、--cookie-file、环境变量 AM_UAT_COOKIE 提供。"
            )

        sync_id = store.new_id("vsync")
        db[uat_sync.SYNC_COLLECTION].insert_one(
            {
                "_id": sync_id,
                "scheme_id": scheme["_id"],
                "folder_id": scheme.get("folder_id"),
                "status": "queued",
                "scope": args.scope,
                "limit": int(args.limit),
                "dry_run": False,
                "force": bool(args.force),
                "am_base_url": resolved_base,
                "send_keywords": not args.no_keywords,
                "counters": {"total": 0, "done": 0, "uploaded": 0, "failed": 0, "skipped": 0},
                "summary": {},
                "current": "",
                "error": None,
                "items": [],
                "created_at": uat_sync.now(),
                "started_at": None,
                "finished_at": None,
            }
        )
        result = uat_sync.run_sync(
            db,
            settings,
            scheme,
            sync_id,
            cookie,
            scope=args.scope,
            limit=args.limit,
            force=args.force,
            am_base=resolved_base,
            send_keywords=not args.no_keywords,
            keep_exported_dir=args.keep_exported_dir,
        )
        counters = result.get("counters") or {}
        print(
            f"同步结束 ({result.get('status')})：总计 {counters.get('total', 0)}，"
            f"成功 {counters.get('uploaded', 0)}，失败 {counters.get('failed', 0)}"
        )
        if result.get("error"):
            print(f"错误：{result['error']}")
        return 0 if result.get("status") == "succeeded" else 1
    except SyncError as exc:
        raise SystemExit(f"同步失败（{exc.code}）：{exc.message}") from exc
    finally:
        client.close()


if __name__ == "__main__":
    raise SystemExit(main())
