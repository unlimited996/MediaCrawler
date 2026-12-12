import { useMemo, useState } from 'react'
import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import {
  Ban, ChevronDown, ChevronRight, Film, Loader2, Play, RefreshCw, RotateCcw,
  Terminal, Wifi,
} from 'lucide-react'
import { toast } from 'sonner'
import { videoApi, type VideoAssetRow } from '@/lib/api'
import { formatBytes } from '@/lib/format'
import { Checkbox } from '@/components/ui/checkbox'

/**
 * 视频备份列表：状态 / 所属帖子 / 耗时 / 过程日志 / 终止。
 *
 * 两种来源：
 *   * 抓取时自动登记的视频（草榴正文视频）落在 **deferred（待备份）** ——
 *     只进列表、不自动下载，避免一次抓取就把带宽和桶打满；
 *   * 用户在详情页点「转储到 S3」的直接进 pending。
 *
 * 因此列表支持**勾选后一键开始备份**（POST /videos/start），不需要再跳回
 * 帖子点一次。每行还会显示所属帖子标题，点标题可跳回原帖。
 */

type Filter = '' | 'deferred' | 'pending' | 'uploading' | 'uploaded' | 'failed' | 'cancelled'

const STATUS_META: Record<string, { label: string; cls: string }> = {
  deferred: { label: '待备份', cls: 'bg-slate-500/15 text-slate-300 border-slate-500/30' },
  pending: { label: '排队中', cls: 'bg-amber-500/15 text-amber-300 border-amber-500/30' },
  uploading: { label: '处理中', cls: 'bg-cyan-500/15 text-cyan-300 border-cyan-500/30' },
  uploaded: { label: '已完成', cls: 'bg-emerald-500/15 text-emerald-300 border-emerald-500/30' },
  failed: { label: '失败', cls: 'bg-rose-500/15 text-rose-300 border-rose-500/30' },
  cancelled: { label: '已终止', cls: 'bg-slate-500/15 text-slate-400 border-slate-500/30' },
}

const FILTERS: { key: Filter; label: string }[] = [
  { key: '', label: '全部' },
  { key: 'deferred', label: '待备份' },
  { key: 'pending', label: '排队中' },
  { key: 'uploading', label: '处理中' },
  { key: 'uploaded', label: '已完成' },
  { key: 'failed', label: '失败' },
  { key: 'cancelled', label: '已终止' },
]

/** 可以「开始备份」的状态：还没跑过 / 跑失败 / 被终止过 */
const STARTABLE = new Set(['deferred', 'failed', 'cancelled'])

function fmtDuration(sec?: number | null): string {
  if (sec == null || !Number.isFinite(sec)) return '-'
  const s = Math.max(0, Math.round(sec))
  if (s < 60) return `${s}s`
  const m = Math.floor(s / 60)
  const r = s % 60
  return r ? `${m}m${r}s` : `${m}m`
}

function StatusBadge({ status }: { status: string }) {
  const meta = STATUS_META[status] || { label: status, cls: 'bg-slate-500/15 text-slate-300' }
  return (
    <span className={`inline-flex items-center rounded border px-1.5 py-0.5 text-[11px] font-mono ${meta.cls}`}>
      {meta.label}
    </span>
  )
}

function LogPanel({ id }: { id: number }) {
  const q = useQuery({
    queryKey: ['videoLogs', id],
    queryFn: async () => (await videoApi.logs(id, 300)).data.items,
    refetchInterval: 3000,
  })
  return (
    <div className="border-t border-cyber-border-subtle bg-cyber-bg-base/60 px-4 py-2">
      <div className="mb-1 flex items-center gap-1.5 text-[11px] font-mono text-cyber-text-muted">
        <Terminal className="h-3.5 w-3.5" /> 过程日志
      </div>
      <div className="max-h-56 overflow-auto rounded border border-cyber-border-subtle bg-cyber-bg-base/70 p-2 text-[11px] font-mono leading-relaxed">
        {q.isLoading ? (
          <div className="text-cyber-text-muted">读取中…</div>
        ) : (q.data || []).length === 0 ? (
          <div className="text-cyber-text-muted">暂无日志（任务尚未开始或日志已被清理）</div>
        ) : (
          (q.data || []).map((e, i) => (
            <div key={i} className="whitespace-pre-wrap break-all">
              <span className="text-cyber-text-muted">{e.at}</span>{' '}
              <span className="text-cyber-text-secondary">{e.msg}</span>
            </div>
          ))
        )}
      </div>
    </div>
  )
}

