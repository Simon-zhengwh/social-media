import type { VideoFilterClip, VideoFilterDefaults, VideoFilterScheme } from './types'

export const BUILTIN_RULE_LABELS: Record<string, string> = {
  empty_seating_scene: '不能出现空座位场景',
  crab_legs: '不能出现螃蟹腿',
  pitfall_equipment_clutter: '明显穿帮器材/拍摄干扰',
  pitfall_messy_table: '脏乱台面/残羹污渍',
  pitfall_subtitles_watermark: '自带字幕/平台水印',
  prefilter_black_or_dark: '黑屏或极暗废帧',
  prefilter_overexposed: '严重过曝废帧',
  prefilter_severe_blur: '严重虚焦模糊',
  prefilter_edge_shake: '起幅/落幅剧烈抖动',
  prefilter_decode_failed: '视频帧解码异常',
}

export const VERDICT_LABEL: Record<string, string> = {
  fail: '不通过',
  uncertain: '待复核',
  pass: '已通过',
}

const VERDICT_SEVERITY: Record<string, number> = {
  fail: 0,
  uncertain: 1,
  pass: 2,
}

export type RuleVerdictItem = VideoFilterClip['rules'][number]

export function buildRuleLabelMap(
  defaults: Pick<VideoFilterDefaults, 'rules' | 'pitfalls'> | null | undefined,
  scheme: Pick<VideoFilterScheme, 'rules' | 'pitfalls'> | null | undefined,
): Map<string, string> {
  const map = new Map<string, string>(Object.entries(BUILTIN_RULE_LABELS))
  for (const r of defaults?.rules ?? []) {
    if (r.id && r.text) map.set(r.id, r.text)
  }
  for (const p of defaults?.pitfalls ?? []) {
    if (p.id && (p.label || p.text)) map.set(p.id, p.label || p.text)
  }
  for (const r of scheme?.rules ?? []) {
    if (r.id && r.text) map.set(r.id, r.text)
  }
  for (const p of scheme?.pitfalls ?? []) {
    if (p.id && (p.label || p.text)) map.set(p.id, p.label || p.text)
  }
  return map
}

export function getRuleDisplayLabel(id: string, labelMap?: Map<string, string>): string {
  return labelMap?.get(id) ?? BUILTIN_RULE_LABELS[id] ?? id
}

export function sortRuleVerdicts(rules: RuleVerdictItem[]): RuleVerdictItem[] {
  return rules
    .map((item, idx) => ({ item, idx }))
    .sort((a, b) => {
      const sa = VERDICT_SEVERITY[a.item.verdict] ?? 3
      const sb = VERDICT_SEVERITY[b.item.verdict] ?? 3
      return sa !== sb ? sa - sb : a.idx - b.idx
    })
    .map(({ item }) => item)
}

export function partitionRuleVerdicts(rules: RuleVerdictItem[]): {
  sorted: RuleVerdictItem[]
  issues: RuleVerdictItem[]
  passed: RuleVerdictItem[]
} {
  const sorted = sortRuleVerdicts(rules)
  const issues = sorted.filter((r) => r.verdict === 'fail' || r.verdict === 'uncertain')
  const passed = sorted.filter((r) => r.verdict === 'pass')
  return { sorted, issues, passed }
}

export function formatDirtyRangeTag(
  clip: Pick<VideoFilterClip, 'decision' | 'removed_dirty_ranges'>,
): string | null {
  if (!clip.removed_dirty_ranges.length) return null
  const prefix = clip.decision === 'fail' ? '违规区间' : '已剔脏'
  const spans = clip.removed_dirty_ranges
    .map((d) => `${d.start_sec.toFixed(1)}–${d.end_sec.toFixed(1)}s`)
    .join(', ')
  return `${prefix} ${spans}`
}
