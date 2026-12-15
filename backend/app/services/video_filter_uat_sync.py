"""Upload curated, picked, or passed video clips at original quality to AM Console Media Library.

Reads source videos strictly read-only (4MB sequential local temp staging when on SMB),
exports original-master MP4s, uploads them via the 3-step AM Console large-file pipeline
(init-upload -> Azure BlockBlob PUT without Cookie -> complete-upload), and cleans up
temporary files immediately after each clip.

The AMSessionId cookie is kept in memory only for the active job and is never logged or
persisted to MongoDB.
"""

from __future__ import annotations

import hashlib
import logging
import os
import re
import shutil
import tempfile
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator
from urllib.parse import urlsplit

import httpx

from app.config import Settings
from app.services import material_filter_files as files
from app.services import video_filters as store
from app.services import video_probe
from app.services.material_filter_uat_sync import (
    ACCESS_REJECTED_CODE,
    ACTIVE_STATUSES,
    COOKIE_INVALID_CODE,
    FATAL_CODES,
    SyncError,
    WRITE_REJECTED_CODE,
    session_cookie,
)
from app.time_utils import utc_iso

logger = logging.getLogger(__name__)

SYNC_COLLECTION = "video_filter_syncs"
DEFAULT_AM_BASE_URL = "https://am.connexup-uat.net"
VALID_SCOPES = frozenset({"picked", "curated", "all_passed"})

MAX_AM_TAGS = 5
MAX_AM_KEYWORDS = 40
MAX_AM_KEYWORD_LEN = 80
MAX_AM_FILENAME_LEN = 200
BLOB_UPLOAD_TIMEOUT_SECONDS = 1800.0
_BLOB_CHUNK_BYTES = 1024 * 1024
_AM_EXTRA_FORBIDDEN_CHARS = re.compile(r"[#/%?]")

CURATED_TARGETS: tuple[tuple[str, float], ...] = (
    ("菜品食物", 0.50),
    ("后厨烹饪", 0.24),
    ("餐厅环境", 0.16),
    ("门头街景", 0.10),
)

_ORIENTATION_ZH = {
    "portrait": "竖屏",
    "landscape": "横屏",
    "square": "方屏",
}

_CONNECTION_ERRORS = (
    httpx.ConnectError,
    httpx.ReadError,
    httpx.WriteError,
    httpx.ReadTimeout,
    httpx.WriteTimeout,
    httpx.RemoteProtocolError,
)


def now() -> datetime:
    return datetime.now(timezone.utc)


def am_base_url(settings: Settings, override: str = "") -> str:
    """Resolve target AM Console base URL with explicit override -> env/config -> default."""
    explicit = str(override or "").strip().rstrip("/")
    if explicit:
        value = explicit
    else:
        fields_set = getattr(settings, "model_fields_set", set())
        cfg_video_url = str(getattr(settings, "video_filter_uat_am_base_url", "") or "").strip().rstrip("/")
        cfg_console_url = (
            str(getattr(settings, "am_console_base_url", "") or "").strip()
            or os.environ.get("AM_CONSOLE_BASE_URL", "").strip()
        ).rstrip("/")
        env_video_url = os.environ.get("VIDEO_FILTER_UAT_AM_BASE_URL", "").strip().rstrip("/")
        if "video_filter_uat_am_base_url" in fields_set and cfg_video_url:
            value = cfg_video_url
        elif env_video_url:
            value = env_video_url
        elif cfg_console_url:
            value = cfg_console_url
        else:
            value = cfg_video_url or DEFAULT_AM_BASE_URL
    parsed = urlsplit(value)
    if parsed.scheme not in {"http", "https"} or not parsed.netloc:
        raise SyncError("uat_url_invalid", f"AM Console 地址无效：{value}", 422)
    return value


_ENV_SUBSCENE_GROUPS: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("honor_wall", ("米其林", "荣誉墙", "荣誉牌", "奖牌", "证书", "奖状", "michelin")),
    ("sunflower", ("向日葵",)),
    ("entrance", ("前台", "迎宾", "入口", "玄关", "门厅", "收银", "开业", "红绸")),
    ("hall_seating", ("大厅", "前厅", "内廊", "走廊", "卡座", "包间", "包厢", "餐桌", "座位", "散台", "用餐区")),
    ("lighting", ("壁灯", "吊灯", "灯带", "灯光", "台灯", "水晶灯", "灯饰")),
    ("niche_decor", ("壁龛", "置物", "层板", "瓷器", "青瓷", "隔断", "茶具", "花瓶", "摆件")),
    ("bar", ("吧台", "酒架", "酒柜", "茶台")),
    ("mural_art", ("壁画", "油画", "花卉画", "风景画", "镜面", "拱镜", "装饰画", "艺术墙", "字画")),
    ("greenery", ("绿植", "干花", "花艺", "花球", "盆栽", "造景")),
)

_ENV_TRAIL_NOISE_RE = re.compile(
    r"(特写|横摇|反向横摇|缓移|横移|仰拍|俯拍|走拍|扫拍|近景|远景|中近景|中景|短景|展示)$"
)


def _clip_id(clip: dict[str, Any]) -> str:
    return str(clip.get("_id") or clip.get("id") or "")


def _is_unconfirmed_name(clip: dict[str, Any]) -> bool:
    """Return True when the clip name is still unconfirmed/pending human review."""
    display_name = str(clip.get("display_name") or "").strip()
    name_zh = str(clip.get("name_zh") or "").strip()
    if "待确认" in display_name or "待确认" in name_zh:
        return True
    naming_status = str(clip.get("naming_status") or clip.get("name_status") or "").strip().lower()
    if naming_status == "ambiguous":
        if clip.get("human_renamed") is True:
            return False
        if clip.get("human_renamed") is False or not display_name:
            return True
    return False


