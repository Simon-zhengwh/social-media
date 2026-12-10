from __future__ import annotations

import pytest

from app.services import video_classifier as vc
from app.services import video_probe
from app.services.core_ai import CoreAIError


def _audio_stats(has_audio=True, suggested=None):
    return video_probe.AudioStats(
        has_audio=has_audio,
        mean_volume_db=-18.0 if has_audio else None,
        max_volume_db=-2.0 if has_audio else None,
        silence_duration_sec=0.0,
        silence_ratio=0.0 if has_audio else 1.0,
        suggested_audio_type=suggested,
    )


def _base_seg(start=0.0, end=12.0, **overrides):
    seg = {
        "start_sec": start,
        "end_sec": end,
        "category": "菜品食物",
        "naming_status": "matched",
        "selected_menu_id": "d1",
        "candidate_menu_ids": ["d1"],
        "name_zh": "麻婆豆腐",
        "name_en": "Mapo Tofu",
        "tags_zh": ["豆腐", "麻辣", "通过"],
        "tags_en": ["tofu", "spicy"],
        "summary": "热气腾腾的麻婆豆腐特写推近。",
        "actions": ["冒热气"],
        "shot_size": "特写",
        "camera_motion": "推近",
        "camera_angle": "高斜拍",
        "mood_lighting": ["暖光烟火气"],
        "suggested_roles": ["核心菜品展示"],
        "quality_score": 5,
        "audio_type": "烹饪现场声",
        "rules": [
            {"id": "empty_seating_scene", "verdict": "pass", "reason": "画面为主体菜品特写，无空座。"},
        ],
    }
    seg.update(overrides)
    return seg


def test_subtract_dirty_ranges_with_safety_buffer_and_discard_short():
    dirty = [
        vc.DirtyRange(start_sec=5.0, end_sec=7.0, rule_id="empty_seating_scene", verdict="fail", reason="出现空桌"),
        vc.DirtyRange(start_sec=11.0, end_sec=12.0, rule_id="empty_seating_scene", verdict="fail", reason="尾帧空桌"),
    ]
    # Buffered dirty: [4.6, 7.4] and [10.6, 12.0]
    # Clean intervals: [0.0, 4.6] (4.6s >= 1.5s), [7.4, 10.6] (3.2s >= 1.5s)
    clean, removed = vc.subtract_dirty_ranges(0.0, 12.0, dirty, buffer_sec=0.4, min_duration_sec=1.5)
    assert clean == [(0.0, 4.6), (7.4, 10.6)]
    assert len(removed) == 2

    # Short remaining fragment (< 1.5s) is discarded.
    dirty_short = [vc.DirtyRange(start_sec=1.4, end_sec=8.0, rule_id="r", verdict="fail", reason="bad")]
    clean2, _ = vc.subtract_dirty_ranges(0.0, 9.0, dirty_short, buffer_sec=0.4, min_duration_sec=1.5)
    assert clean2 == []


