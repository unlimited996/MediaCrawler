import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ChevronDown, ChevronLeft, ChevronRight, ExternalLink, Film, FolderTree,
  Image as ImageIcon, Magnet, MessageSquare, PanelLeftClose, PanelLeftOpen,
  Search, Tag as TagIcon, ThumbsUp, Trash2, Users, X,
} from 'lucide-react'
import { toast } from 'sonner'
import { t66yCdpApi } from '@/lib/api'
import { useImageViewer } from '@/components/data/platform/ImageViewer'
import { T66yVideo } from '@/components/data/T66yVideo'
import type {
  T66yCdpBlock, T66yCdpCateGroup, T66yCdpItem, T66yCdpOverview, T66yCdpVideo,
} from '@/types/t66yCdp'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Checkbox } from '@/components/ui/checkbox'
import type { RouteState } from '@/lib/useHashRoute'

/**
 * 草榴社區 · 抓取结果（视觉与交互对齐小红书数据页）。
 *
 * 结构：
 *   列表页  左侧栏目分组（可整栏收纳）+ 右侧卡片列表，顶部是与小红书同规格的筛选条
 *   详情页  独立路由（#/t66y-cdp/{id}），白卡排版：作者行 → 标题 → 正文分块
 *           （文本 / 图片 / 视频**按原顺序**）→ 标签 → 互动栏 → 磁力 → 来源
 *
 * 两个约定：
 *   * 抓取只由「抓取 / 定时任务」菜单触发，本页**不提供**刷新/抓取按钮；
 *     列表靠轮询与窗口聚焦自动刷新。
 *   * 图片走全局 ImageViewer（左右按钮 + ←/→ 快捷键 + 缩放/拖拽），
 *     与小红书详情页共用同一套看图体验。
 */

const ACCENT = '#22D3EE' // 草榴页沿用青色（与 cyber 主题一致）
const LIST_PAGE_SIZE = 20
const GROUP_COLLAPSED_KEY = 'mc.t66y.groupCollapsed'

function fmtTime(raw?: string | null): string {
  if (!raw) return '-'
  return raw.replace('T', ' ').split('.')[0].replace(/Z$/, '')
}

function fmtShort(raw?: string | null): string {
  if (!raw) return '-'
  const s = fmtTime(raw)
  // 列表里只显示到分钟，省一列宽度
  return s.length >= 16 ? s.slice(0, 16) : s
}

/** 时间范围预设（与小红书一致的粒度） */
const RANGE_PRESETS = [
  { key: '', label: '全部时间' },
  { key: '1', label: '今天' },
  { key: '7', label: '近 7 天' },
  { key: '30', label: '近 30 天' },
  { key: '90', label: '近 90 天' },
]

