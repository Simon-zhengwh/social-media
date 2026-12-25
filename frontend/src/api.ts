import type {
  Asset,
  PosterFinalization,
  PosterFinalizationContext,
  OriginalReplacementItem,
  OriginalReplacementTask,
  LogoOverlayBox,
  BrandDetail,
  BrandLogoImage,
  BrandMode,
  BrandColor,
  BrandStyleFields,
  BrandRules,
  BrandStyle,
  ImageModel,
  PlatformPreset,
  Ratio,
  WholeImageTaskGroupFilter,
  WholeImageTaskGroupPage,
  WholeImageTask,
  WholeImageVersion,
  PosterSeriesWorkspace,
  PosterSeriesGroup,
  PosterSeriesPage,
  PosterSeriesRunPayload,
  PosterSeriesHtmlSavePayload,
  PosterEditBatch,
  PosterEditTask,
  MaterialFilterDefaults,
  MaterialFilterEvaluation,
  MaterialTagGroups,
  MaterialFilterFolder,
  MaterialFilterFolderCreateResult,
  MaterialFilterResultsPage,
  MaterialFilterRun,
  MaterialFilterSync,
  MaterialFilterScheme,
  MaterialGroup,
  MaterialGroupFilesPage,
  MaterialGroupRun,
  MaterialGroupsPage,
  MaterialGroupMergeRequest,
  MaterialRecognitionRequest,
  MaterialFileAttemptsPage,
  VideoReviewBatchDetail,
  VideoReviewBatchesResponse,
  VideoReviewExport,
  VideoReviewFeedback,
  VideoReviewFeedbackStatus,
  VideoReviewRulesExport,
  VideoReviewScope,
  VideoReviewVersion,
  VideoReviewVideosExport,
  VideoReviewVideosResponse,
} from './types'


export type LocalDevProbe = {
  /** Merchant to open when the backend runs with AM_BYPASS_LOCAL, else empty. */
  merchantId: string
  /** True when this backend runs with the local AM bypass (AM_BYPASS_LOCAL on loopback). */
  localBypass: boolean
  /** True when /api/health could not be reached at all, usually a stopped backend. */
  backendUnreachable: boolean
  /** Health error message when /api/health answered 503 (e.g. local MongoDB stopped). */
  healthMessage?: string
}

/**
 * Ask the backend which merchant local dev should open.
 *
 * Only a server started with AM_BYPASS_LOCAL answers with an id, so a deployed
 * build keeps asking the operator to come in through AM Console. The reachability
 * flag lets the caller tell "backend stopped" apart from "no bypass here".
 */
export async function probeLocalDevMerchant(): Promise<LocalDevProbe> {
  try {
    const response = await fetch('/api/health')
    if (!response.ok && response.status !== 503) {
      return { merchantId: '', localBypass: false, backendUnreachable: false }
    }
    const payload = (await response.json()) as {
      local_merchant_id?: unknown
      local_bypass?: unknown
      status?: unknown
      message?: unknown
    }
    const value = payload.local_merchant_id
    const merchantId = typeof value === 'string' ? value.trim() : ''
    const healthMessage =
      payload.status === 'error' && typeof payload.message === 'string'
        ? payload.message.trim()
        : undefined
    return {
      merchantId,
      localBypass: payload.local_bypass === true || Boolean(merchantId),
      backendUnreachable: false,
      healthMessage,
    }
  } catch {
    return { merchantId: '', localBypass: false, backendUnreachable: true }
  }
}

export function merchantIdFromLocation(): string {
  return new URLSearchParams(window.location.search).get('merchant_id')?.trim() ?? ''
}

export function merchantPath(path: string): string {
  if (
    path === '/api/platforms' ||
    path === '/api/health' ||
    // Merchant selection requires an existing AM context, validated by the server.
    path === '/api/merchants' ||
    path.startsWith('/api/merchants/') ||
    path.startsWith('/api/merchants?') ||
    // The media migration tool carries both merchant ids in its own body.
    path === '/api/media-migration' ||
    path.startsWith('/api/media-migration/') ||
    path.startsWith('/api/media-migration?')
  ) {
    return path
  }
  if (!path.startsWith('/api/')) throw new ApiError('API 路径缺少 /api 前缀', 'invalid_api_path')
  const merchantId = merchantIdFromLocation()
  if (!merchantId) throw new ApiError('缺少商家上下文，请从 AM Console 重新进入', 'merchant_context_missing')
  return `/api/merchants/${encodeURIComponent(merchantId)}${path.slice(4)}`
}

export async function apiFetch(path: string, init: RequestInit = {}): Promise<Response> {
  const method = (init.method ?? 'GET').toUpperCase()
  const headers = new Headers(init.headers)
  if (!['GET', 'HEAD', 'OPTIONS'].includes(method)) headers.set('X-Media-Request', '1')
  return fetch(merchantPath(path), { ...init, method, headers, credentials: 'same-origin' })
}

export class ApiError extends Error {
  code: string
  /** HTTP status when the failure came from a response; 0 for local validation errors. */
  status: number

  constructor(message: string, code = 'request_failed', status = 0) {
    super(message)
    this.code = code
    this.status = status
  }
}

async function parseResponse<T>(response: Response): Promise<T> {
  let payload: unknown = null
  try {
    payload = await response.json()
  } catch {
    payload = null
  }
  if (!response.ok) {
    const body = payload as
      | { detail?: unknown; error?: { code?: string; message?: string } }
      | null
    let message = '请求失败，请稍后重试'
    if (body?.error?.message) {
      message = body.error.message
    } else if (typeof body?.detail === 'string') {
      message = body.detail
    } else if (Array.isArray(body?.detail)) {
      message = body.detail
        .map((item) =>
          typeof item === 'object' && item && 'msg' in item
            ? String((item as { msg: unknown }).msg)
            : String(item),
        )
        .join('；')
    }
    throw new ApiError(message, body?.error?.code ?? `http_${response.status}`, response.status)
  }
  return payload as T
}

export type AssetPage = { items: Asset[]; total: number; skip: number; limit: number }

export async function getPosterFinalization(taskId: string, versionId: string, outputId: string): Promise<PosterFinalizationContext> {
  const query = new URLSearchParams({ version_id: versionId, output_id: outputId })
  return parseResponse(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/finalization?${query}`))
}

export async function savePosterFinalization(taskId: string, versionId: string, outputId: string, expectedRevision: string | null): Promise<PosterFinalization> {
  return parseResponse(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/finalization`, {
    method: 'PUT', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ version_id: versionId, output_id: outputId, expected_revision: expectedRevision }),
  }))
}

export async function revokePosterFinalization(taskId: string, expectedRevision: string): Promise<void> {
  const query = new URLSearchParams({ expected_revision: expectedRevision })
  await parseResponse(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/finalization?${query}`, { method: 'DELETE' }))
}

export async function listAssetUsages(assetId: string): Promise<PosterFinalization[]> {
  return parseResponse(await apiFetch(`/api/assets/${encodeURIComponent(assetId)}/usages`))
}

export async function listWorkspaceFinalizations(workspaceId: string): Promise<PosterFinalization[]> {
  return parseResponse(await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/finalizations`))
}

