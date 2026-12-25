import type { VideoReviewFeedback, VideoReviewSegment, VideoReviewVersion } from '../types'

export const MAX_FEEDBACK_SEGMENTS = 1

export function resolveVersionPlaybackUrl(
  merchantId: string,
  version: Pick<VideoReviewVersion, 'id' | 'video_url' | 'preview_video_url'> | null | undefined,
): string {
  if (!version?.id) return ''
  const hasPreview = Boolean(version.preview_video_url?.trim())
  const hasMaster = Boolean(version.video_url?.trim())
  if (!hasPreview && !hasMaster) return ''
  const base = `/api/merchants/${encodeURIComponent(merchantId)}/video-review/versions/${encodeURIComponent(version.id)}/media`
  return `${base}?variant=${hasPreview ? 'preview' : 'master'}`
}

export type DraftAnchor =
  | { kind: 'point'; start: number; end: null }
  | { kind: 'range'; start: number; end: number }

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
  const segs = getFeedbackSegments(fb)
  return segs.length === 1 && isRangeSegment(segs[0])
}

/**
 * Normalize legacy multi-segment records into a single anchor (range-first),
 * mirroring backend `collapse_legacy_segments`.
 */
export function collapseLegacySegments(segments: VideoReviewSegment[]): VideoReviewSegment[] {
  const sanitized: VideoReviewSegment[] = segments.map((seg) => {
    const start = roundTenth(seg.start_sec)
    const end = seg.end_sec != null ? roundTenth(seg.end_sec) : null
    return {
      start_sec: start,
      end_sec: end != null && end > start ? end : null,
    }
  })

  if (sanitized.length <= 1) return sanitized

  const ranges = sanitized.filter((seg) => isRangeSegment(seg))
  if (ranges.length === 1) {
    return [{ start_sec: ranges[0].start_sec, end_sec: ranges[0].end_sec }]
  }
  if (ranges.length > 1) {
    const minStart = Math.min(...ranges.map((r) => r.start_sec))
    const maxEnd = Math.max(...ranges.map((r) => r.end_sec ?? r.start_sec))
    return [{ start_sec: minStart, end_sec: maxEnd > minStart ? maxEnd : null }]
  }

  const starts = sanitized.map((seg) => seg.start_sec)
  const minStart = Math.min(...starts)
  const maxStart = Math.max(...starts)
  if (maxStart > minStart) {
    return [{ start_sec: minStart, end_sec: maxStart }]
  }
  return [{ start_sec: minStart, end_sec: null }]
}

export function getFeedbackSegments(
  fb: Pick<VideoReviewFeedback, 'timestamp_sec' | 'end_sec' | 'segments' | 'is_overall'>,
): VideoReviewSegment[] {
  if (Array.isArray(fb.segments) && fb.segments.length > 0) {
    return collapseLegacySegments(fb.segments)
  }
  if (isOverallFeedback(fb)) {
    return []
  }
  const start = roundTenth(fb.timestamp_sec ?? 0)
  const end = fb.end_sec != null ? roundTenth(fb.end_sec) : null
  return [{ start_sec: start, end_sec: end != null && end > start ? end : null }]
}

export function setDraftPoint(rawSec: number, duration: number): DraftAnchor {
  return {
    kind: 'point',
    start: clampTime(rawSec, duration),
    end: null,
  }
}

export function setDraftRange(
  startSec: number,
  endSec: number,
  duration: number,
): DraftAnchor | null {
  const s = clampTime(Math.min(startSec, endSec), duration)
  const e = clampTime(Math.max(startSec, endSec), duration)
  if (e <= s) return null
  return {
    kind: 'range',
    start: s,
    end: e,
  }
}

export function createDefaultRangeAt(
  playhead: number,
  duration: number,
  defaultSpan = 2.0,
  minSpan = 0.2,
): DraftAnchor | null {
  if (!Number.isFinite(duration) || duration <= 0) return null
  const dur = roundTenth(duration)
  const span = Math.min(defaultSpan, Math.max(minSpan, dur))
  const target = clampTime(playhead, dur)
  let start = target
  if (start + span > dur) {
    start = roundTenth(Math.max(0, dur - span))
  }
  const end = clampTime(start + span, dur)
  if (end <= start) return null
  return { kind: 'range', start, end }
}

export function normalizeFeedbackAnchorPayload(
  anchor: DraftAnchor | null,
): VideoReviewSegment[] {
  if (!anchor) return []
  const start = roundTenth(anchor.start)
  if (anchor.kind === 'range') {
    const end = roundTenth(anchor.end)
    return [{ start_sec: start, end_sec: end > start ? end : null }]
  }
  return [{ start_sec: start, end_sec: null }]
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
