import axios from 'axios'
import type { QueueList, QueueAddPayload } from '@/types/crawler'
import type { ScheduledTask, ScheduledTaskRun, SchedulerStatus,
              ScheduledTaskPayload, SchedulerDimensions } from '@/types/scheduler'
import type { T66yBoard, T66yCheckpoint, T66yComment, T66yCrawlStatus, T66yImage,
              T66yLogRow, T66yOverview, T66yThreadDetail, T66yThreadRow } from '@/types/t66y'
import type { T66yCdpCategory, T66yCdpCateGroup, T66yCdpCrawlStatus, T66yCdpDeleted,
              T66yCdpGroup, T66yCdpItem, T66yCdpOverview } from '@/types/t66yCdp'

/** 草榴导出：完整结构化记录 */
export interface T66yExportRecord extends T66yThreadRow {
  content_text?: string | null
  magnet_links?: string[]
  image_urls?: string[]
  image_status?: Record<string, string>
  comments?: T66yComment[]
  images?: T66yImage[]
}

export interface T66yExportPayload {
  generated_at: string
  source: string
  total: number
  records: T66yExportRecord[]
  checkpoints: T66yCheckpoint[]
  logs: T66yLogRow[]
}

const api = axios.create({
  // 2026-11-04 服务拆分为 crawler / data 两个独立应用后，URL 第一段就是服务名：
  //   /crawler/api/**  -> 抓取服务（仅：启动/停止抓取、队列、实时日志）
  //   /library/api/**  -> 内容库服务（stories/assets/export/stance-tags/s3-backup/recipes，
  //                       以及配置/定时任务/账号池/WS 日志 —— 这些是 DB+共享文件驱动）
  // baseURL 交给拦截器拼，调用的地方仍然写 '/stories/xxx' 这种相对路径。
  baseURL: '',
  timeout: 30000,
  headers: {
    'Content-Type': 'application/json',
  },
})

/** 归属 crawler 服务的路径首段（其余一律走 library 内容库服务） */
// 只有「必须由爬虫进程处理」的才走 crawler：启动/停止抓取、队列、实时日志。
// 配置 / 定时任务 / 账号池都是数据库驱动，library 上也挂了同样的路由，
// 走 library 可以少一跳（不经网关转发），也让 crawler 不必为这些改动重建。
const CRAWLER_SEGMENTS = new Set(['crawler'])

/** 根据路径首段决定加哪个服务名前缀；已带服务名的不重复加。 */
export function servicePrefix(url: string): string {
  if (!url.startsWith('/')) return ''
  if (/^\/(crawler|library)\/api(\/|$)/.test(url)) return ''
  const seg = url.slice(1).split('/')[0]
  return CRAWLER_SEGMENTS.has(seg) ? '/crawler/api' : '/library/api'
}

api.interceptors.request.use((cfg) => {
  if (cfg.url && cfg.url.startsWith('/')) {
    cfg.url = servicePrefix(cfg.url) + cfg.url
  }
  return cfg
})

// 把后端返回的具体错误（detail）提升为 error.message，
// 否则所有失败提示都是千篇一律的 "Request failed with status code 400"
api.interceptors.response.use(
  (response) => response,
  (error) => {
    const detail = error?.response?.data?.detail
    if (detail && typeof detail === 'string') {
      error.message = detail
    }
    return Promise.reject(error)
  },
)

// Types
export interface CrawlerConfig {
  platform: string
  login_type: string
  crawler_type: string
  keywords: string
  start_page: number
  enable_comments: boolean
  enable_sub_comments: boolean
  enable_media: boolean
  save_option: string
  cookies: string
  headless: boolean
}

export interface CrawlerStatus {
  status: 'idle' | 'running' | 'stopping' | 'error'
  platform: string | null
  crawler_type: string | null
  started_at: string | null
  error_message: string | null
}

export interface LogEntry {
  id: number
  timestamp: string
  level: 'info' | 'warning' | 'error' | 'success' | 'debug'
  message: string
}

export interface DataFile {
  name: string
  path: string
  size: number
  modified_at: number
  record_count: number | null
  type: string
}

export interface FilePreviewResponse {
  data: Record<string, unknown>[]
  total: number
  columns?: string[]
}

export interface Platform {
  value: string
  label: string
  icon: string
}

export interface ConfigOption {
  value: string
  label: string
}

// API functions
export const crawlerApi = {
  start: (config: CrawlerConfig) => api.post('/crawler/start', config),
  stop: () => api.post('/crawler/stop'),
  getStatus: () => api.get<CrawlerStatus>('/crawler/status'),
  getLogs: (limit = 100) => api.get<{ logs: LogEntry[] }>('/crawler/logs', { params: { limit } }),
  // 扫码登录二维码（后台服务用户看不到浏览器窗口，推到页面上扫）
  getQrcode: () => api.get<{ qr: string | null; at?: string }>('/crawler/qrcode'),
}