export async function listAssetPage(
  keyword = '',
  skip = 0,
  limit = 24,
  tag = '',
  searchId = '',
): Promise<AssetPage> {
  const params = new URLSearchParams({ keyword, skip: String(skip), limit: String(limit), tag })
  if (searchId) params.set('search_id', searchId)
  const response = await apiFetch(`/api/am-assets?${params.toString()}`)
  return parseResponse<AssetPage>(response)
}

export type AssetSearchGroup = {
  input: string
  equivalents: { simplified: string; traditional: string; english: string }
  expansions: string[]
}

/** A submitted search: the vocabulary is fixed here, so paging never calls the model again. */
export type AssetSearch = {
  id: string
  query: string
  mode: 'literal' | 'semantic'
  degraded: boolean
  degraded_reason: string | null
  groups: AssetSearchGroup[]
  model: string
  total: number
  expires_at: string
}

export async function createAssetSearch(query: string, semantic: boolean): Promise<AssetSearch> {
  return parseResponse(await apiFetch('/api/asset-searches', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ query, semantic }),
  }))
}

export type AssetIndexRun = {
  id: string
  mode: 'initialize' | 'reindex' | 'describe'
  status: 'queued' | 'running' | 'succeeded' | 'failed' | 'interrupted'
  counters: { total?: number; succeeded?: number; failed?: number; skipped?: number; remaining?: number }
  errors: { asset_id: string; message: string; at: string }[]
  error: string | null
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type AssetIndexSummary = {
  total: number
  described: number
  failed: number
  running: number
  pending: number
  active_run: AssetIndexRun | null
  last_run: AssetIndexRun | null
}

export async function getAssetIndex(): Promise<AssetIndexSummary> {
  return parseResponse(await apiFetch('/api/asset-index'))
}

export async function createAssetIndexRun(
  mode: 'reindex' | 'retry',
  requestId = '',
): Promise<AssetIndexRun> {
  return parseResponse(await apiFetch('/api/asset-index-runs', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ mode, request_id: requestId }),
  }))
}

export async function listAssets(): Promise<Asset[]> {
  const page = await listAssetPage('', 0, 100)
  return page.items
}

export type MerchantFeatures = {
  /** True when AM Console's media library is reachable, so uploads are real AM resources. */
  am_media_library?: boolean
  maintenance_cli?: boolean
  /** Agent benchmark pages are a local-dev tool and stay hidden on deployed sites. */
  agent_tests?: boolean
  /** SMB material filtering reads this machine's folders, so it is local-only. */
  material_filters?: boolean
  /** UAT → Prod media migration is a local operator tool as well. */
  media_migration?: boolean
  /** True when this backend runs with the local AM bypass. */
  localBypass?: boolean
}

export type MerchantContext = {
  merchant: { user_id: string; user_name: string; merchant_id: string; merchant_name: string }
  profile: unknown
  features?: MerchantFeatures
}

export type MerchantOption = { id: string; name: string }

function requireMerchantContext(): string {
  const merchantId = merchantIdFromLocation()
  if (!merchantId) throw new ApiError('缺少商家上下文，请从 AM Console 重新进入', 'merchant_context_missing')
  return merchantId
}

/**
 * The imported social-media merchant catalog.
 * The current merchant is sent only as an AM session context for authorization.
 */
export async function listMerchants(keyword = ''): Promise<MerchantOption[]> {
  const params = new URLSearchParams({ context_merchant_id: requireMerchantContext() })
  if (keyword.trim()) params.set('keyword', keyword.trim())
  const page = await apiFetch(`/api/merchants?${params.toString()}`)
  const result = await parseResponse<{ total: number; merchants: MerchantOption[] }>(page)
  return result.merchants ?? []
}

export async function getMerchantContext(): Promise<MerchantContext> {
  return parseResponse<MerchantContext>(await apiFetch('/api/context'))
}

export async function refreshOriginalReplacement(taskId: string, replacementId: string): Promise<OriginalReplacementTask> {
  return parseResponse<OriginalReplacementTask>(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements/${encodeURIComponent(replacementId)}/refresh-result`, { method: 'POST' }))
}

export async function restoreOriginalReplacementArtifacts(taskId: string, replacementId: string): Promise<OriginalReplacementTask> {
  return parseResponse<OriginalReplacementTask>(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements/${encodeURIComponent(replacementId)}/artifacts/restore`, { method: 'POST' }))
}

export async function listOriginalReplacements(taskId: string): Promise<OriginalReplacementTask[]> {
  return parseResponse<OriginalReplacementTask[]>(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements`))
}

export async function createOriginalReplacement(taskId: string, sourceVersionId: string, sourceOutputId: string,
  replacements: OriginalReplacementItem[], splitAllElements = false, kind: 'agent' | 'model' = 'agent',
  candidateModel?: ImageModel): Promise<OriginalReplacementTask> {
  return parseResponse<OriginalReplacementTask>(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ source_version_id: sourceVersionId, source_output_id: sourceOutputId, replacements,
      split_all_elements: kind === 'agent' && splitAllElements,
      ...(kind === 'model' ? { kind, candidate_model: candidateModel } : {}) }),
  }))
}

export async function retryModelReplacement(taskId: string, replacementId: string, feedback: string): Promise<OriginalReplacementTask> {
  return parseResponse<OriginalReplacementTask>(await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements/${encodeURIComponent(replacementId)}/feedback`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ feedback }) },
  ))
}

export async function retryOriginalReplacementCandidate(taskId: string, replacementId: string, model: ImageModel, forCrop = false): Promise<OriginalReplacementTask> {
  return parseResponse<OriginalReplacementTask>(await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/original-replacements/${encodeURIComponent(replacementId)}/candidates/${encodeURIComponent(model)}/retry${forCrop ? '?for_crop=true' : ''}`,
    { method: 'POST' },
  ))
}

export async function applyOriginalReplacement(task: WholeImageTask, replacementId: string, candidateModel?: ImageModel,
  compositedBase64?: string, logoBox?: LogoOverlayBox): Promise<WholeImageTask> {
  return parseResponse<WholeImageTask>(await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(task.id)}/original-replacements/${encodeURIComponent(replacementId)}/apply`, {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({
      expected_current_version_id: task.current_version_id, expected_current_output_id: task.current_output_id,
      candidate_model: candidateModel,
      ...(compositedBase64 ? { composited_png_base64: compositedBase64, logo_box: logoBox ?? null } : {}),
    }),
  }))
}

export async function listPlatforms(): Promise<PlatformPreset[]> {
  const response = await apiFetch('/api/platforms')
  return parseResponse<PlatformPreset[]>(response)
}

export async function listBrands(): Promise<BrandStyle[]> {
  const response = await apiFetch('/api/brands')
  return parseResponse<BrandStyle[]>(response)
}

export async function getBrand(brandId: string): Promise<BrandDetail> {
  const response = await apiFetch(`/api/brands/${encodeURIComponent(brandId)}`)
  return parseResponse<BrandDetail>(response)
}

export type UpdateBrandPayload = {
  schema_version?: number
  style_fields?: BrandStyleFields | null
  name: string
  short_name: string
  summary: string
  platform_id: string
  placement_id: string
  colors: BrandColor[]
  platform: string
  note: string
  layout_guide: string
  background_guide: string
  logo_keywords: string[]
  is_default: boolean
  cover_asset_id?: string | null
}

export async function createBrand(payload: UpdateBrandPayload): Promise<BrandDetail> {
  return parseResponse<BrandDetail>(await apiFetch('/api/brands', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }))
}

