export type BrandMode = 'preset' | 'reference' | 'none'
export type Ratio = '1:1' | '9:16' | '4:5' | '16:9' | '3:4' | '4:3'
export type ImageModel =
  | 'gpt-image-2.5-sunburst'
  | 'gemini-3-pro-image'
  | 'gemini-3.1-flash-image'
  | 'seedream-5-pro-image-to-image'
  | 'seedream-5.5-image-to-image'
  | 'minimax-h3-image-edit'
  // Kept so tasks created before the gateway rollout still render.
  | 'minimax-h3-image'

export type PlatformPlacement = {
  id: string
  name: string
  ratio: Ratio
  width: number
  height: number
  safe_area: { top: number; right: number; bottom: number; left: number }
}

export type PlatformPreset = {
  id: string
  name: string
  summary: string
  default_placement_id: string
  placements: PlatformPlacement[]
  content_rules: string[]
}

export type BrandColor = {
  hex: string
}

export type BrandLogoImage = {
  asset_id: string
  original_name: string
  url: string
  /** Grid/chip-sized preview; `url` stays the full file for the lightbox. */
  thumb_url?: string | null
  width: number
  height: number
}

export type BrandStyle = {
  id: string
  name: string
  short_name: string
  summary: string
  platform: string
  platform_id: string
  placement_id: string
  purpose: string
  note: string
  is_default: boolean
  cover_url: string | null
  // The list endpoint ships every reference so the style picker can preview them all.
  reference_images?: BrandReferenceImage[]
  logo_keywords: string[]
  colors: BrandColor[]
  logo_asset_ids: string[]
  logo_images: BrandLogoImage[]
}

export type BrandReferenceImage = {
  asset_id: string
  original_name: string
  url: string
  thumb_url?: string | null
  width: number
  height: number
  is_cover: boolean
}

export type BrandStyleFields = {
  palette_notes: string
  typography: string
  subject_style: string
  background: string
  layout: string
  decoration: string
  identity: string
  restrictions: string
}

export type BrandRules = {
  version: number
  copy_accuracy: string
  asset_usage: string
  logo_usage: string
  readability: string
}

export type BrandDetail = BrandStyle & {
  merchant_profile: MerchantProfile | null
  schema_version: number
  style_fields: BrandStyleFields | null
  legacy_guides: { layout_guide: string; background_guide: string } | null
  cover_asset_id: string | null
  layout_guide: string
  background_guide: string
  reference_images: BrandReferenceImage[]
}

export type MerchantStore = {
  place_id: string
  name: string
  address: string
  suite: string
  phone: string
}

/** Facts a reader of the style page needs, kept out of the model background. */
export type MerchantBrandInfo = {
  year_established: number | null
  stores: MerchantStore[]
}

export type MerchantProfile = {
  id: string
  name: string
  source_label: string
  source_record_id: string
  sections: { title: string; text: string; source_path: string; original: unknown }[]
  prompt_sections: { title: string; text: string }[]
  brand_info?: MerchantBrandInfo | null
  raw_brand?: { canonical_name?: string }
}

export type Asset = {
  id: string
  original_name: string
  width: number
  height: number
  mime_type: string
  url: string
  /** Small WebP preview for grids; the lightbox still opens `url`. */
  thumb_url?: string | null
  created_at: string
  source?: 'am' | 'upload'
  read_only?: boolean
  /** AM media library tags; older assets may not carry the field yet. */
  tags?: string[]
  usage_count?: number
  /** Search keywords use current names/tags and visible image details. */
  keywords?: { zh: string[]; en: string[] }
  description_status?: 'pending' | 'running' | 'ready' | 'failed'
  /** Which half of the submitted vocabulary matched: originals rank above expansions. */
  match_tier?: 'original' | 'expanded'
  matched_terms?: string[]
}

export type PosterFinalization = {
  id: string
  group_key: string
  task_id: string
  version_id: string
  output_id: string
  version: number
  asset_ids: string[]
  revision: string
  finalized_at: string
  preview_url: string
  thumb_url?: string | null
  task_url: string
}

