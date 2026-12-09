import { useEffect, useMemo, useRef, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  ChevronDown, ChevronRight, ExternalLink, FolderTree, Image as ImageIcon, Magnet,
  Play, RefreshCw, ScrollText, Search, Trash2, X,
} from 'lucide-react'
import { toast } from 'sonner'
import { t66yCdpApi } from '@/lib/api'
import { ImageLightbox } from '@/components/ImageLightbox'
import type {
  T66yCdpCateGroup, T66yCdpItem, T66yCdpOverview,
} from '@/types/t66yCdp'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Input } from '@/components/ui/input'
import { Checkbox } from '@/components/ui/checkbox'

/**
 * 草榴社區 · CDP 浏览器抓取结果。
 *
 * 页面结构（按站点原版首页的**栏目分组**折叠展示）：
 *   左侧：首页分组（cateid，如「BT電影下載」「草榴休閑區」）+ 组内板块二级筛选
 *   中间：分组内的帖子列表，顶部是**与小红书一致**的查询条件
 *         （关键词 / 标签多选 / 发贴人 / 时间范围 / 排序）
 *   右侧：帖子详情（正文 + 来源信息）
 *
 * 帖子可删除：删除后写黑名单，后续抓取不再收录该 id。
 */

function Stat({ label, value, tone }: { label: string; value: number | string; tone?: string }) {
  return (
    <div className="flex items-baseline gap-1 rounded border border-cyber-border-subtle bg-cyber-bg-base/60 px-2 py-1">
      <span className="text-[11px] font-mono text-cyber-text-muted">{label}</span>
      <span className={`text-xs font-mono font-semibold ${tone || 'text-cyber-text-primary'}`}>{value}</span>
    </div>
  )
}

function fmtTime(raw?: string | null): string {
  if (!raw) return '-'
  return raw.replace('T', ' ').split('.')[0].replace(/Z$/, '')
}

/** 时间范围预设（与小红书一致的天/周/月粒度） */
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

/** 复制到剪贴板。navigator.clipboard 在非 HTTPS 下不可用，降级 execCommand。 */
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