function rangeToStart(days: string): string | undefined {
  if (!days) return undefined
  const d = new Date()
  d.setDate(d.getDate() - Number(days))
  const p = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} 00:00:00`
}

/** 复制到剪贴板（非 HTTPS 下 navigator.clipboard 不可用，降级 execCommand） */
function fallbackCopy(text: string, ok: () => void) {
  try {
    const ta = document.createElement('textarea')
    ta.value = text
    ta.style.position = 'fixed'
    ta.style.opacity = '0'
    document.body.appendChild(ta)
    ta.select()
    document.execCommand('copy')
    document.body.removeChild(ta)
    ok()
  } catch {
    /* 复制失败：静默忽略，用户可手动选中 */
  }
}

/** 页头：与 PlatformPageHeader 同规格（t66y 不在平台主题表里，这里自绘一份） */
function PageHeader({ total, children }: { total: number; children?: React.ReactNode }) {
  return (
    <div
      className="flex flex-shrink-0 items-center gap-2.5 rounded-lg border px-3 py-2"
      style={{
        borderColor: `${ACCENT}55`,
        background: `linear-gradient(90deg, ${ACCENT}1A 0%, rgba(0,0,0,0) 65%)`,
      }}
    >
      <span
        className="flex h-[26px] w-[26px] items-center justify-center rounded-md"
        style={{ background: `${ACCENT}22`, color: ACCENT }}
      >
        <FolderTree className="h-4 w-4" />
      </span>
      <div className="min-w-0">
        <h2 className="truncate text-sm font-mono font-bold leading-tight" style={{ color: ACCENT }}>
          草榴社区
        </h2>
        <p className="text-[10px] font-mono leading-tight text-cyber-text-muted">
          DATA · t66y · can.tcp.pp.ua
        </p>
      </div>
      <div className="ml-auto flex flex-shrink-0 items-center gap-2">
        <span className="text-[11px] font-mono text-cyber-text-muted">{total} 条</span>
        {children}
      </div>
    </div>
  )
}

function StatChip({ label, value, tone }: { label: string; value: string; tone?: string }) {
  return (
    <div className="flex items-baseline gap-1 rounded-md border border-cyber-border-subtle bg-cyber-bg-panel px-2 py-1">
      <span className="text-[10px] font-mono text-cyber-text-muted">{label}</span>
      <span className={`text-[11px] font-mono font-semibold ${tone || 'text-cyber-text-primary'}`}>
        {value}
      </span>
    </div>
  )
}

/** 条目上的小标记：有视频 / 有图 / 有磁力 */
function ItemBadges({ item }: { item: T66yCdpItem }) {
  const videos = item.video_urls?.length || 0
  const images = item.image_urls?.length || 0
  const magnets = item.raw_json?.magnet_links?.length || 0
  if (!videos && !images && !magnets) return null
  return (
    <span className="flex flex-shrink-0 items-center gap-1">
      {videos > 0 && (
        <span className="inline-flex items-center gap-0.5 rounded border border-cyber-neon-purple/40 bg-cyber-neon-purple/10 px-1 text-[10px] font-mono text-cyber-neon-purple">
          <Film className="h-2.5 w-2.5" />{videos}
        </span>
      )}
      {images > 0 && (
        <span className="inline-flex items-center gap-0.5 rounded border border-cyber-border-subtle px-1 text-[10px] font-mono text-cyber-text-muted">
          <ImageIcon className="h-2.5 w-2.5" />{images}
        </span>
      )}
      {magnets > 0 && (
        <span className="inline-flex items-center gap-0.5 rounded border border-cyber-border-subtle px-1 text-[10px] font-mono text-cyber-text-muted">
          <Magnet className="h-2.5 w-2.5" />{magnets}
        </span>
      )}
    </span>
  )
}

// ---------------------------------------------------------------------------
// 详情页（独立路由）
// ---------------------------------------------------------------------------

function DetailPage({ id, onBack, onDeleted }: {
  id: number
  onBack: () => void
  onDeleted: () => void
}) {
  const qc = useQueryClient()
  const viewer = useImageViewer()
  const q = useQuery({
    queryKey: ['t66yCdpItem', id],
    queryFn: async () => (await t66yCdpApi.item(id)).data,
  })
  const d = q.data as T66yCdpItem | undefined
  const [copied, setCopied] = useState('')
  const [dlMsg, setDlMsg] = useState<Record<string, string>>({})

  const magnets = useMemo(
    () => (d?.raw_json?.magnet_links || []).filter(Boolean), [d?.raw_json])
  // 看图弹窗的候选源：展示地址（S3 优先）+ 原站地址兜底
  const gallery = useMemo(
    () => (d?.image_urls || []).map((u, i) => [u, d?.image_urls_origin?.[i]].filter(Boolean) as string[]),
    [d?.image_urls, d?.image_urls_origin])
  const videoMap = useMemo(() => {
    const m = new Map<string, T66yCdpVideo>()
    for (const v of d?.videos || []) m.set(v.source_url, v)
    return m
  }, [d?.videos])
  const blocks: T66yCdpBlock[] = useMemo(() => {
    if (d?.content_blocks?.length) return d.content_blocks
    // 老数据/无 HTML：退回纯文本
    return d?.content_text ? [{ type: 'text', text: d.content_text }] : []
  }, [d?.content_blocks, d?.content_text])

  const deleteM = useMutation({
    mutationFn: async () => (await t66yCdpApi.deleteItem(id)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['t66yCdpItems'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpCateGroups'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpOverview'] })
      onDeleted()
    },
  })

  const openInDownloader = async (m: string) => {
    try {
      const r = (await t66yCdpApi.openMagnet(m)).data
      setDlMsg((p) => ({ ...p, [m]: r?.detail || `已交给 ${r?.downloader || '下载器'}` }))
    } catch (e: any) {
      setDlMsg((p) => ({ ...p, [m]: e?.response?.data?.detail || '调用下载器失败' }))
    }
    setTimeout(() => setDlMsg((p) => {
      const n = { ...p }; delete p[m]; return n
    }), 6000)
  }

  const copyMagnet = (m: string) => {
    const done = () => { setCopied(m); setTimeout(() => setCopied(''), 1200) }
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(m).then(done).catch(() => fallbackCopy(m, done))
    } else fallbackCopy(m, done)
  }

  if (q.isLoading) {
    return <div className="py-16 text-center text-xs font-mono text-cyber-text-muted">读取中…</div>
  }
  if (q.isError || !d) {
    return (
      <div className="py-16 text-center text-xs font-mono text-rose-300">
        读取失败（条目可能已被删除）
        <div className="mt-3">
          <button onClick={onBack} className="rounded border border-cyber-border-subtle px-2 py-1 text-cyber-text-secondary">
            返回列表
          </button>
        </div>
      </div>
    )
  }

  const authorInitial = (d.author || '?').trim().slice(0, 1).toUpperCase()

  return (
    <div className="h-full overflow-auto">
      <div className="mx-auto w-full max-w-3xl space-y-4 p-4">
        {/* 返回 + 删除 */}
        <div className="flex items-center gap-2">
          <button
            type="button"
            onClick={onBack}
            className="inline-flex items-center gap-1 rounded-md border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:border-cyber-neon-cyan/40 hover:text-cyber-neon-cyan"
          >
            <ChevronLeft className="h-3.5 w-3.5" /> 返回列表
          </button>
          <button
            type="button"
            onClick={() => {
              if (deleteM.isPending) return
              deleteM.mutate()
            }}
            className="ml-auto inline-flex items-center gap-1 rounded-md border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-muted hover:border-rose-400/50 hover:text-rose-300"
          >
            <Trash2 className="h-3.5 w-3.5" /> 删除该帖
          </button>
        </div>

        {/* 正文白卡（对齐小红书：白底圆角、正文 16px/1.5、作者行 16px） */}
        <article className="rounded-2xl border border-black/[0.08] bg-white p-6">
          <header className="flex items-center gap-3">
            <span
              className="flex h-10 w-10 flex-shrink-0 items-center justify-center rounded-full text-base font-medium text-white"
              style={{ background: ACCENT }}
            >
              {authorInitial}
            </span>
            <div className="min-w-0 flex-1">
              <div className="truncate text-base font-medium text-[#333]">{d.author || '-'}</div>
              <div className="text-xs text-[#333]/60">
                {fmtTime(d.published_at)} · {d.cate_name || d.category_name || '-'}
              </div>
            </div>
            {d.source_url && (
              <a
                href={d.source_url}
                target="_blank"
                rel="noopener noreferrer"
                title="打开原始页面"
                className="inline-flex flex-shrink-0 items-center gap-1 rounded-full border px-3.5 py-1 text-xs font-medium transition-colors hover:opacity-80"
                style={{ color: ACCENT, borderColor: ACCENT }}
              >
                查看原文 <ExternalLink className="h-3 w-3" />
              </a>
            )}
          </header>

          {d.title && (
            <h2 className="mt-4 break-anywhere text-lg font-bold leading-snug text-[#333] sm:text-xl">
              {d.title}
            </h2>
          )}

          {/* 正文分块：文本 / 图片网格 / 视频，**按原文顺序**，视频就在它原来的位置 */}
          <div className="mt-2">
            {blocks.map((b, i) => {
              if (b.type === 'text') {
                return (
                  <p key={i} className="mt-2 whitespace-pre-wrap break-words text-base leading-[1.5] text-[#333]">
                    {b.text}
                  </p>
                )
              }
              if (b.type === 'images') {
                const cols = b.urls.length === 1 ? 'grid-cols-1'
                  : b.urls.length <= 4 ? 'grid-cols-2' : 'grid-cols-3'
                return (
                  <div key={i} className={`mt-3 grid gap-1.5 ${cols}`}>
                    {b.urls.map((u, k) => (
                      <img
                        key={u}
                        src={u}
                        alt=""
                        loading="lazy"
                        referrerPolicy="no-referrer"
                        onClick={() => viewer?.open(gallery, b.indexes[k] ?? 0)}
                        className={`w-full cursor-zoom-in rounded-lg object-cover ${
                          b.urls.length === 1 ? 'max-h-[420px]' : 'aspect-square'
                        }`}
                      />
                    ))}
                  </div>
                )
              }
              if (b.type === 'external') {
                // 第三方播放页：拿不到直链，给可点入口（替代站点的「以下內容被隱藏」裸文本）
                return (
                  <a
                    key={i}
                    href={b.url}
                    target="_blank"
                    rel="noopener noreferrer"
                    title={b.url}
                    className="mt-3 flex items-center gap-2 rounded-lg border border-black/10 bg-[#F7F7F7] px-3 py-2 text-sm text-[#333]/80 transition-colors hover:border-black/25"
                  >
                    <ExternalLink className="h-4 w-4 flex-shrink-0" />
                    <span className="min-w-0 flex-1 truncate">外部内容 · {b.host}</span>
                    <span className="flex-shrink-0 text-xs text-[#333]/50">在外部网站打开</span>
                  </a>
                )
              }
              const v = videoMap.get(b.url) || {
                source_url: b.url, status: 'none' as const,
              }
              return (
                <div key={i} className="mt-3">
                  <T66yVideo video={v} itemKey={d.item_key} />
                </div>
              )
            })}
          </div>

          {/* 标签 */}
          {(d.tags || []).length > 0 && (
            <div className="mt-3 flex flex-wrap items-center gap-1.5">
              {(d.tags || []).map((t) => (
                <span
                  key={t}
                  className="rounded-full bg-[#F5F5F5] px-2.5 py-1 text-xs text-[#333]/70"
                >
                  #{t}
                </span>
              ))}
            </div>
          )}

          {/* 互动栏（对齐小红书 interactions） */}
          <footer className="mt-4 flex flex-wrap items-center gap-4 border-t border-black/[0.08] pt-3 text-[13px] text-[#333]/80">
            <span className="flex items-center gap-1">
              <MessageSquare className="h-[18px] w-[18px]" />
              {d.reply_count ?? 0}
            </span>
            <span className="flex items-center gap-1">
              <ThumbsUp className="h-[18px] w-[18px]" />
              {d.like_count ?? 0}
            </span>
            <span className="flex items-center gap-1">
              <ImageIcon className="h-[18px] w-[18px]" />
              {d.image_urls?.length ?? 0}
            </span>
            <span className="flex items-center gap-1">
              <Film className="h-[18px] w-[18px]" />
              {d.video_urls?.length ?? 0}
            </span>
            <span className="ml-auto font-mono text-[11px] text-[#333]/45">
              抓取 {fmtTime(d.crawled_at)}
            </span>
          </footer>
        </article>

        {/* 磁力链接（保留原有「交给系统下载器 / 复制」能力） */}
        {magnets.length > 0 && (
          <section className="rounded-2xl border border-black/[0.08] bg-white p-5">
            <h3 className="flex items-center gap-1.5 text-[13px] font-medium text-[#333]">
              <Magnet className="h-4 w-4" /> 磁力链接（{magnets.length}）
            </h3>
            <div className="mt-2 space-y-1.5">
              {magnets.map((m, i) => (
                <div key={i} className="flex items-start gap-2 rounded-lg bg-[#F7F7F7] px-2.5 py-2">
                  <span className="min-w-0 flex-1 break-all font-mono text-[11px] leading-relaxed text-[#333]/80" title={m}>
                    {m}
                  </span>
                  <button
                    type="button"
                    onClick={() => openInDownloader(m)}
                    className="flex-shrink-0 rounded-md border border-black/10 px-2 py-0.5 text-[11px] text-[#333]/70 hover:border-black/30"
                  >
                    下载
                  </button>
                  <button
                    type="button"
                    onClick={() => copyMagnet(m)}
                    className="flex-shrink-0 rounded-md border border-black/10 px-2 py-0.5 text-[11px] text-[#333]/70 hover:border-black/30"
                  >
                    {copied === m ? '已复制' : '复制'}
                  </button>
                </div>
              ))}
            </div>
            {Object.entries(dlMsg).map(([k, v]) => (
              <p key={k} className="mt-1 break-all font-mono text-[11px] text-emerald-600">{v}</p>
            ))}
          </section>
        )}

        {/* 来源信息 */}
        <section className="rounded-2xl border border-black/[0.08] bg-white p-5">
          <h3 className="text-[13px] font-medium text-[#333]">来源信息</h3>
          <dl className="mt-2 grid grid-cols-1 gap-1.5 text-xs sm:grid-cols-2">
            {[
              ['帖子标识', d.item_key],
              ['原始分类', `${d.category_name || '-'}（fid ${d.category_fid}）`],
              ['栏目分组', `${d.cate_name || '-'}（cate ${d.cate_id ?? 0}）`],
              ['发帖时间', fmtTime(d.published_at)],
              ['抓取时间', fmtTime(d.crawled_at)],
              ['来源站点', d.source_site || '-'],
            ].map(([k, v]) => (
              <div key={k} className="flex gap-2">
                <dt className="w-20 flex-shrink-0 text-[#333]/50">{k}</dt>
                <dd className="min-w-0 flex-1 break-all text-[#333]/80">{v}</dd>
              </div>
            ))}
          </dl>
          {d.source_url && (
            <a
              href={d.source_url}
              target="_blank"
              rel="noopener noreferrer"
              className="mt-2 inline-block break-all font-mono text-[11px] text-sky-600 hover:underline"
            >
              {d.source_url}
            </a>
          )}
        </section>
      </div>
    </div>
  )
}

// ---------------------------------------------------------------------------
// 列表页
// ---------------------------------------------------------------------------

export function T66yCdpView({ itemId, navigate }: {
  itemId?: number | null
  navigate?: (next: RouteState) => void
}) {
  const qc = useQueryClient()
  const [tab, setTab] = useState('items')
  const [cateId, setCateId] = useState<number | undefined>(undefined)
  const [boardFid, setBoardFid] = useState<number | undefined>(undefined)
  const [expanded, setExpanded] = useState<Record<number, boolean>>({})
  const [keyword, setKeyword] = useState('')
  const [author, setAuthor] = useState('')
  const [tagKw, setTagKw] = useState('')
  const [tags, setTags] = useState<string[]>([])
  const [tagMatch, setTagMatch] = useState<'any' | 'all'>('any')
  const [range, setRange] = useState('')
  const [sort, setSort] = useState('publish')
  const [page, setPage] = useState(1)
  // 左侧分组栏整栏收纳：竖排居中按钮切换，状态记在本地
  const [groupCollapsed, setGroupCollapsed] = useState(
    () => localStorage.getItem(GROUP_COLLAPSED_KEY) === '1')
  useEffect(() => {
    localStorage.setItem(GROUP_COLLAPSED_KEY, groupCollapsed ? '1' : '0')
  }, [groupCollapsed])

  const overviewQ = useQuery({
    queryKey: ['t66yCdpOverview'],
    queryFn: async () => (await t66yCdpApi.overview()).data,
    refetchInterval: 5000,
  })
  const cateQ = useQuery({
    queryKey: ['t66yCdpCateGroups'],
    queryFn: async () => (await t66yCdpApi.cateGroups()).data,
  })
  const statusQ = useQuery({
    queryKey: ['t66yCdpCrawlStatus'],
    queryFn: async () => (await t66yCdpApi.crawlStatus()).data,
    refetchInterval: 3000,
  })

  const startTime = rangeToStart(range)
  const itemsQ = useQuery({
    queryKey: ['t66yCdpItems', cateId, boardFid, keyword, author, tags, tagMatch, startTime, sort, page],
    queryFn: async () =>
      (await t66yCdpApi.items({
        cate_id: cateId,
        category_fid: boardFid,
        keyword: keyword || undefined,
        author: author || undefined,
        tags: tags.length ? tags.join(',') : undefined,
        tag_match: tagMatch,
        start_time: startTime,
        sort,
        page,
        size: LIST_PAGE_SIZE,
      })).data,
    // 抓取进行中时列表自动跟随（没有手动刷新按钮，靠这里兜住）
    refetchInterval: statusQ.data?.running ? 8000 : false,
  })

  const deleteM = useMutation({
    mutationFn: async (id: number) => (await t66yCdpApi.deleteItem(id)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['t66yCdpItems'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpCateGroups'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpOverview'] })
      toast.success('已删除，后续抓取不再收录')
    },
  })

  const running = Boolean(statusQ.data?.running)
  // 抓取结束（running true→false）后自动刷新列表（本页没有手动刷新按钮）
  const prevRunning = useRef(running)
  useEffect(() => {
    if (prevRunning.current && !running) {
      qc.invalidateQueries({ queryKey: ['t66yCdpItems'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpCateGroups'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpOverview'] })
    }
    prevRunning.current = running
  }, [running, qc])

  const total = itemsQ.data?.total ?? 0
  const totalPages = Math.max(1, Math.ceil(total / LIST_PAGE_SIZE))
  const cateGroups = (cateQ.data?.groups ?? []) as T66yCdpCateGroup[]
  const items = itemsQ.data?.items ?? []
  const overview = overviewQ.data as T66yCdpOverview | undefined

  const tagOptions = useMemo(() => {
    const set = new Set<string>()
    for (const it of items) for (const t of (it.tags || [])) set.add(t)
    return Array.from(set).sort()
  }, [items])
  const filteredTagOptions = useMemo(
    () => tagOptions.filter((t) => !tagKw || t.toLowerCase().includes(tagKw.toLowerCase())),
    [tagOptions, tagKw])

  useEffect(() => {
    if (Object.keys(expanded).length > 0) return
    if (cateGroups.length) setExpanded({ [cateGroups[0].cate_id]: true })
  }, [cateGroups, expanded])

  useEffect(() => { setPage(1) }, [cateId, boardFid, keyword, author, tags, tagMatch, range, sort])

  const openItem = (id: number) => navigate?.({ view: 't66y-cdp', platform: '', storyId: id })
  const activeGroup = cateGroups.find((g) => g.cate_id === cateId)

  // 详情：独立路由，整页展示（与小红书「列表 → 详情」一致，可刷新/后退）
  if (itemId) {
    return (
      <DetailPage
        id={itemId}
        onBack={() => navigate?.({ view: 't66y-cdp', platform: '' })}
        onDeleted={() => navigate?.({ view: 't66y-cdp', platform: '' })}
      />
    )
  }

  return (
    <div className="flex h-full min-h-0 flex-col gap-3">
      <PageHeader total={overview?.items ?? 0}>
        <StatChip label="分类" value={String(overview?.categories ?? 0)} />
        <StatChip
          label="最近抓取"
          value={overview?.last_crawled_at ? fmtShort(overview.last_crawled_at) : '-'}
        />
        {running && (
          <span className="flex items-center gap-1 rounded-md border border-amber-400/40 bg-amber-400/10 px-2 py-1 text-[10px] font-mono text-amber-300">
            <span className="h-1.5 w-1.5 animate-pulse rounded-full bg-amber-400" /> 抓取中
          </span>
        )}
      </PageHeader>

      <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col">
        <TabsList className="flex-shrink-0">
          <TabsTrigger value="items">条目（{total}）</TabsTrigger>
          <TabsTrigger value="deleted">已删除</TabsTrigger>
        </TabsList>

        <TabsContent value="items" className="flex min-h-0 flex-1 flex-col">
          <div className="flex min-h-0 flex-1 gap-3">
            {/* 左栏：栏目分组（竖排 + 居中收纳按钮） */}
            <div
              className={`relative flex flex-shrink-0 flex-col rounded-lg border border-cyber-border-subtle bg-cyber-bg-panel transition-all duration-200 ${
                groupCollapsed ? 'w-7' : 'w-[224px]'
              }`}
            >
              {!groupCollapsed && (
                <>
                  <div className="flex items-center justify-between border-b border-cyber-border-subtle/60 px-2.5 py-1.5">
                    <span className="text-[11px] font-mono text-cyber-text-muted">栏目分组</span>
                    {(cateId !== undefined || boardFid !== undefined) && (
                      <button
                        type="button"
                        onClick={() => { setCateId(undefined); setBoardFid(undefined) }}
                        className="text-[10px] font-mono text-cyber-text-muted hover:text-cyber-neon-cyan"
                      >
                        清除
                      </button>
                    )}
                  </div>
                  <div className="min-h-0 flex-1 space-y-1 overflow-auto p-1.5">
                    {cateGroups.map((g) => {
                      const open = expanded[g.cate_id] !== false
                      return (
                        <div key={g.cate_id}>
                          <div className="flex items-center gap-1">
                            <button
                              type="button"
                              onClick={() => setExpanded((s) => ({ ...s, [g.cate_id]: !open }))}
                              title={open ? '折叠' : '展开'}
                              className="flex h-7 w-5 flex-shrink-0 items-center justify-center rounded text-cyber-text-muted hover:text-cyber-text-primary"
                            >
                              {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
                            </button>
                            <button
                              type="button"
                              onClick={() => { setCateId(g.cate_id); setBoardFid(undefined) }}
                              title={`${g.name}（${g.board_count} 个子分区）`}
                              className={`flex min-w-0 flex-1 items-center justify-between gap-1 rounded-md border px-2 py-1 text-left text-xs font-mono transition-colors ${
                                cateId === g.cate_id
                                  ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                                  : 'border-transparent text-cyber-text-secondary hover:bg-cyber-bg-hover'
                              }`}
                            >
                              <span className="truncate">{g.name}</span>
                              <span className="flex-shrink-0 text-[10px] text-cyber-text-muted">{g.board_count}</span>
                            </button>
                          </div>
                          {open && (
                            <div className="ml-5 mt-0.5 space-y-0.5">
                              {g.boards.map((b) => (
                                <button
                                  key={b.fid}
                                  type="button"
                                  onClick={() => { setCateId(g.cate_id); setBoardFid(b.fid) }}
                                  title={b.name}
                                  className={`flex w-full items-center justify-between gap-1 rounded px-2 py-1 text-left text-[11px] font-mono ${
                                    boardFid === b.fid
                                      ? 'bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                                      : 'text-cyber-text-muted hover:bg-cyber-bg-hover hover:text-cyber-text-secondary'
                                  }`}
                                >
                                  <span className="truncate">{b.name}</span>
                                  <span className="flex-shrink-0 text-[10px]">{b.item_count}</span>
                                </button>
                              ))}
                            </div>
                          )}
                        </div>
                      )
                    })}
                    {!cateGroups.length && (
                      <div className="px-2 py-3 text-center text-[11px] font-mono text-cyber-text-muted">
                        暂无分组数据<br />在「抓取 / 定时任务」里触发采集
                      </div>
                    )}
                  </div>
                </>
              )}

              {/* 竖排居中的收纳按钮：贴在栏右侧边缘 */}
              <button
                type="button"
                onClick={() => setGroupCollapsed((v) => !v)}
                title={groupCollapsed ? '展开分组栏' : '收纳分组栏'}
                className="absolute -right-3 top-1/2 z-10 flex h-9 w-6 -translate-y-1/2 items-center justify-center rounded-full border border-cyber-border-subtle bg-cyber-bg-panel text-cyber-text-muted shadow-sm transition-colors hover:border-cyber-neon-cyan/50 hover:text-cyber-neon-cyan"
              >
                {groupCollapsed ? <PanelLeftOpen className="h-3.5 w-3.5" /> : <PanelLeftClose className="h-3.5 w-3.5" />}
              </button>
            </div>

            {/* 右栏：筛选 + 列表 */}
            <div className="flex min-w-0 flex-1 flex-col">
              {/* 筛选条：与小红书同规格（h-8 / text-xs / 圆角 md / 青色高亮） */}
              <div className="flex flex-shrink-0 flex-wrap items-center gap-2">
                <div className="relative">
                  <Search className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-cyber-text-muted" />
                  <input
                    value={keyword}
                    onChange={(e) => setKeyword(e.target.value)}
                    placeholder="搜索标题 / 正文 / 摘要"
                    className="h-8 w-56 rounded-md border border-cyber-border-subtle bg-cyber-bg-tertiary pl-8 pr-2 text-xs font-mono text-cyber-text-primary placeholder:text-cyber-text-muted focus:border-cyber-neon-cyan/50 focus:outline-none"
                  />
                </div>
                <div className="relative">
                  <Users className="pointer-events-none absolute left-2.5 top-1/2 h-3.5 w-3.5 -translate-y-1/2 text-cyber-text-muted" />
                  <input
                    value={author}
                    onChange={(e) => setAuthor(e.target.value)}
                    placeholder="发贴人"
                    className="h-8 w-32 rounded-md border border-cyber-border-subtle bg-cyber-bg-tertiary pl-8 pr-2 text-xs font-mono text-cyber-text-primary placeholder:text-cyber-text-muted focus:border-cyber-neon-cyan/50 focus:outline-none"
                  />
                </div>
                <select
                  value={range}
                  onChange={(e) => setRange(e.target.value)}
                  className="h-8 rounded-md border border-cyber-border-subtle bg-cyber-bg-tertiary px-2 text-xs font-mono text-cyber-text-primary"
                >
                  {RANGE_PRESETS.map((r) => <option key={r.key} value={r.key}>{r.label}</option>)}
                </select>
                <select
                  value={sort}
                  onChange={(e) => setSort(e.target.value)}
                  className="h-8 rounded-md border border-cyber-border-subtle bg-cyber-bg-tertiary px-2 text-xs font-mono text-cyber-text-primary"
                >
                  <option value="publish">按发布时间</option>
                  <option value="crawled">按抓取时间</option>
                  <option value="reply">按回复数</option>
                  <option value="like">按点赞数</option>
                </select>

                {/* 标签：可搜索 + 多选（与小红书一致的下拉式） */}
                <div className="relative">
                  <button
                    type="button"
                    className={`flex h-8 max-w-[12rem] items-center gap-1 rounded-md border px-2 text-xs font-mono ${
                      tags.length
                        ? 'border-cyber-neon-cyan/60 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                        : 'border-cyber-border-subtle bg-cyber-bg-tertiary text-cyber-text-primary hover:border-cyber-neon-cyan/40'
                    }`}
                    onClick={(e) => {
                      const box = (e.currentTarget.parentElement?.querySelector('[data-tagbox]') as HTMLElement)
                      if (box) box.classList.toggle('hidden')
                    }}
                  >
                    <TagIcon className="h-3.5 w-3.5" />
                    <span className="truncate">
                      {tags.length === 0 ? '全部标签' : tags.length === 1 ? tags[0] : `${tags[0]} +${tags.length - 1}`}
                    </span>
                  </button>
                  <div
                    data-tagbox
                    className="absolute z-30 mt-1 hidden w-64 rounded-md border border-cyber-border-subtle bg-cyber-bg-panel p-2 shadow-lg"
                  >
                    <div className="flex items-center gap-1">
                      <input
                        value={tagKw}
                        onChange={(e) => setTagKw(e.target.value)}
                        placeholder="搜索标签"
                        className="h-7 w-full min-w-0 flex-1 rounded border border-cyber-border-subtle bg-cyber-bg-tertiary px-2 text-xs font-mono text-cyber-text-primary outline-none"
                      />
                      {tags.length > 0 && (
                        <button
                          type="button"
                          onClick={() => setTags([])}
                          className="flex h-7 w-7 flex-shrink-0 items-center justify-center rounded border border-cyber-border-subtle text-cyber-text-muted hover:text-cyber-neon-pink"
                        >
                          <X className="h-3 w-3" />
                        </button>
                      )}
                    </div>
                    {tags.length > 1 && (
                      <div className="mt-1 flex items-center gap-1 rounded border border-cyber-border-subtle p-0.5 text-[10px] font-mono">
                        {([['any', '任一标签'], ['all', '同时满足']] as const).map(([v, label]) => (
                          <button
                            key={v}
                            type="button"
                            onClick={() => setTagMatch(v)}
                            className={`flex-1 rounded px-1.5 py-0.5 ${
                              tagMatch === v ? 'bg-cyber-neon-cyan/20 text-cyber-neon-cyan'
                                : 'text-cyber-text-muted hover:text-cyber-text-primary'
                            }`}
                          >
                            {label}
                          </button>
                        ))}
                      </div>
                    )}
                    <div className="mt-1 max-h-56 space-y-0.5 overflow-y-auto">
                      {filteredTagOptions.map((t) => {
                        const checked = tags.includes(t)
                        return (
                          <label key={t} className="flex cursor-pointer items-center gap-2 rounded px-2 py-1 hover:bg-cyber-bg-tertiary">
                            <Checkbox
                              checked={checked}
                              onCheckedChange={() => setTags((prev) => (
                                checked ? prev.filter((x) => x !== t) : [...prev, t]))}
                            />
                            <span className={`min-w-0 flex-1 truncate text-xs font-mono ${
                              checked ? 'text-cyber-neon-cyan' : 'text-cyber-text-secondary'}`}>
                              #{t}
                            </span>
                          </label>
                        )
                      })}
                      {!filteredTagOptions.length && (
                        <p className="px-2 py-1 text-[11px] font-mono text-cyber-text-muted">无匹配标签</p>
                      )}
                    </div>
                  </div>
                </div>

                <span className="ml-auto text-[11px] font-mono text-cyber-text-muted">
                  {activeGroup ? activeGroup.name : '全部分组'} · 第 {page}/{totalPages} 页
                </span>
                <button
                  type="button"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="h-8 rounded-md border border-cyber-border-subtle px-2 text-xs font-mono text-cyber-text-secondary disabled:opacity-30"
                >
                  上一页
                </button>
                <button
                  type="button"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => p + 1)}
                  className="h-8 rounded-md border border-cyber-border-subtle px-2 text-xs font-mono text-cyber-text-secondary disabled:opacity-30"
                >
                  下一页
                </button>
              </div>

              {/* 列表：卡片行（对齐小红书的列表密度与字号） */}
              <div className="mt-3 min-h-0 flex-1 overflow-auto">
                {itemsQ.isLoading ? (
                  <div className="py-10 text-center text-xs font-mono text-cyber-text-muted">加载中…</div>
                ) : itemsQ.isError ? (
                  <div className="py-10 text-center text-xs font-mono text-rose-300">加载失败</div>
                ) : !items.length ? (
                  <div className="py-10 text-center text-xs font-mono text-cyber-text-muted">
                    暂无数据 —— 在「抓取 / 定时任务」里触发采集后自动出现
                  </div>
                ) : (
                  <div className="space-y-1.5">
                    {items.map((it) => (
                      <div
                        key={it.id}
                        onClick={() => openItem(it.id)}
                        className="group flex cursor-pointer items-start gap-3 rounded-lg border border-cyber-border-subtle bg-cyber-bg-panel px-3 py-2 transition-colors hover:border-cyber-neon-cyan/40 hover:bg-cyber-bg-hover"
                      >
                        <div className="min-w-0 flex-1">
                          <div className="flex items-center gap-2">
                            <span className="truncate text-xs font-medium text-cyber-text-primary" title={it.title || ''}>
                              {it.title || '(无标题)'}
                            </span>
                            <ItemBadges item={it} />
                          </div>
                          <div className="mt-1 flex flex-wrap items-center gap-2 text-[11px] font-mono text-cyber-text-muted">
                            <span className="text-cyber-neon-cyan">{it.item_key}</span>
                            {it.author && <span className="truncate">{it.author}</span>}
                            <span className="truncate text-cyber-text-secondary">{it.category_name || '-'}</span>
                            <span>{fmtShort(it.published_at)}</span>
                            <span className="inline-flex items-center gap-0.5">
                              <MessageSquare className="h-2.5 w-2.5" />{it.reply_count ?? 0}
                            </span>
                          </div>
                        </div>
                        <button
                          type="button"
                          title="删除该帖子（删除后不再抓取）"
                          onClick={(e) => {
                            e.stopPropagation()
                            if (deleteM.isPending) return
                            deleteM.mutate(it.id)
                          }}
                          className="mt-0.5 rounded p-1 text-cyber-text-muted opacity-0 transition-opacity hover:bg-rose-500/15 hover:text-rose-300 group-hover:opacity-100"
                        >
                          <Trash2 className="h-3.5 w-3.5" />
                        </button>
                      </div>
                    ))}
                  </div>
                )}
              </div>
            </div>
          </div>
        </TabsContent>

        <TabsContent value="deleted" className="min-h-0 flex-1 overflow-auto">
          <DeletedList />
        </TabsContent>
      </Tabs>
    </div>
  )
}

function DeletedList() {
  const q = useQuery({
    queryKey: ['t66yCdpDeleted'],
    queryFn: async () => (await t66yCdpApi.deleted()).data,
  })
  const rows = q.data?.items ?? []
  if (q.isLoading) {
    return <div className="py-10 text-center text-xs font-mono text-cyber-text-muted">加载中…</div>
  }
  if (!rows.length) {
    return (
      <div className="py-10 text-center text-xs font-mono text-cyber-text-muted">
        暂无已删除的帖子（在列表或详情页点删除会加到这里）
      </div>
    )
  }
  return (
    <div className="space-y-1.5">
      {rows.map((r) => (
        <div key={r.item_key} className="flex items-center gap-3 rounded-lg border border-cyber-border-subtle bg-cyber-bg-panel px-3 py-2">
          <span className="flex-shrink-0 font-mono text-[11px] text-cyber-text-muted">{r.item_key}</span>
          <span className="min-w-0 flex-1 truncate text-xs text-cyber-text-primary" title={r.title || ''}>
            {r.title || '(无标题)'}
          </span>
          <span className="flex-shrink-0 font-mono text-[11px] text-cyber-text-muted">{fmtShort(r.deleted_at)}</span>
          {r.source_url && (
            <a href={r.source_url} target="_blank" rel="noreferrer"
               className="flex-shrink-0 text-[11px] font-mono text-cyber-neon-cyan hover:underline">
              打开
            </a>
          )}
        </div>
      ))}
    </div>
  )
}
