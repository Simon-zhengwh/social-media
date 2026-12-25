import assert from 'node:assert/strict'
import test from 'node:test'

import {
  appendDraftPoint,
  buildRulerTicks,
  clampTime,
  compareFeedbackOrder,
  findAvailableRangeAt,
  formatTime,
  formatTimeRange,
  formatTimeRangeCompact,
  getFeedbackSegments,
  isOverallFeedback,
  isRangeFeedback,
  normalizeFeedbackSegmentsPayload,
  packRangeFeedback,
  resolvePendingMediaAction,
  sortDraftSegments,
  unpackPointFeedback,
} from '../src/components/videoReviewUtils.ts'
import type { VideoReviewFeedback, VideoReviewSegment } from '../src/types.ts'

function makeFeedback(
  id: string,
  timestamp_sec: number | null,
  end_sec: number | null,
  segments?: VideoReviewSegment[],
  extra?: Partial<VideoReviewFeedback>,
): VideoReviewFeedback {
  return {
    id,
    batch_id: 'b1',
    item_id: 'i1',
    version_id: 'v1',
    version: 1,
    timestamp_sec,
    end_sec,
    ...(segments ? { segments } : {}),
    author_name: 'Tester',
    category_tags: [],
    scope: 'this_video',
    comment: id,
    status: 'open',
    created_at: null,
    updated_at: null,
    ...extra,
  }
}

test('formatTime and formatTimeRange format tenths cleanly', () => {
  assert.equal(formatTime(0), '00:00.0')
  assert.equal(formatTime(5.24), '00:05.2')
  assert.equal(formatTime(65.9), '01:05.9')
  assert.equal(formatTimeRange(4.2, 7.8), '00:04.2 – 00:07.8')
  assert.equal(formatTimeRangeCompact(4.2, 7.8), '00:04.2–00:07.8')
  assert.equal(formatTimeRange(4.2, null), '00:04.2')
  assert.equal(formatTimeRange(4.2, 4.2), '00:04.2')
})

test('clampTime restricts seconds inside video duration', () => {
  assert.equal(clampTime(-2, 16.1), 0)
  assert.equal(clampTime(19.5, 16.1), 16.1)
  assert.equal(clampTime(3.46, 16.1), 3.5)
})

test('buildRulerTicks adapts density to clip duration', () => {
  const shortTicks = buildRulerTicks(8)
  assert.deepEqual(
    shortTicks.filter((t) => t.major).map((t) => t.label),
    ['0s', '2s', '4s', '6s', '8s'],
  )
  const medTicks = buildRulerTicks(16.1)
  assert.deepEqual(
    medTicks.filter((t) => t.major).map((t) => t.label),
    ['0s', '5s', '10s', '15s'],
  )
})

test('packRangeFeedback assigns non-overlapping lanes up to maxLanes', () => {
  const items = [
    makeFeedback('pt', 3.0, null),
    makeFeedback('r1', 1.0, 5.0),
    makeFeedback('r2', 2.0, 6.0),
    makeFeedback('r3', 5.5, 8.0),
    makeFeedback('r4', 3.0, 7.0),
  ]
  assert.equal(isRangeFeedback(items[0]), false)
  assert.equal(isRangeFeedback(items[1]), true)
  const packed = packRangeFeedback(items, 3)
  assert.equal(packed.ranges.length, 4)
  assert.equal(packed.laneCount, 3)
  const laneById = Object.fromEntries(packed.ranges.map((r) => [r.feedback.id, r.lane]))
  assert.equal(laneById.r1, 0)
  assert.equal(laneById.r2, 1)
  assert.equal(laneById.r4, 2)
  assert.equal(laneById.r3, 0)
})

