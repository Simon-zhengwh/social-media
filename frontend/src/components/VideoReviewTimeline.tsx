import { useMemo, useRef, useState } from 'react'
import type { PointerEvent as ReactPointerEvent } from 'react'

import type { VideoReviewFeedback } from '../types'
import {
  buildRulerTicks,
  clampTime,
  formatTime,
  formatTimeRange,
  isRangeFeedback,
  packRangeFeedback,
  roundTenth,
} from './videoReviewUtils'

export type TimeRange = {
  start: number
  end: number
}

type Props = {
  duration: number
  currentTime: number
  range: TimeRange | null
  feedback: VideoReviewFeedback[]
  highlightedId: string | null
  disabled?: boolean
  onSeek: (sec: number, opts?: { autoPlay?: boolean }) => void
  onSelectPoint: (sec: number) => void
  onRangeChange: (next: TimeRange | null) => void
  onFeedbackClick: (fb: VideoReviewFeedback) => void
}

type DragMode =
  | { kind: 'track'; pointerId: number; startX: number; startSec: number; dragged: boolean }
  | { kind: 'in'; pointerId: number; fixedEnd: number }
  | { kind: 'out'; pointerId: number; fixedStart: number }
  | { kind: 'move'; pointerId: number; originSec: number; origStart: number; origEnd: number }

const DRAG_THRESHOLD_PX = 6
const MIN_RANGE_SEC = 0.2

function toneClass(fb: VideoReviewFeedback): string {
  if (fb.status === 'resolved') return 'is-resolved'
  if (fb.scope === 'long_term_rule') return 'is-rule'
  return 'is-normal'
}

