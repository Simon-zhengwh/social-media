import type { ReactElement } from 'react'

import MerchantSwitcher from './MerchantSwitcher'

export type AppView = 'whole' | 'poster-edit' | 'tasks' | 'assets' | 'brands' | 'agent-tests' | 'material-filters' | 'video-material-filters' | 'video-clips' | 'media-migration'

type Props = {
  view: AppView
  onChange: (view: AppView) => void
  /** Agent benchmarks stay available in local dev and are hidden on deployed sites. */
  showAgentTests: boolean
  /** SMB material filtering reads this machine's folders, so it is local-only too. */
  showMaterialFilters: boolean
  /** UAT → Prod media migration is a local operator tool as well. */
  showMediaMigration: boolean
  /** Merchant the workspace is scoped to; switching lives here so the page needs no header row. */
  merchantId: string
  merchantName: string
}

function FilterIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.2 4.6h13.6l-5.3 6v5.2l-3-1.5V10.6z" />
    </svg>
  )
}

function VideoFilterIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect x="2.6" y="4.2" width="10.8" height="11.6" rx="2" />
      <path d="M13.4 8.1l4-2.3v8.4l-4-2.3z" />
    </svg>
  )
}

function WholeImageIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect x="2.8" y="3.2" width="14.4" height="13.6" rx="2.2" />
      <path d="M5.2 13.8l3.2-3.4 2.4 2.3 1.7-1.8 2.5 2.7" />
      <path d="M6.2 6.4h7.6M6.2 8.8h4.8" />
    </svg>
  )
}

function TasksIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect x="3.2" y="3.1" width="13.6" height="4.2" rx="1.4" />
      <rect x="3.2" y="8.9" width="13.6" height="4.2" rx="1.4" />
      <path d="M3.2 15.1h8.6" />
      <path d="M13.1 15.1h3.7" />
    </svg>
  )
}

function BrandsIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.4 6.3h13.2v9.5H3.4z" />
      <path d="M6.2 6.3V4.5h7.6v1.8" />
      <path d="M6.2 10.1h7.6M6.2 12.9h4.8" />
    </svg>
  )
}

function AssetsIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <rect x="3.2" y="5.2" width="11.6" height="11.3" rx="2" />
      <path d="M6.6 3.2h8.2a2 2 0 0 1 2 2v8.2" />
      <path d="M5.8 13.2l2.5-2.5 1.8 1.8 1.2-1.2 2.2 2.2" />
    </svg>
  )
}

function MigrationIcon() {
  return (
    <svg viewBox="0 0 20 20" aria-hidden="true">
      <path d="M3.4 6.6h9.2l-2-2" />
      <path d="M16.6 13.4H7.4l2 2" />
      <rect x="3.4" y="9.4" width="13.2" height="1.2" rx=".6" />
    </svg>
  )
}

const NAV_ITEMS: Array<{
  key: AppView
  label: string
  hint: string
  icon: () => ReactElement
}> = [
  {
    key: 'agent-tests',
    label: 'Agent 测试',
    hint: '固定用例与运行过程',
    icon: TasksIcon,
  },
  {
    key: 'whole',
    label: '海报设计',
    hint: '生成与改图',
    icon: WholeImageIcon,
  },
    {
      key: 'poster-edit',
      label: '海报修改',
      hint: '参考图与文字修改',
      icon: WholeImageIcon,
    },
  {
    key: 'material-filters',
    label: '素材筛选',
    hint: '本机 SMB 图片初筛',
    icon: FilterIcon,
  },
  {
    key: 'video-material-filters',
    label: '视频筛选',
    hint: '视频清洗切片与打标',
    icon: VideoFilterIcon,
  },
  {
    key: 'video-clips',
    label: '视频切片 (16维)',
    hint: '16维切片审核与改判',
    icon: VideoFilterIcon,
  },
  {
    key: 'media-migration',
    label: '素材迁移',
    hint: 'UAT 素材库同步到 Prod',
    icon: MigrationIcon,
  },
  {
    key: 'tasks',
    label: '任务中心',
    hint: '生成记录与候选',
    icon: TasksIcon,
  },
  {
    key: 'assets',
    label: '资产管理',
    hint: '图片素材与参考图',
    icon: AssetsIcon,
  },
  {
    key: 'brands',
    label: '品牌风格',
    hint: '规范、色板与参考图',
    icon: BrandsIcon,
  },
]

export default function Sidebar({
  view,
  onChange,
  showAgentTests,
  showMaterialFilters,
  showMediaMigration,
  merchantId,
  merchantName,
}: Props) {
  const items = NAV_ITEMS.filter((item) => {
    if (item.key === 'agent-tests') return showAgentTests
    if (item.key === 'material-filters' || item.key === 'video-material-filters' || item.key === 'video-clips') return showMaterialFilters
    if (item.key === 'media-migration') return showMediaMigration
    return true
  })
  return (
    <aside className="sidebar">
      <div className="sidebar-brand">
        <svg className="brand-mark" viewBox="0 0 40 40" aria-hidden="true">
          <circle
            cx="20"
            cy="20"
            r="15"
            fill="none"
            stroke="currentColor"
            strokeWidth="2.4"
            strokeDasharray="68 26"
            strokeLinecap="round"
          />
          <circle cx="20" cy="20" r="4.2" fill="currentColor" />
        </svg>
        <span className="sidebar-brand-copy">
          <strong>社媒工作台</strong>
          <span>social media</span>
        </span>
      </div>

      <div className="sidebar-merchant">
        <MerchantSwitcher currentId={merchantId} currentName={merchantName} />
      </div>

      <nav className="sidebar-nav" aria-label="主导航">
        {items.map((item) => {
          const Icon = item.icon
          return (
            <button
              key={item.key}
              type="button"
              className={`nav-item${view === item.key ? ' is-active' : ''}`}
              onClick={() => onChange(item.key)}
              aria-current={view === item.key ? 'page' : undefined}
              aria-label={item.label}
              title={item.label}
            >
              <span className="nav-icon">
                <Icon />
              </span>
              <span className="nav-copy">
                <strong>{item.label}</strong>
                <span>{item.hint}</span>
              </span>
            </button>
          )
        })}
      </nav>
    </aside>
  )
}
