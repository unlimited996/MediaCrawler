// 草榴社區 CDP 浏览器抓取 —— 前端数据类型

export interface T66yCdpCategory {
  /** 站点板块 ID（原始分类） */
  fid: number
  name?: string | null
  description?: string | null
  url?: string | null
  thread_count?: number
  post_count?: number
  today_count?: number
  sort_order?: number
  /** 该分类下已抓取的条目数 */
  item_count?: number
  last_crawled_at?: string | null
}

export interface T66yCdpGroup extends T66yCdpCategory {
  item_count: number
  last_crawled_at?: string | null
}

/** 首页栏目分组（cateid）—— 与站点原版首页结构一致。
 *  例：cateid=1「BT電影下載」下挂 11 个板块；cateid=6「草榴休閑區」下挂 5 个。 */
export interface T66yCdpCateGroup {
  cate_id: number
  name: string
  /** 组内板块清单（用于分组内二级筛选） */
  boards: { fid: number; name: string; item_count: number }[]
  board_count: number
  item_count: number
  last_crawled_at?: string | null
}

export interface T66yCdpItem {
  id: number
  /** 站点帖子唯一标识（去重键之一） */
  item_key: string
  /** 所属原始分类 */
  category_fid: number
  category_name?: string | null
  /** 所属首页栏目分组 */
  cate_id?: number
  cate_name?: string | null
  /** 核心内容 */
  title?: string | null
  summary?: string | null
  content_text?: string | null
  author?: string | null
  tags?: string[]
  reply_count?: number
  like_count?: number
  /** 展示用图片地址：**S3 优先**，未转储到 S3 的暂用原站地址 */
  image_urls?: string[]
  /** 原站地址（备用）：始终保留原样，用于 S3 加载失败时回落 */
  image_urls_origin?: string[]
  /** 已转储到 S3 的图片地址（按原站顺序对应 image_urls_origin） */
  image_s3_urls?: string[]
  /**
   * 详情页抓到的附加信息。
   * 磁力链接放在这里：`magnet_links` 是 `magnet:?xt=urn:btih:...` 数组
   * （站点详情页正文里直接就能提取，不需要额外解析）。
   * 只有**真的有磁力**时后端才会写这个字段（无磁力的帖子是 null）。
   */
  raw_json?: { magnet_links?: string[] } | null
  /** 来源信息 */
  source_url?: string | null
  board_url?: string | null
  source_site?: string | null
  /** 时间：站点发帖时间 + 本机抓取时间 */
  published_at?: string | null
  published_ts?: number
  crawled_at?: string | null
  first_seen_at?: string | null
  updated_at?: string | null
}

/** 已删除帖子（黑名单） */
export interface T66yCdpDeleted {
  item_key: string
  category_fid?: number
  title?: string | null
  source_url?: string | null
  deleted_at?: string | null
}

export interface T66yCdpOverview {
  items: number
  categories: number
  last_crawled_at?: string | null
  group_count: number
  top_groups: T66yCdpGroup[]
  crawl: T66yCdpCrawlStatus
}

export interface T66yCdpCrawlStatus {
  running: boolean
  /** queued / running / success / failed / timeout / skipped / idle / no_task */
  status?: string
  task_id?: number | null
  run_id?: number | null
  started_at?: string | null
  finished_at?: string | null
  duration_ms?: number | null
  error?: string | null
}
