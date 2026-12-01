// 草榴社區（PHPWind 论坛）增量爬虫 —— 前端数据类型

export interface T66yCheckpoint {
  board_fid: number
  board_name?: string | null
  /** 断点：发帖时间戳 */
  last_publish_ts?: number | null
  last_publish_time?: string | null
  /** 断点：帖子唯一标识 */
  last_tid?: number | null
  last_title?: string | null
  /** 列表扫描位置（板块列表按最后回复时间排序） */
  scan_last_post_ts?: number | null
  scan_tid?: number | null
  thread_count?: number
  comment_count?: number
  image_count?: number
  last_run_at?: string | null
  last_error?: string | null
}

export interface T66yBoard {
  fid: number
  name?: string | null
  description?: string | null
  url?: string | null
  thread_count?: number
  post_count?: number
  today_count?: number
  last_post_ts?: number
  last_post_time?: string | null
  last_post_title?: string | null
  crawled_threads?: number
  checkpoint?: T66yCheckpoint | null
}

export interface T66yThreadRow {
  tid: number
  title?: string | null
  source_url?: string | null
  board_fid?: number
  board_name?: string | null
  author?: string | null
  publish_ts?: number
  publish_time?: string | null
  publish_time_text?: string | null
  like_count?: number
  recommend_count?: number
  reply_count?: number
  fetched_reply_count?: number
  magnet_count?: number
  image_count?: number
  content_preview?: string
}

export interface T66yComment {
  pid: string
  floor: number
  author?: string | null
  content_text?: string | null
  like_count?: number
  publish_ts?: number
  publish_time?: string | null
  is_topic?: boolean
}

export interface T66yImage {
  id: number
  url: string
  /** ok=已落盘 / pending=待下载 / pending_proxy=需代理下载(仅存URL) / failed=失败 / skipped=超限未尝试 */
  status: string
  local_path?: string | null
  size_bytes?: number | null
  error?: string | null
  pid?: string | null
}

export interface T66yThreadDetail extends T66yThreadRow {
  content_text?: string | null
  content_html?: string | null
  magnet_links?: string[]
  image_urls?: string[]
  image_status?: Record<string, string>
  comments?: T66yComment[]
  images?: T66yImage[]
  created_at?: string | null
  updated_at?: string | null
}

export interface T66yLogRow {
  id: number
  level: string
  event: string
  reason?: string | null
  message?: string | null
  board_fid?: number | null
  tid?: number | null
  url?: string | null
  context?: Record<string, unknown> | null
  created_at?: string | null
}

export interface T66yOverview {
  boards: number
  threads: number
  comments: number
  images: number
  images_downloaded: number
  images_pending_proxy: number
  images_pending: number
  threads_with_magnet: number
  log_counts: Record<string, number>
  last_checkpoint?: {
    board_fid: number
    board_name?: string | null
    last_publish_ts?: number | null
    last_publish_time?: string | null
    last_tid?: number | null
    last_title?: string | null
    updated_at?: string | null
  } | null
  crawl: {
    running: boolean
    pid?: number | null
    started_at?: string | null
    finished_at?: string | null
    cmd?: string | null
  }
}

export interface T66yCrawlStatus {
  running: boolean
  pid?: number | null
  started_at?: string | null
  finished_at?: string | null
  returncode?: number | null
  cmd?: string | null
}
