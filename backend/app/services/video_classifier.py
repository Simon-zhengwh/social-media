"""AI semantic segmentation, dirty-range removal, rule judgement, and 4D video tagging."""

from __future__ import annotations

import json
import logging
import re
from dataclasses import dataclass, field, replace
from typing import Any

from app.services import material_filter_classifier as img_classifier
from app.services import material_menu_naming as menu_naming
from app.services import video_probe
from app.services.core_ai import CoreAIError

logger = logging.getLogger(__name__)

PROMPT_VERSION = "video-filter-v1"
DIRTY_BUFFER_SEC = 0.4
MIN_CLIP_DURATION_SEC = 1.5
# Legacy constant retained for compatibility; clean continuous shots are no longer hard-split at 15s.
MAX_CLIP_DURATION_SEC = 15.0
MERGE_MAX_GAP_SEC = 0.5
SCENE_CUT_TOLERANCE_SEC = 0.75
FULL_CLIP_BOUNDARY_SNAP_SEC = 0.15
MAX_WINDOW_FRAMES = 24
WINDOW_DURATION_SEC = 36.0
WINDOW_OVERLAP_SEC = 4.0

CATEGORIES = ("菜品食物", "后厨烹饪", "餐厅环境", "人物互动", "门头街景", "其他")
SHOT_SIZES = ("大特写", "特写", "中景", "全景")
CAMERA_MOTIONS = ("固定", "推近", "拉远", "横摇", "环绕", "跟拍", "手持移动")
CAMERA_ANGLES = ("俯拍", "高斜拍", "平拍", "仰拍")
SUGGESTED_ROLES = (
    "Hook 吸睛开头",
    "核心菜品展示",
    "后厨工艺背书",
    "环境氛围转场",
    "结尾收尾",
)
AUDIO_TYPES = ("烹饪现场声", "环境嘈杂建议静音", "含人声说话", "无声")
VERDICTS = frozenset({"pass", "fail", "uncertain"})

DEFAULT_PITFALLS: list[dict[str, Any]] = [
    {
        "id": "pitfall_equipment_clutter",
        "label": "明显穿帮器材/拍摄干扰",
        "text": "不能出现明显穿帮的拍摄器材、三脚架、补光灯或拍摄人员干扰画面",
        "interpretation": "仅当画面主体或显著区域出现穿帮摄影器材、支架或举机人员干扰观感时判违规；正常厨具餐具不违规。",
        "enabled": False,
    },
    {
        "id": "pitfall_messy_table",
        "label": "脏乱台面/残羹污渍",
        "text": "不能出现明显脏乱桌面、吃剩残羹、大片油渍或清洁抹布",
        "interpretation": "仅针对前厅客桌残羹污渍，中餐后厨正常灶台油渍与厨师擦手/垫锅白毛巾不判违规；正常备菜调料台和刚端出的完整菜品也不违规。",
        "enabled": False,
    },
    {
        "id": "pitfall_subtitles_watermark",
        "label": "自带字幕/平台水印",
        "text": "不能出现已烧录的字幕条、花字、平台水印、二维码或贴纸遮挡",
        "interpretation": "画面自带剪辑字幕、平台水印或遮挡贴纸判违规；餐厅实际门头招牌、菜单牌文字不算自带字幕。",
        "enabled": False,
    },
]

_FORBIDDEN_TAG_SUBSTRINGS = ("通过", "不通过", "合格", "不合格", "无空桌", "无蟹腿", "无穿帮", "无水印")


class VideoClassificationError(Exception):
    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


@dataclass(frozen=True)
class DirtyRange:
    start_sec: float
    end_sec: float
    rule_id: str
    verdict: str
    reason: str


@dataclass(frozen=True)
class VideoClipSegment:
    start_sec: float
    end_sec: float
    duration_sec: float
    category: str
    naming_status: str
    selected_menu_id: str | None
    candidate_menu_ids: list[str]
    name_zh: str
    name_en: str | None
    tags_zh: list[str]
    tags_en: list[str]
    summary: str
    actions: list[str]
    shot_size: str
    camera_motion: str
    camera_angle: str
    mood_lighting: list[str]
    suggested_roles: list[str]
    quality_score: int
    audio_type: str
    rules: list[dict[str, str]]
    decision: str
    removed_dirty_ranges: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class VideoWindowAnalysis:
    dirty_ranges: list[DirtyRange]
    segments: list[VideoClipSegment]
    token_usage: dict[str, Any]
    actual_model: str


def active_rules_for_scheme(scheme: dict[str, Any]) -> list[dict[str, str]]:
    """Combine merchant custom redlines and enabled general pitfall toggles."""
    combined: list[dict[str, str]] = []
    seen: set[str] = set()
    for rule in scheme.get("rules") or []:
        if not isinstance(rule, dict):
            continue
        rid = str(rule.get("id") or "").strip()
        text = str(rule.get("text") or "").strip()
        if not rid or not text or rid in seen:
            continue
        seen.add(rid)
        combined.append(
            {
                "id": rid,
                "text": text,
                "interpretation": str(rule.get("interpretation") or "").strip(),
            }
        )
    for pitfall in scheme.get("pitfalls") or []:
        if not isinstance(pitfall, dict) or not pitfall.get("enabled"):
            continue
        rid = str(pitfall.get("id") or "").strip()
        text = str(pitfall.get("text") or "").strip()
        if not rid or not text or rid in seen:
            continue
        seen.add(rid)
        combined.append(
            {
                "id": rid,
                "text": text,
                "interpretation": str(pitfall.get("interpretation") or "").strip(),
            }
        )
    return combined


def aggregate_verdicts(verdicts: list[str]) -> str:
    if not verdicts or any(v not in VERDICTS for v in verdicts):
        raise VideoClassificationError("invalid_rule_verdicts", "规则判断缺失或状态非法")
    if "fail" in verdicts:
        return "fail"
    if "uncertain" in verdicts:
        return "uncertain"
    return "pass"


def _clean_tags(values: Any, *, chinese_only: bool = False, limit: int = 8) -> list[str]:
    if not isinstance(values, list):
        return []
    result: list[str] = []
    for raw in values:
        if not isinstance(raw, str):
            continue
        tag = raw.strip()
        if not tag or len(tag) > 24:
            continue
        if any(bad in tag for bad in _FORBIDDEN_TAG_SUBSTRINGS):
            continue
        if chinese_only and not re.search(r"[\u3400-\u9fff]", tag):
            continue
        if tag not in result:
            result.append(tag)
        if len(result) >= limit:
            break
    return result


def _clean_str_list(values: Any, *, limit: int = 6) -> list[str]:
    if not isinstance(values, list):
        return []
    out: list[str] = []
    for item in values:
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text[:32])
        if len(out) >= limit:
            break
    return out


def _pick_enum(value: Any, allowed: tuple[str, ...], field_name: str, *, default: str | None = None) -> str:
    text = str(value or "").strip()
    if text in allowed:
        return text
    for option in allowed:
        if option in text or text in option:
            return option
    if default is not None:
        return default
    raise VideoClassificationError("invalid_enum", f"{field_name} 值非法：{text or '(空)'}")


