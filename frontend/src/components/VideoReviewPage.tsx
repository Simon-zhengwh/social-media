import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  ApiError,
  createVideoReviewFeedback,
  deleteVideoReviewFeedback,
  exportVideoReviewBatch,
  exportVideoReviewRules,
  getVideoReviewBatch,
  listVideoReviewBatches,
  updateVideoReviewFeedback,
  uploadVideoReviewVersion,
} from '../api'
import type {
  VideoReviewBatchDetail,
  VideoReviewBatchSummary,
  VideoReviewFeedback,
  VideoReviewItem,
  VideoReviewScope,
  VideoReviewVersion,
  VideoReviewViewer,
} from '../types'
import ConfirmDialog from './ConfirmDialog'
import VideoReviewTimeline, { type TimeRange } from './VideoReviewTimeline'
import {
  clampTime,
  formatTime,
  formatTimeRange,
  isRangeFeedback,
  roundTenth,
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

function readQueryParam(key: string): string {
  return new URLSearchParams(window.location.search).get(key)?.trim() ?? ''
}

function syncUrlParams(batchSlug: string, itemId: string) {
  const url = new URL(window.location.href)
  url.searchParams.set('view', 'video-review')
  if (batchSlug) url.searchParams.set('batch', batchSlug)
  else url.searchParams.delete('batch')
  if (itemId) url.searchParams.set('item', itemId)
  else url.searchParams.delete('item')
  window.history.replaceState({}, '', url)
}

async function copyText(text: string): Promise<boolean> {
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(text)
      return true
    } catch {
      // Fallback below for mobile WebViews / QQ Browser.
    }
  }
  const textarea = document.createElement('textarea')
  textarea.value = text
  textarea.style.position = 'fixed'
  textarea.style.opacity = '0'
  document.body.appendChild(textarea)
  textarea.focus()
  textarea.select()
  try {
    return document.execCommand('copy')
  } catch {
    return false
  } finally {
    document.body.removeChild(textarea)
  }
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

function LinkIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M8.5 11.5l3-3M7 13l-1 1a2.5 2.5 0 01-3.5-3.5l2-2A2.5 2.5 0 018 8.5M13 7l1-1a2.5 2.5 0 013.5 3.5l-2 2A2.5 2.5 0 0112 11.5" />
    </svg>
  )
}

function DownloadIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M10 3.5v9M6.5 9.5L10 13l3.5-3.5M4 15.5h12" />
    </svg>
  )
}

function MoreIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <circle cx="4.5" cy="10" r="1.4" />
      <circle cx="10" cy="10" r="1.4" />
      <circle cx="15.5" cy="10" r="1.4" />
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