test('multi-segment feedback unpacks ranges and points separately', () => {
  const mixed = makeFeedback('mix', 1.5, null, [
    { start_sec: 9.2, end_sec: 11.0 },
    { start_sec: 1.5, end_sec: null },
    { start_sec: 3.0, end_sec: 4.5 },
  ])
  assert.equal(isRangeFeedback(mixed), true)
  assert.deepEqual(getFeedbackSegments(mixed), [
    { start_sec: 1.5, end_sec: null },
    { start_sec: 3.0, end_sec: 4.5 },
    { start_sec: 9.2, end_sec: 11.0 },
  ])

  const packed = packRangeFeedback([mixed], 3)
  assert.equal(packed.ranges.length, 2)
  assert.equal(packed.ranges[0].start, 3.0)
  assert.equal(packed.ranges[0].end, 4.5)
  assert.equal(packed.ranges[1].start, 9.2)
  assert.equal(packed.ranges[1].end, 11.0)
  assert.equal(packed.ranges[0].feedback.id, 'mix')
  assert.equal(packed.ranges[1].feedback.id, 'mix')

  const points = unpackPointFeedback([mixed])
  assert.equal(points.length, 1)
  assert.equal(points[0].sec, 1.5)
  assert.equal(points[0].feedback.id, 'mix')
})

test('findAvailableRangeAt avoids existing selected ranges', () => {
  const existing = [{ start: 2.0, end: 4.0 }]
  // Free slot directly at playhead
  assert.deepEqual(findAvailableRangeAt(8.5, 16.0, existing, 2.0), { start: 8.5, end: 10.5 })
  // Overlapping playhead skips past existing range
  const avoided = findAvailableRangeAt(2.5, 16.0, existing, 2.0)
  assert.ok(avoided)
  assert.ok(avoided.start >= 4.0)
  assert.equal(avoided.end, Math.round((avoided.start + 2.0) * 10) / 10)
  // Near end clamps inside duration
  assert.deepEqual(findAvailableRangeAt(15.5, 16.0, [], 2.0), { start: 14.0, end: 16.0 })
})

test('sortDraftSegments and normalizeFeedbackSegmentsPayload sort and handle fallback', () => {
  const draft = sortDraftSegments([
    { id: 'b', start: 8.5, end: 10.2 },
    { id: 'a', start: 2.1, end: 4.0 },
    { id: 'c', start: 2.1, end: null },
  ])
  assert.deepEqual(
    draft.map((s) => s.id),
    ['c', 'a', 'b'],
  )
  assert.deepEqual(normalizeFeedbackSegmentsPayload(draft, 5.0), [
    { start_sec: 2.1, end_sec: null },
    { start_sec: 2.1, end_sec: 4.0 },
    { start_sec: 8.5, end_sec: 10.2 },
  ])
  assert.deepEqual(normalizeFeedbackSegmentsPayload([], 4.74), [
    { start_sec: 4.7, end_sec: null },
  ])
  assert.deepEqual(normalizeFeedbackSegmentsPayload([]), [])
  assert.deepEqual(normalizeFeedbackSegmentsPayload([], null), [])
})

test('overall feedback skips timeline markers, sorts first, and preserves 0.0s legacy points', () => {
  const overall = makeFeedback('ov1', null, null, [], {
    is_overall: true,
    created_at: '2026-12-25T10:02:00Z',
  })
  const overallEarlier = makeFeedback('ov0', null, null, [], {
    created_at: '2026-12-25T10:01:00Z',
  })
  const legacyZero = makeFeedback('zero', 0, null, undefined, {
    created_at: '2026-12-25T10:00:00Z',
  })
  const timed = makeFeedback('t3', 3.2, 5.0, [{ start_sec: 3.2, end_sec: 5.0 }], {
    created_at: '2026-12-25T10:00:30Z',
  })

  assert.equal(isOverallFeedback(overall), true)
  assert.equal(isOverallFeedback(overallEarlier), true)
  assert.equal(isOverallFeedback(legacyZero), false)
  assert.equal(isOverallFeedback(timed), false)
  assert.equal(isRangeFeedback(overall), false)
  assert.deepEqual(getFeedbackSegments(overall), [])
  assert.deepEqual(getFeedbackSegments(legacyZero), [{ start_sec: 0, end_sec: null }])

  // Timeline helpers must not emit dots or bars for overall feedback
  const points = unpackPointFeedback([overall, overallEarlier, legacyZero, timed])
  assert.deepEqual(
    points.map((p) => ({ id: p.feedback.id, sec: p.sec })),
    [{ id: 'zero', sec: 0 }],
  )
  const packed = packRangeFeedback([overall, overallEarlier, legacyZero, timed], 3)
  assert.deepEqual(
    packed.ranges.map((r) => r.feedback.id),
    ['t3'],
  )

  // List sort places overall first (by created_at), then 0.0s, then 3.2s
  const sorted = [timed, overall, legacyZero, overallEarlier].sort(compareFeedbackOrder)
  assert.deepEqual(
    sorted.map((f) => f.id),
    ['ov0', 'ov1', 'zero', 't3'],
  )
})