function ItemDetailPanel({ id, onClose }: { id: number; onClose: () => void }) {
  const q = useQuery({
    queryKey: ['t66yCdpItem', id],
    queryFn: async () => (await t66yCdpApi.item(id)).data,
  })
  const d = q.data as T66yCdpItem | undefined
  // 磁力链接在后端 raw_json.magnet_links 里（`magnet:?xt=urn:btih:...`）。
  // 后端只在**真的有磁力**时才写这个字段，无磁力的帖子是 null。
  const magnetLinks = useMemo(
    () => (d?.raw_json?.magnet_links || []).filter(Boolean),
    [d?.raw_json],
  )
  // 已转储到 S3 的图片数量（展示用地址里有多少张走的是 S3 路径）。
  // 后端把「展示地址(S3优先)」「原站地址(备用)」「S3地址」分开返回，
  // 这里只用于在图片区标注多少张已进 S3。
  const s3ImageCount = useMemo(
    () => (d?.image_s3_urls || []).filter(Boolean).length,
    [d?.image_s3_urls],
  )
  const [copied, setCopied] = useState('')
  // 大图预览：当前查看的图片索引（null = 未打开弹窗）
  const [previewIndex, setPreviewIndex] = useState<number | null>(null)
  // 切换帖子时重置预览状态（避免沿用上一次的索引）
  useEffect(() => {
    setPreviewIndex(null)
  }, [id])
  const [dlMsg, setDlMsg] = useState<Record<string, string>>({})
  /**
   * 把磁链交给**系统 BT 下载器**。
   * 不用 `<a href="magnet:...">`：那会让**浏览器**接管 magnet 协议，
   * 实测会弹出夸克浏览器，而不是我们要的 BT 下载器。
   */
  const openInDownloader = async (m: string) => {
    try {
      const resp = await t66yCdpApi.openMagnet(m)
      const r = resp.data
      setDlMsg((prev) => ({ ...prev, [m]: r?.detail || `已交给 ${r?.downloader || '下载器'}` }))
    } catch (e: any) {
      setDlMsg((prev) => ({ ...prev, [m]: e?.response?.data?.detail || '调用下载器失败' }))
    }
    setTimeout(() => setDlMsg((prev) => {
      const n = { ...prev }
      delete prev[m]
      return n
    }), 6000)
  }
  const copyMagnet = (m: string) => {
    const done = () => {
      setCopied(m)
      setTimeout(() => setCopied(''), 1200)
    }
    // navigator.clipboard 在非 HTTPS 环境不可用，降级到 execCommand
    if (navigator.clipboard?.writeText) {
      navigator.clipboard.writeText(m).then(done).catch(() => fallbackCopy(m, done))
    } else {
      fallbackCopy(m, done)
    }
  }

  return (
    <div className="flex w-[460px] flex-shrink-0 flex-col border-l border-cyber-border-subtle bg-cyber-bg-base/40">
      <div className="flex items-start gap-2 border-b border-cyber-border-subtle px-3 py-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-semibold text-cyber-text-primary" title={d?.title || ''}>
            {q.isLoading ? '读取中…' : (d?.title || `条目 ${id}`)}
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] font-mono text-cyber-text-muted">
            {d && (
              <>
                <span>key {d.item_key}</span>
                <span className="text-cyber-neon-cyan">{d.cate_name || d.category_name || '-'}</span>
                <span>发布 {fmtTime(d.published_at)}</span>
                <span className="text-cyber-neon-orange">抓取 {fmtTime(d.crawled_at)}</span>
              </>
            )}
          </div>
        </div>
        {d?.source_url && (
          <a
            href={d.source_url}
            target="_blank"
            rel="noreferrer"
            title="打开原始页面"
            className="rounded border border-cyber-border-subtle p-1 text-cyber-text-secondary hover:text-cyber-neon-cyan"
          >
            <ExternalLink className="h-3.5 w-3.5" />
          </a>
        )}
        <button
          type="button"
          onClick={onClose}
          className="rounded border border-cyber-border-subtle p-1 text-cyber-text-secondary hover:text-rose-300"
        >
          <X className="h-3.5 w-3.5" />
        </button>
      </div>

      <div className="min-h-0 flex-1 overflow-auto p-3">
        {q.isLoading ? (
          <div className="text-center text-xs font-mono text-cyber-text-muted">读取中…</div>
        ) : q.isError ? (
          <div className="text-center text-xs font-mono text-rose-300">读取失败</div>
        ) : !d ? null : (
          <div className="space-y-3">
            <section>
              <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                <ScrollText className="h-3.5 w-3.5" /> 正文
              </div>
              <pre className="max-h-64 overflow-auto whitespace-pre-wrap break-words rounded border border-cyber-border-subtle bg-cyber-bg-base/70 p-2 text-[11px] leading-relaxed text-cyber-text-secondary">
                {d.content_text || '(空)'}
              </pre>
            </section>

            {(d.tags || []).length > 0 && (
              <section>
                <div className="mb-1 text-[11px] font-mono text-cyber-text-muted">标签</div>
                <div className="flex flex-wrap gap-1">
                  {(d.tags || []).map((t) => (
                    <span key={t}
                      className="rounded border border-cyber-neon-pink/30 bg-cyber-neon-pink/10 px-1.5 py-0.5 text-[10px] font-mono text-cyber-neon-pink">
                      #{t}
                    </span>
                  ))}
                </div>
              </section>
            )}

            {(d.image_urls || []).length > 0 && (
              <section>
                <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                  <ImageIcon className="h-3.5 w-3.5" /> 图片
                  <span className="text-cyber-neon-cyan">（{(d.image_urls || []).length}）</span>
                  {s3ImageCount > 0 && (
                    <span className="text-cyber-neon-green">
                      （{s3ImageCount} 张已存 S3）
                    </span>
                  )}
                </div>
                <div className="grid grid-cols-4 gap-1">
                  {(d.image_urls || []).map((u, i) => (
                    <button key={i}
                            type="button"
                            onClick={() => setPreviewIndex(i)}
                            title={`查看大图：${u}`}
                            className="block overflow-hidden rounded border border-cyber-border-subtle bg-cyber-bg-base/70 hover:border-cyber-neon-cyan"
                    >
                      <img src={u}
                           alt={`图片 ${i + 1}`}
                           loading="lazy"
                           referrerPolicy="no-referrer"
                           onError={(e) => {
                             // S3 地址加载失败 → 回落到原站地址（备用地址）。
                             // 后端已把原站地址单独放在 image_urls_origin。
                             const origin = (d.image_urls_origin || [])[i]
                             const el = e.currentTarget
                             if (origin && el.src !== origin) {
                               el.src = origin
                             }
                           }}
                           className="h-16 w-full object-cover" />
                    </button>
                  ))}
                </div>
              </section>
            )}

            {/* 大图预览：点击缩略图在当前页弹窗显示，支持 ← / → 与两侧按钮切换 */}
            <ImageLightbox
              images={d.image_urls || []}
              fallbackImages={d.image_urls_origin || []}
              index={previewIndex}
              onClose={() => setPreviewIndex(null)}
              onIndexChange={setPreviewIndex}
            />

            {magnetLinks.length > 0 && (
              <section>
                <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                  <Magnet className="h-3.5 w-3.5" /> 磁力链接
                  <span className="text-cyber-neon-cyan">（{magnetLinks.length}）</span>
                </div>
                <div className="space-y-1">
                  {magnetLinks.map((m, i) => (
                    <div key={i}
                      className="flex items-start gap-1 rounded border border-cyber-border-subtle bg-cyber-bg-base/70 px-1.5 py-1">
                      <span
                         className="min-w-0 flex-1 break-all font-mono text-[10px] leading-relaxed text-cyber-neon-cyan"
                         title={m}>
                        {m}
                      </span>
                      <button
                        type="button"
                        onClick={() => openInDownloader(m)}
                        title="用系统 BT 下载器打开（不经过浏览器）"
                        className="shrink-0 rounded border border-cyber-border-subtle px-1 text-[10px] font-mono text-cyber-text-secondary hover:border-cyber-neon-cyan hover:text-cyber-neon-cyan"
                      >
                        下载
                      </button>
                      <button
                        type="button"
                        onClick={() => copyMagnet(m)}
                        title="复制磁力链接"
                        className={`shrink-0 rounded border px-1 text-[10px] font-mono ${
                          copied === m
                            ? 'border-cyber-neon-green/40 bg-cyber-neon-green/10 text-cyber-neon-green'
                            : 'border-cyber-border-subtle text-cyber-text-secondary hover:border-cyber-neon-cyan hover:text-cyber-neon-cyan'
                        }`}
                      >
                        {copied === m ? '已复制' : '复制'}
                      </button>
                    </div>
                  ))}
                </div>
                {Object.keys(dlMsg).length > 0 && (
                  <div className="mt-1 space-y-0.5">
                    {Object.entries(dlMsg).map(([k, v]) => (
                      <div key={k} className="break-all font-mono text-[10px] text-cyber-neon-green">
                        {v}
                      </div>
                    ))}
                  </div>
                )}
              </section>
            )}

            <section>
              <div className="mb-1 text-[11px] font-mono text-cyber-text-muted">来源信息</div>
              <dl className="space-y-1 text-[11px] font-mono">
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">发贴人</dt>
                  <dd className="min-w-0 flex-1 break-words text-cyber-text-secondary">{d.author || '-'}</dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">栏目分组</dt>
                  <dd className="min-w-0 flex-1 break-words text-cyber-text-secondary">
                    {d.cate_name || '-'}（cate {d.cate_id ?? 0}）
                  </dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">原始分类</dt>
                  <dd className="min-w-0 flex-1 break-words text-cyber-text-secondary">
                    {d.category_name || '-'}（fid {d.category_fid}）
                  </dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">来源 URL</dt>
                  <dd className="min-w-0 flex-1 break-all text-cyber-neon-cyan">{d.source_url || '-'}</dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">发帖时间</dt>
                  <dd className="min-w-0 flex-1 text-cyber-text-secondary">{fmtTime(d.published_at)}</dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">抓取时间</dt>
                  <dd className="min-w-0 flex-1 text-cyber-text-secondary">{fmtTime(d.crawled_at)}</dd>
                </div>
                <div className="flex gap-2">
                  <dt className="w-20 shrink-0 text-cyber-text-muted">计数</dt>
                  <dd className="min-w-0 flex-1 text-cyber-text-secondary">
                    回复 {d.reply_count ?? 0} · 赞 {d.like_count ?? 0} · 图片 {d.image_urls?.length ?? 0}
                  </dd>
                </div>
              </dl>
            </section>
          </div>
        )}
      </div>
    </div>
  )
}