def _clip_rank_key(clip: dict[str, Any]) -> tuple[Any, ...]:
    unconfirmed = 1 if _is_unconfirmed_name(clip) else 0
    quality = int(clip.get("quality_score") or 0)
    has_actions = 1 if any(str(a).strip() for a in (clip.get("actions") or [])) else 0
    dur = float(clip.get("duration_sec") or 0.0)
    punchy = 1 if 0.5 <= dur <= 10.0 else 0
    dur_penalty = round(dur, 3) if dur > 0 else 9999.0
    pixels = int(clip.get("width") or 0) * int(clip.get("height") or 0)
    return (unconfirmed, -quality, -has_actions, -punchy, dur_penalty, -pixels, _clip_id(clip))


def _environment_subscene_key(clip: dict[str, Any]) -> str:
    """Cluster restaurant environment clips into sub-scenes so one area doesn't dominate."""
    text = " ".join(
        str(clip.get(field) or "").strip()
        for field in ("display_name", "name_zh", "group_title")
    ).casefold()
    for subscene, keywords in _ENV_SUBSCENE_GROUPS:
        if any(kw in text for kw in keywords):
            return f"env:{subscene}"

    gid = str(clip.get("group_id") or "").strip()
    if gid:
        return f"grp:{gid}"

    raw_name = str(clip.get("display_name") or clip.get("name_zh") or "").strip().casefold()
    if raw_name:
        cleaned = _ENV_TRAIL_NOISE_RE.sub("", raw_name).strip() or raw_name
        return f"env_name:{cleaned}"
    return f"id:{_clip_id(clip)}"


def _bucket_key(clip: dict[str, Any], *, category: str) -> str:
    if category == "餐厅环境":
        return _environment_subscene_key(clip)
    gid = str(clip.get("group_id") or "").strip()
    if gid:
        return f"grp:{gid}"
    if category == "菜品食物":
        menu_id = str(clip.get("selected_menu_id") or "").strip()
        if menu_id:
            return f"menu:{menu_id}"
        name = str(clip.get("name_zh") or clip.get("display_name") or "").strip().casefold()
        if name and "待确认" not in name:
            return f"name:{name}"
    return f"id:{_clip_id(clip)}"


def _scaled_quotas(count: int) -> dict[str, int]:
    """Scale category percentages to integer quotas summing exactly to ``count``."""
    raw = [(cat, count * weight) for cat, weight in CURATED_TARGETS]
    quotas = {cat: int(val) for cat, val in raw}
    remainder = count - sum(quotas.values())
    if remainder > 0:
        order = sorted(
            range(len(raw)),
            key=lambda idx: (-(raw[idx][1] - int(raw[idx][1])), idx),
        )
        for idx in order[:remainder]:
            quotas[raw[idx][0]] += 1
    return quotas


def _select_balanced_buckets(
    clips: list[dict[str, Any]],
    quota: int,
    *,
    category: str,
    p_count: int = 0,
    l_count: int = 0,
) -> tuple[list[dict[str, Any]], int, int]:
    if quota <= 0 or not clips:
        return [], p_count, l_count
    buckets: dict[str, list[dict[str, Any]]] = {}
    for clip in sorted(clips, key=_clip_rank_key):
        buckets.setdefault(_bucket_key(clip, category=category), []).append(clip)

    # Order buckets by their best representative so round-robin stays deterministic.
    ordered_keys = sorted(buckets.keys(), key=lambda k: _clip_rank_key(buckets[k][0]))
    bucket_pos = {k: 0 for k in ordered_keys}

    selected: list[dict[str, Any]] = []

    while len(selected) < quota:
        min_pos = min((bucket_pos[k] for k in ordered_keys if bucket_pos[k] < len(buckets[k])), default=None)
        if min_pos is None:
            break
        tier_candidates = [
            (k, buckets[k][bucket_pos[k]])
            for k in ordered_keys
            if bucket_pos[k] == min_pos
        ]
        desired_orientation: str | None = None
        if p_count < l_count:
            desired_orientation = "portrait"
        elif l_count < p_count:
            desired_orientation = "landscape"

        chosen_pair: tuple[str, dict[str, Any]] | None = None
        if desired_orientation is not None:
            orient_matches = [
                pair for pair in tier_candidates
                if str(pair[1].get("orientation") or "").lower() == desired_orientation
            ]
            if orient_matches:
                chosen_pair = min(orient_matches, key=lambda pair: _clip_rank_key(pair[1]))
        if chosen_pair is None:
            chosen_pair = min(tier_candidates, key=lambda pair: _clip_rank_key(pair[1]))

        bkey, clip = chosen_pair
        bucket_pos[bkey] += 1
        selected.append(clip)
        orient = str(clip.get("orientation") or "").lower()
        if orient == "portrait":
            p_count += 1
        elif orient == "landscape":
            l_count += 1

    return selected, p_count, l_count


def _select_balanced_from_category(
    clips: list[dict[str, Any]],
    quota: int,
    *,
    category: str,
) -> list[dict[str, Any]]:
    if quota <= 0 or not clips:
        return []
    confirmed = [clip for clip in clips if not _is_unconfirmed_name(clip)]
    unconfirmed = [clip for clip in clips if _is_unconfirmed_name(clip)]
    selected, p_count, l_count = _select_balanced_buckets(
        confirmed, quota, category=category
    )
    if len(selected) < quota and unconfirmed:
        extra, _, _ = _select_balanced_buckets(
            unconfirmed,
            quota - len(selected),
            category=category,
            p_count=p_count,
            l_count=l_count,
        )
        selected.extend(extra)
    return selected