export async function initializeBrandFromProfile(): Promise<BrandDetail & { created: boolean }> {
  return parseResponse<BrandDetail & { created: boolean }>(await apiFetch('/api/brands/initialize-from-profile', {
    method: 'POST',
  }))
}

export async function previewBrand(payload: UpdateBrandPayload): Promise<{ prompt: string }> {
  return parseResponse<{ prompt: string }>(await apiFetch('/api/brands/preview', {
    method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }))
}

export async function getBrandRules(): Promise<BrandRules> {
  return parseResponse<BrandRules>(await apiFetch('/api/brand-rules'))
}

export async function updateBrandRules(payload: BrandRules): Promise<BrandRules> {
  return parseResponse<BrandRules>(await apiFetch('/api/brand-rules', {
    method: 'PUT', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload),
  }))
}

export async function updateBrand(
  brandId: string,
  payload: UpdateBrandPayload,
): Promise<BrandDetail> {
  const response = await apiFetch(`/api/brands/${encodeURIComponent(brandId)}`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  return parseResponse<BrandDetail>(response)
}

export async function deleteBrand(brandId: string): Promise<void> {
  const response = await apiFetch(`/api/brands/${encodeURIComponent(brandId)}`, {
    method: 'DELETE',
  })
  await parseResponse<void>(response)
}
export async function uploadBrandReference(
  brandId: string,
  file: File,
): Promise<BrandDetail> {
  const form = new FormData()
  form.append('file', file)
  const response = await apiFetch(
    `/api/brands/${encodeURIComponent(brandId)}/references`,
    { method: 'POST', body: form },
  )
  return parseResponse<BrandDetail>(response)
}

export async function deleteBrandReference(
  brandId: string,
  assetId: string,
): Promise<BrandDetail> {
  const response = await apiFetch(
    `/api/brands/${encodeURIComponent(brandId)}/references/${encodeURIComponent(assetId)}`,
    { method: 'DELETE' },
  )
  return parseResponse<BrandDetail>(response)
}

export type BrandLogoSet = { logo_asset_ids: string[]; logo_images: BrandLogoImage[] }

export async function getBrandLogos(): Promise<BrandLogoSet> {
  return parseResponse<BrandLogoSet>(await apiFetch('/api/brand-logos'))
}

export async function uploadBrandLogos(files: File[]): Promise<BrandLogoSet> {
  const form = new FormData()
  files.forEach((file) => form.append('files', file))
  const response = await apiFetch('/api/brand-logos', { method: 'POST', body: form })
  return parseResponse<BrandLogoSet>(response)
}

export async function deleteBrandLogo(assetId: string): Promise<BrandLogoSet> {
  const response = await apiFetch(
    `/api/brand-logos/${encodeURIComponent(assetId)}`,
    { method: 'DELETE' },
  )
  return parseResponse<BrandLogoSet>(response)
}

export async function duplicateBrand(
  brandId: string,
  payload: { name?: string; platform_id?: string; placement_id?: string },
): Promise<BrandDetail> {
  const response = await apiFetch(`/api/brands/${encodeURIComponent(brandId)}/duplicate`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  return parseResponse<BrandDetail>(response)
}

const MAX_UPLOAD_BYTES = 20_000_000

export async function uploadAsset(file: File): Promise<Asset> {
  if (file.size > MAX_UPLOAD_BYTES) {
    throw new ApiError(`文件超过 ${MAX_UPLOAD_BYTES / 1_000_000} MB 限制`, 'file_too_large')
  }
  const form = new FormData()
  form.append('file', file)
  const response = await apiFetch('/api/assets', { method: 'POST', body: form })
  return parseResponse<Asset>(response)
}


export async function updateAssetTags(assetId: string, tags: string[]): Promise<Asset> {
  const response = await apiFetch(`/api/assets/${encodeURIComponent(assetId)}/tags`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ tags }),
  })
  return parseResponse<Asset>(response)
}

export async function renameAsset(assetId: string, name: string): Promise<Asset> {
  const response = await apiFetch(`/api/assets/${encodeURIComponent(assetId)}/name`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ name }),
  })
  return parseResponse<Asset>(response)
}

export async function deleteAsset(assetId: string, force = false): Promise<void> {
  const query = force ? '?force=true' : ''
  const response = await apiFetch(`/api/assets/${encodeURIComponent(assetId)}${query}`, {
    method: 'DELETE',
  })
  if (!response.ok) {
    await parseResponse<unknown>(response)
  }
}

export type AssetDeleteResult = { deleted: string[]; am_deleted: string[]; local_deleted: string[] }

/** One or many assets at a time; the server also drops the AM media-library record. */
export async function deleteAssets(assetIds: string[], force = false): Promise<AssetDeleteResult> {
  const response = await apiFetch('/api/assets/delete', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ ids: assetIds, force }),
  })
  return parseResponse<AssetDeleteResult>(response)
}

export type WholeImageTaskCreatePayload = {
  reference_asset_ids?: string[] | null
  image_model?: ImageModel
  prompt: string
  prompt_optimized?: boolean
  ratio?: Ratio
  brand_id?: string | null
  brand_mode?: BrandMode
  logo_asset_id?: string | null
  style_reference_asset_ids?: string[]
  candidate_count?: number
  candidate_batch_id?: string | null
  generation_workspace_id?: string | null
  workspace_title?: string
  candidate_index?: number
  product_asset_ids?: string[]
  platform_id?: string | null
  placement_id?: string | null
  include_store_address?: boolean
  include_store_phone?: boolean
  store_place_id?: string | null
}

export async function createWholeImageTask(
  payload: WholeImageTaskCreatePayload,
): Promise<WholeImageTask> {
  const response = await apiFetch('/api/whole-image/tasks', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  return parseResponse<WholeImageTask>(response)
}

export async function listWholeImageTaskBatch(batchId: string): Promise<WholeImageTask[]> {
  const response = await apiFetch(`/api/whole-image/batches/${encodeURIComponent(batchId)}`)
  return parseResponse<WholeImageTask[]>(response)
}

export async function listWholeImageWorkspace(workspaceId: string): Promise<WholeImageTask[]> {
  const response = await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/tasks`)
  return parseResponse<WholeImageTask[]>(response)
}

type WorkspaceTitle = { title: string | null; created_at: string }

export async function getWholeImageWorkspaceTitle(workspaceId: string): Promise<WorkspaceTitle> {
  const response = await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/title`)
  return parseResponse<WorkspaceTitle>(response)
}

