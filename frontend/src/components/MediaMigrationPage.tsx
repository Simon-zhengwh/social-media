import { useCallback, useEffect, useMemo, useRef, useState } from 'react'

import {
  ApiError,
  cancelMediaMigrationJob,
  getMediaMigrationDefaults,
  getMediaMigrationJob,
  getMediaMigrationJobLogs,
  getTemplateTaggingStatus,
  listMediaMigrationJobs,
  mediaMigrationEventsUrl,
  mediaMigrationReportUrl,
  previewMediaMigration,
  readOrcaCookie,
  retryFailedMediaMigrationJob,
  startMediaMigrationJob,
  verifyMediaMigrationAuth,
  type BrandSettingsDiff,
  type MediaMigrationItem,
  type MediaMigrationJob,
  type MediaMigrationJobSummary,
  type MediaMigrationLogEntry,
  type MediaMigrationPayload,
  type MediaMigrationPreview,
  type SideAuthInfo,
  type SyncModuleKey,
  type SyncModulesConfig,
  type TemplateTaggingStatusResponse,
} from '../api'
import './MediaMigrationPage.css'

/** Non-sensitive form preferences only: sessions are never stored in browser storage. */
const FORM_STORAGE_KEY = 'media-migration-form'
const OLD_PROD_DEFAULT = 'https://am.connexup.com'
const DEFAULT_PROD_URL = 'https://am.connexup.net'
const DEFAULT_UAT_URL = 'https://am.connexup-uat.net'
const FALLBACK_POLL_MS = 1800
const MAX_VISIBLE_LOGS = 1000
const MAX_VISIBLE_ITEMS = 300

type ModuleScopeMode = 'custom' | 'all'
type LogStatusFilter = 'all' | 'ok' | 'skipped' | 'failed'
type LogLevelFilter = 'all' | 'info' | 'warn' | 'error'
type ItemStatusFilter = 'all' | 'planned' | 'refresh' | 'succeeded' | 'skipped' | 'failed'
type PendingSyncTarget = { kind: 'selected' } | { kind: 'single'; module: SyncModuleKey }

type StoredForm = {
  uat_base_url: string
  uat_merchant_id: string
  uat_merchant_name: string
  prod_base_url: string
  prod_merchant_id: string
  prod_merchant_name: string
}

const MODULE_META: Array<{ key: SyncModuleKey; title: string; shortLabel: string }> = [
  { key: 'images', title: '1. Media Library 图片', shortLabel: '图片' },
  { key: 'videos', title: '2. 视频 + 16 维视频切片', shortLabel: '视频' },
  { key: 'templates', title: '3. 海报模板', shortLabel: '模板' },
  { key: 'brand_style', title: '4. Brand Style', shortLabel: 'Brand Style' },
]

const MODULE_LABELS: Record<string, string> = {
  images: '图片',
  videos: '视频',
  templates: '模板',
  brand_style: 'Brand Style',
  system: '系统',
}

const JOB_LABEL: Record<string, string> = {
  queued: '排队中',
  running: '同步中',
  succeeded: '已完成',
  partial: '部分完成',
  failed: '失败',
  cancelled: '已停止',
}

const ITEM_STATUS_LABEL: Record<string, string> = {
  planned: '待同步',
  planned_update: '待更新',
  planned_clips_refresh: '待刷新切片',
  planned_resume_clips: '续传切片',
  needs_metadata_update: '待刷新名称/标签',
  skipped_ledger: '已同步',
  skipped_target_deleted: 'Prod 已删跳过',
  skipped_same_name: '同名跳过',
  skipped_duplicate_hash: '内容去重跳过',
  skipped_overwrite_guard: '未确认覆盖',
  uploaded: '已同步',
  updated: '已更新',
  metadata_updated: '已刷新元数据',
  clips_refreshed: '已刷新切片',
  failed: '失败',
}

const NO_ITEMS: MediaMigrationItem[] = []

function errorText(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return '请求失败，请稍后重试'
}

function normalizeStoredProdUrl(raw: string): string {
  const cleaned = raw.trim().replace(/\/+$/, '')
  if (!cleaned || cleaned.toLowerCase() === OLD_PROD_DEFAULT) {
    return DEFAULT_PROD_URL
  }
  return cleaned
}