def select_curated_clips(clips: list[dict[str, Any]], count: int = 50) -> list[dict[str, Any]]:
    """Deterministically select a balanced ``count``-clip showcase across categories & orientations."""
    target = max(0, int(count))
    if target <= 0 or not clips:
        return []

    quotas = _scaled_quotas(target)
    by_category: dict[str, list[dict[str, Any]]] = {}
    for clip in clips:
        cat = str(clip.get("category") or "其他").strip() or "其他"
        by_category.setdefault(cat, []).append(clip)

    selected: list[dict[str, Any]] = []
    selected_ids: set[str] = set()

    for cat, _ in CURATED_TARGETS:
        cat_picks = _select_balanced_from_category(by_category.get(cat, []), quotas[cat], category=cat)
        for clip in cat_picks:
            cid = _clip_id(clip)
            if cid not in selected_ids:
                selected.append(clip)
                selected_ids.add(cid)

    if len(selected) < target:
        remaining = [clip for clip in clips if _clip_id(clip) not in selected_ids]
        remaining.sort(key=_clip_rank_key)
        p_count = sum(1 for c in selected if str(c.get("orientation") or "").lower() == "portrait")
        l_count = sum(1 for c in selected if str(c.get("orientation") or "").lower() == "landscape")
        while len(selected) < target and remaining:
            desired_orient: str | None = None
            if p_count < l_count:
                desired_orient = "portrait"
            elif l_count < p_count:
                desired_orient = "landscape"
            pick_idx = 0
            if desired_orient is not None:
                top_unconfirmed = _is_unconfirmed_name(remaining[0])
                top_q = int(remaining[0].get("quality_score") or 0)
                for idx, cand in enumerate(remaining):
                    if _is_unconfirmed_name(cand) and not top_unconfirmed:
                        break
                    if str(cand.get("orientation") or "").lower() == desired_orient:
                        # Prefer orientation balance unless quality drops sharply (>1 point below top).
                        cand_q = int(cand.get("quality_score") or 0)
                        if top_q - cand_q <= 1:
                            pick_idx = idx
                        break
            chosen = remaining.pop(pick_idx)
            cid = _clip_id(chosen)
            if cid not in selected_ids:
                selected.append(chosen)
                selected_ids.add(cid)
                orient = str(chosen.get("orientation") or "").lower()
                if orient == "portrait":
                    p_count += 1
                elif orient == "landscape":
                    l_count += 1

    return selected[:target]


def source_short_code(clip: dict[str, Any]) -> str:
    """Return a deterministic ``S<src6>`` code shared by all clips from the same source video."""
    raw_sha = str(clip.get("source_sha256") or "").strip().lower()
    if raw_sha.startswith("fast:"):
        raw_sha = raw_sha[5:].strip()
    if re.fullmatch(r"[0-9a-f]{6,}", raw_sha):
        return f"S{raw_sha[:6]}"

    file_id = re.sub(r"[^0-9a-z]", "", str(clip.get("file_id") or "").strip().lower())
    if len(file_id) >= 6:
        return f"S{file_id[-6:]}"

    rel_path = str(clip.get("source_rel_path") or clip.get("original_name") or "").strip()
    if rel_path:
        digest = hashlib.sha1(rel_path.encode("utf-8")).hexdigest()[:6]
        return f"S{digest}"

    cid = re.sub(r"[^0-9a-z]", "", _clip_id(clip).lower())
    src6 = cid[-6:] if len(cid) >= 6 else (cid or "000000")
    return f"S{src6}"


def build_am_filename(
    clip: dict[str, Any],
    *,
    part_index: int = 1,
    part_total: int = 1,
) -> str:
    """Build sanitized ``<display_name>_S<src6>[_(<idx>of<total>)].mp4`` within 200 characters."""
    src_code = source_short_code(clip)
    total = max(1, int(part_total or 1))
    idx = max(1, min(total, int(part_index or 1)))
    if total >= 2:
        width = len(str(total)) if total >= 10 else 1
        part_tag = f"_({idx:0{width}d}of{total})"
    else:
        part_tag = ""
    tail = f"_{src_code}{part_tag}.mp4"
    max_stem = max(1, MAX_AM_FILENAME_LEN - len(tail))
    raw_name = (
        clip.get("display_name")
        or clip.get("name_zh")
        or Path(str(clip.get("original_name") or "")).stem
        or "视频切片"
    )
    cleaned_raw = _AM_EXTRA_FORBIDDEN_CHARS.sub("", str(raw_name))
    stem = files.sanitize_output_stem(cleaned_raw, fallback="视频切片", max_length=max_stem)
    stem = _AM_EXTRA_FORBIDDEN_CHARS.sub("", stem).strip(" .") or "视频切片"
    return f"{stem}{tail}"


def build_am_tags(clip: dict[str, Any]) -> list[str]:
    """Extract at most 5 deduplicated, priority-ordered AM tags."""
    candidates: list[str] = []
    cat = str(clip.get("category") or "").strip()
    if cat:
        candidates.append(cat)

    orient_zh = _ORIENTATION_ZH.get(str(clip.get("orientation") or "").strip().lower(), "")
    if orient_zh:
        candidates.append(orient_zh)

    roles = [str(x).strip() for x in (clip.get("suggested_roles") or []) if str(x).strip()]
    if roles:
        candidates.append(roles[0])

    actions = [str(x).strip() for x in (clip.get("actions") or []) if str(x).strip()]
    moods = [str(x).strip() for x in (clip.get("mood_lighting") or []) if str(x).strip()]
    if actions:
        candidates.append(actions[0])
    elif moods:
        candidates.append(moods[0])

    tags_zh = [str(x).strip() for x in (clip.get("tags_zh") or []) if str(x).strip()]
    if tags_zh:
        candidates.append(tags_zh[0])

    # Backfill up to 5 from remaining descriptive fields when earlier slots were empty.
    for extra in (*tags_zh[1:], *actions[1:], *moods, *roles[1:]):
        if len(candidates) >= MAX_AM_TAGS * 2:
            break
        candidates.append(extra)

    deduped: list[str] = []
    seen: set[str] = set()
    for tag in candidates:
        cleaned = re.sub(r"\s+", " ", tag).strip()[:50]
        if not cleaned or cleaned == "素材筛选":
            continue
        key = cleaned.casefold()
        if key in seen:
            continue
        seen.add(key)
        deduped.append(cleaned)
        if len(deduped) >= MAX_AM_TAGS:
            break
    return deduped