/** WebUI 原版登录页会话：截图 + 坐标/文本回传，登录态自动写进容器卷 */
export interface LoginSessionStatus {
  active: boolean
  logged_in: boolean
  started_at: string | null
  idle_left_sec: number
  message: string
}

export const loginSessionApi = {
  start: () => api.post<{ ok: boolean; viewport: { width: number; height: number }; message: string }>(
    '/crawler/login-session/start'),
  status: () => api.get<LoginSessionStatus>('/crawler/login-session/status'),
  input: (payload: { action: string; x?: number; y?: number; text?: string; key?: string; dy?: number }) =>
    api.post<{ ok: boolean }>('/crawler/login-session/input', payload),
  stop: () => api.post<{ ok: boolean; logged_in: boolean; message: string }>(
    '/crawler/login-session/stop'),
}

/** 抓取任务命中安全验证时的远程验证会话（容器无图形界面，截图 + 坐标回传） */
export interface CaptchaSessionStatus {
  active: boolean
  url: string
  started_at: string
  age_sec: number
  message: string
  /** active=false 的原因：no_session / done / expired / active_json_broken / active */
  reason?: string
  /** 文件桥诊断：抓取侧说「已推送」但没弹窗时，直接访问 status 就能定位 */
  debug?: {
    session_dir: string
    active_exists: boolean
    done_exists: boolean
    frame_exists: boolean
    frame_bytes: number
  }
}

export const captchaSessionApi = {
  status: () => api.get<CaptchaSessionStatus>('/crawler/captcha-session/status'),
  input: (payload: {
    action: string; x?: number; y?: number; x2?: number; y2?: number
    text?: string; key?: string; dy?: number
  }) => api.post<{ ok: boolean }>('/crawler/captcha-session/input', payload),
  done: () => api.post<{ ok: boolean; message: string }>('/crawler/captcha-session/done'),
}

/** 抓取队列：爬虫忙时提交的任务排队，前一个跑完自动续跑 */
export const crawlerQueueApi = {
  list: (status?: string) =>
    api.get<QueueList>('/crawler/queue', { params: status ? { status } : {} }),
  add: (payload: QueueAddPayload) =>
    api.post<{ status: string; added: number[]; duplicates: string[]; message: string }>(
      '/crawler/queue/add', payload),
  remove: (id: number) =>
    api.delete<{ status: string; removed: number }>(`/crawler/queue/${id}`),
  clear: (statuses?: string[]) =>
    api.post<{ status: string; removed: number; ids: number[] }>(
      '/crawler/queue/clear', { statuses }),
  retry: (payload: { ids?: number[]; all?: boolean }) =>
    api.post<{ status: string; requeued: number; ids: number[] }>(
      '/crawler/queue/retry', payload),
  resume: () => api.post<{ status: string; message: string }>('/crawler/queue/resume'),
}

export const dataApi = {
  getFiles: (platform?: string, fileType?: string) =>
    api.get<{ files: DataFile[] }>('/assets/files', { params: { platform, file_type: fileType } }),
  getFileContent: (path: string, limit = 100) =>
    api.get<FilePreviewResponse>('/assets/files/' + path, { params: { preview: true, limit } }),
  getStats: () => api.get('/assets/stats'),
  getDownloadUrl: (path: string) => `/library/api/assets/download/${path}`,
  deleteFile: (path: string) => api.delete<{ success: boolean; deleted: string }>(
    '/assets/files/' + path),
}

export interface ExportPdfResult {
  success: boolean
  name: string
  size: number
  record_count: number
  image_count: number
  download_url: string
}

/** 当前部署能导出什么：PDF 由谁渲染、不可用时该怎么改 */
export interface ExportCapabilities {
  role: string
  mode: string
  pdf: {
    available: boolean
    backend: 'local' | 'remote' | 'none'
    render_service: string | null
    message: string
  }
  formats: string[]
  fallback_formats: string[]
}

export interface ExportTableResult {
  success: boolean
  name: string
  format: 'csv' | 'json'
  size: number
  record_count: number
  comment_count: number
  download_url: string
}

export const exportApi = {
  exportPdf: (payload: { file_path: string; limit?: number; embed_images?: boolean }) =>
    api.post<ExportPdfResult>('/export/pdf', payload),
  /** 能力探测：PDF 是否可用、由本地还是 crawler 渲染、失败原因 */
  capabilities: () => api.get<ExportCapabilities>('/export/capabilities'),
  getDownloadUrl: (name: string) => `/library/api/export/download/${name}`,
}

export interface HotItem {
  rank_no: number
  title: string
  hot_value: number | null
  hot_value_text: string | null
  content_url: string | null
  tag: string | null
}

export interface HotBoard {
  board_id: number
  platform: string
  board_code: string
  board_name: string
  /** 东八区 ISO 字符串（带 +08:00 偏移） */
  captured_at: string
  /** 东八区展示值：'2026-10-16 16:42' */
  captured_at_local: string
  items: HotItem[]
}

