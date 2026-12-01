import { useEffect, useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Download, ExternalLink, Image as ImageIcon, Link2, Loader2, Magnet, Play, RefreshCw,
  ScrollText, ShieldCheck, X,
} from 'lucide-react'
import { t66yApi } from '@/lib/api'
import type { T66yImage, T66yLogRow, T66yThreadDetail } from '@/types/t66y'
import { Tabs, TabsContent, TabsList, TabsTrigger } from '@/components/ui/tabs'
import { Input } from '@/components/ui/input'

/** 草榴社區（PHPWind 论坛）增量爬虫 —— 数据总览 / 帖子列表 / 断点 / 日志 */

const IMG_STATUS_META: Record<string, { label: string; cls: string }> = {
  ok: { label: '已下载', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
  pending: { label: '待下载', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/30' },
  pending_proxy: { label: '待代理下载', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/30' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/30' },
  skipped: { label: '超限未下载', cls: 'bg-slate-500/15 text-slate-300 border-slate-500/30' },
}

const LOG_LEVEL_META: Record<string, string> = {
  info: 'text-cyber-text-secondary',
  warning: 'text-amber-300',
  error: 'text-rose-300',
  success: 'text-emerald-300',
  debug: 'text-cyber-text-muted',
}

const EVENT_LABEL: Record<string, string> = {
  thread: '抓取成功',
  fetch_failed: '请求失败',
  parse_failed: '解析失败',
  duplicate: '重复帖子',
  skipped: '已跳过',
  retry: '重试',
  image_failed: '图片失败',
  checkpoint: '断点',
}

const LOG_EVENT_FILTERS = [
  { key: '', label: '全部' },
  { key: 'fetch_failed', label: '失败' },
  { key: 'parse_failed', label: '解析失败' },
  { key: 'duplicate', label: '重复' },
  { key: 'skipped', label: '跳过' },
  { key: 'image_failed', label: '图片' },
]

function Stat({ label, value, tone }: { label: string; value: number | string; tone?: string }) {
  return (
    <div className="flex items-baseline gap-1 rounded border border-cyber-border-subtle bg-cyber-bg-base/60 px-2 py-1">
      <span className="text-[11px] font-mono text-cyber-text-muted">{label}</span>
      <span className={`text-xs font-mono font-semibold ${tone || 'text-cyber-text-primary'}`}>{value}</span>
    </div>
  )
}

function ImageStatusBadge({ status }: { status: string }) {
  const meta = IMG_STATUS_META[status] || { label: status, cls: 'bg-slate-500/15 text-slate-300' }
  return (
    <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-mono ${meta.cls}`}>
      {meta.label}
    </span>
  )
}

function ThreadDetailPanel({ tid, onClose }: { tid: number; onClose: () => void }) {
  const q = useQuery({
    queryKey: ['t66yThread', tid],
    queryFn: async () => (await t66yApi.thread(tid)).data,
  })
  const d = q.data as T66yThreadDetail | undefined

  return (
    <div className="flex w-[520px] flex-shrink-0 flex-col border-l border-cyber-border-subtle bg-cyber-bg-base/40">
      <div className="flex items-start gap-2 border-b border-cyber-border-subtle px-3 py-2">
        <div className="min-w-0 flex-1">
          <div className="truncate text-xs font-semibold text-cyber-text-primary" title={d?.title || ''}>
            {q.isLoading ? '读取中…' : (d?.title || `帖子 ${tid}`)}
          </div>
          <div className="mt-0.5 flex flex-wrap items-center gap-2 text-[11px] font-mono text-cyber-text-muted">
            {d && (
              <>
                <span>tid {d.tid}</span>
                <span>{d.publish_time || '-'}</span>
                <span className="text-cyber-neon-cyan">赞 {d.like_count ?? 0}</span>
                <span className="text-cyber-neon-orange">推荐 {d.recommend_count ?? 0}</span>
                <span>评论 {d.fetched_reply_count ?? 0}/{d.reply_count ?? 0}</span>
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
            {/* 正文 */}
            <section>
              <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                <ScrollText className="h-3.5 w-3.5" /> 正文
              </div>
              <pre className="max-h-56 overflow-auto whitespace-pre-wrap break-words rounded border border-cyber-border-subtle bg-cyber-bg-base/70 p-2 text-[11px] leading-relaxed text-cyber-text-secondary">
                {d.content_text || '(空)'}
              </pre>
            </section>

            {/* 磁力链接 */}
            <section>
              <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                <Magnet className="h-3.5 w-3.5" /> 磁力链接（{(d.magnet_links || []).length}）
              </div>
              {(d.magnet_links || []).length === 0 ? (
                <div className="text-[11px] font-mono text-cyber-text-muted">无</div>
              ) : (
                <div className="space-y-1">
                  {(d.magnet_links || []).map((m) => (
                    <a
                      key={m}
                      href={m}
                      className="block truncate rounded border border-cyber-border-subtle bg-cyber-bg-base/70 px-2 py-1 font-mono text-[11px] text-cyber-neon-cyan hover:underline"
                      title={m}
                    >
                      {m}
                    </a>
                  ))}
                </div>
              )}
            </section>

            {/* 图片 */}
            <section>
              <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                <ImageIcon className="h-3.5 w-3.5" /> 图片（{(d.images || []).length}）
              </div>
              {(d.images || []).length === 0 ? (
                <div className="text-[11px] font-mono text-cyber-text-muted">无</div>
              ) : (
                <div className="space-y-1">
                  {(d.images || []).map((img: T66yImage) => (
                    <div
                      key={img.id}
                      className="flex items-center gap-2 rounded border border-cyber-border-subtle bg-cyber-bg-base/70 px-2 py-1"
                    >
                      <ImageStatusBadge status={img.status} />
                      <a
                        href={img.url}
                        target="_blank"
                        rel="noreferrer"
                        className="min-w-0 flex-1 truncate font-mono text-[11px] text-cyber-text-secondary hover:text-cyber-neon-cyan"
                        title={img.url}
                      >
                        {img.url}
                      </a>
                      {img.error && (
                        <span className="max-w-[180px] truncate text-[10px] font-mono text-rose-300/80" title={img.error}>
                          {img.error}
                        </span>
                      )}
                    </div>
                  ))}
                </div>
              )}
            </section>

            {/* 评论列表 */}
            <section>
              <div className="mb-1 flex items-center gap-1 text-[11px] font-mono text-cyber-text-muted">
                <Link2 className="h-3.5 w-3.5" /> 评论列表（{(d.comments || []).length}）
              </div>
              <div className="space-y-1">
                {(d.comments || []).map((c) => (
                  <div
                    key={c.pid}
                    className="rounded border border-cyber-border-subtle bg-cyber-bg-base/70 px-2 py-1"
                  >
                    <div className="flex items-center gap-2 text-[11px] font-mono text-cyber-text-muted">
                      <span className="text-cyber-neon-cyan">#{c.floor}</span>
                      <span className="text-cyber-text-secondary">{c.author || '匿名'}</span>
                      <span>{c.publish_time || ''}</span>
                      <span className="ml-auto">赞 {c.like_count ?? 0}</span>
                    </div>
                    <div className="mt-0.5 whitespace-pre-wrap break-words text-[11px] leading-relaxed text-cyber-text-secondary">
                      {c.content_text}
                    </div>
                  </div>
                ))}
              </div>
            </section>
          </div>
        )}
      </div>
    </div>
  )
}

function LogRow({ row }: { row: T66yLogRow }) {
  const tone = LOG_LEVEL_META[row.level] || 'text-cyber-text-secondary'
  return (
    <div className="border-b border-cyber-border-subtle/50 px-3 py-1.5 text-[11px] font-mono last:border-0">
      <div className="flex flex-wrap items-center gap-2">
        <span className="text-cyber-text-muted">{(row.created_at || '').slice(5, 19)}</span>
        <span className={`rounded border border-cyber-border-subtle px-1 ${tone}`}>
          {EVENT_LABEL[row.event] || row.event}
        </span>
        {row.reason && <span className="text-cyber-neon-orange">{row.reason}</span>}
        {row.tid ? <span className="text-cyber-text-muted">tid {row.tid}</span> : null}
        {row.board_fid ? <span className="text-cyber-text-muted">板块 {row.board_fid}</span> : null}
      </div>
      <div className="mt-0.5 whitespace-pre-wrap break-words text-cyber-text-secondary">{row.message}</div>
    </div>
  )
}

export function T66yView() {
  const qc = useQueryClient()
  const [tab, setTab] = useState('threads')
  const [boardFid, setBoardFid] = useState<number | undefined>(undefined)
  const [keyword, setKeyword] = useState('')
  const [page, setPage] = useState(1)
  const [logEvent, setLogEvent] = useState('')
  const [openTid, setOpenTid] = useState<number | null>(null)

  const overviewQ = useQuery({
    queryKey: ['t66yOverview'],
    queryFn: async () => (await t66yApi.overview()).data,
    refetchInterval: 10000,
  })
  const boardsQ = useQuery({
    queryKey: ['t66yBoards'],
    queryFn: async () => (await t66yApi.boards()).data,
  })
  const threadsQ = useQuery({
    queryKey: ['t66yThreads', boardFid, keyword, page],
    queryFn: async () => (await t66yApi.threads({
      board_fid: boardFid, keyword: keyword || undefined, page, size: 20,
    })).data,
  })
  const ckQ = useQuery({
    queryKey: ['t66yCheckpoints'],
    queryFn: async () => (await t66yApi.checkpoints()).data,
    refetchInterval: 10000,
  })
  const logsQ = useQuery({
    queryKey: ['t66yLogs', logEvent],
    queryFn: async () => (await t66yApi.logs({ event: logEvent || undefined, limit: 200 })).data,
    refetchInterval: 5000,
  })
  const statusQ = useQuery({
    queryKey: ['t66yCrawlStatus'],
    queryFn: async () => (await t66yApi.crawlStatus()).data,
    refetchInterval: 5000,
  })

  const crawlM = useMutation({
    mutationFn: () => t66yApi.startCrawl({ boards: boardFid ? String(boardFid) : undefined }),
    onSettled: () => {
      qc.invalidateQueries({ queryKey: ['t66yCrawlStatus'] })
      qc.invalidateQueries({ queryKey: ['t66yOverview'] })
    },
  })

  /** 导出完整结构化记录（含评论、断点、日志） */
  const exportM = useMutation({
    mutationFn: async () => (await t66yApi.exportRecords()).data,
    onSuccess: (payload) => {
      const blob = new Blob([JSON.stringify(payload, null, 2)], { type: 'application/json' })
      const url = URL.createObjectURL(blob)
      const a = document.createElement('a')
      a.href = url
      a.download = `t66y_records_${new Date().toISOString().slice(0, 19).replace(/[:T]/g, '')}.json`
      document.body.appendChild(a)
      a.click()
      document.body.removeChild(a)
      URL.revokeObjectURL(url)
    },
  })

  const stats = overviewQ.data
  const boards = boardsQ.data?.boards || []
  const threads = threadsQ.data?.items || []
  const total = threadsQ.data?.total || 0
  const running = statusQ.data?.running ?? false

  useEffect(() => {
    if (running) {
      const t = setInterval(() => {
        qc.invalidateQueries({ queryKey: ['t66yOverview'] })
        qc.invalidateQueries({ queryKey: ['t66yThreads'] })
        qc.invalidateQueries({ queryKey: ['t66yLogs'] })
        qc.invalidateQueries({ queryKey: ['t66yCheckpoints'] })
      }, 8000)
      return () => clearInterval(t)
    }
  }, [running, qc])

  const boardName = useMemo(() => {
    if (!boardFid) return '全部板块'
    return boards.find((b) => b.fid === boardFid)?.name || `板块 ${boardFid}`
  }, [boardFid, boards])

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-cyber-border-subtle bg-cyber-bg-panel">
      {/* 顶部：概览 + 操作 */}
      <div className="flex flex-shrink-0 flex-wrap items-center gap-2 border-b border-cyber-border-subtle px-4 py-2.5">
        <ShieldCheck className="h-4 w-4 text-cyber-neon-cyan" />
        <h2 className="text-sm font-semibold text-cyber-text-primary">草榴社区 · 增量爬虫</h2>
        <span className="text-[11px] font-mono text-cyber-text-muted">
          can.tcp.pp.ua ｜ 断点：发帖时间 + 帖子唯一标识
        </span>

        <div className="ml-auto flex flex-wrap items-center gap-1.5">
          <Stat label="板块" value={stats?.boards ?? '-'} />
          <Stat label="帖子" value={stats?.threads ?? '-'} />
          <Stat label="评论" value={stats?.comments ?? '-'} />
          <Stat label="磁力帖" value={stats?.threads_with_magnet ?? '-'} tone="text-cyber-neon-cyan" />
          <Stat
            label="图片"
            value={`${stats?.images_downloaded ?? 0}/${stats?.images ?? 0}`}
            tone="text-cyber-neon-green"
          />
          <Stat
            label="待代理"
            value={stats?.images_pending_proxy ?? 0}
            tone="text-cyber-neon-orange"
          />
        </div>

        <div className="flex items-center gap-1">
          <button
            type="button"
            onClick={() => {
              qc.invalidateQueries({ queryKey: ['t66yOverview'] })
              qc.invalidateQueries({ queryKey: ['t66yThreads'] })
              qc.invalidateQueries({ queryKey: ['t66yLogs'] })
              qc.invalidateQueries({ queryKey: ['t66yCheckpoints'] })
            }}
            className="inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:bg-cyber-bg-hover"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${overviewQ.isFetching ? 'animate-spin' : ''}`} /> 刷新
          </button>
          <button
            type="button"
            disabled={exportM.isPending}
            onClick={() => exportM.mutate()}
            title="导出完整结构化记录（JSON）"
            className="inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:bg-cyber-bg-hover disabled:opacity-50"
          >
            {exportM.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Download className="h-3.5 w-3.5" />
            )}
            导出
          </button>
          <button
            type="button"
            disabled={running || crawlM.isPending}
            onClick={() => crawlM.mutate()}
            title="按断点做增量抓取：只追加断点之后的新帖"
            className="inline-flex items-center gap-1 rounded border border-cyber-neon-cyan/40 px-2 py-1 text-[11px] font-mono text-cyber-neon-cyan hover:bg-cyber-neon-cyan/10 disabled:opacity-50"
          >
            {running || crawlM.isPending ? (
              <Loader2 className="h-3.5 w-3.5 animate-spin" />
            ) : (
              <Play className="h-3.5 w-3.5" />
            )}
            {running ? '抓取中…' : '立即增量抓取'}
          </button>
        </div>
      </div>

      {/* 板块筛选 */}
      <div className="flex flex-shrink-0 items-center gap-1 overflow-x-auto border-b border-cyber-border-subtle/60 px-4 py-1.5">
        <button
          type="button"
          onClick={() => { setBoardFid(undefined); setPage(1) }}
          className={`flex-shrink-0 rounded border px-2 py-[3px] text-[11px] font-mono ${
            boardFid === undefined
              ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
              : 'border-cyber-border-subtle text-cyber-text-secondary hover:bg-cyber-bg-hover'
          }`}
        >
          全部板块
        </button>
        {boards.map((b) => (
          <button
            key={b.fid}
            type="button"
            onClick={() => { setBoardFid(b.fid); setPage(1) }}
            title={b.description || ''}
            className={`flex-shrink-0 rounded border px-2 py-[3px] text-[11px] font-mono ${
              boardFid === b.fid
                ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                : 'border-cyber-border-subtle text-cyber-text-secondary hover:bg-cyber-bg-hover'
            }`}
          >
            {b.name}
            {b.crawled_threads ? (
              <span className="ml-1 text-cyber-text-muted">({b.crawled_threads})</span>
            ) : null}
          </button>
        ))}
      </div>

      <Tabs value={tab} onValueChange={setTab} className="flex min-h-0 flex-1 flex-col">
        <div className="flex-shrink-0 px-4 pt-2">
          <TabsList>
            <TabsTrigger value="threads">帖子（{total}）</TabsTrigger>
            <TabsTrigger value="checkpoints">增量断点</TabsTrigger>
            <TabsTrigger value="logs">抓取日志</TabsTrigger>
          </TabsList>
        </div>

        {/* ---------------- 帖子列表 ---------------- */}
        <TabsContent value="threads" className="flex min-h-0 flex-1 flex-col">
          <div className="flex min-h-0 flex-1">
            <div className="flex min-w-0 flex-1 flex-col">
              <div className="flex flex-shrink-0 items-center gap-2 border-b border-cyber-border-subtle/60 px-4 py-1.5">
                <span className="text-[11px] font-mono text-cyber-text-muted">{boardName}</span>
                <Input
                  value={keyword}
                  onChange={(e) => { setKeyword(e.target.value); setPage(1) }}
                  placeholder="搜索标题 / 作者 / 正文"
                  className="h-7 max-w-64 text-[11px]"
                />
                <span className="ml-auto text-[11px] font-mono text-cyber-text-muted">
                  第 {page} / {Math.max(1, Math.ceil(total / 20))} 页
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
                  disabled={page >= Math.ceil(total / 20)}
                  onClick={() => setPage((p) => p + 1)}
                  className="rounded border border-cyber-border-subtle px-2 py-0.5 text-[11px] font-mono text-cyber-text-secondary disabled:opacity-30"
                >
                  下一页
                </button>
              </div>

              <div className="flex-shrink-0 items-center gap-3 border-b border-cyber-border-subtle/60 bg-cyber-bg-base/40 px-4 py-1.5 text-[11px] font-mono text-cyber-text-muted">
                <span className="w-20">TID</span>
                <span className="w-36">发帖时间</span>
                <span className="w-10 text-right">赞</span>
                <span className="w-10 text-right">推荐</span>
                <span className="w-14 text-right">评论</span>
                <span className="w-12 text-right">磁力</span>
                <span className="w-12 text-right">图片</span>
                <span className="flex-1">标题 / 作者</span>
              </div>

              <div className="min-h-0 flex-1 overflow-auto">
                {threadsQ.isLoading ? (
                  <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">读取中…</div>
                ) : threads.length === 0 ? (
                  <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">
                    还没有数据，点右上角「立即增量抓取」开始抓取
                  </div>
                ) : (
                  threads.map((t) => (
                    <button
                      key={t.tid}
                      type="button"
                      onClick={() => setOpenTid(t.tid)}
                      className={`flex w-full items-center gap-3 border-b border-cyber-border-subtle/50 px-4 py-1.5 text-left text-[11px] font-mono hover:bg-cyber-bg-hover/40 ${
                        openTid === t.tid ? 'bg-cyber-neon-cyan/5' : ''
                      }`}
                    >
                      <span className="w-20 text-cyber-neon-cyan">{t.tid}</span>
                      <span className="w-36 text-cyber-text-secondary">{t.publish_time || '-'}</span>
                      <span className="w-10 text-right text-cyber-text-primary">{t.like_count ?? 0}</span>
                      <span className="w-10 text-right text-cyber-text-primary">{t.recommend_count ?? 0}</span>
                      <span className="w-14 text-right text-cyber-text-secondary">
                        {t.fetched_reply_count ?? 0}/{t.reply_count ?? 0}
                      </span>
                      <span className="w-12 text-right text-cyber-neon-cyan">{t.magnet_count ?? 0}</span>
                      <span className="w-12 text-right text-cyber-neon-orange">{t.image_count ?? 0}</span>
                      <span className="min-w-0 flex-1 truncate text-cyber-text-primary" title={t.title || ''}>
                        {t.title || '(无标题)'}
                        <span className="ml-2 text-cyber-text-muted">{t.author}</span>
                      </span>
                    </button>
                  ))
                )}
              </div>
            </div>

            {openTid != null && (
              <ThreadDetailPanel tid={openTid} onClose={() => setOpenTid(null)} />
            )}
          </div>
        </TabsContent>

        {/* ---------------- 增量断点 ---------------- */}
        <TabsContent value="checkpoints" className="min-h-0 flex-1 overflow-auto">
          <div className="px-4 py-2">
            <div className="mb-2 flex items-center gap-1.5 text-[11px] font-mono text-cyber-text-muted">
              <ShieldCheck className="h-3.5 w-3.5" />
              每轮只追加「发帖时间 + 帖子唯一标识」大于断点的帖子；老帖记跳过原因，失败帖下一轮自动补抓
            </div>
            {(ckQ.data?.checkpoints || []).length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">暂无断点</div>
            ) : (
              (ckQ.data?.checkpoints || []).map((c) => (
                <div
                  key={c.board_fid}
                  className="mb-2 rounded border border-cyber-border-subtle bg-cyber-bg-base/50 p-3 text-[11px] font-mono"
                >
                  <div className="flex flex-wrap items-center gap-3">
                    <span className="text-cyber-neon-cyan">fid {c.board_fid}</span>
                    <span className="text-cyber-text-primary">{c.board_name || ''}</span>
                    <span className="text-cyber-text-muted">
                      断点发帖时间：{c.last_publish_time || '-'}
                    </span>
                    <span className="text-cyber-text-muted">断点 tid：{c.last_tid ?? '-'}</span>
                    <span className="ml-auto text-cyber-text-muted">
                      累计 {c.thread_count ?? 0} 帖 / {c.comment_count ?? 0} 评论 / {c.image_count ?? 0} 图
                    </span>
                  </div>
                  <div className="mt-1 text-cyber-text-muted">
                    扫描位置（最后回复时间 {c.scan_last_post_ts ?? '-'} / tid {c.scan_tid ?? '-'}）
                    {c.last_run_at ? ` · 上次运行 ${c.last_run_at.replace('T', ' ').slice(0, 19)}` : ''}
                  </div>
                  {c.last_error && (
                    <div className="mt-1 text-rose-300">上次错误：{c.last_error}</div>
                  )}
                </div>
              ))
            )}
          </div>
        </TabsContent>

        {/* ---------------- 抓取日志 ---------------- */}
        <TabsContent value="logs" className="flex min-h-0 flex-1 flex-col">
          <div className="flex flex-shrink-0 items-center gap-1 border-b border-cyber-border-subtle/60 px-4 py-1.5">
            {LOG_EVENT_FILTERS.map((f) => (
              <button
                key={f.key || 'all'}
                type="button"
                onClick={() => setLogEvent(f.key)}
                className={`rounded border px-2 py-0.5 text-[11px] font-mono ${
                  logEvent === f.key
                    ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                    : 'border-cyber-border-subtle text-cyber-text-secondary hover:bg-cyber-bg-hover'
                }`}
              >
                {f.label}
                {f.key && stats?.log_counts?.[f.key] ? (
                  <span className="ml-1 text-cyber-text-muted">{stats.log_counts[f.key]}</span>
                ) : null}
              </button>
            ))}
            <span className="ml-auto text-[11px] font-mono text-cyber-text-muted">
              失败原因 / 重复帖子 / 跳过原因
            </span>
          </div>
          <div className="min-h-0 flex-1 overflow-auto">
            {logsQ.isLoading ? (
              <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">读取中…</div>
            ) : (logsQ.data?.logs || []).length === 0 ? (
              <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">暂无日志</div>
            ) : (
              (logsQ.data?.logs || []).map((row) => <LogRow key={row.id} row={row} />)
            )}
          </div>
        </TabsContent>
      </Tabs>
    </div>
  )
}