test('resolvePendingMediaAction autoplays switched videos from 0 without autoplaying initial load', () => {
  // Initial page open: no pending action -> do not seek or autoplay
  assert.deepEqual(resolvePendingMediaAction(null, 18.5), {
    seekTime: null,
    shouldPlay: false,
  })

  // Switching to another video from left rail / mobile switcher -> reset to 0 and autoplay
  assert.deepEqual(resolvePendingMediaAction({ kind: 'autoplay' }, 18.5), {
    seekTime: 0,
    shouldPlay: true,
  })

  // Switching v1 <-> v2 while playing -> preserve timestamp and resume playback
  assert.deepEqual(
    resolvePendingMediaAction({ kind: 'restore_version', time: 6.4, resume: true }, 18.5),
    {
      seekTime: 6.4,
      shouldPlay: true,
    },
  )

  // Switching v1 <-> v2 while paused -> preserve timestamp (clamped) and stay paused
  assert.deepEqual(
    resolvePendingMediaAction({ kind: 'restore_version', time: 25.0, resume: false }, 12.0),
    {
      seekTime: 11.9,
      shouldPlay: false,
    },
  )
})

test('appendDraftPoint marks from overall, appends sorted without overwriting, deduplicates, and replaces transient click', () => {
  // From overall (empty) -> creates first point rounded to 1 decimal
  const first = appendDraftPoint([], 5.24, 20, 'seg-1')
  assert.equal(first.status, 'added')
  assert.equal(first.sec, 5.2)
  assert.equal(first.activeId, 'seg-1')
  assert.deepEqual(first.segments, [{ id: 'seg-1', start: 5.2, end: null }])

  // Appending to existing range/point keeps existing entries and sorts ascending
  const withRange = [
    { id: 'r1', start: 2.0, end: 4.5 },
    { id: 'seg-1', start: 5.2, end: null },
  ]
  const second = appendDraftPoint(withRange, 1.36, 20, 'seg-2')
  assert.equal(second.status, 'added')
  assert.equal(second.sec, 1.4)
  assert.deepEqual(
    second.segments.map((s) => [s.id, s.start, s.end]),
    [
      ['seg-2', 1.4, null],
      ['r1', 2.0, 4.5],
      ['seg-1', 5.2, null],
    ],
  )

  // Duplicate point does not overwrite or duplicate
  const dup = appendDraftPoint(second.segments, 5.21, 20, 'seg-dup')
  assert.equal(dup.status, 'duplicate')
  assert.equal(dup.activeId, 'seg-1')
  assert.equal(dup.segments.length, 3)

  // Double-click after first click on empty track replaces the transient click cleanly (even with 1px jitter)
  const replaced = appendDraftPoint([{ id: 't1', start: 8.4, end: null }], 8.5, 20, 'seg-new', {
    replaceTransientSec: 8.4,
  })
  assert.equal(replaced.status, 'added')
  assert.equal(replaced.sec, 8.5)
  assert.deepEqual(replaced.segments, [{ id: 't1', start: 8.5, end: null }])

  // Respects maxSegments limit
  const limited = appendDraftPoint(second.segments, 9.0, 20, 'seg-limit', { maxSegments: 3 })
  assert.equal(limited.status, 'limit')
  assert.equal(limited.segments.length, 3)
})