export interface HotSnapshot {
  board_id: number
  platform: string
  board_code: string
  board_name: string
  /** 东八区 ISO 字符串（带 +08:00 偏移） */
  captured_at: string
  /** 东八区展示值：'2026-10-16 16:42' */
  captured_at_local: string
  /** 东八区简短值：'10-16 16:42'，时间轴节点用 */
  captured_at_short: string
  /** 0=今天 1=昨天 2=前天 …（按东八区日历日） */
  day_offset: number
  hour: number
  item_count: number
}

export const discoverApi = {
  boards: () => api.get<{
    hot: { platform: string; board_code: string; board_name: string }[]
    homefeed: string[]
  }>('/discover/boards'),
  // 不传 limit = 取平台返回的全部热搜（最大值）
  capture: (platform: string, limit?: number) =>
    api.post<{ code: number; data?: { board_id: number; item_count: number }; message?: string }>(
      '/discover/hot/capture', null, { params: { platform, limit } }),
  hotBoard: (boardId: number) => api.get<{ code: number; data?: HotBoard }>(`/discover/hot/board/${boardId}`),
  history: (platform?: string, limit = 100) =>
    api.get<{ items: HotSnapshot[] }>('/discover/hot/history', { params: { platform, limit } }),
  compare: (boardA: number, boardB: number) => api.get<{
    code: number
    data?: {
      new: string[]; gone: string[]
      moved: { title: string; from: number; to: number; delta: number }[]
      unchanged_count: number
    }
  }>('/discover/hot/compare', { params: { board_a: boardA, board_b: boardB } }),
  deleteBoard: (boardId: number) =>
    api.delete<{ code: number; data?: { deleted: number }; message?: string }>(
      `/discover/hot/board/${boardId}`),
}

export interface AccountRow {
  id: number
  platform: string
  account_name: string
  status: string
  health_score: number
  fail_count: number
  success_count: number
  cooldown_until: string | null
  has_cookie: boolean
}

export interface StoryRow {
  id: number
  title: string
  summary: string
  cover_url: string | null
  /** 帖子首张图的本地副本（优先展示，外链会过期） */
  cover_local_url: string
  /** 帖子首张图的 S3 备份地址（本地/外链都不可用时兜底） */
  cover_backup_url: string
  /** 正文前 50 字，无图时卡片展示 */
  excerpt: string
  media_count: number
  edit_count: number
  category: string | null
  platform: string | null
  author_id: number | null
  author: string
  author_avatar: string
  author_url: string
  like_count: number
  comment_count: number
  heat_score: number
  publish_ts: number | null
  tags: string[]
  /** S3 备份进度：已备份媒体数 / 媒体总数 */
  backup_total: number
  backup_uploaded: number
  /** 全部图片视频均已备份（卡片右上角小标识） */
  backup_complete: boolean
}

/** 详情页关注开关状态（对应后端 /stories/{id}/watch） */
export interface WatchState {
  enabled: boolean
  task_id: number | null
  /** 该对象是否具备建任务的条件（有原文链接 / 有作者主页） */
  supported: boolean
  last_run_at: string | null
  last_status: string | null
  last_error: string | null
  next_run_at: string | null
  /** 任务因目标失效（帖子被删/无权限）被自动停止 */
  stopped: boolean
  stop_reason: string
}

