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
} from '../types'
import ConfirmDialog from './ConfirmDialog'
import './VideoReviewPage.css'

type Props = {
  merchantId: string
}

type FeedbackFilter = 'all' | 'current_version' | 'long_term_rule' | 'open'
type RightTab = 'feedback' | 'script'

const AUTHOR_STORAGE_KEY = 'social-media:video-review:author'
const CATEGORY_TAGS = [
  '字幕/配色',
  '运镜/节奏',
  '人脸/合规',
  '画面/选片',
  '文案/事实',
  'BGM/声音',
  '👍 亮点保留',
]

function formatTime(seconds: number | null | undefined): string {
  const safe = Math.max(0, Number(seconds ?? 0))
  const totalTenths = Math.round(safe * 10)
  const mins = Math.floor(totalTenths / 600)
  const secs = Math.floor((totalTenths % 600) / 10)
  const tenths = totalTenths % 10
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}.${tenths}`
}

function formatDurationShort(seconds: number | null | undefined): string {
  if (!seconds || !Number.isFinite(seconds)) return '--:--'
  const total = Math.round(seconds)
  const mins = Math.floor(total / 60)
  const secs = total % 60
  return `${String(mins).padStart(2, '0')}:${String(secs).padStart(2, '0')}`
}

function formatSizeMB(bytes: number): string {
  if (!bytes || bytes <= 0) return ''
  return `${(bytes / (1024 * 1024)).toFixed(1)} MB`
}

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

function QaSummaryView({ data }: { data: Record<string, unknown> | null | undefined }) {
  if (!data || typeof data !== 'object' || Object.keys(data).length === 0) {
    return <p className="vr-empty-note">暂无 QA 数据</p>
  }
  return (
    <dl className="vr-qa-grid">
      {Object.entries(data).map(([key, value]) => (
        <div key={key} className="vr-qa-row">
          <dt>{key}</dt>
          <dd>
            {typeof value === 'object' && value !== null
              ? JSON.stringify(value)
              : String(value)}
          </dd>
        </div>
      ))}
    </dl>
  )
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

export default function VideoReviewPage({ merchantId }: Props) {
  const [batches, setBatches] = useState<VideoReviewBatchSummary[]>([])
  const [merchantRuleCount, setMerchantRuleCount] = useState(0)
  const [activeBatchSlug, setActiveBatchSlug] = useState(() => readQueryParam('batch'))
  const [batchDetail, setBatchDetail] = useState<VideoReviewBatchDetail | null>(null)
  const [activeItemId, setActiveItemId] = useState(() => readQueryParam('item'))
  const [activeVersionId, setActiveVersionId] = useState('')
  const [useNoBgm, setUseNoBgm] = useState(false)

  const [loadingList, setLoadingList] = useState(true)
  const [loadingBatch, setLoadingBatch] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [toast, setToast] = useState<string | null>(null)

  const [rightTab, setRightTab] = useState<RightTab>('feedback')
  const [feedbackFilter, setFeedbackFilter] = useState<FeedbackFilter>('all')

  // Player state
  const videoRef = useRef<HTMLVideoElement>(null)
  const commentRef = useRef<HTMLTextAreaElement>(null)
  const pendingSeekRef = useRef<{ time: number; resume: boolean } | null>(null)
  const [currentTime, setCurrentTime] = useState(0)
  const [mediaDuration, setMediaDuration] = useState(0)
  const [highlightedId, setHighlightedId] = useState<string | null>(null)
  const [hoveredPinId, setHoveredPinId] = useState<string | null>(null)

  // Composer state
  const [pinnedTime, setPinnedTime] = useState(0)
  const [authorName, setAuthorName] = useState(() => {
    try {
      return window.localStorage.getItem(AUTHOR_STORAGE_KEY) ?? ''
    } catch {
      return ''
    }
  })
  const [selectedTags, setSelectedTags] = useState<string[]>([])
  const [scope, setScope] = useState<VideoReviewScope>('this_video')
  const [comment, setComment] = useState('')
  const [submitting, setSubmitting] = useState(false)
  const [busyFeedbackId, setBusyFeedbackId] = useState<string | null>(null)
  const [confirmDelete, setConfirmDelete] = useState<VideoReviewFeedback | null>(null)

  // Export modal state
  const [exportOpen, setExportOpen] = useState(false)
  const [exportMode, setExportMode] = useState<'batch' | 'rules'>('batch')
  const [exportJson, setExportJson] = useState('')
  const [exportLoading, setExportLoading] = useState(false)

  // Upload modal state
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
    const timer = window.setTimeout(() => setToast(null), 2600)
    return () => window.clearTimeout(timer)
  }, [toast])

  useEffect(() => {
    try {
      if (authorName.trim()) {
        window.localStorage.setItem(AUTHOR_STORAGE_KEY, authorName.trim())
      }
    } catch {
      // Ignore storage quota / private mode failures.
    }
  }, [authorName])

  const loadBatches = useCallback(async (preferredSlug?: string) => {
    setLoadingList(true)
    try {
      const data = await listVideoReviewBatches()
      setBatches(data.items)
      setMerchantRuleCount(data.merchant_long_term_rule_count)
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
      .sort((a, b) => a.timestamp_sec - b.timestamp_sec)
  }, [batchDetail, activeItem])

  const filteredFeedback = useMemo(() => {
    return itemFeedback.filter((fb) => {
      if (feedbackFilter === 'current_version') return fb.version_id === activeVersion?.id
      if (feedbackFilter === 'long_term_rule') return fb.scope === 'long_term_rule'
      if (feedbackFilter === 'open') return fb.status === 'open'
      return true
    })
  }, [itemFeedback, feedbackFilter, activeVersion])

  const playbackUrl = useMemo(() => {
    if (!activeVersion) return ''
    if (useNoBgm && activeVersion.no_bgm_url) return activeVersion.no_bgm_url
    return activeVersion.video_url
  }, [activeVersion, useNoBgm])

  const handleSelectBatch = (slug: string) => {
    if (slug === activeBatchSlug) return
    setActiveItemId('')
    setActiveVersionId('')
    setCurrentTime(0)
    setPinnedTime(0)
    setMediaDuration(0)
    setActiveBatchSlug(slug)
    syncUrlParams(slug, '')
  }

  const handleSelectItem = (item: VideoReviewItem) => {
    setActiveItemId(item.item_id)
    setUseNoBgm(false)
    const nextVer =
      item.versions.find((v) => v.id === item.current_version_id) ?? item.versions[0] ?? null
    setActiveVersionId(nextVer?.id ?? '')
    setCurrentTime(0)
    setPinnedTime(0)
    setMediaDuration(nextVer?.duration_sec ?? 0)
    setHighlightedId(null)
    if (batchDetail) syncUrlParams(batchDetail.slug, item.item_id)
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
  }

  const handleLoadedMetadata = () => {
    const el = videoRef.current
    if (!el) return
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

  const seekAndPlay = (seconds: number, feedbackId?: string) => {
    const el = videoRef.current
    if (el) {
      const target = Math.max(0, seconds)
      el.currentTime = target
      setCurrentTime(target)
      void el.play().catch(() => undefined)
    }
    if (feedbackId) {
      setHighlightedId(feedbackId)
      setRightTab('feedback')
      window.setTimeout(() => {
        const node = document.getElementById(`vr-fb-${feedbackId}`)
        node?.scrollIntoView({ behavior: 'smooth', block: 'nearest' })
      }, 40)
    }
  }

  const handleCaptureTimestamp = () => {
    const el = videoRef.current
    let sec = currentTime
    if (el) {
      el.pause()
      if (Number.isFinite(el.currentTime)) sec = el.currentTime
    }
    const rounded = Math.round(Math.max(0, sec) * 10) / 10
    setPinnedTime(rounded)
    setCurrentTime(rounded)
    setRightTab('feedback')
    window.setTimeout(() => {
      commentRef.current?.focus()
      commentRef.current?.scrollIntoView({ behavior: 'smooth', block: 'center' })
    }, 30)
  }

  const handleAdjustPin = (delta: number) => {
    setPinnedTime((prev) => {
      const next = Math.max(0, Math.round((prev + delta) * 10) / 10)
      return effectiveDuration > 0 ? Math.min(next, Math.round(effectiveDuration * 10) / 10) : next
    })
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
    showToast(ok ? '已复制审片链接，可直接发群' : '复制失败，请手动复制地址栏')
  }

  const loadExportData = useCallback(async (mode: 'batch' | 'rules') => {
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
  }, [batchDetail, showToast])

  const handleOpenExport = () => {
    setExportOpen(true)
    void loadExportData('batch')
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

  const handleSubmitFeedback = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!batchDetail || !activeItem) return
    const trimmedAuthor = authorName.trim()
    const trimmedComment = comment.trim()
    if (!trimmedAuthor) {
      showToast('请先填写你的昵称')
      return
    }
    if (!trimmedComment) {
      showToast('请填写审片意见')
      return
    }
    setSubmitting(true)
    try {
      const created = await createVideoReviewFeedback(batchDetail.slug, activeItem.item_id, {
        version_id: activeVersion?.id,
        timestamp_sec: pinnedTime,
        author_name: trimmedAuthor,
        category_tags: selectedTags,
        scope,
        comment: trimmedComment,
      })
      setComment('')
      setSelectedTags([])
      setHighlightedId(created.id)
      showToast(scope === 'long_term_rule' ? '已记录为长期规则' : '已提交打点意见')
      await loadBatchDetail(batchDetail.slug, activeItem.item_id)
      const list = await listVideoReviewBatches()
      setBatches(list.items)
      setMerchantRuleCount(list.merchant_long_term_rule_count)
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
      const nextStatus = fb.status === 'resolved' ? 'open' : 'resolved'
      await updateVideoReviewFeedback(fb.id, { status: nextStatus })
      await loadBatchDetail(batchDetail.slug, activeItem?.item_id)
      const list = await listVideoReviewBatches()
      setBatches(list.items)
      setMerchantRuleCount(list.merchant_long_term_rule_count)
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
      setConfirmDelete(null)
      showToast('已删除意见')
      await loadBatchDetail(batchDetail.slug, activeItem?.item_id)
      const list = await listVideoReviewBatches()
      setBatches(list.items)
      setMerchantRuleCount(list.merchant_long_term_rule_count)
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setBusyFeedbackId(null)
    }
  }

  const handleOpenUpload = () => {
    setUploadItemId(activeItem?.item_id ?? '')
    setUploadFile(null)
    setUploadLabel('')
    setUploadNote('')
    setUploadOpen(true)
  }

  const handleSubmitUpload = async (event: React.FormEvent) => {
    event.preventDefault()
    if (!batchDetail || !uploadItemId || !uploadFile) {
      showToast('请选择视频条目和 MP4 文件')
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
      await loadBatchDetail(batchDetail.slug, uploadItemId)
      setActiveVersionId(uploaded.id)
      const list = await listVideoReviewBatches()
      setBatches(list.items)
    } catch (reason) {
      showToast(formatError(reason))
    } finally {
      setUploading(false)
    }
  }

  const sortedVersions = useMemo(() => {
    if (!activeItem) return []
    return [...activeItem.versions].sort((a, b) => a.version - b.version)
  }, [activeItem])

  if (loadingList) {
    return <div className="vr-state">正在加载视频审片批次…</div>
  }

  if (error && !batchDetail) {
    return (
      <div className="vr-state is-error">
        <strong>加载失败</strong>
        <p>{error}</p>
        <button type="button" className="vr-btn" onClick={() => void loadBatches()}>
          重试
        </button>
      </div>
    )
  }

  return (
    <section className="vr-page" aria-label="视频审片工作台">
      <header className="vr-topbar">
        <div className="vr-title-group">
          <h1>视频审片</h1>
          {batchDetail ? (
            <div className="vr-summary-badges">
              <span>{batchDetail.item_count} 条成片</span>
              <span>{batchDetail.open_feedback_count} 待处理</span>
              <span className="is-rule">{merchantRuleCount} 长期规则</span>
            </div>
          ) : null}
        </div>
        <div className="vr-top-actions">
          <button type="button" className="vr-btn" onClick={() => void handleCopyShareLink()}>
            复制审片链接
          </button>
          <button
            type="button"
            className="vr-btn"
            onClick={handleOpenExport}
            disabled={!batchDetail}
          >
            导出 AI JSON
          </button>
          <button
            type="button"
            className="vr-btn is-primary"
            onClick={handleOpenUpload}
            disabled={!batchDetail || batchDetail.items.length === 0}
          >
            + 上传新版本
          </button>
        </div>
      </header>

      <div className="vr-batch-strip" role="tablist" aria-label="审片批次">
        {batches.map((row) => (
          <button
            key={row.id}
            type="button"
            role="tab"
            aria-selected={row.slug === activeBatchSlug}
            className={`vr-batch-pill${row.slug === activeBatchSlug ? ' is-active' : ''}`}
            onClick={() => handleSelectBatch(row.slug)}
          >
            <span className="vr-batch-name">{row.title}</span>
            <span className="vr-batch-meta">
              {row.item_count}片
              {row.open_feedback_count > 0 ? ` · ${row.open_feedback_count}待改` : ''}
            </span>
          </button>
        ))}
      </div>

      {!batchDetail || batchDetail.items.length === 0 ? (
        <div className="vr-state">
          <strong>当前批次暂无视频</strong>
        </div>
      ) : (
        <div className="vr-workspace">
          <aside className="vr-item-rail" aria-label="视频列表">
            {batchDetail.items.map((item) => {
              const isSelected = item.item_id === activeItem?.item_id
              const latest = item.versions[0]
              const verText =
                item.versions.length > 1
                  ? `v1–v${item.versions[0].version}`
                  : latest
                    ? `v${latest.version}`
                    : '待上传'
              return (
                <button
                  key={item.item_id}
                  type="button"
                  className={`vr-item-card${isSelected ? ' is-active' : ''}`}
                  onClick={() => handleSelectItem(item)}
                >
                  <div className="vr-item-card-top">
                    <span className="vr-item-platform">{item.platform || '短视频'}</span>
                    <span className={`vr-item-ver${item.versions.length > 1 ? ' is-multi' : ''}`}>
                      {verText}
                    </span>
                  </div>
                  <strong className="vr-item-title">{item.title}</strong>
                  <div className="vr-item-card-bottom">
                    <span>{formatDurationShort(latest?.duration_sec)}</span>
                    {item.open_feedback_count > 0 ? (
                      <span className="vr-badge-open">{item.open_feedback_count} 待改</span>
                    ) : (
                      <span className="vr-badge-clean">0 意见</span>
                    )}
                  </div>
                </button>
              )
            })}
          </aside>

          <div className="vr-player-col">
            {activeItem ? (
              <>
                <div className="vr-player-head">
                  <div className="vr-player-heading">
                    <h2>{activeItem.title}</h2>
                    <div className="vr-player-tags">
                      {activeItem.platform ? <span>{activeItem.platform}</span> : null}
                      {activeItem.template_tag ? <span>{activeItem.template_tag}</span> : null}
                      {activeVersion ? (
                        <span>
                          {activeVersion.width && activeVersion.height
                            ? `${activeVersion.width}×${activeVersion.height}`
                            : ''}
                          {activeVersion.size_bytes
                            ? ` · ${formatSizeMB(activeVersion.size_bytes)}`
                            : ''}
                        </span>
                      ) : null}
                    </div>
                  </div>
                  {sortedVersions.length > 0 ? (
                    <div className="vr-version-bar" aria-label="版本切换">
                      {sortedVersions.map((ver) => (
                        <button
                          key={ver.id}
                          type="button"
                          className={`vr-ver-pill${ver.id === activeVersion?.id ? ' is-active' : ''}`}
                          onClick={() => handleSwitchVersion(ver)}
                        >
                          {ver.label}
                        </button>
                      ))}
                      {activeVersion?.no_bgm_url ? (
                        <button
                          type="button"
                          className={`vr-ver-pill is-ghost${useNoBgm ? ' is-active' : ''}`}
                          onClick={handleToggleNoBgm}
                        >
                          {useNoBgm ? '无 BGM 中' : '切无 BGM'}
                        </button>
                      ) : null}
                    </div>
                  ) : null}
                </div>

                {activeVersion?.change_note ? (
                  <div className="vr-change-note">{activeVersion.change_note}</div>
                ) : null}

                <div className="vr-stage">
                  {playbackUrl ? (
                    <video
                      key={playbackUrl}
                      ref={videoRef}
                      className="vr-video"
                      src={playbackUrl}
                      controls
                      playsInline
                      preload="metadata"
                      onLoadedMetadata={handleLoadedMetadata}
                      onTimeUpdate={(event) => setCurrentTime(event.currentTarget.currentTime)}
                      onDurationChange={(event) => {
                        if (Number.isFinite(event.currentTarget.duration)) {
                          setMediaDuration(event.currentTarget.duration)
                        }
                      }}
                    />
                  ) : (
                    <div className="vr-no-video">当前版本暂无视频文件</div>
                  )}
                </div>

                <div className="vr-timeline-wrap">
                  <div
                    className="vr-timeline-track"
                    role="slider"
                    tabIndex={0}
                    aria-label="打点时间轴"
                    aria-valuemin={0}
                    aria-valuemax={Math.round(effectiveDuration)}
                    aria-valuenow={Math.round(currentTime)}
                    onClick={(event) => {
                      if (effectiveDuration <= 0) return
                      const rect = event.currentTarget.getBoundingClientRect()
                      const ratio = Math.min(1, Math.max(0, (event.clientX - rect.left) / rect.width))
                      seekAndPlay(ratio * effectiveDuration)
                    }}
                  >
                    <div
                      className="vr-timeline-progress"
                      style={{
                        width:
                          effectiveDuration > 0
                            ? `${Math.min(100, (currentTime / effectiveDuration) * 100)}%`
                            : '0%',
                      }}
                    />
                    {effectiveDuration > 0
                      ? itemFeedback.map((fb) => {
                          const left = Math.min(
                            99,
                            Math.max(1, (fb.timestamp_sec / effectiveDuration) * 100),
                          )
                          const tone =
                            fb.status === 'resolved'
                              ? 'is-resolved'
                              : fb.scope === 'long_term_rule'
                                ? 'is-rule'
                                : 'is-normal'
                          return (
                            <button
                              key={fb.id}
                              type="button"
                              className={`vr-pin ${tone}${highlightedId === fb.id ? ' is-selected' : ''}`}
                              style={{ left: `${left}%` }}
                              aria-label={`${formatTime(fb.timestamp_sec)} ${fb.comment}`}
                              onMouseEnter={() => setHoveredPinId(fb.id)}
                              onMouseLeave={() => setHoveredPinId(null)}
                              onClick={(event) => {
                                event.stopPropagation()
                                seekAndPlay(fb.timestamp_sec, fb.id)
                              }}
                            >
                              {hoveredPinId === fb.id ? (
                                <span className="vr-pin-tooltip">
                                  <strong>{formatTime(fb.timestamp_sec)}</strong>
                                  <span>{fb.comment}</span>
                                </span>
                              ) : null}
                            </button>
                          )
                        })
                      : null}
                  </div>
                  <div className="vr-timeline-meta">
                    <span>{formatTime(currentTime)}</span>
                    <div className="vr-pin-legend">
                      <span className="is-rule">● 长期规则</span>
                      <span className="is-normal">● 仅改本条</span>
                      <span className="is-resolved">● 已解决</span>
                    </div>
                    <span>{formatTime(effectiveDuration)}</span>
                  </div>
                </div>

                <button
                  type="button"
                  className="vr-capture-btn"
                  onClick={handleCaptureTimestamp}
                  disabled={!playbackUrl}
                >
                  <span className="vr-capture-icon">⏱</span>
                  <span>在 {formatTime(currentTime)} 暂停打点留意见</span>
                </button>
              </>
            ) : null}
          </div>

          <aside className="vr-panel">
            <div className="vr-panel-tabs" role="tablist">
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === 'feedback'}
                className={rightTab === 'feedback' ? 'is-active' : ''}
                onClick={() => setRightTab('feedback')}
              >
                审片意见 ({itemFeedback.length})
              </button>
              <button
                type="button"
                role="tab"
                aria-selected={rightTab === 'script'}
                className={rightTab === 'script' ? 'is-active' : ''}
                onClick={() => setRightTab('script')}
              >
                脚本 / 分镜 / QA
              </button>
            </div>

            {rightTab === 'feedback' ? (
              <div className="vr-feedback-pane">
                <form className="vr-composer" onSubmit={(event) => void handleSubmitFeedback(event)}>
                  <div className="vr-composer-head">
                    <div className="vr-pin-control">
                      <strong className="vr-pin-time">{formatTime(pinnedTime)}</strong>
                      <button type="button" onClick={() => handleAdjustPin(-0.5)}>
                        -0.5s
                      </button>
                      <button type="button" onClick={() => handleAdjustPin(0.5)}>
                        +0.5s
                      </button>
                      <button type="button" onClick={() => setPinnedTime(0)}>
                        全片 00:00
                      </button>
                    </div>
                    <input
                      type="text"
                      className="vr-author-input"
                      placeholder="你的昵称"
                      value={authorName}
                      maxLength={40}
                      onChange={(event) => setAuthorName(event.target.value)}
                    />
                  </div>

                  <div className="vr-tag-row">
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

                  <div className="vr-scope-row" role="radiogroup" aria-label="意见作用域">
                    <button
                      type="button"
                      className={`vr-scope-btn${scope === 'this_video' ? ' is-active' : ''}`}
                      onClick={() => setScope('this_video')}
                    >
                      仅改本条
                    </button>
                    <button
                      type="button"
                      className={`vr-scope-btn is-rule${scope === 'long_term_rule' ? ' is-active' : ''}`}
                      onClick={() => setScope('long_term_rule')}
                    >
                      📌 沉淀为长期规则
                    </button>
                  </div>

                  <textarea
                    ref={commentRef}
                    className="vr-comment-input"
                    rows={3}
                    placeholder="这一秒哪里需要调整？Ctrl/Cmd + Enter 提交"
                    value={comment}
                    maxLength={2000}
                    onChange={(event) => setComment(event.target.value)}
                    onKeyDown={(event) => {
                      if ((event.metaKey || event.ctrlKey) && event.key === 'Enter') {
                        event.preventDefault()
                        void handleSubmitFeedback(event)
                      }
                    }}
                  />

                  <div className="vr-composer-foot">
                    <span className="vr-composer-ver">
                      标记于 {activeVersion?.label ?? '当前版本'}
                    </span>
                    <button
                      type="submit"
                      className="vr-btn is-primary"
                      disabled={submitting || !activeItem}
                    >
                      {submitting ? '提交中…' : '提交意见'}
                    </button>
                  </div>
                </form>

                <div className="vr-filter-row">
                  {(
                    [
                      ['all', '全部'],
                      ['current_version', '当前版本'],
                      ['long_term_rule', '长期规则'],
                      ['open', '待处理'],
                    ] as Array<[FeedbackFilter, string]>
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className={`vr-filter-chip${feedbackFilter === key ? ' is-active' : ''}`}
                      onClick={() => setFeedbackFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>

                {loadingBatch ? (
                  <p className="vr-empty-note">更新中…</p>
                ) : filteredFeedback.length === 0 ? (
                  <p className="vr-empty-note">暂无符合条件的审片意见</p>
                ) : (
                  <ul className="vr-feedback-list">
                    {filteredFeedback.map((fb) => (
                      <li
                        key={fb.id}
                        id={`vr-fb-${fb.id}`}
                        className={`vr-fb-card${fb.status === 'resolved' ? ' is-resolved' : ''}${
                          fb.scope === 'long_term_rule' ? ' is-rule' : ''
                        }${highlightedId === fb.id ? ' is-highlighted' : ''}`}
                      >
                        <div className="vr-fb-head">
                          <button
                            type="button"
                            className="vr-fb-time"
                            onClick={() => seekAndPlay(fb.timestamp_sec, fb.id)}
                          >
                            {formatTime(fb.timestamp_sec)}
                          </button>
                          <strong className="vr-fb-author">{fb.author_name}</strong>
                          <span className="vr-fb-ver">v{fb.version}</span>
                          {fb.scope === 'long_term_rule' ? (
                            <span className="vr-fb-rule-badge">长期规则</span>
                          ) : null}
                        </div>
                        {fb.category_tags.length > 0 ? (
                          <div className="vr-fb-tags">
                            {fb.category_tags.map((tag) => (
                              <span key={tag}>{tag}</span>
                            ))}
                          </div>
                        ) : null}
                        <p className="vr-fb-comment">{fb.comment}</p>
                        <div className="vr-fb-actions">
                          <button
                            type="button"
                            disabled={busyFeedbackId === fb.id}
                            onClick={() => void handleToggleStatus(fb)}
                          >
                            {fb.status === 'resolved' ? '重新打开' : '标记已解决'}
                          </button>
                          <button
                            type="button"
                            className="is-danger"
                            disabled={busyFeedbackId === fb.id}
                            onClick={() => setConfirmDelete(fb)}
                          >
                            删除
                          </button>
                        </div>
                      </li>
                    ))}
                  </ul>
                )}
              </div>
            ) : (
              <div className="vr-script-pane">
                <div className="vr-doc-card">
                  <h3>脚本文案</h3>
                  <pre>{activeVersion?.script_snapshot || activeItem?.script_text || '暂无脚本文案'}</pre>
                </div>
                <div className="vr-doc-card">
                  <h3>分镜节奏</h3>
                  <pre>
                    {activeVersion?.storyboard_snapshot || activeItem?.storyboard_text || '暂无分镜说明'}
                  </pre>
                </div>
                <div className="vr-doc-card">
                  <h3>QA 摘要</h3>
                  <QaSummaryView data={activeVersion?.qa_snapshot ?? activeItem?.qa_summary} />
                </div>
              </div>
            )}
          </aside>
        </div>
      )}

      {exportOpen ? (
        <div className="vr-modal-backdrop" role="presentation" onClick={() => setExportOpen(false)}>
          <div
            className="vr-modal"
            role="dialog"
            aria-modal="true"
            aria-label="导出 AI 审片 JSON"
            onClick={(event) => event.stopPropagation()}
          >
            <div className="vr-modal-head">
              <h2>导出 AI 审片 JSON</h2>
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
                当前批次完整导出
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
                    showToast(ok ? '已复制 JSON 到剪贴板' : '复制失败'),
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
        <div className="vr-modal-backdrop" role="presentation" onClick={() => !uploading && setUploadOpen(false)}>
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
                rows={3}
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
          description={`确定删除 ${confirmDelete.author_name} 在 ${formatTime(confirmDelete.timestamp_sec)} 的意见？`}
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
