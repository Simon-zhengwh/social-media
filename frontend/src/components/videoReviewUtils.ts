import type { VideoReviewFeedback, VideoReviewSegment } from '../types'

export const MAX_FEEDBACK_SEGMENTS = 20

export type DraftSegment = {
  id: string
  start: number
  end: number | null
}

export type PendingMediaAction =
  | { kind: 'autoplay' }
  | { kind: 'restore_version'; time: number; resume: boolean }

export function resolvePendingMediaAction(
  pending: PendingMediaAction | null,
  duration: number,
): { seekTime: number | null; shouldPlay: boolean } {
  if (!pending) {
    return { seekTime: null, shouldPlay: false }
  }
  if (pending.kind === 'autoplay') {
    return { seekTime: 0, shouldPlay: true }
  }
  const safeDuration = Number.isFinite(duration) && duration > 0 ? duration : 0
  const safeTime = Number.isFinite(pending.time) ? Math.max(0, pending.time) : 0
  const clamped = safeDuration > 0 ? Math.min(safeTime, Math.max(0, safeDuration - 0.1)) : safeTime
  return { seekTime: clamped, shouldPlay: pending.resume }
}

export function roundTenth(seconds: number): number {
  return Math.round(Math.max(0, seconds) * 10) / 10
}

export function clampTime(seconds: number, duration: number): number {
  const safe = Math.max(0, Number.isFinite(seconds) ? seconds : 0)
  if (!Number.isFinite(duration) || duration <= 0) return roundTenth(safe)
  return roundTenth(Math.min(safe, duration))
}

