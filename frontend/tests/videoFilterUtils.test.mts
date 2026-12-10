import assert from 'node:assert/strict'
import test from 'node:test'
import {
  buildRuleLabelMap,
  formatDirtyRangeTag,
  getRuleDisplayLabel,
  partitionRuleVerdicts,
} from '../src/videoFilterUtils.ts'

test('buildRuleLabelMap and getRuleDisplayLabel prefer Chinese labels over English IDs', () => {
  const map = buildRuleLabelMap(
    {
      rules: [{ id: 'empty_seating_scene', text: '不能出现空座位场景', interpretation: '' }],
      pitfalls: [
        {
          id: 'pitfall_messy_table',
          label: '脏乱台面/残羹污渍',
          text: '不能出现明显脏乱桌面',
          interpretation: '',
          enabled: false,
        },
      ],
    },
    {
      rules: [{ id: 'custom_1', text: '不能拍到后厨垃圾桶', interpretation: '' }],
      pitfalls: [],
    },
  )
  assert.equal(getRuleDisplayLabel('empty_seating_scene', map), '不能出现空座位场景')
  assert.equal(getRuleDisplayLabel('pitfall_messy_table', map), '脏乱台面/残羹污渍')
  assert.equal(getRuleDisplayLabel('pitfall_equipment_clutter', map), '明显穿帮器材/拍摄干扰')
  assert.equal(getRuleDisplayLabel('custom_1', map), '不能拍到后厨垃圾桶')
})

test('partitionRuleVerdicts sorts fail -> uncertain -> pass and separates issues from passed', () => {
  const { sorted, issues, passed } = partitionRuleVerdicts([
    { id: 'crab_legs', verdict: 'pass', reason: '无蟹腿' },
    { id: 'pitfall_messy_table', verdict: 'uncertain', reason: '台面有毛巾' },
    { id: 'empty_seating_scene', verdict: 'fail', reason: '主画面为空桌' },
    { id: 'pitfall_subtitles_watermark', verdict: 'pass', reason: '无水印' },
  ])
  assert.deepEqual(
    sorted.map((r) => r.id),
    ['empty_seating_scene', 'pitfall_messy_table', 'crab_legs', 'pitfall_subtitles_watermark'],
  )
  assert.deepEqual(
    issues.map((r) => r.id),
    ['empty_seating_scene', 'pitfall_messy_table'],
  )
  assert.deepEqual(
    passed.map((r) => r.id),
    ['crab_legs', 'pitfall_subtitles_watermark'],
  )
})

test('formatDirtyRangeTag distinguishes clean trimmed clips from fail dirty spans', () => {
  const dirty = [{ start_sec: 43.63, end_sec: 47.66, rule_id: 'empty_seating_scene', verdict: 'fail', reason: '空桌' }]
  assert.equal(formatDirtyRangeTag({ decision: 'pass', removed_dirty_ranges: dirty }), '已剔脏 43.6–47.7s')
  assert.equal(formatDirtyRangeTag({ decision: 'uncertain', removed_dirty_ranges: dirty }), '已剔脏 43.6–47.7s')
  assert.equal(formatDirtyRangeTag({ decision: 'fail', removed_dirty_ranges: dirty }), '违规区间 43.6–47.7s')
  assert.equal(formatDirtyRangeTag({ decision: 'pass', removed_dirty_ranges: [] }), null)
})