export const storyApi = {
  list: (params: {
    platform?: string; keyword?: string; tag?: string; sort?: string
    start_ts?: number; end_ts?: number; page?: number; page_size?: number
    /** 发帖人多选：命中任一即展示（后端 author_ids 重复参数） */
    author_ids?: number[]
    /** 标签多选的匹配模式：any=命中任一（默认），all=同时含全部 */
    tag_match?: 'any' | 'all'
  }) => api.get<{ items: StoryRow[]; total: number; page: number; page_size: number }>(
    '/stories', { params, paramsSerializer: { indexes: null } }),
  /** 发帖人候选（多选筛选用）：按发帖量倒序，支持平台与昵称关键词收敛 */
  authors: (params: { platform?: string; keyword?: string; limit?: number } = {}) =>
    api.get<{ items: { id: number; name: string; avatar: string; url: string; story_count: number }[];
              total: number }>('/stories/authors/list', { params }),
  detail: (id: number) => api.get<Record<string, any>>(`/stories/${id}`),
  remove: (id: number) =>
    api.delete<{ success: boolean; deleted_id: number }>(`/stories/${id}`),
  /** 批量硬删除（物理删除，含章节/评论/标签/附件与本地媒体文件） */
  removeMany: (ids: number[], purge_files = true) =>
    api.post<{
      success: boolean; deleted_count: number; requested: number
      cascade: Record<string, number>
      failed: { id: number; error: string }[]
    }>('/stories/batch-delete', { ids, purge_files }),
  /** stance：按立场筛选 agree/neutral/oppose；tag：按态度标签筛选（逗号分隔多值） */
  comments: (id: number, sort = 'like', page = 1, page_size = 50, reply_limit = 20,
             stance?: string, sentiment?: string, tag?: string) =>
    api.get<{ items: any[]; total: number; page: number; page_size: number;
              stance_stats?: { agree: number; neutral: number; oppose: number;
                               total: number; agreement: string };
              sentiment_stats?: { positive: number; neutral: number; negative: number;
                                  total: number };
              /** 态度标签分布（库表驱动，含名称/颜色/条数） */
              tag_stats?: { code: string; name: string; color: string | null;
                            polarity: string | null; count: number }[] }>(
      `/stories/${id}/comments`,
      { params: { sort, page, page_size, reply_limit, stance, sentiment, tag } }),
  /** 评论表态可选标签（库表驱动，含颜色与极性） */
  commentStanceTags: () =>
    api.get<{ items: { code: string; name: string; color: string | null;
                       polarity: string; is_fallback: boolean }[] }>(
      '/stories/comments/stance-tags'),
  /** 人工改判一条评论的态度标签 */
  setCommentStance: (commentId: number, tagCode: string) =>
    api.patch<{ id: number; stance: string; stance_tag_code: string;
                stance_tag_name: string | null; stance_tag_color: string | null }>(
      `/stories/comments/${commentId}/stance`, { tag_code: tagCode }),
  /** 单条主评论的全部楼中楼：前端展开回复时按需拉取（默认接口只给前 20 条） */
  commentReplies: (id: number, commentId: number, page = 1, page_size = 500) =>
    api.get<{ items: any[]; total: number; page: number; page_size: number }>(
      `/stories/${id}/comments/${commentId}/replies`, { params: { page, page_size } }),
  addStoryTag: (storyId: number, name: string) =>
    api.post<{ status: string; name: string; tag_id: number }>(
      `/stories/${storyId}/tags`, null, { params: { name } }).then((r) => r.data),
  tags: (params: { limit?: number; offset?: number; q?: string } = {}) =>
    api.get<{ items: { name: string; count: number }[]; total: number }>(
      '/stories/tags/list', { params }),
  stats: () => api.get<Record<string, any>>('/stories/stats/overview'),
  /** 关注状态：【关注此贴】(note) / 【关注此人】(author) */
  watch: (id: number) =>
    api.get<{ note: WatchState; author: WatchState }>(`/stories/${id}/watch`),
  /** 开关关注；开启时会立即拉取一次，之后每天一次 */
  setWatch: (id: number, kind: 'note' | 'author', enabled: boolean) =>
    api.post<{ kind: string; note?: WatchState; author?: WatchState }>(
      `/stories/${id}/watch/${kind}`, { enabled }),
  /** 按勾选的 ID 导出 PDF */
  exportSelected: (ids: number[], embed_images = true) =>
    api.post<{ success: boolean; name: string; size: number; record_count: number; download_url: string }>(
      '/export/stories', { ids, embed_images }),
  /** 按勾选的 ID 导出 CSV / JSON（不依赖浏览器，PDF 不可用时的兜底） */
  exportSelectedTable: (ids: number[], format: 'csv' | 'json' = 'csv') =>
    api.post<ExportTableResult>('/export/stories/table', { ids, format }),
}

export const accountsApi = {
  list: (platform?: string) =>
    api.get<{ code: number; data?: { items: AccountRow[]; total: number } }>(
      '/accounts', { params: { platform } }),
  upsert: (payload: { platform: string; account_name?: string; cookie: string }) =>
    api.post<{ code: number; data?: { id: number } }>('/accounts', payload),
  remove: (id: number) => api.delete<{ code: number }>(`/accounts/${id}`),
}

export const configApi = {
  getPlatforms: () => api.get<{ platforms: Platform[] }>('/config/platforms'),
  getOptions: () =>
    api.get<{
      login_types: ConfigOption[]
      crawler_types: ConfigOption[]
      save_options: ConfigOption[]
      /** 当前不可用而被隐藏的存储方式（仅作提示，不出现在下拉里） */
      save_options_hidden?: ConfigOption[]
    }>('/config/options'),
}