def build_am_keywords(clip: dict[str, Any]) -> list[str]:
    """Aggregate 4D bilingual search keywords (max 40, <= 80 chars, lowercase, deduplicated)."""
    orient = str(clip.get("orientation") or "").strip().lower()
    orient_terms: list[str] = []
    if orient in _ORIENTATION_ZH:
        orient_terms.extend([_ORIENTATION_ZH[orient], orient])
    elif orient:
        orient_terms.append(orient)

    raw_terms: list[Any] = [
        source_short_code(clip),
        clip.get("name_zh"),
        clip.get("name_en"),
        clip.get("category"),
        *(clip.get("tags_zh") or []),
        *(clip.get("tags_en") or []),
        *(clip.get("actions") or []),
        clip.get("shot_size"),
        clip.get("camera_motion"),
        clip.get("camera_angle"),
        *(clip.get("mood_lighting") or []),
        *(clip.get("suggested_roles") or []),
        *orient_terms,
        clip.get("audio_type"),
    ]

    keywords: list[str] = []
    seen: set[str] = set()
    for term in raw_terms:
        text = re.sub(r"\s+", " ", str(term or "")).strip().lower()
        if not text:
            continue
        text = text[:MAX_AM_KEYWORD_LEN].strip()
        if not text or text in seen:
            continue
        seen.add(text)
        keywords.append(text)
        if len(keywords) >= MAX_AM_KEYWORDS:
            break
    return keywords


def _resolve_clip_tech_info(
    clip: dict[str, Any],
    file_doc: dict[str, Any] | None,
) -> video_probe.VideoTechnicalInfo | None:
    tech_raw = (file_doc or {}).get("tech_info")
    if isinstance(tech_raw, dict) and tech_raw.get("width") and tech_raw.get("height"):
        return video_probe.technical_info_from_dict(tech_raw)
    if clip.get("width") and clip.get("height"):
        return video_probe.technical_info_from_dict(
            {
                "duration_sec": clip.get("duration_sec") or 0.0,
                "codec_name": clip.get("codec_name") or "",
                "pix_fmt": clip.get("pix_fmt") or "",
                "color_transfer": clip.get("color_transfer") or "",
                "is_hdr": bool(clip.get("is_hdr")),
                "width": clip.get("width") or 0,
                "height": clip.get("height") or 0,
                "orientation": clip.get("orientation") or "landscape",
                "aspect_ratio": clip.get("aspect_ratio") or "16:9",
                "fps": clip.get("fps") or 0.0,
                "rotation": clip.get("rotation") or 0,
                "has_audio": str(clip.get("audio_type") or "") != "无声",
                "audio_codec": "aac",
            }
        )
    return None


def _estimate_clip_export(
    clip: dict[str, Any],
    file_doc: dict[str, Any] | None,
) -> tuple[str, int]:
    """Estimate original-quality export mode and byte size without reading SMB."""
    info = _resolve_clip_tech_info(clip, file_doc)
    start_sec = float(clip.get("start_sec") or 0.0)
    end_sec = float(clip.get("end_sec") or clip.get("duration_sec") or 0.0)
    clip_dur = max(0.2, float(clip.get("duration_sec") or max(0.0, end_sec - start_sec)))

    if info is not None:
        export_mode = video_probe.determine_export_mode(
            info, start_sec=start_sec, end_sec=end_sec, quality="original"
        )
        src_dur = float(info.duration_sec or 0.0)
    else:
        export_mode = "master_reencode"
        src_dur = 0.0

    source_size = int(clip.get("source_size") or (file_doc or {}).get("size") or 0)
    if export_mode in {"stream_copy", "video_copy_audio_aac"} and source_size > 0:
        return export_mode, source_size

    if source_size > 0 and src_dur > 0:
        ratio = min(1.0, max(0.05, clip_dur / src_dur))
        return export_mode, max(256_000, int(round(source_size * ratio)))

    # Bitrate fallback when source_size is unavailable in synthetic records.
    short_side = min(int(clip.get("width") or 0), int(clip.get("height") or 0))
    mbps = 35.0 if short_side >= 2160 else (12.0 if short_side >= 1080 else 6.0)
    return export_mode, int(round(clip_dur * mbps * 1024 * 1024 / 8.0))


def _resolution_tier(clip: dict[str, Any]) -> str:
    w = int(clip.get("width") or 0)
    h = int(clip.get("height") or 0)
    long_side = max(w, h)
    short_side = min(w, h)
    if long_side >= 3800 or short_side >= 2100:
        return "4K"
    if long_side >= 1900 or short_side >= 1000:
        return "1080p"
    if long_side > 0:
        return f"{short_side}p"
    return "unknown"


def _select_clips_for_scope(
    db,
    scheme_id: str,
    *,
    scope: str,
    limit: int,
    force: bool,
) -> list[dict[str, Any]]:
    if scope not in VALID_SCOPES:
        raise SyncError("invalid_scope", f"不支持的选片范围：{scope}", 422)

    if scope == "picked":
        query: dict[str, Any] = {"scheme_id": scheme_id, "manual_pick": True}
        if not force:
            query["uat_am_media_library_id"] = None
        rows = list(db[store.CLIP_COLLECTION].find(query).sort([("picked_at", 1), ("created_at", 1)]))
        return rows[:limit] if limit > 0 else rows

    if scope == "all_passed":
        query = {"scheme_id": scheme_id, "effective_decision": "pass"}
        if not force:
            query["uat_am_media_library_id"] = None
        rows = list(db[store.CLIP_COLLECTION].find(query).sort([("quality_score", -1), ("created_at", 1)]))
        return rows[:limit] if limit > 0 else rows

    # scope == "curated"
    target = limit if limit > 0 else 50
    all_passed = list(
        db[store.CLIP_COLLECTION].find({"scheme_id": scheme_id, "effective_decision": "pass"})
    )
    curated = select_curated_clips(all_passed, count=target)
    if not force:
        curated = [clip for clip in curated if not clip.get("uat_am_media_library_id")]
    return curated