export async function renameWholeImageWorkspace(workspaceId: string, title: string): Promise<WorkspaceTitle> {
  const response = await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/title`, {
    method: 'PUT',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ title }),
  })
  return parseResponse<WorkspaceTitle>(response)
}

export type PosterCostChild = {
  id: string
  kind: 'image' | 'llm' | 'agent'
  target: string
  started_at: string | null
  cost_usd: number | null
  credits: number | null
  children?: PosterCostChild[]
}

export type PosterCostCall = PosterCostChild & {
  operation: string
  image_number: number | null
  status: string
  children: PosterCostChild[]
}

export type PosterCostReport = {
  total_usd: number | null
  total_credits: number
  call_count: number
  pending_count: number
  unreported_count: number
  calls?: PosterCostCall[]
}

export async function getPosterCosts(workspaceId: string, details: boolean, signal: AbortSignal): Promise<PosterCostReport> {
  const query = details ? '?details=true' : ''
  return parseResponse(await apiFetch(
    '/api/whole-image/workspaces/' + encodeURIComponent(workspaceId) + '/costs' + query,
    { signal, cache: 'no-store' },
  ))
}

export async function deleteWholeImageCandidate(taskId: string): Promise<void> {
  const response = await apiFetch(`/api/whole-image/tasks/${encodeURIComponent(taskId)}/candidate`, { method: 'DELETE' })
  if (!response.ok) await parseResponse<unknown>(response)
}

export async function listWholeImageTaskGroups(options: {
  status?: WholeImageTaskGroupFilter
  limit?: number
  cursor?: string | null
} = {}): Promise<WholeImageTaskGroupPage> {
  const params = new URLSearchParams({
    status: options.status ?? 'all',
    limit: String(options.limit ?? 24),
  })
  if (options.cursor) {
    params.set('cursor', options.cursor)
  }
  const response = await apiFetch(`/api/whole-image/tasks?${params.toString()}`)
  return parseResponse<WholeImageTaskGroupPage>(response)
}

export async function retryWholeImageTask(taskId: string): Promise<WholeImageTask> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/retry`,
    { method: 'POST' },
  )
  return parseResponse<WholeImageTask>(response)
}

export async function getWholeImageTask(taskId: string): Promise<WholeImageTask> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}`,
  )
  return parseResponse<WholeImageTask>(response)
}

export async function createWholeImageEdit(
  taskId: string,
  instruction: string,
  sourceVersionId: string,
  sourceOutputId?: string | null,
  referenceAssetIds: string[] = [],
  referenceMode: 'legacy' | 'unified' = 'legacy',
  imageModel?: ImageModel,
): Promise<WholeImageTask> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/edits`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({
        instruction,
        source_version_id: sourceVersionId,
        source_output_id: sourceOutputId ?? null,
        reference_asset_ids: referenceAssetIds,
        reference_mode: referenceMode,
        image_model: imageModel,
      }),
    },
  )
  return parseResponse<WholeImageTask>(response)
}

export async function selectWholeImageOutput(
  taskId: string,
  versionId: string,
  outputId: string,
): Promise<WholeImageTask> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/versions/${encodeURIComponent(versionId)}/outputs/${encodeURIComponent(outputId)}/select`,
    { method: 'POST' },
  )
  return parseResponse<WholeImageTask>(response)
}

export async function listWholeImageVersions(
  taskId: string,
): Promise<WholeImageVersion[]> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/versions`,
  )
  return parseResponse<WholeImageVersion[]>(response)
}

export async function selectWholeImageVersion(
  taskId: string,
  versionId: string,
): Promise<WholeImageTask> {
  const response = await apiFetch(
    `/api/whole-image/tasks/${encodeURIComponent(taskId)}/versions/${encodeURIComponent(versionId)}/select`,
    { method: 'POST' },
  )
  return parseResponse<WholeImageTask>(response)
}

export async function listTaskCenterGroups(options: {
  status?: WholeImageTaskGroupFilter
  kind?: 'all' | 'generate' | 'original_replace'
  limit?: number
  cursor?: string | null
} = {}): Promise<WholeImageTaskGroupPage> {
  const params = new URLSearchParams({
    status: options.status ?? 'all',
    kind: options.kind ?? 'all',
    limit: String(options.limit ?? 24),
  })
  if (options.cursor) params.set('cursor', options.cursor)
  const response = await apiFetch(`/api/task-center?${params.toString()}`)
  return parseResponse<WholeImageTaskGroupPage>(response)
}

export type PromptOptimizePayload = {
  workspace_id?: string
  reference_asset_ids?: string[] | null
  prompt: string
  brand_mode: BrandMode
  brand_id?: string | null
  logo_asset_id?: string | null
  style_reference_asset_ids: string[]
  product_asset_ids: string[]
  platform_id?: string | null
  placement_id?: string | null
  include_store_address?: boolean
  include_store_phone?: boolean
  store_place_id?: string | null
}

export async function optimizePrompt(
  payload: PromptOptimizePayload,
): Promise<{ prompt: string }> {
  const response = await apiFetch('/api/prompts/optimize', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  })
  return parseResponse<{ prompt: string }>(response)
}

export async function createPosterEditBatch(
 prompt: string,
 assetIds: string[],
 candidateCount: number,
): Promise<PosterEditBatch> {
 const response = await apiFetch('/api/poster-edits/batches', {
 method: 'POST',
 headers: { 'Content-Type': 'application/json' },
 body: JSON.stringify({
 prompt,
 asset_ids: assetIds,
 candidate_count: candidateCount,
 }),
 })
 return parseResponse<PosterEditBatch>(response)
}

export async function getPosterEditBatch(batchId: string): Promise<PosterEditBatch> {
 const response = await apiFetch(`/api/poster-edits/batches/${encodeURIComponent(batchId)}`)
 return parseResponse<PosterEditBatch>(response)
}

export async function getPosterEdit(taskId: string): Promise<PosterEditTask> {
 const response = await apiFetch(`/api/poster-edits/${encodeURIComponent(taskId)}`)
 return parseResponse<PosterEditTask>(response)
}


/* --- Local SMB material filtering ---------------------------------------- */

export type MaterialFilterSchemePayload = {
  name: string
  rules?: Array<{ id: string; text: string; interpretation: string }>
  recursive?: boolean
  output_root?: string
  model?: string
}

export async function listMaterialFilterFolders(): Promise<MaterialFilterFolder[]> {
  const page = await apiFetch('/api/material-filters/folders')
  const body = await parseResponse<{ items: MaterialFilterFolder[] }>(page)
  return body.items ?? []
}

export async function addMaterialFilterFolder(input: string): Promise<MaterialFilterFolderCreateResult> {
  return parseResponse<MaterialFilterFolderCreateResult>(await apiFetch('/api/material-filters/folders', {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ input }),
  }))
}

export async function deleteMaterialFilterFolder(
  folderId: string,
  purgeLocal = false,
): Promise<{ deleted: string; schemes: number; evaluations: number }> {
  const query = purgeLocal ? '?purge_local=true' : ''
  return parseResponse<{ deleted: string; schemes: number; evaluations: number }>(await apiFetch(
    `/api/material-filters/folders/${encodeURIComponent(folderId)}${query}`,
    { method: 'DELETE' },
  ))
}

export async function renameMaterialFilterFolder(
  folderId: string,
  displayName: string,
): Promise<MaterialFilterFolder> {
  return parseResponse<MaterialFilterFolder>(await apiFetch(
    `/api/material-filters/folders/${encodeURIComponent(folderId)}`,
    { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ display_name: displayName }) },
  ))
}

export async function listMaterialFilterSchemes(folderId: string): Promise<MaterialFilterScheme[]> {
  const body = await parseResponse<{ items: MaterialFilterScheme[] }>(await apiFetch(
    `/api/material-filters/folders/${encodeURIComponent(folderId)}/schemes`,
  ))
  return body.items ?? []
}