// ---- 配置管理（运行时配置，DB 纳管 + 前端可编辑）----
export interface ConfigEnumOption {
  value: string
  label: string
}
export interface ConfigItem {
  key: string
  label: string
  description: string
  value_type: 'bool' | 'int' | 'decimal' | 'enum' | 'string' | 'json' | 'list'
  value: unknown
  default_value: unknown
  enum_options?: ConfigEnumOption[]
  min_value: string | null
  max_value: string | null
  regex_rule: string | null
  unit: string | null
  apply_timing: 'immediate' | 'next_task' | 'restart' | string
  is_advanced: boolean
  masked: boolean
  sort_weight: number
  version: number
}
export interface ConfigGroup {
  code: string
  name: string
  description: string
  icon: string
  items: ConfigItem[]
}
export interface ConfigGroupsResp {
  config_version: number
  groups: ConfigGroup[]
}
export const configAdminApi = {
  getGroups: (includeAdvanced = false) =>
    api
      .get<{ code: number; message: string; data: ConfigGroupsResp }>(
        '/config/groups',
        { params: { include_advanced: includeAdvanced } },
      )
      .then((r) => r.data.data),
  updateItem: (key: string, value: unknown, version: number) =>
    api
      .put<{ code: number; message: string; data: any }>(
        `/config/items/${encodeURIComponent(key)}`,
        { value, version },
      )
      .then((r) => r.data.data),
}

export interface EnvCheckResult {
  success: boolean
  message: string
  output?: string
  error?: string
}

export const envApi = {
  check: () => api.get<EnvCheckResult>('/env/check'),
}

export default api

// ---------------- 定时拉取任务 ----------------
export const schedulerApi = {
  status: () => api.get<SchedulerStatus>('/scheduler/status'),
  dimensions: () => api.get<SchedulerDimensions>('/scheduler/dimensions'),
  listTasks: () => api.get<ScheduledTask[]>('/scheduler/tasks'),
  getTask: (id: number) => api.get<ScheduledTask>(`/scheduler/tasks/${id}`),
  createTask: (payload: ScheduledTaskPayload) =>
    api.post<ScheduledTask>('/scheduler/tasks', payload),
  updateTask: (id: number, payload: Partial<ScheduledTaskPayload>) =>
    api.put<ScheduledTask>(`/scheduler/tasks/${id}`, payload),
  deleteTask: (id: number) =>
    api.delete<{ status: string; deleted: number }>(`/scheduler/tasks/${id}`),
  toggleTask: (id: number, enabled: boolean) =>
    api.post<ScheduledTask>(`/scheduler/tasks/${id}/toggle`, { enabled }),
  runTask: (id: number) =>
    api.post<{ status: string; reason?: string; message?: string; new_count?: number;
                updated_count?: number; run_id?: number; error?: string }>(
      `/scheduler/tasks/${id}/run`),
  /** 停止当前正在执行的抓取（执行器里的定时任务也会被停掉，约 1~2 秒生效） */
  stop: () =>
    api.post<{ status: string; stopped: boolean; message: string;
               local_crawl_stopped: boolean; worker_alive: boolean }>('/scheduler/stop'),
  listRuns: (taskId?: number, limit = 50) =>
    api.get<ScheduledTaskRun[]>('/scheduler/runs', {
      params: { task_id: taskId, limit },
    }),
  /** 单条执行记录的明细（stats_json / log_tail）。列表接口为了速度不返回它们 */
  getRun: (id: number) => api.get<ScheduledTaskRun>(`/scheduler/runs/${id}`),
  listTaskRuns: (taskId: number, limit = 50) =>
    api.get<ScheduledTaskRun[]>(`/scheduler/tasks/${taskId}/runs`, { params: { limit } }),
}

// ---------------- S3 媒体备份 ----------------
export interface S3ConfigRow {
  id: number
  name: string
  endpoint: string
  access_key_id: string
  /** 掩码后的 Secret（明文永不下发） */
  secret_masked: string
  has_secret: boolean
  region: string
  bucket: string
  addressing_style: string
  enabled: boolean
  last_check_at: string | null
  last_check_ok: boolean | null
  last_error: string | null
  created_at: string | null
}

export interface S3BackupAttempt {
  at: string
  platform: string
  url: string
  via_proxy: boolean
  proxy: string
  error: string
}

export interface S3BackupItem {
  id: number
  media_id: number
  story_id: number | null
  story_title?: string
  platform: string | null
  content_id: string | null
  media_type: string
  object_key: string
  object_url: string
  source_url: string | null
  mime_type: string | null
  size_bytes: number | null
  status: 'pending' | 'uploading' | 'uploaded' | 'failed' | 'cancelled' | 'orphaned'
  retry_count: number
  max_retries: number
  next_retry_at: string | null
  last_error: string | null
  /** 最近一次尝试时间（失败项的「时间」） */
  last_attempt_at?: string | null
  /** 自动重试已用尽，只能人工重试 */
  manual_required?: boolean
  /** 每次失败的明细（地址 / 来源 / 原因 / 是否经代理 / 时间） */
  attempts?: S3BackupAttempt[]
  last_fetch_via_proxy?: boolean
  uploaded_at: string | null
  created_at: string | null
}

export interface S3BackupStats {
  configured: boolean
  config_name?: string
  by_status: Record<string, { count: number; bytes: number }>
  pending: number
  uploading: number
  uploaded: number
  failed: number
  /** 孤立备份：原帖已删但 S3 对象删除失败，待重试/手动清理 */
  orphaned: number
  uploaded_bytes: number
  last_error: string | null
  last_error_at: string | null
}

