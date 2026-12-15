import { useEffect, useMemo, useRef, useState } from 'react'
import { ApiError, reviewVideoClipItem, searchVideoClips } from '../api'
import type {
  VideoClip,
  VideoClipCounts,
  VideoClipDimensions,
  VideoClipRole,
  VideoClipStatus,
  VideoClipVerticalCrop,
} from '../types'
import './VideoClipsReviewPage.css'

const ROLE_OPTIONS: Array<{ value: VideoClipRole; label: string }> = [
  { value: 'COMPLETE', label: '完整镜头' },
  { value: 'OPENING', label: '开场引入' },
  { value: 'MOVEMENT', label: '动态过程' },
  { value: 'RESULT', label: '成品呈现' },
  { value: 'DETAIL', label: '细节特写' },
  { value: 'CONTEXT', label: '环境交代' },
  { value: 'DISPLAY', label: '主体展示' },
  { value: 'TRANSITION', label: '转场衔接' },
]

const ROLE_LABELS: Record<VideoClipRole, string> = Object.fromEntries(
  ROLE_OPTIONS.map((item) => [item.value, item.label]),
) as Record<VideoClipRole, string>

const CROP_OPTIONS: Array<{ value: VideoClipVerticalCrop; label: string }> = [
  { value: 'NATIVE_VERTICAL', label: '原生竖屏' },
  { value: 'FIXED_CROP', label: '固定居中裁' },
  { value: 'TRACK_CROP', label: '跟踪裁切' },
  { value: 'LANDSCAPE_ONLY', label: '仅限横屏' },
  { value: 'PENDING', label: '待定' },
]

const CROP_LABELS: Record<VideoClipVerticalCrop, string> = Object.fromEntries(
  CROP_OPTIONS.map((item) => [item.value, item.label]),
) as Record<VideoClipVerticalCrop, string>

const STATUS_LABELS: Record<VideoClipStatus, string> = {
  APPROVED: '通过',
  REVIEW_NEEDED: '待核',
  EXCLUDED: '排除',
}

type StatusFilter = 'ALL' | VideoClipStatus

type SpeechFilter = 'ALL' | 'WITH_SPEECH' | 'WITHOUT_SPEECH'

const SPEECH_OPTIONS: Array<{ value: SpeechFilter; label: string }> = [
  { value: 'ALL', label: '全部口播' },
  { value: 'WITH_SPEECH', label: '有口播' },
  { value: 'WITHOUT_SPEECH', label: '无口播' },
]

const DIMENSION_SECTIONS: Array<{
  title: string
  rows: Array<{ key: keyof VideoClipDimensions; label: string }>
}> = [
  {
    title: '内容',
    rows: [
      { key: 'subject', label: '主体' },
      { key: 'action', label: '动作' },
      { key: 'scene', label: '场景' },
      { key: 'mood', label: '观感' },
    ],
  },
  {
    title: '镜头',
    rows: [
      { key: 'framing', label: '景别' },
      { key: 'movement', label: '运镜' },
      { key: 'composition', label: '构图' },
      { key: 'angle', label: '机位' },
      { key: 'subject_motion', label: '主体动' },
    ],
  },
  {
    title: '画质',
    rows: [
      { key: 'lighting', label: '光线' },
      { key: 'focus', label: '焦点' },
      { key: 'occlusion', label: '遮挡' },
      { key: 'stability', label: '稳定' },
    ],
  },
  {
    title: '合规与裁切',
    rows: [
      { key: 'people', label: '人物' },
      { key: 'text', label: '文字' },
      { key: 'crop', label: '裁切' },
    ],
  },
]

const MUTED_VALUES = new Set(['', '采样未见', '未知', '不适用'])

function isMutedDimValue(value: string): boolean {
  return MUTED_VALUES.has(value.trim())
}

function formatSec(value: number): string {
  if (!Number.isFinite(value)) return '0.0s'
  return `${value.toFixed(1)}s`
}