export async function createMaterialFilterScheme(
  folderId: string,
  payload: MaterialFilterSchemePayload,
): Promise<MaterialFilterScheme> {
  return parseResponse<MaterialFilterScheme>(await apiFetch(
    `/api/material-filters/folders/${encodeURIComponent(folderId)}/schemes`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function getMaterialFilterScheme(schemeId: string): Promise<MaterialFilterScheme> {
  return parseResponse<MaterialFilterScheme>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}`,
  ))
}

export async function cloneMaterialFilterScheme(
  schemeId: string,
  payload: { name?: string; rules?: MaterialFilterSchemePayload['rules']; recursive?: boolean },
): Promise<MaterialFilterScheme> {
  return parseResponse<MaterialFilterScheme>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/clone`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function getMaterialFilterDefaults(): Promise<MaterialFilterDefaults> {
  return parseResponse<MaterialFilterDefaults>(await apiFetch('/api/material-filters/defaults'))
}

export async function startMaterialFilterRun(
  schemeId: string,
  requestId: string,
  limit?: number,
): Promise<MaterialFilterRun> {
  return parseResponse<MaterialFilterRun>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/runs`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(limit ? { request_id: requestId, limit } : { request_id: requestId }),
    },
  ))
}

export async function getMaterialFilterRun(runId: string): Promise<MaterialFilterRun> {
  return parseResponse<MaterialFilterRun>(await apiFetch(
    `/api/material-filters/runs/${encodeURIComponent(runId)}`,
  ))
}

export async function resumeMaterialFilterRun(runId: string): Promise<MaterialFilterRun> {
  return parseResponse<MaterialFilterRun>(await apiFetch(
    `/api/material-filters/runs/${encodeURIComponent(runId)}/resume`,
    { method: 'POST' },
  ))
}

export async function retryMaterialFilterFailed(runId: string): Promise<MaterialFilterRun> {
  return parseResponse<MaterialFilterRun>(await apiFetch(
    `/api/material-filters/runs/${encodeURIComponent(runId)}/retry-failed`,
    { method: 'POST' },
  ))
}

export type MaterialFilterSort = 'judged' | 'name' | 'path'

export async function listMaterialFilterResults(
  schemeId: string,
  options: { status?: string; q?: string; skip?: number; limit?: number; sort?: MaterialFilterSort } = {},
): Promise<MaterialFilterResultsPage> {
  const params = new URLSearchParams({
    status: options.status ?? 'all',
    q: options.q ?? '',
    skip: String(options.skip ?? 0),
    limit: String(options.limit ?? 24),
    sort: options.sort ?? 'judged',
  })
  return parseResponse<MaterialFilterResultsPage>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/results?${params.toString()}`,
  ))
}

export async function updateMaterialFilterMetadata(
  evaluationId: string,
  payload: { display_name?: string; tags?: string[]; tag_groups?: MaterialTagGroups },
): Promise<MaterialFilterEvaluation> {
  return parseResponse<MaterialFilterEvaluation>(await apiFetch(
    `/api/material-filters/evaluations/${encodeURIComponent(evaluationId)}/metadata`,
    { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function setMaterialFilterPick(
  evaluationId: string,
  picked: boolean,
): Promise<MaterialFilterEvaluation> {
  return parseResponse<MaterialFilterEvaluation>(await apiFetch(
    `/api/material-filters/evaluations/${encodeURIComponent(evaluationId)}/pick`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ picked }) },
  ))
}

export async function bulkPickMaterialFilter(
  schemeId: string,
  ids: string[],
  picked: boolean,
): Promise<{ updated: number; picked: boolean }> {
  return parseResponse<{ updated: number; picked: boolean }>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/picks`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ ids, picked }) },
  ))
}

export async function reviewMaterialFilterEvaluation(
  evaluationId: string,
  payload: { decision: 'pass' | 'fail'; source_sha256: string; request_id: string },
): Promise<MaterialFilterEvaluation> {
  return parseResponse<MaterialFilterEvaluation>(await apiFetch(
    `/api/material-filters/evaluations/${encodeURIComponent(evaluationId)}/review`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function recheckMaterialFilterEvaluation(
  evaluationId: string,
): Promise<MaterialFilterEvaluation> {
  return parseResponse<MaterialFilterEvaluation>(await apiFetch(
    `/api/material-filters/evaluations/${encodeURIComponent(evaluationId)}/recheck`,
    { method: 'POST' },
  ))
}

export async function startMaterialFilterUatSync(
  schemeId: string,
  payload: { cookie: string; force?: boolean; limit?: number; dry_run?: boolean },
): Promise<MaterialFilterSync> {
  return parseResponse<MaterialFilterSync>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/sync-uat`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function getMaterialFilterUatSync(syncId: string): Promise<MaterialFilterSync> {
  return parseResponse<MaterialFilterSync>(await apiFetch(
    `/api/material-filters/syncs/${encodeURIComponent(syncId)}`,
  ))
}

export async function exportPickedMaterialFilter(
  schemeId: string,
): Promise<{ directory: string; count: number; manifest: string }> {
  return parseResponse<{ directory: string; count: number; manifest: string }>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/export-picked`,
    { method: 'POST' },
  ))
}

/** Absolute CSV download for the current merchant; the browser opens it directly. */
export function materialFilterExportPath(schemeId: string): string {
  return `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/export`
}

export async function listMaterialGroups(
  schemeId: string,
  options: { skip?: number; limit?: number; q?: string; status?: string; representative_count?: 1 | 2 } = {},
): Promise<MaterialGroupsPage> {
  const params = new URLSearchParams({
    skip: String(options.skip ?? 0),
    limit: String(options.limit ?? 30),
    representative_count: String(options.representative_count ?? 1),
  })
  if (options.q) params.set('q', options.q)
  if (options.status && options.status !== 'all') params.set('status', options.status)
  return parseResponse<MaterialGroupsPage>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/groups?${params.toString()}`,
  ))
}

export async function listMaterialGroupFiles(
  groupId: string,
  options: { skip?: number; limit?: number; representative_count?: 1 | 2 } = {},
): Promise<MaterialGroupFilesPage> {
  const params = new URLSearchParams({
    skip: String(options.skip ?? 0),
    limit: String(options.limit ?? 48),
    representative_count: String(options.representative_count ?? 1),
  })
  return parseResponse<MaterialGroupFilesPage>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/files?${params.toString()}`,
  ))
}

export async function startMaterialGroupScan(schemeId: string, requestId: string): Promise<MaterialGroupRun> {
  return parseResponse<MaterialGroupRun>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/group-scans`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ request_id: requestId }) },
  ))
}

export async function backfillMaterialGroupPicks(schemeId: string): Promise<{ groups: number; photos_picked: number; errors: string[] }> {
  return parseResponse<{ groups: number; photos_picked: number; errors: string[] }>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/auto-pick-passed`,
    { method: 'POST' },
  ))
}

export async function startMaterialRecognitionRun(schemeId: string, payload: MaterialRecognitionRequest): Promise<MaterialGroupRun> {
  return parseResponse<MaterialGroupRun>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/recognition-runs`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export async function listMaterialUnsettledRepresentatives(
  schemeId: string,
  options: { verdict?: string; limit?: number } = {},
): Promise<{ file_ids: string[]; total: number }> {
  const params = new URLSearchParams({ limit: String(options.limit ?? 200) })
  if (options.verdict) params.set('verdict', options.verdict)
  return parseResponse(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/unsettled-representatives?${params.toString()}`,
  ))
}

export async function getMaterialGroupRun(runId: string): Promise<MaterialGroupRun> {
  return parseResponse<MaterialGroupRun>(await apiFetch(`/api/material-filters/group-runs/${encodeURIComponent(runId)}`))
}

export async function resumeMaterialGroupRun(runId: string): Promise<MaterialGroupRun> {
  return parseResponse<MaterialGroupRun>(await apiFetch(
    `/api/material-filters/group-runs/${encodeURIComponent(runId)}/resume`, { method: 'POST' },
  ))
}

export async function setMaterialGroupRepresentatives(groupId: string, fileIds: string[], version: string): Promise<MaterialGroup> {
  return parseResponse<MaterialGroup>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/representatives`,
    { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ file_ids: fileIds, version }) },
  ))
}