export type PosterFinalizationContext = {
  finalization: PosterFinalization | null
  assets: Asset[]
}

// ---------- Whole-image flow ----------

export type WholeImageProvider = {
  name: string | null
  model: string | null
  status: string | null
}

export type WholeImageAttachment = {
  asset_id: string
  name: string
  url: string
  thumb_url?: string | null
}

export type WholeImageMessage = {
  id: string
  role: 'user' | 'assistant' | 'system'
  content: string
  created_at: string
  image_model?: string
  version_id?: string | null
  version?: number | null
  status?: 'done' | 'failed'
  attachments?: WholeImageAttachment[]
}

export type WholeImageModelInput = {
  channel?: 'gateway' | 'agent'
  // All models are served by core-ai; 'minimax' only survives on historical tasks.
  provider?: 'core-ai' | 'minimax'
  endpoint: string
  model: string
  prompt: string
  parameters: {
    size?: string
    quality?: string
    n?: number
    output_format?: string
    agent_id?: string
    timeout_seconds?: number
    image_url?: string
    reference_scope?: 'round' | 'image'
  }
  images: Array<{
    asset_id: string
    name: string
    role: string
    kind?: string
    url?: string | null
    preview_url: string | null
    thumb_url?: string | null
  }>
}

export type WholeImageTaskStatus =
  | 'queued'
  | 'running'
  | 'succeeded'
  | 'failed'
  | 'interrupted'

export type WholeImageArtifact = {
  id: string
  kind: 'html' | 'bundle' | 'file'
  file_name: string
  content_type: string
  size: number
  title: string
  preview_url: string | null
  download_url: string | null
}

export type WholeImageOutput = {
  id: string
  channel: 'gateway' | 'agent'
  role: string
  label: string
  asset_id: string
  width: number
  height: number
  selectable: boolean
  preview_url: string | null
  thumb_url?: string | null
  download_url: string | null
  model_input: WholeImageModelInput | null
  artifacts?: WholeImageArtifact[]
}

export type WholeImageBranch = {
  status: 'idle' | 'preparing' | 'running' | 'completed' | 'failed'
  started_at?: string | null
  completed_at?: string | null
  run_id?: string | null
  error?: string | null
  model_input: WholeImageModelInput | null
  outputs: WholeImageOutput[]
}

export type WholeImageEditState = {
  image_model?: ImageModel | null
  reference_mode?: 'legacy' | 'unified'
  status: 'idle' | 'running' | 'awaiting_selection' | 'failed'
  instruction?: string | null
  source_version_id?: string | null
  source_output_id?: string | null
  reference_asset_ids?: string[]
  outcome?: 'success' | 'partial' | 'failed' | null
  error?: string | null
  branches?: Partial<Record<'gateway' | 'agent', WholeImageBranch>>
}

/** Present on a task that is one page of a poster-series group. */
export type WholeImageTaskSeries = {
  run_id: string
  group_id: string
  page_id: string
  order: number
  role: 'cover' | 'detail' | 'image'
  page_count: number
  user_prompt?: string
  content_refs?: Array<{ asset_id: string; target: string }>
  style_reference_ids?: string[]
  cover_reference?: { version_id?: string; asset_id?: string } | null
  logo_box?: Record<string, unknown> | null
  logo_asset_id?: string | null
  auto_generate_interiors?: boolean
  status?: string
}

export type WholeImageTask = {
  id: string
  status: WholeImageTaskStatus
  stage: string
  progress: number
  input: {
    reference_asset_ids?: string[] | null
    image_model?: ImageModel
    prompt?: string
    prompt_optimized?: boolean
    ratio?: Ratio
    product_asset_ids?: string[]
    brand_id?: string
    brand_mode?: BrandMode
    logo_asset_id?: string | null
    style_reference_asset_ids?: string[]
    candidate_count?: number
    candidate_batch_id?: string | null
    generation_workspace_id?: string | null
    candidate_index?: number
    platform_id?: string | null
    placement_id?: string | null
  }
  series?: WholeImageTaskSeries | null
  platform?: PlatformPreset | null
  placement?: PlatformPlacement | null
  brand?: {
    id: string | null
    name: string | null
    purpose?: string | null
    platform_id?: string | null
  }
  canvas: { width: number; height: number }
  provider: WholeImageProvider
  model_input?: WholeImageModelInput | null
  model_inputs?: Array<WholeImageModelInput | null>
  outputs: WholeImageOutput[]
  current_output_id: string | null
  requires_output_selection: boolean
  selected_version_id: string | null
  current_version_id: string | null
  current_version: number
  preview_url: string | null
  thumb_url?: string | null
  download_url: string | null
  messages: WholeImageMessage[]
  edit: WholeImageEditState
  error: { code: string; message: string } | null
  created_at: string
  updated_at: string
}