def _validate_rules_list(raw_rules: Any, expected_rules: list[dict[str, str]]) -> list[dict[str, str]]:
    if not expected_rules:
        return []
    if not isinstance(raw_rules, list):
        raise VideoClassificationError("invalid_result", "切片缺少逐条规则判断")
    expected_ids = [r["id"] for r in expected_rules]
    by_id: dict[str, dict[str, str]] = {}
    for item in raw_rules:
        if not isinstance(item, dict):
            raise VideoClassificationError("invalid_result", "规则判断格式非法")
        rid = str(item.get("id") or "").strip()
        verdict = str(item.get("verdict") or "").strip()
        reason = str(item.get("reason") or "").strip()
        if rid not in expected_ids:
            raise VideoClassificationError("invalid_result", f"模型返回了未知规则：{rid or '(空)'}")
        if verdict not in VERDICTS:
            raise VideoClassificationError("invalid_result", f"规则 {rid} 判断状态非法：{verdict}")
        if not reason:
            raise VideoClassificationError("invalid_result", f"规则 {rid} 缺少可见证据")
        if rid in by_id:
            raise VideoClassificationError("invalid_result", f"规则 {rid} 重复返回")
        by_id[rid] = {"id": rid, "verdict": verdict, "reason": reason}
    if set(by_id.keys()) != set(expected_ids):
        missing = [rid for rid in expected_ids if rid not in by_id]
        raise VideoClassificationError("invalid_result", f"模型未覆盖全部规则：{','.join(missing)}")
    return [by_id[rid] for rid in expected_ids]


def _resolve_menu_naming(
    raw: dict[str, Any],
    *,
    category: str,
    menu: dict[str, Any] | None,
) -> tuple[str, str | None, list[str], str, str | None]:
    name_zh = str(raw.get("name_zh") or "").strip()
    name_en = str(raw.get("name_en") or "").strip() or None
    if not menu or category != "菜品食物":
        if not name_zh:
            raise VideoClassificationError("invalid_result", "切片缺少 name_zh")
        return "generated", None, [], name_zh[:60], name_en

    lookup = {item["id"]: item for item in menu.get("items") or [] if isinstance(item, dict)}
    status = str(raw.get("naming_status") or "generated").strip()
    if status not in {"matched", "ambiguous", "generated"}:
        status = "generated"
    selected = raw.get("selected_menu_id")
    selected = str(selected).strip() if isinstance(selected, str) and selected.strip() else None
    raw_cands = raw.get("candidate_menu_ids")
    candidates: list[str] = []
    if isinstance(raw_cands, list):
        for cid in raw_cands:
            s_cid = str(cid or "").strip()
            if s_cid in lookup and s_cid not in candidates:
                candidates.append(s_cid)
            if len(candidates) >= 3:
                break

    if status == "matched":
        if not selected or selected not in lookup:
            if candidates:
                status = "ambiguous"
                selected = None
            else:
                status = "generated"
                selected = None
        else:
            group = next(
                (g for g in (menu.get("ambiguity_groups") or []) if selected in (g.get("menu_ids") or [])),
                None,
            )
            if group:
                status = "ambiguous"
                candidates = [gid for gid in group["menu_ids"] if gid in lookup][:3]
                selected = None
            else:
                item = lookup[selected]
                return "matched", selected, [selected], str(item.get("zh") or name_zh)[:60], str(item.get("en") or "") or None

    if status == "ambiguous":
        if not candidates:
            status = "generated"
        else:
            if not name_zh:
                name_zh = str(lookup[candidates[0]].get("zh") or "菜品待确认")
            return "ambiguous", None, candidates, name_zh[:60], None

    if not name_zh:
        raise VideoClassificationError("invalid_result", "菜单外菜品缺少 name_zh")
    return "generated", None, [], name_zh[:60], name_en


def subtract_dirty_ranges(
    seg_start: float,
    seg_end: float,
    dirty_ranges: list[DirtyRange],
    *,
    buffer_sec: float = DIRTY_BUFFER_SEC,
    min_duration_sec: float = MIN_CLIP_DURATION_SEC,
) -> tuple[list[tuple[float, float]], list[DirtyRange]]:
    """Subtract buffered ``fail`` dirty intervals from ``[seg_start, seg_end]``."""
    seg_s = round(float(seg_start), 2)
    seg_e = round(float(seg_end), 2)
    if seg_e <= seg_s:
        return [], []

    overlapping = [
        d for d in dirty_ranges
        if d.end_sec > seg_s and d.start_sec < seg_e
    ]
    fail_intervals: list[tuple[float, float]] = []
    removed: list[DirtyRange] = []
    for d in overlapping:
        if d.verdict == "fail":
            b_start = max(seg_s, round(d.start_sec - buffer_sec, 2))
            b_end = min(seg_e, round(d.end_sec + buffer_sec, 2))
            if b_end > b_start:
                fail_intervals.append((b_start, b_end))
                removed.append(d)

    if not fail_intervals:
        return ([(seg_s, seg_e)] if (seg_e - seg_s) >= min_duration_sec else []), []

    fail_intervals.sort()
    merged: list[list[float]] = []
    for fs, fe in fail_intervals:
        if merged and fs <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], fe)
        else:
            merged.append([fs, fe])

    clean_parts: list[tuple[float, float]] = []
    cursor = seg_s
    for fs, fe in merged:
        if fs > cursor:
            part_s, part_e = round(cursor, 2), round(fs, 2)
            if (part_e - part_s) >= min_duration_sec:
                clean_parts.append((part_s, part_e))
        cursor = max(cursor, fe)
    if cursor < seg_e:
        part_s, part_e = round(cursor, 2), round(seg_e, 2)
        if (part_e - part_s) >= min_duration_sec:
            clean_parts.append((part_s, part_e))

    return clean_parts, removed