/** 所属帖子标题：点击跳回原帖（草榴 → #/t66y-cdp/{id}，其它 → #/data/{platform}/story/{id}） */
function ContentTitle({ v }: { v: VideoAssetRow }) {
  const title = v.content_title || ''
  const jump = v.content_jump || ''
  if (!jump) {
    return (
      <span className="truncate text-cyber-text-muted" title={v.content_id}>
        {title || `#${v.content_id}`}
      </span>
    )
  }
  return (
    <button
      type="button"
      onClick={() => { window.location.hash = jump }}
      title={`${title || v.content_id}\n点击打开原帖`}
      className="truncate text-left text-cyber-text-secondary hover:text-cyber-neon-cyan hover:underline"
    >
      {title || `#${v.content_id}`}
    </button>
  )
}

function Row({ v, open, onToggle, checked, onCheck }: {
  v: VideoAssetRow
  open: boolean
  onToggle: () => void
  checked: boolean
  onCheck: (next: boolean) => void
}) {
  const qc = useQueryClient()
  const cancelM = useMutation({
    mutationFn: () => videoApi.cancel(v.id),
    onSettled: () => qc.invalidateQueries({ queryKey: ['videoTasks'] }),
  })
  const retryM = useMutation({
    mutationFn: () => videoApi.retry(v.id),
    onSuccess: (res) => {
      if (res.data?.ok) toast.success('已重新排队')
      else toast.info(res.data?.error || '未重试')
    },
    onError: (e: any) =>
      toast.error(e?.response?.data?.detail || '重试失败'),
    onSettled: () => qc.invalidateQueries({ queryKey: ['videoTasks'] }),
  })
  const canCancel = v.status !== 'uploaded'
  const startable = STARTABLE.has(v.status)

  return (
    <div className="border-b border-cyber-border-subtle/60 last:border-0">
      <div className="flex items-center gap-2 px-3 py-2 text-xs font-mono hover:bg-cyber-bg-hover/40">
        <span className="flex w-4 flex-shrink-0 items-center justify-center">
          {startable ? (
            <Checkbox checked={checked} onCheckedChange={(c) => onCheck(c === true)} />
          ) : (
            <span className="text-cyber-text-muted/30">·</span>
          )}
        </span>
        <button type="button" onClick={onToggle} className="flex-shrink-0 text-cyber-text-muted hover:text-cyber-neon-cyan">
          {open ? <ChevronDown className="h-4 w-4" /> : <ChevronRight className="h-4 w-4" />}
        </button>
        <span className="w-12 flex-shrink-0 text-cyber-text-muted">#{v.id}</span>
        <span className="min-w-0 flex-1">
          <ContentTitle v={v} />
        </span>
        <span className="w-[68px] flex-shrink-0"><StatusBadge status={v.status} /></span>
        <span className="w-20 flex-shrink-0 text-right text-cyber-text-secondary">
          {v.original_size_bytes ? formatBytes(v.original_size_bytes) : '-'}
        </span>
        <span className="w-16 flex-shrink-0 text-right text-cyber-text-muted">{fmtDuration(v.elapsed_sec)}</span>
        <span className="w-14 flex-shrink-0 text-cyber-text-muted">{v.codec_v || '-'}</span>
        <span className="w-56 flex-shrink-0 truncate text-rose-300/90" title={v.last_error || ''}>
          {v.status === 'uploaded' ? (
            <span className="text-cyber-text-muted">{v.object_key || ''}</span>
          ) : (
            <>
              {v.last_error || ''}
              {(v.retry_count ?? 0) > 0 && (
                <span className="ml-2 text-cyber-text-muted">
                  {v.retry_count}/{v.max_retries ?? 3}
                </span>
              )}
              {v.manual_required && (
                <span className="ml-2 rounded border border-rose-500/40 bg-rose-500/10 px-1 py-0.5 text-[10px] text-rose-300">
                  需人工处理
                </span>
              )}
            </>
          )}
        </span>
        {v.status === 'failed' && (
          <button
            type="button"
            disabled={retryM.isPending}
            onClick={() => retryM.mutate()}
            title={v.manual_required
              ? '手动重试（自动重试已用尽）：重新下载并转储'
              : '重试这条转储'}
            className="flex-shrink-0 inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-0.5 text-[11px] text-cyber-neon-cyan hover:bg-cyan-500/10 disabled:opacity-30"
          >
            {retryM.isPending
              ? <Loader2 className="h-3 w-3 animate-spin" />
              : <RotateCcw className="h-3 w-3" />}
            重试
          </button>
        )}
        <button
          type="button"
          disabled={!canCancel || cancelM.isPending}
          onClick={() => cancelM.mutate()}
          title={canCancel ? '终止这条转储' : '已完成'}
          className="flex-shrink-0 inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-0.5 text-[11px] text-rose-300 hover:bg-rose-500/10 disabled:opacity-30"
        >
          {cancelM.isPending ? <Loader2 className="h-3 w-3 animate-spin" /> : <Ban className="h-3 w-3" />}
          终止
        </button>
      </div>
      {open && <LogPanel id={v.id} />}
    </div>
  )
}