export function formatTime(seconds: number | null | undefined): string {
  const safe = Math.max(0, Number.isFinite(Number(seconds)) ? Number(seconds) : 0)
  const totalTenths = Math.round(safe * 10)
  const mins = Math.floor(totalTenths / 600)
  const secs = Math.floor((totalTenths % 600) / 10)
  const tenths = totalTenths % 10
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`
}

export function formatTimeRange(start: number, end: number | null | undefined): string {
  if (end != null && end > start) {
    return `${formatTime(start)} – ${formatTime(end)}`
  }
  return formatTime(start)
}

export function formatTimeRangeCompact(start: number, end: number | null | undefined): string {
  if (end != null && end > start) {
    return `${formatTime(start)}–${formatTime(end)}`
  }
  return formatTime(start)
}

export function formatShortTick(seconds: number): string {
  const rounded = Math.round(Math.max(0, seconds))
  if (rounded >= 60) {
    const mins = Math.floor(rounded / 60)
    const secs = rounded % 60
    return `${mins}:${String(secs).padStart(2, '0')}`
  }
  return `${rounded}s`
}

export type RulerTick = {
  sec: number
  major: boolean
  label?: string
}

export function buildRulerTicks(duration: number): RulerTick[] {
  if (!Number.isFinite(duration) || duration <= 0) return []
  let majorStep = 5
  let minorStep = 1
  if (duration <= 10) {
    majorStep = 2
    minorStep = 1
  } else if (duration <= 24) {
    majorStep = 5
    minorStep = 1
  } else if (duration <= 60) {
    majorStep = 10
    minorStep = 2
  } else if (duration <= 180) {
    majorStep = 30
    minorStep = 5
  } else {
    majorStep = 60
    minorStep = 15
  }
  const ticks: RulerTick[] = []
  const maxTick = Math.floor(duration)
  for (let sec = 0; sec <= maxTick; sec += minorStep) {
    const isMajor = sec % majorStep === 0
    ticks.push({
      sec,
      major: isMajor,
      label: isMajor ? formatShortTick(sec) : undefined,
    })
  }
  return ticks
}

export function isRangeSegment(seg: { start_sec: number; end_sec?: number | null }): boolean {
  return seg.end_sec != null && seg.end_sec > seg.start_sec
}

export function isOverallFeedback(
  fb: Pick<VideoReviewFeedback, 'timestamp_sec' | 'segments' | 'is_overall'>,
): boolean {
  if (fb.is_overall === true) return true
  if (Array.isArray(fb.segments)) {
    if (fb.segments.length > 0) return false
    if (fb.timestamp_sec == null) return true
  }
  return fb.timestamp_sec == null
}

export function compareFeedbackOrder(
  a: Pick<VideoReviewFeedback, 'timestamp_sec' | 'segments' | 'is_overall' | 'created_at'>,
  b: Pick<VideoReviewFeedback, 'timestamp_sec' | 'segments' | 'is_overall' | 'created_at'>,
): number {
  const aOverall = isOverallFeedback(a)
  const bOverall = isOverallFeedback(b)
  if (aOverall !== bOverall) return aOverall ? -1 : 1
  if (!aOverall && !bOverall) {
    const diff = (a.timestamp_sec ?? 0) - (b.timestamp_sec ?? 0)
    if (diff !== 0) return diff
  }
  return (a.created_at ?? '').localeCompare(b.created_at ?? '')
}

export function isRangeFeedback(
  fb: Pick<VideoReviewFeedback, 'timestamp_sec' | 'end_sec' | 'segments' | 'is_overall'>,
): boolean {
  if (isOverallFeedback(fb)) return false
  if (Array.isArray(fb.segments) && fb.segments.length > 0) {
    return fb.segments.some((seg) => isRangeSegment(seg))
  }
  return fb.timestamp_sec != null && fb.end_sec != null && fb.end_sec > fb.timestamp_sec
}

export function sortSegments<T extends { start_sec: number; end_sec: number | null }>(
  segments: T[],
): T[] {
  return [...segments].sort((a, b) => {
    if (a.start_sec !== b.start_sec) return a.start_sec - b.start_sec
    const aHasEnd = a.end_sec != null ? 1 : 0
    const bHasEnd = b.end_sec != null ? 1 : 0
    if (aHasEnd !== bHasEnd) return aHasEnd - bHasEnd
    return (a.end_sec ?? 0) - (b.end_sec ?? 0)
  })
}

export function sortDraftSegments(segments: DraftSegment[]): DraftSegment[] {
  return [...segments].sort((a, b) => {
    if (a.start !== b.start) return a.start - b.start
    const aHasEnd = a.end != null ? 1 : 0
    const bHasEnd = b.end != null ? 1 : 0
    if (aHasEnd !== bHasEnd) return aHasEnd - bHasEnd
    return (a.end ?? 0) - (b.end ?? 0)
  })
}

export type AppendPointResult =
  | { status: 'added'; sec: number; segments: DraftSegment[]; activeId: string }
  | { status: 'duplicate'; sec: number; segments: DraftSegment[]; activeId: string }
  | { status: 'limit'; sec: number; segments: DraftSegment[]; activeId: string | null }

export function appendDraftPoint(
  existing: DraftSegment[],
  rawSec: number,
  duration: number,
  newId: string,
  opts?: { maxSegments?: number; replaceTransientSec?: number | null },
): AppendPointResult {
  const maxSegments = opts?.maxSegments ?? MAX_FEEDBACK_SEGMENTS
  const sec = clampTime(rawSec, duration)
  const replaceSec = opts?.replaceTransientSec
  if (
    replaceSec != null &&
    existing.length === 1 &&
    existing[0].end == null &&
    existing[0].start === replaceSec
  ) {
    const updated: DraftSegment = { ...existing[0], start: sec, end: null }
    return { status: 'added', sec, segments: [updated], activeId: updated.id }
  }
  const duplicate = existing.find((seg) => seg.end == null && seg.start === sec)
  if (duplicate) {
    return { status: 'duplicate', sec, segments: existing, activeId: duplicate.id }
  }
  if (existing.length >= maxSegments) {
    return { status: 'limit', sec, segments: existing, activeId: existing[0]?.id ?? null }
  }
  const next = sortDraftSegments([...existing, { id: newId, start: sec, end: null }])
  return { status: 'added', sec, segments: next, activeId: newId }
}

export function getFeedbackSegments(
  fb: Pick<VideoReviewFeedback, 'timestamp_sec' | 'end_sec' | 'segments' | 'is_overall'>,
): VideoReviewSegment[] {
  if (Array.isArray(fb.segments) && fb.segments.length > 0) {
    const normalized = fb.segments.map((seg) => {
      const start = roundTenth(seg.start_sec)
      const end = seg.end_sec != null ? roundTenth(seg.end_sec) : null
      return {
        start_sec: start,
        end_sec: end != null && end > start ? end : null,
      }
    })
    return sortSegments(normalized)
  }
  if (isOverallFeedback(fb)) {
    return []
  }
  const start = roundTenth(fb.timestamp_sec ?? 0)
  const end = fb.end_sec != null ? roundTenth(fb.end_sec) : null
  return [{ start_sec: start, end_sec: end != null && end > start ? end : null }]
}

export function normalizeFeedbackSegmentsPayload(
  draftSegments: DraftSegment[],
  fallbackPointSec?: number | null,
): VideoReviewSegment[] {
  if (draftSegments.length === 0) {
    if (fallbackPointSec == null) return []
    return [{ start_sec: roundTenth(fallbackPointSec), end_sec: null }]
  }
  const mapped = draftSegments.map((seg) => {
    const start = roundTenth(seg.start)
    const end = seg.end != null ? roundTenth(seg.end) : null
    return {
      start_sec: start,
      end_sec: end != null && end > start ? end : null,
    }
  })
  return sortSegments(mapped).slice(0, MAX_FEEDBACK_SEGMENTS)
}

export function findAvailableRangeAt(
  playhead: number,
  duration: number,
  existing: Array<Pick<DraftSegment, 'start' | 'end'>>,
  defaultSpan = 2.0,
  minSpan = 0.4,
): { start: number; end: number } | null {
  if (!Number.isFinite(duration) || duration <= 0) return null
  const dur = roundTenth(duration)
  const span = Math.min(defaultSpan, Math.max(minSpan, dur))
  const pad = 0.1

  const occupied = existing
    .filter((seg): seg is { start: number; end: number } => seg.end != null && seg.end > seg.start)
    .map((seg) => ({ start: Math.max(0, seg.start - pad), end: Math.min(dur, seg.end + pad) }))
    .sort((a, b) => a.start - b.start || a.end - b.end)

  // Merge overlapping occupied intervals
  const merged: Array<{ start: number; end: number }> = []
  for (const interval of occupied) {
    const last = merged[merged.length - 1]
    if (last && interval.start <= last.end) {
      last.end = Math.max(last.end, interval.end)
    } else {
      merged.push({ ...interval })
    }
  }

  // Compute free gaps
  const gaps: Array<{ start: number; end: number }> = []
  let cursor = 0
  for (const busy of merged) {
    if (busy.start > cursor) {
      gaps.push({ start: roundTenth(cursor), end: roundTenth(busy.start) })
    }
    cursor = Math.max(cursor, busy.end)
  }
  if (cursor < dur) {
    gaps.push({ start: roundTenth(cursor), end: dur })
  }

  // First try placing directly at playhead if it doesn't overlap any existing range
  const target = clampTime(playhead, dur)
  let idealStart = target
  if (idealStart + span > dur) idealStart = roundTenth(Math.max(0, dur - span))
  const idealEnd = clampTime(idealStart + span, dur)
  const overlaps = merged.some((busy) => idealStart < busy.end && idealEnd > busy.start)
  if (!overlaps && idealEnd > idealStart) {
    return { start: idealStart, end: idealEnd }
  }

  // Next look for the first gap at or after playhead that fits at least minSpan
  const usable = gaps.filter((gap) => roundTenth(gap.end - gap.start) >= Math.min(minSpan, dur))
  const afterGap = usable.find((gap) => gap.end - Math.max(gap.start, target) >= Math.min(minSpan, dur))
  if (afterGap) {
    const s = roundTenth(Math.max(afterGap.start, target))
    const e = clampTime(Math.min(afterGap.end, s + span), dur)
    if (e > s) return { start: s, end: e }
  }

  // Otherwise take the earliest usable gap on the timeline
  if (usable.length > 0) {
    const first = usable[0]
    const s = roundTenth(first.start)
    const e = clampTime(Math.min(first.end, s + span), dur)
    if (e > s) return { start: s, end: e }
  }

  // Fallback when track is completely covered: place at playhead
  return { start: idealStart, end: idealEnd }
}

export type PackedRangeFeedback = {
  feedback: VideoReviewFeedback
  segmentIndex: number
  segment: VideoReviewSegment
  lane: number
  start: number
  end: number
}

export type UnpackedPointFeedback = {
  feedback: VideoReviewFeedback
  segmentIndex: number
  sec: number
}

export function unpackPointFeedback(items: VideoReviewFeedback[]): UnpackedPointFeedback[] {
  const result: UnpackedPointFeedback[] = []
  for (const fb of items) {
    const segs = getFeedbackSegments(fb)
    segs.forEach((seg, segmentIndex) => {
      if (!isRangeSegment(seg)) {
        result.push({
          feedback: fb,
          segmentIndex,
          sec: Math.max(0, seg.start_sec),
        })
      }
    })
  }
  return result
}

export function packRangeFeedback(
  items: VideoReviewFeedback[],
  maxLanes = 3,
): { ranges: PackedRangeFeedback[]; laneCount: number } {
  const flattened: Array<{
    feedback: VideoReviewFeedback
    segmentIndex: number
    segment: VideoReviewSegment
    start: number
    end: number
  }> = []

  for (const fb of items) {
    const segs = getFeedbackSegments(fb)
    segs.forEach((seg, segmentIndex) => {
      if (isRangeSegment(seg)) {
        flattened.push({
          feedback: fb,
          segmentIndex,
          segment: seg,
          start: Math.max(0, seg.start_sec),
          end: Math.max(seg.start_sec + 0.1, seg.end_sec ?? seg.start_sec),
        })
      }
    })
  }

  flattened.sort((a, b) => a.start - b.start || (b.end - b.start) - (a.end - a.start))

  const laneEnds: number[] = []
  const ranges: PackedRangeFeedback[] = []
  for (const entry of flattened) {
    let assigned = -1
    for (let i = 0; i < laneEnds.length; i += 1) {
      // Tiny buffer prevents touching bars from visually fusing together.
      if (entry.start >= laneEnds[i] + 0.15) {
        assigned = i
        break
      }
    }
    if (assigned === -1) {
      if (laneEnds.length < maxLanes) {
        assigned = laneEnds.length
        laneEnds.push(entry.end)
      } else {
        // Pack into whichever lane frees up earliest when more than maxLanes overlap.
        let earliestIdx = 0
        for (let i = 1; i < laneEnds.length; i += 1) {
          if (laneEnds[i] < laneEnds[earliestIdx]) earliestIdx = i
        }
        assigned = earliestIdx
        laneEnds[earliestIdx] = Math.max(laneEnds[earliestIdx], entry.end)
      }
    } else {
      laneEnds[assigned] = entry.end
    }
    ranges.push({
      feedback: entry.feedback,
      segmentIndex: entry.segmentIndex,
      segment: entry.segment,
      lane: assigned,
      start: entry.start,
      end: entry.end,
    })
  }
  return { ranges, laneCount: laneEnds.length }
}