function formatTime(iso: string | null | undefined): string {
  if (!iso) return ''
  const date = new Date(iso)
  if (Number.isNaN(date.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${pad(date.getMonth() + 1)}-${pad(date.getDate())} ${pad(date.getHours())}:${pad(date.getMinutes())}`
}

function errorMessage(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return '请求失败，请稍后重试'
}

function getClipRoles(clip: VideoClip): VideoClipRole[] {
  if (Array.isArray(clip.roles) && clip.roles.length > 0) {
    return clip.roles.slice(0, 2)
  }
  return clip.role ? [clip.role] : []
}

type CardProps = {
  clip: VideoClip
  selected: boolean
  onSelect: (clip: VideoClip) => void
}

function VideoClipCard({ clip, selected, onSelect }: CardProps) {
  const [hovered, setHovered] = useState(false)
  const [videoReady, setVideoReady] = useState(false)
  const videoRef = useRef<HTMLVideoElement | null>(null)

  const handleMouseEnter = () => {
    if (!clip.proxy_video_url) return
    setVideoReady(false)
    setHovered(true)
  }

  const handleMouseLeave = () => {
    setHovered(false)
    setVideoReady(false)
  }

  const handleLoadedMetadata = () => {
    const el = videoRef.current
    if (!el) return
    try {
      el.currentTime = clip.start_sec
    } catch {
      // Ignore seek errors on unloaded stream
    }
    void el.play().catch(() => {})
  }

  const handleTimeUpdate = () => {
    const el = videoRef.current
    if (!el) return
    if (el.currentTime >= clip.end_sec - 0.04 || el.currentTime < clip.start_sec - 0.15) {
      try {
        el.currentTime = clip.start_sec
      } catch {
        // Ignore seek errors
      }
    }
  }

  const [primaryRole, secondaryRole] = getClipRoles(clip)
  const transcript = clip.transcript?.trim() || null
  const visibleReason = clip.status !== 'APPROVED' ? clip.reason : null
  const hintText = visibleReason || clip.limits[0] || ''
  const hintKind = visibleReason
    ? clip.status === 'EXCLUDED'
      ? 'is-danger'
      : 'is-warn'
    : 'is-neutral'

  return (
    <article
      className={`vc-card${selected ? ' is-selected' : ''}`}
      onClick={() => onSelect(clip)}
      onMouseEnter={handleMouseEnter}
      onMouseLeave={handleMouseLeave}
      role="button"
      tabIndex={0}
      onKeyDown={(event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault()
          onSelect(clip)
        }
      }}
    >
      <div className="vc-card-media">
        {clip.cover_image_url ? (
          <img
            className="vc-card-cover"
            src={clip.cover_image_url}
            alt={clip.summary || clip.media_name}
            loading="lazy"
          />
        ) : (
          <div className="vc-card-cover-empty">无封面</div>
        )}

        {hovered && clip.proxy_video_url ? (
          <video
            ref={videoRef}
            className={`vc-card-video${videoReady ? ' is-ready' : ''}`}
            src={clip.proxy_video_url}
            muted
            playsInline
            preload="auto"
            onLoadedMetadata={handleLoadedMetadata}
            onPlaying={() => setVideoReady(true)}
            onTimeUpdate={handleTimeUpdate}
          />
        ) : null}

        <div className="vc-role-group vc-pos-tl">
          {primaryRole ? (
            <span className="vc-pill vc-pill-role">
              {ROLE_LABELS[primaryRole] ?? primaryRole}
            </span>
          ) : null}
          {secondaryRole ? (
            <span
              className="vc-pill vc-pill-role-secondary"
              title={`兼任用途：${ROLE_LABELS[secondaryRole] ?? secondaryRole}`}
            >
              {ROLE_LABELS[secondaryRole] ?? secondaryRole}
            </span>
          ) : null}
        </div>
        <span className={`vc-pill vc-pill-crop vc-crop-${clip.vertical_crop.toLowerCase()} vc-pos-tr`}>
          {CROP_LABELS[clip.vertical_crop] ?? clip.vertical_crop}
        </span>
        <span className="vc-time-pill vc-pos-bl tnum">
          {formatSec(clip.start_sec)}–{formatSec(clip.end_sec)}
        </span>
        <span className="vc-time-pill vc-pos-br tnum">
          封面 {formatSec(clip.cover_sec)}
        </span>
      </div>

      <div className="vc-card-body">
        <div className="vc-card-meta">
          <span className="vc-media-name" title={clip.media_name || clip.media_id}>
            {clip.media_name || clip.media_id}
          </span>
          {transcript || clip.group_id ? (
            <span className="vc-card-meta-badges">
              {transcript ? (
                <span className="vc-speech-badge" title={transcript}>
                  口播
                </span>
              ) : null}
              {clip.group_id ? (
                <span className="vc-mutex-badge" title={`互斥组：${clip.group_id}`}>
                  互斥
                </span>
              ) : null}
            </span>
          ) : null}
        </div>

        <p className="vc-card-summary" title={clip.summary}>
          {clip.summary || '未填写描述'}
        </p>

        {hintText ? (
          <div className={`vc-card-hint ${hintKind}`} title={hintText}>
            {hintText}
          </div>
        ) : null}
      </div>

      <div className="vc-card-footer">
        <span className={`vc-status-badge vc-status-${clip.status.toLowerCase()}`}>
          {STATUS_LABELS[clip.status] ?? clip.status}
        </span>
        <span className="vc-updated-time tnum">{formatTime(clip.updated_time)}</span>
      </div>
    </article>
  )
}

type DrawerProps = {
  clip: VideoClip
  siblings: VideoClip[]
  saving: boolean
  error: string | null
  hasNextReview: boolean
  onClose: () => void
  onSelectClip: (clip: VideoClip) => void
  onReview: (status: VideoClipStatus) => void
  onNextReview: () => void
}

function VideoClipDrawer({
  clip,
  siblings,
  saving,
  error,
  hasNextReview,
  onClose,
  onSelectClip,
  onReview,
  onNextReview,
}: DrawerProps) {
  const videoRef = useRef<HTMLVideoElement | null>(null)
  const [clipOnly, setClipOnly] = useState(true)
  const [mediaDuration, setMediaDuration] = useState(0)
  const [currentTime, setCurrentTime] = useState(clip.start_sec)

  const totalSec = Math.max(mediaDuration || 0, clip.video_duration_sec || 0, clip.end_sec, 0.1)

  useEffect(() => {
    const onKeyDown = (event: KeyboardEvent) => {
      if (event.key === 'Escape') {
        onClose()
      }
    }
    window.addEventListener('keydown', onKeyDown)
    return () => window.removeEventListener('keydown', onKeyDown)
  }, [onClose])

  useEffect(() => {
    const el = videoRef.current
    if (!el || el.readyState < 1) return
    try {
      el.currentTime = clip.start_sec
    } catch {
      // Ignore seek errors
    }
    void el.play().catch(() => {})
  }, [clip.id, clip.start_sec])

  const handleLoadedMetadata = () => {
    const el = videoRef.current
    if (!el) return
    if (Number.isFinite(el.duration) && el.duration > 0) {
      setMediaDuration(el.duration)
    }
    try {
      el.currentTime = clip.start_sec
    } catch {
      // Ignore seek errors
    }
    setCurrentTime(clip.start_sec)
    void el.play().catch(() => {})
  }

  const handlePlay = () => {
    const el = videoRef.current
    if (!el || !clipOnly) return
    if (el.currentTime < clip.start_sec - 0.05 || el.currentTime >= clip.end_sec - 0.05) {
      try {
        el.currentTime = clip.start_sec
      } catch {
        // Ignore seek errors
      }
    }
  }

  const handleTimeUpdate = () => {
    const el = videoRef.current
    if (!el) return
    const now = el.currentTime
    if (clipOnly && !el.paused && now >= clip.end_sec - 0.03) {
      try {
        el.currentTime = clip.start_sec
      } catch {
        // Ignore seek errors
      }
      setCurrentTime(clip.start_sec)
      return
    }
    setCurrentTime(now)
  }

  const jumpToCover = () => {
    const el = videoRef.current
    if (!el) return
    try {
      el.pause()
      el.currentTime = clip.cover_sec
    } catch {
      // Ignore seek errors
    }
    setCurrentTime(clip.cover_sec)
  }

  const handleTrackClick = (event: React.MouseEvent<HTMLDivElement>) => {
    const el = videoRef.current
    if (!el) return
    const rect = event.currentTarget.getBoundingClientRect()
    const ratio = Math.max(0, Math.min(1, (event.clientX - rect.left) / Math.max(rect.width, 1)))
    const targetSec = ratio * totalSec
    if (clipOnly && (targetSec < clip.start_sec || targetSec > clip.end_sec)) {
      setClipOnly(false)
    }
    try {
      el.currentTime = targetSec
    } catch {
      // Ignore seek errors
    }
    setCurrentTime(targetSec)
  }

  const startPct = Math.max(0, Math.min(100, (clip.start_sec / totalSec) * 100))
  const endPct = Math.max(startPct, Math.min(100, (clip.end_sec / totalSec) * 100))
  const coverPct = Math.max(0, Math.min(100, (clip.cover_sec / totalSec) * 100))
  const playheadPct = Math.max(0, Math.min(100, (currentTime / totalSec) * 100))
  const clipDuration = Math.max(0, clip.end_sec - clip.start_sec)
  const [primaryRole, secondaryRole] = getClipRoles(clip)
  const transcript = clip.transcript?.trim() || null

  return (
    <div className="vc-drawer-backdrop" onClick={onClose}>
      <aside
        className="vc-drawer"
        role="dialog"
        aria-modal="true"
        aria-label="切片审核"
        onClick={(event) => event.stopPropagation()}
      >
        <div className="vc-drawer-content">
          {/* Left Column: Video + Timeline + Controls + Sibling Clips */}
          <div className="vc-drawer-left">
            <div className="vc-player-stage">
              {clip.proxy_video_url ? (
                <video
                  ref={videoRef}
                  className="vc-player-video"
                  src={clip.proxy_video_url}
                  controls
                  playsInline
                  preload="metadata"
                  onLoadedMetadata={handleLoadedMetadata}
                  onPlay={handlePlay}
                  onTimeUpdate={handleTimeUpdate}
                />
              ) : (
                <div className="vc-player-empty">未配置代理视频路径</div>
              )}
            </div>

            {/* Minimalist full-video timeline track */}
            <div className="vc-timeline-wrap">
              <div
                className="vc-timeline-track"
                onClick={handleTrackClick}
                role="slider"
                aria-label="原片时间轨"
                aria-valuemin={0}
                aria-valuemax={Number(totalSec.toFixed(1))}
                aria-valuenow={Number(currentTime.toFixed(1))}
                tabIndex={0}
              >
                <div
                  className="vc-timeline-segment"
                  style={{ left: `${startPct}%`, width: `${Math.max(1, endPct - startPct)}%` }}
                  title={`切片 ${formatSec(clip.start_sec)}–${formatSec(clip.end_sec)}`}
                />
                <div className="vc-timeline-playhead" style={{ left: `${playheadPct}%` }} />
                <button
                  type="button"
                  className="vc-timeline-cover-dot"
                  style={{ left: `${coverPct}%` }}
                  title={`封面帧 ${formatSec(clip.cover_sec)}（点击跳转）`}
                  aria-label={`封面帧 ${formatSec(clip.cover_sec)}（点击跳转）`}
                  onClick={(event) => {
                    event.stopPropagation()
                    jumpToCover()
                  }}
                />
              </div>

              <div className="vc-timeline-axis tnum">
                <span>0.0s</span>
                <span>原片 {formatSec(totalSec)}</span>
              </div>

              <div className="vc-timeline-legend tnum">
                <span className="vc-legend-item">
                  <span className="vc-legend-swatch vc-legend-swatch-clip" aria-hidden="true" />
                  <span>
                    切片 {formatSec(clip.start_sec)}–{formatSec(clip.end_sec)}（
                    {formatSec(clipDuration)}）
                  </span>
                </span>
                <button
                  type="button"
                  className="vc-legend-cover-btn"
                  title={`封面帧 ${formatSec(clip.cover_sec)}（点击跳转）`}
                  onClick={jumpToCover}
                >
                  <span className="vc-legend-swatch vc-legend-swatch-cover" aria-hidden="true" />
                  <span>封面 {formatSec(clip.cover_sec)}</span>
                </button>
              </div>
            </div>

            {/* Clip-only playback toggle */}
            <div className="vc-player-toggles">
              <label className="vc-check-label">
                <input
                  type="checkbox"
                  checked={clipOnly}
                  onChange={(event) => setClipOnly(event.target.checked)}
                />
                <span>仅播切片</span>
              </label>
            </div>

            {/* Same-media sibling list */}
            <div className="vc-siblings">
              <div className="vc-siblings-title">同原片切片</div>
              {siblings.length <= 1 ? (
                <div className="vc-siblings-empty">该原片无其他切片</div>
              ) : (
                <ul className="vc-siblings-list">
                  {siblings.map((item) => {
                    const isCurrent = item.id === clip.id
                    const [itemPrimary, itemSecondary] = getClipRoles(item)
                    const isSameMutex = Boolean(
                      clip.group_id && item.group_id && item.group_id === clip.group_id,
                    )
                    return (
                      <li key={item.id}>
                        <button
                          type="button"
                          className={`vc-sibling-row${isCurrent ? ' is-current' : ''}`}
                          onClick={() => onSelectClip(item)}
                        >
                          <span className={`vc-sibling-dot vc-dot-${item.status.toLowerCase()}`} />
                          <span className="vc-sibling-roles">
                            {itemPrimary ? (
                              <span className="vc-sibling-role">
                                {ROLE_LABELS[itemPrimary] ?? itemPrimary}
                              </span>
                            ) : null}
                            {itemSecondary ? (
                              <span
                                className="vc-sibling-role-secondary"
                                title={`兼任用途：${ROLE_LABELS[itemSecondary] ?? itemSecondary}`}
                              >
                                {ROLE_LABELS[itemSecondary] ?? itemSecondary}
                              </span>
                            ) : null}
                          </span>
                          <span className="vc-sibling-time tnum">
                            {formatSec(item.start_sec)}–{formatSec(item.end_sec)}
                          </span>
                          <span className="vc-sibling-summary">{item.summary || '未填写描述'}</span>
                          {isSameMutex ? (
                            <span className="vc-sibling-mutex" title={`互斥组：${item.group_id}`}>
                              互斥
                            </span>
                          ) : null}
                        </button>
                      </li>
                    )
                  })}
                </ul>
              )}
            </div>
          </div>

          {/* Right Column: Summary + Pills + Reason + Limits + Frameless 16-Dim Table */}
          <div className="vc-drawer-right">
            <div className="vc-drawer-header">
              <h2 className="vc-drawer-title">{clip.summary || '未填写描述'}</h2>
              <button
                type="button"
                className="vc-drawer-close"
                onClick={onClose}
                aria-label="关闭"
              >
                ×
              </button>
            </div>

            <div className="vc-drawer-pills">
              {primaryRole ? (
                <span className="vc-pill vc-pill-role">
                  {ROLE_LABELS[primaryRole] ?? primaryRole}
                </span>
              ) : null}
              {secondaryRole ? (
                <span
                  className="vc-pill vc-pill-role-secondary"
                  title={`兼任用途：${ROLE_LABELS[secondaryRole] ?? secondaryRole}`}
                >
                  {ROLE_LABELS[secondaryRole] ?? secondaryRole}
                </span>
              ) : null}
              <span className={`vc-pill vc-pill-crop vc-crop-${clip.vertical_crop.toLowerCase()}`}>
                {CROP_LABELS[clip.vertical_crop] ?? clip.vertical_crop}
              </span>
              <span className="vc-pill vc-pill-neutral tnum">{formatSec(clipDuration)}</span>
              {clip.media_name || clip.media_id ? (
                <span className="vc-drawer-meta-file">{clip.media_name || clip.media_id}</span>
              ) : null}
              {clip.group_id ? (
                <span className="vc-mutex-badge" title={`互斥组：${clip.group_id}`}>
                  互斥
                </span>
              ) : null}
            </div>

            {clip.status !== 'APPROVED' && clip.reason ? (
              <div
                className={`vc-reason-banner ${
                  clip.status === 'EXCLUDED' ? 'is-danger' : 'is-warn'
                }`}
              >
                {clip.reason}
              </div>
            ) : null}

            <div className="vc-limits-line">
              <span className="vc-limits-label">使用限制</span>
              <span className={clip.limits.length === 0 ? 'vc-dim-muted' : 'vc-limits-value'}>
                {clip.limits.length > 0 ? clip.limits.join(' · ') : '无'}
              </span>
            </div>

            {transcript ? (
              <div className="vc-transcript-line">
                <span className="vc-transcript-label">口播台词</span>
                <span className="vc-transcript-value">{transcript}</span>
              </div>
            ) : null}

            <div className="vc-dims-sections">
              {DIMENSION_SECTIONS.map((section) => (
                <section key={section.title} className="vc-dim-section">
                  <h3 className="vc-dim-section-title">{section.title}</h3>
                  <dl className="vc-dim-table">
                    {section.rows.map((row) => {
                      const rawValue = clip.dimensions?.[row.key] ?? ''
                      const value = rawValue.trim() || '采样未见'
                      const muted = isMutedDimValue(value)
                      return (
                        <div key={row.key} className="vc-dim-row">
                          <dt className="vc-dim-key">{row.label}</dt>
                          <dd className={`vc-dim-val${muted ? ' vc-dim-muted' : ''}`}>
                            {value}
                          </dd>
                        </div>
                      )
                    })}
                  </dl>
                </section>
              ))}
            </div>
          </div>
        </div>

        {/* Drawer Footer Action Bar */}
        <footer className="vc-drawer-footer">
          <div className="vc-decision-group">
            <button
              type="button"
              className={`vc-decision-btn vc-btn-approve${
                clip.status === 'APPROVED' ? ' is-active' : ''
              }`}
              disabled={saving}
              onClick={() => onReview('APPROVED')}
            >
              通过
            </button>
            <button
              type="button"
              className={`vc-decision-btn vc-btn-review${
                clip.status === 'REVIEW_NEEDED' ? ' is-active' : ''
              }`}
              disabled={saving}
              onClick={() => onReview('REVIEW_NEEDED')}
            >
              待核
            </button>
            <button
              type="button"
              className={`vc-decision-btn vc-btn-exclude${
                clip.status === 'EXCLUDED' ? ' is-active' : ''
              }`}
              disabled={saving}
              onClick={() => onReview('EXCLUDED')}
            >
              排除
            </button>
            {error ? <span className="vc-footer-error">{error}</span> : null}
          </div>

          <button
            type="button"
            className="vc-next-btn"
            disabled={saving || !hasNextReview}
            onClick={onNextReview}
          >
            {hasNextReview ? '下一条待核 →' : '无待核'}
          </button>
        </footer>
      </aside>
    </div>
  )
}

export default function VideoClipsReviewPage() {
  const [queryInput, setQueryInput] = useState('')
  const [debouncedQuery, setDebouncedQuery] = useState('')
  const [statusFilter, setStatusFilter] = useState<StatusFilter>('ALL')
  const [roleFilter, setRoleFilter] = useState<VideoClipRole | ''>('')
  const [cropFilter, setCropFilter] = useState<VideoClipVerticalCrop | ''>('')
  const [speechFilter, setSpeechFilter] = useState<SpeechFilter>('ALL')
  const [groupByMedia, setGroupByMedia] = useState(false)

  const [items, setItems] = useState<VideoClip[]>([])
  const [counts, setCounts] = useState<VideoClipCounts>({
    ALL: 0,
    REVIEW_NEEDED: 0,
    APPROVED: 0,
    EXCLUDED: 0,
  })
  const [loading, setLoading] = useState(true)
  const [error, setError] = useState<string | null>(null)

  const [activeClip, setActiveClip] = useState<VideoClip | null>(null)
  const [siblings, setSiblings] = useState<VideoClip[]>([])
  const [savingReview, setSavingReview] = useState(false)
  const [reviewError, setReviewError] = useState<string | null>(null)

  const searchReqRef = useRef(0)

  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedQuery(queryInput.trim())
    }, 220)
    return () => window.clearTimeout(timer)
  }, [queryInput])

  useEffect(() => {
    const reqId = searchReqRef.current + 1
    searchReqRef.current = reqId
    let cancelled = false
    const hasSpeech =
      speechFilter === 'WITH_SPEECH'
        ? true
        : speechFilter === 'WITHOUT_SPEECH'
          ? false
          : undefined
    void searchVideoClips({
      query: debouncedQuery,
      status: statusFilter,
      roles: roleFilter ? [roleFilter] : undefined,
      vertical_crop: cropFilter || undefined,
      has_speech: hasSpeech,
      limit: 500,
    })
      .then((result) => {
        if (cancelled || reqId !== searchReqRef.current) return
        setItems(result.items)
        setCounts(result.counts)
        setError(null)
      })
      .catch((reason: unknown) => {
        if (cancelled || reqId !== searchReqRef.current) return
        setError(errorMessage(reason))
      })
      .finally(() => {
        if (!cancelled && reqId === searchReqRef.current) {
          setLoading(false)
        }
      })
    return () => {
      cancelled = true
    }
  }, [debouncedQuery, statusFilter, roleFilter, cropFilter, speechFilter])

  // Load sibling clips sharing the same media_id whenever activeClip changes
  useEffect(() => {
    if (!activeClip) return
    let cancelled = false
    const currentClip = activeClip
    const mediaId = currentClip.media_id
    const request = mediaId
      ? searchVideoClips({ media_id: mediaId, status: 'ALL', limit: 100 }).then((res) => res.items)
      : Promise.resolve([currentClip])
    void request
      .then((list) => {
        if (cancelled) return
        const byId = new Map<string, VideoClip>()
        for (const entry of list) {
          byId.set(entry.id, entry)
        }
        if (!byId.has(currentClip.id)) {
          byId.set(currentClip.id, currentClip)
        }
        const merged = Array.from(byId.values()).sort(
          (a, b) => a.start_sec - b.start_sec || a.id.localeCompare(b.id),
        )
        setSiblings(merged)
      })
      .catch(() => {
        if (!cancelled) {
          setSiblings([currentClip])
        }
      })
    return () => {
      cancelled = true
    }
  }, [activeClip])

  const groupedByMedia = useMemo(() => {
    if (!groupByMedia) {
      return {
        multiSections: [] as Array<{ mediaKey: string; clips: VideoClip[] }>,
        singleClips: [] as VideoClip[],
      }
    }
    const map = new Map<string, VideoClip[]>()
    for (const clip of items) {
      const key = clip.media_name || clip.media_id
      const list = map.get(key)
      if (list) {
        list.push(clip)
      } else {
        map.set(key, [clip])
      }
    }
    const multiSections: Array<{ mediaKey: string; clips: VideoClip[] }> = []
    const singleClips: VideoClip[] = []
    for (const [mediaKey, clips] of map.entries()) {
      const sorted = [...clips].sort(
        (a, b) => a.start_sec - b.start_sec || a.id.localeCompare(b.id),
      )
      if (sorted.length >= 2) {
        multiSections.push({ mediaKey, clips: sorted })
      } else if (sorted.length === 1) {
        singleClips.push(sorted[0])
      }
    }
    return { multiSections, singleClips }
  }, [groupByMedia, items])

  const handleReview = async (nextStatus: VideoClipStatus) => {
    if (!activeClip || savingReview) return
    const prevStatus = activeClip.status
    setSavingReview(true)
    setReviewError(null)
    try {
      const updated = await reviewVideoClipItem(activeClip.id, { status: nextStatus })
      setActiveClip(updated)
      setSiblings((prev) => prev.map((c) => (c.id === updated.id ? updated : c)))
      setItems((prev) => {
        if (statusFilter !== 'ALL' && updated.status !== statusFilter) {
          return prev.filter((c) => c.id !== updated.id)
        }
        return prev.map((c) => (c.id === updated.id ? updated : c))
      })
      if (prevStatus !== updated.status) {
        setCounts((prev) => ({
          ...prev,
          [prevStatus]: Math.max(0, prev[prevStatus] - 1),
          [updated.status]: prev[updated.status] + 1,
        }))
      }
    } catch (reason: unknown) {
      setReviewError(errorMessage(reason))
    } finally {
      setSavingReview(false)
    }
  }

  const hasNextReview = useMemo(() => {
    if (!activeClip) return false
    if (items.some((item) => item.status === 'REVIEW_NEEDED' && item.id !== activeClip.id)) {
      return true
    }
    const remainingOther =
      counts.REVIEW_NEEDED - (activeClip.status === 'REVIEW_NEEDED' ? 1 : 0)
    return remainingOther > 0
  }, [activeClip, items, counts.REVIEW_NEEDED])

  const handleNextReview = async () => {
    if (!activeClip) return
    setReviewError(null)
    const currentIndex = items.findIndex((item) => item.id === activeClip.id)
    const ordered =
      currentIndex >= 0
        ? [...items.slice(currentIndex + 1), ...items.slice(0, currentIndex)]
        : items
    const nextInList = ordered.find(
      (item) => item.status === 'REVIEW_NEEDED' && item.id !== activeClip.id,
    )
    if (nextInList) {
      setActiveClip(nextInList)
      return
    }
    try {
      const result = await searchVideoClips({
        status: 'REVIEW_NEEDED',
        limit: 100,
      })
      setCounts(result.counts)
      const fallback = result.items.find((item) => item.id !== activeClip.id)
      if (fallback) {
        setActiveClip(fallback)
      }
    } catch (reason: unknown) {
      setReviewError(errorMessage(reason))
    }
  }

  const statusTabs: Array<{ key: StatusFilter; label: string; count: number }> = [
    { key: 'ALL', label: '全部', count: counts.ALL },
    { key: 'REVIEW_NEEDED', label: '待核', count: counts.REVIEW_NEEDED },
    { key: 'APPROVED', label: '通过', count: counts.APPROVED },
    { key: 'EXCLUDED', label: '排除', count: counts.EXCLUDED },
  ]

  return (
    <div className="vc-page">
      {/* Top Single-Row Compact Toolbar */}
      <header className="vc-toolbar">
        <div className="vc-search-wrap">
          <input
            type="search"
            className="vc-search-input"
            value={queryInput}
            onChange={(event) => setQueryInput(event.target.value)}
            onKeyDown={(event) => {
              if (event.key === 'Enter') {
                setDebouncedQuery(queryInput.trim())
              }
            }}
            placeholder="搜菜名 / 描述 / 原片"
            aria-label="搜菜名 / 描述 / 原片"
          />
          {queryInput ? (
            <button
              type="button"
              className="vc-search-clear"
              aria-label="清空搜索"
              onClick={() => {
                setQueryInput('')
                setDebouncedQuery('')
              }}
            >
              ×
            </button>
          ) : null}
        </div>

        <div className="vc-status-segment" role="tablist" aria-label="审核状态">
          {statusTabs.map((tab) => (
            <button
              key={tab.key}
              type="button"
              role="tab"
              aria-selected={statusFilter === tab.key}
              className={`vc-seg-btn${statusFilter === tab.key ? ' is-active' : ''}`}
              onClick={() => setStatusFilter(tab.key)}
            >
              <span>{tab.label}</span>
              <span className="vc-seg-count tnum">{tab.count}</span>
            </button>
          ))}
        </div>

        <select
          className="vc-select"
          value={roleFilter}
          onChange={(event) => setRoleFilter(event.target.value as VideoClipRole | '')}
          aria-label="按用途筛选"
        >
          <option value="">全部用途</option>
          {ROLE_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>

        <select
          className="vc-select"
          value={cropFilter}
          onChange={(event) => setCropFilter(event.target.value as VideoClipVerticalCrop | '')}
          aria-label="按竖裁筛选"
        >
          <option value="">全部竖裁</option>
          {CROP_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>

        <select
          className="vc-select"
          value={speechFilter}
          onChange={(event) => setSpeechFilter(event.target.value as SpeechFilter)}
          aria-label="按口播筛选"
        >
          {SPEECH_OPTIONS.map((opt) => (
            <option key={opt.value} value={opt.value}>
              {opt.label}
            </option>
          ))}
        </select>

        <label className="vc-check-label vc-toolbar-check">
          <input
            type="checkbox"
            checked={groupByMedia}
            onChange={(event) => setGroupByMedia(event.target.checked)}
          />
          <span>按原片分组</span>
        </label>
      </header>

      {error ? <div className="vc-error-bar">{error}</div> : null}

      {loading ? (
        <div className="vc-empty">正在加载视频切片…</div>
      ) : items.length === 0 ? (
        <div className="vc-empty">暂无匹配的视频切片</div>
      ) : groupByMedia && groupedByMedia.multiSections.length > 0 ? (
        <div className="vc-groups">
          {groupedByMedia.multiSections.map((group) => (
            <section key={group.mediaKey} className="vc-group-block">
              <div className="vc-group-header">{group.mediaKey}</div>
              <div className="vc-grid">
                {group.clips.map((clip) => (
                  <VideoClipCard
                    key={clip.id}
                    clip={clip}
                    selected={activeClip?.id === clip.id}
                    onSelect={(item) => {
                      setReviewError(null)
                      setActiveClip(item)
                    }}
                  />
                ))}
              </div>
            </section>
          ))}
          {groupedByMedia.singleClips.length > 0 ? (
            <section className="vc-group-block">
              <div className="vc-group-header vc-group-header-single">单段原片</div>
              <div className="vc-grid">
                {groupedByMedia.singleClips.map((clip) => (
                  <VideoClipCard
                    key={clip.id}
                    clip={clip}
                    selected={activeClip?.id === clip.id}
                    onSelect={(item) => {
                      setReviewError(null)
                      setActiveClip(item)
                    }}
                  />
                ))}
              </div>
            </section>
          ) : null}
        </div>
      ) : (
        <div className="vc-grid">
          {(groupByMedia ? groupedByMedia.singleClips : items).map((clip) => (
            <VideoClipCard
              key={clip.id}
              clip={clip}
              selected={activeClip?.id === clip.id}
              onSelect={(item) => {
                setReviewError(null)
                setActiveClip(item)
              }}
            />
          ))}
        </div>
      )}

      {activeClip ? (
        <VideoClipDrawer
          key={activeClip.id}
          clip={activeClip}
          siblings={siblings}
          saving={savingReview}
          error={reviewError}
          hasNextReview={hasNextReview}
          onClose={() => {
            setReviewError(null)
            setActiveClip(null)
            setSiblings([])
          }}
          onSelectClip={(item) => {
            setReviewError(null)
            setActiveClip(item)
          }}
          onReview={(status) => void handleReview(status)}
          onNextReview={() => void handleNextReview()}
        />
      ) : null}
    </div>
  )
}
