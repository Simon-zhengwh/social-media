import { memo, useMemo, useRef, useState } from 'react'
import type { MouseEvent as ReactMouseEvent, PointerEvent as ReactPointerEvent } from 'react'

import type { VideoReviewFeedback, VideoReviewSegment } from '../types'
import {
  buildRulerTicks,
  clampTime,
  formatTime,
  formatTimeRange,
  packRangeFeedback,
  roundTenth,
  unpackPointFeedback,
  type DraftAnchor,
} from './videoReviewUtils'

export type TimeRange = {
  start: number
  end: number
}

type Props = {
  duration: number
  currentTime: number
  anchor: DraftAnchor | null
  feedback: VideoReviewFeedback[]
  highlightedId: string | null
  hoveredFeedbackId: string | null
  disabled?: boolean
  onSeek: (sec: number, opts?: { autoPlay?: boolean }) => void
  onDoubleClickPoint?: (sec: number) => void
  onSelectRange: (start: number, end: number) => void
  onUpdateAnchor: (anchor: DraftAnchor) => void
  onClearAnchor: () => void
  onHoverFeedback: (id: string | null) => void
  onFeedbackSegmentClick: (fb: VideoReviewFeedback, segment: VideoReviewSegment) => void
}

type DragMode =
  | {
      kind: 'track'
      pointerId: number
      startX: number
      startSec: number
      dragged: boolean
    }
  | {
      kind: 'in'
      pointerId: number
      fixedEnd: number
    }
  | {
      kind: 'out'
      pointerId: number
      fixedStart: number
    }
  | {
      kind: 'move'
      pointerId: number
      startX: number
      originSec: number
      origStart: number
      origEnd: number
      dragged: boolean
    }
  | {
      kind: 'move-point'
      pointerId: number
      startX: number
      origStart: number
      dragged: boolean
    }

const DRAG_THRESHOLD_PX = 6
const MIN_RANGE_SEC = 0.2

function toneClass(fb: VideoReviewFeedback): string {
  if (fb.status === 'resolved') return 'is-resolved'
  if (fb.scope === 'long_term_rule') return 'is-rule'
  return 'is-normal'
}

