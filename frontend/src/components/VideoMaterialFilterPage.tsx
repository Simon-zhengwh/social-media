import { useCallback, useEffect, useMemo, useRef, useState } from 'react'
import {
  ApiError,
  addVideoFilterFolder,
  cloneVideoFilterScheme,
  createVideoFilterScheme,
  deleteVideoFilterFolder,
  deleteVideoFilterScheme,
  exportPickedVideoClips,
  getVideoFilterDefaults,
  getVideoFilterRun,
  getVideoFilterScheme,
  getVideoFilterUatSync,
  listVideoFilterClips,
  listVideoFilterFolders,
  listVideoFilterMenus,
  listVideoFilterSchemes,
  recheckVideoClip,
  renameVideoFilterFolder,
  resumeVideoFilterRun,
  retryVideoFilterFailed,
  reviewVideoClip,
  setVideoClipPick,
  startVideoFilterRun,
  startVideoFilterUatSync,
  updateVideoClipMetadata,
  videoFilterCsvExportPath,
  type VideoFilterSort,
} from '../api'
import type {
  VideoFilterClip,
  VideoFilterDefaults,
  VideoFilterExportResult,
  VideoFilterFolder,
  VideoFilterMenuSummary,
  VideoFilterPitfall,
  VideoFilterRule,
  VideoFilterRun,
  VideoFilterScheme,
  VideoFilterSync,
  VideoFilterSyncScope,
} from '../types'
import {
  buildRuleLabelMap,
  formatDirtyRangeTag,
  getRuleDisplayLabel,
  partitionRuleVerdicts,
  VERDICT_LABEL,
} from '../videoFilterUtils'
import './MaterialFilterPage.css'
import './VideoMaterialFilterPage.css'

const STATUS_TABS: Array<{ key: string; label: string }> = [
  { key: 'all', label: '全部' },
  { key: 'pass', label: '通过' },
  { key: 'uncertain', label: '待复核' },
  { key: 'fail', label: '不通过' },
  { key: 'picked', label: '已入选' },
  { key: 'error', label: '请求失败' },
]

const DECISION_LABEL: Record<string, string> = {
  pass: '通过',
  fail: '不通过',
  uncertain: '待复核',
  error: '请求失败',
}

const ORIENTATION_LABEL: Record<string, string> = {
  landscape: '横屏',
  portrait: '竖屏',
  square: '方屏',
}

const RUN_LABEL: Record<string, string> = {
  queued: '排队中',
  running: '处理中',
  succeeded: '已完成',
  interrupted: '已中断',
  failed: '失败',
}

function errMsg(error: unknown): string {
  if (error instanceof ApiError) return error.message
  if (error instanceof Error) return error.message
  return '请求失败，请稍后重试'
}

function makeRequestId(): string {
  if (typeof crypto !== 'undefined' && 'randomUUID' in crypto) return crypto.randomUUID()
  return `${Date.now()}-${Math.random().toString(16).slice(2)}`
}

function readParams(): { folder: string; scheme: string } {
  const params = new URLSearchParams(window.location.search)
  return { folder: params.get('folder') ?? '', scheme: params.get('scheme') ?? '' }
}

function writeParams(folder: string, scheme: string) {
  const url = new URL(window.location.href)
  if (url.searchParams.get('view') !== 'video-material-filters') return
  if (folder) url.searchParams.set('folder', folder)
  else url.searchParams.delete('folder')
  if (scheme) url.searchParams.set('scheme', scheme)
  else url.searchParams.delete('scheme')
  window.history.replaceState({}, '', url)
}

