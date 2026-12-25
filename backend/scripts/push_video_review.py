"""Push local edited MP4 videos + scripts/QA to the online video review board.

Usage example:
    python scripts/push_video_review.py ^
      --base-url https://social-media.connexup-uat.net ^
      --merchant-id f0750173-0113-464d-bb90-cbebb9c08ba7 ^
      --batch-slug nye-2027-v2 ^
      --batch-title "2027 跨年视频（v2）" ^
      --item-id nye-v2-01 ^
      --item-title "01 · SJ_POV 极简轻奢跨年聚餐" ^
      --platform "IG Reels" ^
      --video D:\\path\\to\\final_with_bgm.mp4 ^
      --label "v1"
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import quote, urlsplit

import httpx


def _probe_video(path: Path) -> dict[str, Any]:
    cmd = [
        "ffprobe",
        "-v",
        "error",
        "-select_streams",
        "v:0",
        "-show_entries",
        "stream=width,height:format=duration",
        "-of",
        "json",
        str(path),
    ]
    try:
        completed = subprocess.run(cmd, capture_output=True, text=True, check=False, timeout=20)
        if completed.returncode != 0:
            return {}
        data = json.loads(completed.stdout)
        streams = data.get("streams") or []
        fmt = data.get("format") or {}
        width = int(streams[0]["width"]) if streams and streams[0].get("width") else None
        height = int(streams[0]["height"]) if streams and streams[0].get("height") else None
        duration = float(fmt["duration"]) if fmt.get("duration") else None
        return {
            "width": width,
            "height": height,
            "duration_sec": round(duration, 2) if duration is not None else None,
        }
    except (OSError, ValueError, KeyError, subprocess.TimeoutExpired):
        return {}


def _read_text(path_str: str | None) -> str:
    if not path_str:
        return ""
    p = Path(path_str)
    if not p.is_file():
        return ""
    return p.read_text(encoding="utf-8", errors="replace").strip()


def _origin_of(base_url: str) -> str:
    sp = urlsplit(base_url)
    return f"{sp.scheme}://{sp.netloc}"


def push_single(args: argparse.Namespace) -> None:
    base_url = args.base_url.rstrip("/")
    origin = _origin_of(base_url)
    headers = {
        "Origin": origin,
        "X-Media-Request": "1",
    }
    merchant_q = quote(args.merchant_id, safe="")
    api_base = f"{base_url}/api/merchants/{merchant_q}/video-review"

    video_path = Path(args.video)
    if not video_path.is_file():
        print(f"ERROR: video not found: {video_path}", file=sys.stderr)
        sys.exit(2)

    meta = _probe_video(video_path)
    script_text = _read_text(args.script_file) if args.script_file else (args.script_text or "")
    storyboard_text = (
        _read_text(args.storyboard_file) if args.storyboard_file else (args.storyboard_text or "")
    )
    qa_obj: Any = None
    if args.qa_file:
        raw_qa = _read_text(args.qa_file)
        if raw_qa:
            qa_obj = json.loads(raw_qa)

    with httpx.Client(timeout=300.0, follow_redirects=True) as client:
        # 1. Fetch existing batch items so we don't drop sibling items.
        existing_items: list[dict[str, Any]] = []
        get_resp = client.get(f"{api_base}/batches/{quote(args.batch_slug, safe='')}")
        if get_resp.status_code == 200:
            existing_batch = get_resp.json()
            for row in existing_batch.get("items") or []:
                existing_items.append(
                    {
                        "item_id": row["item_id"],
                        "order": row.get("order", 0),
                        "title": row.get("title", ""),
                        "subtitle": row.get("subtitle", ""),
                        "platform": row.get("platform", ""),
                        "template_tag": row.get("template_tag", ""),
                        "script_text": row.get("script_text", ""),
                        "storyboard_text": row.get("storyboard_text", ""),
                        "qa_summary": row.get("qa_summary"),
                        "current_version_id": row.get("current_version_id"),
                    }
                )

        updated = False
        new_item = {
            "item_id": args.item_id,
            "order": args.order,
            "title": args.item_title or args.item_id,
            "subtitle": args.subtitle or "",
            "platform": args.platform or "",
            "template_tag": args.template_tag or "",
            "script_text": script_text,
            "storyboard_text": storyboard_text,
            "qa_summary": qa_obj,
        }
        for idx, row in enumerate(existing_items):
            if row["item_id"] == args.item_id:
                new_item["current_version_id"] = row.get("current_version_id")
                existing_items[idx] = new_item
                updated = True
                break
        if not updated:
            if new_item["order"] is None:
                new_item["order"] = len(existing_items) + 1
            existing_items.append(new_item)

        batch_resp = client.post(
            f"{api_base}/batches",
            headers=headers,
            json={
                "slug": args.batch_slug,
                "title": args.batch_title or args.batch_slug,
                "description": args.batch_description or "",
                "status": "open",
                "items": existing_items,
            },
        )
        batch_resp.raise_for_status()

        form: dict[str, str] = {
            "label": args.label or "",
            "change_note": args.change_note or "",
            "script_snapshot": script_text,
            "storyboard_snapshot": storyboard_text,
        }
        if meta.get("duration_sec") is not None:
            form["duration_sec"] = str(meta["duration_sec"])
        if meta.get("width") is not None:
            form["width"] = str(meta["width"])
        if meta.get("height") is not None:
            form["height"] = str(meta["height"])
        if qa_obj is not None:
            form["qa_snapshot"] = json.dumps(qa_obj, ensure_ascii=False)
        if args.replace_version is not None:
            form["replace_version"] = str(args.replace_version)

        no_bgm_path = Path(args.no_bgm_video) if args.no_bgm_video else None
        preview_path = Path(args.preview_video) if args.preview_video else None
        with video_path.open("rb") as vf:
            files: dict[str, Any] = {
                "video": (video_path.name, vf, "video/mp4"),
            }
            nbf = None
            pvf = None
            if no_bgm_path and no_bgm_path.is_file():
                nbf = no_bgm_path.open("rb")
                files["no_bgm_video"] = (no_bgm_path.name, nbf, "video/mp4")
            if preview_path and preview_path.is_file():
                pvf = preview_path.open("rb")
                files["preview_video"] = (preview_path.name, pvf, "video/mp4")
            try:
                ver_resp = client.post(
                    f"{api_base}/batches/{quote(args.batch_slug, safe='')}/items/{quote(args.item_id, safe='')}/versions",
                    headers=headers,
                    data=form,
                    files=files,
                )
            finally:
                if nbf is not None:
                    nbf.close()
                if pvf is not None:
                    pvf.close()
        if ver_resp.status_code >= 400:
            print(f"ERROR HTTP {ver_resp.status_code}: {ver_resp.text}", file=sys.stderr)
            sys.exit(1)
        ver = ver_resp.json()

    share_url = (
        f"{base_url}/?merchant_id={merchant_q}&view=video-review"
        f"&batch={quote(args.batch_slug, safe='')}&item={quote(args.item_id, safe='')}"
    )
    print(
        json.dumps(
            {
                "ok": True,
                "batch_slug": args.batch_slug,
                "item_id": args.item_id,
                "version": ver["version"],
                "label": ver["label"],
                "size_bytes": ver["size_bytes"],
                "duration_sec": ver.get("duration_sec"),
                "width": ver.get("width"),
                "height": ver.get("height"),
                "video_url": ver["video_url"],
                "preview_video_url": ver.get("preview_video_url"),
                "preview_size_bytes": ver.get("preview_size_bytes"),
                "share_url": share_url,
            },
            ensure_ascii=False,
            indent=2,
        )
    )


def main() -> None:
    parser = argparse.ArgumentParser(description="Push video review items to social-media UAT.")
    parser.add_argument("--base-url", default="https://social-media.connexup-uat.net")
    parser.add_argument("--merchant-id", required=True)
    parser.add_argument("--batch-slug", required=True)
    parser.add_argument("--batch-title", default="")
    parser.add_argument("--batch-description", default="")
    parser.add_argument("--item-id", required=True)
    parser.add_argument("--item-title", default="")
    parser.add_argument("--subtitle", default="")
    parser.add_argument("--platform", default="")
    parser.add_argument("--template-tag", default="")
    parser.add_argument("--order", type=int, default=None)
    parser.add_argument("--video", required=True)
    parser.add_argument("--no-bgm-video", default="")
    parser.add_argument("--preview-video", default="")
    parser.add_argument("--label", default="")
    parser.add_argument("--change-note", default="")
    parser.add_argument("--script-file", default="")
    parser.add_argument("--script-text", default="")
    parser.add_argument("--storyboard-file", default="")
    parser.add_argument("--storyboard-text", default="")
    parser.add_argument("--qa-file", default="")
    parser.add_argument("--replace-version", type=int, default=None)
    args = parser.parse_args()
    push_single(args)


if __name__ == "__main__":
    main()