export interface VideoAssetRow {
  id: number
  story_id: number | null
  content_id: string
  platform: string
  source_url: string
  object_key: string | null
  bucket: string
  /** deferred = 抓取时自动登记、等待用户在列表里勾选后启动 */
  status: 'deferred' | 'pending' | 'uploading' | 'uploaded' | 'failed' | 'cancelled'
  mime_type: string
  /** 源片真实大小（转码前），页面展示用这个 */
  original_size_bytes: number | null
  /** S3 对象大小（转码后） */
  stored_size_bytes: number | null
  codec_v: string | null
  codec_a: string | null
  duration_sec: number | null
  object_url: string | null
  /** 视频封面（转储时抽帧上传） */
  cover_url?: string | null
  last_error: string | null
  /** 自动重试次数 / 上限（到顶转「需人工处理」） */
  retry_count?: number
  max_retries?: number
  /** 最近一次尝试时间（失败项的「时间」） */
  last_attempt_at?: string | null
  /** 自动重试已用尽，只能人工重试 */
  manual_required?: boolean
  /** 每次失败的明细（地址 / 来源 / 原因 / 是否经代理 / 时间） */
  attempts?: S3BackupAttempt[]
  uploaded_at: string | null
  /** 已耗时（秒）：排队/处理中为至今，完成为总耗时 */
  elapsed_sec?: number | null
  /** 所属帖子标题（列表页展示，点击可跳回原帖） */
  content_title?: string
  /** 所属帖子的前端路由 hash（如 #/t66y-cdp/123） */
  content_jump?: string
  /** 是否正在处理（用于前端区分「处理中」与其他状态） */
  running?: boolean
}

export interface VideoCreatePayload {
  content_id: string
  source_url: string
  platform?: string
  story_id?: number | null
  backup_urls?: string[]
  run?: boolean
}

/** 视频转储（S3 videos 桶）：路径首段 videos → 自动加 /library/api */
export const videoApi = {
  list: (params: { status?: string; platform?: string; content_id?: string;
                    story_id?: number; page?: number; page_size?: number } = {}) =>
    api.get<{ items: VideoAssetRow[]; total: number; page: number; page_size: number }>(
      '/videos', { params }),
  get: (id: number) => api.get<VideoAssetRow>(`/videos/${id}`),
  create: (p: VideoCreatePayload) => api.post<VideoAssetRow>('/videos', p),
  remove: (id: number) =>
    api.delete<{ success: boolean; object_deleted: boolean | null }>(`/videos/${id}`),
  run: (limit = 5) =>
    api.post<{ started: boolean }>('/videos/run', {}, { params: { limit } }),
  /** 勾选后批量启动备份：deferred/failed/cancelled → pending 并立刻跑一批 */
  start: (ids: number[]) =>
    api.post<{ ok: boolean; started: number; skipped: number }>('/videos/start', { ids }),
  /** 存量视频帖补建转储：用抓取时已存的直链登记，再后台下载转码上传 */
  backfill: (storyId: number) =>
    api.post<VideoAssetRow>('/videos/backfill', { story_id: storyId }),
  /** 某条转储的过程日志 */
  logs: (id: number, limit = 200) =>
    api.get<{ items: { at: string; id: number; msg: string }[] }>(
      `/videos/${id}/logs`, { params: { limit } }),
  /** 终止单条转储（排队中/处理中都可以） */
  cancel: (id: number) =>
    api.post<{ ok: boolean; id: number; status: string }>(`/videos/${id}/cancel`),
  /** 手动重试失败项（已完成的会被跳过，不会覆盖已成功转储的对象） */
  retry: (id: number) =>
    api.post<{ ok: boolean; id?: number; status?: string; error?: string;
               skipped?: boolean }>(`/videos/${id}/retry`),
  /** 全部终止 */
  cancelAll: () =>
    api.post<{ ok: boolean; cancelled: number }>('/videos/cancel-pending'),
  /** 探测对象存储连通性（内网 / 公网 endpoint 各一次 head_bucket） */
  diag: () =>
    api.get<{
      bucket: string
      same_endpoint: boolean
      configured_internal: string
      probes: {
        name: 'internal' | 'public'
        endpoint: string
        fast_fail: boolean
        ok: boolean
        ms: number
        error?: string
      }[]
    }>('/videos/diag/s3'),
}