def _resolve_source_part_map(
    db,
    scheme_id: str,
    selected_clips: list[dict[str, Any]],
) -> dict[str, tuple[int, int]]:
    """Map each clip_id to ``(part_index, part_total)`` among its source file's pass clips."""
    file_ids = list({str(c.get("file_id") or "") for c in selected_clips if c.get("file_id")})
    by_file: dict[str, dict[str, dict[str, Any]]] = {}

    if file_ids:
        siblings = db[store.CLIP_COLLECTION].find(
            {
                "scheme_id": scheme_id,
                "file_id": {"$in": file_ids},
                "effective_decision": "pass",
            }
        )
        for sib in siblings:
            fid = str(sib.get("file_id") or "")
            if fid:
                by_file.setdefault(fid, {})[_clip_id(sib)] = sib

    for clip in selected_clips:
        fid = str(clip.get("file_id") or "")
        if fid:
            by_file.setdefault(fid, {}).setdefault(_clip_id(clip), clip)

    part_map: dict[str, tuple[int, int]] = {}
    for clip_dict in by_file.values():
        ordered = sorted(
            clip_dict.values(),
            key=lambda c: (
                float(c.get("start_sec") or 0.0),
                float(c.get("end_sec") or 0.0),
                _clip_id(c),
            ),
        )
        total = len(ordered)
        for idx, c in enumerate(ordered, start=1):
            part_map[_clip_id(c)] = (idx, total)

    for clip in selected_clips:
        part_map.setdefault(_clip_id(clip), (1, 1))
    return part_map


def plan_sync(
    db,
    settings: Settings,
    scheme: dict[str, Any],
    *,
    scope: str = "curated",
    limit: int = 50,
    force: bool = False,
    send_keywords: bool = True,
) -> dict[str, Any]:
    """Compute a dry-run sync plan with zero SMB reads, zero HTTP calls, and zero DB writes."""
    selected = _select_clips_for_scope(
        db,
        str(scheme["_id"]),
        scope=scope,
        limit=limit,
        force=force,
    )
    part_map = _resolve_source_part_map(db, str(scheme["_id"]), selected)
    file_ids = list({str(c.get("file_id") or "") for c in selected if c.get("file_id")})
    files_by_id: dict[str, dict[str, Any]] = {}
    if file_ids:
        for fdoc in db[store.FILE_COLLECTION].find({"_id": {"$in": file_ids}}):
            files_by_id[str(fdoc["_id"])] = fdoc

    category_counts: dict[str, int] = {}
    orientation_counts: dict[str, int] = {}
    export_mode_counts: dict[str, int] = {}
    resolution_counts: dict[str, int] = {}
    total_bytes = 0
    items: list[dict[str, Any]] = []

    for clip in selected:
        fdoc = files_by_id.get(str(clip.get("file_id") or ""))
        export_mode, est_bytes = _estimate_clip_export(clip, fdoc)
        total_bytes += est_bytes
        cat = str(clip.get("category") or "其他")
        orient = str(clip.get("orientation") or "landscape")
        res_tier = _resolution_tier(clip)

        category_counts[cat] = category_counts.get(cat, 0) + 1
        orientation_counts[orient] = orientation_counts.get(orient, 0) + 1
        export_mode_counts[export_mode] = export_mode_counts.get(export_mode, 0) + 1
        resolution_counts[res_tier] = resolution_counts.get(res_tier, 0) + 1

        part_idx, part_total = part_map.get(_clip_id(clip), (1, 1))
        filename = build_am_filename(clip, part_index=part_idx, part_total=part_total)
        tags = build_am_tags(clip)
        keywords = build_am_keywords(clip) if send_keywords else []
        items.append(
            {
                "clip_id": _clip_id(clip),
                "name": str(clip.get("display_name") or clip.get("original_name") or ""),
                "filename": filename,
                "asset_name": filename,
                "status": "planned",
                "category": cat,
                "orientation": orient,
                "resolution": f"{int(clip.get('width') or 0)}x{int(clip.get('height') or 0)}",
                "resolution_tier": res_tier,
                "duration_sec": float(clip.get("duration_sec") or 0.0),
                "quality_score": int(clip.get("quality_score") or 0),
                "group_id": clip.get("group_id"),
                "source_rel_path": clip.get("source_rel_path") or "",
                "export_mode": export_mode,
                "estimated_bytes": est_bytes,
                "tags": tags,
                "keywords": keywords,
            }
        )

    return {
        "scheme_id": scheme["_id"],
        "scope": scope,
        "limit": int(limit),
        "total": len(items),
        "estimated_total_bytes": total_bytes,
        "estimated_total_gb": round(total_bytes / (1024 ** 3), 3),
        "category_counts": category_counts,
        "orientation_counts": orientation_counts,
        "export_mode_counts": export_mode_counts,
        "resolution_counts": resolution_counts,
        "items": items,
    }