export function T66yCdpView() {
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
  const [selectedId, setSelectedId] = useState<number | null>(null)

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
        size: 20,
      })).data,
  })

  const deleteM = useMutation({
    mutationFn: async (id: number) => (await t66yCdpApi.deleteItem(id)).data,
    onSuccess: () => {
      qc.invalidateQueries({ queryKey: ['t66yCdpItems'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpCateGroups'] })
      qc.invalidateQueries({ queryKey: ['t66yCdpOverview'] })
      setSelectedId(null)
    },
  })

  const crawlM = useMutation({
    mutationFn: async () => (await t66yCdpApi.startCrawl()).data,
    onSuccess: (res) => {
      if (res?.message) toast.info(res.message)
      qc.invalidateQueries({ queryKey: ['t66yCdpCrawlStatus'] })
    },
    onError: (err: any) => {
      const detail = err?.response?.data?.detail || err?.message || '触发抓取失败'
      toast.error(String(detail))
    },
  })

  const running = Boolean(statusQ.data?.running)
  // 抓取结束（running true→false）后刷新列表，避免手动点刷新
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
  const totalPages = Math.max(1, Math.ceil(total / 20))
  const cateGroups = (cateQ.data?.groups ?? []) as T66yCdpCateGroup[]
  const items = itemsQ.data?.items ?? []
  const overview = overviewQ.data as T66yCdpOverview | undefined

  /** 标签候选（从当前页聚合） */
  const tagOptions = useMemo(() => {
    const set = new Set<string>()
    for (const it of items) for (const t of (it.tags || [])) set.add(t)
    return Array.from(set).sort()
  }, [items])

  const filteredTagOptions = useMemo(
    () => tagOptions.filter((t) => !tagKw || t.toLowerCase().includes(tagKw.toLowerCase())),
    [tagOptions, tagKw]
  )

  // 首次加载默认展开第一个分组
  useEffect(() => {
    if (Object.keys(expanded).length > 0) return
    if (cateGroups.length) setExpanded({ [cateGroups[0].cate_id]: true })
  }, [cateGroups, expanded])

  useEffect(() => {
    setPage(1)
  }, [cateId, boardFid, keyword, author, tags, tagMatch, range, sort])

  const refresh = () => {
    qc.invalidateQueries({ queryKey: ['t66yCdpOverview'] })
    qc.invalidateQueries({ queryKey: ['t66yCdpCateGroups'] })
    qc.invalidateQueries({ queryKey: ['t66yCdpItems'] })
  }

  const activeGroup = cateGroups.find((g) => g.cate_id === cateId)

  return (
    <div className="flex h-full min-h-0 flex-col">
      {/* 顶部：标题 + 统计 + 操作 */}
      <div className="flex flex-shrink-0 flex-wrap items-center gap-3 border-b border-cyber-border-subtle px-4 py-2">
        <div className="flex items-center gap-1.5">
          <FolderTree className="h-4 w-4 text-cyber-neon-cyan" />
          <span className="font-mono text-sm font-bold text-cyber-text-primary">草榴社区</span>
          <span className="text-[11px] font-mono text-cyber-text-muted">can.tcp.pp.ua</span>
        </div>
        <div className="flex flex-wrap items-center gap-1.5">
          <Stat label="条目" value={overview?.items ?? 0} tone="text-cyber-neon-cyan" />
          <Stat label="分类" value={overview?.categories ?? 0} />
          <Stat label="最近抓取" value={overview?.last_crawled_at ? fmtTime(overview.last_crawled_at) : '-'} />
        </div>
        <div className="ml-auto flex items-center gap-1.5">
          <button
            type="button"
            onClick={refresh}
            className="inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:bg-cyber-bg-hover"
          >
            <RefreshCw className="h-3.5 w-3.5" /> 刷新
          </button>
          <button
            type="button"
            disabled={running || crawlM.isPending}
            onClick={() => crawlM.mutate()}
            title="触发一次抓取；抓取节奏、全量/增量与分类范围由定时任务配置决定"
            className="inline-flex items-center gap-1 rounded border border-cyber-neon-cyan/40 px-2 py-1 text-[11px] font-mono text-cyber-neon-cyan hover:bg-cyber-neon-cyan/10 disabled:opacity-50"
          >
            <Play className="h-3.5 w-3.5" />
            抓取
          </button>
        </div>
      </div>

      <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col">
        <div className="flex flex-shrink-0 items-center gap-2 px-4 pt-2">
          <TabsList>
            <TabsTrigger value="items">条目（{total}）</TabsTrigger>
            <TabsTrigger value="deleted">已删除</TabsTrigger>
          </TabsList>
        </div>

        {/* ---------------- 条目 ---------------- */}
        <TabsContent value="items" className="flex min-h-0 flex-1 flex-col">
          <div className="flex min-h-0 flex-1">
            {/* 左栏：首页栏目分组（可折叠）+ 组内板块 */}
            <div className="flex w-[232px] flex-shrink-0 flex-col border-r border-cyber-border-subtle bg-cyber-bg-base/30">
              <div className="flex items-center justify-between border-b border-cyber-border-subtle/60 px-3 py-1.5">
                <span className="text-[11px] font-mono text-cyber-text-muted">首页栏目分组</span>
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
              <div className="min-h-0 flex-1 overflow-auto p-1.5">
                {cateGroups.map((g) => {
                  const open = expanded[g.cate_id] !== false
                  return (
                    <div key={g.cate_id} className="mb-1">
                      <div className="flex items-center gap-1">
                        <button
                          type="button"
                          onClick={() => setExpanded((s) => ({ ...s, [g.cate_id]: !open }))}
                          title={open ? '折叠' : '展开'}
                          className="flex h-6 w-5 shrink-0 items-center justify-center rounded border border-cyber-border-subtle text-cyber-text-muted hover:text-cyber-text-primary"
                        >
                          {open ? <ChevronDown className="h-3 w-3" /> : <ChevronRight className="h-3 w-3" />}
                        </button>
                        <button
                          type="button"
                          onClick={() => { setCateId(g.cate_id); setBoardFid(undefined) }}
                          title={`${g.name}（${g.board_count} 个子分区）`}
                          className={`flex min-w-0 flex-1 items-center justify-between gap-1 rounded border px-2 py-1 text-left text-[11px] font-mono ${
                            cateId === g.cate_id
                              ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                              : 'border-cyber-border-subtle text-cyber-text-secondary hover:bg-cyber-bg-hover'
                          }`}
                        >
                          <span className="truncate">{g.name}</span>
                          <span className="shrink-0 text-cyber-text-muted">{g.board_count}</span>
                        </button>
                      </div>
                      {open && (
                        <div className="ml-4 mt-0.5 space-y-0.5">
                          {g.boards.map((b) => (
                            <button
                              key={b.fid}
                              type="button"
                              onClick={() => { setCateId(g.cate_id); setBoardFid(b.fid) }}
                              title={b.name}
                              className={`flex w-full items-center justify-between gap-1 rounded border px-2 py-[3px] text-left text-[10px] font-mono ${
                                boardFid === b.fid
                                  ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                                  : 'border-transparent text-cyber-text-muted hover:bg-cyber-bg-hover hover:text-cyber-text-secondary'
                              }`}
                            >
                              <span className="truncate">{b.name}</span>
                              <span className="shrink-0">{b.item_count}</span>
                            </button>
                          ))}
                        </div>
                      )}
                    </div>
                  )
                })}
                {!cateGroups.length && (
                  <div className="px-2 py-3 text-center text-[11px] font-mono text-cyber-text-muted">
                    暂无分组数据<br />点「抓取」开始采集
                  </div>
                )}
              </div>
            </div>

            {/* 中栏：查询条件 + 列表 */}
            <div className="flex min-w-0 flex-1 flex-col">
              {/* 查询条件（与小红书一致：关键词/标签/发贴人/时间/排序） */}
              <div className="flex flex-shrink-0 flex-wrap items-center gap-2 border-b border-cyber-border-subtle/60 px-4 py-2">
                <div className="relative">
                  <Search className="pointer-events-none absolute left-1.5 top-1/2 h-3 w-3 -translate-y-1/2 text-cyber-text-muted" />
                  <Input
                    value={keyword}
                    onChange={(e) => setKeyword(e.target.value)}
                    placeholder="搜索标题 / 正文 / 摘要"
                    className="h-7 w-52 pl-6 text-[11px]"
                  />
                </div>
                <Input
                  value={author}
                  onChange={(e) => setAuthor(e.target.value)}
                  placeholder="发贴人"
                  className="h-7 w-28 text-[11px]"
                />
                <Input
                  value={tagKw}
                  onChange={(e) => setTagKw(e.target.value)}
                  placeholder="搜索标签"
                  className="h-7 w-24 text-[11px]"
                />
                <select
                  value={range}
                  onChange={(e) => setRange(e.target.value)}
                  className="h-7 rounded border border-cyber-border-subtle bg-cyber-bg-tertiary px-1.5 text-[11px] font-mono text-cyber-text-primary"
                >
                  {RANGE_PRESETS.map((r) => (
                    <option key={r.key} value={r.key}>{r.label}</option>
                  ))}
                </select>
                <select
                  value={sort}
                  onChange={(e) => setSort(e.target.value)}
                  className="h-7 rounded border border-cyber-border-subtle bg-cyber-bg-tertiary px-1.5 text-[11px] font-mono text-cyber-text-primary"
                >
                  <option value="publish">按发布时间</option>
                  <option value="crawled">按抓取时间</option>
                  <option value="reply">按回复数</option>
                  <option value="like">按点赞数</option>
                </select>
                {tags.length > 0 && (
                  <button
                    type="button"
                    onClick={() => setTags([])}
                    title="清空标签选择"
                    className="flex h-7 items-center gap-1 rounded border border-cyber-border-subtle px-1.5 text-[11px] font-mono text-cyber-neon-pink"
                  >
                    标签 {tags.length}
                    <X className="h-3 w-3" />
                  </button>
                )}
                <span className="ml-auto text-[11px] font-mono text-cyber-text-muted">
                  {activeGroup ? activeGroup.name : '全部分组'} · 第 {page} / {totalPages} 页
                </span>
                <button
                  type="button"
                  disabled={page <= 1}
                  onClick={() => setPage((p) => Math.max(1, p - 1))}
                  className="rounded border border-cyber-border-subtle px-2 py-0.5 text-[11px] font-mono text-cyber-text-secondary disabled:opacity-30"
                >
                  上一页
                </button>
                <button
                  type="button"
                  disabled={page >= totalPages}
                  onClick={() => setPage((p) => p + 1)}
                  className="rounded border border-cyber-border-subtle px-2 py-0.5 text-[11px] font-mono text-cyber-text-secondary disabled:opacity-30"
                >
                  下一页
                </button>
              </div>

              {/* 标签多选 + 任一/同时满足 */}
              {filteredTagOptions.length > 0 && (
                <div className="flex flex-shrink-0 items-start gap-2 border-b border-cyber-border-subtle/40 px-4 py-1.5">
                  <div className="flex max-h-24 min-w-0 flex-1 flex-wrap gap-1 overflow-auto">
                    {filteredTagOptions.map((t) => {
                      const checked = tags.includes(t)
                      return (
                        <label
                          key={t}
                          className="flex cursor-pointer items-center gap-1 rounded border border-cyber-border-subtle px-1.5 py-0.5 text-[10px] font-mono hover:bg-cyber-bg-hover"
                        >
                          <Checkbox
                            checked={checked}
                            onCheckedChange={() => {
                              setTags((prev) => checked ? prev.filter((x) => x !== t) : [...prev, t])
                            }}
                          />
                          <span className={checked ? 'text-cyber-neon-pink' : 'text-cyber-text-muted'}>#{t}</span>
                        </label>
                      )
                    })}
                  </div>
                  {tags.length > 1 && (
                    <div className="flex shrink-0 items-center gap-1 rounded border border-cyber-border-subtle p-0.5 text-[10px] font-mono">
                      {([['any', '任一标签'], ['all', '同时满足']] as const).map(([v, label]) => (
                        <button
                          key={v}
                          type="button"
                          onClick={() => setTagMatch(v)}
                          className={`rounded px-1.5 py-0.5 transition-colors ${
                            tagMatch === v
                              ? 'bg-cyber-neon-cyan/20 text-cyber-neon-cyan'
                              : 'text-cyber-text-muted hover:text-cyber-text-primary'
                          }`}
                        >
                          {label}
                        </button>
                      ))}
                    </div>
                  )}
                </div>
              )}

              {/* 列表 */}
              <div className="min-h-0 flex-1 overflow-auto">
                {itemsQ.isLoading ? (
                  <div className="py-8 text-center text-xs font-mono text-cyber-text-muted">加载中…</div>
                ) : itemsQ.isError ? (
                  <div className="py-8 text-center text-xs font-mono text-rose-300">加载失败</div>
                ) : !items.length ? (
                  <div className="py-8 text-center text-xs font-mono text-cyber-text-muted">
                    暂无数据 —— 点右上角「抓取」开始采集
                  </div>
                ) : (
                  <table className="w-full table-fixed text-left text-[11px] font-mono">
                    <thead className="sticky top-0 bg-cyber-bg-base/95 text-cyber-text-muted">
                      <tr className="border-b border-cyber-border-subtle">
                        <th className="w-[92px] px-3 py-1.5 font-normal">标识</th>
                        <th className="px-3 py-1.5 font-normal">标题 / 发贴人</th>
                        <th className="w-[112px] px-3 py-1.5 font-normal">原始分类</th>
                        <th className="w-[124px] px-3 py-1.5 font-normal">发帖时间</th>
                        <th className="w-[124px] px-3 py-1.5 font-normal">抓取时间</th>
                        <th className="w-[46px] px-3 py-1.5 text-right font-normal">回复</th>
                        <th className="w-[40px] px-2 py-1.5 text-center font-normal">操作</th>
                      </tr>
                    </thead>
                    <tbody>
                      {items.map((it) => (
                        <tr
                          key={it.id}
                          onClick={() => setSelectedId(it.id)}
                          className={`cursor-pointer border-b border-cyber-border-subtle/40 ${
                            selectedId === it.id ? 'bg-cyber-neon-cyan/10' : 'hover:bg-cyber-bg-hover'
                          }`}
                        >
                          <td className="px-3 py-1.5 text-cyber-neon-cyan">{it.item_key}</td>
                          <td className="truncate px-3 py-1.5 text-cyber-text-primary" title={it.title || ''}>
                            {it.title || '(无标题)'}
                            {it.author && (
                              <span className="ml-2 text-cyber-text-muted">{it.author}</span>
                            )}
                          </td>
                          <td className="truncate px-3 py-1.5 text-cyber-text-secondary" title={it.category_name || ''}>
                            {it.category_name || '-'}
                          </td>
                          <td className="px-3 py-1.5 text-cyber-text-secondary">{fmtTime(it.published_at)}</td>
                          <td className="px-3 py-1.5 text-cyber-text-secondary">{fmtTime(it.crawled_at)}</td>
                          <td className="px-3 py-1.5 text-right text-cyber-text-secondary">{it.reply_count ?? 0}</td>
                          <td className="px-2 py-1.5 text-center">
                            <button
                              type="button"
                              title="删除该帖子（删除后不再抓取）"
                              onClick={(e) => {
                                e.stopPropagation()
                                if (deleteM.isPending) return
                                deleteM.mutate(it.id)
                              }}
                              className="rounded p-1 text-cyber-text-muted hover:bg-rose-500/15 hover:text-rose-300"
                            >
                              <Trash2 className="h-3.5 w-3.5" />
                            </button>
                          </td>
                        </tr>
                      ))}
                    </tbody>
                  </table>
                )}
              </div>
            </div>

            {/* 右栏：详情 */}
            {selectedId !== null && (
              <ItemDetailPanel id={selectedId} onClose={() => setSelectedId(null)} />
            )}
          </div>
        </TabsContent>

        {/* ---------------- 已删除 ---------------- */}
        <TabsContent value="deleted" className="min-h-0 flex-1 overflow-auto p-4">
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
    return <div className="py-8 text-center text-xs font-mono text-cyber-text-muted">加载中…</div>
  }
  if (!rows.length) {
    return (
      <div className="py-8 text-center text-xs font-mono text-cyber-text-muted">
        暂无已删除的帖子（在「条目」页点删除按钮会加到这里）
      </div>
    )
  }
  return (
    <table className="w-full text-left text-[11px] font-mono">
      <thead className="text-cyber-text-muted">
        <tr className="border-b border-cyber-border-subtle">
          <th className="px-3 py-1.5 font-normal">标识</th>
          <th className="px-3 py-1.5 font-normal">标题</th>
          <th className="w-[150px] px-3 py-1.5 font-normal">删除时间</th>
          <th className="w-[110px] px-3 py-1.5 font-normal">来源</th>
        </tr>
      </thead>
      <tbody>
        {rows.map((r) => (
          <tr key={r.item_key} className="border-b border-cyber-border-subtle/40">
            <td className="px-3 py-1.5 text-cyber-neon-cyan">{r.item_key}</td>
            <td className="truncate px-3 py-1.5 text-cyber-text-primary" title={r.title || ''}>
              {r.title || '(无标题)'}
            </td>
            <td className="px-3 py-1.5 text-cyber-text-secondary">{fmtTime(r.deleted_at)}</td>
            <td className="px-3 py-1.5">
              {r.source_url && (
                <a href={r.source_url} target="_blank" rel="noreferrer"
                  className="text-cyber-neon-cyan hover:underline">打开</a>
              )}
            </td>
          </tr>
        ))}
      </tbody>
    </table>
  )
}
