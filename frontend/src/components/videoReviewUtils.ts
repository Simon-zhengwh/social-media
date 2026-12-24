import type { VideoReviewFeedback } from '../types'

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

export function isRangeFeedback(fb: Pick<VideoReviewFeedback, 'timestamp_sec' | 'end_sec'>): boolean {
  return fb.end_sec != null && fb.end_sec > fb.timestamp_sec
}

export type PackedRangeFeedback = {
  feedback: VideoReviewFeedback
  lane: number
  start: number
  end: number
}

export function packRangeFeedback(
  items: VideoReviewFeedback[],
  maxLanes = 3,
): { ranges: PackedRangeFeedback[]; laneCount: number } {
  const sorted = items
    .filter((fb) => isRangeFeedback(fb))
    .map((fb) => ({
      feedback: fb,
      start: Math.max(0, fb.timestamp_sec),
      end: Math.max(fb.timestamp_sec + 0.1, fb.end_sec ?? fb.timestamp_sec),
    }))
    .sort((a, b) => a.start - b.start || (b.end - b.start) - (a.end - a.start))

  const laneEnds: number[] = []
  const ranges: PackedRangeFeedback[] = []
  for (const entry of sorted) {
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
      lane: assigned,
      start: entry.start,
      end: entry.end,
    })
  }
  return { ranges, laneCount: laneEnds.length }
}