def _reject_if_auth_error(response: httpx.Response, *, am_base: str) -> None:
    if response.status_code not in {401, 403}:
        return
    detail = ""
    try:
        payload = response.json()
        if isinstance(payload, dict):
            err = payload.get("error")
            if isinstance(err, dict):
                detail = str(err.get("message") or err.get("code") or "")[:120]
            elif payload.get("message"):
                detail = str(payload.get("message"))[:120]
    except (ValueError, AttributeError):
        detail = ""
    suffix = f"：{detail}" if detail else ""
    if response.status_code == 401:
        raise SyncError(
            COOKIE_INVALID_CODE,
            f"AM 会话 Cookie 无效或已过期（{am_base} 返回 HTTP 401{suffix}），"
            "请在 UAT AM Console 重新登录并复制 AMSessionId 后再同步",
            401,
        )
    raise SyncError(
        WRITE_REJECTED_CODE,
        f"AM Console 拒绝了本次上传（{am_base} 返回 HTTP 403{suffix}）："
        "请确认 Cookie 属于当前商户且账号具备媒体库写入权限",
        403,
    )


def _iter_file_chunks(path: Path, chunk_size: int = _BLOB_CHUNK_BYTES) -> Iterator[bytes]:
    with open(files.long_path(path), "rb") as handle:
        while True:
            chunk = handle.read(chunk_size)
            if not chunk:
                break
            yield chunk


def upload_clip_to_am(
    am_client: httpx.Client,
    blob_client: httpx.Client,
    merchant_id: str,
    *,
    am_base: str,
    mp4_path: Path,
    filename: str,
    tags: list[str],
    keywords: list[str],
    send_keywords: bool = True,
) -> dict[str, Any]:
    """Execute the 3-step AM Console large-file upload for one MP4."""
    try:
        init_res = am_client.post(
            "/ajax/media-library/large-file/init-upload",
            json={
                "category": "MEDIA_LIBRARY",
                "merchant_id": merchant_id,
                "filename": filename,
                "media_library_format": "MP4",
            },
        )
    except _CONNECTION_ERRORS as exc:
        raise SyncError("uat_unavailable", f"连接 AM Console init-upload 失败：{exc}", 502) from exc

    _reject_if_auth_error(init_res, am_base=am_base)
    if init_res.status_code >= 400:
        raise SyncError(
            "uat_init_upload_failed",
            f"AM init-upload 失败（HTTP {init_res.status_code}）：{init_res.text[:200]}",
            502,
        )
    try:
        init_payload = init_res.json()
    except ValueError as exc:
        raise SyncError("uat_invalid_response", "AM init-upload 返回非 JSON 响应", 502) from exc

    upload_reference = str((init_payload or {}).get("upload_reference") or "").strip()
    upload_url = str((init_payload or {}).get("upload_url") or "").strip()
    if not upload_reference or not upload_url:
        raise SyncError("uat_invalid_response", "AM init-upload 缺少 upload_reference 或 upload_url", 502)

    file_size = int(mp4_path.stat().st_size)
    blob_headers = {
        "x-ms-blob-type": "BlockBlob",
        "Content-Type": "video/mp4",
        "Content-Length": str(file_size),
    }
    try:
        blob_res = blob_client.put(
            upload_url,
            headers=blob_headers,
            content=_iter_file_chunks(mp4_path),
        )
    except _CONNECTION_ERRORS as exc:
        raise SyncError("uat_blob_upload_failed", f"直传 Azure Blob 失败（{exc.__class__.__name__}）：{exc}", 502) from exc

    if blob_res.status_code not in {200, 201}:
        raise SyncError(
            "uat_blob_upload_failed",
            f"直传 Azure Blob 失败（HTTP {blob_res.status_code}）：{blob_res.text[:200]}",
            502,
        )

    complete_body: dict[str, Any] = {
        "category": "MEDIA_LIBRARY",
        "merchant_id": merchant_id,
        "upload_reference": upload_reference,
        "filename": filename,
        "tags": list(tags)[:MAX_AM_TAGS],
    }
    if send_keywords:
        complete_body["keywords"] = list(keywords)[:MAX_AM_KEYWORDS]

    try:
        complete_res = am_client.put(
            "/ajax/media-library/large-file/complete-upload",
            json=complete_body,
        )
    except _CONNECTION_ERRORS as exc:
        raise SyncError("uat_unavailable", f"连接 AM Console complete-upload 失败：{exc}", 502) from exc

    _reject_if_auth_error(complete_res, am_base=am_base)
    if complete_res.status_code >= 400:
        raise SyncError(
            "uat_complete_upload_failed",
            f"AM complete-upload 失败（HTTP {complete_res.status_code}）：{complete_res.text[:200]}",
            502,
        )
    try:
        complete_payload = complete_res.json()
    except ValueError as exc:
        raise SyncError("uat_invalid_response", "AM complete-upload 返回非 JSON 响应", 502) from exc

    media = (
        complete_payload.get("media_library")
        if isinstance(complete_payload, dict) and isinstance(complete_payload.get("media_library"), dict)
        else complete_payload
    )
    if not isinstance(media, dict) or not str(media.get("id") or "").strip():
        raise SyncError("uat_invalid_response", "AM complete-upload 响应缺少 media_library.id", 502)
    return media