export const s3BackupApi = {
  // 配置
  listConfigs: () =>
    api.get<{ items: S3ConfigRow[] }>('/s3-backup/configs'),
  createConfig: (p: Partial<S3ConfigRow> & { secret_key: string }) =>
    api.post<S3ConfigRow>('/s3-backup/configs', p),
  updateConfig: (id: number, p: Partial<S3ConfigRow> & { secret_key?: string }) =>
    api.put<S3ConfigRow>(`/s3-backup/configs/${id}`, p),
  deleteConfig: (id: number) =>
    api.delete<{ success: boolean; deleted_id: number }>(`/s3-backup/configs/${id}`),
  toggleConfig: (id: number, enabled: boolean) =>
    api.post<{ success: boolean; id: number; enabled: boolean }>(
      `/s3-backup/configs/${id}/toggle`, { enabled }),
  testSaved: (id: number) =>
    api.post<{ ok: boolean; latency_ms?: number; error?: string }>(
      `/s3-backup/configs/${id}/test`),
  testUnsaved: (p: Record<string, string | number>) =>
    api.post<{ ok: boolean; latency_ms?: number; error?: string }>(
      '/s3-backup/configs/test', p),
  // 备份任务
  stats: () => api.get<S3BackupStats>('/s3-backup/stats'),
  run: (limit = 20) =>
    api.post<{ started: boolean; limit?: number; note?: string }>(
      '/s3-backup/run', {}, { params: { limit } }),
  retryFailed: (ids?: number[]) =>
    api.post<{ reset: number }>('/s3-backup/retry', { ids }),
  enqueueMissing: () =>
    api.post<{ started: boolean }>('/s3-backup/enqueue-missing'),
  listItems: (params: { status?: string; platform?: string; story_id?: number;
                        manual?: boolean;
                        page?: number; page_size?: number } = {}) =>
    api.get<{ items: S3BackupItem[]; total: number; page: number; page_size: number }>(
      '/s3-backup/items', { params }),
  retryItem: (id: number) =>
    api.post<{ reset: number; healed: number; skipped: boolean }>(
      `/s3-backup/items/${id}/retry`),
  deleteItem: (id: number) =>
    api.delete<{ success: boolean; object_deleted: boolean | null;
                 kept_for_refs: boolean }>(`/s3-backup/items/${id}`),
  /** 手动清理单条备份：删 S3 对象 + 删记录（orphaned 兜底） */
  purgeItem: (id: number) =>
    api.post<{ success: boolean; object_deleted?: boolean | null;
                kept_for_refs?: boolean; error?: string | null }>(
      `/s3-backup/items/${id}/purge`),
  /** 清理全部孤立备份 */
  purgeOrphaned: () =>
    api.post<{ picked: number; purged: number; still: number }>(
      '/s3-backup/purge-orphaned'),
  backupStory: (storyId: number, run = true) =>
    api.post<{ queued: number; media_total: number }>(
      `/s3-backup/stories/${storyId}/backup`, {}, { params: { run } }),
  storyStatus: (storyId: number) =>
    api.get<{ total: number; uploaded: number; complete: boolean }>(
      `/s3-backup/stories/${storyId}/status`),
}

/** 表情包库条目：按内容 sha256 收敛成唯一 S3 对象，供所有帖子引用 */
export interface EmojiAssetItem {
  id: number
  checksum: string
  object_key: string
  preview_url: string
  name: string
  source: string
  use_count: number
  size_bytes: number
  mime_type: string
  origin_keys: string[]
  story_ids: number[]
  story_titles: string[]
  created_at: string | null
}

export interface EmojiCandidate {
  checksum: string
  use_count: number
  rows: number
  comment_ratio: number
  size_bytes: number
  score: number
  keys: string[]
  story_ids: number[]
}

export const emojiAssetsApi = {
  list: (params: { page?: number; page_size?: number; keyword?: string } = {}) =>
    api.get<{ items: EmojiAssetItem[]; total: number }>(
      '/emoji-assets', { params }),
  archive: (payload: { keys?: string[]; item_ids?: number[]; checksums?: string[];
                       name?: string; source?: string; converge?: boolean }) =>
    api.post<{ archived: number; updated: number; matched_rows: number; groups: number;
               linked_rows: number; objects_deleted: number }>(
      '/emoji-assets/archive', payload),
  detect: (payload: { min_uses?: number; limit?: number; auto_archive?: boolean }) =>
    api.post<{ items: EmojiCandidate[]; total: number; archived: number;
               linked_rows: number; objects_deleted: number }>(
      '/emoji-assets/detect', payload),
  remove: (id: number) => api.delete<{ ok: boolean; id: number }>(`/emoji-assets/${id}`),
}