def split_long_interval(
    start_sec: float,
    end_sec: float,
    *,
    max_clip_sec: float = MAX_CLIP_DURATION_SEC,
    min_clip_sec: float = MIN_CLIP_DURATION_SEC,
) -> list[tuple[float, float]]:
    """Legacy helper to split an interval > ``max_clip_sec`` into balanced chunks.

    Note: The slicing pipeline no longer hard-splits continuous clean shots at 15s;
    this function is kept only for backwards compatibility with explicit callers.
    """
    dur = end_sec - start_sec
    if dur <= max_clip_sec:
        return [(round(start_sec, 2), round(end_sec, 2))] if dur >= min_clip_sec else []
    count = max(2, int(round(dur / 10.0)))
    if dur / count > max_clip_sec:
        count = int(-(-dur // max_clip_sec))
    step = dur / count
    chunks: list[tuple[float, float]] = []
    for idx in range(count):
        cs = round(start_sec + idx * step, 2)
        ce = round(end_sec if idx == count - 1 else start_sec + (idx + 1) * step, 2)
        if ce - cs >= min_clip_sec:
            chunks.append((cs, ce))
    return chunks


def build_video_prompt(
    rules: list[dict[str, str]],
    *,
    window_start: float,
    window_end: float,
    scene_cuts: list[float],
    prefilter_bad_ranges: list[dict[str, Any]],
    audio_stats: video_probe.AudioStats,
    menu: dict[str, Any] | None = None,
    original_name: str = "",
) -> str:
    rules_text = "\n".join(
        f"{idx}. id={r['id']} | {r['text']}" + (f"（边界：{r['interpretation']}）" if r.get("interpretation") else "")
        for idx, r in enumerate(rules, start=1)
    ) or "无额外红线规则（如无规则则全部判定为 pass）。"
    rule_shape = ",".join(
        f'{{"id":"{r["id"]}","verdict":"pass|fail|uncertain","reason":"可见证据"}}'
        for r in rules
    )

    audio_hint = (
        f"音频特征：{'有音轨' if audio_stats.has_audio else '无音轨'}"
        + (f"，平均音量 {audio_stats.mean_volume_db} dB，峰值 {audio_stats.max_volume_db} dB，静音占比 {audio_stats.silence_ratio}" if audio_stats.has_audio else "")
    )
    menu_section = ""
    if menu and menu.get("items"):
        compact_items = [{"id": it["id"], "zh": it.get("zh"), "en": it.get("en")} for it in menu["items"]]
        menu_section = (
            "\n商户菜单表（仅当 category 为「菜品食物」且确认为对应菜品时 matched；口味/部位不确定则 ambiguous 并填 candidate_menu_ids；菜单外/环境/人物用 generated 且 selected_menu_id=null）：\n"
            + json.dumps({"items": compact_items, "ambiguity_groups": menu.get("ambiguity_groups", [])}, ensure_ascii=False)
        )

    return f"""你是餐饮短视频素材库的内容审核与四维打标专家。请严格观察按时间顺序提供的视频关键帧（每帧左上角黑底黄字 MM:SS.s 为系统附加的帧时间戳标记，仅用于定位秒数，绝不能将其误判为视频自带字幕或水印），绝不臆测不可见内容。
当前分析窗口：{window_start:.2f}s ~ {window_end:.2f}s；原文件名提示：{original_name}
本地检测到的物理切镜参考时间点：{json.dumps(scene_cuts)}
本地算法已检出的坏帧参考区间：{json.dumps(prefilter_bad_ranges, ensure_ascii=False)}
{audio_hint}

本次审核规则（仅依据下方列出的规则逐条判定 pass/fail/uncertain 与简短可见证据；未在下方列出的画质波动、拍摄人员/器材、后厨白毛巾、灶台油渍、字幕水印等其他情况一律不判违规，不得据此给出 fail 或 uncertain，也不要写入 dirty_ranges）：
{rules_text}

任务要求：
1. **dirty_ranges**：仅列出窗口内违反或疑似违反「本次审核规则」的时间段（start_sec, end_sec, rule_id, verdict: "fail"|"uncertain", reason），rule_id 必须来自上方列出的规则；若无违规段则为空数组 []。
2. **segments**：按镜头与场景划分窗口内的切片区间。**不设 15 秒硬上限**：同一镜头/连续干净画面应整条保留为一个完整切片（覆盖整个窗口即可），**仅在物理切镜、明显主体/场景变化或扣除局部违规脏段时才拆分**，严禁把同一连续镜头人为拆成多段 10–15 秒碎片；如果画面全部违规，也要保留一个切片并把对应规则标为 fail/uncertain，供人工在「不通过/待复核」列表查看。
3. **四维结构化标签**（每个切片必填）：
   - 维度1（内容与菜名）：category 严格为 {json.dumps(list(CATEGORIES), ensure_ascii=False)} 之一；naming_status 为 matched|ambiguous|generated；name_zh（中文名/菜名，不含扩展名）；name_en（仅匹配菜单时填英文，否则 null）；tags_zh（2-6个简洁可见内容/食材中文标签，禁止把“通过/无空桌”等判定写入标签）；tags_en（2-6个对应英文检索标签）；summary（一句话动态画面描述）。
   - 维度2（动态食欲动作）：actions（如 ["冒热气","翻炒起火","泼油淋汁","夹起拉丝","倒茶碰杯","端菜上桌","切配刀工","镜头巡桌","食客品尝"]，静态展示可为 []）。
   - 维度3（镜头语言与氛围）：shot_size 严格为 {json.dumps(list(SHOT_SIZES), ensure_ascii=False)}；camera_motion 严格为 {json.dumps(list(CAMERA_MOTIONS), ensure_ascii=False)}；camera_angle 严格为 {json.dumps(list(CAMERA_ANGLES), ensure_ascii=False)}；mood_lighting（1-3个氛围光线词，如 ["暖光烟火气","明亮通透","热闹聚餐","高端雅致","夜景霓虹"]）。
   - 维度4（剪辑角色与音频）：suggested_roles（1-3个，严格从 {json.dumps(list(SUGGESTED_ROLES), ensure_ascii=False)} 选）；quality_score（1-5整数）；audio_type 严格为 {json.dumps(list(AUDIO_TYPES), ensure_ascii=False)}。
{menu_section}

严格只返回一个 JSON 对象，不要 markdown 代码块：
{{"dirty_ranges":[{{"start_sec":0.0,"end_sec":0.0,"rule_id":"...","verdict":"fail","reason":"..."}}],"segments":[{{"start_sec":0.0,"end_sec":5.0,"category":"菜品食物","naming_status":"generated","selected_menu_id":null,"candidate_menu_ids":[],"name_zh":"...","name_en":null,"tags_zh":["..."],"tags_en":["..."],"summary":"...","actions":["..."],"shot_size":"特写","camera_motion":"推近","camera_angle":"高斜拍","mood_lighting":["暖光烟火气"],"suggested_roles":["核心菜品展示"],"quality_score":4,"audio_type":"烹饪现场声","rules":[{rule_shape}]}}]}}"""


def build_window_messages(
    rules: list[dict[str, str]],
    frames: list[video_probe.SampledFrame],
    *,
    window_start: float,
    window_end: float,
    scene_cuts: list[float],
    prefilter_bad_ranges: list[dict[str, Any]],
    audio_stats: video_probe.AudioStats,
    menu: dict[str, Any] | None = None,
    original_name: str = "",
    max_side: int = 768,
) -> list[dict[str, Any]]:
    system_prompt = build_video_prompt(
        rules,
        window_start=window_start,
        window_end=window_end,
        scene_cuts=scene_cuts,
        prefilter_bad_ranges=prefilter_bad_ranges,
        audio_stats=audio_stats,
        menu=menu,
        original_name=original_name,
    )
    frame_list_text = ", ".join(f"#{i+1}@{f.timestamp_sec:.2f}s" for i, f in enumerate(frames))
    user_content: list[dict[str, Any]] = [
        {"type": "text", "text": f"共 {len(frames)} 帧按时间排列：{frame_list_text}。请输出严格 JSON。"}
    ]
    for frame in frames:
        data_url = video_probe.stamp_timestamp_jpeg(frame.jpeg_bytes, frame.timestamp_sec, max_side=max_side)
        user_content.append({"type": "image_url", "image_url": {"url": data_url}})
    return [
        {"role": "system", "content": system_prompt},
        {"role": "user", "content": user_content},
    ]


def validate_window_payload(
    payload: dict[str, Any],
    *,
    rules: list[dict[str, str]],
    window_start: float,
    window_end: float,
    prefilter_bad_ranges: list[dict[str, Any]],
    audio_stats: video_probe.AudioStats,
    menu: dict[str, Any] | None = None,
    actual_model: str = "",
) -> VideoWindowAnalysis:
    if not isinstance(payload, dict):
        raise VideoClassificationError("invalid_result", "模型返回内容不是 JSON 对象")

    expected_rule_ids = {r["id"] for r in rules}
    dirty_ranges: list[DirtyRange] = []
    for raw_bad in prefilter_bad_ranges:
        dirty_ranges.append(
            DirtyRange(
                start_sec=float(raw_bad["start_sec"]),
                end_sec=float(raw_bad["end_sec"]),
                rule_id=str(raw_bad["rule_id"]),
                verdict="fail",
                reason=str(raw_bad["reason"]),
            )
        )

    for raw_d in payload.get("dirty_ranges") or []:
        if not isinstance(raw_d, dict):
            continue
        try:
            ds = max(window_start, float(raw_d.get("start_sec", 0.0)))
            de = min(window_end, float(raw_d.get("end_sec", 0.0)))
        except (TypeError, ValueError):
            continue
        if de <= ds:
            continue
        rid = str(raw_d.get("rule_id") or "").strip()
        verdict = str(raw_d.get("verdict") or "fail").strip()
        if verdict not in {"fail", "uncertain"}:
            verdict = "fail"
        reason = str(raw_d.get("reason") or "").strip() or "模型检出违规片段"
        if rid and expected_rule_ids and rid not in expected_rule_ids:
            rid = next(iter(expected_rule_ids))
        dirty_ranges.append(DirtyRange(start_sec=round(ds, 2), end_sec=round(de, 2), rule_id=rid or "dirty", verdict=verdict, reason=reason))

    raw_segments = payload.get("segments")
    if not isinstance(raw_segments, list) or not raw_segments:
        raise VideoClassificationError("invalid_result", "模型没有返回任何视频切片 segments")

    out_segments: list[VideoClipSegment] = []
    for raw_seg in raw_segments:
        if not isinstance(raw_seg, dict):
            raise VideoClassificationError("invalid_result", "切片项不是对象")
        try:
            s_sec = max(window_start, float(raw_seg.get("start_sec", window_start)))
            e_sec = min(window_end, float(raw_seg.get("end_sec", window_end)))
        except (TypeError, ValueError) as exc:
            raise VideoClassificationError("invalid_result", "切片起止时间格式非法") from exc
        if e_sec <= s_sec:
            continue

        category = _pick_enum(raw_seg.get("category"), CATEGORIES, "category")
        naming_status, selected_menu_id, candidate_menu_ids, name_zh, name_en = _resolve_menu_naming(
            raw_seg, category=category, menu=menu
        )
        tags_zh = _clean_tags(raw_seg.get("tags_zh"), chinese_only=True, limit=8)
        if not tags_zh:
            tags_zh = [category]
        tags_en = _clean_tags(raw_seg.get("tags_en"), chinese_only=False, limit=8)
        summary = str(raw_seg.get("summary") or "").strip()
        if not summary:
            raise VideoClassificationError("invalid_result", "切片缺少一句话画面描述 summary")
        actions = _clean_str_list(raw_seg.get("actions"), limit=6)
        shot_size = _pick_enum(raw_seg.get("shot_size"), SHOT_SIZES, "shot_size", default="中景")
        camera_motion = _pick_enum(raw_seg.get("camera_motion"), CAMERA_MOTIONS, "camera_motion", default="固定")
        camera_angle = _pick_enum(raw_seg.get("camera_angle"), CAMERA_ANGLES, "camera_angle", default="平拍")
        mood_lighting = _clean_str_list(raw_seg.get("mood_lighting"), limit=4) or ["明亮通透"]
        raw_roles = raw_seg.get("suggested_roles") or []
        suggested_roles = [
            _pick_enum(r, SUGGESTED_ROLES, "suggested_roles", default="核心菜品展示")
            for r in (raw_roles if isinstance(raw_roles, list) else [])
        ]
        suggested_roles = list(dict.fromkeys(suggested_roles)) or ["核心菜品展示"]

        try:
            quality_score = max(1, min(5, int(round(float(raw_seg.get("quality_score", 3))))))
        except (TypeError, ValueError):
            quality_score = 3

        audio_type = _pick_enum(raw_seg.get("audio_type"), AUDIO_TYPES, "audio_type", default="环境嘈杂建议静音")
        if audio_stats.suggested_audio_type == "无声":
            audio_type = "无声"

        rule_verdicts = _validate_rules_list(raw_seg.get("rules"), rules)
        base_decision = aggregate_verdicts([r["verdict"] for r in rule_verdicts]) if rule_verdicts else "pass"

        clean_parts, removed = subtract_dirty_ranges(s_sec, e_sec, dirty_ranges)
        failing_rule_ids = {r["id"] for r in rule_verdicts if r["verdict"] == "fail"}
        removed_rule_ids = {d.rule_id for d in removed}
        can_rescue_clean = bool(clean_parts) and (
            base_decision != "fail"
            or (bool(removed) and failing_rule_ids.issubset(removed_rule_ids))
        )

        clipped_removed = [
            DirtyRange(
                start_sec=round(max(s_sec, d.start_sec), 2),
                end_sec=round(min(e_sec, d.end_sec), 2),
                rule_id=d.rule_id,
                verdict=d.verdict,
                reason=d.reason,
            )
            for d in removed
            if min(e_sec, d.end_sec) > max(s_sec, d.start_sec)
        ]
        removed_dicts = [
            {
                "start_sec": d.start_sec,
                "end_sec": d.end_sec,
                "rule_id": d.rule_id,
                "verdict": d.verdict,
                "reason": d.reason,
            }
            for d in clipped_removed
        ]

        if not can_rescue_clean:
            if base_decision == "pass" and not removed and (window_end - window_start) >= MIN_CLIP_DURATION_SEC:
                # Fragment shorter than MIN_CLIP_DURATION_SEC (e.g. < 1.5s): discard instead of keeping tiny pass clip.
                continue
            # Whole segment failed or dirty ranges wiped it out: keep one reviewable record.
            if base_decision == "pass" and removed:
                rule_verdicts = [
                    {
                        "id": r["id"],
                        "verdict": "fail" if any(d.rule_id == r["id"] for d in removed) else r["verdict"],
                        "reason": next((d.reason for d in removed if d.rule_id == r["id"]), r["reason"]),
                    }
                    for r in rule_verdicts
                ] or [
                    {"id": removed[0].rule_id, "verdict": "fail", "reason": removed[0].reason}
                ]
                base_decision = "fail"
            if (e_sec - s_sec) >= 0.4:
                final_decision = "uncertain" if (base_decision == "pass" and naming_status == "ambiguous") else base_decision
                out_segments.append(
                    VideoClipSegment(
                        start_sec=round(s_sec, 2),
                        end_sec=round(e_sec, 2),
                        duration_sec=round(e_sec - s_sec, 2),
                        category=category,
                        naming_status=naming_status,
                        selected_menu_id=selected_menu_id,
                        candidate_menu_ids=candidate_menu_ids,
                        name_zh=name_zh,
                        name_en=name_en,
                        tags_zh=tags_zh,
                        tags_en=tags_en,
                        summary=summary,
                        actions=actions,
                        shot_size=shot_size,
                        camera_motion=camera_motion,
                        camera_angle=camera_angle,
                        mood_lighting=mood_lighting,
                        suggested_roles=suggested_roles,
                        quality_score=quality_score,
                        audio_type=audio_type,
                        rules=rule_verdicts,
                        decision=final_decision,
                        removed_dirty_ranges=removed_dicts,
                    )
                )
            continue

        seg_outputs: list[VideoClipSegment] = []
        base_clean_rules: list[dict[str, str]] = []
        for r in rule_verdicts:
            if base_decision == "fail" and r["verdict"] == "fail" and r["id"] in removed_rule_ids:
                spans = "、".join(
                    f"{d.start_sec:.1f}–{d.end_sec:.1f}s"
                    for d in clipped_removed
                    if d.rule_id == r["id"]
                )
                base_clean_rules.append(
                    {
                        "id": r["id"],
                        "verdict": "pass",
                        "reason": (
                            f"已剔除违规区间（{spans}），当前切片片段未触发该规则"
                            if spans
                            else "已剔除违规区间，当前切片片段未触发该规则"
                        ),
                    }
                )
            else:
                base_clean_rules.append(dict(r))

        for chunk_s, chunk_e in clean_parts:
            if (chunk_e - chunk_s) < MIN_CLIP_DURATION_SEC:
                continue
            # Check if an uncertain dirty range overlaps this surviving clean interval.
            uncertain_hits = [
                d for d in dirty_ranges
                if d.verdict == "uncertain" and d.end_sec > chunk_s and d.start_sec < chunk_e
            ]
            chunk_rules = [dict(r) for r in base_clean_rules]
            if uncertain_hits and chunk_rules:
                chunk_rules = [
                    {
                        "id": r["id"],
                        "verdict": "uncertain" if (r["verdict"] == "pass" and any(d.rule_id == r["id"] for d in uncertain_hits)) else r["verdict"],
                        "reason": next((d.reason for d in uncertain_hits if d.rule_id == r["id"]), r["reason"]),
                    }
                    for r in chunk_rules
                ]
            chunk_decision = aggregate_verdicts([r["verdict"] for r in chunk_rules]) if chunk_rules else "pass"
            if chunk_decision == "pass" and naming_status == "ambiguous":
                chunk_decision = "uncertain"
            seg_outputs.append(
                VideoClipSegment(
                    start_sec=chunk_s,
                    end_sec=chunk_e,
                    duration_sec=round(chunk_e - chunk_s, 2),
                    category=category,
                    naming_status=naming_status,
                    selected_menu_id=selected_menu_id,
                    candidate_menu_ids=candidate_menu_ids,
                    name_zh=name_zh,
                    name_en=name_en,
                    tags_zh=tags_zh,
                    tags_en=tags_en,
                    summary=summary,
                    actions=actions,
                    shot_size=shot_size,
                    camera_motion=camera_motion,
                    camera_angle=camera_angle,
                    mood_lighting=mood_lighting,
                    suggested_roles=suggested_roles,
                    quality_score=quality_score,
                    audio_type=audio_type,
                    rules=chunk_rules,
                    decision=chunk_decision,
                    removed_dirty_ranges=removed_dicts,
                )
            )

        # When rescuing clean sub-clips from a segment the model marked fail, emit reviewable fail record(s) for the dirty spans.
        if base_decision == "fail" and clipped_removed:
            sorted_dirties = sorted(clipped_removed, key=lambda d: (d.start_sec, d.end_sec))
            merged_dirty_groups: list[tuple[float, float, list[DirtyRange]]] = []
            for d in sorted_dirties:
                if merged_dirty_groups and d.start_sec <= merged_dirty_groups[-1][1] + 0.5:
                    prev_s, prev_e, prev_list = merged_dirty_groups[-1]
                    prev_list.append(d)
                    merged_dirty_groups[-1] = (prev_s, max(prev_e, d.end_sec), prev_list)
                else:
                    merged_dirty_groups.append((d.start_sec, d.end_sec, [d]))

            for ms, me, group_dirties in merged_dirty_groups:
                if (me - ms) < 0.4:
                    continue
                group_rule_ids = {d.rule_id for d in group_dirties}
                dirty_rules: list[dict[str, str]] = []
                for r in rule_verdicts:
                    if r["id"] in group_rule_ids:
                        matching_d = next(d for d in group_dirties if d.rule_id == r["id"])
                        dirty_rules.append(
                            {
                                "id": r["id"],
                                "verdict": "fail",
                                "reason": matching_d.reason or r["reason"],
                            }
                        )
                    elif r["verdict"] == "fail":
                        dirty_rules.append(
                            {
                                "id": r["id"],
                                "verdict": "pass",
                                "reason": "该违规区间未触发此规则",
                            }
                        )
                    else:
                        dirty_rules.append(dict(r))
                seg_outputs.append(
                    VideoClipSegment(
                        start_sec=round(ms, 2),
                        end_sec=round(me, 2),
                        duration_sec=round(me - ms, 2),
                        category=category,
                        naming_status=naming_status,
                        selected_menu_id=selected_menu_id,
                        candidate_menu_ids=candidate_menu_ids,
                        name_zh=name_zh,
                        name_en=name_en,
                        tags_zh=tags_zh,
                        tags_en=tags_en,
                        summary=summary,
                        actions=actions,
                        shot_size=shot_size,
                        camera_motion=camera_motion,
                        camera_angle=camera_angle,
                        mood_lighting=mood_lighting,
                        suggested_roles=suggested_roles,
                        quality_score=quality_score,
                        audio_type=audio_type,
                        rules=dirty_rules,
                        decision="fail",
                        removed_dirty_ranges=[
                            {
                                "start_sec": d.start_sec,
                                "end_sec": d.end_sec,
                                "rule_id": d.rule_id,
                                "verdict": d.verdict,
                                "reason": d.reason,
                            }
                            for d in group_dirties
                        ],
                    )
                )

        seg_outputs.sort(key=lambda seg: (seg.start_sec, seg.end_sec))
        out_segments.extend(seg_outputs)

    if not out_segments:
        raise VideoClassificationError("invalid_result", "切片起止时间均无效，未能生成切片")

    usage = payload.get("_token_usage")
    return VideoWindowAnalysis(
        dirty_ranges=dirty_ranges,
        segments=out_segments,
        token_usage=usage if isinstance(usage, dict) else {},
        actual_model=actual_model,
    )


def _invoke_chat_json(client, messages: list[dict[str, Any]], *, model: str, timeout_seconds: int) -> tuple[dict[str, Any], dict[str, Any]]:
    detail_fn = getattr(client, "chat_json_detail", None)
    if callable(detail_fn):
        return detail_fn(messages, model=model, timeout_seconds=timeout_seconds)
    payload = client.chat_json(messages, model=model, timeout_seconds=timeout_seconds)
    usage = payload.get("_token_usage") if isinstance(payload, dict) else {}
    return payload, usage if isinstance(usage, dict) else {}


def _call_with_fallback(
    client,
    messages: list[dict[str, Any]],
    *,
    model: str,
    fallback_model: str,
    timeout_seconds: int,
) -> tuple[dict[str, Any], str]:
    try:
        payload, usage = _invoke_chat_json(client, messages, model=model, timeout_seconds=timeout_seconds)
        if isinstance(payload, dict) and usage and "_token_usage" not in payload:
            payload = {**payload, "_token_usage": usage}
        return payload, model
    except CoreAIError as exc:
        if (
            fallback_model
            and fallback_model != model
            and exc.status_code in {400, 404}
        ):
            logger.warning(
                "video filter model %s unavailable on gateway (%s), falling back to %s",
                model,
                exc.message,
                fallback_model,
            )
            try:
                payload, usage = _invoke_chat_json(client, messages, model=fallback_model, timeout_seconds=timeout_seconds)
                if isinstance(payload, dict) and usage and "_token_usage" not in payload:
                    payload = {**payload, "_token_usage": usage}
                return payload, fallback_model
            except CoreAIError as exc2:
                raise VideoClassificationError(exc2.code, exc2.message) from exc2
            except Exception as exc2:  # noqa: BLE001
                raise VideoClassificationError("model_request_failed", f"模型请求失败：{exc2}") from exc2
        raise VideoClassificationError(exc.code, exc.message) from exc
    except Exception as exc:  # noqa: BLE001
        raise VideoClassificationError("model_request_failed", f"模型请求失败：{exc}") from exc


def plan_frame_windows(
    frames: list[video_probe.SampledFrame],
    *,
    duration_sec: float,
    scene_cuts: list[float],
) -> list[tuple[float, float, list[video_probe.SampledFrame]]]:
    """Partition sampled frames into bounded windows (<= MAX_WINDOW_FRAMES each)."""
    if not frames:
        return []
    if duration_sec <= WINDOW_DURATION_SEC + 6.0 and len(frames) <= MAX_WINDOW_FRAMES:
        return [(0.0, round(duration_sec, 2), frames)]

    windows: list[tuple[float, float, list[video_probe.SampledFrame]]] = []
    start = 0.0
    while start < duration_sec - 0.5:
        end = min(duration_sec, start + WINDOW_DURATION_SEC)
        if duration_sec - end < 6.0:
            end = duration_sec
        win_frames = [f for f in frames if start - 0.01 <= f.timestamp_sec <= end + 0.01]
        if len(win_frames) > MAX_WINDOW_FRAMES:
            step = len(win_frames) / float(MAX_WINDOW_FRAMES)
            win_frames = [win_frames[int(i * step)] for i in range(MAX_WINDOW_FRAMES)]
        if win_frames:
            windows.append((round(start, 2), round(end, 2), win_frames))
        if end >= duration_sec:
            break
        start = max(start + 1.0, end - WINDOW_OVERLAP_SEC)
    return windows


def _refine_dirty_ranges_dense(
    client,
    *,
    source_path: str,
    info: video_probe.VideoTechnicalInfo,
    dirty_ranges: list[DirtyRange],
    rules: list[dict[str, str]],
    model: str,
    fallback_model: str,
    timeout_seconds: int,
    max_side: int,
) -> list[DirtyRange]:
    """Refine partial dirty boundaries using 2fps dense frames when needed."""
    refined: list[DirtyRange] = []
    refinement_calls = 0
    for d in dirty_ranges:
        is_partial = (d.end_sec - d.start_sec) < (info.duration_sec * 0.75) and info.duration_sec > 12.0
        if not is_partial or refinement_calls >= 2 or d.rule_id.startswith("prefilter_"):
            refined.append(d)
            continue
        w_start = max(0.0, round(d.start_sec - 2.0, 2))
        w_end = min(info.duration_sec, round(d.end_sec + 2.0, 2))
        dense_frames = video_probe.extract_dense_window_frames(
            source_path, info, start_sec=w_start, end_sec=w_end, fps=2.0, max_side=max_side
        )
        if len(dense_frames) < 3:
            refined.append(d)
            continue
        refinement_calls += 1
        rule_obj = next((r for r in rules if r["id"] == d.rule_id), None)
        rule_desc = rule_obj["text"] if rule_obj else d.rule_id
        frame_text = ", ".join(f"#{i+1}@{f.timestamp_sec:.2f}s" for i, f in enumerate(dense_frames))
        content: list[dict[str, Any]] = [
            {
                "type": "text",
                "text": (
                    f"以下为 {w_start:.2f}s~{w_end:.2f}s 的 2fps 加密帧（{frame_text}），请精准锁定违反规则「{rule_desc}」的起止秒数。\n"
                    '只返回 JSON：{"still_dirty":true,"start_sec":0.0,"end_sec":0.0,"verdict":"fail|uncertain","reason":"..."}'
                ),
            }
        ]
        for frame in dense_frames:
            content.append({"type": "image_url", "image_url": {"url": video_probe.stamp_timestamp_jpeg(frame.jpeg_bytes, frame.timestamp_sec, max_side=max_side)}})
        try:
            payload, _ = _call_with_fallback(
                client,
                [{"role": "user", "content": content}],
                model=model,
                fallback_model=fallback_model,
                timeout_seconds=timeout_seconds,
            )
            if payload.get("still_dirty") is False:
                continue
            ns = max(w_start, float(payload.get("start_sec", d.start_sec)))
            ne = min(w_end, float(payload.get("end_sec", d.end_sec)))
            if ne > ns:
                verdict = str(payload.get("verdict") or d.verdict).strip()
                if verdict not in {"fail", "uncertain"}:
                    verdict = d.verdict
                refined.append(
                    DirtyRange(
                        start_sec=round(ns, 2),
                        end_sec=round(ne, 2),
                        rule_id=d.rule_id,
                        verdict=verdict,
                        reason=str(payload.get("reason") or d.reason).strip() or d.reason,
                    )
                )
                continue
        except VideoClassificationError:
            pass
        refined.append(d)
    return refined


def _merge_str_lists(primary: list[str], secondary: list[str], *, limit: int) -> list[str]:
    out: list[str] = []
    for item in (*primary, *secondary):
        text = str(item or "").strip()
        if text and text not in out:
            out.append(text)
        if len(out) >= limit:
            break
    return out


def _merge_rule_verdicts(
    primary_rules: list[dict[str, str]],
    secondary_rules: list[dict[str, str]],
) -> list[dict[str, str]]:
    if not primary_rules:
        return [dict(r) for r in secondary_rules]
    if not secondary_rules:
        return [dict(r) for r in primary_rules]
    sec_by_id = {r["id"]: r for r in secondary_rules}
    rank = {"pass": 0, "uncertain": 1, "fail": 2}
    merged: list[dict[str, str]] = []
    seen: set[str] = set()
    for r in primary_rules:
        rid = r["id"]
        seen.add(rid)
        other = sec_by_id.get(rid)
        if other and rank.get(other.get("verdict", "pass"), 0) > rank.get(r.get("verdict", "pass"), 0):
            merged.append(dict(other))
        else:
            merged.append(dict(r))
    for r in secondary_rules:
        if r["id"] not in seen:
            merged.append(dict(r))
    return merged


def _merge_removed_dirty_ranges(
    a: list[dict[str, Any]],
    b: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    seen: set[tuple[float, float, str, str]] = set()
    out: list[dict[str, Any]] = []
    for item in (*a, *b):
        key = (
            round(float(item.get("start_sec", 0.0)), 2),
            round(float(item.get("end_sec", 0.0)), 2),
            str(item.get("rule_id") or ""),
            str(item.get("verdict") or ""),
        )
        if key not in seen:
            seen.add(key)
            out.append(dict(item))
    out.sort(key=lambda d: (float(d.get("start_sec", 0.0)), float(d.get("end_sec", 0.0))))
    return out


def _has_scene_cut_at_boundary(
    prev: VideoClipSegment,
    seg: VideoClipSegment,
    scene_cuts: list[float],
    *,
    tolerance_sec: float = SCENE_CUT_TOLERANCE_SEC,
) -> bool:
    if not scene_cuts:
        return False
    if seg.start_sec >= prev.end_sec:
        lo = prev.end_sec - tolerance_sec
        hi = seg.start_sec + tolerance_sec
        return any(lo <= cut <= hi for cut in scene_cuts)
    lo = seg.start_sec + 0.05
    hi = prev.end_sec + tolerance_sec
    return any(lo <= cut <= hi for cut in scene_cuts)


def _has_dirty_range_at_boundary(
    prev: VideoClipSegment,
    seg: VideoClipSegment,
    dirty_ranges: list[DirtyRange],
) -> bool:
    if not dirty_ranges or prev.decision == "fail":
        return False
    join_lo = min(prev.end_sec, seg.start_sec) - (DIRTY_BUFFER_SEC + 0.1)
    join_hi = max(prev.end_sec, seg.start_sec) + (DIRTY_BUFFER_SEC + 0.1)
    for d in dirty_ranges:
        if d.verdict == "fail" or (prev.decision == "pass" and d.verdict == "uncertain"):
            if d.end_sec > join_lo and d.start_sec < join_hi:
                return True
    return False


def _can_merge_segments(
    prev: VideoClipSegment,
    seg: VideoClipSegment,
    *,
    scene_cuts: list[float],
    dirty_ranges: list[DirtyRange],
    max_gap_sec: float = MERGE_MAX_GAP_SEC,
) -> bool:
    if prev.decision != seg.decision:
        return False
    if (seg.start_sec - prev.end_sec) > max_gap_sec:
        return False
    if prev.category != seg.category:
        return False
    if prev.selected_menu_id != seg.selected_menu_id:
        return False
    if prev.naming_status == "ambiguous" or seg.naming_status == "ambiguous":
        if prev.naming_status != seg.naming_status or set(prev.candidate_menu_ids) != set(seg.candidate_menu_ids):
            return False
    if prev.decision == "fail":
        prev_fail_ids = {r["id"] for r in prev.rules if r.get("verdict") == "fail"}
        seg_fail_ids = {r["id"] for r in seg.rules if r.get("verdict") == "fail"}
        if prev_fail_ids != seg_fail_ids:
            return False
    elif prev.decision == "uncertain":
        prev_unc_ids = {r["id"] for r in prev.rules if r.get("verdict") == "uncertain"}
        seg_unc_ids = {r["id"] for r in seg.rules if r.get("verdict") == "uncertain"}
        if prev_unc_ids != seg_unc_ids:
            return False
    if _has_dirty_range_at_boundary(prev, seg, dirty_ranges):
        return False
    if _has_scene_cut_at_boundary(prev, seg, scene_cuts):
        return False
    return True


def _merge_two_segments(prev: VideoClipSegment, seg: VideoClipSegment) -> VideoClipSegment:
    primary, secondary = (
        (prev, seg)
        if (prev.quality_score, prev.duration_sec) >= (seg.quality_score, seg.duration_sec)
        else (seg, prev)
    )
    start_sec = round(min(prev.start_sec, seg.start_sec), 2)
    end_sec = round(max(prev.end_sec, seg.end_sec), 2)
    return VideoClipSegment(
        start_sec=start_sec,
        end_sec=end_sec,
        duration_sec=round(end_sec - start_sec, 2),
        category=primary.category,
        naming_status=primary.naming_status,
        selected_menu_id=primary.selected_menu_id,
        candidate_menu_ids=_merge_str_lists(primary.candidate_menu_ids, secondary.candidate_menu_ids, limit=3),
        name_zh=primary.name_zh,
        name_en=primary.name_en,
        tags_zh=_merge_str_lists(primary.tags_zh, secondary.tags_zh, limit=8),
        tags_en=_merge_str_lists(primary.tags_en, secondary.tags_en, limit=8),
        summary=primary.summary,
        actions=_merge_str_lists(primary.actions, secondary.actions, limit=6),
        shot_size=primary.shot_size,
        camera_motion=primary.camera_motion,
        camera_angle=primary.camera_angle,
        mood_lighting=_merge_str_lists(primary.mood_lighting, secondary.mood_lighting, limit=4) or primary.mood_lighting,
        suggested_roles=_merge_str_lists(primary.suggested_roles, secondary.suggested_roles, limit=3) or primary.suggested_roles,
        quality_score=max(prev.quality_score, seg.quality_score),
        audio_type=primary.audio_type,
        rules=_merge_rule_verdicts(primary.rules, secondary.rules),
        decision=prev.decision,
        removed_dirty_ranges=_merge_removed_dirty_ranges(prev.removed_dirty_ranges, seg.removed_dirty_ranges),
    )


def _snap_full_clip_boundaries(
    segments: list[VideoClipSegment],
    *,
    duration_sec: float | None,
    dirty_ranges: list[DirtyRange] | None = None,
) -> list[VideoClipSegment]:
    """Snap near-edge boundaries to [0.0, round(duration_sec, 2)] when untrimmed."""
    if not segments or not duration_sec or duration_sec <= 0:
        return segments
    dur_val = float(duration_sec)
    dur_rounded = round(dur_val, 2)
    fail_dirties = [d for d in (dirty_ranges or []) if d.verdict == "fail"]
    has_head_dirty = any(d.start_sec <= 0.5 for d in fail_dirties)
    has_tail_dirty = any(d.end_sec >= dur_val - 0.5 for d in fail_dirties)

    result = list(segments)
    first = result[0]
    if not has_head_dirty and 0.0 < first.start_sec <= 0.1:
        new_dur = round(first.end_sec, 2)
        if new_dur > 0:
            result[0] = replace(first, start_sec=0.0, duration_sec=new_dur)

    last = result[-1]
    if (
        not has_tail_dirty
        and (dur_val - FULL_CLIP_BOUNDARY_SNAP_SEC) <= last.end_sec <= (dur_val + FULL_CLIP_BOUNDARY_SNAP_SEC)
        and last.end_sec != dur_rounded
        and dur_rounded > last.start_sec
    ):
        result[-1] = replace(
            last,
            end_sec=dur_rounded,
            duration_sec=round(dur_rounded - last.start_sec, 2),
        )
    return result


def append_non_overlapping_segments(
    existing: list[VideoClipSegment],
    incoming: list[VideoClipSegment],
    *,
    scene_cuts: list[float] | None = None,
    dirty_ranges: list[DirtyRange] | None = None,
    duration_sec: float | None = None,
) -> list[VideoClipSegment]:
    """Combine segments across windows with overlap trimming and continuous single-shot merging.

    Guarantees strictly non-overlapping output sorted by ``(start_sec, end_sec)``:
    - Adjacent/overlapping segments of the same continuous shot (same decision, category,
      and menu_id; no intervening dirty range; no nearby physical scene cut) are merged
      into one continuous clip regardless of per-window ``name_zh``/tag variations.
    - Non-mergeable overlapping segments have their leading overlap trimmed so no footage
      is ever duplicated across sliding-window boundaries.
    """
    cuts = sorted(float(c) for c in (scene_cuts or []))
    dirties = list(dirty_ranges or [])
    combined = sorted([*existing, *incoming], key=lambda s: (s.start_sec, s.end_sec))

    merged: list[VideoClipSegment] = []
    for seg in combined:
        if not merged:
            merged.append(seg)
            continue

        prev = merged[-1]
        # Fully covered by previous segment (typical sliding-window overlap duplicate).
        if seg.end_sec <= prev.end_sec + 0.05:
            if (
                prev.decision == seg.decision
                and prev.category == seg.category
                and prev.selected_menu_id == seg.selected_menu_id
                and (
                    prev.naming_status != "ambiguous"
                    or (
                        seg.naming_status == "ambiguous"
                        and set(prev.candidate_menu_ids) == set(seg.candidate_menu_ids)
                    )
                )
            ):
                merged[-1] = _merge_two_segments(prev, seg)
            continue

        if _can_merge_segments(prev, seg, scene_cuts=cuts, dirty_ranges=dirties):
            merged[-1] = _merge_two_segments(prev, seg)
            continue

        # Not mergeable: trim any overlapping lead from incoming segment so outputs never overlap.
        if seg.start_sec < prev.end_sec:
            trimmed_start = round(prev.end_sec, 2)
            trimmed_end = round(seg.end_sec, 2)
            trimmed_dur = round(trimmed_end - trimmed_start, 2)
            min_dur = MIN_CLIP_DURATION_SEC if seg.decision == "pass" else 0.4
            if trimmed_dur >= min_dur:
                merged.append(
                    replace(
                        seg,
                        start_sec=trimmed_start,
                        end_sec=trimmed_end,
                        duration_sec=trimmed_dur,
                    )
                )
            continue

        merged.append(seg)

    merged = _snap_full_clip_boundaries(merged, duration_sec=duration_sec, dirty_ranges=dirties)
    existing[:] = merged
    return existing


def analyze_video(
    client,
    *,
    source_path: str,
    original_name: str,
    info: video_probe.VideoTechnicalInfo,
    prefilter: video_probe.PrefilterAnalysis,
    rules: list[dict[str, str]],
    menu: dict[str, Any] | None = None,
    model: str,
    fallback_model: str = "",
    timeout_seconds: int = 120,
    max_side: int = 768,
    enable_dense_refinement: bool = True,
) -> VideoWindowAnalysis:
    """Analyze a whole video across planned windows and return validated clean B-roll clips."""
    windows = plan_frame_windows(
        prefilter.frames,
        duration_sec=info.duration_sec,
        scene_cuts=prefilter.scene_cuts,
    )
    if not windows:
        raise VideoClassificationError("no_frames", "未能从视频抽取到有效关键帧")

    all_dirty: list[DirtyRange] = []
    all_segments: list[VideoClipSegment] = []
    total_usage: dict[str, int] = {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0}
    used_model = model

    for w_start, w_end, w_frames in windows:
        w_bad = [
            b for b in prefilter.bad_ranges
            if b["end_sec"] > w_start and b["start_sec"] < w_end
        ]
        w_cuts = [c for c in prefilter.scene_cuts if w_start <= c <= w_end]
        messages = build_window_messages(
            rules,
            w_frames,
            window_start=w_start,
            window_end=w_end,
            scene_cuts=w_cuts,
            prefilter_bad_ranges=w_bad,
            audio_stats=prefilter.audio_stats,
            menu=menu,
            original_name=original_name,
            max_side=max_side,
        )
        payload, actual_model = _call_with_fallback(
            client,
            messages,
            model=model,
            fallback_model=fallback_model,
            timeout_seconds=timeout_seconds,
        )
        used_model = actual_model
        win_result = validate_window_payload(
            payload,
            rules=rules,
            window_start=w_start,
            window_end=w_end,
            prefilter_bad_ranges=w_bad,
            audio_stats=prefilter.audio_stats,
            menu=menu,
            actual_model=actual_model,
        )
        if enable_dense_refinement and any(d.verdict == "fail" and not d.rule_id.startswith("prefilter_") for d in win_result.dirty_ranges):
            refined_dirty = _refine_dirty_ranges_dense(
                client,
                source_path=source_path,
                info=info,
                dirty_ranges=win_result.dirty_ranges,
                rules=rules,
                model=actual_model,
                fallback_model=fallback_model,
                timeout_seconds=timeout_seconds,
                max_side=max_side,
            )
            if refined_dirty != win_result.dirty_ranges:
                # Re-run interval subtraction with refined dirty boundaries without extra model calls.
                payload_copy = dict(payload)
                payload_copy["dirty_ranges"] = [
                    {
                        "start_sec": d.start_sec,
                        "end_sec": d.end_sec,
                        "rule_id": d.rule_id,
                        "verdict": d.verdict,
                        "reason": d.reason,
                    }
                    for d in refined_dirty
                    if not d.rule_id.startswith("prefilter_")
                ]
                win_result = validate_window_payload(
                    payload_copy,
                    rules=rules,
                    window_start=w_start,
                    window_end=w_end,
                    prefilter_bad_ranges=w_bad,
                    audio_stats=prefilter.audio_stats,
                    menu=menu,
                    actual_model=actual_model,
                )

        all_dirty.extend(win_result.dirty_ranges)
        append_non_overlapping_segments(
            all_segments,
            win_result.segments,
            scene_cuts=prefilter.scene_cuts,
            dirty_ranges=all_dirty,
            duration_sec=info.duration_sec,
        )
        for k in ("prompt_tokens", "completion_tokens", "total_tokens"):
            val = win_result.token_usage.get(k)
            if isinstance(val, (int, float)):
                total_usage[k] += int(val)

    return VideoWindowAnalysis(
        dirty_ranges=all_dirty,
        segments=all_segments,
        token_usage=total_usage,
        actual_model=used_model,
    )