export async function adoptMaterialGroupReference(groupId: string, fileId: string, version: string): Promise<MaterialGroup> {
  return parseResponse<MaterialGroup>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/reference`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ file_id: fileId, version }) },
  ))
}

/** Pick a group photo that has no result yet, inheriting the representative's result. */
export async function inheritMaterialGroupPick(groupId: string, fileId: string): Promise<MaterialFilterEvaluation> {
  return parseResponse<MaterialFilterEvaluation>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/files/${encodeURIComponent(fileId)}/inherit-pick`,
    { method: 'POST' },
  ))
}

/** Rename a group; the name becomes the picked photos' export/upload file name. */
export async function renameMaterialGroup(groupId: string, name: string, version: string): Promise<MaterialGroup> {
  return parseResponse<MaterialGroup>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/name`,
    { method: 'PATCH', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ name, version }) },
  ))
}

export async function listMaterialFileAttempts(
  fileId: string,
  options: { skip?: number; limit?: number } = {},
): Promise<MaterialFileAttemptsPage> {
  const params = new URLSearchParams({ skip: String(options.skip ?? 0), limit: String(options.limit ?? 10) })
  return parseResponse<MaterialFileAttemptsPage>(await apiFetch(
    `/api/material-filters/files/${encodeURIComponent(fileId)}/attempts?${params.toString()}`,
  ))
}

export async function splitMaterialGroup(groupId: string, fileIds: string[], version: string): Promise<{ groups: MaterialGroup[] }> {
  return parseResponse<{ groups: MaterialGroup[] }>(await apiFetch(
    `/api/material-filters/groups/${encodeURIComponent(groupId)}/split`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify({ file_ids: fileIds, version }) },
  ))
}

export async function mergeMaterialGroups(schemeId: string, payload: MaterialGroupMergeRequest): Promise<{ group: MaterialGroup }> {
  return parseResponse<{ group: MaterialGroup }>(await apiFetch(
    `/api/material-filters/schemes/${encodeURIComponent(schemeId)}/groups/merge`,
    { method: 'POST', headers: { 'Content-Type': 'application/json' }, body: JSON.stringify(payload) },
  ))
}

export type PosterSeriesConfig = { enabled: boolean }
export type PosterWorkspaceMode = {
  workspace_id: string
  mode: 'single' | 'series'
  locked: boolean
  series_enabled: boolean
}

export async function getPosterSeriesConfig(): Promise<PosterSeriesConfig> {
  return parseResponse(await apiFetch('/api/whole-image/series-config'))
}

export async function getPosterWorkspaceMode(workspaceId: string): Promise<PosterWorkspaceMode> {
  return parseResponse(await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/mode`))
}

