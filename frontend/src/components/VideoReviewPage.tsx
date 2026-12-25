import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  ApiError,
  createVideoReviewFeedback,
  deleteVideoReviewFeedback,
  listVideoReviewVideos,
  updateVideoReviewFeedback,
} from '../api'
import type {
  VideoReviewFeedback,
  VideoReviewFlatItem,
  VideoReviewScope,
  VideoReviewSegment,
  VideoReviewVersion,
  VideoReviewViewer,
} from '../types'
import ConfirmDialog from './ConfirmDialog'
import VideoReviewTimeline, { type TimeRange } from './VideoReviewTimeline'
import {
  appendDraftPoint,
  clampTime,
  compareFeedbackOrder,
  findAvailableRangeAt,
  formatTime,
  formatTimeRange,
  formatTimeRangeCompact,
  getFeedbackSegments,
  isOverallFeedback,
  isRangeSegment,
  MAX_FEEDBACK_SEGMENTS,
  normalizeFeedbackSegmentsPayload,
  resolvePendingMediaAction,
  roundTenth,
  sortDraftSegments,
  type DraftSegment,
  type PendingMediaAction,
} from './videoReviewUtils'
import './VideoReviewPage.css'

type Props = {
  merchantId: string
  onOpenMenu?: () => void
}

type FeedbackFilter = 'all' | 'open'

const AUTHOR_STORAGE_KEY = 'social-media:video-review:author'
const PLAYBACK_RATES = [0.5, 1, 1.5] as const
const CATEGORY_TAGS = [
  '字幕/配色',
  '运镜/节奏',
  '画面/选片',
  '人脸/合规',
  '文案/事实',
  'BGM/声音',
  '亮点保留',
]

function formatError(reason: unknown): string {
  if (reason instanceof ApiError) return reason.message
  if (reason instanceof Error) return reason.message
  return '操作失败，请稍后重试'
}

function formatDurationShort(seconds: number): string {
  const safe = Math.max(0, seconds)
  if (safe < 60) return `${roundTenth(safe).toFixed(1)}s`
  return formatTime(safe)
}

function formatCompactOptionLabel(item: VideoReviewFlatItem, durationSec: number): string {
  const parts: string[] = [item.title]
  if (item.platform) parts.push(item.platform)
  if (durationSec > 0) parts.push(formatDurationShort(durationSec))
  return parts.join(' · ')
}

function readQueryParam(key: string): string {
  return new URLSearchParams(window.location.search).get(key)?.trim() ?? ''
}

function syncUrlItem(itemId: string) {
  const url = new URL(window.location.href)
  url.searchParams.set('view', 'video-review')
  url.searchParams.delete('batch')
  if (itemId) url.searchParams.set('item', itemId)
  else url.searchParams.delete('item')
  window.history.replaceState({}, '', url)
}

function isEditableElement(target: EventTarget | null): boolean {
  if (!(target instanceof HTMLElement)) return false
  const tag = target.tagName
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || target.isContentEditable
}

function MenuIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.5 5.5h13M3.5 10h13M3.5 14.5h13" />
    </svg>
  )
}

function ChevronLeftIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M12.5 5L7.5 10l5 5" />
    </svg>
  )
}

function ChevronRightIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M7.5 5l5 5-5 5" />
    </svg>
  )
}

function PlayIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path className="is-fill" d="M6 4.2l10 5.8-10 5.8V4.2z" />
    </svg>
  )
}

function PauseIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect className="is-fill" x="5.2" y="4" width="3.4" height="12" rx="1" />
      <rect className="is-fill" x="11.4" y="4" width="3.4" height="12" rx="1" />
    </svg>
  )
}

function VolumeOnIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M4 8h3l4-3.2v10.4L7 12H4z" />
      <path d="M13.5 7.5a3.5 3.5 0 010 5M15.6 5.5a6.5 6.5 0 010 9" />
    </svg>
  )
}

function VolumeOffIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M4 8h3l4-3.2v10.4L7 12H4z" />
      <path d="M13.5 8l4 4M17.5 8l-4 4" />
    </svg>
  )
}

function FullscreenIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.5 7.5v-4h4M12.5 3.5h4v4M16.5 12.5v4h-4M7.5 16.5h-4v-4" />
    </svg>
  )
}

function RangeIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M6.5 5H4.2v10h2.3M13.5 5h2.3v10h-2.3M6.5 10h7" />
    </svg>
  )
}

function LoopIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M14.5 6.5H7.2a3.2 3.2 0 000 6.4h1.2M5.5 13.5h7.3a3.2 3.2 0 000-6.4h-1.2" />
      <path d="M12.5 4.5l2 2-2 2M7.5 15.5l-2-2 2-2" />
    </svg>
  )
}

function SendIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.2 10l13.6-6.2-3.4 12.4-3.3-4.6L3.2 10z" />
    </svg>
  )
}

function CheckIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M4.5 10.5l3.7 3.7 7.3-7.7" />
    </svg>
  )
}

function TrashIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M4.5 6h11M8 6V4.2h4V6M6.2 6l.8 9.8h6l.8-9.8" />
    </svg>
  )
}

function PinIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M12.2 3.6l4.2 4.2-2.2 2.2-1.8-.3-3.2 3.2.5 1.8-1.4 1.4-2.8-2.8-2.4 2.4M6.7 13.3l-2.8-2.8 1.4-1.4 1.8.5 3.2-3.2-.3-1.8 2.2-1" />
    </svg>
  )
}

function PanelLeftIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect x="3" y="4" width="14" height="12" rx="2" />
      <path d="M7.8 4v12" />
    </svg>
  )
}

function itemKey(item: Pick<VideoReviewFlatItem, 'batch_id' | 'item_id'>): string {
  return `${item.batch_id}::${item.item_id}`
}