function VideoReviewTimeline({
  duration,
  currentTime,
  anchor,
  feedback,
  highlightedId,
  hoveredFeedbackId,
  disabled = false,
  onSeek,
  onDoubleClickPoint,
  onSelectRange,
  onUpdateAnchor,
  onClearAnchor,
  onHoverFeedback,
  onFeedbackSegmentClick,
}: Props) {
  const trackRef = useRef<HTMLDivElement>(null)
  const dragRef = useRef<DragMode | null>(null)
  const [dragging, setDragging] = useState(false)
  const [previewRange, setPreviewRange] = useState<TimeRange | null>(null)
  const [hoveredEntry, setHoveredEntry] = useState<{
    fb: VideoReviewFeedback
    anchorSec: number
    segmentLabel: string
  } | null>(null)

  const safeDuration = duration > 0 ? duration : 0
  const ticks = useMemo(() => buildRulerTicks(safeDuration), [safeDuration])
  const packed = useMemo(() => packRangeFeedback(feedback, 3), [feedback])
  const points = useMemo(() => unpackPointFeedback(feedback), [feedback])

  const effectiveHighlightId = hoveredFeedbackId ?? highlightedId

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

  const handleHandleInDown = (
    event: ReactPointerEvent<HTMLButtonElement>,
    rangeEnd: number,
  ) => {
    beginDrag(event, {
      kind: 'in',
      pointerId: event.pointerId,
      fixedEnd: rangeEnd,
    })
  }

  const handleHandleOutDown = (
    event: ReactPointerEvent<HTMLButtonElement>,
    rangeStart: number,
  ) => {
    beginDrag(event, {
      kind: 'out',
      pointerId: event.pointerId,
      fixedStart: rangeStart,
    })
  }

  const handleRangeBodyDown = (
    event: ReactPointerEvent<HTMLDivElement>,
    rangeStart: number,
    rangeEnd: number,
  ) => {
    beginDrag(event, {
      kind: 'move',
      pointerId: event.pointerId,
      startX: event.clientX,
      originSec: clientXToSec(event.clientX),
      origStart: rangeStart,
      origEnd: rangeEnd,
      dragged: false,
    })
  }

  const handlePointDown = (
    event: ReactPointerEvent<HTMLButtonElement>,
    pointSec: number,
  ) => {
    beginDrag(event, {
      kind: 'move-point',
      pointerId: event.pointerId,
      startX: event.clientX,
      origStart: pointSec,
      dragged: false,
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
      const lo = roundTenth(Math.min(active.startSec, sec))
      const hi = roundTenth(Math.max(active.startSec, sec))
      if (hi - lo >= MIN_RANGE_SEC) {
        setPreviewRange({ start: lo, end: hi })
      }
      onSeek(sec)
      return
    }

    if (active.kind === 'in') {
      const clampedStart = clampTime(Math.min(sec, active.fixedEnd - MIN_RANGE_SEC), safeDuration)
      onUpdateAnchor({ kind: 'range', start: clampedStart, end: roundTenth(active.fixedEnd) })
      onSeek(clampedStart)
      return
    }

    if (active.kind === 'out') {
      const clampedEnd = clampTime(Math.max(sec, active.fixedStart + MIN_RANGE_SEC), safeDuration)
      onUpdateAnchor({ kind: 'range', start: roundTenth(active.fixedStart), end: clampedEnd })
      onSeek(clampedEnd)
      return
    }

    if (active.kind === 'move') {
      const dx = Math.abs(event.clientX - active.startX)
      if (!active.dragged && dx < DRAG_THRESHOLD_PX) return
      active.dragged = true
      const span = Math.max(MIN_RANGE_SEC, active.origEnd - active.origStart)
      const delta = sec - active.originSec
      let nextStart = active.origStart + delta
      if (nextStart < 0) nextStart = 0
      if (nextStart + span > safeDuration) nextStart = Math.max(0, safeDuration - span)
      const roundedStart = roundTenth(nextStart)
      const roundedEnd = clampTime(roundedStart + span, safeDuration)
      onUpdateAnchor({ kind: 'range', start: roundedStart, end: roundedEnd })
      onSeek(roundedStart)
      return
    }

    if (active.kind === 'move-point') {
      const dx = Math.abs(event.clientX - active.startX)
      if (!active.dragged && dx < DRAG_THRESHOLD_PX) return
      active.dragged = true
      onUpdateAnchor({ kind: 'point', start: sec, end: null })
      onSeek(sec)
    }
  }

  const finishDrag = (event: ReactPointerEvent<HTMLDivElement>) => {
    const active = dragRef.current
    if (!active || active.pointerId !== event.pointerId) return
    dragRef.current = null
    setDragging(false)
    const pendingPreview = previewRange
    setPreviewRange(null)
    try {
      if (trackRef.current?.hasPointerCapture(active.pointerId)) {
        trackRef.current.releasePointerCapture(active.pointerId)
      }
    } catch {
      // Ignore release errors.
    }

    if (active.kind === 'track') {
      if (active.dragged) {
        if (pendingPreview && pendingPreview.end - pendingPreview.start >= MIN_RANGE_SEC) {
          onSelectRange(pendingPreview.start, pendingPreview.end)
        } else {
          const sec = clientXToSec(event.clientX)
          const lo = roundTenth(Math.min(active.startSec, sec))
          const hi = roundTenth(Math.max(active.startSec, sec))
          if (hi - lo >= MIN_RANGE_SEC) {
            onSelectRange(lo, hi)
          }
        }
      } else {
        onSeek(clientXToSec(event.clientX))
      }
      return
    }

    if (active.kind === 'move' && !active.dragged) {
      onSeek(clientXToSec(event.clientX))
      return
    }

    if (active.kind === 'move-point' && !active.dragged) {
      onSeek(active.origStart)
    }
  }

  const handleTrackDoubleClick = (event: ReactMouseEvent<HTMLDivElement>) => {
    if (disabled || safeDuration <= 0 || !onDoubleClickPoint) return
    const sec = clientXToSec(event.clientX)
    onDoubleClickPoint(sec)
  }

  const playheadPct = pct(currentTime)

  const tooltipLeftPct = useMemo(() => {
    if (!hoveredEntry || safeDuration <= 0) return 50
    return Math.min(84, Math.max(16, (hoveredEntry.anchorSec / safeDuration) * 100))
  }, [hoveredEntry, safeDuration])

  const annotationHeight = packed.laneCount > 1 ? 8 + packed.laneCount * 9 : 22

  return (
    <div className={`vrt-wrap${dragging ? ' is-dragging' : ''}${disabled ? ' is-disabled' : ''}`}>
      {anchor ? (
        <div className="vrt-range-strip">
          <div className="vrt-range-bubble">
            <span>
              {anchor.kind === 'range'
                ? `已选区间 ${formatTimeRange(anchor.start, anchor.end)} · ${roundTenth(
                    anchor.end - anchor.start,
                  ).toFixed(1)}s`
                : `已标时间点 ${formatTime(anchor.start)}`}
            </span>
            <button
              type="button"
              className="vrt-range-clear"
              aria-label="清除时间锚点，切回全篇"
              title="切回全篇"
              onClick={(event) => {
                event.stopPropagation()
                onClearAnchor()
              }}
            >
              ×
            </button>
          </div>
        </div>
      ) : null}

      {hoveredEntry && !dragging ? (
        <div
          className="vrt-tooltip"
          style={{ left: `calc(14px + (100% - 28px) * ${tooltipLeftPct / 100})` }}
        >
          <div className="vrt-tooltip-head">
            <span className="vrt-tooltip-time">{hoveredEntry.segmentLabel}</span>
            <span className="vrt-tooltip-author">{hoveredEntry.fb.author_name}</span>
          </div>
          <p className="vrt-tooltip-body">{hoveredEntry.fb.comment}</p>
        </div>
      ) : null}

      <div className="vrt-surface-outer">
        <div
          ref={trackRef}
          className="vrt-surface"
          role="slider"
          tabIndex={0}
          aria-label="视频时间轴轨道（单击跳转，双击标当前秒，按住拖拽选区间）"
          aria-valuemin={0}
          aria-valuemax={Math.round(safeDuration)}
          aria-valuenow={Math.round(currentTime)}
          onPointerDown={handleTrackPointerDown}
          onPointerMove={handlePointerMove}
          onPointerUp={finishDrag}
          onPointerCancel={finishDrag}
          onDoubleClick={handleTrackDoubleClick}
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

            {safeDuration > 0 && anchor?.kind === 'range' ? (
              <div
                className="vrt-selection is-active"
                style={{
                  left: `${pct(anchor.start)}%`,
                  width: `${Math.max(1.2, pct(anchor.end) - pct(anchor.start))}%`,
                }}
                onPointerDown={(event) => handleRangeBodyDown(event, anchor.start, anchor.end)}
              >
                <button
                  type="button"
                  className="vrt-handle is-in"
                  aria-label={`调整区间起点 ${formatTime(anchor.start)}`}
                  onPointerDown={(event) => handleHandleInDown(event, anchor.end)}
                  onDoubleClick={(event) => event.stopPropagation()}
                >
                  <span aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="vrt-handle is-out"
                  aria-label={`调整区间终点 ${formatTime(anchor.end)}`}
                  onPointerDown={(event) => handleHandleOutDown(event, anchor.start)}
                  onDoubleClick={(event) => event.stopPropagation()}
                >
                  <span aria-hidden="true" />
                </button>
                <button
                  type="button"
                  className="vrt-seg-remove"
                  aria-label={`移除区间 ${formatTimeRange(anchor.start, anchor.end)}`}
                  onPointerDown={(event) => event.stopPropagation()}
                  onDoubleClick={(event) => event.stopPropagation()}
                  onClick={(event) => {
                    event.stopPropagation()
                    onClearAnchor()
                  }}
                >
                  ×
                </button>
              </div>
            ) : null}

            {safeDuration > 0 && anchor?.kind === 'point' ? (
              <button
                type="button"
                className="vrt-draft-point is-active"
                style={{ left: `${pct(anchor.start)}%` }}
                aria-label={`已选时间点 ${formatTime(anchor.start)}`}
                onPointerDown={(event) => handlePointDown(event, anchor.start)}
              >
                <span className="vrt-draft-point-pin" aria-hidden="true" />
                <span
                  className="vrt-draft-point-x"
                  role="button"
                  tabIndex={-1}
                  aria-label={`移除时间点 ${formatTime(anchor.start)}`}
                  onPointerDown={(event) => event.stopPropagation()}
                  onDoubleClick={(event) => event.stopPropagation()}
                  onClick={(event) => {
                    event.stopPropagation()
                    onClearAnchor()
                  }}
                >
                  ×
                </span>
              </button>
            ) : null}

            {previewRange && safeDuration > 0 ? (
              <div
                className="vrt-selection is-preview"
                style={{
                  left: `${pct(previewRange.start)}%`,
                  width: `${Math.max(1.2, pct(previewRange.end) - pct(previewRange.start))}%`,
                }}
                aria-hidden="true"
              />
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
                  const isLinked = effectiveHighlightId === fb.id
                  return (
                    <button
                      key={`${fb.id}-r-${entry.segmentIndex}`}
                      type="button"
                      className={`vrt-bar ${toneClass(fb)}${isLinked ? ' is-selected' : ''}`}
                      style={{
                        left: `${left}%`,
                        width: `${Math.min(100 - left, width)}%`,
                        top: `${4 + entry.lane * 9}px`,
                      }}
                      aria-label={`区间意见 ${formatTimeRange(entry.start, entry.end)} ${fb.comment}`}
                      onPointerDown={(event) => event.stopPropagation()}
                      onDoubleClick={(event) => event.stopPropagation()}
                      onMouseEnter={() => {
                        onHoverFeedback(fb.id)
                        setHoveredEntry({
                          fb,
                          anchorSec: (entry.start + entry.end) / 2,
                          segmentLabel: formatTimeRange(entry.start, entry.end),
                        })
                      }}
                      onMouseLeave={() => {
                        onHoverFeedback(null)
                        setHoveredEntry((prev) => (prev?.fb.id === fb.id ? null : prev))
                      }}
                      onClick={(event) => {
                        event.stopPropagation()
                        onFeedbackSegmentClick(fb, entry.segment)
                      }}
                    />
                  )
                })
              : null}

            {safeDuration > 0
              ? points.map((entry) => {
                  const fb = entry.feedback
                  const left = pct(entry.sec)
                  const isLinked = effectiveHighlightId === fb.id
                  return (
                    <button
                      key={`${fb.id}-p-${entry.segmentIndex}`}
                      type="button"
                      className={`vrt-dot ${toneClass(fb)}${isLinked ? ' is-selected' : ''}`}
                      style={{ left: `${left}%` }}
                      aria-label={`意见 ${formatTime(entry.sec)} ${fb.comment}`}
                      onPointerDown={(event) => event.stopPropagation()}
                      onDoubleClick={(event) => event.stopPropagation()}
                      onMouseEnter={() => {
                        onHoverFeedback(fb.id)
                        setHoveredEntry({
                          fb,
                          anchorSec: entry.sec,
                          segmentLabel: formatTime(entry.sec),
                        })
                      }}
                      onMouseLeave={() => {
                        onHoverFeedback(null)
                        setHoveredEntry((prev) => (prev?.fb.id === fb.id ? null : prev))
                      }}
                      onClick={(event) => {
                        event.stopPropagation()
                        onFeedbackSegmentClick(fb, { start_sec: entry.sec, end_sec: null })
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

export default memo(VideoReviewTimeline)