function readStoredForm(): Partial<StoredForm> {
  try {
    const raw = window.sessionStorage.getItem(FORM_STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as Partial<StoredForm>
    const pick = (value: unknown) => (typeof value === 'string' ? value : '')
    const rawProd = pick(parsed.prod_base_url)
    const fixedProd = rawProd ? normalizeStoredProdUrl(rawProd) : ''
    if (rawProd && fixedProd !== rawProd) {
      try {
        window.sessionStorage.setItem(
          FORM_STORAGE_KEY,
          JSON.stringify({ ...parsed, prod_base_url: fixedProd }),
        )
      } catch {
        // Ignore storage write failure.
      }
    }
    return {
      uat_base_url: pick(parsed.uat_base_url),
      uat_merchant_id: pick(parsed.uat_merchant_id),
      uat_merchant_name: pick(parsed.uat_merchant_name),
      prod_base_url: fixedProd,
      prod_merchant_id: pick(parsed.prod_merchant_id),
      prod_merchant_name: pick(parsed.prod_merchant_name),
    }
  } catch {
    return {}
  }
}

function storeForm(form: StoredForm) {
  try {
    window.sessionStorage.setItem(FORM_STORAGE_KEY, JSON.stringify(form))
  } catch {
    // Ignore storage unavailability in private windows.
  }
}

function formatTime(value: string | null): string {
  if (!value) return ''
  return value.replace('T', ' ').replace('Z', '').slice(0, 19)
}

function formatLogClock(value: string | null): string {
  if (!value) return '--:--:--'
  const idx = value.indexOf('T')
  if (idx >= 0) return value.slice(idx + 1, idx + 9)
  return value.slice(11, 19)
}

function isValidCustomLimit(text: string): boolean {
  const trimmed = text.trim()
  if (!/^\d+$/.test(trimmed)) return false
  const parsed = Number.parseInt(trimmed, 10)
  return Number.isSafeInteger(parsed) && parsed >= 1
}

function parsePositiveLimit(mode: ModuleScopeMode, text: string): number {
  if (mode === 'all') return 0
  if (!isValidCustomLimit(text)) return 0
  return Number.parseInt(text.trim(), 10)
}

function matchesItemFilter(item: MediaMigrationItem, filter: ItemStatusFilter): boolean {
  if (filter === 'all') return true
  if (filter === 'planned') return item.status === 'planned'
  if (filter === 'refresh') {
    return (
      item.status === 'planned_update' ||
      item.status === 'planned_clips_refresh' ||
      item.status === 'planned_resume_clips' ||
      item.status === 'needs_metadata_update'
    )
  }
  if (filter === 'succeeded') {
    return (
      item.status === 'uploaded' ||
      item.status === 'updated' ||
      item.status === 'metadata_updated' ||
      item.status === 'clips_refreshed'
    )
  }
  if (filter === 'skipped') {
    return (
      item.status === 'skipped_ledger' ||
      item.status === 'skipped_target_deleted' ||
      item.status === 'skipped_same_name' ||
      item.status === 'skipped_duplicate_hash' ||
      item.status === 'skipped_overwrite_guard'
    )
  }
  return item.status === 'failed'
}

function logIcon(status: MediaMigrationLogEntry['status'], level: MediaMigrationLogEntry['level']): string {
  if (status === 'failed' || level === 'error') return '✗'
  if (status === 'skipped') return '⊘'
  if (level === 'warn') return '⚠'
  if (status === 'progress') return '⋯'
  return '✓'
}

function formatFontSummary(fonts: Record<string, unknown> | null): string {
  if (!fonts || Object.keys(fonts).length === 0) return '未配置'
  const langs = Object.keys(fonts).filter((k) => fonts[k])
  return langs.length > 0 ? langs.map((l) => l.toUpperCase()).join(' / ') : '未配置'
}

function BrandDiffPanel({ diff }: { diff: BrandSettingsDiff }) {
  return (
    <div className="mm-brand-diff">
      <div className="mm-brand-diff-meta">
        <span>
          Logo / 参考图复用：<strong>{diff.reused_assets}</strong> 张免重传，
          <strong>{diff.upload_needed_assets}</strong> 张需无损补传
        </span>
        {diff.prod_has_existing_config ? (
          <span className="mm-badge is-warn">Prod 已有配置</span>
        ) : (
          <span className="mm-badge is-ok">Prod 尚未配置</span>
        )}
      </div>
      <div className="mm-brand-diff-grid">
        <div className="mm-brand-col">
          <h4>Prod 当前配置</h4>
          <dl>
            <dt>Logo 数量</dt>
            <dd>{diff.prod.logo_count} 张</dd>
            <dt>品牌色</dt>
            <dd className="mm-swatches">
              {diff.prod.brand_colors.length > 0
                ? diff.prod.brand_colors.map((hex) => (
                    <span key={hex} className="mm-swatch" title={hex}>
                      <i style={{ background: hex }} />
                      {hex}
                    </span>
                  ))
                : '无'}
            </dd>
            <dt>品牌字体</dt>
            <dd>{formatFontSummary(diff.prod.brand_fonts)}</dd>
            <dt>Logo 位置 / 比例</dt>
            <dd>
              {diff.prod.logo_position || '默认'} /{' '}
              {diff.prod.logo_size_percent != null ? `${diff.prod.logo_size_percent}%` : '默认'}
            </dd>
          </dl>
        </div>
        <div className="mm-brand-col">
          <h4>UAT 目标配置（将写入）</h4>
          <dl>
            <dt>Logo 数量</dt>
            <dd>{diff.uat.logo_count} 张</dd>
            <dt>品牌色</dt>
            <dd className="mm-swatches">
              {diff.uat.brand_colors.length > 0
                ? diff.uat.brand_colors.map((hex) => (
                    <span key={hex} className="mm-swatch" title={hex}>
                      <i style={{ background: hex }} />
                      {hex}
                    </span>
                  ))
                : '无'}
            </dd>
            <dt>品牌字体</dt>
            <dd>{formatFontSummary(diff.uat.brand_fonts)}</dd>
            <dt>Logo 位置 / 比例</dt>
            <dd>
              {diff.uat.logo_position || '默认'} /{' '}
              {diff.uat.logo_size_percent != null ? `${diff.uat.logo_size_percent}%` : '默认'}
            </dd>
          </dl>
        </div>
      </div>
    </div>
  )
}

export default function MediaMigrationPage() {
  const [stored] = useState(readStoredForm)

  // Connection & Merchant matching state (cookies strictly in memory).
  const [uatBaseUrl, setUatBaseUrl] = useState(stored.uat_base_url || DEFAULT_UAT_URL)
  const [uatMerchantId, setUatMerchantId] = useState(stored.uat_merchant_id || '')
  const [uatMerchantName, setUatMerchantName] = useState(stored.uat_merchant_name || '')
  const [uatCookie, setUatCookie] = useState('')
  const [uatAuth, setUatAuth] = useState<SideAuthInfo | null>(null)
  const [uatSearch, setUatSearch] = useState('')

  const [prodBaseUrl, setProdBaseUrl] = useState(stored.prod_base_url || DEFAULT_PROD_URL)
  const [prodMerchantId, setProdMerchantId] = useState(stored.prod_merchant_id || '')
  const [prodMerchantName, setProdMerchantName] = useState(stored.prod_merchant_name || '')
  const [prodCookie, setProdCookie] = useState('')
  const [prodAuth, setProdAuth] = useState<SideAuthInfo | null>(null)
  const [prodSearch, setProdSearch] = useState('')

  const [showCookies, setShowCookies] = useState(false)
  const [notice, setNotice] = useState<string | null>(null)
  const [error, setError] = useState<string | null>(null)
  const [busy, setBusy] = useState<
    | null
    | 'auth'
    | 'orca-uat'
    | 'orca-prod'
    | 'tagging'
    | 'preview'
    | 'start'
    | 'cancel'
    | 'retry'
    | 'history'
  >(null)

  // 4 Module selections & safe default engineering options (tucked inside collapsible Advanced Options)
  const [imgEnabled, setImgEnabled] = useState(true)
  const [imgScope, setImgScope] = useState<ModuleScopeMode>('custom')
  const [imgLimitText, setImgLimitText] = useState('5')
  const [imgPreserveOriginal, setImgPreserveOriginal] = useState(true)
  const [imgAllowCompress, setImgAllowCompress] = useState(false)
  const [imgAllowTranscode, setImgAllowTranscode] = useState(true)
  const [imgSkipSameName, setImgSkipSameName] = useState(false)
  const [imgSyncMetadata, setImgSyncMetadata] = useState(true)

  const [vidEnabled, setVidEnabled] = useState(true)
  const [vidScope, setVidScope] = useState<ModuleScopeMode>('custom')
  const [vidLimitText, setVidLimitText] = useState('2')
  const [vidPreferCloud, setVidPreferCloud] = useState(true)
  const [vidSyncClips, setVidSyncClips] = useState(true)
  const [vidRefreshClips, setVidRefreshClips] = useState(true)

  const [tplEnabled, setTplEnabled] = useState(true)
  const [tplScope, setTplScope] = useState<ModuleScopeMode>('custom')
  const [tplLimitText, setTplLimitText] = useState('5')
  const [tplPreferCloud, setTplPreferCloud] = useState(true)
  const [tplSkipSameNameSize, setTplSkipSameNameSize] = useState(false)
  const [taggingStatus, setTaggingStatus] = useState<TemplateTaggingStatusResponse | null>(null)

  const [brdEnabled, setBrdEnabled] = useState(true)
  const [brdSyncSettings, setBrdSyncSettings] = useState(true)
  const [brdSyncStyles, setBrdSyncStyles] = useState(true)
  const [brdOverwriteSettings, setBrdOverwriteSettings] = useState(false)
  const [brdSkipSameStyleName, setBrdSkipSameStyleName] = useState(false)

  // Global safety options + collapsible advanced drawer (collapsed by default)
  const [skipTargetDeleted, setSkipTargetDeleted] = useState(true)
  const [force, setForce] = useState(false)
  const [showAdvanced, setShowAdvanced] = useState(false)

  // Preview, Job, Logs, History
  const [preview, setPreview] = useState<MediaMigrationPreview | null>(null)
  const [showBrandDiff, setShowBrandDiff] = useState(false)
  const [job, setJob] = useState<MediaMigrationJob | null>(null)
  const [logs, setLogs] = useState<MediaMigrationLogEntry[]>([])
  const [history, setHistory] = useState<MediaMigrationJobSummary[]>([])
  const [historyOpen, setHistoryOpen] = useState(false)

  // Log & item filters
  const [logStatusFilter, setLogStatusFilter] = useState<LogStatusFilter>('all')
  const [logLevelFilter, setLogLevelFilter] = useState<LogLevelFilter>('all')
  const [logModuleFilter, setLogModuleFilter] = useState<string>('all')
  const [autoScrollLogs, setAutoScrollLogs] = useState(true)

  const [showItemTable, setShowItemTable] = useState(false)
  const [itemStatusFilter, setItemStatusFilter] = useState<ItemStatusFilter>('all')
  const [itemModuleFilter, setItemModuleFilter] = useState<string>('all')

  // Confirmation modals
  const [pendingTarget, setPendingTarget] = useState<PendingSyncTarget | null>(null)
  const [mismatchConfirmOpen, setMismatchConfirmOpen] = useState(false)
  const [brandOverwriteModalOpen, setBrandOverwriteModalOpen] = useState(false)

  const lastSeqRef = useRef(0)
  const logBoxRef = useRef<HTMLDivElement | null>(null)
  const sseRef = useRef<EventSource | null>(null)
  const pollTimerRef = useRef<number | null>(null)

  useEffect(() => {
    storeForm({
      uat_base_url: uatBaseUrl,
      uat_merchant_id: uatMerchantId,
      uat_merchant_name: uatMerchantName,
      prod_base_url: prodBaseUrl,
      prod_merchant_id: prodMerchantId,
      prod_merchant_name: prodMerchantName,
    })
  }, [uatBaseUrl, uatMerchantId, uatMerchantName, prodBaseUrl, prodMerchantId, prodMerchantName])

  useEffect(() => {
    let cancelled = false
    getMediaMigrationDefaults()
      .then((defaults) => {
        if (cancelled) return
        setUatBaseUrl((cur) => cur || defaults.uat_base_url || DEFAULT_UAT_URL)
        setProdBaseUrl((cur) => {
          const clean = cur.trim().replace(/\/+$/, '')
          if (!clean || clean.toLowerCase() === OLD_PROD_DEFAULT) {
            return defaults.prod_base_url || DEFAULT_PROD_URL
          }
          return clean
        })
      })
      .catch((reason: unknown) => {
        if (!cancelled) setError(errorText(reason))
      })
    return () => {
      cancelled = true
    }
  }, [])

  const loadHistory = useCallback(async (uatId = '', prodId = '') => {
    try {
      const rows = await listMediaMigrationJobs({ uatMerchantId: uatId, prodMerchantId: prodId })
      setHistory(rows)
    } catch {
      // History is non-blocking.
    }
  }, [])

  useEffect(() => {
    void loadHistory()
  }, [loadHistory])

  const appendLogs = useCallback((incoming: MediaMigrationLogEntry[]) => {
    if (!incoming.length) return
    setLogs((prev) => {
      const seen = new Set(prev.map((e) => e.seq))
      const merged = [...prev]
      for (const entry of incoming) {
        if (!seen.has(entry.seq)) {
          seen.add(entry.seq)
          merged.push(entry)
          if (entry.seq > lastSeqRef.current) lastSeqRef.current = entry.seq
        }
      }
      if (merged.length > MAX_VISIBLE_LOGS) {
        return merged.slice(merged.length - MAX_VISIBLE_LOGS)
      }
      return merged
    })
  }, [])

  useEffect(() => {
    if (autoScrollLogs && logBoxRef.current) {
      logBoxRef.current.scrollTop = logBoxRef.current.scrollHeight
    }
  }, [logs, autoScrollLogs])

  const jobId = job?.job_id ?? ''
  const jobStatus = job?.status ?? ''
  const jobActive = jobStatus === 'queued' || jobStatus === 'running'

  // Live SSE log/progress subscription with automatic polling fallback.
  useEffect(() => {
    if (!jobId || !jobActive) return
    let cancelled = false

    const stopPolling = () => {
      if (pollTimerRef.current !== null) {
        window.clearInterval(pollTimerRef.current)
        pollTimerRef.current = null
      }
    }

    const startFallbackPolling = () => {
      if (pollTimerRef.current !== null || cancelled) return
      const poll = async () => {
        try {
          const next = await getMediaMigrationJob(jobId, {
            afterSeq: lastSeqRef.current,
            includeItems: true,
          })
          if (cancelled) return
          if (next.logs && next.logs.length > 0) appendLogs(next.logs)
          setJob(next)
          if (next.status !== 'queued' && next.status !== 'running') {
            stopPolling()
            void loadHistory(next.uat_merchant_id, next.prod_merchant_id)
          }
        } catch (reason: unknown) {
          if (!cancelled) setError(errorText(reason))
        }
      }
      pollTimerRef.current = window.setInterval(() => void poll(), FALLBACK_POLL_MS)
    }

    if (typeof window.EventSource === 'function') {
      const es = new EventSource(mediaMigrationEventsUrl(jobId, lastSeqRef.current))
      sseRef.current = es

      es.addEventListener('log', (event) => {
        if (cancelled) return
        try {
          const entry = JSON.parse((event as MessageEvent).data) as MediaMigrationLogEntry
          appendLogs([entry])
        } catch {
          // Ignore malformed event.
        }
      })

      es.addEventListener('progress', (event) => {
        if (cancelled) return
        try {
          const data = JSON.parse((event as MessageEvent).data) as Partial<MediaMigrationJob>
          setJob((prev) =>
            prev
              ? {
                  ...prev,
                  status: data.status ?? prev.status,
                  current: data.current ?? prev.current,
                  current_module: data.current_module ?? prev.current_module,
                  current_step: data.current_step ?? prev.current_step,
                  current_progress_pct: data.current_progress_pct ?? prev.current_progress_pct,
                  counters: data.counters ? { ...prev.counters, ...data.counters } : prev.counters,
                  module_states: data.module_states ?? prev.module_states,
                }
              : prev,
          )
        } catch {
          // Ignore malformed event.
        }
      })

      es.addEventListener('module_done', (event) => {
        if (cancelled) return
        try {
          const data = JSON.parse((event as MessageEvent).data) as {
            module: SyncModuleKey
            status: string
            counters?: MediaMigrationJob['counters']
            error?: string | null
          }
          setJob((prev) => {
            if (!prev) return prev
            return {
              ...prev,
              module_states: {
                ...(prev.module_states ?? {}),
                [data.module]: {
                  ...(prev.module_states?.[data.module] ?? {
                    status: data.status,
                    counters: {},
                    started_at: null,
                    finished_at: null,
                    error: null,
                  }),
                  status: data.status,
                  counters: data.counters ?? prev.module_states?.[data.module]?.counters ?? {},
                  error: data.error ?? null,
                },
              },
            }
          })
        } catch {
          // Ignore malformed event.
        }
      })

      es.addEventListener('job_done', () => {
        if (cancelled) return
        es.close()
        sseRef.current = null
        stopPolling()
        void getMediaMigrationJob(jobId, { includeItems: true })
          .then((finalJob) => {
            if (cancelled) return
            setJob(finalJob)
            void loadHistory(finalJob.uat_merchant_id, finalJob.prod_merchant_id)
          })
          .catch(() => {})
      })

      es.onerror = () => {
        if (cancelled) return
        es.close()
        sseRef.current = null
        startFallbackPolling()
      }
    } else {
      startFallbackPolling()
    }

    return () => {
      cancelled = true
      if (sseRef.current) {
        sseRef.current.close()
        sseRef.current = null
      }
      stopPolling()
    }
  }, [jobId, jobActive, appendLogs, loadHistory])

  const filteredUatMerchants = useMemo(() => {
    const list = uatAuth?.merchants ?? []
    const q = uatSearch.trim().toLowerCase()
    if (!q) return list
    return list.filter(
      (m) => m.name.toLowerCase().includes(q) || m.merchant_id.toLowerCase().includes(q),
    )
  }, [uatAuth, uatSearch])

  const filteredProdMerchants = useMemo(() => {
    const list = prodAuth?.merchants ?? []
    const q = prodSearch.trim().toLowerCase()
    if (!q) return list
    return list.filter(
      (m) => m.name.toLowerCase().includes(q) || m.merchant_id.toLowerCase().includes(q),
    )
  }, [prodAuth, prodSearch])

  const buildModulesConfig = useCallback(
    (onlyModule?: SyncModuleKey, overwriteBrandOverride?: boolean): SyncModulesConfig => {
      const enabledFor = (key: SyncModuleKey, current: boolean) =>
        onlyModule ? onlyModule === key : current
      return {
        images: {
          enabled: enabledFor('images', imgEnabled),
          limit: parsePositiveLimit(imgScope, imgLimitText),
          preserve_original: imgPreserveOriginal,
          allow_compress_oversize: imgAllowCompress,
          allow_transcode_unsupported: imgAllowTranscode,
          skip_same_name: imgSkipSameName,
          sync_metadata_changes: imgSyncMetadata,
        },
        videos: {
          enabled: enabledFor('videos', vidEnabled),
          limit: parsePositiveLimit(vidScope, vidLimitText),
          prefer_cloud_copy: vidPreferCloud,
          sync_clips: vidSyncClips,
          refresh_changed_clips: vidRefreshClips,
        },
        templates: {
          enabled: enabledFor('templates', tplEnabled),
          limit: parsePositiveLimit(tplScope, tplLimitText),
          prefer_cloud_copy: tplPreferCloud,
          skip_same_name_size: tplSkipSameNameSize,
        },
        brand_style: {
          enabled: enabledFor('brand_style', brdEnabled),
          sync_settings: brdSyncSettings,
          sync_styles: brdSyncStyles,
          overwrite_poster_settings:
            overwriteBrandOverride !== undefined ? overwriteBrandOverride : brdOverwriteSettings,
          skip_same_style_name: brdSkipSameStyleName,
        },
      }
    },
    [
      imgEnabled,
      imgScope,
      imgLimitText,
      imgPreserveOriginal,
      imgAllowCompress,
      imgAllowTranscode,
      imgSkipSameName,
      imgSyncMetadata,
      vidEnabled,
      vidScope,
      vidLimitText,
      vidPreferCloud,
      vidSyncClips,
      vidRefreshClips,
      tplEnabled,
      tplScope,
      tplLimitText,
      tplPreferCloud,
      tplSkipSameNameSize,
      brdEnabled,
      brdSyncSettings,
      brdSyncStyles,
      brdOverwriteSettings,
      brdSkipSameStyleName,
    ],
  )

  const selectedCount =
    (imgEnabled ? 1 : 0) + (vidEnabled ? 1 : 0) + (tplEnabled ? 1 : 0) + (brdEnabled ? 1 : 0)

  const buildPayload = useCallback(
    (
      options: { onlyModule?: SyncModuleKey; overwriteBrandOverride?: boolean } = {},
    ): MediaMigrationPayload => {
      const { onlyModule, overwriteBrandOverride } = options
      return {
        uat_base_url: uatBaseUrl.trim(),
        uat_merchant_id: uatMerchantId.trim(),
        uat_merchant_name: uatMerchantName.trim(),
        uat_cookie: uatCookie.trim(),
        prod_base_url: prodBaseUrl.trim(),
        prod_merchant_id: prodMerchantId.trim(),
        prod_merchant_name: prodMerchantName.trim(),
        prod_cookie: prodCookie.trim(),
        skip_same_name: imgSkipSameName,
        force,
        reupload_deleted: !skipTargetDeleted,
        prefer_cloud_copy: vidPreferCloud || tplPreferCloud,
        trigger_mode: onlyModule
          ? 'single_module'
          : selectedCount === 1
            ? 'single_module'
            : 'multi_module',
        modules: buildModulesConfig(onlyModule, overwriteBrandOverride),
      }
    },
    [
      uatBaseUrl,
      uatMerchantId,
      uatMerchantName,
      uatCookie,
      prodBaseUrl,
      prodMerchantId,
      prodMerchantName,
      prodCookie,
      imgSkipSameName,
      force,
      skipTargetDeleted,
      vidPreferCloud,
      tplPreferCloud,
      selectedCount,
      buildModulesConfig,
    ],
  )

  const imgLimitInvalid = imgScope === 'custom' && !isValidCustomLimit(imgLimitText)
  const vidLimitInvalid = vidScope === 'custom' && !isValidCustomLimit(vidLimitText)
  const tplLimitInvalid = tplScope === 'custom' && !isValidCustomLimit(tplLimitText)

  const invalidLimitModules = useMemo(() => {
    const invalid: string[] = []
    if (imgEnabled && imgLimitInvalid) invalid.push('Media Library 图片')
    if (vidEnabled && vidLimitInvalid) invalid.push('视频 + 16 维视频切片')
    if (tplEnabled && tplLimitInvalid) invalid.push('海报模板')
    return invalid
  }, [imgEnabled, imgLimitInvalid, vidEnabled, vidLimitInvalid, tplEnabled, tplLimitInvalid])

  const limitsValid = invalidLimitModules.length === 0
  const connectionReady = Boolean(
    uatBaseUrl.trim() &&
      uatMerchantId.trim() &&
      uatCookie.trim() &&
      prodBaseUrl.trim() &&
      prodMerchantId.trim() &&
      prodCookie.trim(),
  )

  const resolvedUatName =
    preview?.merchant_check?.uat_merchant_name ||
    uatMerchantName ||
    uatAuth?.merchants.find((m) => m.merchant_id === uatMerchantId)?.name ||
    ''
  const resolvedProdName =
    preview?.merchant_check?.prod_merchant_name ||
    prodMerchantName ||
    prodAuth?.merchants.find((m) => m.merchant_id === prodMerchantId)?.name ||
    ''
  const merchantNameMismatch = Boolean(
    resolvedUatName &&
      resolvedProdName &&
      resolvedUatName.trim().toLowerCase() !== resolvedProdName.trim().toLowerCase(),
  )

  const brandDiff =
    preview?.brand_settings_diff ?? preview?.modules?.brand_style?.settings_diff ?? null

  const isSingleModuleLimitValid = (mod: SyncModuleKey): boolean => {
    if (mod === 'images') return !imgLimitInvalid
    if (mod === 'videos') return !vidLimitInvalid
    if (mod === 'templates') return !tplLimitInvalid
    return true
  }

  const handleSelectAll = () => {
    setImgEnabled(true)
    setVidEnabled(true)
    setTplEnabled(true)
    setBrdEnabled(true)
  }

  const handleClearAll = () => {
    setImgEnabled(false)
    setVidEnabled(false)
    setTplEnabled(false)
    setBrdEnabled(false)
  }

  const handleReadOrca = async (side: 'uat' | 'prod') => {
    const targetUrl = side === 'uat' ? uatBaseUrl.trim() : prodBaseUrl.trim()
    if (!targetUrl) {
      setError(`请先填写 ${side === 'uat' ? 'UAT' : 'Prod'} 地址`)
      return
    }
    setBusy(side === 'uat' ? 'orca-uat' : 'orca-prod')
    setError(null)
    setNotice(null)
    try {
      const res = await readOrcaCookie(targetUrl)
      if (res.found && res.cookie) {
        if (side === 'uat') setUatCookie(res.cookie)
        else setProdCookie(res.cookie)
        setNotice(res.message)
      } else {
        setError(res.message)
      }
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const handleVerifyAuth = async () => {
    if (!uatCookie.trim() && !prodCookie.trim()) {
      setError('请至少粘贴一侧的 AM Console Cookie')
      return
    }
    setBusy('auth')
    setError(null)
    setNotice(null)
    try {
      const res = await verifyMediaMigrationAuth({
        side: 'both',
        uat_base_url: uatBaseUrl.trim(),
        uat_cookie: uatCookie.trim(),
        prod_base_url: prodBaseUrl.trim(),
        prod_cookie: prodCookie.trim(),
      })
      if (res.uat) {
        setUatAuth(res.uat)
        const hit = res.uat.merchants.find((m) => m.merchant_id === uatMerchantId.trim())
        if (hit) setUatMerchantName(hit.name)
      }
      if (res.prod) {
        setProdAuth(res.prod)
        const hit = res.prod.merchants.find((m) => m.merchant_id === prodMerchantId.trim())
        if (hit) setProdMerchantName(hit.name)
      }
      setNotice('双边连接已验证，商户列表已加载')
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const handleRefreshTaggingStatus = async () => {
    if (!prodBaseUrl.trim() || !prodMerchantId.trim() || !prodCookie.trim()) {
      setError('请先填写 Prod 地址、商户与 Cookie')
      return
    }
    setBusy('tagging')
    setError(null)
    try {
      setTaggingStatus(
        await getTemplateTaggingStatus({
          prod_base_url: prodBaseUrl.trim(),
          prod_merchant_id: prodMerchantId.trim(),
          prod_cookie: prodCookie.trim(),
        }),
      )
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const handlePreview = async () => {
    if (selectedCount === 0) {
      setError('请至少勾选 1 个模块，或直接点卡片上的「仅同步此项」')
      return
    }
    if (!limitsValid) {
      setError(
        `请为以下模块的「先同步」数量填写 ≥ 1 的正整数，或切换为「全量」：${invalidLimitModules.join('、')}`,
      )
      return
    }
    setBusy('preview')
    setError(null)
    setNotice(null)
    try {
      const result = await previewMediaMigration(buildPayload())
      setPreview(result)
      if (result.merchant_check?.uat_merchant_name) {
        setUatMerchantName(result.merchant_check.uat_merchant_name)
      }
      if (result.merchant_check?.prod_merchant_name) {
        setProdMerchantName(result.merchant_check.prod_merchant_name)
      }
      const tplCounters = result.modules?.templates?.counters
      if (tplCounters && typeof tplCounters.prod_total === 'number') {
        const tagged = Number(tplCounters.prod_tagged ?? 0)
        setTaggingStatus({
          total: tplCounters.prod_total,
          tagged,
          untagged: Math.max(0, tplCounters.prod_total - tagged),
        })
      }
      if (result.brand_settings_diff) {
        setShowBrandDiff(result.brand_settings_diff.prod_has_existing_config)
      }
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const executeStart = async (
    target: PendingSyncTarget,
    options: { overwriteBrandOverride?: boolean } = {},
  ) => {
    setMismatchConfirmOpen(false)
    setBrandOverwriteModalOpen(false)
    setPendingTarget(null)
    setBusy('start')
    setError(null)
    setNotice(null)
    setLogs([])
    lastSeqRef.current = 0
    try {
      const payload =
        target.kind === 'single'
          ? buildPayload({
              onlyModule: target.module,
              overwriteBrandOverride: options.overwriteBrandOverride,
            })
          : buildPayload({ overwriteBrandOverride: options.overwriteBrandOverride })
      const started = await startMediaMigrationJob(payload)
      setJob(started)
      void loadHistory(started.uat_merchant_id, started.prod_merchant_id)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const requestStart = (target: PendingSyncTarget) => {
    if (target.kind === 'selected') {
      if (selectedCount === 0) {
        setError('请至少勾选 1 个模块，或直接点卡片上的「仅同步此项」')
        return
      }
      if (!limitsValid) {
        setError(
          `请为以下模块的「先同步」数量填写 ≥ 1 的正整数，或切换为「全量」：${invalidLimitModules.join('、')}`,
        )
        return
      }
    } else if (!isSingleModuleLimitValid(target.module)) {
      setError(
        `请为「${MODULE_LABELS[target.module]}」的「先同步」数量填写 ≥ 1 的正整数，或切换为「全量」`,
      )
      return
    }

    if (merchantNameMismatch) {
      setPendingTarget(target)
      setMismatchConfirmOpen(true)
      return
    }
    if (
      target.kind === 'single' &&
      target.module === 'brand_style' &&
      brdSyncSettings &&
      brandDiff?.prod_has_existing_config &&
      !brdOverwriteSettings
    ) {
      setPendingTarget(target)
      setBrandOverwriteModalOpen(true)
      return
    }
    void executeStart(target)
  }

  const handleConfirmMismatch = () => {
    if (!pendingTarget) return
    const target = pendingTarget
    setMismatchConfirmOpen(false)
    if (
      target.kind === 'single' &&
      target.module === 'brand_style' &&
      brdSyncSettings &&
      brandDiff?.prod_has_existing_config &&
      !brdOverwriteSettings
    ) {
      setBrandOverwriteModalOpen(true)
      return
    }
    void executeStart(target)
  }

  const handleCancel = async () => {
    if (!job) return
    setBusy('cancel')
    try {
      setJob(await cancelMediaMigrationJob(job.job_id))
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const handleRetryFailed = async () => {
    if (!job) return
    if (!uatCookie.trim() || !prodCookie.trim()) {
      setError('重试失败项需要双边 AM Console Cookie')
      return
    }
    setBusy('retry')
    setError(null)
    setLogs([])
    lastSeqRef.current = 0
    try {
      // Retry strictly reuses the original job's UAT/Prod scope; only fresh cookies are sent.
      const retried = await retryFailedMediaMigrationJob(job.job_id, {
        uat_cookie: uatCookie.trim(),
        prod_cookie: prodCookie.trim(),
      })
      setJob(retried)
      void loadHistory(retried.uat_merchant_id, retried.prod_merchant_id)
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const handleOpenHistory = async (summary: MediaMigrationJobSummary) => {
    setBusy('history')
    setError(null)
    setHistoryOpen(false)
    try {
      const [detail, logRes] = await Promise.all([
        getMediaMigrationJob(summary.job_id, { includeItems: true }),
        getMediaMigrationJobLogs(summary.job_id, { afterSeq: 0, limit: MAX_VISIBLE_LOGS }),
      ])
      setJob(detail)
      setLogs(logRes.logs)
      lastSeqRef.current = logRes.last_seq
    } catch (reason: unknown) {
      setError(errorText(reason))
    } finally {
      setBusy(null)
    }
  }

  const visibleLogs = useMemo(() => {
    return logs.filter((entry) => {
      if (logLevelFilter !== 'all' && entry.level !== logLevelFilter) return false
      if (logStatusFilter !== 'all' && entry.status !== logStatusFilter) return false
      if (logModuleFilter !== 'all' && entry.module !== logModuleFilter) return false
      return true
    })
  }, [logs, logLevelFilter, logStatusFilter, logModuleFilter])

  const detailItems = job?.items?.length ? job.items : preview?.items ?? NO_ITEMS
  const visibleItems = useMemo(() => {
    return detailItems.filter((item) => {
      if (itemModuleFilter !== 'all' && (item.module ?? 'images') !== itemModuleFilter) return false
      return matchesItemFilter(item, itemStatusFilter)
    })
  }, [detailItems, itemModuleFilter, itemStatusFilter])

  const jobCounters = job?.counters ?? {}
  const jobSucceeded =
    (jobCounters.uploaded ?? 0) +
    (jobCounters.updated ?? 0) +
    (jobCounters.metadata_updated ?? 0) +
    (jobCounters.clips_refreshed ?? 0)
  const jobFailed = jobCounters.failed ?? 0
  const jobTarget = (jobCounters.planned ?? 0) + (jobCounters.pending_refresh ?? 0)
  const overallPct =
    job && !jobActive && job.status === 'succeeded'
      ? 100
      : jobTarget > 0
        ? Math.min(100, Math.round(((jobCounters.done ?? jobSucceeded + jobFailed) / jobTarget) * 100))
        : job?.current_progress_pct ?? 0

  const bannerError = error ?? job?.error ?? null

  return (
    <div className="mm-page">
      <header className="mm-head">
        <div>
          <h1>UAT → Prod 同步</h1>
        </div>
        <div className="mm-head-actions">
          <div className="mm-history-dropdown">
            <button
              type="button"
              className="mm-btn"
              onClick={() => setHistoryOpen((open) => !open)}
            >
              最近同步记录 ({history.length})
            </button>
            {historyOpen ? (
              <div className="mm-history-popover">
                {history.length === 0 ? (
                  <div className="mm-history-empty">暂无历史同步记录</div>
                ) : (
                  history.map((entry) => {
                    const okCount =
                      (entry.counters.uploaded ?? 0) +
                      (entry.counters.updated ?? 0) +
                      (entry.counters.metadata_updated ?? 0) +
                      (entry.counters.clips_refreshed ?? 0)
                    return (
                      <button
                        key={entry.job_id}
                        type="button"
                        className={`mm-history-row${job?.job_id === entry.job_id ? ' is-active' : ''}`}
                        onClick={() => void handleOpenHistory(entry)}
                        disabled={busy !== null}
                      >
                        <span className={`mm-status is-${entry.status}`}>
                          {JOB_LABEL[entry.status] ?? entry.status}
                        </span>
                        <span className="mm-history-time">{formatTime(entry.created_at)}</span>
                        <span className="mm-history-count">
                          成功 {okCount} · 失败 {entry.counters.failed ?? 0}
                        </span>
                        <span className="mm-history-pair">
                          {entry.uat_merchant_name || entry.uat_merchant_id} →{' '}
                          {entry.prod_merchant_name || entry.prod_merchant_id}
                        </span>
                      </button>
                    )
                  })
                )}
              </div>
            ) : null}
          </div>
        </div>
      </header>

      {bannerError ? <div className="mm-banner is-error">{bannerError}</div> : null}
      {notice ? <div className="mm-banner is-info">{notice}</div> : null}

      {/* 1. Connection & Merchant matching */}
      <section className="mm-section">
        <div className="mm-section-head">
          <h2>1. 双边连接与商户匹配</h2>
          <div className="mm-section-tools">
            <label className="mm-check">
              <input
                type="checkbox"
                checked={showCookies}
                onChange={(e) => setShowCookies(e.target.checked)}
              />
              <span>显示 Cookie</span>
            </label>
            <button
              type="button"
              className="mm-btn"
              onClick={() => void handleVerifyAuth()}
              disabled={busy !== null || jobActive || (!uatCookie.trim() && !prodCookie.trim())}
            >
              {busy === 'auth' ? '校验中…' : '校验双边连接并加载商户'}
            </button>
          </div>
        </div>

        <div className="mm-sources">
          <div className="mm-card">
            <div className="mm-card-head">
              <h3>UAT 来源</h3>
              {uatAuth ? (
                <span className="mm-auth-ok">
                  已验证 · {uatAuth.user.user_name} ({uatAuth.total_merchants} 商户)
                </span>
              ) : null}
            </div>
            <label className="mm-field">
              <span>UAT 地址</span>
              <input
                value={uatBaseUrl}
                onChange={(e) => setUatBaseUrl(e.target.value)}
                placeholder={DEFAULT_UAT_URL}
                spellCheck={false}
              />
            </label>
            <div className="mm-field">
              <span>UAT Cookie</span>
              <div className="mm-input-row">
                <input
                  type={showCookies ? 'text' : 'password'}
                  value={uatCookie}
                  onChange={(e) => setUatCookie(e.target.value)}
                  placeholder="AMSessionId=... 或直接粘贴 Session 值"
                  spellCheck={false}
                  autoComplete="off"
                />
                <button
                  type="button"
                  className="mm-btn is-compact"
                  onClick={() => void handleReadOrca('uat')}
                  disabled={busy !== null || jobActive}
                >
                  {busy === 'orca-uat' ? '读取中…' : '从 Orca 读取'}
                </button>
              </div>
            </div>
            {uatAuth && uatAuth.merchants.length > 0 ? (
              <div className="mm-field">
                <span>选择 UAT 商户</span>
                <div className="mm-merchant-picker">
                  <input
                    value={uatSearch}
                    onChange={(e) => setUatSearch(e.target.value)}
                    placeholder="按名称或 ID 过滤…"
                    spellCheck={false}
                  />
                  <select
                    value={uatMerchantId}
                    onChange={(e) => {
                      const mid = e.target.value
                      setUatMerchantId(mid)
                      const m = uatAuth.merchants.find((row) => row.merchant_id === mid)
                      setUatMerchantName(m?.name ?? '')
                    }}
                  >
                    <option value="">请选择 UAT 商户</option>
                    {filteredUatMerchants.map((m) => (
                      <option key={m.merchant_id} value={m.merchant_id}>
                        {m.name} ({m.merchant_id})
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            ) : null}
            <label className="mm-field">
              <span>UAT Merchant ID</span>
              <input
                value={uatMerchantId}
                onChange={(e) => {
                  setUatMerchantId(e.target.value)
                  const m = uatAuth?.merchants.find(
                    (row) => row.merchant_id === e.target.value.trim(),
                  )
                  setUatMerchantName(m?.name ?? '')
                }}
                placeholder="UAT 商户 UUID"
                spellCheck={false}
              />
            </label>
          </div>

          <div className="mm-card">
            <div className="mm-card-head">
              <h3>Prod 目标</h3>
              {prodAuth ? (
                <span className="mm-auth-ok">
                  已验证 · {prodAuth.user.user_name} ({prodAuth.total_merchants} 商户)
                </span>
              ) : null}
            </div>
            <label className="mm-field">
              <span>Prod 地址</span>
              <input
                value={prodBaseUrl}
                onChange={(e) => setProdBaseUrl(e.target.value)}
                placeholder={DEFAULT_PROD_URL}
                spellCheck={false}
              />
            </label>
            <div className="mm-field">
              <span>Prod Cookie</span>
              <div className="mm-input-row">
                <input
                  type={showCookies ? 'text' : 'password'}
                  value={prodCookie}
                  onChange={(e) => setProdCookie(e.target.value)}
                  placeholder="AMSessionId=... 或直接粘贴 Session 值"
                  spellCheck={false}
                  autoComplete="off"
                />
                <button
                  type="button"
                  className="mm-btn is-compact"
                  onClick={() => void handleReadOrca('prod')}
                  disabled={busy !== null || jobActive}
                >
                  {busy === 'orca-prod' ? '读取中…' : '从 Orca 读取'}
                </button>
              </div>
            </div>
            {prodAuth && prodAuth.merchants.length > 0 ? (
              <div className="mm-field">
                <span>选择 Prod 商户</span>
                <div className="mm-merchant-picker">
                  <input
                    value={prodSearch}
                    onChange={(e) => setProdSearch(e.target.value)}
                    placeholder="按名称或 ID 过滤…"
                    spellCheck={false}
                  />
                  <select
                    value={prodMerchantId}
                    onChange={(e) => {
                      const mid = e.target.value
                      setProdMerchantId(mid)
                      const m = prodAuth.merchants.find((row) => row.merchant_id === mid)
                      setProdMerchantName(m?.name ?? '')
                    }}
                  >
                    <option value="">请选择 Prod 商户</option>
                    {filteredProdMerchants.map((m) => (
                      <option key={m.merchant_id} value={m.merchant_id}>
                        {m.name} ({m.merchant_id})
                      </option>
                    ))}
                  </select>
                </div>
              </div>
            ) : null}
            <label className="mm-field">
              <span>Prod Merchant ID</span>
              <input
                value={prodMerchantId}
                onChange={(e) => {
                  setProdMerchantId(e.target.value)
                  const m = prodAuth?.merchants.find(
                    (row) => row.merchant_id === e.target.value.trim(),
                  )
                  setProdMerchantName(m?.name ?? '')
                }}
                placeholder="Prod 商户 UUID"
                spellCheck={false}
              />
            </label>
          </div>
        </div>

        {resolvedUatName || resolvedProdName ? (
          <div className={`mm-merchant-match${merchantNameMismatch ? ' is-warn' : ''}`}>
            <span>
              核对商户：UAT「{resolvedUatName || uatMerchantId}」 → Prod「
              {resolvedProdName || prodMerchantId}」
            </span>
            {merchantNameMismatch ? (
              <strong>双边商户名称不一致，启动前将要求二次确认</strong>
            ) : null}
          </div>
        ) : null}
      </section>

      {/* 2. 4 Clean Module Cards (Single-Module OR Multi-Module Sync) */}
      <section className="mm-section">
        <div className="mm-section-head">
          <h2>2. 选择要同步的内容</h2>
        </div>

        <div className="mm-modules-grid">
          {/* Card 1: Images */}
          <div className={`mm-module-card${imgEnabled ? ' is-selected' : ' is-unselected'}`}>
            <div className="mm-module-head">
              <label className="mm-check is-title">
                <input
                  type="checkbox"
                  checked={imgEnabled}
                  onChange={(e) => setImgEnabled(e.target.checked)}
                  disabled={jobActive}
                />
                <span>1. Media Library 图片</span>
              </label>
              <span className={`mm-pick-pill${imgEnabled ? ' is-on' : ''}`}>
                {imgEnabled ? '已选' : '未选'}
              </span>
            </div>
            <p className="mm-module-summary">
              同步菜品原图、名称与标签（保留原图不压画质，已删项不误补回）
            </p>
            <div className="mm-module-footer">
              <div className="mm-scope" role="group" aria-label="图片同步数量">
                <button
                  type="button"
                  className={`mm-scope-option${imgScope === 'custom' ? ' is-active' : ''}`}
                  onClick={() => setImgScope('custom')}
                  disabled={jobActive}
                >
                  先同步
                </button>
                {imgScope === 'custom' ? (
                  <label className={`mm-scope-count${imgLimitInvalid ? ' is-invalid' : ''}`}>
                    <input
                      type="number"
                      min={1}
                      step={1}
                      value={imgLimitText}
                      onChange={(e) => setImgLimitText(e.target.value)}
                      disabled={jobActive}
                    />
                    <span>张</span>
                  </label>
                ) : null}
                <button
                  type="button"
                  className={`mm-scope-option${imgScope === 'all' ? ' is-active' : ''}`}
                  onClick={() => setImgScope('all')}
                  disabled={jobActive}
                >
                  全量
                </button>
              </div>
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => requestStart({ kind: 'single', module: 'images' })}
                disabled={!connectionReady || imgLimitInvalid || busy !== null || jobActive}
              >
                仅同步此项
              </button>
            </div>
          </div>

          {/* Card 2: Videos + 16D Clips */}
          <div className={`mm-module-card${vidEnabled ? ' is-selected' : ' is-unselected'}`}>
            <div className="mm-module-head">
              <label className="mm-check is-title">
                <input
                  type="checkbox"
                  checked={vidEnabled}
                  onChange={(e) => setVidEnabled(e.target.checked)}
                  disabled={jobActive}
                />
                <span>2. 视频 + 16 维视频切片</span>
              </label>
              <span className={`mm-pick-pill${vidEnabled ? ' is-on' : ''}`}>
                {vidEnabled ? '已选' : '未选'}
              </span>
            </div>
            <p className="mm-module-summary">
              同步原视频、轻量预览版与全部 16 维切片（优先云端直拉）
            </p>
            <div className="mm-module-footer">
              <div className="mm-scope" role="group" aria-label="视频同步数量">
                <button
                  type="button"
                  className={`mm-scope-option${vidScope === 'custom' ? ' is-active' : ''}`}
                  onClick={() => setVidScope('custom')}
                  disabled={jobActive}
                >
                  先同步
                </button>
                {vidScope === 'custom' ? (
                  <label className={`mm-scope-count${vidLimitInvalid ? ' is-invalid' : ''}`}>
                    <input
                      type="number"
                      min={1}
                      step={1}
                      value={vidLimitText}
                      onChange={(e) => setVidLimitText(e.target.value)}
                      disabled={jobActive}
                    />
                    <span>条</span>
                  </label>
                ) : null}
                <button
                  type="button"
                  className={`mm-scope-option${vidScope === 'all' ? ' is-active' : ''}`}
                  onClick={() => setVidScope('all')}
                  disabled={jobActive}
                >
                  全量
                </button>
              </div>
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => requestStart({ kind: 'single', module: 'videos' })}
                disabled={!connectionReady || vidLimitInvalid || busy !== null || jobActive}
              >
                仅同步此项
              </button>
            </div>
          </div>

          {/* Card 3: Poster Templates */}
          <div className={`mm-module-card${tplEnabled ? ' is-selected' : ' is-unselected'}`}>
            <div className="mm-module-head">
              <label className="mm-check is-title">
                <input
                  type="checkbox"
                  checked={tplEnabled}
                  onChange={(e) => setTplEnabled(e.target.checked)}
                  disabled={jobActive}
                />
                <span>3. 海报模板</span>
              </label>
              <span className={`mm-pick-pill${tplEnabled ? ' is-on' : ''}`}>
                {tplEnabled ? '已选' : '未选'}
              </span>
            </div>
            <p className="mm-module-summary">
              同步模板原图，10 维 AI 标签由 Prod 后台自动补齐
            </p>
            <div className="mm-tagging-row">
              <span>
                Prod AI 打标进度：
                <strong>
                  {taggingStatus ? `${taggingStatus.tagged} / ${taggingStatus.total}` : '未查询'}
                </strong>
              </span>
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => void handleRefreshTaggingStatus()}
                disabled={busy !== null || !prodMerchantId.trim() || !prodCookie.trim()}
              >
                {busy === 'tagging' ? '查询中…' : '刷新'}
              </button>
            </div>
            <div className="mm-module-footer">
              <div className="mm-scope" role="group" aria-label="模板同步数量">
                <button
                  type="button"
                  className={`mm-scope-option${tplScope === 'custom' ? ' is-active' : ''}`}
                  onClick={() => setTplScope('custom')}
                  disabled={jobActive}
                >
                  先同步
                </button>
                {tplScope === 'custom' ? (
                  <label className={`mm-scope-count${tplLimitInvalid ? ' is-invalid' : ''}`}>
                    <input
                      type="number"
                      min={1}
                      step={1}
                      value={tplLimitText}
                      onChange={(e) => setTplLimitText(e.target.value)}
                      disabled={jobActive}
                    />
                    <span>张</span>
                  </label>
                ) : null}
                <button
                  type="button"
                  className={`mm-scope-option${tplScope === 'all' ? ' is-active' : ''}`}
                  onClick={() => setTplScope('all')}
                  disabled={jobActive}
                >
                  全量
                </button>
              </div>
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => requestStart({ kind: 'single', module: 'templates' })}
                disabled={!connectionReady || tplLimitInvalid || busy !== null || jobActive}
              >
                仅同步此项
              </button>
            </div>
          </div>

          {/* Card 4: Brand Style */}
          <div className={`mm-module-card${brdEnabled ? ' is-selected' : ' is-unselected'}`}>
            <div className="mm-module-head">
              <label className="mm-check is-title">
                <input
                  type="checkbox"
                  checked={brdEnabled}
                  onChange={(e) => setBrdEnabled(e.target.checked)}
                  disabled={jobActive}
                />
                <span>4. Brand Style</span>
              </label>
              <span className={`mm-pick-pill${brdEnabled ? ' is-on' : ''}`}>
                {brdEnabled ? '已选' : '未选'}
              </span>
            </div>
            <p className="mm-module-summary">
              同步 Logo、品牌色、双语字体与平台风格（自动复用已迁图）
            </p>
            {brandDiff?.prod_has_existing_config ? (
              <div className="mm-brand-guard">
                <span>检测到 Prod 已有品牌配置，默认跳过不覆盖</span>
                <label className="mm-check is-warn">
                  <input
                    type="checkbox"
                    checked={brdOverwriteSettings}
                    onChange={(e) => setBrdOverwriteSettings(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>确认覆盖 Prod 已有品牌设置</span>
                </label>
              </div>
            ) : null}
            <div className="mm-module-footer">
              <span className="mm-footer-spacer" />
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => requestStart({ kind: 'single', module: 'brand_style' })}
                disabled={!connectionReady || busy !== null || jobActive}
              >
                仅同步此项
              </button>
            </div>
          </div>
        </div>

        {!limitsValid ? (
          <div className="mm-banner is-error">
            以下模块的「先同步」数量无效（请填写 ≥ 1 的正整数，或切换为「全量」）：
            {invalidLimitModules.join('、')}
          </div>
        ) : null}

        {/* Unified Bottom Action Bar */}
        <div className="mm-actions">
          <div className="mm-actions-left">
            <button
              type="button"
              className="mm-btn is-compact"
              onClick={handleSelectAll}
              disabled={jobActive || selectedCount === 4}
            >
              全选
            </button>
            <button
              type="button"
              className="mm-btn is-compact"
              onClick={handleClearAll}
              disabled={jobActive || selectedCount === 0}
            >
              清空
            </button>
            <button
              type="button"
              className={`mm-btn is-compact${showAdvanced ? ' is-toggled' : ''}`}
              onClick={() => setShowAdvanced((open) => !open)}
              aria-expanded={showAdvanced}
            >
              {showAdvanced ? '高级选项 ▾' : '高级选项 ▸'}
            </button>
            {selectedCount === 0 ? (
              <span className="mm-actions-hint">
                请至少勾选 1 个模块，或直接点卡片上的「仅同步此项」
              </span>
            ) : null}
          </div>

          <div className="mm-buttons">
            <button
              type="button"
              className="mm-btn"
              onClick={() => void handlePreview()}
              disabled={
                !connectionReady || selectedCount === 0 || !limitsValid || busy !== null || jobActive
              }
            >
              {busy === 'preview' ? '对比中…' : `预览已选（${selectedCount} 项）`}
            </button>
            <button
              type="button"
              className="mm-btn is-primary"
              onClick={() => requestStart({ kind: 'selected' })}
              disabled={
                !connectionReady || selectedCount === 0 || !limitsValid || busy !== null || jobActive
              }
            >
              {busy === 'start' ? '启动中…' : `同步已选（${selectedCount} 项）`}
            </button>
            {jobActive ? (
              <button
                type="button"
                className="mm-btn is-danger"
                onClick={() => void handleCancel()}
                disabled={busy !== null}
              >
                停止同步
              </button>
            ) : null}
          </div>
        </div>

        {/* Collapsible Advanced Options Drawer (collapsed by default) */}
        {showAdvanced ? (
          <div className="mm-advanced-drawer">
            <div className="mm-advanced-group">
              <h4>图片选项</h4>
              <div className="mm-advanced-checks">
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={imgPreserveOriginal}
                    onChange={(e) => setImgPreserveOriginal(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>保留原图不压画质</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={imgSyncMetadata}
                    onChange={(e) => setImgSyncMetadata(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>安全增量同步已迁图片的名称/标签</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={imgAllowTranscode}
                    onChange={(e) => setImgAllowTranscode(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>允许 WEBP/HEIC 自动转为 JPEG</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={imgAllowCompress}
                    onChange={(e) => setImgAllowCompress(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>超限时允许有损转 JPEG 压缩</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={imgSkipSameName}
                    onChange={(e) => setImgSkipSameName(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>跳过 Prod 完全同名图片</span>
                </label>
              </div>
            </div>

            <div className="mm-advanced-group">
              <h4>视频 + 切片选项</h4>
              <div className="mm-advanced-checks">
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={vidPreferCloud}
                    onChange={(e) => setVidPreferCloud(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>优先 Azure 云端直拉（失败自动回退本机中转）</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={vidSyncClips}
                    onChange={(e) => setVidSyncClips(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>同步全部 16 维视频切片</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={vidRefreshClips}
                    onChange={(e) => setVidRefreshClips(e.target.checked)}
                    disabled={!vidSyncClips || jobActive}
                  />
                  <span>切片变更时跳过重传视频，仅增量刷新切片</span>
                </label>
              </div>
            </div>

            <div className="mm-advanced-group">
              <h4>海报模板选项</h4>
              <div className="mm-advanced-checks">
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={tplPreferCloud}
                    onChange={(e) => setTplPreferCloud(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>优先 Azure 云端直拉（失败自动回退本机上传）</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={tplSkipSameNameSize}
                    onChange={(e) => setTplSkipSameNameSize(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>跳过 Prod 同名同尺寸模板</span>
                </label>
              </div>
            </div>

            <div className="mm-advanced-group">
              <h4>Brand Style 选项</h4>
              <div className="mm-advanced-checks">
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={brdSyncSettings}
                    onChange={(e) => setBrdSyncSettings(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>同步品牌全局设置（poster_settings）</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={brdSyncStyles}
                    onChange={(e) => setBrdSyncStyles(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>同步平台风格与参考图（poster_styles）</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={brdOverwriteSettings}
                    onChange={(e) => setBrdOverwriteSettings(e.target.checked)}
                    disabled={!brdSyncSettings || jobActive}
                  />
                  <span>确认覆盖 Prod 已有品牌设置</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={brdSkipSameStyleName}
                    onChange={(e) => setBrdSkipSameStyleName(e.target.checked)}
                    disabled={!brdSyncStyles || jobActive}
                  />
                  <span>跳过 Prod 同名平台风格（不绑定更新）</span>
                </label>
              </div>
            </div>

            <div className="mm-advanced-group">
              <h4>全局安全选项</h4>
              <div className="mm-advanced-checks">
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={skipTargetDeleted}
                    onChange={(e) => setSkipTargetDeleted(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>跳过 Prod 已删除项（不误补回）</span>
                </label>
                <label className="mm-check">
                  <input
                    type="checkbox"
                    checked={force}
                    onChange={(e) => setForce(e.target.checked)}
                    disabled={jobActive}
                  />
                  <span>强制重传已同步记录</span>
                </label>
              </div>
            </div>
          </div>
        ) : null}
      </section>

      {/* 3. Preview Summary Table + Brand Style Diff */}
      {preview ? (
        <section className="mm-section">
          <div className="mm-section-head">
            <h2>3. 预览对比汇总</h2>
            {brandDiff ? (
              <button
                type="button"
                className="mm-btn is-compact"
                onClick={() => setShowBrandDiff((open) => !open)}
              >
                {showBrandDiff ? '收起 Brand Style 差异对比' : '展开 Brand Style 差异对比'}
              </button>
            ) : null}
          </div>

          <div className="mm-table-wrap">
            <table className="mm-table">
              <thead>
                <tr>
                  <th>模块</th>
                  <th>UAT</th>
                  <th>Prod</th>
                  <th>已同步</th>
                  <th>待刷新</th>
                  <th>已跳过</th>
                  <th>待同步</th>
                  <th>提示</th>
                </tr>
              </thead>
              <tbody>
                {MODULE_META.filter((m) => preview.modules?.[m.key]).map((meta) => {
                  const data = preview.modules?.[meta.key]
                  const c = data?.counters ?? {}
                  const skippedOther =
                    (c.skipped_target_deleted ?? 0) +
                    (c.skipped_same_name ?? 0) +
                    (c.skipped_duplicate_hash ?? 0) +
                    (c.skipped_overwrite_guard ?? 0)
                  return (
                    <tr key={meta.key}>
                      <td><strong>{meta.title}</strong></td>
                      <td className="mm-num">
                        {c.uat_total ?? 0}
                        {meta.key === 'videos' && (c.uat_clips_total ?? 0) > 0
                          ? ` (${c.uat_clips_total} 切片)`
                          : ''}
                      </td>
                      <td className="mm-num">{c.prod_total ?? 0}</td>
                      <td className="mm-num">{c.skipped_ledger ?? 0}</td>
                      <td className="mm-num">{c.pending_refresh ?? 0}</td>
                      <td className="mm-num">{skippedOther}</td>
                      <td className="mm-num"><strong>{c.planned ?? 0}</strong></td>
                      <td className="mm-warnings-cell">
                        {(data?.warnings ?? []).join('；') || '—'}
                      </td>
                    </tr>
                  )
                })}
              </tbody>
            </table>
          </div>

          {showBrandDiff && brandDiff ? <BrandDiffPanel diff={brandDiff} /> : null}
        </section>
      ) : null}

      {/* 4. Execution Progress & Live SSE Logs */}
      {job ? (
        <section className="mm-section">
          <div className="mm-section-head">
            <h2>4. 执行进度与实时日志</h2>
            <div className="mm-section-tools">
              {!jobActive && jobFailed > 0 ? (
                <button
                  type="button"
                  className="mm-btn is-primary is-compact"
                  onClick={() => void handleRetryFailed()}
                  disabled={busy !== null || !uatCookie.trim() || !prodCookie.trim()}
                >
                  {busy === 'retry' ? '启动重试…' : `重试失败项 (${jobFailed})`}
                </button>
              ) : null}
              <a
                className="mm-btn is-compact mm-link-btn"
                href={mediaMigrationReportUrl(job.job_id)}
                download={`asset-sync-report-${job.job_id}.json`}
              >
                导出 JSON 报告
              </a>
            </div>
          </div>

          <div className="mm-progress">
            <div className="mm-progress-head">
              <span className={`mm-status is-${job.status}`}>
                {JOB_LABEL[job.status] ?? job.status}
              </span>
              {job.current_module ? (
                <span className="mm-badge">
                  {MODULE_LABELS[job.current_module] ?? job.current_module}
                </span>
              ) : null}
              <span className="mm-current">
                {job.current
                  ? `${job.current}${job.current_step ? ` · ${job.current_step}` : ''}`
                  : job.current_step || job.job_id}
              </span>
              <span className="mm-progress-count">
                成功 {jobSucceeded} / 失败 {jobFailed}
                {jobTarget > 0 ? ` · 共 ${jobTarget}` : ''}
              </span>
            </div>
            <div className="mm-progress-bar">
              <span style={{ width: `${overallPct}%` }} />
            </div>
            {job.log_file ? (
              <div className="mm-log-file-row">
                <span>后台日志：</span>
                <code>{job.log_file}</code>
              </div>
            ) : null}
            {job.module_states && Object.keys(job.module_states).length > 0 ? (
              <div className="mm-module-pills">
                {MODULE_META.filter((m) => job.module_states?.[m.key]).map((meta) => {
                  const st = job.module_states?.[meta.key]
                  const mc = st?.counters ?? {}
                  const ok =
                    (mc.uploaded ?? 0) +
                    (mc.updated ?? 0) +
                    (mc.metadata_updated ?? 0) +
                    (mc.clips_refreshed ?? 0)
                  return (
                    <span key={meta.key} className={`mm-module-pill is-${st?.status ?? 'queued'}`}>
                      {meta.shortLabel}：{JOB_LABEL[st?.status ?? ''] ?? st?.status} ({ok} 成功 /{' '}
                      {mc.failed ?? 0} 失败)
                    </span>
                  )
                })}
              </div>
            ) : null}
          </div>

          {/* Live Log Toolbar + Console */}
          <div className="mm-log-toolbar">
            <div className="mm-filter-group">
              {(
                [
                  ['all', '全部'],
                  ['ok', '仅成功'],
                  ['skipped', '仅跳过'],
                  ['failed', '仅失败'],
                ] as Array<[LogStatusFilter, string]>
              ).map(([key, label]) => (
                <button
                  key={key}
                  type="button"
                  className={`mm-filter${logStatusFilter === key ? ' is-active' : ''}`}
                  onClick={() => setLogStatusFilter(key)}
                >
                  {label}
                </button>
              ))}
            </div>
            <select
              className="mm-select-inline"
              value={logLevelFilter}
              onChange={(e) => setLogLevelFilter(e.target.value as LogLevelFilter)}
              aria-label="日志级别"
            >
              <option value="all">级别：全部</option>
              <option value="info">信息</option>
              <option value="warn">警告</option>
              <option value="error">错误</option>
            </select>
            <select
              className="mm-select-inline"
              value={logModuleFilter}
              onChange={(e) => setLogModuleFilter(e.target.value)}
              aria-label="日志模块"
            >
              <option value="all">模块：全部</option>
              <option value="images">图片</option>
              <option value="videos">视频</option>
              <option value="templates">模板</option>
              <option value="brand_style">Brand Style</option>
              <option value="system">系统</option>
            </select>
            <label className="mm-check mm-log-scroll-toggle">
              <input
                type="checkbox"
                checked={autoScrollLogs}
                onChange={(e) => setAutoScrollLogs(e.target.checked)}
              />
              <span>自动滚动</span>
            </label>
          </div>

          <div className="mm-log-console" ref={logBoxRef}>
            {visibleLogs.length === 0 ? (
              <div className="mm-log-empty">等待日志事件…</div>
            ) : (
              visibleLogs.map((entry) => (
                <div
                  key={entry.seq}
                  className={`mm-log-line is-${entry.level} is-st-${entry.status}`}
                >
                  <span className="mm-log-time">{formatLogClock(entry.ts)}</span>
                  <span className="mm-log-mod">[{MODULE_LABELS[entry.module] ?? entry.module}]</span>
                  <span className="mm-log-icon">{logIcon(entry.status, entry.level)}</span>
                  <span className="mm-log-body">
                    {entry.name ? <strong>{entry.name}</strong> : null}
                    {entry.prod_id ? ` -> ${entry.prod_id}` : ''}
                    {entry.detail ? ` ${entry.detail}` : ''}
                    {entry.duration_ms != null ? ` (${(entry.duration_ms / 1000).toFixed(1)}s)` : ''}
                  </span>
                </div>
              ))
            )}
          </div>
        </section>
      ) : null}

      {/* Collapsible Item Details Table */}
      {detailItems.length > 0 ? (
        <section className="mm-section">
          <div className="mm-section-head">
            <h2>明细列表 ({detailItems.length})</h2>
            <button
              type="button"
              className="mm-btn is-compact"
              onClick={() => setShowItemTable((open) => !open)}
            >
              {showItemTable ? '收起明细' : '展开明细'}
            </button>
          </div>

          {showItemTable ? (
            <>
              <div className="mm-log-toolbar">
                <div className="mm-filter-group">
                  {(
                    [
                      ['all', '全部'],
                      ['planned', '待同步'],
                      ['refresh', '待刷新'],
                      ['succeeded', '已完成'],
                      ['skipped', '已跳过'],
                      ['failed', '失败'],
                    ] as Array<[ItemStatusFilter, string]>
                  ).map(([key, label]) => (
                    <button
                      key={key}
                      type="button"
                      className={`mm-filter${itemStatusFilter === key ? ' is-active' : ''}`}
                      onClick={() => setItemStatusFilter(key)}
                    >
                      {label}
                    </button>
                  ))}
                </div>
                <select
                  className="mm-select-inline"
                  value={itemModuleFilter}
                  onChange={(e) => setItemModuleFilter(e.target.value)}
                  aria-label="明细模块"
                >
                  <option value="all">模块：全部</option>
                  <option value="images">图片</option>
                  <option value="videos">视频</option>
                  <option value="templates">模板</option>
                  <option value="brand_style">Brand Style</option>
                </select>
              </div>
              {visibleItems.length > MAX_VISIBLE_ITEMS ? (
                <div className="mm-truncate-notice">
                  仅展示前 {MAX_VISIBLE_ITEMS} 条（共 {visibleItems.length} 条），可按模块/状态筛选查看，或点击「导出 JSON 报告」获取完整明细。
                </div>
              ) : null}
              <div className="mm-table-wrap">
                <table className="mm-table">
                  <thead>
                    <tr>
                      <th>模块</th>
                      <th>资产名称</th>
                      <th>属性</th>
                      <th>状态</th>
                      <th>目标 ID / 说明</th>
                    </tr>
                  </thead>
                  <tbody>
                    {visibleItems.length === 0 ? (
                      <tr>
                        <td colSpan={5} className="mm-empty">当前筛选无记录</td>
                      </tr>
                    ) : (
                      visibleItems.slice(0, MAX_VISIBLE_ITEMS).map((item) => {
                        const modKey = item.module ?? 'images'
                        const attr =
                          modKey === 'videos'
                            ? `${item.format || 'MP4'}${item.clips_count ? ` · ${item.clips_count} 切片` : ''}`
                            : modKey === 'templates'
                              ? item.width && item.height
                                ? `${item.width}×${item.height}`
                                : '—'
                              : modKey === 'brand_style'
                                ? item.platform || item.kind || '—'
                                : item.format || '—'
                        const detail =
                          item.status === 'failed'
                            ? item.error || '失败'
                            : [
                                item.prod_media_id ? `Prod ${item.prod_media_id}` : '',
                                item.reason || '',
                              ]
                                .filter(Boolean)
                                .join(' · ')
                        return (
                          <tr key={`${modKey}:${item.source_id}`}>
                            <td>{MODULE_LABELS[modKey] ?? modKey}</td>
                            <td className="mm-name" title={item.source_id}>
                              {item.name || item.source_id}
                            </td>
                            <td>{attr}</td>
                            <td>
                              <span className={`mm-status is-${item.status}`}>
                                {ITEM_STATUS_LABEL[item.status] ?? item.status}
                              </span>
                            </td>
                            <td className={item.status === 'failed' ? 'mm-detail is-error' : 'mm-detail'}>
                              {detail || '—'}
                            </td>
                          </tr>
                        )
                      })
                    )}
                  </tbody>
                </table>
              </div>
            </>
          ) : null}
        </section>
      ) : null}

      {/* Merchant Name Mismatch Confirmation Modal */}
      {mismatchConfirmOpen ? (
        <div
          className="mm-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="mm-mismatch-title"
        >
          <div className="mm-modal">
            <h3 id="mm-mismatch-title">确认跨商户同步</h3>
            <p>检测到 UAT 与 Prod 所选商户名称不一致，请核对目标是否正确：</p>
            <div className="mm-modal-pair">
              <div>
                <span>UAT 来源</span>
                <strong>{resolvedUatName}</strong>
                <code>{uatMerchantId}</code>
              </div>
              <div>
                <span>Prod 目标</span>
                <strong>{resolvedProdName}</strong>
                <code>{prodMerchantId}</code>
              </div>
            </div>
            <div className="mm-modal-actions">
              <button
                type="button"
                className="mm-btn"
                onClick={() => {
                  setMismatchConfirmOpen(false)
                  setPendingTarget(null)
                }}
              >
                取消
              </button>
              <button type="button" className="mm-btn is-primary" onClick={handleConfirmMismatch}>
                确认无误，继续同步
              </button>
            </div>
          </div>
        </div>
      ) : null}

      {/* Brand Style Overwrite Confirmation Modal (when single-syncing Brand Style over existing Prod config) */}
      {brandOverwriteModalOpen ? (
        <div
          className="mm-modal-backdrop"
          role="dialog"
          aria-modal="true"
          aria-labelledby="mm-brand-overwrite-title"
        >
          <div className="mm-modal">
            <h3 id="mm-brand-overwrite-title">Prod 已有品牌全局设置</h3>
            <p>
              检测到 Prod 商户已存在品牌全局设置（Logo / 品牌色 / 字体）。请选择本次 Brand Style
              同步方式：
            </p>
            <div className="mm-modal-actions">
              <button
                type="button"
                className="mm-btn"
                onClick={() => {
                  setBrandOverwriteModalOpen(false)
                  setPendingTarget(null)
                }}
              >
                取消
              </button>
              <button
                type="button"
                className="mm-btn"
                onClick={() => {
                  if (pendingTarget) {
                    void executeStart(pendingTarget, { overwriteBrandOverride: false })
                  }
                }}
              >
                跳过设置，仅同步风格
              </button>
              <button
                type="button"
                className="mm-btn is-primary"
                onClick={() => {
                  setBrdOverwriteSettings(true)
                  if (pendingTarget) {
                    void executeStart(pendingTarget, { overwriteBrandOverride: true })
                  }
                }}
              >
                覆盖品牌设置并同步
              </button>
            </div>
          </div>
        </div>
      ) : null}
    </div>
  )
}