export function VideoTasksView() {
  const qc = useQueryClient()
  const [filter, setFilter] = useState<Filter>('')
  const [openId, setOpenId] = useState<number | null>(null)
  // 勾选集合：跨筛选保留，方便「先筛待备份、全选、开始」
  const [selected, setSelected] = useState<Set<number>>(new Set())

  const q = useQuery({
    queryKey: ['videoTasks', filter],
    queryFn: async () => (await videoApi.list({
      status: filter || undefined, page_size: 100,
    })).data,
    refetchInterval: (query) => {
      const items = query.state.data?.items ?? []
      const busy = items.some((v) => v.status === 'pending' || v.status === 'uploading')
      return busy ? 3000 : 15000
    },
  })

  const runM = useMutation({
    mutationFn: () => videoApi.run(10),
    onSettled: () => qc.invalidateQueries({ queryKey: ['videoTasks'] }),
  })
  const cancelAllM = useMutation({
    mutationFn: () => videoApi.cancelAll(),
    onSettled: () => qc.invalidateQueries({ queryKey: ['videoTasks'] }),
  })
  const startM = useMutation({
    mutationFn: (ids: number[]) => videoApi.start(ids),
    onSuccess: (res) => {
      const n = res.data?.started ?? 0
      if (n > 0) toast.success(`已启动 ${n} 条视频备份`)
      else toast.info('所选视频无需启动（可能已在排队或已完成）')
      setSelected(new Set())
      qc.invalidateQueries({ queryKey: ['videoTasks'] })
    },
    onError: (e: any) => toast.error(e?.response?.data?.detail || '启动失败'),
  })

  const items = q.data?.items ?? []
  const busy = items.filter((v) => v.status === 'pending' || v.status === 'uploading').length
  const deferred = items.filter((v) => v.status === 'deferred').length

  /** 当前页可选（能启动）的行 */
  const startableIds = useMemo(
    () => items.filter((v) => STARTABLE.has(v.status)).map((v) => v.id),
    [items])
  const selectedStartable = useMemo(
    () => startableIds.filter((id) => selected.has(id)), [startableIds, selected])
  const allChecked = startableIds.length > 0 && selectedStartable.length === startableIds.length

  const toggleOne = (id: number, next: boolean) => {
    setSelected((prev) => {
      const s = new Set(prev)
      if (next) s.add(id); else s.delete(id)
      return s
    })
  }
  const toggleAll = () => {
    setSelected((prev) => {
      const s = new Set(prev)
      if (allChecked) startableIds.forEach((id) => s.delete(id))
      else startableIds.forEach((id) => s.add(id))
      return s
    })
  }

  // 存储连通性诊断：内网 endpoint 不通时上传会先失败再回退公网（慢）
  const [diag, setDiag] = useState<{ ok: boolean; text: string } | null>(null)
  const diagM = useMutation({
    mutationFn: () => videoApi.diag(),
    onSuccess: (res) => {
      const d = res.data
      const lan = d.probes.find((p) => p.name === 'internal')
      const pub = d.probes.find((p) => p.name === 'public')
      const lanText = lan
        ? `${lan.endpoint} ${lan.ok ? `通 ${lan.ms}ms` : `不通(${lan.ms}ms)`}`
        : '未配置'
      const pubText = pub ? `${pub.ok ? `通 ${pub.ms}ms` : `不通(${pub.ms}ms)`}` : '-'
      setDiag({
        ok: !!(lan && lan.ok),
        text: `内网 ${lanText}　|　公网 ${pubText}`,
      })
    },
    onError: (e: any) => setDiag({ ok: false, text: e?.message || '诊断失败' }),
  })

  return (
    <div className="flex min-h-0 flex-1 flex-col overflow-hidden rounded-lg border border-cyber-border-subtle bg-cyber-bg-panel">
      <div className="flex flex-shrink-0 flex-wrap items-center gap-2 border-b border-cyber-border-subtle px-4 py-3">
        <Film className="h-4 w-4 text-cyber-neon-cyan" />
        <h2 className="text-sm font-semibold text-cyber-text-primary">视频备份列表</h2>
        <span className="text-[11px] font-mono text-cyber-text-muted">
          共 {q.data?.total ?? items.length} 条
          {deferred ? ` · ${deferred} 条待备份` : ''}
          {busy ? ` · ${busy} 条进行中` : ''}
        </span>

        <div className="ml-auto flex flex-wrap items-center gap-1">
          {FILTERS.map((f) => (
            <button
              key={f.key || 'all'}
              type="button"
              onClick={() => setFilter(f.key)}
              className={`rounded border px-2 py-1 text-[11px] font-mono ${
                filter === f.key
                  ? 'border-cyber-neon-cyan/50 bg-cyber-neon-cyan/10 text-cyber-neon-cyan'
                  : 'border-cyber-border-subtle text-cyber-text-secondary hover:bg-cyber-bg-hover'
              }`}
            >
              {f.label}
            </button>
          ))}
          <button
            type="button"
            onClick={() => qc.invalidateQueries({ queryKey: ['videoTasks'] })}
            className="ml-1 inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:bg-cyber-bg-hover"
          >
            <RefreshCw className={`h-3.5 w-3.5 ${q.isFetching ? 'animate-spin' : ''}`} /> 刷新
          </button>
          {/* 勾选后直接开始备份：不必回帖子里再点一次「转储」 */}
          <button
            type="button"
            disabled={selectedStartable.length === 0 || startM.isPending}
            onClick={() => startM.mutate(selectedStartable)}
            title="把勾选的待备份/失败项放行成排队中，并立刻开始下载转储"
            className="inline-flex items-center gap-1 rounded border border-emerald-400/40 px-2 py-1 text-[11px] font-mono text-emerald-300 hover:bg-emerald-500/10 disabled:opacity-40"
          >
            {startM.isPending
              ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
              : <Play className="h-3.5 w-3.5" />}
            开始备份{selectedStartable.length ? `（${selectedStartable.length}）` : ''}
          </button>
          <button
            type="button"
            disabled={runM.isPending}
            onClick={() => runM.mutate()}
            title="把已在排队中的记录立刻跑一批（不改变待备份项）"
            className="inline-flex items-center gap-1 rounded border border-cyber-neon-cyan/40 px-2 py-1 text-[11px] font-mono text-cyber-neon-cyan hover:bg-cyber-neon-cyan/10 disabled:opacity-50"
          >
            {runM.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Play className="h-3.5 w-3.5" />}
            立即处理
          </button>
          <button
            type="button"
            disabled={cancelAllM.isPending || busy === 0}
            onClick={() => {
              if (window.confirm('终止所有排队中/处理中的转储？')) cancelAllM.mutate()
            }}
            className="inline-flex items-center gap-1 rounded border border-rose-500/40 px-2 py-1 text-[11px] font-mono text-rose-300 hover:bg-rose-500/10 disabled:opacity-40"
          >
            <Ban className="h-3.5 w-3.5" /> 全部终止
          </button>
          <button
            type="button"
            disabled={diagM.isPending}
            onClick={() => diagM.mutate()}
            title="探测容器到内网/公网对象存储的连通性与延迟"
            className="inline-flex items-center gap-1 rounded border border-cyber-border-subtle px-2 py-1 text-[11px] font-mono text-cyber-text-secondary hover:bg-cyber-bg-hover disabled:opacity-50"
          >
            {diagM.isPending ? <Loader2 className="h-3.5 w-3.5 animate-spin" /> : <Wifi className="h-3.5 w-3.5" />}
            诊断存储
          </button>
          {diag && (
            <span className={`font-mono text-[11px] ${diag.ok ? 'text-emerald-400' : 'text-amber-400'}`}>
              {diag.text}
            </span>
          )}
        </div>
      </div>

      {/* 表头：与行布局严格对齐 */}
      <div className="flex flex-shrink-0 items-center gap-2 border-b border-cyber-border-subtle/60 bg-cyber-bg-base/40 px-3 py-1.5 text-[11px] font-mono text-cyber-text-muted">
        <span className="flex w-4 flex-shrink-0 items-center justify-center">
          <Checkbox
            checked={allChecked}
            onCheckedChange={toggleAll}
            disabled={startableIds.length === 0}
            title="全选当前页可备份项"
          />
        </span>
        <span className="w-4 flex-shrink-0" />
        <span className="w-12 flex-shrink-0">ID</span>
        <span className="min-w-0 flex-1">所属帖子（点击跳转）</span>
        <span className="w-[68px] flex-shrink-0">状态</span>
        <span className="w-20 flex-shrink-0 text-right">原始大小</span>
        <span className="w-16 flex-shrink-0 text-right">耗时</span>
        <span className="w-14 flex-shrink-0">编码</span>
        <span className="w-56 flex-shrink-0">结果 / 错误</span>
        <span className="w-[92px] flex-shrink-0 text-right">操作</span>
      </div>

      <div className="min-h-0 flex-1 overflow-auto">
        {q.isLoading ? (
          <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">读取中…</div>
        ) : items.length === 0 ? (
          <div className="p-6 text-center text-xs font-mono text-cyber-text-muted">没有记录</div>
        ) : (
          items.map((v) => (
            <Row
              key={v.id}
              v={v}
              open={openId === v.id}
              onToggle={() => setOpenId(openId === v.id ? null : v.id)}
              checked={selected.has(v.id)}
              onCheck={(next) => toggleOne(v.id, next)}
            />
          ))
        )}
      </div>
    </div>
  )
}