export default function VideoReviewPage({ merchantId, onOpenMenu }: Props) {
  const [batches, setBatches] = useState<VideoReviewBatchSummary[]>([])
  const [merchantRuleCount, setMerchantRuleCount] = useState(0)
  const [viewer, setViewer] = useState<VideoReviewViewer>({
    authenticated: false,
    user_id: 'anonymous',
    user_name: '',
    login_url: 'https://am.connexup-uat.net/',
  })
  const [activeBatchSlug, setActiveBatchSlug] = useState(() => readQueryParam('batch'))
  const [batchDetail, setBatchDetail] = useState<VideoReviewBatchDetail | null>(null)
  const [activeItemId, setActiveItemId] = useState(() => readQueryParam('item'))
  const [activeVersionId, setActiveVersionId] = useState('')
  const [useNoBgm, setUseNoBgm] = useState(false)

  const [loadingList, setLoadingList] = useState(true)
  const [loadingBatch, setLoadingBatch] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const [moreOpen, setMoreOpen] = useState(false)
  const moreRef = useRef<HTMLDivElement>(null)
  const [feedbackFilter, setFeedbackFilter] = useState<FeedbackFilter>('all')

  // Player state
  const stageRef = useRef<HTMLDivElement>(null)
  const videoRef = useRef<HTMLVideoElement>(null)
  const commentRef = useRef<HTMLTextAreaElement>(null)
  const pendingSeekRef = useRef<{ time: number; resume: boolean } | null>(null)
  const [isPlaying, setIsPlaying] = useState(false)
  const [isMuted, setIsMuted] = useState(false)
  const [playbackRate, setPlaybackRate] = useState<(typeof PLAYBACK_RATES)[number]>(1)
  const [currentTime, setCurrentTime] = useState(0)
  const [mediaDuration, setMediaDuration] = useState(0)
  const [pulseState, setPulseState] = useState<'play' | 'pause' | null>(null)
  const pulseTimerRef = useRef<number | null>(null)

  // Timeline selection & highlighting
  const [pinnedTime, setPinnedTime] = useState(0)
  const [selectedRange, setSelectedRange] = useState<TimeRange | null>(null)
  const [loopRange, setLoopRange] = useState(false)
  const [highlightedId, setHighlightedId] = useState<string | null>(null)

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

  // Export modal
  const [exportOpen, setExportOpen] = useState(false)
  const [exportMode, setExportMode] = useState<'batch' | 'rules'>('batch')
  const [exportJson, setExportJson] = useState('')
  const [exportLoading, setExportLoading] = useState(false)

  // Upload modal
  const [uploadOpen, setUploadOpen] = useState(false)
  const [uploadItemId, setUploadItemId] = useState('')
  const [uploadFile, setUploadFile] = useState<File | null>(null)
  const [uploadLabel, setUploadLabel] = useState('')
  const [uploadNote, setUploadNote] = useState('')
  const [uploading, setUploading] = useState(false)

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
      if (moreOpen && moreRef.current && !moreRef.current.contains(event.target as Node)) {
        setMoreOpen(false)
      }
      if (identityOpen && identityRef.current && !identityRef.current.contains(event.target as Node)) {
        setIdentityOpen(false)
      }
    }
    document.addEventListener('mousedown', handleOutside)
    return () => document.removeEventListener('mousedown', handleOutside)
  }, [moreOpen, identityOpen])

  useEffect(() => {
    if (!selectedRange) setLoopRange(false)
  }, [selectedRange])

  useEffect(() => {
    const el = videoRef.current
    if (el) el.playbackRate = playbackRate
  }, [playbackRate])

  const loadBatches = useCallback(async (preferredSlug?: string) => {
    setLoadingList(true)
    try {
      const data = await listVideoReviewBatches()
      setBatches(data.items)
      setMerchantRuleCount(data.merchant_long_term_rule_count)
      if (data.viewer) setViewer(data.viewer)
      setError(null)
      const requested = preferredSlug ?? readQueryParam('batch')
      const matched = data.items.find((row) => row.slug === requested || row.id === requested)
      const nextSlug = matched?.slug ?? data.items[0]?.slug ?? ''
      setActiveBatchSlug(nextSlug)
    } catch (reason) {
      setError(formatError(reason))
    } finally {
      setLoadingList(false)
    }
  }, [])

  const loadBatchDetail = useCallback(async (slug: string, preferredItemId?: string) => {
    if (!slug) {
      setBatchDetail(null)
      return
    }
    setLoadingBatch(true)
    try {
      const detail = await getVideoReviewBatch(slug)
      setBatchDetail(detail)
      if (detail.viewer) setViewer(detail.viewer)
      setError(null)
      const targetItemId = preferredItemId ?? readQueryParam('item')
      const matchedItem =
        detail.items.find((row) => row.item_id === targetItemId) ?? detail.items[0] ?? null
      const nextItemId = matchedItem?.item_id ?? ''
      setActiveItemId(nextItemId)
      setUseNoBgm(false)
      if (matchedItem) {
        const latestVer =
          matchedItem.versions.find((v) => v.id === matchedItem.current_version_id) ??
          matchedItem.versions[0] ??
          null
        setActiveVersionId(latestVer?.id ?? '')
      } else {
        setActiveVersionId('')
      }
      syncUrlParams(detail.slug, nextItemId)
    } catch (reason) {
      setError(formatError(reason))
    } finally {
      setLoadingBatch(false)
    }
  }, [])

  useEffect(() => {
    void loadBatches()
  }, [loadBatches, merchantId])

  useEffect(() => {
    if (!activeBatchSlug) return
    void loadBatchDetail(activeBatchSlug)
  }, [activeBatchSlug, loadBatchDetail])

  const activeItem: VideoReviewItem | null = useMemo(() => {
    if (!batchDetail) return null
    return batchDetail.items.find((item) => item.item_id === activeItemId) ?? batchDetail.items[0] ?? null
  }, [batchDetail, activeItemId])

  const activeItemIndex = useMemo(() => {
    if (!batchDetail || !activeItem) return -1
    return batchDetail.items.findIndex((item) => item.item_id === activeItem.item_id)
  }, [batchDetail, activeItem])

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
    if (!batchDetail || !activeItem) return []
    return batchDetail.feedback
      .filter((fb) => fb.item_id === activeItem.item_id)
      .sort((a, b) => a.timestamp_sec - b.timestamp_sec || (a.created_at ?? '').localeCompare(b.created_at ?? ''))
  }, [batchDetail, activeItem])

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
    const base = `/api/merchants/${encodeURIComponent(merchantId)}/video-review/versions/${encodeURIComponent(activeVersion.id)}/media`
    if (useNoBgm && activeVersion.no_bgm_url) return `${base}?variant=no_bgm`
    return base
  }, [activeVersion, merchantId, useNoBgm])

  const seekTo = useCallback(
    (seconds: number, opts?: { autoPlay?: boolean; keepAnchor?: boolean }) => {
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
      if (!opts?.keepAnchor) {
        setPinnedTime(clamped)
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
    if (el.paused) {
      if (selectedRange && loopRange && (el.currentTime < selectedRange.start || el.currentTime >= selectedRange.end)) {
        el.currentTime = selectedRange.start
      }
      void el.play().catch(() => undefined)
      triggerPulse('play')
    } else {
      el.pause()
      triggerPulse('pause')
    }
  }, [playbackUrl, selectedRange, loopRange, triggerPulse])

  // Keyboard shortcuts: Space = play/pause, Left/Right = ±0.5s
  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (exportOpen || uploadOpen || confirmDelete) return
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
  }, [exportOpen, uploadOpen, confirmDelete, togglePlay, currentTime, effectiveDuration, seekTo])

  const resetPlayerForSwitch = (nextDuration = 0) => {
    setIsPlaying(false)
    setCurrentTime(0)
    setPinnedTime(0)
    setSelectedRange(null)
    setLoopRange(false)
    setHighlightedId(null)
    setMediaDuration(nextDuration)
  }

  const handleSelectBatch = (slug: string) => {
    if (slug === activeBatchSlug) return
    setActiveItemId('')
    setActiveVersionId('')
    resetPlayerForSwitch(0)
    setActiveBatchSlug(slug)
    syncUrlParams(slug, '')
  }

  const handleSelectItem = (item: VideoReviewItem) => {
    setActiveItemId(item.item_id)
    setUseNoBgm(false)
    const nextVer =
      item.versions.find((v) => v.id === item.current_version_id) ?? item.versions[0] ?? null
    setActiveVersionId(nextVer?.id ?? '')
    resetPlayerForSwitch(nextVer?.duration_sec ?? 0)
    if (batchDetail) syncUrlParams(batchDetail.slug, item.item_id)
  }

  const handleStepItem = (delta: number) => {
    if (!batchDetail || batchDetail.items.length === 0) return
    const total = batchDetail.items.length
    const nextIndex = (activeItemIndex + delta + total) % total
    handleSelectItem(batchDetail.items[nextIndex])
  }

  const handleSwitchVersion = (version: VideoReviewVersion) => {
    if (version.id === activeVersion?.id) return
    const el = videoRef.current
    if (el) {
      pendingSeekRef.current = {
        time: Number.isFinite(el.currentTime) ? el.currentTime : 0,
        resume: !el.paused,
      }
    }
    setUseNoBgm(false)
    setActiveVersionId(version.id)
  }

  const handleToggleNoBgm = () => {
    const el = videoRef.current
    if (el) {
      pendingSeekRef.current = {
        time: Number.isFinite(el.currentTime) ? el.currentTime : 0,
        resume: !el.paused,
      }
    }
    setUseNoBgm((prev) => !prev)
    setMoreOpen(false)
  }

  const handleLoadedMetadata = () => {
    const el = videoRef.current
    if (!el) return
    el.playbackRate = playbackRate
    el.muted = isMuted
    if (Number.isFinite(el.duration) && el.duration > 0) {
      setMediaDuration(el.duration)
    }
    const pending = pendingSeekRef.current
    if (pending) {
      pendingSeekRef.current = null
      const clamped = el.duration > 0 ? Math.min(pending.time, Math.max(0, el.duration - 0.1)) : pending.time
      el.currentTime = clamped
      setCurrentTime(clamped)
      if (pending.resume) {
        void el.play().catch(() => undefined)
      }
    }
  }

  const handleTimeUpdate = (event: React.SyntheticEvent<HTMLVideoElement>) => {
    const el = event.currentTarget
    const t = el.currentTime
    if (selectedRange && loopRange && !el.paused && t >= selectedRange.end) {
      el.currentTime = selectedRange.start
      setCurrentTime(selectedRange.start)
      return
    }
    setCurrentTime(t)
  }

  const handleToggleRangeMode = () => {
    if (selectedRange) {
      setSelectedRange(null)
      setLoopRange(false)
      setPinnedTime(roundTenth(currentTime))
      return
    }
    if (effectiveDuration <= 0) return
    const dur = roundTenth(effectiveDuration)
    const span = Math.min(2.0, Math.max(0.4, dur))
    let start = roundTenth(currentTime)
    if (start + span > dur) {
      start = roundTenth(Math.max(0, dur - span))
    }
    const end = clampTime(start + span, dur)
    setSelectedRange({ start, end })
    setPinnedTime(start)
  }

  const handleFeedbackClick = (fb: VideoReviewFeedback) => {
    if (isRangeFeedback(fb)) {
      const start = roundTenth(fb.timestamp_sec)
      const end = roundTenth(fb.end_sec ?? fb.timestamp_sec)
      setSelectedRange({ start, end })
      setPinnedTime(start)
      seekTo(start, { autoPlay: true, keepAnchor: true })
    } else {
      setSelectedRange(null)
      setPinnedTime(roundTenth(fb.timestamp_sec))
      seekTo(fb.timestamp_sec, { autoPlay: true, keepAnchor: true })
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

  const handleCopyShareLink = async () => {
    const url = new URL(window.location.href)
    url.searchParams.set('merchant_id', merchantId)
    url.searchParams.set('view', 'video-review')
    if (batchDetail?.slug) url.searchParams.set('batch', batchDetail.slug)
    if (activeItem?.item_id) url.searchParams.set('item', activeItem.item_id)
    const ok = await copyText(url.toString())
    showToast(ok ? '已复制审片链接' : '复制失败，请手动复制地址栏')
  }

  const loadExportData = useCallback(
    async (mode: 'batch' | 'rules') => {
      setExportMode(mode)
      setExportLoading(true)
      try {
        if (mode === 'rules') {
          const data = await exportVideoReviewRules()
          setExportJson(JSON.stringify(data, null, 2))
        } else if (batchDetail) {
          const data = await exportVideoReviewBatch(batchDetail.slug)
          setExportJson(JSON.stringify(data, null, 2))
        }
      } catch (reason) {
        showToast(formatError(reason))
      } finally {
        setExportLoading(false)
      }
    },
    [batchDetail, showToast],
  )

  const handleOpenExport = (mode: 'batch' | 'rules' = 'batch') => {
    setMoreOpen(false)
    setExportOpen(true)
    void loadExportData(mode)
  }

  const handleDownloadJson = () => {
    const filename =
      exportMode === 'rules'
        ? `video-review-rules-${merchantId.slice(0, 8)}.json`
        : `video-review-${batchDetail?.slug ?? 'batch'}.json`
    const blob = new Blob([exportJson], { type: 'application/json;charset=utf-8' })
    const href = URL.createObjectURL(blob)
    const anchor = document.createElement('a')
    anchor.href = href
    anchor.download = filename
    document.body.appendChild(anchor)
    anchor.click()
    document.body.removeChild(anchor)
    URL.revokeObjectURL(href)
    showToast(`已下载 ${filename}`)
  }

  const refreshAfterMutation = async (itemId?: string) => {
    if (!batchDetail) return
    await loadBatchDetail(batchDetail.slug, itemId ?? activeItem?.item_id)
    const list = await listVideoReviewBatches()
    setBatches(list.items)
    setMerchantRuleCount(list.merchant_long_term_rule_count)
    if (list.viewer) setViewer(list.viewer)
  }

  const handleSubmitFeedback = async (event?: React.FormEvent) => {
    event?.preventDefault()
    if (!batchDetail || !activeItem) return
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
    const startSec = selectedRange ? roundTenth(selectedRange.start) : roundTenth(pinnedTime)
    const endSec = selectedRange && selectedRange.end > selectedRange.start ? roundTenth(selectedRange.end) : null
    setSubmitting(true)
    try {
      const created = await createVideoReviewFeedback(batchDetail.slug, activeItem.item_id, {
        version_id: activeVersion?.id,
        timestamp_sec: startSec,
        end_sec: endSec,
        ...(viewer.authenticated ? {} : { author_name: trimmedGuest }),
        category_tags: selectedTags,
        scope,
        comment: trimmedComment,
      })
      setComment('')
      setSelectedTags([])
      setTagsExpanded(false)
      setHighlightedId(created.id)
      showToast(endSec != null ? '已添加区间意见' : '已添加打点意见')
      await refreshAfterMutation(activeItem.item_id)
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
    if (!batchDetail) return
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
    if (!confirmDelete || !batchDetail) return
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

  const handleOpenUpload = () => {
    setMoreOpen(false)
    setUploadItemId(activeItem?.item_id ?? '')
    setUploadFile(null)
    setUploadLabel('')
    setUploadNote('')
    setUploadOpen(true)
  }

  const handleSubmitUpload = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!batchDetail || !uploadItemId || !uploadFile) {
      showToast('请选择视频条目和视频文件')
      return
    }
    setUploading(true)
    try {
      const formData = new FormData()
      formData.append('video', uploadFile)
      if (uploadLabel.trim()) formData.append('label', uploadLabel.trim())
      if (uploadNote.trim()) formData.append('change_note', uploadNote.trim())
      const uploaded = await uploadVideoReviewVersion(batchDetail.slug, uploadItemId, formData)
      setUploadOpen(false)
      showToast(`已上传 ${uploaded.label}`)
      await refreshAfterMutation(uploadItemId)
      setActiveVersionId(uploaded.id)
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setUploading(false)
    }
  }

  const anchorLabel = selectedRange
    ? formatTimeRange(selectedRange.start, selectedRange.end)
    : formatTime(pinnedTime)

  const composerPlaceholder = selectedRange
    ? `在 ${formatTimeRange(selectedRange.start, selectedRange.end)} 写意见，Enter 发送…`
    : `在 ${formatTime(pinnedTime)} 写意见，Enter 发送（在轨道按住拖拽可选区间）…`

  const avatarLetter = viewer.authenticated
    ? (viewer.user_name.trim()[0] ?? '我').toUpperCase()
    : (guestName.trim()[0] ?? '?').toUpperCase()

  if (loadingList) {
    return (
      <div className="vr-shell">
        <div className="vr-state">正在加载视频审片…</div>
      </div>
    )
  }

  if (error && !batchDetail) {
    return (
      <div className="vr-shell">
        <div className="vr-state is-error">
          <strong>加载失败</strong>
          <p>{error}</p>
          <button type="button" className="vr-btn" onClick={() => void loadBatches()}>
            重试
          </button>
        </div>
      </div>
    )
  }

  return (
    <section className="vr-shell" aria-label="视频审片工作台">
      <header className="vr-topbar">
        <div className="vr-topbar-left">
          {onOpenMenu ? (
            <button
              type="button"
              className="vr-icon-btn"
              aria-label="打开导航菜单"
              title="切换页面或商户"
              onClick={onOpenMenu}
            >
              <MenuIcon />
            </button>
          ) : null}

          <select
            className="vr-select is-batch"
            aria-label="选择审片批次"
            value={activeBatchSlug}
            onChange={(event) => handleSelectBatch(event.target.value)}
          >
            {batches.map((row) => (
              <option key={row.id} value={row.slug}>
                {row.title} ({row.item_count})
              </option>
            ))}
          </select>

          {batchDetail && batchDetail.items.length > 0 ? (
            <div className="vr-item-switcher">
              <button
                type="button"
                className="vr-step-btn"
                aria-label="上一条视频"
                disabled={batchDetail.items.length <= 1}
                onClick={() => handleStepItem(-1)}
              >
                <ChevronLeftIcon />
              </button>
              <select
                className="vr-select is-item"
                aria-label="选择视频"
                value={activeItem?.item_id ?? ''}
                onChange={(event) => {
                  const found = batchDetail.items.find((i) => i.item_id === event.target.value)
                  if (found) handleSelectItem(found)
                }}
              >
                {batchDetail.items.map((item, idx) => (
                  <option key={item.item_id} value={item.item_id}>
                    {String(idx + 1).padStart(2, '0')}/{String(batchDetail.items.length).padStart(2, '0')} · {item.title}
                  </option>
                ))}
              </select>
              <button
                type="button"
                className="vr-step-btn"
                aria-label="下一条视频"
                disabled={batchDetail.items.length <= 1}
                onClick={() => handleStepItem(1)}
              >
                <ChevronRightIcon />
              </button>
            </div>
          ) : null}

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
        </div>

        <div className="vr-topbar-right">
          <button
            type="button"
            className="vr-top-btn"
            onClick={() => void handleCopyShareLink()}
            title="复制审片链接"
          >
            <LinkIcon />
            <span>复制链接</span>
          </button>
          <button
            type="button"
            className="vr-top-btn is-hide-mobile"
            onClick={() => handleOpenExport('batch')}
            disabled={!batchDetail}
          >
            <DownloadIcon />
            <span>导出 JSON</span>
          </button>
          <div className="vr-more-wrap" ref={moreRef}>
            <button
              type="button"
              className="vr-icon-btn"
              aria-label="更多操作"
              aria-expanded={moreOpen}
              onClick={() => setMoreOpen((prev) => !prev)}
            >
              <MoreIcon />
            </button>
            {moreOpen ? (
              <div className="vr-popover" role="menu">
                {batches.length > 1 ? (
                  <div className="vr-popover-batch">
                    <span>切换批次</span>
                    <select
                      aria-label="切换审片批次"
                      value={activeBatchSlug}
                      onChange={(event) => {
                        handleSelectBatch(event.target.value)
                        setMoreOpen(false)
                      }}
                    >
                      {batches.map((row) => (
                        <option key={row.id} value={row.slug}>
                          {row.title} ({row.item_count})
                        </option>
                      ))}
                    </select>
                  </div>
                ) : null}
                <button
                  type="button"
                  role="menuitem"
                  onClick={handleOpenUpload}
                  disabled={!batchDetail || batchDetail.items.length === 0}
                >
                  上传新版本
                </button>
                {activeVersion?.no_bgm_url ? (
                  <>
                    <button type="button" role="menuitem" onClick={handleToggleNoBgm}>
                      {useNoBgm ? '切回原声母版' : '试听无 BGM 版'}
                    </button>
                    <a
                      role="menuitem"
                      href={activeVersion.no_bgm_url}
                      download
                      target="_blank"
                      rel="noreferrer"
                      onClick={() => setMoreOpen(false)}
                    >
                      下载无 BGM 母版
                    </a>
                  </>
                ) : null}
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => handleOpenExport('batch')}
                  disabled={!batchDetail}
                >
                  导出本批 JSON
                </button>
                <button
                  type="button"
                  role="menuitem"
                  onClick={() => handleOpenExport('rules')}
                >
                  导出长期规则 ({merchantRuleCount})
                </button>
              </div>
            ) : null}
          </div>
        </div>
      </header>

      {!batchDetail || batchDetail.items.length === 0 ? (
        <div className="vr-state">
          <strong>当前批次暂无视频</strong>
        </div>
      ) : (
        <div className="vr-main">
          <div className="vr-cinema" ref={stageRef}>
            <div className="vr-stage" onClick={togglePlay}>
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
                    onTimeUpdate={handleTimeUpdate}
                    onPlay={() => setIsPlaying(true)}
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
                  {selectedRange && loopRange ? (
                    <span className="vr-loop-badge">
                      循环 {formatTimeRange(selectedRange.start, selectedRange.end)}
                    </span>
                  ) : null}
                  {useNoBgm ? <span className="vr-audio-badge">无 BGM</span> : null}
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
                  className={`vr-ctrl-pill${selectedRange ? ' is-active' : ''}`}
                  onClick={handleToggleRangeMode}
                  disabled={effectiveDuration <= 0}
                  title={selectedRange ? '取消区间选择，回到单点' : '在当前时刻开启区间选择'}
                >
                  <RangeIcon />
                  <span>{selectedRange ? '区间中' : '选区间'}</span>
                </button>
                {selectedRange ? (
                  <button
                    type="button"
                    className={`vr-ctrl-pill is-loop${loopRange ? ' is-active' : ''}`}
                    onClick={() => setLoopRange((prev) => !prev)}
                    title="循环播放当前选中区间"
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
              range={selectedRange}
              feedback={itemFeedback}
              highlightedId={highlightedId}
              disabled={effectiveDuration <= 0}
              onSeek={(sec, opts) => seekTo(sec, { ...opts, keepAnchor: true })}
              onSelectPoint={(sec) => {
                setPinnedTime(roundTenth(sec))
                setHighlightedId(null)
              }}
              onRangeChange={(next) => {
                setSelectedRange(next)
                if (next) setPinnedTime(next.start)
              }}
              onFeedbackClick={handleFeedbackClick}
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
              {loadingBatch ? (
                <div className="vr-empty-guide">加载中…</div>
              ) : filteredFeedback.length === 0 ? (
                <div className="vr-empty-guide">
                  <p className="vr-empty-title">还没有意见</p>
                  <ol className="vr-guide-steps">
                    <li><span>1</span>点轨道选时刻，或按住拖出区间</li>
                    <li><span>2</span>在下方写下修改意见</li>
                    <li><span>3</span>按 Enter 直接发送</li>
                  </ol>
                </div>
              ) : (
                <ul className="vr-fb-list">
                  {filteredFeedback.map((fb) => {
                    const isRange = isRangeFeedback(fb)
                    const isResolved = fb.status === 'resolved'
                    const isRule = fb.scope === 'long_term_rule'
                    return (
                      <li
                        key={fb.id}
                        id={`vr-fb-${fb.id}`}
                        className={`vr-fb-card${isResolved ? ' is-resolved' : ''}${
                          isRule ? ' is-rule' : ''
                        }${highlightedId === fb.id ? ' is-highlighted' : ''}`}
                      >
                        <div className="vr-fb-row-top">
                          <button
                            type="button"
                            className={`vr-fb-tc${isRange ? ' is-range' : ''}${isRule ? ' is-rule' : ''}`}
                            onClick={() => handleFeedbackClick(fb)}
                          >
                            {isRange ? '↔ ' : '● '}
                            {formatTimeRange(fb.timestamp_sec, fb.end_sec)}
                          </button>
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
                  <span className={`vr-anchor-pill${selectedRange ? ' is-range' : ''}`}>
                    {selectedRange ? '↔ ' : '● '}
                    {anchorLabel}
                  </span>
                  {selectedRange ? (
                    <button
                      type="button"
                      className="vr-anchor-action"
                      onClick={() => {
                        setSelectedRange(null)
                        setPinnedTime(roundTenth(currentTime))
                      }}
                    >
                      × 改单点
                    </button>
                  ) : (
                    <button
                      type="button"
                      className="vr-anchor-action"
                      disabled={effectiveDuration <= 0}
                      onClick={handleToggleRangeMode}
                    >
                      设区间
                    </button>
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
      )}

      {exportOpen ? (
        <div className="vr-modal-backdrop" role="presentation" onClick={() => setExportOpen(false)}>
          <div
            className="vr-modal"
            role="dialog"
            aria-modal="true"
            aria-label="导出 JSON"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="vr-modal-head">
              <h2>导出 JSON</h2>
              <button type="button" className="vr-btn" onClick={() => setExportOpen(false)}>
                关闭
              </button>
            </div>
            <div className="vr-modal-tabs">
              <button
                type="button"
                className={exportMode === 'batch' ? 'is-active' : ''}
                onClick={() => void loadExportData('batch')}
              >
                当前批次
              </button>
              <button
                type="button"
                className={exportMode === 'rules' ? 'is-active' : ''}
                onClick={() => void loadExportData('rules')}
              >
                全部长期规则 ({merchantRuleCount})
              </button>
            </div>
            <pre className="vr-export-pre">{exportLoading ? '生成中…' : exportJson}</pre>
            <div className="vr-modal-foot">
              <button
                type="button"
                className="vr-btn"
                disabled={exportLoading || !exportJson}
                onClick={() => {
                  void copyText(exportJson).then((ok) =>
                    showToast(ok ? '已复制 JSON' : '复制失败'),
                  )
                }}
              >
                复制 JSON
              </button>
              <button
                type="button"
                className="vr-btn is-primary"
                disabled={exportLoading || !exportJson}
                onClick={handleDownloadJson}
              >
                下载 .json
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {uploadOpen && batchDetail ? (
        <div
          className="vr-modal-backdrop"
          role="presentation"
          onClick={() => !uploading && setUploadOpen(false)}
        >
          <form
            className="vr-modal"
            role="dialog"
            aria-modal="true"
            aria-label="上传新版本"
            onClick={(event) => event.stopPropagation()}
            onSubmit={(event) => void handleSubmitUpload(event)}
          >
            <div className="vr-modal-head">
              <h2>上传新版本</h2>
              <button
                type="button"
                className="vr-btn"
                disabled={uploading}
                onClick={() => setUploadOpen(false)}
              >
                关闭
              </button>
            </div>
            <label className="vr-field">
              <span>视频条目</span>
              <select
                value={uploadItemId}
                onChange={(event) => setUploadItemId(event.target.value)}
                required
              >
                {batchDetail.items.map((item) => (
                  <option key={item.item_id} value={item.item_id}>
                    {item.title}
                  </option>
                ))}
              </select>
            </label>
            <label className="vr-field">
              <span>视频文件（MP4 / MOV / WebM，≤ 100 MB）</span>
              <input
                type="file"
                accept="video/mp4,video/quicktime,video/webm,.mp4,.mov,.m4v,.webm"
                onChange={(event) => setUploadFile(event.target.files?.[0] ?? null)}
                required
              />
            </label>
            <label className="vr-field">
              <span>版本标签</span>
              <input
                type="text"
                placeholder="例如：v2 修字幕配色"
                value={uploadLabel}
                onChange={(event) => setUploadLabel(event.target.value)}
              />
            </label>
            <label className="vr-field">
              <span>改动说明</span>
              <textarea
                rows={2}
                placeholder="简述这一版修改了什么"
                value={uploadNote}
                onChange={(event) => setUploadNote(event.target.value)}
              />
            </label>
            <div className="vr-modal-foot">
              <button
                type="button"
                className="vr-btn"
                disabled={uploading}
                onClick={() => setUploadOpen(false)}
              >
                取消
              </button>
              <button type="submit" className="vr-btn is-primary" disabled={uploading}>
                {uploading ? '上传中…' : '确认上传'}
              </button>
            </div>
          </form>
        </div>
      ) : null}

      {confirmDelete ? (
        <ConfirmDialog
          title="删除审片意见"
          description={`确定删除 ${confirmDelete.author_name} 在 ${formatTimeRange(
            confirmDelete.timestamp_sec,
            confirmDelete.end_sec,
          )} 的意见？`}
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