export default function VideoReviewPage({ merchantId, onOpenMenu }: Props) {
  const [items, setItems] = useState<VideoReviewFlatItem[]>([])
  const [allFeedback, setAllFeedback] = useState<VideoReviewFeedback[]>([])
  const [viewer, setViewer] = useState<VideoReviewViewer>({
    authenticated: false,
    user_id: 'anonymous',
    user_name: '',
    login_url: 'https://am.connexup-uat.net/',
  })
  const [activeKey, setActiveKey] = useState('')
  const [activeVersionId, setActiveVersionId] = useState('')

  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const [railCollapsed, setRailCollapsed] = useState(false)
  const [feedbackFilter, setFeedbackFilter] = useState<FeedbackFilter>('all')

  // Player state
  const stageRef = useRef<HTMLDivElement>(null)
  const videoRef = useRef<HTMLVideoElement>(null)
  const commentRef = useRef<HTMLTextAreaElement>(null)
  const pendingMediaActionRef = useRef<PendingMediaAction | null>(null)
  const [isPlaying, setIsPlaying] = useState(false)
  const [isMuted, setIsMuted] = useState(false)
  const [playbackRate, setPlaybackRate] = useState<(typeof PLAYBACK_RATES)[number]>(1)
  const [currentTime, setCurrentTime] = useState(0)
  const [mediaDuration, setMediaDuration] = useState(0)
  const [pulseState, setPulseState] = useState<'play' | 'pause' | null>(null)
  const pulseTimerRef = useRef<number | null>(null)

  // Timeline selection & highlighting
  const segmentSeqRef = useRef(0)
  const [draftSegments, setDraftSegments] = useState<DraftSegment[]>([])
  const [activeSegmentId, setActiveSegmentId] = useState<string | null>(null)
  const [previewLoopRange, setPreviewLoopRange] = useState<TimeRange | null>(null)
  const [loopRange, setLoopRange] = useState(false)
  const [highlightedId, setHighlightedId] = useState<string | null>(null)
  const [hoveredFeedbackId, setHoveredFeedbackId] = useState<string | null>(null)

  const nextSegmentId = useCallback(() => {
    segmentSeqRef.current += 1
    return `seg_${Date.now().toString(36)}_${segmentSeqRef.current}`
  }, [])

  const activeDraftSegment = useMemo(
    () => draftSegments.find((seg) => seg.id === activeSegmentId) ?? draftSegments[0] ?? null,
    [draftSegments, activeSegmentId],
  )

  const activeLoopRange: TimeRange | null = useMemo(() => {
    if (activeDraftSegment && activeDraftSegment.end != null && activeDraftSegment.end > activeDraftSegment.start) {
      return { start: activeDraftSegment.start, end: activeDraftSegment.end }
    }
    return previewLoopRange
  }, [activeDraftSegment, previewLoopRange])

  // Composer state
  const [guestName, setGuestName] = useState(() => {
    try {
      return window.localStorage.getItem(AUTHOR_STORAGE_KEY) ?? ''
    } catch {
      return ''
    }
  })
  const [identityOpen, setIdentityOpen] = useState(false)
  const identityRef = useRef<HTMLDivElement>(null)
  const [tagsExpanded, setTagsExpanded] = useState(false)
  const [selectedTags, setSelectedTags] = useState<string[]>([])
  const [scope, setScope] = useState<VideoReviewScope>('this_video')
  const [comment, setComment] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [busyFeedbackId, setBusyFeedbackId] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<VideoReviewFeedback | null>(null)

  const showToast = useCallback((message: string) => {
    setToast(message)
  }, [])

  useEffect(() => {
    if (!toast) return
    const timer = window.setTimeout(() => setToast(null), 2400)
    return () => window.clearTimeout(timer)
  }, [toast])

  useEffect(() => {
    try {
      if (guestName.trim()) {
        window.localStorage.setItem(AUTHOR_STORAGE_KEY, guestName.trim())
      }
    } catch {
      // Ignore storage errors in private mode.
    }
  }, [guestName])

  useEffect(() => {
    const handleOutside = (event: MouseEvent) => {
      if (identityOpen && identityRef.current && !identityRef.current.contains(event.target as Node)) {
        setIdentityOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutside)
    return () => document.removeEventListener('mousedown', handleOutside)
  }, [identityOpen])

  useEffect(() => {
    if (!activeLoopRange) setLoopRange(false)
  }, [activeLoopRange])

  useEffect(() => {
    const el = videoRef.current
    if (el) el.playbackRate = playbackRate
  }, [playbackRate])

  const loadVideos = useCallback(
    async (opts?: { preserveKey?: string; preserveVersionId?: string; initial?: boolean }) => {
      if (opts?.initial) {
        pendingMediaActionRef.current = null
        setLoading(true)
      }
      try {
        const data = await listVideoReviewVideos()
        setItems(data.items)
        setAllFeedback(data.feedback)
        if (data.viewer) setViewer(data.viewer)
        setError(null)

        let matched: VideoReviewFlatItem | null = null
        if (opts?.preserveKey) {
          matched = data.items.find((row) => itemKey(row) === opts.preserveKey) ?? null
        }
        if (!matched) {
          const requestedItem = readQueryParam('item')
          const requestedBatch = readQueryParam('batch')
          if (requestedItem) {
            matched = data.items.find((row) => row.item_id === requestedItem) ?? null
          }
          if (!matched && requestedBatch) {
            // Backward compatibility for legacy ?batch=<slug> links: jump to first video of that batch.
            const normalized = requestedBatch.toLowerCase()
            matched =
              data.items.find(
                (row) => row.batch_slug.toLowerCase() === normalized || row.batch_id === requestedBatch,
              ) ?? null
          }
        }
        if (!matched) {
          matched = data.items[0] ?? null
        }

        if (matched) {
          const nextKey = itemKey(matched)
          setActiveKey(nextKey)
          const preservedVer = opts?.preserveVersionId
            ? matched.versions.find((v) => v.id === opts.preserveVersionId)
            : null
          const nextVer =
            preservedVer ??
            matched.versions.find((v) => v.id === matched.current_version_id) ??
            matched.versions[0] ??
            null
          setActiveVersionId(nextVer?.id ?? '')
          syncUrlItem(matched.item_id)
        } else {
          setActiveKey('')
          setActiveVersionId('')
        }
      } catch (reason) {
        setError(formatError(reason))
      } finally {
        if (opts?.initial) setLoading(false)
      }
    },
    [],
  )

  useEffect(() => {
    void loadVideos({ initial: true })
  }, [loadVideos, merchantId])

  const activeItem: VideoReviewFlatItem | null = useMemo(() => {
    if (items.length === 0) return null
    return items.find((item) => itemKey(item) === activeKey) ?? items[0] ?? null
  }, [items, activeKey])

  const activeItemIndex = useMemo(() => {
    if (!activeItem) return -1
    const key = itemKey(activeItem)
    return items.findIndex((item) => itemKey(item) === key)
  }, [items, activeItem])

  const sortedVersions = useMemo(() => {
    if (!activeItem) return []
    return [...activeItem.versions].sort((a, b) => a.version - b.version)
  }, [activeItem])

  const activeVersion: VideoReviewVersion | null = useMemo(() => {
    if (!activeItem) return null
    return (
      activeItem.versions.find((ver) => ver.id === activeVersionId) ??
      activeItem.versions.find((ver) => ver.id === activeItem.current_version_id) ??
      activeItem.versions[0] ??
      null
    )
  }, [activeItem, activeVersionId])

  const effectiveDuration = useMemo(() => {
    if (mediaDuration > 0) return mediaDuration
    return activeVersion?.duration_sec ?? 0
  }, [mediaDuration, activeVersion])

  const itemFeedback = useMemo(() => {
    if (!activeItem) return []
    return allFeedback
      .filter((fb) => fb.batch_id === activeItem.batch_id && fb.item_id === activeItem.item_id)
      .sort(compareFeedbackOrder)
  }, [allFeedback, activeItem])

  const openFeedbackCount = useMemo(
    () => itemFeedback.filter((fb) => fb.status === 'open').length,
    [itemFeedback],
  )

  const filteredFeedback = useMemo(() => {
    if (feedbackFilter === 'open') {
      return itemFeedback.filter((fb) => fb.status === 'open')
    }
    return itemFeedback
  }, [itemFeedback, feedbackFilter])

  const playbackUrl = useMemo(() => {
    if (!activeVersion) return ''
    return `/api/merchants/${encodeURIComponent(merchantId)}/video-review/versions/${encodeURIComponent(activeVersion.id)}/media`
  }, [activeVersion, merchantId])

  const seekTo = useCallback(
    (seconds: number, opts?: { autoPlay?: boolean }) => {
      const clamped = effectiveDuration > 0 ? clampTime(seconds, effectiveDuration) : roundTenth(seconds)
      const el = videoRef.current
      if (el) {
        const target = el.duration > 0 ? Math.min(clamped, Math.max(0, el.duration - 0.02)) : clamped
        el.currentTime = target
        setCurrentTime(target)
        if (opts?.autoPlay) {
          void el.play().catch(() => undefined)
        }
      } else {
        setCurrentTime(clamped)
      }
    },
    [effectiveDuration],
  )

  const triggerPulse = useCallback((state: 'play' | 'pause') => {
    if (pulseTimerRef.current) window.clearTimeout(pulseTimerRef.current)
    setPulseState(state)
    pulseTimerRef.current = window.setTimeout(() => setPulseState(null), 520)
  }, [])

  const togglePlay = useCallback(() => {
    const el = videoRef.current
    if (!el || !playbackUrl) return
    pendingMediaActionRef.current = null
    if (el.paused) {
      if (
        activeLoopRange &&
        loopRange &&
        (el.currentTime < activeLoopRange.start || el.currentTime >= activeLoopRange.end)
      ) {
        el.currentTime = activeLoopRange.start
      }
      void el.play().catch(() => undefined)
      triggerPulse('play')
    } else {
      el.pause()
      triggerPulse('pause')
    }
  }, [playbackUrl, activeLoopRange, loopRange, triggerPulse])

  // Keyboard shortcuts: Space = play/pause, Left/Right = ±0.5s
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (confirmDelete) return
      if (isEditableElement(event.target)) return
      if (event.code === 'Space') {
        event.preventDefault()
        togglePlay()
      } else if (event.key === 'ArrowLeft') {
        event.preventDefault()
        const next = Math.max(0, currentTime - 0.5)
        seekTo(next)
      } else if (event.key === 'ArrowRight') {
        event.preventDefault()
        const next = effectiveDuration > 0 ? Math.min(effectiveDuration, currentTime + 0.5) : currentTime + 0.5
        seekTo(next)
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [confirmDelete, togglePlay, currentTime, effectiveDuration, seekTo])

  const resetPlayerForSwitch = (nextDuration = 0) => {
    setIsPlaying(false)
    setCurrentTime(0)
    setDraftSegments([])
    setActiveSegmentId(null)
    setPreviewLoopRange(null)
    setLoopRange(false)
    setHighlightedId(null)
    setHoveredFeedbackId(null)
    setMediaDuration(nextDuration)
  }

  const handleSelectItem = (item: VideoReviewFlatItem) => {
    const key = itemKey(item)
    if (key === activeKey) {
      const el = videoRef.current
      if (el && el.paused && playbackUrl) {
        pendingMediaActionRef.current = null
        const playPromise = el.play()
        if (playPromise && typeof playPromise.then === 'function') {
          playPromise
            .then(() => {
              if (videoRef.current === el && !el.paused) {
                setIsPlaying(true)
              }
            })
            .catch(() => {
              if (videoRef.current === el) {
                setIsPlaying(false)
              }
            })
        }
      }
      return
    }
    const nextVer =
      item.versions.find((v) => v.id === item.current_version_id) ?? item.versions[0] ?? null
    pendingMediaActionRef.current = nextVer ? { kind: 'autoplay' } : null
    setActiveKey(key)
    setActiveVersionId(nextVer?.id ?? '')
    resetPlayerForSwitch(nextVer?.duration_sec ?? 0)
    syncUrlItem(item.item_id)
  }

  const handleStepItem = (delta: number) => {
    if (items.length === 0) return
    const total = items.length
    const base = activeItemIndex >= 0 ? activeItemIndex : 0
    const nextIndex = (base + delta + total) % total
    handleSelectItem(items[nextIndex])
  }

  const handleSwitchVersion = (version: VideoReviewVersion) => {
    if (version.id === activeVersion?.id) return
    const el = videoRef.current
    pendingMediaActionRef.current = el
      ? {
          kind: 'restore_version',
          time: Number.isFinite(el.currentTime) ? el.currentTime : 0,
          resume: !el.paused,
        }
      : null
    setActiveVersionId(version.id)
  }

  const consumePendingMediaAction = useCallback(
    (el: HTMLVideoElement | null) => {
      if (!el) return
      const pending = pendingMediaActionRef.current
      if (!pending) return
      pendingMediaActionRef.current = null
      el.playbackRate = playbackRate
      el.muted = isMuted
      const { seekTime, shouldPlay } = resolvePendingMediaAction(pending, el.duration)
      if (seekTime != null) {
        el.currentTime = seekTime
        setCurrentTime(seekTime)
      }
      if (shouldPlay) {
        const playPromise = el.play()
        if (playPromise && typeof playPromise.then === 'function') {
          playPromise
            .then(() => {
              if (videoRef.current === el && !el.paused) {
                setIsPlaying(true)
              }
            })
            .catch(() => {
              if (videoRef.current === el) {
                setIsPlaying(false)
              }
            })
        }
      }
    },
    [playbackRate, isMuted],
  )

  const handleLoadedMetadata = () => {
    const el = videoRef.current
    if (!el) return
    el.playbackRate = playbackRate
    el.muted = isMuted
    if (Number.isFinite(el.duration) && el.duration > 0) {
      setMediaDuration(el.duration)
    }
    consumePendingMediaAction(el)
  }

  const handleTimeUpdate = (event: React.SyntheticEvent<HTMLVideoElement>) => {
    const el = event.currentTarget
    const t = el.currentTime
    if (activeLoopRange && loopRange && !el.paused && t >= activeLoopRange.end) {
      el.currentTime = activeLoopRange.start
      setCurrentTime(activeLoopRange.start)
      return
    }
    setCurrentTime(t)
  }

  const handleAddRange = useCallback(
    (start: number, end: number) => {
      if (effectiveDuration <= 0) return
      const s = clampTime(Math.min(start, end), effectiveDuration)
      const e = clampTime(Math.max(start, end), effectiveDuration)
      if (e <= s) return
      if (draftSegments.length >= MAX_FEEDBACK_SEGMENTS) {
        showToast(`单条意见最多支持 ${MAX_FEEDBACK_SEGMENTS} 个时间段`)
        return
      }
      const id = nextSegmentId()
      setDraftSegments((prev) => sortDraftSegments([...prev, { id, start: s, end: e }]))
      setActiveSegmentId(id)
      setPreviewLoopRange(null)
    },
    [effectiveDuration, draftSegments.length, nextSegmentId, showToast],
  )

  const handleAddRangeAtPlayhead = useCallback(() => {
    if (effectiveDuration <= 0) return
    if (draftSegments.length >= MAX_FEEDBACK_SEGMENTS) {
      showToast(`单条意见最多支持 ${MAX_FEEDBACK_SEGMENTS} 个时间段`)
      return
    }
    const slot = findAvailableRangeAt(currentTime, effectiveDuration, draftSegments, 2.0)
    if (!slot) return
    const id = nextSegmentId()
    setDraftSegments((prev) => sortDraftSegments([...prev, { id, start: slot.start, end: slot.end }]))
    setActiveSegmentId(id)
    setPreviewLoopRange(null)
    seekTo(slot.start)
  }, [effectiveDuration, draftSegments, currentTime, nextSegmentId, showToast, seekTo])

  const markPointAndFocus = useCallback(
    (rawSec: number, opts?: { replaceTransientSec?: number | null }) => {
      if (effectiveDuration <= 0) return
      const result = appendDraftPoint(draftSegments, rawSec, effectiveDuration, nextSegmentId(), {
        replaceTransientSec: opts?.replaceTransientSec ?? null,
      })
      if (result.status === 'limit') {
        showToast(`单条意见最多支持 ${MAX_FEEDBACK_SEGMENTS} 个时间段`)
      } else {
        setDraftSegments(result.segments)
        setActiveSegmentId(result.activeId)
        setPreviewLoopRange(null)
        setLoopRange(false)
        setHighlightedId(null)
        showToast(
          result.status === 'duplicate'
            ? `已包含 ${formatTime(result.sec)}`
            : `已标记 ${formatTime(result.sec)}`,
        )
      }
      commentRef.current?.focus()
    },
    [effectiveDuration, draftSegments, nextSegmentId, showToast],
  )

  const handleStageDoubleClick = useCallback(
    (event: React.MouseEvent<HTMLDivElement>) => {
      if (event.target instanceof HTMLElement && event.target.closest('button')) return
      if (!playbackUrl || effectiveDuration <= 0) return
      pendingMediaActionRef.current = null
      const el = videoRef.current
      if (el && !el.paused) {
        el.pause()
      }
      setIsPlaying(false)
      if (pulseTimerRef.current) {
        window.clearTimeout(pulseTimerRef.current)
        pulseTimerRef.current = null
      }
      setPulseState(null)
      const rawSec = el && Number.isFinite(el.currentTime) ? el.currentTime : currentTime
      markPointAndFocus(rawSec)
    },
    [playbackUrl, effectiveDuration, currentTime, markPointAndFocus],
  )

  const handleTimelineDoubleClick = useCallback(
    (sec: number, opts?: { replaceSec?: number | null }) => {
      if (effectiveDuration <= 0) return
      pendingMediaActionRef.current = null
      const el = videoRef.current
      if (el && !el.paused) {
        el.pause()
      }
      setIsPlaying(false)
      seekTo(sec)
      markPointAndFocus(sec, { replaceTransientSec: opts?.replaceSec ?? null })
    },
    [effectiveDuration, seekTo, markPointAndFocus],
  )

  const handleAddPointAtPlayhead = useCallback(() => {
    if (effectiveDuration <= 0) return
    const result = appendDraftPoint(draftSegments, currentTime, effectiveDuration, nextSegmentId())
    if (result.status === 'duplicate') {
      showToast(`已包含 ${formatTime(result.sec)}`)
      return
    }
    if (result.status === 'limit') {
      showToast(`单条意见最多支持 ${MAX_FEEDBACK_SEGMENTS} 个时间段`)
      return
    }
    setDraftSegments(result.segments)
    setActiveSegmentId(result.activeId)
    setPreviewLoopRange(null)
    setLoopRange(false)
  }, [effectiveDuration, draftSegments, currentTime, nextSegmentId, showToast])

  const handleSelectPointOnTimeline = useCallback(
    (sec: number) => {
      if (effectiveDuration <= 0) return
      const clamped = clampTime(sec, effectiveDuration)
      const id = nextSegmentId()
      setDraftSegments([{ id, start: clamped, end: null }])
      setActiveSegmentId(id)
      setPreviewLoopRange(null)
      setLoopRange(false)
      setHighlightedId(null)
    },
    [effectiveDuration, nextSegmentId],
  )

  const handleUpdateSegment = useCallback(
    (id: string, start: number, end: number | null) => {
      setDraftSegments((prev) =>
        sortDraftSegments(prev.map((seg) => (seg.id === id ? { ...seg, start, end } : seg))),
      )
      setActiveSegmentId(id)
      setPreviewLoopRange(null)
    },
    [],
  )

  const handleActivateSegment = useCallback(
    (id: string, seek = true) => {
      const target = draftSegments.find((seg) => seg.id === id)
      if (!target) return
      setActiveSegmentId(id)
      setPreviewLoopRange(null)
      if (target.end == null) setLoopRange(false)
      if (seek) {
        seekTo(target.start)
      }
    },
    [draftSegments, seekTo],
  )

  const handleRemoveSegment = useCallback(
    (id: string) => {
      setDraftSegments((prev) => {
        const next = prev.filter((seg) => seg.id !== id)
        if (next.length === 0) {
          setActiveSegmentId(null)
          setLoopRange(false)
        } else if (activeSegmentId === id) {
          setActiveSegmentId(next[0].id)
          if (next[0].end == null) setLoopRange(false)
        }
        return next
      })
    },
    [activeSegmentId],
  )

  const handleClearSegments = useCallback(() => {
    setDraftSegments([])
    setActiveSegmentId(null)
    setLoopRange(false)
  }, [])

  const handleFeedbackSegmentClick = (fb: VideoReviewFeedback, segment: VideoReviewSegment) => {
    const start = roundTenth(segment.start_sec)
    if (isRangeSegment(segment)) {
      const end = roundTenth(segment.end_sec ?? segment.start_sec)
      setPreviewLoopRange({ start, end })
      seekTo(start, { autoPlay: true })
    } else {
      setPreviewLoopRange(null)
      setLoopRange(false)
      seekTo(start, { autoPlay: true })
    }
    setHighlightedId(fb.id)
    window.setTimeout(() => {
      const node = document.getElementById(`vr-fb-${fb.id}`)
      node?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
    }, 30)
  }

  const handleToggleMute = () => {
    const next = !isMuted
    setIsMuted(next)
    if (videoRef.current) videoRef.current.muted = next
  }

  const handleCycleRate = () => {
    const idx = PLAYBACK_RATES.indexOf(playbackRate)
    const next = PLAYBACK_RATES[(idx + 1) % PLAYBACK_RATES.length]
    setPlaybackRate(next)
    if (videoRef.current) videoRef.current.playbackRate = next
  }

  const handleFullscreen = () => {
    const container = stageRef.current
    const video = videoRef.current as (HTMLVideoElement & { webkitEnterFullscreen?: () => void }) | null
    if (document.fullscreenElement) {
      void document.exitFullscreen().catch(() => undefined)
      return
    }
    if (container?.requestFullscreen) {
      void container.requestFullscreen().catch(() => {
        video?.webkitEnterFullscreen?.()
      })
    } else {
      video?.webkitEnterFullscreen?.()
    }
  }

  const toggleTag = (tag: string) => {
    setSelectedTags((prev) =>
      prev.includes(tag) ? prev.filter((item) => item !== tag) : [...prev, tag],
    )
  }

  const refreshAfterMutation = async () => {
    await loadVideos({
      preserveKey: activeItem ? itemKey(activeItem) : undefined,
      preserveVersionId: activeVersion?.id,
    })
  }

  const handleSubmitFeedback = async (event?: React.FormEvent) => {
    event?.preventDefault()
    if (!activeItem) return
    const trimmedComment = comment.trim()
    if (!trimmedComment) {
      showToast('请输入修改意见')
      return
    }
    const trimmedGuest = guestName.trim()
    if (!viewer.authenticated && !trimmedGuest) {
      setIdentityOpen(true)
      showToast('请先填写你的昵称，或去 AM 登录')
      return
    }
    const segmentsPayload = normalizeFeedbackSegmentsPayload(draftSegments)
    const firstSeg = segmentsPayload[0] ?? null
    setSubmitting(true)
    try {
      const created = await createVideoReviewFeedback(activeItem.batch_id, activeItem.item_id, {
        version_id: activeVersion?.id,
        timestamp_sec: firstSeg ? firstSeg.start_sec : null,
        end_sec: firstSeg ? firstSeg.end_sec : null,
        segments: segmentsPayload,
        ...(viewer.authenticated ? {} : { author_name: trimmedGuest }),
        category_tags: selectedTags,
        scope,
        comment: trimmedComment,
      })
      setComment('')
      setSelectedTags([])
      setTagsExpanded(false)
      setDraftSegments([])
      setActiveSegmentId(null)
      setPreviewLoopRange(null)
      setLoopRange(false)
      setHighlightedId(created.id)
      showToast(
        segmentsPayload.length === 0
          ? '已添加全篇意见'
          : segmentsPayload.length > 1
            ? `已添加 ${segmentsPayload.length} 处意见`
            : firstSeg?.end_sec != null
              ? '已添加区间意见'
              : '已添加打点意见',
      )
      await refreshAfterMutation()
      window.setTimeout(() => {
        const node = document.getElementById(`vr-fb-${created.id}`)
        node?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      }, 60)
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setSubmitting(false)
    }
  }

  const handleToggleStatus = async (fb: VideoReviewFeedback) => {
    setBusyFeedbackId(fb.id)
    try {
      await updateVideoReviewFeedback(fb.id, {
        status: fb.status === 'resolved' ? 'open' : 'resolved',
      })
      await refreshAfterMutation()
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setBusyFeedbackId(null)
    }
  }

  const handleConfirmDelete = async () => {
    if (!confirmDelete) return
    setBusyFeedbackId(confirmDelete.id)
    try {
      await deleteVideoReviewFeedback(confirmDelete.id)
      if (highlightedId === confirmDelete.id) setHighlightedId(null)
      setConfirmDelete(null)
      showToast('已删除意见')
      await refreshAfterMutation()
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setBusyFeedbackId(null)
    }
  }

  const composerPlaceholder =
    draftSegments.length > 1
      ? `针对已选 ${draftSegments.length} 处写同一条意见，Enter 发送…`
      : activeDraftSegment
        ? `在 ${formatTimeRange(activeDraftSegment.start, activeDraftSegment.end)} 写意见，Enter 发送…`
        : '输入全篇修改意见，Enter 发送（点轨道/拖选可指定时间）…'

  const avatarLetter = viewer.authenticated
    ? (viewer.user_name.trim()[0] ?? '我').toUpperCase()
    : (guestName.trim()[0] ?? '?').toUpperCase()

  if (loading) {
    return (
      <div className="vr-shell">
        <div className="vr-state">正在加载视频审片…</div>
      </div>
    )
  }

  if (error && items.length === 0) {
    return (
      <div className="vr-shell">
        <div className="vr-state is-error">
          <strong>加载失败</strong>
          <p>{error}</p>
          <button type="button" className="vr-btn" onClick={() => void loadVideos({ initial: true })}>
            重试
          </button>
        </div>
      </div>
    )
  }

  if (items.length === 0) {
    return (
      <div className="vr-shell">
        <div className="vr-state">
          <strong>暂无待审视频</strong>
          {onOpenMenu ? (
            <button type="button" className="vr-btn" onClick={onOpenMenu}>
              打开菜单
            </button>
          ) : null}
        </div>
      </div>
    )
  }

  return (
    <section className="vr-shell" aria-label="视频审片工作台">
      {/* Compact 44px switcher bar shown only on tablet / mobile (< 1080px) */}
      <header className="vr-mobile-bar">
        {onOpenMenu ? (
          <button
            type="button"
            className="vr-mobile-icon-btn"
            aria-label="打开导航菜单"
            onClick={onOpenMenu}
          >
            <MenuIcon />
          </button>
        ) : null}

        <div className="vr-item-switcher">
          <button
            type="button"
            className="vr-step-btn"
            aria-label="上一条视频"
            disabled={items.length <= 1}
            onClick={() => handleStepItem(-1)}
          >
            <ChevronLeftIcon />
          </button>
          <select
            className="vr-select is-item"
            aria-label="选择视频"
            value={activeItem ? itemKey(activeItem) : ''}
            onChange={(event) => {
              const found = items.find((i) => itemKey(i) === event.target.value)
              if (found) handleSelectItem(found)
            }}
          >
            {items.map((item) => {
              const isActive = activeItem ? itemKey(item) === itemKey(activeItem) : false
              const latestVer =
                item.versions.find((v) => v.id === item.current_version_id) ??
                item.versions[0] ??
                null
              const dur =
                isActive && effectiveDuration > 0
                  ? effectiveDuration
                  : (latestVer?.duration_sec ?? 0)
              return (
                <option key={itemKey(item)} value={itemKey(item)}>
                  {formatCompactOptionLabel(item, dur)}
                </option>
              )
            })}
          </select>
          <button
            type="button"
            className="vr-step-btn"
            aria-label="下一条视频"
            disabled={items.length <= 1}
            onClick={() => handleStepItem(1)}
          >
            <ChevronRightIcon />
          </button>
        </div>

        {sortedVersions.length >= 2 ? (
          <div className="vr-ver-segmented" role="group" aria-label="版本切换">
            {sortedVersions.map((ver) => (
              <button
                key={ver.id}
                type="button"
                className={ver.id === activeVersion?.id ? 'is-active' : ''}
                onClick={() => handleSwitchVersion(ver)}
              >
                v{ver.version}
              </button>
            ))}
          </div>
        ) : null}
      </header>

      <div className={`vr-main${railCollapsed ? ' is-rail-collapsed' : ''}`}>
        {!railCollapsed ? (
          <aside className="vr-media-rail" aria-label="全部视频">
            <div className="vr-rail-head">
              {onOpenMenu ? (
                <button
                  type="button"
                  className="vr-rail-icon-btn"
                  aria-label="打开导航菜单"
                  title="切换页面或商户"
                  onClick={onOpenMenu}
                >
                  <MenuIcon />
                </button>
              ) : null}
              <span className="vr-rail-title">全部视频</span>
              <span className="vr-rail-count-pill">{items.length}</span>
              <button
                type="button"
                className="vr-rail-icon-btn is-collapse"
                aria-label="收起选片栏"
                title="收起选片栏"
                onClick={() => setRailCollapsed(true)}
              >
                <PanelLeftIcon />
              </button>
            </div>

            <ul className="vr-rail-list" role="list">
              {items.map((item) => {
                const key = itemKey(item)
                const isActive = activeItem ? key === itemKey(activeItem) : false
                const itemVersions = [...item.versions].sort((a, b) => a.version - b.version)
                const latestVer =
                  item.versions.find((v) => v.id === item.current_version_id) ??
                  item.versions[0] ??
                  null
                const displayDuration =
                  isActive && effectiveDuration > 0
                    ? effectiveDuration
                    : (latestVer?.duration_sec ?? 0)
                const openCount = item.open_feedback_count
                const hasOpenRule = (item.open_long_term_rule_count ?? 0) > 0
                const metaParts: string[] = []
                if (item.platform) metaParts.push(item.platform)
                if (displayDuration > 0) metaParts.push(formatDurationShort(displayDuration))
                return (
                  <li key={key}>
                    <div
                      className={`vr-rail-item${isActive ? ' is-active' : ''}`}
                      role="button"
                      tabIndex={0}
                      aria-current={isActive ? 'true' : undefined}
                      onClick={() => {
                        handleSelectItem(item)
                      }}
                      onKeyDown={(event) => {
                        if (event.target !== event.currentTarget) return
                        if (event.key === 'Enter' || event.key === ' ') {
                          event.preventDefault()
                          handleSelectItem(item)
                        }
                      }}
                    >
                      <div className="vr-rail-item-top">
                        <strong className="vr-rail-item-title">{item.title}</strong>
                        {openCount > 0 ? (
                          <span
                            className={`vr-rail-badge-open${hasOpenRule ? ' is-rule' : ''}`}
                          >
                            {openCount} 待改
                          </span>
                        ) : null}
                      </div>
                      {(metaParts.length > 0 || itemVersions.length >= 2) ? (
                        <div className="vr-rail-item-meta">
                          {metaParts.length > 0 ? (
                            <span className="vr-rail-meta-text">{metaParts.join(' · ')}</span>
                          ) : null}
                          {itemVersions.length >= 2 ? (
                            <span className="vr-rail-ver-count">{itemVersions.length}版</span>
                          ) : null}
                        </div>
                      ) : null}
                      {isActive && itemVersions.length >= 2 ? (
                        <div
                          className="vr-rail-versions"
                          role="group"
                          aria-label="切换视频版本"
                          onClick={(event) => event.stopPropagation()}
                        >
                          {itemVersions.map((ver) => (
                            <button
                              key={ver.id}
                              type="button"
                              className={ver.id === activeVersion?.id ? 'is-active' : ''}
                              title={ver.label || ver.change_note || `v${ver.version}`}
                              onClick={(event) => {
                                event.stopPropagation()
                                handleSwitchVersion(ver)
                              }}
                            >
                              v{ver.version}
                            </button>
                          ))}
                        </div>
                      ) : null}
                    </div>
                  </li>
                )
              })}
            </ul>
          </aside>
        ) : null}

        <div className="vr-cinema" ref={stageRef}>
          <div className="vr-stage" onClick={togglePlay} onDoubleClick={handleStageDoubleClick}>
            {railCollapsed ? (
              <button
                type="button"
                className="vr-stage-rail-expand"
                aria-label="展开选片栏"
                title="展开选片栏"
                onClick={(event) => {
                  event.stopPropagation()
                  setRailCollapsed(false)
                }}
                onDoubleClick={(event) => event.stopPropagation()}
              >
                <PanelLeftIcon />
              </button>
            ) : null}

            {playbackUrl ? (
              <>
                <video
                  key={playbackUrl}
                  ref={videoRef}
                  className="vr-video"
                  src={playbackUrl}
                  playsInline
                  preload="metadata"
                  onLoadedMetadata={handleLoadedMetadata}
                  onLoadedData={() => consumePendingMediaAction(videoRef.current)}
                  onCanPlay={() => consumePendingMediaAction(videoRef.current)}
                  onTimeUpdate={handleTimeUpdate}
                  onPlay={(event) => {
                    if (!event.currentTarget.paused) setIsPlaying(true)
                  }}
                  onPause={() => setIsPlaying(false)}
                  onEnded={() => setIsPlaying(false)}
                  onDurationChange={(event) => {
                    if (Number.isFinite(event.currentTarget.duration)) {
                      setMediaDuration(event.currentTarget.duration)
                    }
                  }}
                />
                {pulseState ? (
                  <span className="vr-stage-pulse" aria-hidden="true">
                    {pulseState === 'play' ? <PlayIcon /> : <PauseIcon />}
                  </span>
                ) : null}
                {!isPlaying && !pulseState ? (
                  <span className="vr-stage-play-hint" aria-hidden="true">
                    <PlayIcon />
                  </span>
                ) : null}
                {activeLoopRange && loopRange ? (
                  <span className="vr-loop-badge">
                    循环 {formatTimeRange(activeLoopRange.start, activeLoopRange.end)}
                  </span>
                ) : null}
              </>
            ) : (
              <div className="vr-no-video">当前版本暂无视频文件</div>
            )}
          </div>

          <div className="vr-controls">
            <div className="vr-controls-left">
              <button
                type="button"
                className="vr-ctrl-btn is-play"
                aria-label={isPlaying ? '暂停' : '播放'}
                onClick={togglePlay}
                disabled={!playbackUrl}
              >
                {isPlaying ? <PauseIcon /> : <PlayIcon />}
              </button>
              <span className="vr-timecode">
                <strong>{formatTime(currentTime)}</strong>
                <span> / {formatTime(effectiveDuration)}</span>
              </span>
              <button
                type="button"
                className={`vr-ctrl-pill${draftSegments.length > 0 ? ' is-active' : ''}`}
                onClick={handleAddRangeAtPlayhead}
                disabled={effectiveDuration <= 0}
                title={
                  draftSegments.length > 0
                    ? '在当前播放头再追加一段 2s 选区'
                    : '在当前播放头开启 2s 区间选择'
                }
              >
                <RangeIcon />
                <span>{draftSegments.length > 0 ? '+ 再选一段' : '选区间'}</span>
              </button>
              {activeLoopRange ? (
                <button
                  type="button"
                  className={`vr-ctrl-pill is-loop${loopRange ? ' is-active' : ''}`}
                  onClick={() => setLoopRange((prev) => !prev)}
                  title={`循环播放 ${formatTimeRange(activeLoopRange.start, activeLoopRange.end)}`}
                >
                  <LoopIcon />
                  <span>循环</span>
                </button>
              ) : null}
            </div>
            <div className="vr-controls-right">
              <button
                type="button"
                className="vr-ctrl-btn"
                aria-label={isMuted ? '取消静音' : '静音'}
                onClick={handleToggleMute}
              >
                {isMuted ? <VolumeOffIcon /> : <VolumeOnIcon />}
              </button>
              <button
                type="button"
                className="vr-ctrl-rate"
                onClick={handleCycleRate}
                title="切换播放速度"
              >
                {playbackRate}×
              </button>
              <button
                type="button"
                className="vr-ctrl-btn"
                aria-label="全屏"
                onClick={handleFullscreen}
              >
                <FullscreenIcon />
              </button>
            </div>
          </div>

          <VideoReviewTimeline
            duration={effectiveDuration}
            currentTime={currentTime}
            segments={draftSegments}
            activeSegmentId={activeSegmentId}
            feedback={itemFeedback}
            highlightedId={highlightedId}
            hoveredFeedbackId={hoveredFeedbackId}
            disabled={effectiveDuration <= 0}
            onSeek={(sec, opts) => seekTo(sec, opts)}
            onSelectPoint={handleSelectPointOnTimeline}
            onDoubleClickPoint={handleTimelineDoubleClick}
            onActivateSegment={handleActivateSegment}
            onAddRange={handleAddRange}
            onUpdateSegment={handleUpdateSegment}
            onRemoveSegment={handleRemoveSegment}
            onClearSegments={handleClearSegments}
            onHoverFeedback={setHoveredFeedbackId}
            onFeedbackSegmentClick={handleFeedbackSegmentClick}
          />
        </div>

        <aside className="vr-sidebar-panel" aria-label="审片意见">
          <div className="vr-panel-head">
            <h2>
              审片意见 <span>{itemFeedback.length}</span>
            </h2>
            <div className="vr-filter-segmented" role="group" aria-label="筛选意见">
              <button
                type="button"
                className={feedbackFilter === 'all' ? 'is-active' : ''}
                onClick={() => setFeedbackFilter('all')}
              >
                全部
              </button>
              <button
                type="button"
                className={feedbackFilter === 'open' ? 'is-active' : ''}
                onClick={() => setFeedbackFilter('open')}
              >
                待处理{openFeedbackCount > 0 ? ` ${openFeedbackCount}` : ''}
              </button>
            </div>
          </div>

          <div className="vr-feedback-scroll">
            {filteredFeedback.length === 0 ? (
              <div className="vr-empty-guide">
                <p className="vr-empty-title">还没有意见</p>
                <ol className="vr-guide-steps">
                  <li><span>1</span>直接写全篇意见，或点轨道/拖选指定时间</li>
                  <li><span>2</span>按 Enter 直接发送</li>
                </ol>
              </div>
            ) : (
              <ul className="vr-fb-list">
                {filteredFeedback.map((fb) => {
                  const overall = isOverallFeedback(fb)
                  const segs = getFeedbackSegments(fb)
                  const isResolved = fb.status === 'resolved'
                  const isRule = fb.scope === 'long_term_rule'
                  const isLinked = highlightedId === fb.id || hoveredFeedbackId === fb.id
                  return (
                    <li
                      key={fb.id}
                      id={`vr-fb-${fb.id}`}
                      className={`vr-fb-card${isResolved ? ' is-resolved' : ''}${
                        isRule ? ' is-rule' : ''
                      }${isLinked ? ' is-highlighted' : ''}`}
                      onMouseEnter={() => setHoveredFeedbackId(fb.id)}
                      onMouseLeave={() =>
                        setHoveredFeedbackId((prev) => (prev === fb.id ? null : prev))
                      }
                    >
                      <div className="vr-fb-row-top">
                        {overall || segs.length === 0 ? (
                          <span className={`vr-fb-overall${isRule ? ' is-rule' : ''}`}>全篇</span>
                        ) : (
                          <div className="vr-fb-tc-group">
                            {segs.map((seg, idx) => {
                              const isSegRange = isRangeSegment(seg)
                              return (
                                <button
                                  key={`${fb.id}-tc-${idx}`}
                                  type="button"
                                  className={`vr-fb-tc${isSegRange ? ' is-range' : ''}${isRule ? ' is-rule' : ''}`}
                                  title={isSegRange ? '跳转并设为可循环预览区间' : '跳转到该时间点'}
                                  onClick={() => handleFeedbackSegmentClick(fb, seg)}
                                >
                                  {isSegRange ? '↔ ' : '● '}
                                  {formatTimeRangeCompact(seg.start_sec, seg.end_sec)}
                                </button>
                              )
                            })}
                          </div>
                        )}
                        <strong className="vr-fb-author">
                          {fb.author_name}
                          {fb.author_is_authenticated ? (
                            <span className="vr-auth-dot" title="已通过 AM 登录认证" />
                          ) : null}
                        </strong>
                        {sortedVersions.length >= 2 ? (
                          <span className="vr-fb-ver">v{fb.version}</span>
                        ) : null}
                        {isRule ? <span className="vr-fb-rule-pill">长期规则</span> : null}
                        <div className="vr-fb-hover-actions">
                          <button
                            type="button"
                            aria-label={isResolved ? '重新打开' : '标记已解决'}
                            title={isResolved ? '重新打开' : '标记已解决'}
                            disabled={busyFeedbackId === fb.id}
                            onClick={() => void handleToggleStatus(fb)}
                          >
                            <CheckIcon />
                          </button>
                          <button
                            type="button"
                            className="is-danger"
                            aria-label="删除意见"
                            title="删除"
                            disabled={busyFeedbackId === fb.id}
                            onClick={() => setConfirmDelete(fb)}
                          >
                            <TrashIcon />
                          </button>
                        </div>
                      </div>
                      <p className="vr-fb-body">{fb.comment}</p>
                      {fb.category_tags.length > 0 ? (
                        <div className="vr-fb-tags">
                          {fb.category_tags.map((tag) => (
                            <span key={tag}>{tag}</span>
                          ))}
                        </div>
                      ) : null}
                    </li>
                  )
                })}
              </ul>
            )}
          </div>

          <form className="vr-composer" onSubmit={(event) => void handleSubmitFeedback(event)}>
            <div className="vr-composer-top">
              <div className="vr-anchor-group">
                {draftSegments.length === 0 ? (
                  <>
                    <span className="vr-anchor-pill is-overall">全篇</span>
                    <button
                      type="button"
                      className="vr-anchor-action"
                      disabled={effectiveDuration <= 0}
                      onClick={handleAddPointAtPlayhead}
                      title="标记当前播放秒数"
                    >
                      + 标记当前秒
                    </button>
                    <button
                      type="button"
                      className="vr-anchor-action"
                      disabled={effectiveDuration <= 0}
                      onClick={handleAddRangeAtPlayhead}
                    >
                      设区间
                    </button>
                  </>
                ) : (
                  <div className="vr-draft-chips" aria-label="已选时间段">
                    {draftSegments.map((seg) => {
                      const isSegRange = seg.end != null && seg.end > seg.start
                      const isActive = seg.id === activeDraftSegment?.id
                      return (
                        <span
                          key={seg.id}
                          className={`vr-draft-chip${isSegRange ? ' is-range' : ''}${
                            isActive ? ' is-active' : ''
                          }`}
                        >
                          <button
                            type="button"
                            className="vr-draft-chip-label"
                            onClick={() => handleActivateSegment(seg.id, true)}
                            title="跳转到该时间段并激活轨道把手"
                          >
                            {isSegRange ? '↔ ' : '● '}
                            {formatTimeRangeCompact(seg.start, seg.end)}
                          </button>
                          <button
                            type="button"
                            className="vr-draft-chip-del"
                            aria-label={`移除 ${formatTimeRangeCompact(seg.start, seg.end)}`}
                            onClick={() => handleRemoveSegment(seg.id)}
                          >
                            ×
                          </button>
                        </span>
                      )
                    })}
                    <button
                      type="button"
                      className="vr-anchor-action is-chip"
                      disabled={effectiveDuration <= 0}
                      onClick={handleAddPointAtPlayhead}
                      title="将当前播放头时刻加入多选"
                    >
                      + 加此秒
                    </button>
                    <button
                      type="button"
                      className="vr-anchor-action is-chip"
                      disabled={effectiveDuration <= 0}
                      onClick={handleAddRangeAtPlayhead}
                      title="在当前播放头再添加一段 2s 选区"
                    >
                      + 加区间
                    </button>
                    <button
                      type="button"
                      className="vr-anchor-action is-chip is-clear"
                      onClick={handleClearSegments}
                    >
                      清空
                    </button>
                  </div>
                )}
              </div>

              <div className="vr-identity-wrap" ref={identityRef}>
                {viewer.authenticated ? (
                  <span className="vr-identity-chip is-authed" title={viewer.email || viewer.user_name}>
                    <span className="vr-avatar">{avatarLetter}</span>
                    <span>{viewer.user_name}</span>
                  </span>
                ) : (
                  <>
                    <button
                      type="button"
                      className="vr-identity-chip is-guest"
                      onClick={() => setIdentityOpen((prev) => !prev)}
                    >
                      <span className="vr-avatar">{avatarLetter}</span>
                      <span>{guestName.trim() || '填昵称'}</span>
                    </button>
                    {identityOpen ? (
                      <div className="vr-identity-popover">
                        <label>
                          <span>临时昵称（自动记住）</span>
                          <input
                            type="text"
                            value={guestName}
                            maxLength={40}
                            autoFocus
                            placeholder="例如：张小花"
                            onChange={(event) => setGuestName(event.target.value)}
                            onKeyDown={(event) => {
                              if (event.key === 'Enter') {
                                event.preventDefault()
                                setIdentityOpen(false)
                              }
                            }}
                          />
                        </label>
                        {viewer.login_url ? (
                          <a href={viewer.login_url} className="vr-am-login-link">
                            去 AM 登录自动识别姓名 →
                          </a>
                        ) : null}
                      </div>
                    ) : null}
                  </>
                )}
              </div>
            </div>

            <div className="vr-composer-input-row">
              <textarea
                ref={commentRef}
                className="vr-composer-textarea"
                rows={2}
                placeholder={composerPlaceholder}
                value={comment}
                maxLength={2000}
                onChange={(event) => setComment(event.target.value)}
                onKeyDown={(event) => {
                  if (event.key === 'Enter' && !event.shiftKey && !event.nativeEvent.isComposing) {
                    event.preventDefault()
                    void handleSubmitFeedback()
                  }
                }}
              />
              <button
                type="submit"
                className="vr-send-btn"
                aria-label="发送意见"
                disabled={submitting || !activeItem || !comment.trim()}
              >
                <SendIcon />
              </button>
            </div>

            <div className="vr-composer-foot">
              <button
                type="button"
                className={`vr-micro-toggle${scope === 'long_term_rule' ? ' is-rule-active' : ''}`}
                onClick={() =>
                  setScope((prev) => (prev === 'long_term_rule' ? 'this_video' : 'long_term_rule'))
                }
              >
                <PinIcon />
                <span>长期规则</span>
              </button>
              <button
                type="button"
                className={`vr-micro-toggle${tagsExpanded || selectedTags.length > 0 ? ' is-tag-active' : ''}`}
                onClick={() => setTagsExpanded((prev) => !prev)}
              >
                <span>
                  + 标签{selectedTags.length > 0 ? ` (${selectedTags.length})` : ''}
                </span>
              </button>
              {!viewer.authenticated && viewer.login_url ? (
                <a href={viewer.login_url} className="vr-foot-login">
                  去 AM 登录
                </a>
              ) : null}
            </div>

            {tagsExpanded ? (
              <div className="vr-tag-drawer">
                {CATEGORY_TAGS.map((tag) => (
                  <button
                    key={tag}
                    type="button"
                    className={`vr-tag-chip${selectedTags.includes(tag) ? ' is-selected' : ''}`}
                    onClick={() => toggleTag(tag)}
                  >
                    {tag}
                  </button>
                ))}
              </div>
            ) : null}
          </form>
        </aside>
      </div>

      {confirmDelete ? (
        <ConfirmDialog
          title="删除审片意见"
          description={
            isOverallFeedback(confirmDelete)
              ? `确定删除 ${confirmDelete.author_name} 的全篇意见？`
              : `确定删除 ${confirmDelete.author_name} 在 ${
                  confirmDelete.timecode_label ||
                  formatTimeRange(confirmDelete.timestamp_sec ?? 0, confirmDelete.end_sec)
                } 的意见？`
          }
          confirmLabel="删除"
          busy={busyFeedbackId === confirmDelete.id}
          onConfirm={() => void handleConfirmDelete()}
          onCancel={() => setConfirmDelete(null)}
        />
      ) : null}

      {toast ? (
        <div className="vr-toast" role="status" aria-live="polite">
          {toast}
        </div>
      ) : null}
    </section>
  )
}