export type WholeImageVersion = {
  id: string
  version: number
  parent_version_id: string | null
  operation: 'generate' | 'edit' | 'original_replace'
  replacement_task_id?: string | null
  source_output_id?: string | null
  replacements?: OriginalReplacementItem[]
  instruction: string
  width: number
  height: number
  output_asset_id: string | null
  preview_url: string | null
  thumb_url?: string | null
  download_url: string | null
  outputs: WholeImageOutput[]
  model_input?: WholeImageModelInput | null
  created_at: string
}

export type WholeImageTaskGroupStatus = 'active' | 'ready' | 'failed'

export type WholeImageTaskGroupFilter = 'all' | WholeImageTaskGroupStatus

export type WholeImageTaskGroupCandidate = {
  id: string
  image_model?: ImageModel | null
  candidate_index: number
  status: WholeImageTaskStatus
  stage: string
  progress: number
  current_version: number
  preview_url: string | null
  // Small WebP preview for list screens; falls back to preview_url when absent.
  thumb_url?: string | null
  download_url: string | null
  edit_status: 'idle' | 'running' | 'failed'
  error: string | null
  created_at: string
  updated_at: string
}

export type WholeImageTaskGroup = {
  image_models?: ImageModel[]
  id: string
  kind?: 'generate'
  title?: string | null
  original_replacement?: {
    id: string
    whole_task_id: string
    status: WholeImageTaskGroupStatus
    download_url: string | null
  } | null
  status: WholeImageTaskGroupStatus
  prompt: string
  brand_name: string | null
  platform_name: string | null
  placement_name: string | null
  canvas: { width: number; height: number }
  candidate_count: number
  active_count: number
  succeeded_count: number
  failed_count: number
  retryable_count: number
  representative_task_id: string
  preview_url: string | null
  thumb_url?: string | null
  download_url: string | null
  error_message: string | null
  candidates: WholeImageTaskGroupCandidate[]
  created_at: string
  updated_at: string
}

export type WholeImageTaskGroupPage = {
  items: WholeImageTaskGroup[]
  next_cursor: string | null
  total: number
}

// ---------- Original photo replacement ----------

export type OriginalReplacementReference = {
  asset_id: string
  name: string
  preview_url: string
  width: number
  height: number
}

export type OriginalReplacementItem = { target: string; asset_id: string }

/** Pixel box of the official Logo on the poster canvas, plus whether it was detected. */
export type LogoOverlayBox = { x: number; y: number; width: number; height: number; detected?: boolean }

export type OriginalReplacementLogoOverlay = {
  asset_id: string
  name: string
  width: number
  height: number
  preview_url: string
  /** Same-origin PNG of the official Logo file, safe to draw into a canvas. */
  source_url: string
  box: LogoOverlayBox
}

export type OriginalReplacementCandidate = {
  model: ImageModel
  status: 'idle' | 'queued' | 'running' | 'succeeded' | 'failed' | 'unsupported'
  for_crop?: boolean
  output: { width: number; height: number; preview_url: string } | null
  error: string | null
  review_failed?: boolean
  applied_version_id?: string | null
  applied_version?: number | null
  /** Last applied Logo box; reopens 调整 Logo on the clean base with the same tweak. */
  logo_box?: LogoOverlayBox | null
  /** Same-origin PNG of the raw model output, i.e. the poster without any Logo. */
  base_source_url?: string | null
}