// ---------------------------------------------------------------------------
// 草榴社區（PHPWind 论坛）增量爬虫
// ---------------------------------------------------------------------------
export const t66yApi = {
  /** 总览：帖子/评论/图片/磁力/待代理图片统计 + 断点 + 抓取状态 */
  overview: () => api.get<T66yOverview>('/t66y/overview'),
  /** 板块列表（带各自的增量断点） */
  boards: () => api.get<{ boards: T66yBoard[]; total: number }>('/t66y/boards'),
  /** 帖子列表 */
  threads: (params: {
    board_fid?: number
    keyword?: string
    has_magnet?: boolean
    page?: number
    size?: number
  } = {}) => api.get<{
    total: number
    page: number
    size: number
    items: T66yThreadRow[]
  }>('/t66y/threads', { params }),
  /** 帖子详情：正文 / 磁力 / 图片状态 / 评论列表 */
  thread: (tid: number) => api.get<T66yThreadDetail>(`/t66y/threads/${tid}`),
  /** 增量断点列表 */
  checkpoints: () => api.get<{ checkpoints: T66yCheckpoint[] }>('/t66y/checkpoints'),
  /** 抓取日志：失败原因 / 重复帖子 / 跳过原因 */
  logs: (params: {
    level?: string
    event?: string
    board_fid?: number
    tid?: number
    limit?: number
  } = {}) => api.get<{ logs: T66yLogRow[] }>('/t66y/logs', { params }),
  /** 触发一次增量抓取（子进程执行） */
  startCrawl: (params: {
    boards?: string
    max_board_pages?: number
    max_threads?: number
    max_thread_pages?: number
    enable_comments?: boolean
    download_images?: boolean
  } = {}) => api.post<{ status: string; pid: number; cmd: string; log_file: string }>(
    '/t66y/crawl', {}, { params }),
  /** 抓取进程状态 */
  crawlStatus: () => api.get<T66yCrawlStatus>('/t66y/crawl/status'),
  /** 抓取进程实时输出 */
  crawlLog: (limit = 200) => api.get<{ lines: string[] }>('/t66y/crawl/log', { params: { limit } }),
  /** 导出完整结构化记录 */
  exportRecords: (limit?: number) => api.get<T66yExportPayload>('/t66y/export', { params: { limit } }),
}

/**
 * 草榴社區 CDP 浏览器抓取结果。
 * 与上面的 t66yApi（HTTP 直连增量爬虫）是两条独立链路，数据落在 t66y_cdp_* 表。
 */
export const t66yCdpApi = {
  /** 总览：条目数 / 分类数 / 最近抓取时间 */
  overview: () => api.get<T66yCdpOverview>('/t66y/cdp/overview'),
  /** 分类列表（站点原始分类） */
  categories: () => api.get<{ categories: T66yCdpCategory[]; total: number }>(
    '/t66y/cdp/categories'),
  /** 按分类分组聚合 */
  groups: () => api.get<{ groups: T66yCdpGroup[]; total: number }>('/t66y/cdp/groups'),
  /** 按首页栏目分组（cateid）聚合 —— 与站点原版首页结构一致 */
  cateGroups: () => api.get<{ groups: T66yCdpCateGroup[]; total: number }>(
    '/t66y/cdp/cate-groups'),
  /** 已删除帖子（黑名单） */
  deleted: () => api.get<{ items: T66yCdpDeleted[]; total: number }>('/t66y/cdp/deleted'),
  /** 删除一条帖子（删条目 + 记黑名单，后续抓取不再收录该 id） */
  deleteItem: (id: number) => api.delete<{ deleted: boolean; item_key: string; title: string }>(
    `/t66y/cdp/items/${id}`),
  /** 条目列表（分类筛选 / 关键词 / 时间范围 / 排序 / 分页） */
  items: (params: {
    category_fid?: number
    cate_id?: number
    keyword?: string
    author?: string
    tags?: string
    tag_match?: 'any' | 'all'
    start_time?: string
    end_time?: string
    sort?: string
    page?: number
    size?: number
  } = {}) => api.get<{
    total: number
    page: number
    size: number
    items: T66yCdpItem[]
  }>('/t66y/cdp/items', { params }),
  /** 条目详情（完整正文） */
  item: (id: number) => api.get<T66yCdpItem>(`/t66y/cdp/items/${id}`),
  /**
   * 把磁链交给**系统 BT 下载器**处理。
   * 不用 `<a href="magnet:...">`：那会让**浏览器**接管 magnet 协议，
   * 实测会弹出夸克浏览器，而不是 BT 下载器。
   */
  openMagnet: (magnet: string) => api.post<{ ok: boolean; downloader: string; detail: string }>(
    '/t66y/cdp/magnet', { magnet }),
  /** 当前探测到的 BT 下载器 */
  downloaders: () => api.get<{ downloaders: { name: string; exe: string; available: boolean }[] }>(
    '/t66y/cdp/downloaders'),
  /** 触发一次抓取（委托定时任务，节奏/范围由任务配置决定） */
  startCrawl: () => api.post<{
    status: string
    run_id?: number | null
    task_id?: number
    message?: string
    log_file?: string
  }>('/t66y/cdp/crawl'),
  /** 抓取进程状态 */
  crawlStatus: () => api.get<T66yCdpCrawlStatus>('/t66y/cdp/crawl/status'),
  /** 抓取进程实时输出 */
  crawlLog: (limit = 200) => api.get<{ lines: string[] }>('/t66y/cdp/crawl/log', { params: { limit } }),
}
