import assert from 'node:assert/strict'
import test from 'node:test'

import {
  buildRulerTicks,
  clampTime,
  collapseLegacySegments,
  compareFeedbackOrder,
  createDefaultRangeAt,
  formatTime,
  formatTimeRange,
  formatTimeRangeCompact,
  getFeedbackSegments,
  isOverallFeedback,
  isRangeFeedback,
  normalizeFeedbackAnchorPayload,
  packRangeFeedback,
  resolvePendingMediaAction,
  resolveVersionPlaybackUrl,
  setDraftPoint,
  setDraftRange,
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

test('collapseLegacySegments mirrors backend range-first normalization for legacy multi-segment records', () => {
  // 3 real UAT cases (1 range + 1 stray point -> keep only that range)
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 2.1, end_sec: null },
      { start_sec: 2.2, end_sec: 4.0 },
    ]),
    [{ start_sec: 2.2, end_sec: 4.0 }],
  )
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 0.0, end_sec: null },
      { start_sec: 1.0, end_sec: 2.0 },
    ]),
    [{ start_sec: 1.0, end_sec: 2.0 }],
  )
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 6.3, end_sec: 7.1 },
      { start_sec: 7.7, end_sec: null },
    ]),
    [{ start_sec: 6.3, end_sec: 7.1 }],
  )

  // Multiple ranges -> span [min(start), max(end)] ignoring stray points
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 1.5, end_sec: null },
      { start_sec: 3.0, end_sec: 4.5 },
      { start_sec: 9.2, end_sec: 11.0 },
    ]),
    [{ start_sec: 3.0, end_sec: 11.0 }],
  )

  // All points -> span [min, max], or single point when identical
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 1.4, end_sec: null },
      { start_sec: 8.6, end_sec: null },
    ]),
    [{ start_sec: 1.4, end_sec: 8.6 }],
  )
  assert.deepEqual(
    collapseLegacySegments([
      { start_sec: 4.0, end_sec: null },
      { start_sec: 4.0, end_sec: null },
    ]),
    [{ start_sec: 4.0, end_sec: null }],
  )

  // getFeedbackSegments / timeline unpacking never emits >1 marker for legacy multi-segment feedback
  const legacyMixed = makeFeedback('mix', 2.1, null, [
    { start_sec: 2.1, end_sec: null },
    { start_sec: 2.2, end_sec: 4.0 },
  ])
  assert.equal(isRangeFeedback(legacyMixed), true)
  assert.deepEqual(getFeedbackSegments(legacyMixed), [{ start_sec: 2.2, end_sec: 4.0 }])
  assert.equal(unpackPointFeedback([legacyMixed]).length, 0)
  const packed = packRangeFeedback([legacyMixed], 3)
  assert.equal(packed.ranges.length, 1)
  assert.equal(packed.ranges[0].start, 2.2)
  assert.equal(packed.ranges[0].end, 4.0)
})

test('single-anchor draft helpers always produce 0 or 1 anchor and serialize cleanly', () => {
  const pt = setDraftPoint(5.24, 16.0)
  assert.deepEqual(pt, { kind: 'point', start: 5.2, end: null })
  assert.deepEqual(normalizeFeedbackAnchorPayload(pt), [{ start_sec: 5.2, end_sec: null }])

  const rng = setDraftRange(7.84, 4.18, 16.0)
  assert.deepEqual(rng, { kind: 'range', start: 4.2, end: 7.8 })
  assert.deepEqual(normalizeFeedbackAnchorPayload(rng), [{ start_sec: 4.2, end_sec: 7.8 }])

  assert.equal(setDraftRange(5.0, 5.0, 16.0), null)
  assert.deepEqual(normalizeFeedbackAnchorPayload(null), [])

  // Default 2s range at playhead clamps neatly at end of video
  assert.deepEqual(createDefaultRangeAt(8.5, 16.0, 2.0), { kind: 'range', start: 8.5, end: 10.5 })
  assert.deepEqual(createDefaultRangeAt(15.5, 16.0, 2.0), { kind: 'range', start: 14.0, end: 16.0 })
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
  assert.deepEqual(resolvePendingMediaAction(null, 18.5), {
    seekTime: null,
    shouldPlay: false,
  })

  assert.deepEqual(resolvePendingMediaAction({ kind: 'autoplay' }, 18.5), {
    seekTime: 0,
    shouldPlay: true,
  })

  assert.deepEqual(
    resolvePendingMediaAction({ kind: 'restore_version', time: 6.4, resume: true }, 18.5),
    {
      seekTime: 6.4,
      shouldPlay: true,
    },
  )

  assert.deepEqual(
    resolvePendingMediaAction({ kind: 'restore_version', time: 25.0, resume: false }, 12.0),
    {
      seekTime: 11.9,
      shouldPlay: false,
    },
  )
})

test('resolveVersionPlaybackUrl prefers lightweight preview stream and falls back to master', () => {
  assert.equal(resolveVersionPlaybackUrl('m-1', null), '')
  assert.equal(
    resolveVersionPlaybackUrl('m-1', {
      id: 'vrv_1',
      video_url: 'https://blob.test/master.mp4',
      preview_video_url: 'https://blob.test/preview.mp4',
    }),
    '/api/merchants/m-1/video-review/versions/vrv_1/media?variant=preview',
  )
  assert.equal(
    resolveVersionPlaybackUrl('m-1', {
      id: 'vrv_1',
      video_url: 'https://blob.test/master.mp4',
      preview_video_url: null,
    }),
    '/api/merchants/m-1/video-review/versions/vrv_1/media?variant=master',
  )
  assert.equal(
    resolveVersionPlaybackUrl('m-1', {
      id: 'vrv_1',
      video_url: '',
      preview_video_url: null,
    }),
    '',
  )
})