export type OriginalReplacementTask = {
  id: string
  kind?: 'agent' | 'model'
  candidates?: OriginalReplacementCandidate[]
  retry_of?: string | null
  feedback?: string | null
  applied_candidate_model?: ImageModel | null
  /** The single model this batch requested; the other candidates are idle until asked for. */
  candidate_model?: ImageModel | null
  split_all_elements?: boolean
  artifacts?: WholeImageArtifact[]
  artifact_error?: string | null
  whole_task_id?: string | null
  source_version_id?: string | null
  source_output_id?: string | null
  source_version?: number | null
  applied_version_id?: string | null
  applied_version?: number | null
  status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed' | 'interrupted'
  stage: string
  progress: number
  source: OriginalReplacementReference
  replacements: Array<OriginalReplacementReference & { target: string }>
  logo_reference?: OriginalReplacementReference | null
  /** Present when the batch replaces the brand Logo with the official file on the client canvas. */
  logo_overlay?: OriginalReplacementLogoOverlay | null
  output: { asset_id: string; width: number; height: number; preview_url: string; download_url: string } | null
  agent_id: string | null
  run_id: string | null
  agent_input: string | null
  agent_output: string | null
  error: { code: string; message: string } | null
  started_at: string | null
  deadline_at: string | null
  created_at: string
  updated_at: string
}

export type PosterEditReference = {
 asset_id: string
 name: string
 preview_url: string
 width: number
 height: number
}

export type PosterEditOutput = {
 id: string
 role: string
 label: string
 asset_id: string
 width: number
 height: number
 selectable: boolean
 preview_url: string | null
 thumb_url?: string | null
 download_url: string | null
 model_input: string | null
 artifacts?: WholeImageArtifact[]
}

export type PosterEditTask = {
 id: string
 batch_id: string
 candidate_index: number
 candidate_count: number
 status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed' | 'interrupted'
 stage: string
 progress: number
 prompt: string
 references: PosterEditReference[]
 outputs: PosterEditOutput[]
 agent_id: string
 agent_input: string | null
 run_id: string | null
 error: { code: string; message: string } | null
 created_at: string
 updated_at: string
}

export type PosterEditBatch = {
 id: string
 candidate_count: number
 tasks: PosterEditTask[]
 created_at: string
 updated_at: string
}


export type MaterialFilterRule = {
  id: string
  text: string
  interpretation: string
}

export type MaterialFilterFolder = {
  id: string
  display_name: string
  original_input: string
  source_root: string
  source_kind?: 'smb' | 'local'
  created_at: string
}

export type MaterialFilterFolderCreateResult = MaterialFilterFolder & { created: boolean }

export type MaterialFilterDecision = 'unprocessed' | 'pass' | 'fail' | 'uncertain' | 'error'

export type MaterialFilterCounters = {
  scanned: number
  added: number
  changed: number
  skipped: number
  passed: number
  failed: number
  uncertain: number
  errors: number
  copied: number
  copy_errors: number
}

export type MaterialFilterRunStatus = 'queued' | 'running' | 'succeeded' | 'interrupted' | 'failed'