export async function getPosterSeriesWorkspace(workspaceId: string): Promise<PosterSeriesWorkspace> {
  return parseResponse(await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/series-groups`))
}

export async function createPosterSeriesRun(
  workspaceId: string,
  payload: PosterSeriesRunPayload,
): Promise<PosterSeriesWorkspace> {
  return parseResponse(await apiFetch(`/api/whole-image/workspaces/${encodeURIComponent(workspaceId)}/series-runs`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload),
  }))
}

export async function startPosterSeriesInteriors(
  groupId: string,
  coverVersionId: string,
  coverOutputId?: string | null,
): Promise<PosterSeriesGroup> {
  return parseResponse(await apiFetch(`/api/whole-image/series-groups/${encodeURIComponent(groupId)}/interiors`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify({ cover_version_id: coverVersionId, cover_output_id: coverOutputId ?? null }),
  }))
}

export async function retryPosterSeriesPage(groupId: string, pageId: string): Promise<PosterSeriesPage> {
  return parseResponse(await apiFetch(
    `/api/whole-image/series-groups/${encodeURIComponent(groupId)}/pages/${encodeURIComponent(pageId)}/retry`,
    { method: 'POST' },
  ))
}

export async function savePosterSeriesHtmlPage(
  groupId: string,
  pageId: string,
  payload: PosterSeriesHtmlSavePayload,
): Promise<PosterSeriesPage> {
  return parseResponse(await apiFetch(
    `/api/whole-image/series-groups/${encodeURIComponent(groupId)}/pages/${encodeURIComponent(pageId)}/html-saves`,
    {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    },
  ))
}

export function posterSeriesPageDownloadPath(groupId: string, pageId: string): string {
  return merchantPath(`/api/whole-image/series-groups/${encodeURIComponent(groupId)}/pages/${encodeURIComponent(pageId)}/download`)
}

export function posterSeriesGroupDownloadPath(groupId: string): string {
  return merchantPath(`/api/whole-image/series-groups/${encodeURIComponent(groupId)}/download`)
}

/* --- Local-only UAT → Prod 4-module asset synchronization --------------- */

export type SyncModuleKey = 'images' | 'videos' | 'templates' | 'brand_style'

export type MediaMigrationDefaults = {
  uat_base_url: string
  prod_base_url: string
  am_upload_max_body_bytes?: number
  asset_sync_min_free_gb?: number
  asset_sync_video_block_mb?: number
  asset_sync_log_dir?: string
  default_allow_transcode_unsupported?: boolean
}

export type ImageModuleConfig = {
  enabled: boolean
  limit: number
  preserve_original: boolean
  allow_compress_oversize: boolean
  allow_transcode_unsupported: boolean
  skip_same_name: boolean
  sync_metadata_changes: boolean
  max_body_bytes?: number
}

export type VideoModuleConfig = {
  enabled: boolean
  limit: number
  prefer_cloud_copy: boolean
  sync_clips: boolean
  refresh_changed_clips: boolean
}

export type TemplateModuleConfig = {
  enabled: boolean
  limit: number
  prefer_cloud_copy: boolean
  skip_same_name_size: boolean
}

export type BrandStyleModuleConfig = {
  enabled: boolean
  sync_settings: boolean
  sync_styles: boolean
  overwrite_poster_settings: boolean
  skip_same_style_name: boolean
}

export type SyncModulesConfig = {
  images: ImageModuleConfig
  videos: VideoModuleConfig
  templates: TemplateModuleConfig
  brand_style: BrandStyleModuleConfig
}

export type MediaMigrationPayload = {
  uat_base_url: string
  uat_merchant_id: string
  uat_merchant_name?: string
  /** Session cookie; travels with the request only and is never stored. */
  uat_cookie: string
  prod_base_url: string
  prod_merchant_id: string
  prod_merchant_name?: string
  prod_cookie: string
  skip_same_name?: boolean
  force?: boolean
  reupload_deleted?: boolean
  prefer_cloud_copy?: boolean
  trigger_mode?: 'single_module' | 'multi_module' | 'retry_failed'
  limit?: number
  modules?: SyncModulesConfig
}

export type MigrationMerchantOption = {
  merchant_id: string
  name: string
}

export type SideAuthInfo = {
  ok: boolean
  base_url: string
  user: {
    id: string
    email: string
    user_name: string
    first_name: string
    last_name: string
    roles: Array<{ id: string; name: string }>
  }
  merchants: MigrationMerchantOption[]
  total_merchants: number
}

export type VerifyAuthResponse = {
  uat?: SideAuthInfo
  prod?: SideAuthInfo
}

export type OrcaCookieResponse = {
  found: boolean
  cookie: string
  cookie_preview: string
  message: string
}

export type TemplateTaggingStatusResponse = {
  total: number
  tagged: number
  untagged: number
}

export type MediaMigrationItemStatus =
  | 'planned'
  | 'planned_update'
  | 'planned_clips_refresh'
  | 'planned_resume_clips'
  | 'needs_metadata_update'
  | 'skipped_ledger'
  | 'skipped_target_deleted'
  | 'skipped_same_name'
  | 'skipped_duplicate_hash'
  | 'skipped_overwrite_guard'
  | 'uploaded'
  | 'updated'
  | 'metadata_updated'
  | 'clips_refreshed'
  | 'failed'

export type MediaMigrationItem = {
  module?: SyncModuleKey
  kind?: string
  source_id: string
  source_key?: string
  name: string
  format?: string
  tags?: string[]
  clips_count?: number
  clips_synced?: number
  has_preview?: boolean
  width?: number
  height?: number
  platform?: string
  placement?: string
  is_default?: boolean
  transfer_mode?: string
  thumbnail_url?: string | null
  status: MediaMigrationItemStatus
  prod_media_id: string | null
  reason?: string
  error?: string | null
}

export type MediaMigrationCounters = {
  uat_total: number
  prod_total: number
  uat_clips_total?: number
  prod_tagged?: number
  reused_assets?: number
  upload_needed_assets?: number
  planned: number
  pending_refresh: number
  skipped_ledger: number
  skipped_target_deleted: number
  skipped_same_name: number
  skipped_duplicate_hash: number
  skipped_overwrite_guard: number
  uploaded: number
  updated: number
  metadata_updated: number
  clips_refreshed: number
  clips_synced?: number
  cloud_copy_count?: number
  local_stream_count?: number
  compressed: number
  failed: number
  done: number
}

export type BrandSettingsSnapshot = {
  logo_count: number
  logo_file_ids: string[]
  brand_colors: string[]
  brand_fonts: Record<string, unknown> | null
  logo_position: string | null
  logo_size_percent: number | null
  default_logo_url: string | null
}

export type BrandSettingsDiff = {
  prod_has_existing_config: boolean
  prod: BrandSettingsSnapshot
  uat: BrandSettingsSnapshot
  reused_assets: number
  upload_needed_assets: number
}

export type ModulePreviewData = {
  module: SyncModuleKey
  counters: Partial<MediaMigrationCounters>
  warnings: string[]
  items: MediaMigrationItem[]
  settings_diff?: BrandSettingsDiff
  clip_status_counts?: Record<string, number>
}

export type MerchantCheckInfo = {
  uat_merchant_id: string
  uat_merchant_name: string
  uat_access_verified: boolean
  prod_merchant_id: string
  prod_merchant_name: string
  prod_access_verified: boolean
  name_mismatch: boolean
}

export type MediaMigrationPreview = {
  schema_version?: number
  merchant_check?: MerchantCheckInfo
  uat_total: number
  prod_total: number
  planned: number
  pending_refresh?: number
  skipped_ledger: number
  skipped_target_deleted?: number
  skipped_same_name: number
  summary?: Partial<MediaMigrationCounters>
  modules?: Partial<Record<SyncModuleKey, ModulePreviewData>>
  brand_settings_diff?: BrandSettingsDiff | null
  items: MediaMigrationItem[]
}

export type MediaMigrationJobStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'partial'
  | 'failed'
  | 'cancelled'

export type ModuleRuntimeState = {
  status: string
  counters: Partial<MediaMigrationCounters>
  started_at: string | null
  finished_at: string | null
  error: string | null
}

export type MediaMigrationLogEntry = {
  job_id: string
  seq: number
  ts: string | null
  level: 'info' | 'warn' | 'error'
  module: SyncModuleKey | 'system'
  action: string
  source_id: string
  name: string
  status: 'ok' | 'skipped' | 'failed' | 'progress'
  duration_ms: number | null
  detail: string
  prod_id: string
}

export type MediaMigrationJob = {
  job_id: string
  schema_version?: number
  status: MediaMigrationJobStatus
  uat_base_url: string
  uat_merchant_id: string
  uat_merchant_name?: string
  prod_base_url: string
  prod_merchant_id: string
  prod_merchant_name?: string
  skip_same_name: boolean
  force: boolean
  reupload_deleted?: boolean
  prefer_cloud_copy?: boolean
  trigger_mode?: string
  log_file?: string
  limit?: number
  modules?: Partial<SyncModulesConfig>
  module_states?: Partial<Record<SyncModuleKey, ModuleRuntimeState>>
  counters: Partial<MediaMigrationCounters>
  current: string
  current_module?: string
  current_step?: string
  current_progress_pct?: number
  last_log_seq?: number
  error: string | null
  items: MediaMigrationItem[]
  logs?: MediaMigrationLogEntry[]
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

export type MediaMigrationJobSummary = Omit<MediaMigrationJob, 'items' | 'current' | 'logs'>

export async function getMediaMigrationDefaults(): Promise<MediaMigrationDefaults> {
  return parseResponse(await apiFetch('/api/media-migration/defaults'))
}

export async function verifyMediaMigrationAuth(payload: {
  side?: 'both' | 'uat' | 'prod'
  uat_base_url?: string
  uat_cookie?: string
  prod_base_url?: string
  prod_cookie?: string
  keyword?: string
}): Promise<VerifyAuthResponse> {
  return parseResponse(
    await apiFetch('/api/media-migration/verify-auth', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export async function readOrcaCookie(baseUrl: string): Promise<OrcaCookieResponse> {
  return parseResponse(
    await apiFetch('/api/media-migration/orca-cookie', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ base_url: baseUrl }),
    }),
  )
}

export async function getTemplateTaggingStatus(payload: {
  prod_base_url: string
  prod_merchant_id: string
  prod_cookie: string
}): Promise<TemplateTaggingStatusResponse> {
  return parseResponse(
    await apiFetch('/api/media-migration/template-tagging-status', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export async function previewMediaMigration(
  payload: MediaMigrationPayload,
): Promise<MediaMigrationPreview> {
  return parseResponse(
    await apiFetch('/api/media-migration/preview', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export async function startMediaMigrationJob(
  payload: MediaMigrationPayload,
): Promise<MediaMigrationJob> {
  return parseResponse(
    await apiFetch('/api/media-migration/jobs', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export async function getMediaMigrationJob(
  jobId: string,
  options: { afterSeq?: number; includeItems?: boolean } = {},
): Promise<MediaMigrationJob> {
  const params = new URLSearchParams()
  if (typeof options.afterSeq === 'number') params.set('after_seq', String(options.afterSeq))
  if (typeof options.includeItems === 'boolean') {
    params.set('include_items', String(options.includeItems))
  }
  const qs = params.toString()
  return parseResponse(
    await apiFetch(
      `/api/media-migration/jobs/${encodeURIComponent(jobId)}${qs ? `?${qs}` : ''}`,
    ),
  )
}

export async function getMediaMigrationJobItems(
  jobId: string,
  options: { module?: string; status?: string; skip?: number; limit?: number } = {},
): Promise<{ job_id: string; total: number; skip: number; limit: number; items: MediaMigrationItem[] }> {
  const params = new URLSearchParams()
  if (options.module) params.set('module', options.module)
  if (options.status) params.set('status', options.status)
  if (typeof options.skip === 'number') params.set('skip', String(options.skip))
  if (typeof options.limit === 'number') params.set('limit', String(options.limit))
  const qs = params.toString()
  return parseResponse(
    await apiFetch(
      `/api/media-migration/jobs/${encodeURIComponent(jobId)}/items${qs ? `?${qs}` : ''}`,
    ),
  )
}

export async function getMediaMigrationJobLogs(
  jobId: string,
  options: { afterSeq?: number; module?: string; level?: string; status?: string; limit?: number } = {},
): Promise<{ job_id: string; after_seq: number; last_seq: number; logs: MediaMigrationLogEntry[] }> {
  const params = new URLSearchParams()
  if (typeof options.afterSeq === 'number') params.set('after_seq', String(options.afterSeq))
  if (options.module) params.set('module', options.module)
  if (options.level) params.set('level', options.level)
  if (options.status) params.set('status', options.status)
  if (typeof options.limit === 'number') params.set('limit', String(options.limit))
  const qs = params.toString()
  return parseResponse(
    await apiFetch(
      `/api/media-migration/jobs/${encodeURIComponent(jobId)}/logs${qs ? `?${qs}` : ''}`,
    ),
  )
}

export async function cancelMediaMigrationJob(jobId: string): Promise<MediaMigrationJob> {
  return parseResponse(
    await apiFetch(`/api/media-migration/jobs/${encodeURIComponent(jobId)}/cancel`, {
      method: 'POST',
    }),
  )
}

export async function retryFailedMediaMigrationJob(
  jobId: string,
  payload: {
    uat_cookie: string
    prod_cookie: string
    uat_base_url?: string
    uat_merchant_id?: string
    uat_merchant_name?: string
    prod_base_url?: string
    prod_merchant_id?: string
    prod_merchant_name?: string
  },
): Promise<MediaMigrationJob> {
  return parseResponse(
    await apiFetch(`/api/media-migration/jobs/${encodeURIComponent(jobId)}/retry-failed`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export function mediaMigrationEventsUrl(jobId: string, afterSeq = 0): string {
  return `/api/media-migration/jobs/${encodeURIComponent(jobId)}/events?after_seq=${Math.max(0, Math.floor(afterSeq))}`
}

export function mediaMigrationReportUrl(jobId: string): string {
  return `/api/media-migration/jobs/${encodeURIComponent(jobId)}/report`
}

export async function listMediaMigrationJobs(
  options: { uatMerchantId?: string; prodMerchantId?: string; limit?: number } = {},
): Promise<MediaMigrationJobSummary[]> {
  const params = new URLSearchParams({ limit: String(options.limit ?? 20) })
  if (options.uatMerchantId?.trim()) params.set('uat_merchant_id', options.uatMerchantId.trim())
  if (options.prodMerchantId?.trim()) params.set('prod_merchant_id', options.prodMerchantId.trim())
  const body = await parseResponse<{ jobs: MediaMigrationJobSummary[] }>(
    await apiFetch(`/api/media-migration/jobs?${params.toString()}`),
  )
  return body.jobs ?? []
}

// ---------- Video review ----------

export async function listVideoReviewVideos(): Promise<VideoReviewVideosResponse> {
  return parseResponse(await apiFetch('/api/video-review/videos'))
}

export async function exportVideoReviewVideos(itemId?: string): Promise<VideoReviewVideosExport> {
  const query = itemId ? `?item_id=${encodeURIComponent(itemId)}` : ''
  return parseResponse(await apiFetch(`/api/video-review/export${query}`))
}

export async function listVideoReviewBatches(): Promise<VideoReviewBatchesResponse> {
  return parseResponse(await apiFetch('/api/video-review/batches'))
}

export async function getVideoReviewBatch(batchRef: string): Promise<VideoReviewBatchDetail> {
  return parseResponse(await apiFetch(`/api/video-review/batches/${encodeURIComponent(batchRef)}`))
}

export async function uploadVideoReviewVersion(
  batchRef: string,
  itemId: string,
  formData: FormData,
): Promise<VideoReviewVersion> {
  return parseResponse(
    await apiFetch(
      `/api/video-review/batches/${encodeURIComponent(batchRef)}/items/${encodeURIComponent(itemId)}/versions`,
      {
        method: 'POST',
        body: formData,
      },
    ),
  )
}

export async function uploadVideoReviewVersionPreview(
  batchRef: string,
  itemId: string,
  versionId: string,
  formData: FormData,
): Promise<VideoReviewVersion> {
  return parseResponse(
    await apiFetch(
      `/api/video-review/batches/${encodeURIComponent(batchRef)}/items/${encodeURIComponent(itemId)}/versions/${encodeURIComponent(versionId)}/preview`,
      {
        method: 'POST',
        body: formData,
      },
    ),
  )
}

export async function createVideoReviewFeedback(
  batchRef: string,
  itemId: string,
  payload: {
    version_id?: string
    timestamp_sec?: number | null
    end_sec?: number | null
    segments?: Array<{ start_sec: number; end_sec?: number | null }>
    author_name?: string
    category_tags: string[]
    scope: VideoReviewScope
    comment: string
  },
): Promise<VideoReviewFeedback> {
  return parseResponse(
    await apiFetch(
      `/api/video-review/batches/${encodeURIComponent(batchRef)}/items/${encodeURIComponent(itemId)}/feedback`,
      {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      },
    ),
  )
}

export async function updateVideoReviewFeedback(
  feedbackId: string,
  payload: {
    status?: VideoReviewFeedbackStatus
    scope?: VideoReviewScope
    comment?: string
    category_tags?: string[]
    timestamp_sec?: number | null
    end_sec?: number | null
    segments?: Array<{ start_sec: number; end_sec?: number | null }>
  },
): Promise<VideoReviewFeedback> {
  return parseResponse(
    await apiFetch(`/api/video-review/feedback/${encodeURIComponent(feedbackId)}`, {
      method: 'PATCH',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(payload),
    }),
  )
}

export async function deleteVideoReviewFeedback(feedbackId: string): Promise<void> {
  await parseResponse(
    await apiFetch(`/api/video-review/feedback/${encodeURIComponent(feedbackId)}`, {
      method: 'DELETE',
    }),
  )
}

export async function exportVideoReviewBatch(batchRef: string): Promise<VideoReviewExport> {
  return parseResponse(
    await apiFetch(`/api/video-review/batches/${encodeURIComponent(batchRef)}/export`),
  )
}

export async function exportVideoReviewRules(): Promise<VideoReviewRulesExport> {
  return parseResponse(await apiFetch('/api/video-review/export-rules'))
}