def test_validate_window_payload_discards_short_pass_fragment_while_keeping_valid_clips():
    rules = [{"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""}]
    payload = {
        "dirty_ranges": [],
        "segments": [
            _base_seg(start=0.0, end=1.2, naming_status="generated", selected_menu_id=None, candidate_menu_ids=[]),
            _base_seg(start=1.2, end=6.0, naming_status="generated", selected_menu_id=None, candidate_menu_ids=[]),
        ],
    }
    res = vc.validate_window_payload(
        payload,
        rules=rules,
        window_start=0.0,
        window_end=6.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        menu=None,
    )
    assert len(res.segments) == 1
    assert res.segments[0].start_sec == 1.2
    assert res.segments[0].end_sec == 6.0


def test_validate_window_payload_enforces_4d_schema_ambiguity_and_verdict_aggregation():
    menu = {
        "merchant_id": "m1",
        "menu_version": "v1",
        "name_format": "zh_en",
        "items": [
            {"id": "d1", "zh": "水煮牛肉", "en": "Boiled Beef"},
            {"id": "d2", "zh": "水煮羊肉", "en": "Boiled Lamb"},
        ],
        "ambiguity_groups": [{"menu_ids": ["d1", "d2"], "reason": "牛羊肉外观相近"}],
    }
    rules = [{"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""}]
    payload = {
        "dirty_ranges": [
            {"start_sec": 4.0, "end_sec": 6.0, "rule_id": "empty_seating_scene", "verdict": "fail", "reason": "中段扫到空桌"}
        ],
        "segments": [_base_seg(start=0.0, end=12.0)],
    }
    res = vc.validate_window_payload(
        payload,
        rules=rules,
        window_start=0.0,
        window_end=12.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(has_audio=False, suggested="无声"),
        menu=menu,
        actual_model="deepseek-v4-flash",
    )
    assert len(res.segments) == 2
    assert res.segments[0].start_sec == 0.0
    assert res.segments[0].end_sec == 3.6
    assert res.segments[1].start_sec == 6.4
    assert res.segments[1].end_sec == 12.0
    for seg in res.segments:
        # Ambiguity group forces matched -> ambiguous and uncertain decision.
        assert seg.naming_status == "ambiguous"
        assert seg.selected_menu_id is None
        assert seg.candidate_menu_ids == ["d1", "d2"]
        assert seg.decision == "uncertain"
        # Verdict strings stripped from content tags.
        assert "通过" not in seg.tags_zh
        # No-audio override forces audio_type == "无声".
        assert seg.audio_type == "无声"
        assert len(seg.removed_dirty_ranges) == 1


def test_call_with_fallback_handles_gateway_404():
    class FakeClient:
        def __init__(self):
            self.models = []

        def chat_json_detail(self, messages, *, model=None, timeout_seconds=None):
            self.models.append(model)
            if model == "gemini-3.8-flash":
                raise CoreAIError("core_ai_http_error", "HTTP 404", 404)
            return {"ok": True}, {"total_tokens": 123}

    client = FakeClient()
    payload, actual = vc._call_with_fallback(
        client,
        [{"role": "user", "content": "hi"}],
        model="gemini-3.8-flash",
        fallback_model="deepseek-v4-flash",
        timeout_seconds=30,
    )
    assert client.models == ["gemini-3.8-flash", "deepseek-v4-flash"]
    assert actual == "deepseek-v4-flash"
    assert payload["_token_usage"] == {"total_tokens": 123}


def test_default_pitfalls_disabled_and_prompt_scopes_strictly_to_active_rules():
    from app.services import video_filters as vf

    pitfalls = vf.default_pitfalls()
    assert len(pitfalls) == 3
    assert all(p["enabled"] is False for p in pitfalls)
    messy = next(p for p in pitfalls if p["id"] == "pitfall_messy_table")
    assert "前厅客桌" in messy["interpretation"]
    assert "白毛巾" in messy["interpretation"]

    scheme = {"rules": vf.default_rules(), "pitfalls": pitfalls}
    active = vc.active_rules_for_scheme(scheme)
    assert [r["id"] for r in active] == ["empty_seating_scene", "crab_legs"]

    prompt = vc.build_video_prompt(
        active,
        window_start=0.0,
        window_end=20.0,
        scene_cuts=[],
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        original_name="kitchen.mp4",
    )
    assert "仅依据下方列出的规则" in prompt
    assert "一律不判违规" in prompt
    assert "empty_seating_scene" in prompt
    assert "pitfall_messy_table" not in prompt


def test_validate_window_payload_rescues_clean_parts_when_partial_dirty_segment_marked_fail():
    rules = [
        {"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""},
        {"id": "crab_legs", "text": "禁蟹腿", "interpretation": ""},
        {"id": "pitfall_equipment_clutter", "text": "明显穿帮器材", "interpretation": ""},
        {"id": "pitfall_messy_table", "text": "脏乱台面", "interpretation": ""},
    ]
    payload = {
        "dirty_ranges": [
            {
                "start_sec": 43.63,
                "end_sec": 47.66,
                "rule_id": "pitfall_equipment_clutter",
                "verdict": "fail",
                "reason": "43.6-47.7s 出现手持手机人员与补光灯",
            }
        ],
        "segments": [
            _base_seg(
                start=32.0,
                end=54.67,
                naming_status="generated",
                selected_menu_id=None,
                candidate_menu_ids=[],
                rules=[
                    {"id": "empty_seating_scene", "verdict": "pass", "reason": "后厨画面无空座。"},
                    {"id": "crab_legs", "verdict": "pass", "reason": "未见螃蟹腿。"},
                    {"id": "pitfall_equipment_clutter", "verdict": "fail", "reason": "44秒出现举手机和灯具。"},
                    {"id": "pitfall_messy_table", "verdict": "uncertain", "reason": "台面边有白毛巾。"},
                ],
            )
        ],
    }
    res = vc.validate_window_payload(
        payload,
        rules=rules,
        window_start=32.0,
        window_end=68.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        menu=None,
    )
    assert [(s.start_sec, s.end_sec, s.decision) for s in res.segments] == [
        (32.0, 43.23, "uncertain"),
        (43.63, 47.66, "fail"),
        (48.06, 54.67, "uncertain"),
    ]
    for clean_seg in (res.segments[0], res.segments[2]):
        clutter_rule = next(r for r in clean_seg.rules if r["id"] == "pitfall_equipment_clutter")
        assert clutter_rule["verdict"] == "pass"
        assert "已剔除违规区间" in clutter_rule["reason"]
        assert len(clean_seg.removed_dirty_ranges) == 1
    assert res.segments[1].decision == "fail"
    assert len(res.segments[1].removed_dirty_ranges) == 1


def test_validate_window_payload_rescues_clean_parts_as_pass_when_other_rules_pass():
    rules = [
        {"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""},
        {"id": "crab_legs", "text": "禁蟹腿", "interpretation": ""},
    ]
    payload = {
        "dirty_ranges": [
            {"start_sec": 43.6, "end_sec": 47.7, "rule_id": "empty_seating_scene", "verdict": "fail", "reason": "扫到空桌"}
        ],
        "segments": [
            _base_seg(
                start=32.0,
                end=54.7,
                naming_status="generated",
                selected_menu_id=None,
                candidate_menu_ids=[],
                rules=[
                    {"id": "empty_seating_scene", "verdict": "fail", "reason": "中段扫到空桌。"},
                    {"id": "crab_legs", "verdict": "pass", "reason": "未见螃蟹腿。"},
                ],
            )
        ],
    }
    res = vc.validate_window_payload(
        payload,
        rules=rules,
        window_start=32.0,
        window_end=68.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        menu=None,
    )
    assert [(s.start_sec, s.end_sec, s.decision) for s in res.segments] == [
        (32.0, 43.2, "pass"),
        (43.6, 47.7, "fail"),
        (48.1, 54.7, "pass"),
    ]


def test_validate_window_payload_keeps_whole_fail_when_no_clean_parts_or_unlocalized_fail():
    rules = [
        {"id": "empty_seating_scene", "text": "禁空座", "interpretation": ""},
        {"id": "crab_legs", "text": "禁蟹腿", "interpretation": ""},
    ]
    # 1. No >= 1.5s clean part survives.
    res_wiped = vc.validate_window_payload(
        {
            "dirty_ranges": [
                {"start_sec": 0.8, "end_sec": 3.5, "rule_id": "empty_seating_scene", "verdict": "fail", "reason": "全段空桌"}
            ],
            "segments": [
                _base_seg(
                    start=0.0,
                    end=4.0,
                    naming_status="generated",
                    selected_menu_id=None,
                    candidate_menu_ids=[],
                    rules=[
                        {"id": "empty_seating_scene", "verdict": "fail", "reason": "整段空桌。"},
                        {"id": "crab_legs", "verdict": "pass", "reason": "无蟹腿。"},
                    ],
                )
            ],
        },
        rules=rules,
        window_start=0.0,
        window_end=4.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        menu=None,
    )
    assert [(s.start_sec, s.end_sec, s.decision) for s in res_wiped.segments] == [(0.0, 4.0, "fail")]

    # 2. Unlocalized fail rule (crab_legs failed for whole segment, dirty_ranges only covered empty_seating_scene).
    res_unlocalized = vc.validate_window_payload(
        {
            "dirty_ranges": [
                {"start_sec": 43.6, "end_sec": 47.7, "rule_id": "empty_seating_scene", "verdict": "fail", "reason": "中段空桌"}
            ],
            "segments": [
                _base_seg(
                    start=32.0,
                    end=54.7,
                    naming_status="generated",
                    selected_menu_id=None,
                    candidate_menu_ids=[],
                    rules=[
                        {"id": "empty_seating_scene", "verdict": "fail", "reason": "中段空桌。"},
                        {"id": "crab_legs", "verdict": "fail", "reason": "整段画面都是螃蟹腿。"},
                    ],
                )
            ],
        },
        rules=rules,
        window_start=32.0,
        window_end=68.0,
        prefilter_bad_ranges=[],
        audio_stats=_audio_stats(),
        menu=None,
    )
    assert [(s.start_sec, s.end_sec, s.decision) for s in res_unlocalized.segments] == [(32.0, 54.7, "fail")]