export type MaterialFilterRun = {
  id: string
  scheme_id: string
  status: MaterialFilterRunStatus
  limit: number | null
  counters: MaterialFilterCounters
  error: string | null
  item_errors: Array<{ path: string; message: string; at: string }>
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type MaterialFilterScheme = {
  id: string
  folder_id: string
  name: string
  recursive: boolean
  rules: MaterialFilterRule[]
  output_root: string
  model: string
  prompt_version: string
  naming_mode?: 'descriptive' | 'menu_match'
  name_format?: 'zh_en' | 'en'
  active_run_id: string | null
  created_at: string
  last_run?: MaterialFilterRun | null
}

export type MaterialFilterRuleVerdict = {
  id: string
  verdict: 'pass' | 'fail' | 'uncertain'
  reason: string
}

export type MaterialTagGroups = Partial<Record<'食材' | '员工' | '环境', string[]>>

export type MaterialFilterEvaluation = {
  id: string
  scheme_id: string
  file_id: string
  display_name: string
  original_name: string
  relative_path: string
  category: string
  tags: string[]
  tag_groups?: MaterialTagGroups
  decision: MaterialFilterDecision
  model_decision: MaterialFilterDecision | null
  human_decision: 'pass' | 'fail' | null
  effective_decision: MaterialFilterDecision
  manual_pick: boolean
  picked_at: string | null
  description: string
  rules: MaterialFilterRuleVerdict[]
  model: string | null
  source_sha256: string
  source_size: number
  copy_status: 'none' | 'copied' | 'error'
  copy_error: string | null
  uat_asset_id: string | null
  uat_asset_url: string | null
  uat_synced_at: string | null
  uat_sync_error: string | null
  uat_recompressed: boolean
  output_name: string | null
  error: string | null
  preview_url: string | null
  download_url: string | null
  created_at: string
  updated_at: string
}

export type MaterialFilterResultsPage = {
  items: MaterialFilterEvaluation[]
  total: number
  skip: number
  limit: number
  counts: Record<string, number>
}

export type MaterialFilterSync = {
  id: string
  scheme_id: string
  status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed'
  dry_run: boolean
  counters: {
    total: number
    done: number
    uploaded: number
    compressed: number
    linked: number
    failed: number
  }
  current: string
  error: string | null
  items: Array<{
    name: string
    status: 'uploaded' | 'linked' | 'failed' | 'planned'
    asset_name?: string
    asset_id?: string
    compressed?: boolean
    tag_error?: string | null
    message?: string
    renamed?: boolean
  }>
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type MaterialFilterDefaults = {
  rules: MaterialFilterRule[]
  model: string
  output_root: string
}

export type MaterialGroupFile = {
  id: string
  group_id: string
  original_name: string
  relative_path: string
  display_name: string | null
  recognition_status: 'unrecognized' | 'recognized' | 'uncertain' | 'error' | 'unknown'
  source_sha256: string
  source_size: number
  is_representative: boolean
  preview_url: string | null
  evaluation: MaterialFilterEvaluation | null
  latest_attempt: MaterialFileAttempt | null
  attempt_count: number
}

export type MaterialFileAttempt = {
  id: string
  status: string
  error: string | null
  actual_call: boolean
  created_at: string
  finished_at: string | null
  result: Record<string, unknown> | null
  previous_result: Record<string, unknown> | null
  source_sha256?: string
  model?: string | null
  prompt_version?: string | null
  called_at?: string | null
  force?: boolean
}

export type MaterialFileAttemptsPage = {
  items: MaterialFileAttempt[]
  total: number
  skip: number
  limit: number
}

export type MaterialGroupScanError = { file_id: string; relative_path: string; error: string }

export type MaterialGroupPreview = Pick<MaterialGroupFile, 'id' | 'group_id' | 'original_name' | 'relative_path' | 'source_sha256' | 'is_representative' | 'preview_url'> & { manual_pick?: boolean }

export type MaterialGroup = {
  id: string
  scheme_id: string
  version: string
  count: number
  reference_name: string | null
  name_manual?: boolean
  status: 'unrecognized' | 'recognized' | 'ambiguous' | 'conflict' | 'manual'
  cover: MaterialGroupFile | null
  representative_file_ids: string[]
  recognized_count: number
  picked_count: number
  /** Filter bucket of the representative verdict; drives the card badge. */
  verdict?: 'pass' | 'fail' | 'uncertain' | 'error' | 'unrecognized'
  picked_file_ids?: string[]
  reference_stale: boolean
  manual: boolean
  previews: MaterialGroupPreview[]
}

export type MaterialGroupRun = {
  id: string
  scheme_id: string
  kind: 'group_scan' | 'recognition'
  status: MaterialFilterRunStatus
  counters: {
    scanned: number
    processed: number
    groups: number
    recognized: number
    cache_hits: number
    model_calls: number
    errors: number
    copied: number
    skipped: number
  }
  error: string | null
  items?: Array<{ file_id: string; status: string; error: string | null }>
  scan_errors?: MaterialGroupScanError[]
  auto_pick_errors?: string[]
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type MaterialGroupsPage = {
  items: MaterialGroup[]
  total: number
  counts?: Record<string, number>
  sampling_enabled: boolean
  version: string | null
  stats: {
    files: number
    groups: number
    recognized: number
    representatives: number
    cache_hits: number
    new_calls: number
    blocked_unknown: number
    pending_picks: number
  }
  last_run: MaterialGroupRun | null
  scan_errors: MaterialGroupScanError[]
}

export type MaterialGroupMergeRequest = {
  group_ids: string[]
  version: string
  request_id: string
}

export type MaterialGroupFilesPage = {
  items: MaterialGroupFile[]
  total: number
  skip: number
  limit: number
}

export type MaterialRecognitionRequest = {
  request_id: string
  mode: 'representatives' | 'selected_files'
  representative_count: 1 | 2
  group_limit?: number
  file_ids?: string[]
  force?: boolean
}

// Poster series (opt-in). One page is an ordinary WholeImageTask; the group/page tree
// only adds planning, cover locking and group downloads on top.
export type PosterSeriesMode = 'single' | 'series'
export type SeriesLogoPosition = 'top-left' | 'top-right' | 'bottom-left' | 'bottom-right'

export type PosterSeriesPage = {
  page_id: string
  group_id: string
  run_id: string
  order: number
  role: 'cover' | 'detail' | 'image'
  status: 'planned' | 'queued' | 'running' | 'succeeded' | 'failed' | string
  whole_task_id: string | null
  version_id: string | null
  version: number
  output_id: string | null
  asset_id: string | null
  preview_url: string | null
  thumb_url: string | null
  download_url: string | null
  error: string | null
  content_refs: Array<{ asset_id: string; target: string }>
  style_reference_ids: string[]
  cover_reference: { version_id?: string; asset_id?: string; task_id?: string } | null
  logo_box: Record<string, unknown> | null
}

export type PosterSeriesGroup = {
  id: string
  run_id: string
  workspace_id: string
  order: number
  image_model: ImageModel
  page_count: number
  status: string
  error?: string | null
  cover_page_id: string | null
  cover_ready: boolean
  interiors_started_at: string | null
  auto_generate_interiors: boolean
  complete: boolean
  can_download: boolean
  succeeded_count: number
  failed_count: number
  running_count: number
  canvas: { width: number; height: number } | null
  logo_asset_id?: string | null
  logo_box?: Record<string, unknown> | null
  content_pool?: Array<string | { asset_id: string; name?: string; preview_url?: string; thumb_url?: string }>
  pages: PosterSeriesPage[]
}

export type PosterSeriesRun = {
  id: string
  workspace_id: string
  round: number
  status: string
  prompt: string
  logo_position?: SeriesLogoPosition | null
  pages_per_group: number | null
  workflow?: string | null
  error?: string | null
  auto_generate_interiors: boolean
  canvas: { width: number; height: number } | null
  created_at: string
}

export type PosterSeriesWorkspace = {
  workspace_id: string
  mode: PosterSeriesMode
  locked: boolean
  series_enabled: boolean
  runs: PosterSeriesRun[]
  groups: PosterSeriesGroup[]
}

export type PosterSeriesRunPayload = {
  submit_id: string
  prompt: string
  prompt_optimized: boolean
  /** Omitted when a platform preset decides the canvas, exactly like a single poster. */
  ratio?: Ratio
  reference_asset_ids: string[]
  brand_id: string | null
  brand_mode: BrandMode
  logo_asset_id: string | null
  logo_position?: SeriesLogoPosition
  style_reference_asset_ids: string[]
  image_groups: Array<{ image_model: ImageModel; group_count: number }>
  workspace_title?: string
  platform_id: string | null
  placement_id: string | null
  include_store_address: boolean
  include_store_phone: boolean
  store_place_id: string | null
}

/** One exported canvas handed back by the isolated HTML editor and saved as a page version. */
export type PosterSeriesHtmlSavePayload = {
  source_version_id: string
  expected_output_id: string | null
  artifact_id: string | null
  session_id: string
  png_base64: string
  width: number
  height: number
  content_refs: Array<{ asset_id: string; target: string }>
}

// ---------- Local video material filtering & 4D tagging ----------

export type VideoFilterFolder = {
  id: string
  display_name: string
  original_input: string
  source_root: string
  source_kind: 'smb' | 'local'
  created_at: string
}

export type VideoFilterFolderCreateResult = VideoFilterFolder & { created: boolean }

export type VideoFilterRule = {
  id: string
  text: string
  interpretation: string
}

export type VideoFilterPitfall = {
  id: string
  label: string
  text: string
  interpretation: string
  enabled: boolean
}

export type VideoFilterRunStatus = 'queued' | 'running' | 'succeeded' | 'interrupted' | 'failed'

export type VideoFilterRun = {
  id: string
  scheme_id: string
  status: VideoFilterRunStatus
  limit: number | null
  subpath_filter: string
  current_file: string
  counters: Record<string, number>
  error: string | null
  item_errors: Array<{ path: string; message: string; at: string }>
  created_at: string
  started_at: string | null
  finished_at: string | null
}

export type VideoFilterScheme = {
  id: string
  folder_id: string
  name: string
  recursive: boolean
  subpath_filter: string
  rules: VideoFilterRule[]
  pitfalls: VideoFilterPitfall[]
  output_root: string
  model: string
  prompt_version: string
  menu_version: string | null
  active_run_id: string | null
  last_run?: VideoFilterRun | null
  created_at: string
}

export type VideoFilterMenuSummary = {
  menu_version: string
  label: string
  item_count: number
  ambiguity_count: number
}

export type VideoFilterDefaults = {
  rules: VideoFilterRule[]
  pitfalls: VideoFilterPitfall[]
  model: string
  fallback_model: string
  output_root: string
  categories: string[]
  orientations: Array<'landscape' | 'portrait' | 'square'>
  suggested_roles: string[]
  audio_types: string[]
}

export type VideoFilterDirtyRange = {
  start_sec: number
  end_sec: number
  rule_id: string
  verdict: string
  reason: string
}

export type VideoFilterClip = {
  id: string
  short_id: string
  scheme_id: string
  file_id: string
  source_rel_path: string
  original_name: string
  source_sha256: string
  source_size: number
  duplicate_source_paths: string[]
  start_sec: number
  end_sec: number
  duration_sec: number
  removed_dirty_ranges: VideoFilterDirtyRange[]
  category: string
  naming_status: 'matched' | 'ambiguous' | 'generated'
  selected_menu_id: string | null
  candidate_menu_ids: string[]
  name_zh: string
  name_en: string | null
  display_name: string
  tags_zh: string[]
  tags_en: string[]
  summary: string
  actions: string[]
  shot_size: string
  camera_motion: string
  camera_angle: string
  mood_lighting: string[]
  suggested_roles: string[]
  quality_score: number
  audio_type: string
  orientation: 'landscape' | 'portrait' | 'square'
  aspect_ratio: string
  width: number
  height: number
  fps: number
  codec_name: string
  pix_fmt: string
  is_hdr: boolean
  color_transfer: string
  rotation: number
  rules: Array<{ id: string; verdict: 'pass' | 'fail' | 'uncertain'; reason: string }>
  decision: 'pass' | 'fail' | 'uncertain' | 'error'
  model_decision: string | null
  human_decision: 'pass' | 'fail' | null
  effective_decision: 'pass' | 'fail' | 'uncertain' | 'error'
  manual_pick: boolean
  picked_at: string | null
  group_id: string | null
  group_title: string | null
  model: string | null
  token_usage: Record<string, number>
  export_status: string
  hd_output_name: string | null
  uat_am_media_library_id?: string | null
  uat_am_media_url?: string | null
  uat_synced_at?: string | null
  uat_sync_error?: string | null
  error: string | null
  thumbnail_url: string | null
  proxy_url: string | null
  created_at: string
  updated_at: string
}

export type VideoFilterSyncScope = 'picked' | 'curated' | 'all_passed'

export type VideoFilterSyncItem = {
  clip_id?: string
  name: string
  filename?: string
  asset_name?: string
  media_id?: string
  status: 'uploaded' | 'failed' | 'planned' | 'skipped'
  category?: string
  orientation?: string
  resolution?: string
  resolution_tier?: string
  duration_sec?: number
  quality_score?: number
  export_mode?: string
  estimated_bytes?: number
  tags?: string[]
  keywords?: string[]
  message?: string
}

export type VideoFilterSync = {
  id: string
  scheme_id: string
  status: 'queued' | 'running' | 'succeeded' | 'partial' | 'failed'
  scope: VideoFilterSyncScope
  limit: number
  dry_run: boolean
  am_base_url: string
  counters: {
    total: number
    done: number
    uploaded: number
    failed: number
    skipped?: number
  }
  summary?: {
    estimated_total_bytes?: number
    estimated_total_gb?: number
    category_counts?: Record<string, number>
    orientation_counts?: Record<string, number>
    export_mode_counts?: Record<string, number>
    resolution_counts?: Record<string, number>
  }
  current: string
  error: string | null
  items: VideoFilterSyncItem[]
  created_at: string | null
  started_at: string | null
  finished_at: string | null
}

export type VideoFilterClipsPage = {
  items: VideoFilterClip[]
  total: number
  skip: number
  limit: number
  counts: Record<string, number>
}

export type VideoFilterExportResult = {
  directory: string
  count: number
  export_quality?: string
  catalog_path: string
  manifest_path: string
}

// ---------- 16-dimension video clip library (media_video_clips v1) ----------

export type VideoClipRole =
  | 'COMPLETE'
  | 'OPENING'
  | 'MOVEMENT'
  | 'RESULT'
  | 'DETAIL'
  | 'CONTEXT'
  | 'DISPLAY'
  | 'TRANSITION'

export type VideoClipVerticalCrop =
  | 'NATIVE_VERTICAL'
  | 'FIXED_CROP'
  | 'TRACK_CROP'
  | 'LANDSCAPE_ONLY'
  | 'PENDING'

export type VideoClipStatus = 'APPROVED' | 'REVIEW_NEEDED' | 'EXCLUDED'

export type VideoClipOrientation = 'portrait' | 'landscape'

export type VideoClipDimensions = {
  subject: string
  action: string
  scene: string
  framing: string
  movement: string
  composition: string
  mood: string
  angle: string
  subject_motion: string
  lighting: string
  focus: string
  occlusion: string
  stability: string
  people: string
  text: string
  crop: string
}

export type VideoClip = {
  _id: string
  id: string
  merchant_id: string
  media_id: string
  start_sec: number
  end_sec: number
  cover_sec: number
  roles: VideoClipRole[]
  role?: VideoClipRole
  summary: string
  limits: string[]
  vertical_crop: VideoClipVerticalCrop
  dimensions: VideoClipDimensions
  transcript?: string | null
  search_tokens: string[]
  group_id: string | null
  status: VideoClipStatus
  reason: string | null
  updated_time: string
  deleted_time: string | null
  media_name: string
  video_duration_sec: number
  orientation: VideoClipOrientation
  proxy_video_path: string
  cover_image_path: string
  batch_tag: string | null
  proxy_video_url: string | null
  cover_image_url: string | null
}

export type VideoClipCounts = {
  ALL: number
  REVIEW_NEEDED: number
  APPROVED: number
  EXCLUDED: number
}

export type VideoClipSearchRequest = {
  query?: string
  status?: 'ALL' | VideoClipStatus
  roles?: VideoClipRole[]
  role?: VideoClipRole | ''
  vertical_crop?: VideoClipVerticalCrop | ''
  batch_tag?: string
  media_id?: string
  group_id?: string
  exclude_group_ids?: string[]
  has_speech?: boolean
  skip?: number
  limit?: number
}

export type VideoClipSearchResponse = {
  items: VideoClip[]
  total: number
  counts: VideoClipCounts
}

export type VideoClipReviewPayload = {
  status?: VideoClipStatus
  reason?: string | null
  roles?: VideoClipRole[]
  role?: VideoClipRole
  vertical_crop?: VideoClipVerticalCrop
  summary?: string
  limits?: string[]
  dimensions?: Partial<VideoClipDimensions>
  transcript?: string | null
  group_id?: string | null
}