def start_sync(
    db,
    settings: Settings,
    scheme: dict[str, Any],
    *,
    cookie: str = "",
    scope: str = "curated",
    limit: int = 50,
    dry_run: bool = False,
    force: bool = False,
    am_base_url_override: str = "",
    send_keywords: bool = True,
    keep_exported_dir: str = "",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    if scope not in VALID_SCOPES:
        raise SyncError("invalid_scope", f"不支持的选片范围：{scope}", 422)
    resolved_limit = max(0, int(limit or 0))
    if scope == "curated" and resolved_limit == 0:
        resolved_limit = 50

    resolved_base = am_base_url(settings, am_base_url_override)
    session = session_cookie(cookie)
    if not dry_run and not session:
        raise SyncError("uat_cookie_required", "请先粘贴 AM Console 会话 Cookie（AMSessionId=…）", 422)

    active = db[SYNC_COLLECTION].find_one(
        {"scheme_id": scheme["_id"], "status": {"$in": list(ACTIVE_STATUSES)}}
    )
    if active:
        return active

    sync_id = store.new_id("vsync")
    document = {
        "_id": sync_id,
        "scheme_id": scheme["_id"],
        "folder_id": scheme.get("folder_id"),
        "status": "queued",
        "scope": scope,
        "limit": resolved_limit,
        "dry_run": bool(dry_run),
        "force": bool(force),
        "am_base_url": resolved_base,
        "send_keywords": bool(send_keywords),
        "counters": {"total": 0, "done": 0, "uploaded": 0, "failed": 0, "skipped": 0},
        "summary": {},
        "current": "",
        "error": None,
        "items": [],
        "created_at": now(),
        "started_at": None,
        "finished_at": None,
    }
    db[SYNC_COLLECTION].insert_one(document)

    if dry_run:
        try:
            plan = plan_sync(
                db,
                settings,
                scheme,
                scope=scope,
                limit=resolved_limit,
                force=force,
                send_keywords=send_keywords,
            )
            db[SYNC_COLLECTION].update_one(
                {"_id": sync_id},
                {
                    "$set": {
                        "status": "succeeded",
                        "started_at": now(),
                        "finished_at": now(),
                        "counters": {
                            "total": plan["total"],
                            "done": 0,
                            "uploaded": 0,
                            "failed": 0,
                            "skipped": 0,
                        },
                        "summary": {
                            "estimated_total_bytes": plan["estimated_total_bytes"],
                            "estimated_total_gb": plan["estimated_total_gb"],
                            "category_counts": plan["category_counts"],
                            "orientation_counts": plan["orientation_counts"],
                            "export_mode_counts": plan["export_mode_counts"],
                            "resolution_counts": plan["resolution_counts"],
                        },
                        "items": plan["items"],
                    }
                },
            )
        except Exception as exc:
            db[SYNC_COLLECTION].update_one(
                {"_id": sync_id},
                {"$set": {"status": "failed", "error": str(exc)[:500], "finished_at": now()}},
            )
            raise
        return get_sync(db, sync_id)

    thread = threading.Thread(
        target=_guarded_run,
        args=(
            db,
            settings,
            scheme,
            sync_id,
            session,
            scope,
            resolved_limit,
            force,
            resolved_base,
            send_keywords,
            keep_exported_dir,
            transport,
        ),
        name=f"video-filter-sync-{sync_id}",
        daemon=True,
    )
    thread.start()
    return get_sync(db, sync_id)


def _guarded_run(*args, **kwargs) -> None:
    sync_id = args[3]
    db = args[0]
    try:
        run_sync(*args, **kwargs)
    except Exception as exc:  # noqa: BLE001
        logger.exception("video UAT sync %s crashed", sync_id)
        db[SYNC_COLLECTION].update_one(
            {"_id": sync_id},
            {"$set": {"status": "failed", "error": str(exc)[:500], "finished_at": now()}},
        )


def run_sync(
    db,
    settings: Settings,
    scheme: dict[str, Any],
    sync_id: str,
    cookie: str,
    scope: str = "curated",
    limit: int = 50,
    force: bool = False,
    am_base: str = DEFAULT_AM_BASE_URL,
    send_keywords: bool = True,
    keep_exported_dir: str = "",
    transport: httpx.BaseTransport | None = None,
) -> dict[str, Any]:
    merchant_id = str(scheme.get("merchant_id") or getattr(db, "merchant_id", "") or "")
    folder = store.get_folder(db, scheme["folder_id"])
    source_root = Path(folder["source_root"])
    rows = _select_clips_for_scope(
        db,
        str(scheme["_id"]),
        scope=scope,
        limit=limit,
        force=force,
    )
    part_map = _resolve_source_part_map(db, str(scheme["_id"]), rows)

    db[SYNC_COLLECTION].update_one(
        {"_id": sync_id},
        {"$set": {"status": "running", "started_at": now(), "counters.total": len(rows)}},
    )
    if not rows:
        db[SYNC_COLLECTION].update_one(
            {"_id": sync_id},
            {"$set": {"status": "succeeded", "finished_at": now(), "current": ""}},
        )
        return get_sync(db, sync_id)

    keep_dir = files.ensure_local_directory(keep_exported_dir) if keep_exported_dir else None
    stage_root = Path(tempfile.mkdtemp(prefix="vmfu_"))
    export_quality = "original"

    counters = {"total": len(rows), "done": 0, "uploaded": 0, "failed": 0, "skipped": 0}
    items: list[dict[str, Any]] = []
    fatal: SyncError | None = None

    am_headers = {
        "Cookie": cookie,
        "Origin": am_base,
        "Accept": "application/json",
    }

    try:
        with (
            httpx.Client(
                base_url=am_base,
                headers=am_headers,
                timeout=120.0,
                follow_redirects=True,
                transport=transport,
            ) as am_client,
            httpx.Client(
                timeout=BLOB_UPLOAD_TIMEOUT_SECONDS,
                follow_redirects=True,
                transport=transport,
            ) as blob_client,
        ):
            for row in rows:
                clip_id = _clip_id(row)
                label = str(row.get("display_name") or row.get("original_name") or clip_id)
                db[SYNC_COLLECTION].update_one({"_id": sync_id}, {"$set": {"current": label}})
                exported_path: Path | None = None
                try:
                    source_path = source_root / str(row["source_rel_path"])
                    if not source_path.is_file():
                        raise SyncError("source_missing", f"来源原片不存在或不可读：{row['source_rel_path']}", 404)

                    file_doc = db[store.FILE_COLLECTION].find_one({"_id": row["file_id"]})
                    tech_info = _resolve_clip_tech_info(row, file_doc)
                    part_idx, part_total = part_map.get(clip_id, (1, 1))
                    filename = build_am_filename(row, part_index=part_idx, part_total=part_total)
                    tags = build_am_tags(row)
                    keywords = build_am_keywords(row)

                    short_stem = re.sub(r"[^A-Za-z0-9_-]", "", clip_id)[-8:] or "clip"
                    temp_filename = f"{short_stem}.mp4"

                    exported_path, export_mode, _ = video_probe.export_video_clip(
                        source_path,
                        stage_root,
                        temp_filename,
                        tech_info,
                        start_sec=float(row.get("start_sec") or 0.0),
                        end_sec=float(row.get("end_sec") or row.get("duration_sec") or 0.0),
                        quality=export_quality,
                        temp_dir=stage_root,
                        max_source_bytes=settings.video_filter_max_source_bytes,
                        timeout_seconds=settings.video_filter_ffmpeg_timeout_seconds,
                    )

                    if keep_dir is not None:
                        kept_path = keep_dir / filename
                        shutil.copyfile(files.long_path(exported_path), files.long_path(kept_path))

                    media = upload_clip_to_am(
                        am_client,
                        blob_client,
                        merchant_id,
                        am_base=am_base,
                        mp4_path=exported_path,
                        filename=filename,
                        tags=tags,
                        keywords=keywords,
                        send_keywords=send_keywords,
                    )

                    media_id = str(media.get("id") or "").strip()
                    media_url = media.get("url")
                    thumb_url = media.get("thumbnail_image_url") or media.get("thumbnail_url")
                    db[store.CLIP_COLLECTION].update_one(
                        {"_id": clip_id},
                        {
                            "$set": {
                                "uat_am_media_library_id": media_id,
                                "uat_am_media_url": media_url,
                                "uat_am_thumbnail_url": thumb_url,
                                "uat_synced_at": now(),
                                "uat_sync_error": None,
                                "uat_sync_tags": tags,
                                "uat_sync_keywords_count": len(keywords) if send_keywords else 0,
                                "uat_sync_filename": filename,
                                "uat_export_mode": export_mode,
                                "updated_at": now(),
                            }
                        },
                    )
                    counters["uploaded"] += 1
                    items.append(
                        {
                            "clip_id": clip_id,
                            "name": label,
                            "filename": filename,
                            "asset_name": filename,
                            "media_id": media_id,
                            "status": "uploaded",
                            "export_mode": export_mode,
                            "tags": tags,
                        }
                    )
                except Exception as exc:  # noqa: BLE001
                    counters["failed"] += 1
                    db[store.CLIP_COLLECTION].update_one(
                        {"_id": clip_id},
                        {"$set": {"uat_sync_error": str(exc)[:500], "updated_at": now()}},
                    )
                    items.append(
                        {
                            "clip_id": clip_id,
                            "name": label,
                            "status": "failed",
                            "message": str(exc)[:300],
                        }
                    )
                    if isinstance(exc, SyncError) and exc.code in FATAL_CODES:
                        fatal = exc
                finally:
                    if exported_path is not None and os.path.exists(files.long_path(exported_path)):
                        try:
                            os.unlink(files.long_path(exported_path))
                        except OSError:
                            pass
                    counters["done"] = counters["uploaded"] + counters["failed"] + counters["skipped"]
                    db[SYNC_COLLECTION].update_one(
                        {"_id": sync_id},
                        {"$set": {"counters": dict(counters), "items": items[-60:]}},
                    )
                if fatal is not None:
                    break
    finally:
        shutil.rmtree(files.long_path(stage_root), ignore_errors=True)

    status = (
        "succeeded"
        if counters["failed"] == 0
        else ("partial" if counters["uploaded"] > 0 else "failed")
    )
    db[SYNC_COLLECTION].update_one(
        {"_id": sync_id},
        {
            "$set": {
                "status": status,
                "current": "",
                "error": fatal.message if fatal is not None else None,
                "finished_at": now(),
                "counters": counters,
                "items": items[-60:],
            }
        },
    )
    return get_sync(db, sync_id)


def get_sync(db, sync_id: str) -> dict[str, Any]:
    document = db[SYNC_COLLECTION].find_one({"_id": sync_id})
    if not document:
        raise SyncError("sync_not_found", "视频 UAT 同步任务不存在", 404)
    return document


def mark_interrupted(db) -> int:
    """Release video UAT sync jobs whose worker thread stopped on backend restart."""
    syncs = list(db[SYNC_COLLECTION].find({"status": {"$in": list(ACTIVE_STATUSES)}}))
    for document in syncs:
        counters = document.get("counters") or {}
        completed = int(counters.get("uploaded") or 0)
        db[SYNC_COLLECTION].update_one(
            {"_id": document["_id"], "status": {"$in": list(ACTIVE_STATUSES)}},
            {
                "$set": {
                    "status": "partial" if completed else "failed",
                    "current": "",
                    "error": "后端服务重启，视频同步已中断；再次点击「开始原画质同步」将自动跳过已同步切片。",
                    "finished_at": now(),
                }
            },
        )
    return len(syncs)


def sync_out(document: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": document["_id"],
        "scheme_id": document.get("scheme_id"),
        "status": document.get("status"),
        "scope": document.get("scope") or "curated",
        "limit": int(document.get("limit") or 0),
        "dry_run": bool(document.get("dry_run")),
        "am_base_url": document.get("am_base_url") or DEFAULT_AM_BASE_URL,
        "counters": document.get("counters") or {},
        "summary": document.get("summary") or {},
        "current": document.get("current") or "",
        "error": document.get("error"),
        "items": document.get("items") or [],
        "created_at": utc_iso(document.get("created_at")),
        "started_at": utc_iso(document.get("started_at")),
        "finished_at": utc_iso(document.get("finished_at")),
    }
