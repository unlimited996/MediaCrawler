import { useEffect, useState } from 'react'
import { useMutation, useQueryClient } from '@tanstack/react-query'
import { AlertTriangle, DownloadCloud, Film, Loader2, Play, X } from 'lucide-react'
import { videoApi } from '@/lib/api'
import { formatBytes } from '@/lib/format'
import type { T66yCdpVideo } from '@/types/t66yCdp'

/**
 * 草榴正文视频：原地播放 + 一键转储到 S3。
 *
 * 为什么需要这一层
 * ----------------
 * 站点把视频内嵌在正文里：`<video src='...mp4'>您的浏览器不支持 video 标签。</video>`。
 * 以前正文只存纯文本，标签被剥掉、只剩那句兜底文案，所以详情页永远显示
 * 「您的浏览器不支持 video 标签」，视频根本出不来。
 *
 * 现在的策略（与小红书视频贴同一套）：
 *   1. 抓取时把 `<video src>` 解析进 `video_urls`，并登记 `video_asset`
 *      （platform=t66y），由 library 的批处理下载 → 转码 H.264/AAC → 传 S3；
 *   2. 详情页优先播 **S3 地址**（后端 `/videos/{id}/stream` 307 到预签名 URL，
 *      不受原站防盗链/失效影响）；未转储时允许先直连原站试播；
 *   3. 没有转储记录时给「转储到 S3」按钮，即时登记并触发下载，无需重抓帖子。
 */
export function T66yVideo({
  video, itemKey, className = '',
}: {
  video: T66yCdpVideo
  /** 帖子 item_key（tid）：转储登记用 content_id */
  itemKey: string
  className?: string
}) {
  const qc = useQueryClient()
  const [playing, setPlaying] = useState(false)
  const [err, setErr] = useState('')

  useEffect(() => {
    setPlaying(false)
    setErr('')
  }, [video.source_url, video.object_url, video.status])

  const uploaded = video.status === 'uploaded' && !!video.object_url
  const pending = video.status === 'pending' || video.status === 'uploading'
  const failed = video.status === 'failed'
  // 播放源：已转储走 S3（稳定），否则先试原站直链（可能 403，失败再提示转储）
  const playSrc = uploaded ? video.object_url! : video.source_url

  const transfer = useMutation({
    mutationFn: async () => (await videoApi.create({
      platform: 't66y',
      content_id: itemKey,
      source_url: video.source_url,
      run: true,
    })).data,
    onSuccess: () => {
      // 后端已登记并开始转储：刷新详情，播放器会自动切到「转储中 → 可播」
      qc.invalidateQueries({ queryKey: ['t66yCdpItem'] })
    },
    onError: (e: any) => setErr(e?.response?.data?.detail || e?.message || '转储失败'),
  })

  const sizeBadge = video.original_size_bytes ? (
    <span
      className="pointer-events-none absolute bottom-2 right-2 rounded bg-black/65 px-2 py-1 text-[11px] font-mono text-white/90 backdrop-blur-sm"
      title={`源片 ${video.original_size_bytes} 字节 · 转储 ${formatBytes(video.stored_size_bytes)} · ${video.duration_sec ?? 0}s`}
    >
      原始 {formatBytes(video.original_size_bytes)}
    </span>
  ) : null

  if (playing) {
    return (
      <div className={`relative w-full overflow-hidden rounded-lg bg-black ${className}`}>
        <video
          controls
          autoPlay
          playsInline
          preload="metadata"
          // 封面来自转储时的抽帧（/videos/{id}/cover）；没有就保持黑底
          poster={video.cover_url || undefined}
          src={playSrc}
          className="max-h-[520px] w-full bg-black"
          onError={() => {
            setPlaying(false)
            setErr(uploaded
              ? 'S3 视频加载失败，请检查对象存储是否可访问'
              : '原站视频直链不可用（防盗链或已失效），请先转储到 S3')
          }}
        />
        <button
          type="button"
          onClick={() => { setPlaying(false); setErr('') }}
          title="收起播放器"
          className="absolute right-2 top-2 flex h-7 w-7 items-center justify-center rounded-full bg-black/65 text-white/90 backdrop-blur-sm hover:bg-black/85"
        >
          <X className="h-4 w-4" />
        </button>
        {sizeBadge}
      </div>
    )
  }

  return (
    <div className={`relative w-full overflow-hidden rounded-lg bg-black ${className}`}>
      {video.cover_url ? (
        <img
          src={video.cover_url}
          alt=""
          loading="lazy"
          className="max-h-[520px] w-full object-cover"
        />
      ) : (
        <div className="flex min-h-[200px] w-full items-center justify-center bg-gradient-to-br from-slate-800 to-slate-900">
          <Film className="h-10 w-10 text-white/30" />
        </div>
      )}

      <button
        type="button"
        onClick={() => { setErr(''); setPlaying(true) }}
        title="点击播放（优先 S3，未转储时直连原站）"
        className="group absolute inset-0 flex items-center justify-center bg-black/30 transition-colors hover:bg-black/45"
      >
        <span className="flex h-14 w-14 items-center justify-center rounded-full bg-black/55 ring-1 ring-white/50 backdrop-blur-sm transition-transform group-hover:scale-110 group-hover:bg-black/75">
          <Play className="ml-1 h-7 w-7 fill-white text-white" />
        </span>
      </button>

      {/* 状态角标：未转储 / 转储中 / 失败，直接给动作，避免用户以为坏了 */}
      <div className="absolute left-2 top-2 flex flex-wrap items-center gap-1.5">
        {uploaded ? (
          <span className="rounded bg-emerald-500/85 px-2 py-0.5 text-[11px] font-mono text-white">
            S3 已转储
          </span>
        ) : pending ? (
          <span className="flex items-center gap-1 rounded bg-amber-500/85 px-2 py-0.5 text-[11px] font-mono text-white">
            <Loader2 className="h-3 w-3 animate-spin" /> 转储中
          </span>
        ) : failed ? (
          <span className="flex items-center gap-1 rounded bg-rose-600/85 px-2 py-0.5 text-[11px] font-mono text-white">
            <AlertTriangle className="h-3 w-3" /> 转储失败
          </span>
        ) : (
          <span className="rounded bg-white/15 px-2 py-0.5 text-[11px] font-mono text-white/85 backdrop-blur-sm">
            未转储
          </span>
        )}
      </div>

      {!uploaded && !pending && (
        <button
          type="button"
          disabled={transfer.isPending}
          onClick={() => { setErr(''); transfer.mutate() }}
          className="absolute right-2 top-2 inline-flex items-center gap-1 rounded-md border border-white/40 bg-black/60 px-2.5 py-1 text-[11px] font-mono text-white backdrop-blur-sm hover:bg-black/80 disabled:opacity-50"
        >
          {transfer.isPending
            ? <Loader2 className="h-3.5 w-3.5 animate-spin" />
            : <DownloadCloud className="h-3.5 w-3.5" />}
          转储到 S3
        </button>
      )}

      {(err || (failed && video.last_error)) && (
        <div className="absolute inset-x-2 bottom-2 rounded bg-rose-950/85 px-2 py-1 text-[11px] text-rose-100">
          {err || `转储失败：${video.last_error}`}
        </div>
      )}
      {sizeBadge}
    </div>
  )
}