export default function VideoReviewTimeline({
  duration,
  currentTime,
  range,
  feedback,
  highlightedId,
  disabled = false,
  onSeek,
  onSelectPoint,
  onRangeChange,
  onFeedbackClick,
}: Props) {
  const trackRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<DragMode | null>(null)
  const [dragging, setDragging] = useState(false)
  const [hoveredFb, setHoveredFb] = useState<VideoReviewFeedback | null>(null)

  const safeDuration = duration > 0 ? duration : 0
  const ticks = useMemo(() => buildRulerTicks(safeDuration), [safeDuration])
  const points = useMemo(() => feedback.filter((fb) => !isRangeFeedback(fb)), [feedback])
  const packed = useMemo(() => packRangeFeedback(feedback, 3), [feedback])

  const pct = (sec: number): number => {
    if (safeDuration <= 0) return 0
    return Math.min(100, Math.max(0, (sec / safeDuration) * 100))
  }

  const clientXToSec = (clientX: number): number => {
    const el = trackRef.current
    if (!el || safeDuration <= 0) return 0
    const rect = el.getBoundingClientRect()
    if (rect.width <= 0) return 0
    const ratio = Math.min(1, Math.max(0, (clientX - rect.left) / rect.width))
    return clampTime(ratio * safeDuration, safeDuration)
  }

  const beginDrag = (event: ReactPointerEvent<HTMLElement>, mode: DragMode) => {
    if (disabled || safeDuration <= 0 || event.button > 0) return
    event.stopPropagation()
    dragRef.current = mode
    setDragging(true)
    try {
      trackRef.current?.setPointerCapture(mode.pointerId)
    } catch {
      // Ignore synthetic events without active pointer capture.
    }
  }

  const handleTrackPointerDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (disabled || safeDuration <= 0 || event.button > 0) return
    const sec = clientXToSec(event.clientX)
    beginDrag(event, {
      kind: 'track',
      pointerId: event.pointerId,
      startX: event.clientX,
      startSec: sec,
      dragged: false,
    })
  }

  const handleHandleInDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (!range) return
    beginDrag(event, { kind: 'in', pointerId: event.pointerId, fixedEnd: range.end })
  }

  const handleHandleOutDown = (event: ReactPointerEvent<HTMLButtonElement>) => {
    if (!range) return
    beginDrag(event, { kind: 'out', pointerId: event.pointerId, fixedStart: range.start })
  }

  const handleRangeBodyDown = (event: ReactPointerEvent<HTMLDivElement>) => {
    if (!range) return
    beginDrag(event, {
      kind: 'move',
      pointerId: event.pointerId,
      originSec: clientXToSec(event.clientX),
      origStart: range.start,
      origEnd: range.end,
    })
  }

  const handlePointerMove = (event: ReactPointerEvent<HTMLDivElement>) => {
    const active = dragRef.current
    if (!active || active.pointerId !== event.pointerId || safeDuration <= 0) return
    const sec = clientXToSec(event.clientX)

    if (active.kind === 'track') {
      const dx = Math.abs(event.clientX - active.startX)
      if (!active.dragged && dx < DRAG_THRESHOLD_PX) return
      active.dragged = true
      const a = active.startSec
      const b = sec
      const lo = roundTenth(Math.min(a, b))
      const hi = roundTenth(Math.max(a, b))
      if (hi - lo >= MIN_RANGE_SEC) {
        onRangeChange({ start: lo, end: hi })
      }
      onSeek(sec)
      return
    }

    if (active.kind === 'in') {
      const clampedStart = clampTime(Math.min(sec, active.fixedEnd - MIN_RANGE_SEC), safeDuration)
      onRangeChange({ start: clampedStart, end: roundTenth(active.fixedEnd) })
      onSeek(clampedStart)
      return
    }

    if (active.kind === 'out') {
      const clampedEnd = clampTime(Math.max(sec, active.fixedStart + MIN_RANGE_SEC), safeDuration)
      onRangeChange({ start: roundTenth(active.fixedStart), end: clampedEnd })
      onSeek(clampedEnd)
      return
    }

    if (active.kind === 'move') {
      const span = Math.max(MIN_RANGE_SEC, active.origEnd - active.origStart)
      const delta = sec - active.originSec
      let nextStart = active.origStart + delta
      if (nextStart < 0) nextStart = 0
      if (nextStart + span > safeDuration) nextStart = Math.max(0, safeDuration - span)
      const roundedStart = roundTenth(nextStart)
      const roundedEnd = clampTime(roundedStart + span, safeDuration)
      onRangeChange({ start: roundedStart, end: roundedEnd })
      onSeek(roundedStart)
    }
  }

  const finishDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const active = dragRef.current
    if (!active || active.pointerId !== event.pointerId) return
    dragRef.current = null
    setDragging(false)
    try {
      if (trackRef.current?.hasPointerCapture(active.pointerId)) {
        trackRef.current.releasePointerCapture(active.pointerId)
      }
    } catch {
      // Ignore release errors.
    }
    if (active.kind === 'track' && !active.dragged) {
      const sec = clientXToSec(event.clientX)
      onRangeChange(null)
      onSelectPoint(sec)
      onSeek(sec)
    }
  }

  const rangeStartPct = range ? pct(range.start) : 0
  const rangeEndPct = range ? pct(range.end) : 0
  const playheadPct = pct(currentTime)

  const tooltipLeftPct = useMemo(() => {
    if (!hoveredFb || safeDuration <= 0) return 50
    const anchorSec = isRangeFeedback(hoveredFb)
      ? (hoveredFb.timestamp_sec + (hoveredFb.end_sec ?? hoveredFb.timestamp_sec)) / 2
      : hoveredFb.timestamp_sec
    return Math.min(84, Math.max(16, (anchorSec / safeDuration) * 100))
  }, [hoveredFb, safeDuration])

  const annotationHeight = packed.laneCount > 1 ? 8 + packed.laneCount * 9 : 22

  return (
    <div className={`vrt-wrap${dragging ? ' is-dragging' : ''}${disabled ? ' is-disabled' : ''}`}>
      {range ? (
        <div className="vrt-range-strip">
          <div className="vrt-range-bubble">
            <span>
              已选区间 {formatTimeRange(range.start, range.end)} · {roundTenth(range.end - range.start).toFixed(1)}s
            </span>
            <button
              type="button"
              className="vrt-range-clear"
              aria-label="清除区间选择"
              onClick={(event) => {
                event.stopPropagation()
                onRangeChange(null)
                onSelectPoint(currentTime)
              }}
            >
              ×
            </button>
          </div>
        </div>
      ) : null}

      {hoveredFb && !dragging ? (
        <div
          className="vrt-tooltip"
          style={{ left: `calc(14px + (100% - 28px) * ${tooltipLeftPct / 100})` }}
        >
          <div className="vrt-tooltip-head">
            <span className="vrt-tooltip-time">
              {formatTimeRange(hoveredFb.timestamp_sec, hoveredFb.end_sec)}
            </span>
            <span className="vrt-tooltip-author">{hoveredFb.author_name}</span>
          </div>
          <p className="vrt-tooltip-body">{hoveredFb.comment}</p>
        </div>
      ) : null}

      <div className="vrt-surface-outer">
        <div
          ref={trackRef}
          className="vrt-surface"
          role="slider"
          tabIndex={0}
          aria-label="视频时间轴轨道（单击跳转，按住拖拽选择区间）"
          aria-valuemin={0}
          aria-valuemax={Math.round(safeDuration)}
          aria-valuenow={Math.round(currentTime)}
          onPointerDown={handleTrackPointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={finishDrag}
          onPointerCancel={finishDrag}
        >
        <div className="vrt-scrub-layer">
          <div className="vrt-ruler" aria-hidden="true">
            {ticks.map((tick) => (
              <span
                key={tick.sec}
                className={`vrt-tick${tick.major ? ' is-major' : ''}`}
                style={{ left: `${pct(tick.sec)}%` }}
              >
                {tick.label ? <em>{tick.label}</em> : null}
              </span>
            ))}
          </div>

          <div className="vrt-base-rail">
            <div className="vrt-played-fill" style={{ width: `${playheadPct}%` }} />
          </div>

          {range && safeDuration > 0 ? (
            <div
              className="vrt-selection"
              style={{
                left: `${rangeStartPct}%`,
                width: `${Math.max(1.2, rangeEndPct - rangeStartPct)}%`,
              }}
              onPointerDown={handleRangeBodyDown}
            >
              <button
                type="button"
                className="vrt-handle is-in"
                aria-label={`调整区间起点 ${formatTime(range.start)}`}
                onPointerDown={handleHandleInDown}
              >
                <span aria-hidden="true" />
              </button>
              <button
                type="button"
                className="vrt-handle is-out"
                aria-label={`调整区间终点 ${formatTime(range.end)}`}
                onPointerDown={handleHandleOutDown}
              >
                <span aria-hidden="true" />
              </button>
            </div>
          ) : null}
        </div>

        <div
          className="vrt-annotation-layer"
          style={{ height: `${annotationHeight}px` }}
          aria-label="审片意见轨道"
        >
          {safeDuration > 0
            ? packed.ranges.map((entry) => {
                const fb = entry.feedback
                const left = pct(entry.start)
                const width = Math.max(1.4, pct(entry.end) - left)
                return (
                  <button
                    key={fb.id}
                    type="button"
                    className={`vrt-bar ${toneClass(fb)}${
                      highlightedId === fb.id ? ' is-selected' : ''
                    }`}
                    style={{
                      left: `${left}%`,
                      width: `${Math.min(100 - left, width)}%`,
                      top: `${4 + entry.lane * 9}px`,
                    }}
                    aria-label={`区间意见 ${formatTimeRange(fb.timestamp_sec, fb.end_sec)} ${fb.comment}`}
                    onPointerDown={(event) => event.stopPropagation()}
                    onMouseEnter={() => setHoveredFb(fb)}
                    onMouseLeave={() => setHoveredFb((prev) => (prev?.id === fb.id ? null : prev))}
                    onClick={(event) => {
                      event.stopPropagation()
                      onFeedbackClick(fb)
                    }}
                  />
                )
              })
            : null}

          {safeDuration > 0
            ? points.map((fb) => {
                const left = pct(fb.timestamp_sec)
                return (
                  <button
                    key={fb.id}
                    type="button"
                    className={`vrt-dot ${toneClass(fb)}${
                      highlightedId === fb.id ? ' is-selected' : ''
                    }`}
                    style={{ left: `${left}%` }}
                    aria-label={`意见 ${formatTime(fb.timestamp_sec)} ${fb.comment}`}
                    onPointerDown={(event) => event.stopPropagation()}
                    onMouseEnter={() => setHoveredFb(fb)}
                    onMouseLeave={() => setHoveredFb((prev) => (prev?.id === fb.id ? null : prev))}
                    onClick={(event) => {
                      event.stopPropagation()
                      onFeedbackClick(fb)
                    }}
                  />
                )
              })
            : null}
        </div>

        <div className="vrt-playhead" style={{ left: `${playheadPct}%` }} aria-hidden="true">
          <span className="vrt-playhead-cap" />
        </div>
        </div>
      </div>
    </div>
  )
}