export default function VideoMaterialFilterPage() {
  const [initial] = useState(readParams)
  const [defaults, setDefaults] = useState<VideoFilterDefaults | null>(null)
  const [menus, setMenus] = useState<VideoFilterMenuSummary[]>([])
  const [folders, setFolders] = useState<VideoFilterFolder[]>([])
  const [foldersLoading, setFoldersLoading] = useState(true)
  const [activeFolderId, setActiveFolderId] = useState(initial.folder)
  const [schemes, setSchemes] = useState<VideoFilterScheme[]>([])
  const [activeSchemeId, setActiveSchemeId] = useState(initial.scheme)
  const [detail, setDetail] = useState<VideoFilterScheme | null>(null)
  const [run, setRun] = useState<VideoFilterRun | null>(null)

  const [clips, setClips] = useState<VideoFilterClip[]>([])
  const [counts, setCounts] = useState<Record<string, number>>({})
  const [totalClips, setTotalClips] = useState(0)
  const [clipsLoading, setClipsLoading] = useState(false)

  const [status, setStatus] = useState('all')
  const [category, setCategory] = useState('')
  const [orientation, setOrientation] = useState('')
  const [role, setRole] = useState('')
  const [audioType, setAudioType] = useState('')
  const [searchDraft, setSearchDraft] = useState('')
  const [search, setSearch] = useState('')
  const [viewMode, setViewMode] = useState<'flat' | 'grouped'>('flat')
  const [trialLimit, setTrialLimit] = useState(5)

  const [addingFolder, setAddingFolder] = useState(false)
  const [folderInput, setFolderInput] = useState('')
  const [renaming, setRenaming] = useState(false)
  const [renameValue, setRenameValue] = useState('')
  const [deletingFolder, setDeletingFolder] = useState<{ purgeLocal: boolean } | null>(null)

  const [schemeForm, setSchemeForm] = useState<{
    mode: 'create' | 'clone'
    name: string
    rules: VideoFilterRule[]
    pitfalls: VideoFilterPitfall[]
    recursive: boolean
    subpathFilter: string
    outputRoot: string
    model: string
    menuVersion: string
  } | null>(null)

  const [playingClipId, setPlayingClipId] = useState<string | null>(null)
  const [editingClip, setEditingClip] = useState<{
    id: string
    name: string
    tags: string
    audioType: string
  } | null>(null)
  const [busyId, setBusyId] = useState<string | null>(null)
  const [busyAction, setBusyAction] = useState(false)
  const [error, setError] = useState<string | null>(null)
  const [notice, setNotice] = useState<string | null>(null)
  const [exportResult, setExportResult] = useState<VideoFilterExportResult | null>(null)
  const [syncOpen, setSyncOpen] = useState(false)
  const [syncCookie, setSyncCookie] = useState('')
  const [syncScope, setSyncScope] = useState<VideoFilterSyncScope>('curated')
  const [syncLimit, setSyncLimit] = useState(50)
  const [sync, setSync] = useState<VideoFilterSync | null>(null)
  const [syncBusy, setSyncBusy] = useState(false)
  const [syncError, setSyncError] = useState<string | null>(null)

  const clipsTicketRef = useRef(0)
  const activeFolder = folders.find((f) => f.id === activeFolderId) ?? null
  const runActive = run?.status === 'queued' || run?.status === 'running'

  const ruleLabelMap = useMemo(() => buildRuleLabelMap(defaults, detail), [defaults, detail])

  const loadDefaultsAndMenus = useCallback(async () => {
    try {
      const [defs, menuList] = await Promise.all([
        getVideoFilterDefaults(),
        listVideoFilterMenus().catch(() => []),
      ])
      setDefaults(defs)
      setMenus(menuList)
    } catch {
      // ignore optional init error
    }
  }, [])

  const loadFolders = useCallback(async () => {
    setFoldersLoading(true)
    try {
      const items = await listVideoFilterFolders()
      setFolders(items)
      setActiveFolderId((cur) => (items.some((i) => i.id === cur) ? cur : (items[0]?.id ?? '')))
      setError(null)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setFoldersLoading(false)
    }
  }, [])

  const loadSchemes = useCallback(async (folderId: string) => {
    if (!folderId) {
      setSchemes([])
      setActiveSchemeId('')
      return
    }
    try {
      const items = await listVideoFilterSchemes(folderId)
      setSchemes(items)
      setActiveSchemeId((cur) => (items.some((i) => i.id === cur) ? cur : (items[0]?.id ?? '')))
    } catch (reason) {
      setSchemes([])
      setError(errMsg(reason))
    }
  }, [])

  const loadClips = useCallback(async (schemeId: string) => {
    if (!schemeId) {
      setClips([])
      setCounts({})
      setTotalClips(0)
      return
    }
    const ticket = clipsTicketRef.current + 1
    clipsTicketRef.current = ticket
    setClipsLoading(true)
    try {
      const sort: VideoFilterSort = viewMode === 'grouped' ? 'group' : 'created'
      const page = await listVideoFilterClips(schemeId, {
        status,
        category,
        orientation,
        role,
        audio_type: audioType,
        q: search,
        sort,
        limit: 200,
      })
      if (ticket !== clipsTicketRef.current) return
      setClips(page.items)
      setCounts(page.counts ?? {})
      setTotalClips(page.total)
    } catch (reason) {
      if (ticket !== clipsTicketRef.current) return
      setError(errMsg(reason))
    } finally {
      if (ticket === clipsTicketRef.current) setClipsLoading(false)
    }
  }, [audioType, category, orientation, role, search, status, viewMode])

  const loadSchemeDetail = useCallback(async (schemeId: string) => {
    if (!schemeId) {
      setDetail(null)
      setRun(null)
      return
    }
    try {
      const loaded = await getVideoFilterScheme(schemeId)
      setDetail(loaded)
      setRun(loaded.last_run ?? null)
    } catch (reason) {
      setError(errMsg(reason))
    }
  }, [])

  useEffect(() => {
    void loadDefaultsAndMenus()
    void loadFolders()
  }, [loadDefaultsAndMenus, loadFolders])

  useEffect(() => {
    if (activeFolderId) void loadSchemes(activeFolderId)
    else {
      setSchemes([])
      setActiveSchemeId('')
    }
  }, [activeFolderId, loadSchemes])

  useEffect(() => {
    writeParams(activeFolderId, activeSchemeId)
  }, [activeFolderId, activeSchemeId])

  useEffect(() => {
    if (!activeSchemeId) {
      setDetail(null)
      setRun(null)
      setClips([])
      setCounts({})
      setTotalClips(0)
      return
    }
    void loadSchemeDetail(activeSchemeId)
    void loadClips(activeSchemeId)
  }, [activeSchemeId, loadClips, loadSchemeDetail])

  useEffect(() => {
    if (!run || !runActive) return
    const timer = window.setInterval(() => {
      if (document.hidden) return
      void (async () => {
        try {
          const latest = await getVideoFilterRun(run.id)
          setRun(latest)
          if (activeSchemeId) void loadClips(activeSchemeId)
        } catch {
          // ignore transient poll error
        }
      })()
    }, 2500)
    return () => window.clearInterval(timer)
  }, [run, runActive, activeSchemeId, loadClips])

  useEffect(() => {
    if (!sync || (sync.status !== 'queued' && sync.status !== 'running')) return
    const syncId = sync.id
    let cancelled = false
    const timer = window.setInterval(() => {
      void getVideoFilterUatSync(syncId)
        .then((next) => {
          if (cancelled) return
          setSync(next)
          if (next.status !== 'queued' && next.status !== 'running') {
            window.clearInterval(timer)
            setNotice(
              `UAT 媒体库同步结束：上传 ${next.counters.uploaded}，失败 ${next.counters.failed}`,
            )
            if (activeSchemeId) void loadClips(activeSchemeId)
          }
        })
        .catch((reason: unknown) => {
          if (cancelled) return
          setSyncError(errMsg(reason))
          window.clearInterval(timer)
        })
    }, 2000)
    return () => {
      cancelled = true
      window.clearInterval(timer)
    }
  }, [sync, activeSchemeId, loadClips])

  const openCreateScheme = async (mode: 'create' | 'clone') => {
    const defs = defaults ?? (await getVideoFilterDefaults())
    setDefaults(defs)
    if (mode === 'clone' && detail) {
      setSchemeForm({
        mode: 'clone',
        name: `${detail.name} 副本`,
        rules: detail.rules.map((r) => ({ ...r })),
        pitfalls: detail.pitfalls.map((p) => ({ ...p })),
        recursive: detail.recursive,
        subpathFilter: detail.subpath_filter,
        outputRoot: detail.output_root,
        model: detail.model,
        menuVersion: detail.menu_version ?? '',
      })
      return
    }
    setSchemeForm({
      mode: 'create',
      name: '',
      rules: defs.rules.map((r) => ({ ...r })),
      pitfalls: defs.pitfalls.map((p) => ({ ...p, enabled: false })),
      recursive: true,
      subpathFilter: '',
      outputRoot: defs.output_root,
      model: defs.model,
      menuVersion: menus[0]?.menu_version ?? '',
    })
  }

  const submitAddFolder = async () => {
    if (!folderInput.trim()) return
    setBusyAction(true)
    setError(null)
    try {
      const created = await addVideoFilterFolder(folderInput.trim())
      setFolderInput('')
      setAddingFolder(false)
      await loadFolders()
      setActiveFolderId(created.id)
      setNotice(created.created ? '已添加视频来源文件夹' : '该文件夹已存在，已切换到对应标签')
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const submitRenameFolder = async () => {
    if (!activeFolder || !renameValue.trim()) return
    setBusyAction(true)
    try {
      await renameVideoFilterFolder(activeFolder.id, renameValue.trim())
      setRenaming(false)
      await loadFolders()
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const submitDeleteFolder = async () => {
    if (!activeFolder || !deletingFolder) return
    setBusyAction(true)
    try {
      await deleteVideoFilterFolder(activeFolder.id, deletingFolder.purgeLocal)
      setDeletingFolder(null)
      setActiveFolderId('')
      setActiveSchemeId('')
      await loadFolders()
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const submitSchemeForm = async () => {
    if (!activeFolder || !schemeForm || !schemeForm.name.trim()) return
    setBusyAction(true)
    setError(null)
    try {
      const created =
        schemeForm.mode === 'clone' && detail
          ? await cloneVideoFilterScheme(detail.id, {
              name: schemeForm.name.trim(),
              rules: schemeForm.rules,
              pitfalls: schemeForm.pitfalls.map((p) => ({ id: p.id, enabled: p.enabled })),
              recursive: schemeForm.recursive,
              subpath_filter: schemeForm.subpathFilter.trim(),
              model: schemeForm.model.trim(),
            })
          : await createVideoFilterScheme(activeFolder.id, {
              name: schemeForm.name.trim(),
              rules: schemeForm.rules,
              pitfalls: schemeForm.pitfalls.map((p) => ({ id: p.id, enabled: p.enabled })),
              recursive: schemeForm.recursive,
              subpath_filter: schemeForm.subpathFilter.trim(),
              output_root: schemeForm.outputRoot.trim(),
              model: schemeForm.model.trim(),
              menu_version: schemeForm.menuVersion,
            })
      setSchemeForm(null)
      await loadSchemes(activeFolder.id)
      setActiveSchemeId(created.id)
      setNotice(`已创建方案「${created.name}」`)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const submitDeleteScheme = async () => {
    if (!detail || !activeFolder) return
    setBusyAction(true)
    try {
      await deleteVideoFilterScheme(detail.id, false)
      setActiveSchemeId('')
      await loadSchemes(activeFolder.id)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const startScan = async (limit?: number) => {
    if (!detail) return
    setBusyAction(true)
    setError(null)
    setNotice(null)
    try {
      const started = await startVideoFilterRun(detail.id, {
        request_id: makeRequestId(),
        limit,
      })
      setRun(started)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const resumeRun = async () => {
    if (!run) return
    setBusyAction(true)
    try {
      setRun(await resumeVideoFilterRun(run.id))
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const retryFailed = async () => {
    if (!run) return
    setBusyAction(true)
    try {
      setRun(await retryVideoFilterFailed(run.id))
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const handleExportPicked = async () => {
    if (!detail) return
    setBusyAction(true)
    setError(null)
    setNotice(null)
    try {
      const res = await exportPickedVideoClips(detail.id)
      setExportResult(res)
      const qualityLabel = res.export_quality === '1080p' ? '1080p ' : '原画质'
      setNotice(`已导出 ${res.count} 条${qualityLabel}切片与检索目录到：${res.directory}`)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyAction(false)
    }
  }

  const startUatSync = async (dryRun: boolean) => {
    if (!detail) return
    if (!dryRun && !syncCookie.trim()) {
      setSyncError('请先粘贴 AMSessionId 会话 Cookie')
      return
    }
    setSyncBusy(true)
    setSyncError(null)
    try {
      const started = await startVideoFilterUatSync(detail.id, {
        cookie: syncCookie.trim(),
        scope: syncScope,
        limit: syncScope === 'curated' ? syncLimit : 0,
        dry_run: dryRun,
      })
      setSync(started)
    } catch (reason) {
      setSyncError(errMsg(reason))
    } finally {
      setSyncBusy(false)
    }
  }

  const togglePick = async (clip: VideoFilterClip) => {
    setBusyId(clip.id)
    try {
      const updated = await setVideoClipPick(clip.id, !clip.manual_pick)
      setClips((prev) => prev.map((c) => (c.id === clip.id ? updated : c)))
      if (activeSchemeId) void loadClips(activeSchemeId)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyId(null)
    }
  }

  const decideReview = async (clip: VideoFilterClip, decision: 'pass' | 'fail') => {
    setBusyId(clip.id)
    try {
      const updated = await reviewVideoClip(clip.id, decision)
      setClips((prev) => prev.map((c) => (c.id === clip.id ? updated : c)))
      if (activeSchemeId) void loadClips(activeSchemeId)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyId(null)
    }
  }

  const recheckClipItem = async (clip: VideoFilterClip) => {
    setBusyId(clip.id)
    try {
      await recheckVideoClip(clip.id)
      if (activeSchemeId) void loadClips(activeSchemeId)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyId(null)
    }
  }

  const saveEditMetadata = async () => {
    if (!editingClip) return
    setBusyId(editingClip.id)
    try {
      const tags = editingClip.tags
        .split(/[,，、]/)
        .map((t) => t.trim())
        .filter(Boolean)
      const updated = await updateVideoClipMetadata(editingClip.id, {
        display_name: editingClip.name.trim(),
        tags_zh: tags,
        audio_type: editingClip.audioType,
      })
      setClips((prev) => prev.map((c) => (c.id === updated.id ? updated : c)))
      setEditingClip(null)
    } catch (reason) {
      setError(errMsg(reason))
    } finally {
      setBusyId(null)
    }
  }

  const groupedClips = useMemo(() => {
    if (viewMode !== 'grouped') return []
    const buckets = new Map<string, { title: string; items: VideoFilterClip[] }>()
    for (const clip of clips) {
      const gid = clip.group_id || clip.id
      const existing = buckets.get(gid)
      if (existing) {
        existing.items.push(clip)
      } else {
        buckets.set(gid, {
          title: clip.group_title || clip.display_name || clip.original_name,
          items: [clip],
        })
      }
    }
    return Array.from(buckets.entries()).map(([id, g]) => ({ id, ...g }))
  }, [clips, viewMode])

  const scanned = run?.counters.scanned ?? 0
  const handled = (run?.counters.processed ?? 0) + (run?.counters.skipped ?? 0) + (run?.counters.dedup_skipped ?? 0) + (run?.counters.errors ?? 0)
  const progressPct = scanned > 0 ? Math.min(100, Math.round((handled / scanned) * 100)) : 0

  const renderClipCard = (clip: VideoFilterClip) => {
    const playing = playingClipId === clip.id && Boolean(clip.proxy_url)
    const dirtyRangeTag = formatDirtyRangeTag(clip)
    const { sorted: sortedRules, issues: issueRules, passed: passRules } = partitionRuleVerdicts(clip.rules)
    return (
      <article className={`mf-card vmf-clip-card is-${clip.effective_decision}`} key={clip.id}>
        <div className="vmf-media">
          {playing && clip.proxy_url ? (
            <video src={clip.proxy_url} controls autoPlay playsInline />
          ) : clip.thumbnail_url ? (
            <>
              <img src={clip.thumbnail_url} alt={clip.display_name || clip.original_name} loading="lazy" />
              {clip.proxy_url ? (
                <button
                  type="button"
                  className="vmf-play-trigger"
                  aria-label="播放代理视频"
                  onClick={() => setPlayingClipId(clip.id)}
                >
                  <span className="vmf-play-pill">▶</span>
                </button>
              ) : null}
            </>
          ) : (
            <span className="mf-no-preview">无封面</span>
          )}
          <div className="vmf-media-badges">
            <span>{clip.duration_sec.toFixed(1)}s · {ORIENTATION_LABEL[clip.orientation] ?? clip.orientation}</span>
            <span>{clip.width}×{clip.height} · {clip.fps ? `${Math.round(clip.fps)}fps` : ''} · ★{clip.quality_score}/5</span>
          </div>
        </div>

        <div className="vmf-card-body">
          <div className="mf-result-head">
            <strong>{clip.display_name || clip.original_name}</strong>
            <span className={`mf-badge is-${clip.effective_decision}`}>
              {DECISION_LABEL[clip.effective_decision] ?? clip.effective_decision}
            </span>
            {clip.manual_pick ? <span className="mf-badge is-picked">已入选</span> : null}
            {clip.export_status === 'exported' ? <span className="mf-badge is-synced">已导出</span> : null}
            {clip.uat_am_media_library_id ? (
              clip.uat_am_media_url ? (
                <a
                  className="mf-badge is-synced"
                  href={clip.uat_am_media_url}
                  target="_blank"
                  rel="noreferrer"
                  title={clip.uat_synced_at ? `已同步 UAT · ${clip.uat_synced_at}` : '已同步 UAT'}
                >
                  已同步 UAT
                </a>
              ) : (
                <span className="mf-badge is-synced">已同步 UAT</span>
              )
            ) : null}
          </div>

          {issueRules.length ? (
            <ul className="vmf-issue-callout">
              {issueRules.map((v) => (
                <li key={`top-${v.id}`} className={`is-${v.verdict}`}>
                  <div className="vmf-issue-head">
                    <span className="vmf-verdict-tag">{VERDICT_LABEL[v.verdict] ?? v.verdict}</span>
                    <strong>{getRuleDisplayLabel(v.id, ruleLabelMap)}</strong>
                  </div>
                  <p>{v.reason}</p>
                </li>
              ))}
            </ul>
          ) : null}

          <div className="vmf-dim-line">
            <span>{clip.category || '未分类'}</span>
            {clip.shot_size ? <span>· {clip.shot_size}</span> : null}
            {clip.camera_motion ? <span>· {clip.camera_motion}</span> : null}
            {clip.camera_angle ? <span>· {clip.camera_angle}</span> : null}
            {clip.audio_type ? <span>· {clip.audio_type}</span> : null}
          </div>

          <div className="vmf-pill-row">
            {clip.actions.map((a) => (
              <span className="vmf-pill is-action" key={`act-${a}`}>{a}</span>
            ))}
            {clip.suggested_roles.map((r) => (
              <span className="vmf-pill is-role" key={`role-${r}`}>{r}</span>
            ))}
            {clip.mood_lighting.map((m) => (
              <span className="vmf-pill" key={`mood-${m}`}>{m}</span>
            ))}
            {clip.tags_zh.map((t) => (
              <span className="vmf-pill" key={`tag-${t}`}>{t}</span>
            ))}
          </div>

          {clip.summary ? <p className="mf-hint">{clip.summary}</p> : null}

          <div className="vmf-source-meta">
            <span>{clip.source_rel_path} [{clip.start_sec.toFixed(1)}s–{clip.end_sec.toFixed(1)}s]</span>
            {dirtyRangeTag ? (
              <span className={`vmf-pill ${clip.decision === 'fail' ? 'is-dirty-fail' : 'is-dirty'}`}>
                {dirtyRangeTag}
              </span>
            ) : null}
            {clip.duplicate_source_paths.length ? (
              <span className="vmf-pill">含 {clip.duplicate_source_paths.length} 条重复来源</span>
            ) : null}
          </div>

          {sortedRules.length ? (
            issueRules.length ? (
              <div className="vmf-rules-block">
                <ul className="mf-verdicts vmf-verdicts">
                  {issueRules.map((v) => (
                    <li key={v.id} className={`is-${v.verdict}`}>
                      <strong>{getRuleDisplayLabel(v.id, ruleLabelMap)}</strong>
                      <span>{v.reason}</span>
                    </li>
                  ))}
                </ul>
                {passRules.length ? (
                  <details className="vmf-pass-collapse">
                    <summary>查看其余 {passRules.length} 条已通过规则</summary>
                    <ul className="mf-verdicts vmf-verdicts">
                      {passRules.map((v) => (
                        <li key={v.id} className="is-pass">
                          <strong>{getRuleDisplayLabel(v.id, ruleLabelMap)}</strong>
                          <span>{v.reason}</span>
                        </li>
                      ))}
                    </ul>
                  </details>
                ) : null}
              </div>
            ) : (
              <ul className="mf-verdicts vmf-verdicts">
                {sortedRules.map((v) => (
                  <li key={v.id} className={`is-${v.verdict}`}>
                    <strong>{getRuleDisplayLabel(v.id, ruleLabelMap)}</strong>
                    <span>{v.reason}</span>
                  </li>
                ))}
              </ul>
            )
          ) : null}

          {clip.error ? <p className="mf-error">{clip.error}</p> : null}
          {clip.uat_sync_error ? <p className="mf-error">UAT 同步失败：{clip.uat_sync_error}</p> : null}

          {editingClip?.id === clip.id ? (
            <div className="vmf-edit-box">
              <label>
                名称
                <input
                  value={editingClip.name}
                  onChange={(e) => setEditingClip({ ...editingClip, name: e.target.value })}
                />
              </label>
              <label>
                中文标签（逗号分隔）
                <input
                  value={editingClip.tags}
                  onChange={(e) => setEditingClip({ ...editingClip, tags: e.target.value })}
                />
              </label>
              <label>
                音频属性
                <select
                  value={editingClip.audioType}
                  onChange={(e) => setEditingClip({ ...editingClip, audioType: e.target.value })}
                >
                  {(defaults?.audio_types ?? ['烹饪现场声', '环境嘈杂建议静音', '含人声说话', '无声']).map((a) => (
                    <option key={a} value={a}>{a}</option>
                  ))}
                </select>
              </label>
              <div className="mf-inline-actions">
                <button type="button" className="mp-btn-primary" onClick={() => void saveEditMetadata()} disabled={busyId === clip.id}>
                  保存
                </button>
                <button type="button" className="mp-btn-secondary" onClick={() => setEditingClip(null)}>
                  取消
                </button>
              </div>
            </div>
          ) : (
            <div className="mf-result-actions">
              <button
                type="button"
                className={`mf-pick${clip.manual_pick ? ' is-picked' : ''}`}
                onClick={() => void togglePick(clip)}
                disabled={busyId === clip.id}
              >
                {clip.manual_pick ? '★ 已入选' : '☆ 入选'}
              </button>
              {clip.effective_decision === 'uncertain' ? (
                <>
                  <button type="button" className="mp-btn-primary" onClick={() => void decideReview(clip, 'pass')} disabled={busyId === clip.id}>
                    确认通过
                  </button>
                  <button type="button" className="mp-btn-secondary" onClick={() => void decideReview(clip, 'fail')} disabled={busyId === clip.id}>
                    确认不通过
                  </button>
                </>
              ) : null}
              <button
                type="button"
                className="mf-text-button"
                onClick={() => setEditingClip({
                  id: clip.id,
                  name: clip.display_name || clip.name_zh,
                  tags: clip.tags_zh.join('，'),
                  audioType: clip.audio_type,
                })}
              >
                编辑
              </button>
              <button type="button" className="mf-text-button" onClick={() => void recheckClipItem(clip)} disabled={busyId === clip.id}>
                重检
              </button>
            </div>
          )}
        </div>
      </article>
    )
  }

  return (
    <section className="vmf-page">
      <div className="mf-tabs" role="tablist" aria-label="视频来源目录">
        {folders.map((folder) => (
          <button
            key={folder.id}
            type="button"
            role="tab"
            aria-selected={folder.id === activeFolderId}
            className={`mf-tab${folder.id === activeFolderId ? ' is-active' : ''}`}
            onClick={() => {
              setActiveFolderId(folder.id)
              setActiveSchemeId('')
            }}
            title={folder.source_root}
          >
            {folder.display_name}
          </button>
        ))}
        <button type="button" className="mf-tab mf-tab-add" onClick={() => setAddingFolder((v) => !v)}>
          ＋添加视频目录
        </button>
      </div>

      {addingFolder ? (
        <div className="mf-inline-form">
          <label>
            来源目录（SMB 共享或本机固定磁盘，严格只读）
            <input
              value={folderInput}
              onChange={(e) => setFolderInput(e.target.value)}
              placeholder="\\192.168.11.5\movies\朵颐原始素材"
            />
          </label>
          <div className="mf-inline-actions">
            <button type="button" className="mp-btn-primary" onClick={() => void submitAddFolder()} disabled={busyAction}>
              添加
            </button>
            <button type="button" className="mp-btn-secondary" onClick={() => setAddingFolder(false)}>
              取消
            </button>
          </div>
        </div>
      ) : null}

      {error ? <p className="mf-error">{error}</p> : null}
      {notice ? <p className="mf-notice">{notice}</p> : null}

      {!foldersLoading && !folders.length ? (
        <div className="mf-empty">
          <strong>暂无视频来源目录</strong>
          <p>点击上方「＋添加视频目录」接入 SMB 共享或本机目录。</p>
        </div>
      ) : null}

      {activeFolder ? (
        <div className="mf-card mf-controls">
          <div className="vmf-toolbar-row">
            <div className="mf-folder-id">
              <strong>{activeFolder.display_name}</strong>
              <code>{activeFolder.source_root}</code>
            </div>
            <div className="mf-inline-actions">
              <button
                type="button"
                className="mf-text-button"
                onClick={() => {
                  setRenameValue(activeFolder.display_name)
                  setRenaming((v) => !v)
                }}
              >
                改名
              </button>
              <button
                type="button"
                className="mf-text-button"
                onClick={() => setDeletingFolder({ purgeLocal: false })}
                disabled={runActive}
              >
                移除目录
              </button>
            </div>
          </div>

          {renaming ? (
            <div className="mf-inline-actions">
              <input value={renameValue} onChange={(e) => setRenameValue(e.target.value)} />
              <button type="button" className="mp-btn-primary" onClick={() => void submitRenameFolder()} disabled={busyAction}>
                保存
              </button>
              <button type="button" className="mp-btn-secondary" onClick={() => setRenaming(false)}>
                取消
              </button>
            </div>
          ) : null}

          {deletingFolder ? (
            <div className="mf-inline-form">
              <label className="mf-checkbox">
                <input
                  type="checkbox"
                  checked={deletingFolder.purgeLocal}
                  onChange={(e) => setDeletingFolder({ purgeLocal: e.target.checked })}
                />
                同时清理本机代理视频、封面和导出目录（SMB 原片不受影响）
              </label>
              <div className="mf-inline-actions">
                <button type="button" className="mp-btn-primary" onClick={() => void submitDeleteFolder()} disabled={busyAction}>
                  确认移除
                </button>
                <button type="button" className="mp-btn-secondary" onClick={() => setDeletingFolder(null)}>
                  取消
                </button>
              </div>
            </div>
          ) : null}

          <div className="vmf-toolbar-row">
            <div className="vmf-scheme-bar">
              <select
                aria-label="选择筛选方案"
                value={activeSchemeId}
                onChange={(e) => setActiveSchemeId(e.target.value)}
              >
                {!schemes.length ? <option value="">暂无方案</option> : null}
                {schemes.map((s) => (
                  <option key={s.id} value={s.id}>{s.name}</option>
                ))}
              </select>
              <button type="button" className="mp-btn-secondary" onClick={() => void openCreateScheme('create')}>
                新建方案
              </button>
              {detail ? (
                <>
                  <button type="button" className="mp-btn-secondary" onClick={() => void openCreateScheme('clone')}>
                    复制方案
                  </button>
                  <button type="button" className="mf-text-button" onClick={() => void submitDeleteScheme()} disabled={runActive || busyAction}>
                    删除方案
                  </button>
                </>
              ) : null}
            </div>

            {detail ? (
              <div className="mf-inline-actions">
                <div className="vmf-trial-group">
                  <input
                    className="vmf-trial-input"
                    type="number"
                    min={1}
                    max={200}
                    value={trialLimit}
                    onChange={(e) => setTrialLimit(Math.max(1, Number(e.target.value) || 5))}
                    aria-label="试跑条数"
                  />
                  <button type="button" className="mp-btn-secondary" onClick={() => void startScan(trialLimit)} disabled={runActive || busyAction}>
                    试跑前 {trialLimit} 条
                  </button>
                </div>
                <button type="button" className="mp-btn-primary" onClick={() => void startScan()} disabled={runActive || busyAction}>
                  {runActive ? '扫描切片中…' : '扫描并切片'}
                </button>
                {run?.status === 'interrupted' ? (
                  <button type="button" className="mp-btn-secondary" onClick={() => void resumeRun()} disabled={busyAction}>
                    继续中断任务
                  </button>
                ) : null}
                {run && (run.status === 'failed' || (run.counters.errors ?? 0) > 0) ? (
                  <button type="button" className="mp-btn-secondary" onClick={() => void retryFailed()} disabled={runActive || busyAction}>
                    重试失败项
                  </button>
                ) : null}
                <button type="button" className="mp-btn-primary" onClick={() => void handleExportPicked()} disabled={busyAction}>
                  导出已入选切片包
                </button>
                <button
                  type="button"
                  className="mp-btn-secondary"
                  onClick={() => {
                    setSyncOpen((v) => !v)
                    setSyncError(null)
                  }}
                  aria-expanded={syncOpen}
                >
                  同步到 UAT 媒体库
                </button>
                <a className="mp-btn-secondary" href={videoFilterCsvExportPath(detail.id)}>
                  导出 CSV
                </a>
              </div>
            ) : null}
          </div>

          {exportResult ? (
            <div className="mf-notice">
              导出完成：{exportResult.count} 条{exportResult.export_quality === '1080p' ? '1080p ' : '原画质'}切片 · <code>{exportResult.directory}</code>
            </div>
          ) : null}

          {detail && syncOpen ? (
            <div className="mf-card mf-sync">
              <div className="mf-sync-head">
                <div>
                  <span className="mf-kicker">原画质同步</span>
                  <h3>同步到 UAT 媒体库</h3>
                </div>
                <button
                  type="button"
                  className="mf-icon-button"
                  aria-label="关闭同步面板"
                  onClick={() => setSyncOpen(false)}
                >
                  ×
                </button>
              </div>
              <div className="mf-form-row">
                <label className="mf-sync-cookie">
                  AM 会话 Cookie
                  <input
                    type="password"
                    value={syncCookie}
                    onChange={(e) => setSyncCookie(e.target.value)}
                    placeholder="AMSessionId=…"
                    spellCheck={false}
                    autoComplete="off"
                  />
                </label>
                <label className="mf-sync-cookie">
                  选片范围
                  <select
                    value={syncScope}
                    onChange={(e) => setSyncScope(e.target.value as VideoFilterSyncScope)}
                  >
                    <option value="curated">精选 {syncLimit} 条（均衡挑片）</option>
                    <option value="picked">仅已入选</option>
                    <option value="all_passed">全部通过</option>
                  </select>
                </label>
                {syncScope === 'curated' ? (
                  <label className="mf-sync-cookie">
                    精选数量
                    <input
                      type="number"
                      min={1}
                      max={200}
                      value={syncLimit}
                      onChange={(e) => setSyncLimit(Math.max(1, Number(e.target.value) || 50))}
                    />
                  </label>
                ) : null}
              </div>
              {syncError ? <p className="mf-error">{syncError}</p> : null}
              <div className="mf-inline-actions">
                <button
                  type="button"
                  className="mp-btn-secondary"
                  onClick={() => void startUatSync(true)}
                  disabled={syncBusy || sync?.status === 'running'}
                >
                  预览清单（Dry-Run）
                </button>
                <button
                  type="button"
                  className="mp-btn-primary"
                  onClick={() => void startUatSync(false)}
                  disabled={syncBusy || sync?.status === 'running'}
                >
                  {sync?.status === 'running' ? '同步中…' : '开始原画质同步'}
                </button>
                {sync && (sync.status === 'succeeded' || sync.status === 'partial' || sync.status === 'failed') ? (
                  <button type="button" className="mf-text-button" onClick={() => setSync(null)}>
                    清除结果
                  </button>
                ) : null}
              </div>

              {sync ? (
                <div className="mf-sync-progress">
                  <div className="mf-progress">
                    <div className="mf-progress-track">
                      <span
                        style={{
                          width: `${
                            sync.counters.total > 0
                              ? Math.min(100, Math.round((sync.counters.done / sync.counters.total) * 100))
                              : 0
                          }%`,
                        }}
                      />
                    </div>
                    <div className="mf-progress-meta">
                      <strong>
                        {sync.dry_run
                          ? `共 ${sync.counters.total} 条`
                          : `${sync.counters.done} / ${sync.counters.total}`}
                      </strong>
                      {sync.dry_run && sync.summary?.estimated_total_gb !== undefined ? (
                        <span>预估体积 {sync.summary.estimated_total_gb.toFixed(3)} GB</span>
                      ) : (
                        <>
                          <span>已上传 {sync.counters.uploaded}</span>
                          <span>失败 {sync.counters.failed}</span>
                        </>
                      )}
                      {sync.current ? <span className="mf-progress-live">正在处理：{sync.current}</span> : null}
                    </div>
                  </div>
                  {sync.dry_run && sync.summary?.category_counts ? (
                    <div className="vmf-dim-line">
                      <span>大类：{Object.entries(sync.summary.category_counts).map(([k, v]) => `${k} ${v}`).join(' · ')}</span>
                      {sync.summary.orientation_counts ? (
                        <span>· 画幅：{Object.entries(sync.summary.orientation_counts).map(([k, v]) => `${ORIENTATION_LABEL[k] ?? k} ${v}`).join(' · ')}</span>
                      ) : null}
                    </div>
                  ) : null}
                  {sync.error ? <p className="mf-error">{sync.error}</p> : null}
                  {sync.items.length ? (
                    <ul className="mf-sync-items">
                      {sync.items.map((item, idx) => (
                        <li key={`${item.clip_id ?? item.name}-${idx}`} className={`is-${item.status}`}>
                          <strong>{item.filename || item.name}</strong>
                          <span>
                            {item.category ? `${item.category}` : ''}
                            {item.orientation ? ` · ${ORIENTATION_LABEL[item.orientation] ?? item.orientation}` : ''}
                            {item.export_mode ? ` · ${item.export_mode}` : ''}
                          </span>
                          <em>
                            {item.status === 'uploaded'
                              ? '已上传'
                              : item.status === 'planned'
                                ? `${item.resolution || ''}`
                                : item.message || '失败'}
                          </em>
                        </li>
                      ))}
                    </ul>
                  ) : null}
                </div>
              ) : null}
            </div>
          ) : null}

          {run ? (
            <div className={`mf-run mf-run-${run.status}`}>
              <div className="mf-run-head">
                <strong>{RUN_LABEL[run.status] ?? run.status}</strong>
                {run.current_file ? <span>当前：{run.current_file}</span> : null}
                {run.error ? <span className="mf-error-text">{run.error}</span> : null}
              </div>
              {scanned > 0 ? (
                <div className="mf-progress">
                  <div className="mf-progress-track">
                    <span style={{ width: `${progressPct}%` }} />
                  </div>
                  <div className="mf-progress-meta">
                    <strong>{handled} / {scanned}</strong>
                    <span>{progressPct}%</span>
                  </div>
                </div>
              ) : null}
              <div className="mf-counters">
                <div><span>原片总数</span><strong>{run.counters.scanned ?? 0}</strong></div>
                <div><span>新处理</span><strong>{run.counters.processed ?? 0}</strong></div>
                <div><span>增量跳过</span><strong>{run.counters.skipped ?? 0}</strong></div>
                <div><span>哈希去重</span><strong>{run.counters.dedup_skipped ?? 0}</strong></div>
                <div><span>产出切片</span><strong>{run.counters.clips_created ?? 0}</strong></div>
                <div><span>通过</span><strong>{run.counters.passed_clips ?? 0}</strong></div>
                <div><span>待复核</span><strong>{run.counters.uncertain_clips ?? 0}</strong></div>
                <div><span>不通过</span><strong>{run.counters.failed_clips ?? 0}</strong></div>
                <div><span>失败</span><strong>{run.counters.errors ?? 0}</strong></div>
              </div>
            </div>
          ) : null}
        </div>
      ) : null}

      {schemeForm ? (
        <div className="mf-card mf-scheme-form">
          <h3>{schemeForm.mode === 'clone' ? '复制视频筛选方案' : '新建视频筛选方案'}</h3>
          <label>
            方案名称
            <input
              value={schemeForm.name}
              onChange={(e) => setSchemeForm({ ...schemeForm, name: e.target.value })}
              placeholder="例如：朵颐全量切片清洗"
            />
          </label>

          <div className="mf-rules-editor">
            <span className="mf-kicker">商户业务红线</span>
            {schemeForm.rules.map((rule, idx) => (
              <div className="mf-rule-row" key={rule.id || idx}>
                <input
                  value={rule.text}
                  onChange={(e) => setSchemeForm({
                    ...schemeForm,
                    rules: schemeForm.rules.map((r, i) => (i === idx ? { ...r, text: e.target.value } : r)),
                  })}
                  placeholder="规则描述"
                />
                <textarea
                  rows={2}
                  value={rule.interpretation}
                  onChange={(e) => setSchemeForm({
                    ...schemeForm,
                    rules: schemeForm.rules.map((r, i) => (i === idx ? { ...r, interpretation: e.target.value } : r)),
                  })}
                  placeholder="判定边界解释"
                />
                <button
                  type="button"
                  className="mf-text-button"
                  onClick={() => setSchemeForm({
                    ...schemeForm,
                    rules: schemeForm.rules.filter((_, i) => i !== idx),
                  })}
                >
                  删除
                </button>
              </div>
            ))}
            <button
              type="button"
              className="mf-text-button"
              onClick={() => setSchemeForm({
                ...schemeForm,
                rules: [...schemeForm.rules, { id: `rule_${schemeForm.rules.length + 1}`, text: '', interpretation: '' }],
              })}
            >
              ＋新增红线规则
            </button>
          </div>

          <div>
            <span className="mf-kicker">通用内容避坑</span>
            <div className="vmf-pitfalls">
              {schemeForm.pitfalls.map((p, idx) => (
                <label className="mf-checkbox" key={p.id}>
                  <input
                    type="checkbox"
                    checked={p.enabled}
                    onChange={(e) => setSchemeForm({
                      ...schemeForm,
                      pitfalls: schemeForm.pitfalls.map((item, i) => (i === idx ? { ...item, enabled: e.target.checked } : item)),
                    })}
                  />
                  {p.label}
                </label>
              ))}
            </div>
          </div>

          <div className="mf-form-row">
            <label>
              绑定商户菜单表
              <select
                value={schemeForm.menuVersion}
                onChange={(e) => setSchemeForm({ ...schemeForm, menuVersion: e.target.value })}
              >
                <option value="">不绑定菜单（自由中文命名）</option>
                {menus.map((m) => (
                  <option key={m.menu_version} value={m.menu_version}>
                    {m.label}（{m.item_count} 菜品）
                  </option>
                ))}
              </select>
            </label>
            <label>
              子目录过滤（可选）
              <input
                value={schemeForm.subpathFilter}
                onChange={(e) => setSchemeForm({ ...schemeForm, subpathFilter: e.target.value })}
                placeholder="例如：09172026朵颐菜品补拍/视频"
              />
            </label>
            <label>
              分析模型
              <input
                list="vmf-model-presets"
                value={schemeForm.model}
                onChange={(e) => setSchemeForm({ ...schemeForm, model: e.target.value })}
              />
              <datalist id="vmf-model-presets">
                <option value="gpt-6-luna" />
                <option value="gemini-3.8-flash" />
                <option value="deepseek-v4-flash" />
                <option value="kie-gemini-4-argon" />
              </datalist>
            </label>
          </div>

          <div className="mf-form-row">
            <label className="mf-checkbox">
              <input
                type="checkbox"
                checked={schemeForm.recursive}
                onChange={(e) => setSchemeForm({ ...schemeForm, recursive: e.target.checked })}
              />
              包含子目录
            </label>
            <label>
              本机输出目录
              <input
                value={schemeForm.outputRoot}
                onChange={(e) => setSchemeForm({ ...schemeForm, outputRoot: e.target.value })}
              />
            </label>
          </div>

          <div className="mf-inline-actions">
            <button type="button" className="mp-btn-primary" onClick={() => void submitSchemeForm()} disabled={busyAction}>
              保存方案
            </button>
            <button type="button" className="mp-btn-secondary" onClick={() => setSchemeForm(null)}>
              取消
            </button>
          </div>
        </div>
      ) : null}

      {detail ? (
        <div className="mf-results">
          <div className="mf-results-head">
            <div className="mf-status-tabs">
              {STATUS_TABS.map((tab) => (
                <button
                  key={tab.key}
                  type="button"
                  className={`mf-status-tab${status === tab.key ? ' is-active' : ''}`}
                  onClick={() => setStatus(tab.key)}
                >
                  {tab.label}
                  <span>{counts[tab.key] ?? 0}</span>
                </button>
              ))}
            </div>

            <div className="vmf-filters">
              <select aria-label="大类筛选" value={category} onChange={(e) => setCategory(e.target.value)}>
                <option value="">全部大类</option>
                {(defaults?.categories ?? ['菜品食物', '后厨烹饪', '餐厅环境', '人物互动', '门头街景', '其他']).map((c) => (
                  <option key={c} value={c}>{c}</option>
                ))}
              </select>
              <select aria-label="横竖屏筛选" value={orientation} onChange={(e) => setOrientation(e.target.value)}>
                <option value="">全部画幅</option>
                <option value="landscape">横屏</option>
                <option value="portrait">竖屏</option>
                <option value="square">方屏</option>
              </select>
              <select aria-label="推荐段落筛选" value={role} onChange={(e) => setRole(e.target.value)}>
                <option value="">全部段落</option>
                {(defaults?.suggested_roles ?? ['Hook 吸睛开头', '核心菜品展示', '后厨工艺背书', '环境氛围转场', '结尾收尾']).map((r) => (
                  <option key={r} value={r}>{r}</option>
                ))}
              </select>
              <select aria-label="音频属性筛选" value={audioType} onChange={(e) => setAudioType(e.target.value)}>
                <option value="">全部音频</option>
                {(defaults?.audio_types ?? ['烹饪现场声', '环境嘈杂建议静音', '含人声说话', '无声']).map((a) => (
                  <option key={a} value={a}>{a}</option>
                ))}
              </select>
              <form
                className="mf-inline-actions"
                onSubmit={(e) => {
                  e.preventDefault()
                  setSearch(searchDraft.trim())
                }}
              >
                <input
                  value={searchDraft}
                  onChange={(e) => setSearchDraft(e.target.value)}
                  placeholder="搜索菜名、动作、标签、原片"
                />
                <button type="submit" className="mp-btn-secondary">搜索</button>
              </form>
              <div className="vmf-view-switch" role="group" aria-label="浏览模式">
                <button
                  type="button"
                  className={viewMode === 'flat' ? 'is-active' : ''}
                  onClick={() => setViewMode('flat')}
                >
                  平铺
                </button>
                <button
                  type="button"
                  className={viewMode === 'grouped' ? 'is-active' : ''}
                  onClick={() => setViewMode('grouped')}
                >
                  按菜品/相似归组
                </button>
              </div>
            </div>
          </div>

          {clipsLoading ? <p className="mf-muted">正在加载切片…</p> : null}

          {!clipsLoading && totalClips === 0 ? (
            <div className="mf-empty">
              <strong>暂无切片结果</strong>
              <p>点击「试跑前 5 条」或「扫描并切片」开始处理视频。</p>
            </div>
          ) : null}

          {viewMode === 'grouped' ? (
            groupedClips.map((group) => (
              <div className="vmf-group-section" key={group.id}>
                <div className="vmf-group-header">
                  <strong>{group.title}</strong>
                  <span>{group.items.length} 条切片</span>
                </div>
                <div className="vmf-grid">{group.items.map(renderClipCard)}</div>
              </div>
            ))
          ) : (
            <div className="vmf-grid">{clips.map(renderClipCard)}</div>
          )}
        </div>
      ) : null}
    </section>
  )
}
