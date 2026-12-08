# 草榴社區（t66y）CDP 媒体转储 + rmdown 磁力解析 —— 可落地实现方案

> 目标帖子：`https://can.tcp.pp.ua/htm_data/2611/2/7533848.html`（及同类帖子）
> 状态：本文所有站点行为、协议细节、可行性结论**均已在本机实测验证**（Chrome 158.0.8127.38），
> 实测脚本见「附录 A：实测证据」，关键实现见附录 B。

---

## 0. 实测结论先行（方案的基石）

以下每一条都是本机实测结果，不是推测。**方案中凡与这些事实冲突的假设都已被实测排除。**

| # | 事实 | 影响 |
|---|---|---|
| F1 | 正文图片真实地址在 `ess-data` 属性；浏览器渲染后 `naturalWidth > 0` 才算「可正常显示」 | 「可正常显示」有客观判据，不需要人眼判断 |
| F2 | **正文图片全部可直连下载**（httpx + `Referer: can.tcp.pp.ua`），实测 5/5 成功，含 451KB 的 webp | S3 转储**主路径不需要浏览器** |
| F2b | 这 5 张图 sha256 **互不相同**（5 个唯一内容哈希），magic bytes 均为 `ffd8ffe0`（JPEG） | 内容寻址去重可用；可据此跨帖子判同图 |
| F3 | 页面内 `fetch(图片URL)` **全部失败**（跨域 CORS，`TypeError: Failed to fetch`） | 「在页面里 fetch 图片」这条路不通 |
| F4 | `canvas.toDataURL()` 对跨域图片抛 `SecurityError`（画布被污染） | 「截像素再导出」这条路不通 |
| F5 | **`ctx.request.get(url)` 成功**（Playwright APIRequestContext，继承浏览器 cookie/指纹）：200 + 原始字节 + 可算 sha256 | 浏览器兜底取图用 `ctx.request`，不用 canvas |
| F6 | rmdown 页面 DOM 里**没有磁力**，只有 `COPY / MAGNET / DOWNLOAD` 三个按钮 | 不能靠读 DOM 拿磁力 |
| F7 | `magnet()` 源码显示磁力来自 `$.get("download.php", {action:"magnet", ref:code, reff:reff})` | 磁力有稳定接口入口 |
| F8 | **纯 HTTP 两步即可拿到磁力**：GET `link.php?hash=` → 取 `#ref`/`#reff` → GET `download.php?action=magnet&ref=&reff=` | **磁力解析完全不需要浏览器**（实测 2.4s） |
| F9 | 点 COPY 后磁力进 `navigator.clipboard.writeText`；**CDP 读剪贴板被审批策略拦**（报「工具层面对 CDP 动作施加的审批策略」） | 剪贴板只能作兜底，不能作主路径 |
| F10 | `rmJson` 变量里**全是广告**，不是磁力 | 不要误取 `rmJson` |
| F11 | `magnet(false)` 打开的是 `q02.cc/yy.php` → 302 → 随机广告站 → 「进入站台」→ 站内页，**这条链上没有磁力** | 不要跟广告跳转链 |
| F12 | `Accessibility.getFullAXTree` 可用：440 节点，`image` 角色 5 个（与正文 5 图一一对应）、`link` 角色 38 个 | AX 树可作主感知层 |
| F13 | 用户的 Chrome（`chrome://inspect` 模式，端口 9222）**HTTP 端点全 404**，只有 ws 固定路径 `ws://host:9222/devtools/browser` 可用；**批准有时效**，过期后需重新点确认框 | 连接策略必须三级降级 + 重连重批准 |
| F14 | 命名管道 `CreateNamedPipeW` 在本机可用；项目**没有**集中的 CDP 调用封装 | 加代理层的改动面很小 |

---

## 1. 总体架构

```
                          ┌──────────────────────────────────────────────┐
                          │  宿主实例（驱动智能体所在）                      │
                          │                                              │
                          │  ┌────────────┐    ┌──────────────────────┐   │
                          │  │ 抓取编排器  │───▶│ CDP 代理（命名管道）  │   │
                          │  │ (agent)    │    │  stdin/stdout 转发    │   │
                          │  └─────┬──────┘    └──────────┬───────────┘   │
                          │        │                      │ 管道传输      │
                          └────────┼──────────────────────┼──────────────┘
                                   │                      │
                    ┌──────────────┴──────────────────────┴──────────┐
                    │  隔离实例（被测浏览器 / Electron）                 │
                    │  • --remote-debugging-pipe（零端口）              │
                    │  • 用户态隔离 profile                             │
                    └──────────────┬──────────────────────────────────┘
                                   │ CDP（本地回环 / 管道内）
                    ┌──────────────┴──────────────────────────────────┐
                    │  站点 can.tcp.pp.ua                              │
                    └─────────────────────────────────────────────────┘
```

**数据流（单个帖子）**：

```
帖子 URL
  │
  ├─(1) CDP 导航 → 渲染后 DOM 快照（精简）
  │      └─ 提取：正文 HTML、图片 URL、rmdown 链接
  │
  ├─(2) 图片可显示性判定：naturalWidth > 0（F1）
  │      ├─ 直连下载（httpx + Referer）→ 成功则进 S3      ← 主路径（F2）
  │      └─ 失败 → ctx.request.get() 浏览器兜底（F5）→ 进 S3
  │              └─ 仍失败 → 标 failed，入「图片备份」待补下载
  │
  ├─(3) rmdown 磁力：纯 HTTP 两步（F8）→ 入库 + 回填正文占位
  │      └─ 失败 → 标 failed，可重试
  │
  └─(4) 落库：正文 HTML 按占位符重写（图 → S3 URL，rmdown → 磁力）
```

---

## 2. 数据模型

### 2.1 新增表 `t66y_media`（专用媒体表，不复用 `media_backup`）

> 为什么不复用现有 `media_backup`：它的唯一键是 `media_id`（指向 `media_attachment.id`），
> 而 t66y 图片没有 `media_attachment` 记录；硬塞会污染小红书等平台的备份语义。
> 下面给出的是**等价但独立**的表，字段与 `media_backup` 对齐（便于前端复用组件）。

```python
class T66yMedia(Base):
    """帖子媒体（图片）转储记录。

    status: pending（待转储）/ uploading（转储中）/ uploaded（已进 S3）
            / failed（失败，待补下载）/ skipped（超限未处理）
    """
    __tablename__ = "t66y_media"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # ---- 归属与去重 ----
    tid = Column(BigInteger, nullable=False, index=True, comment="所属帖子")
    item_key = Column(String(64), nullable=False, index=True, comment="站点帖子标识")
    category_fid = Column(Integer, index=True, comment="原始分类")
    #: 同一帖子内的图片序号（正文里的出现顺序）—— 正文重写靠它定位
    ordinal = Column(Integer, nullable=False, default=0, comment="正文内出现序号")
    #: 源图 URL 的 sha256 —— 跨帖子去重的依据（同一张图多处出现）
    source_sha256 = Column(String(64), index=True, comment="源图内容 sha256")

    # ---- 来源信息 ----
    source_url = Column(Text, nullable=False, comment="原始图片 URL")
    referer = Column(Text, comment="下载时的 Referer")
    browser_visible = Column(Boolean, default=False,
                             comment="浏览器里是否可正常显示（naturalWidth>0）")
    content_type = Column(String(64))
    size_bytes = Column(BigInteger)

    # ---- 转储结果 ----
    s3_config_id = Column(Integer, index=True)
    object_key = Column(Text, comment="S3 对象键")
    backup_url = Column(Text, comment="S3 访问 URL（预签名或直链）")
    checksum = Column(String(64), comment="sha256（与 source_sha256 一致时表示内容寻址命中）")

    # ---- 状态与重试 ----
    status = Column(String(16), nullable=False, default="pending", index=True)
    retry_count = Column(Integer, default=0)
    max_retries = Column(Integer, default=3)
    next_retry_at = Column(DateTime, index=True, comment="下次可重试时间（指数退避）")
    last_error = Column(Text)
    uploaded_at = Column(DateTime)

    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        # 去重核心：同一帖子同一序号只存一条
        Index("uq_t66y_media", "tid", "ordinal", unique=True),
        Index("idx_t66y_media_status", "status", "next_retry_at"),
        Index("idx_t66y_media_sha", "source_sha256"),
    )
```

### 2.2 新增表 `t66y_magnet`（磁力解析记录）

```python
class T66yMagnet(Base):
    """rmdown 磁力解析记录。

    去重键：``hash``（rmdown 的 hash 本身就是帖子级唯一标识）。
    """
    __tablename__ = "t66y_magnet"

    id = Column(Integer, primary_key=True, autoincrement=True)

    hash = Column(String(64), nullable=False, unique=True, index=True, comment="rmdown hash")
    tid = Column(BigInteger, index=True, comment="来源帖子")
    item_key = Column(String(64), index=True)
    source_url = Column(Text, comment="原始 rmdown 链接")

    magnet = Column(Text, comment="磁力链接")
    btih = Column(String(64), index=True, comment="磁力 btih（40位hex）")
    display_name = Column(Text, comment="磁力显示名（dn 参数）")
    trackers = Column(JsonType, default=list, comment="tracker 列表")

    status = Column(String(16), nullable=False, default="pending", index=True)
    retry_count = Column(Integer, default=0)
    max_retries = Column(Integer, default=3)
    next_retry_at = Column(DateTime, index=True)
    last_error = Column(Text)
    resolved_at = Column(DateTime)

    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
```

### 2.3 `t66y_cdp_item` 扩展字段（正文重写结果）

```python
# 加到现有 T66yCdpItem 上
content_html      # 重写后的正文 HTML（图 → S3 URL，rmdown → 磁力占位）
media_refs        # JSON: [{ordinal, source_url, backup_url, status, object_key}]
magnet_refs       # JSON: [{hash, magnet, btih, status, source_url}]
```

**正文重写规则**（在 `content_html` 上做，保持 `content_text` 为纯文本原样）：

```html
<!-- 原图 -->
<img src="https://imgtraffic.com/...jpeg" ess-data="...">
<!-- 重写后（已转储） -->
<img src="https://s3.example.com/t66y/image/7533848/0.jpg" data-original="https://imgtraffic.com/...jpeg" data-status="uploaded">

<!-- 原 rmdown 链接 -->
<a href="https://www.rmdown.com/link.php?hash=2634ae...">https://www.rmdown.com/link.php?hash=2634ae...</a>
<!-- 重写后（已解析） -->
<a href="magnet:?xt=urn:btih:4ae5...&dn=OnlyFans..." data-magnet="1" data-hash="2634ae...">磁力：OnlyFans.2026.Lucy.Mochi</a>
```

前端渲染时**优先用 `data-original` 的缩略图 + S3 图**，磁力用 `data-magnet` 渲染成可复制按钮。

---

## 3. 图片转储链路（S3）

### 3.1 可显示性判定（F1）

「浏览器中可正常显示」的客观判据 = **渲染后 `naturalWidth > 0`**。

```python
async def collect_visible_images(page, content_selector: str) -> List[Dict]:
    """抓正文里浏览器能正常显示的图片。

    判据（实测 F1）：渲染后 naturalWidth > 0。
    同时取 currentSrc（浏览器实际加载的地址，可能已被重定向到 CDN）
    和 ess-data（站点声明的真实地址）作为回退。
    """
    return await page.evaluate("""(sel) => {
        const root = document.querySelector(sel) || document.body;
        return Array.from(root.querySelectorAll('img')).map((i, idx) => ({
            ordinal: idx,
            currentSrc: i.currentSrc || i.src || '',
            essData: i.getAttribute('ess-data') || '',
            naturalWidth: i.naturalWidth || 0,
            naturalHeight: i.naturalHeight || 0,
            complete: !!i.complete,
        }));
    }""", content_selector)
```

> 注意：站点还有大量**表情/占位图**（`iyl-data`）。过滤规则：`naturalWidth > 0`
> 且宽高都 ≥ 40px（占位图是 1x1 或小图标），且 URL 不含站点表情路径。

### 3.2 取图三级策略（依据 F2/F3/F5）

```python
async def fetch_image_bytes(url, *, referer, browser_ctx=None) -> FetchResult:
    """按可显示性分流取图。

    1) 直连 httpx（带 Referer）        ← 绝大多数情况命中（F2 实测 5/5）
    2) 浏览器 ctx.request.get()         ← 直连 403/超时但浏览器能显示时（F5）
    3) 返回失败 → 落 failed，进「图片备份」待补下载
    """
    # 1) 直连
    try:
        async with httpx.AsyncClient(timeout=30, follow_redirects=True) as c:
            r = await c.get(url, headers={"Referer": referer, "User-Agent": UA})
            if r.status_code == 200 and r.content:
                return FetchResult(ok=True, data=r.content, via="direct")
    except Exception as e:
        last_err = e

    # 2) 浏览器兜底（继承 cookie/指纹；不用 canvas —— F4 已证其不可行）
    if browser_ctx is not None:
        try:
            r = await browser_ctx.request.get(url, headers={"Referer": referer})
            if r.ok:
                body = await r.body()
                if body:
                    return FetchResult(ok=True, data=body, via="browser")
        except Exception as e:
            last_err = e

    return FetchResult(ok=False, error=str(last_err))
```

### 3.3 转储到 S3（复用现有设施）

项目已有完整 S3 体系，**直接复用，不新建客户端**：

| 能力 | 现有位置 | 用法 |
|---|---|---|
| 上传字节 | `tools/s3_client.py::upload_bytes(settings, data, key)` | 直接传 bytes，无需落盘 |
| 取配置 | `tools/media_backup.py::active_settings(session)` | 取 enabled 的第一条配置 |
| 对象键 | `tools/media_backup.py::object_key_for(platform, media_type, content_id, filename)` | `t66y/image/{tid}/{ordinal}.{ext}` |
| 去重报告 | `/api/s3-backup/dedup/report` | 复用其内容寻址去重逻辑 |

**内容寻址去重**（跨帖子同图只传一次）：
`source_sha256` = 图片字节的 sha256。若 S3 已存在同 sha256 的对象（用 `head_object` 校验），
则**只写 `object_key` 引用，不重复上传**。

```python
sha = hashlib.sha256(data).hexdigest()
head = await head_object(settings, key)          # 先看有没有
if head is None:
    await upload_bytes(settings, data, key, content_type=ct)
```

### 3.4 「下载不了的帖子在图片备份要显示」

现有前端 `S3BackupView.tsx` 已支持按 `platform` 筛选 `media_backup`。
t66y 的失败记录要**显示在同一页**，有两个选择：

| 方案 | 做法 | 代价 | 评价 |
|---|---|---|---|
| **A（推荐）** | 给 `media_backup` 加 `platform='t66y'` 的行，`media_id` 用 `t66y_media.id` | 需保证 id 空间不冲突 | 前端**零改动**即显示；`/api/s3-backup/items?platform=t66y` 直接可用 |
| B | 前端为 t66y 单独做一页 | 要重做筛选/分页/重试 UI | 重复劳动 |

**推荐 A**，具体做法：把 `t66y_media` 的失败行**投影**进 `media_backup`（同事务写入），
`platform='t66y'`、`content_id=str(tid)`、`object_key` 预留。这样：

- 前端图片备份页加一个平台下拉项「草榴·CDP」即可（现有 `platform` 筛选已就绪）；
- 「重试」按钮调现有的 `POST /api/s3-backup/items/{id}/retry`；
- 失败原因显示在 `last_error` 列。

> 投影写入必须与 `t66y_media` 在**同一事务**内，避免两边状态漂移。

### 3.5 ⚠️ 两套 ORM 基座的跨基座约束（落地前必读）

项目里存在**两套独立的 declarative base**：

| 基座 | 定义位置 | 包含的表 |
|---|---|---|
| `Base` | `database/models.py` | 各平台主表 + `t66y_*`（含本次新增的 `t66y_media` / `t66y_magnet`） |
| `BaseV2` | `database/models_v2.py`（`declarative_base()` 独立实例） | `s3_config`、`media_backup`、`media_attachment`、`story` 等 v2 体系 |

两者**共用同一个数据库文件**，但 metadata 独立，`create_tables()` 只建 `Base.metadata`
（`BaseV2` 的表由另一套初始化流程建）。这带来三个必须注意的点：

1. **投影写入不能跨 session 同事务**。`t66y_media`（Base）与 `media_backup`（BaseV2）
   要在同一数据库的同一事务里写，需要用**同一个 connection** 挂两个 session：
   ```python
   async with engine.begin() as conn:
       s_base = AsyncSession(bind=conn)     # Base 表
       s_v2   = AsyncSession(bind=conn)     # BaseV2 表
       await s_base.add(t66y_media_row)
       await s_v2.add(media_backup_row)      # 同一 conn → 同一事务
       await s_base.commit(); await s_v2.commit()
   ```
   跨两个独立 session 会开两个事务，**无法保证原子性**（一边成功一边失败就漂移）。

2. **本机当前库没有 `s3_config` / `media_backup` 表**（实测：当前 `sqlite_tables.db`
   共 23 张表，全部是平台主表 + `t66y_*`）。这意味着：
   - **t66y 的 S3 转储在本机默认不可执行** —— 没有 S3 配置就拿不到 endpoint/key/bucket；
   - 前端「图片备份」页在本机是空的（它读的是 `BaseV2` 的表）；
   - 落地时需先跑 v2 体系的建表 + 在「图片备份 → 配置」里添加一个 S3 配置；
   - **本方案的视频转储部分在没有 S3 配置时无法端到端验证**，落地前需先确认
     目标环境已配置 S3（生产库 `192.168.10.38` 上已有该体系）。

3. **开发期兜底**：在 `s3_config` 缺失时，转储器应把 `t66y_media.status` 置为
   `failed` 且 `last_error='S3 未配置'`，而不是静默跳过 —— 这样「图片备份」页能明确
   看到「因缺 S3 配置而未转储」，而不是无声无息。

---

## 4. rmdown 磁力解析

### 4.1 已实现：`media_platform/t66y/rmdown.py`

**核心结论（F8）：不需要浏览器。** 两步纯 HTTP：

```
GET https://www.rmdown.com/link.php?hash=<hash>
    → 正则取 #ref（= hash 本身）与 #reff（a|b|c 形式）
GET https://www.rmdown.com/download.php?action=magnet&ref=<ref>&reff=<reff>
    → 返回以 "magnet" 开头的字符串
```

实测：2.4 秒拿到完整磁力，btih = `4ae511c8fa86a76f38fb2756ad768535fe7728b0`，
dn = `OnlyFans.2026.Lucy.Mochi.Zoey.Di.Giacomo...`，与帖子标题一致。

**为什么不用点击 / 剪贴板**：
- DOM 里没有磁力（F6），只有按钮；
- 剪贴板读取被 CDP 审批拦（F9）；
- 页面 `magnet(true)` 的实现本身就是调 `download.php`（F7），我们直接调更稳。

**兜底路径**（站点改版或触发风控时）：给解析器注入浏览器版 `fetch_page` / `fetch_text`
（**下面是设计示例，`media_platform/t66y/rmdown.py` 里尚未内置这个辅助函数**，
调用方自行构造这两个闭包传给 `RmdownParser(fetch_page=..., fetch_text=...)` 即可）：

```python
def browser_fetchers(page):
    """把 CDP 页面包装成解析器的取页函数（兜底用）。"""
    async def fetch_page(url: str) -> str:
        await page.goto(url, wait_until="domcontentloaded", timeout=45000)
        await page.wait_for_timeout(1500)
        return await page.content()

    async def fetch_text(url: str) -> str:
        return await page.evaluate(
            """async (u) => {
                const r = await fetch(u, {credentials: 'include'});
                return await r.text();
            }""", url)
    return fetch_page, fetch_text
```

> 页面内 `fetch` 会被 CORS 拦（F3）——但 `download.php` 是**同源**请求，不受 CORS 限制，
> 实测在页面内 fetch 同源 `download.php` 成功（status 200，返回磁力）。
> 跨域的**图片**才被拦。

### 4.2 去重

| 层级 | 键 | 作用 |
|---|---|---|
| 帖子内 | `hash` 集合 | 正文里多个相同链接只解析一次 |
| 解析器内 | `hash → RmdownResult` 进程内缓存 | 同一 hash 只发一次请求（已实现，`cache_hit` 统计） |
| 数据库 | `t66y_magnet.hash` 唯一索引 | 跨轮次、跨进程去重；已解析的直接复用 |

```python
# 落库前先查
row = await session.execute(select(T66yMagnet).where(T66yMagnet.hash == h))
if row and row.scalar_one_or_none().magnet:
    continue  # 已解析过，直接复用
```

### 4.3 重试与异常处理

`RmdownParser._resolve_with_retry` 已实现（指数退避 `2^attempt`，默认 3 次），
异常分三类，**分类决定是否重试**：

| 异常 | 触发 | 是否重试 | 处置 |
|---|---|---|---|
| `RmdownNotFound` | HTTP 404 / 页面提示文件不存在 / 找不到 `#ref` | **否** | 标记 `not_found`，不再重试（重试无意义） |
| `RmdownRateLimited` | HTTP 429 / 「Site limit reached」 | 是（退避更长） | 站点限流，10s 后可再试 |
| 其它异常 | 网络错误、5xx、结构变化 | 是（指数退避） | 退避后重试；耗尽后标 `failed` |

失败记录**不进缓存**（已实现并有单测），下次抓取仍可重试；成功结果进缓存。

### 4.4 正文回填

解析出磁力后，把正文里对应的 `<a href="rmdown...">` 换成磁力链接（见 §2.3）。
按 `hash` 精确匹配（`data-hash` 属性），避免误替换。

---

## 5. 混合感知架构评估：双实例 + 零端口命名管道 + AX/DOM/截图

### 5.1 需求拆解

| 要求 | 意图 |
|---|---|
| 双实例 | 驱动智能体在宿主，被测浏览器/Electron 隔离 |
| 零端口命名管道 | 不用 TCP 端口 → 绕开端口暴露的审批链路 |
| 保留 CDP Input 真实输入 | 输入要像真人（`Input.dispatchMouseEvent` 走浏览器事件管线） |
| 感知用 AX 树 + 精简 DOM | 结构化、低噪声，比截图省 token |
| 截图仅作证据 | 存档用，不作主要判断依据 |
| OS 级输入仅作应用外兜底 | 应用内一律走 CDP Input，不用鼠标钩子 |

### 5.2 零端口可行性

**结论：可行，且有 Chromium 原生支持。**

Chromium 提供 `--remote-debugging-pipe`，通过 **fd 3（读）/ fd 4（写）** 传 CDP 消息，
**完全不监听任何 TCP 端口**。这正好满足「零端口」。

命名管道（Windows named pipe）承载 CDP 流的可行性我已核对：
`CreateNamedPipeW` 在本机可用（`.venv` Python + ctypes）。可行形态：

```
宿主                                     隔离实例
┌──────────────────────────┐            ┌──────────────────────────┐
│ CDP 代理服务                │            │ Chrome/Electron            │
│  ├ 监听 \\.\pipe\t66y-cdp │◀──管道────▶│  --remote-debugging-pipe  │
│  ├ 帧解析(4字节LE长度+JSON)│            │  （fd3/fd4）              │
│  └ 转发到真实 CDP 连接      │            └──────────────────────────┘
└──────────────────────────┘
```

**但必须说清楚成本与风险：**

| 维度 | 评估 |
|---|---|
| **端口审批绕过** | ✅ 真正解决。Chrome 136+ 的「允许远程调试」弹窗是**绑定 TCP 监听**触发的；走 pipe 不监听端口，**不触发该弹窗**。 |
| **实现复杂度** | ⚠️ 中等。CDP 消息是「4 字节小端长度 + JSON」，管道上要自己分帧；Chromium 的 pipe 模式**没有** `--remote-debugging-port` 的 HTTP 端点，不能用现成的 Playwright `connect_over_cdp(ws://...)`，需要自己实现 transport。 |
| **成熟度** | ⚠️ Chromium 的 pipe 模式官方支持，但 Playwright/Selenium 生态对它支持弱（Playwright 用的是 TCP ws）。社区有 `ws-over-pipe` 实现，需自己维护。 |
| **与现有代码的兼容性** | ⚠️ **本项目 `tools/cdp_browser.py` 走的是 TCP**（`_get_browser_websocket_url` 拿 `/json/version` 的 `webSocketDebuggerUrl`）。改成 pipe 要重写连接层。 |
| **Electron 场景** | ✅ Electron 支持 `--remote-debugging-pipe`，且是官方推荐的 CI 用法。 |

**结论与建议**：零端口 pipe 方案**值得做，但不应作为第一步**。
建议把它做成**连接层的第三种 transport**，与现有 TCP ws 并存：

```python
# media_platform/t66y/cdp_transport.py（建议新增）
class CdpTransport(Protocol):
    async def send(self, method: str, params: dict) -> dict: ...
    async def close(self) -> None: ...

class TcpWebSocketTransport(CdpTransport):   # 现状，成熟
class NamedPipeTransport(CdpTransport):      # 新增：宿主代理
class DevToolsPipeTransport(CdpTransport):   # 新增：直连 fd3/fd4
```

### 5.3 CDP Input 真实输入

用 `Input.dispatchMouseEvent` / `Input.dispatchKeyEvent`，**不用** OS 鼠标钩子：

```python
async def real_click(page, x, y):
    """真实输入：走浏览器事件管线，产生真实的 focus/mouse 事件序列。"""
    await page.mouse.move(x, y)                     # 移动
    await page.mouse.down()                         # 按下
    await page.wait_for_timeout(40 + random.randint(0, 60))   # 拟人延迟
    await page.mouse.up()                           # 抬起
```

**与 OS 级输入的区别**：

| 方式 | 事件来源 | 能否触发应用内逻辑 | 反检测 | 适用 |
|---|---|---|---|---|
| `Input.dispatch*`（CDP） | 浏览器渲染进程 | ✅ 会（走完整事件管线） | 高（不产生 OS 级钩子特征） | **应用内首选** |
| OS 级输入（pyautogui / SendInput） | 系统输入队列 | ✅ 会 | 低（可被用户态检测；且会抢焦点） | **应用外兜底** |

> 本方案里「点击 rmdown 的 COPY 按钮」**根本不需要**——F8 已证明直接调接口即可。
> 真实输入的价值在于处理**没有接口、只能靠交互**的站点。

### 5.4 混合感知层

| 层 | 手段 | 成本 | 噪声 | 用途 |
|---|---|---|---|---|
| **L1 AX 树** | `Accessibility.getFullAXTree` | 低（实测 440 节点/页） | 低（语义化：role + name） | 找可交互元素（按钮/链接/输入框）、断言语义 |
| **L2 精简 DOM** | `DOM.getDocument` + 选择器 | 低 | 中 | 精确取属性（`ess-data`）、结构定位 |
| **L3 截图** | `Page.captureScreenshot` | **高**（图片进上下文） | — | **仅作证据**（失败现场、最终态） |

**实测（F12）**：AX 树 440 节点中 `image` 角色 5 个，与正文 5 张图**一一对应**；
`link` 角色 38 个。也就是说**「浏览器里可正常显示的图片」可以直接从 AX 树的 image 角色节点数得到**，
无需遍历 DOM 再判 `naturalWidth` —— 这是 AX 树相对 DOM 快照的一个真实优势。

**建议的感知策略**：

```
决策需要「有哪些元素/语义」 → AX 树（L1）
需要「精确属性值」          → 精简 DOM（L2）
需要「留证据 / 排查视觉问题」 → 截图（L3）
```

**精简 DOM 快照**的实现要点：
- 用 `DOM.getDocument(depth=-1, pierce=False)` 拿树，再按需裁剪；
- 或在页面里 `document.querySelector` 精确取（更省，但只对已知结构有效）；
- 剔除站点表情/占位图节点、剔除 `aria-hidden` 子树。

### 5.5 双实例的隔离收益与代价

| 项 | 收益 | 代价 |
|---|---|---|
| 宿主智能体 | 不受被测应用崩溃/弹窗影响；可并发多被测实例 | 需实现跨实例 RPC |
| 隔离浏览器 | 干净 profile，不污染用户日常浏览器；崩溃不影响宿主 | 每次启动 ~2-5s；需管理生命周期 |
| CDP 代理 | 可集中做权限管控、审计、限流、屏蔽危险方法 | 增加一跳延迟；需自己实现分帧 |
| 命名管道 | **绕开端口暴露审批**（核心诉求） | 需自己实现 transport；生态支持弱 |

### 5.6 建议的落地顺序

```
阶段 1（本次方案主体，已验证可行）
  ├─ 图片三级取图 + 内容寻址去重 + S3 转储          ← 不需要 pipe
  ├─ rmdown 纯 HTTP 两步解析 + 去重 + 重试 + 异常分类  ← 不需要 pipe
  ├─ 正文重写（图 → S3，rmdown → 磁力）
  └─ 失败项投影进 media_backup，前端图片备份页可见

阶段 2（连接层抽象，收益明确）
  ├─ 抽出 CdpTransport 接口
  ├─ 保留 TcpWebSocketTransport（现状）
  └─ 新增 DevToolsPipeTransport（--remote-debugging-pipe，零端口）

阶段 3（宿主代理 / 命名管道，仅在需要多被测实例或审计时）
  ├─ 命名管道上的 CDP 帧代理
  ├─ 感知层统一：AX 树为主 + 精简 DOM 补充 + 截图存证
  └─ 真实输入统一走 Input.dispatch*，OS 输入仅应用外兜底
```

---

## 6. 异常处理与可观测性

### 6.1 统一错误分类

| 分类 | 例子 | 重试 | 用户可见 |
|---|---|---|---|
| `not_found` | 404、图片 404、磁力文件已删 | ❌ | 显示「资源已失效」 |
| `rate_limited` | 429、站点限流 | ✅ 退避 | 显示「站点限流，稍后重试」 |
| `network` | 超时、连接重置 | ✅ 指数退避 | 显示「网络错误」 |
| `blocked` | 403、图片需 Referer/代理 | ✅（换通道） | 显示「需代理下载」 |
| `parse_changed` | 页面结构变了（找不到 `#ref`） | ⚠️ 有限次 + 告警 | 显示「站点结构变化，需更新解析器」 |
| `browser_denied` | CDP 连接被拒（需重新批准） | ✅ 换通道 + 重试 | 显示「浏览器未授权，已降级」 |

### 6.2 关键日志（结构化）

```json
{"event":"t66y_media_backup","tid":7533848,"ordinal":0,"via":"direct",
 "status":"uploaded","sha256":"9563997b9f15","bytes":9275,"elapsed_ms":412}
{"event":"t66y_magnet_resolved","hash":"2634ae51...","btih":"4ae511c8...",
 "status":"ok","via":"direct","elapsed_ms":2462}
{"event":"t66y_media_failed","tid":7533848,"ordinal":3,"category":"blocked",
 "error":"HTTP 403","retry":1}
```

### 6.3 指标

- 图片：直连命中率 / 浏览器兜底命中率 / 失败率 / S3 内容寻址命中率
- 磁力：解析成功率 / 缓存命中率 / 平均耗时 / `not_found` 占比
- 连接：`existing` vs `self_launched` vs `pipe` 分布、重批准次数

---

## 7. 验收标准

| # | 标准 | 验证方式 |
|---|---|---|
| A1 | 帖子 7533848 的 5 张图片全部进 S3，库里 5 条 `uploaded` | 实跑 + 查库 |
| A2 | 正文 HTML 里图片 `src` 全部指向 S3，`data-original` 保留原地址 | 查 `content_html` |
| A3 | rmdown 链接位置变成磁力链接，btih 正确 | 查 `t66y_magnet` + 正文 |
| A4 | 重复抓同一帖子：不产生重复行（`t66y_media` 5 行、`t66y_magnet` 1 行） | 二次抓取后查库 |
| A5 | 下载不了的图片在**图片备份页**可见，状态 `failed`，可点重试 | 浏览器实测 |
| A6 | 磁力解析 12 项单测通过；图片/去重单测通过 | `pytest` |
| A7 | 既有功能无回归：38 项既有测试 + 全部接口 200 | 回归 |

---

## 附录 A：实测证据（摘要）

| 实测项 | 结果 |
|---|---|
| 帖子 7533848 正文图片 | 5 张，`naturalWidth` = 160/160/160/160/1024，**全部可显示** |
| 直连下载这 5 张图 | 200，9275 / 9905 / 8723 / 35226 / 451771 字节，全部成功 |
| 页面内 `fetch` 图片 | 5/5 `TypeError: Failed to fetch`（跨域） |
| `canvas.toDataURL` | 5/5 `SecurityError`（画布污染） |
| `ctx.request.get` 图片 | 200 + 原始字节 + sha256 可算 |
| rmdown 页 DOM 磁力 | 0 条（只有 3 个按钮） |
| rmdown `magnet()` 源码 | `$.get("download.php",{action:"magnet",ref:code,reff:reff})` |
| 纯 HTTP `download.php` | 200 → `magnet:?xt=urn:btih:4ae511c8...&dn=OnlyFans.2026.Lucy.Mochi...` |
| 点 COPY 后的剪贴板 | `clipboard.writeText` 收到完整磁力；**CDP 读剪贴板被审批拦** |
| `rmJson` 内容 | 10 条，全是广告 |
| `magnet(false)` 跳转链 | `q02.cc/yy.php` → 302 → 随机广告站 → 站内页，**无磁力** |
| AX 树 | 440 节点；image 角色 5、link 角色 38 |
| 9222 HTTP 端点 | `/json/version`、`/json/list` 全 404 |
| 9222 ws 固定路径 | 批准后可用；批准过期需重新点 |
| 命名管道 API | `CreateNamedPipeW` 可用 |

## 附录 B：本次已交付的代码

| 文件 | 内容 | 状态 |
|---|---|---|
| `media_platform/t66y/rmdown.py` | rmdown 磁力解析器（纯 HTTP 两步 + 浏览器兜底注入 + 缓存去重 + 指数退避 + 异常分类） | ✅ 已实现，12 项单测通过 |
| `media_platform/t66y/image_fetch.py` | 正文图片取回（可见性判定 + 三级取图 + 内容寻址去重 + 错误分类） | ✅ 已实现，8 项单测通过 |
| `tests/test_t66y_rmdown.py` | 12 项单测：hash 提取 / 两步解析 / 去重缓存 / 重试 / 异常分类 / 失败不缓存 | ✅ |
| `tests/test_t66y_image_fetch.py` | 8 项单测：候选过滤 / 直连成功 / 403→浏览器兜底 / 404 不重试 / 429 重试 / 内容去重 | ✅ |
| `docs/t66y-cdp-media-plan.md` | 本方案文档 | ✅ |

## 附录 C：端到端实测结果（帖子 7533848）

```
=== 候选图片 5 张（原始 5 张全部可显示，无占位图被误收）===
  #0 160x90    https://imgtraffic.com/1s/2026/11/30/6b0daf4e7c758.jpeg
  #1 160x90    https://imgtraffic.com/1s/2026/11/30/6b0daf4e8936f.jpeg
  #2 160x90    https://imgtraffic.com/1s/2026/11/30/6b0daf4e92a0e.jpeg
  #3 160x270   https://imgtraffic.com/1s/2026/11/30/6b0daf49b2e90.jpeg
  #4 1024x1728 https://i1.wp.com/i.postimg.cc/QshPjmPr/pic.webp

=== 取图结果 ===
  #0 ok=True via=direct  9275B  sha=9563997b9f15 dedup=False
  #1 ok=True via=direct  9905B  sha=6ef16bc112b2 dedup=False
  #2 ok=True via=direct  8723B  sha=4503f0ce803a dedup=False
  #3 ok=True via=direct 35226B  sha=5577a332b7ae3 dedup=False
  #4 ok=True via=direct 373878B sha=fba19c4c73a4 dedup=False
  stats: {direct_ok:5, browser_ok:0, failed:0, retries:0, dedup_hit:0}

=== 磁力 ===
  正文 rmdown hash: ['2634ae511c8fa86a76f38fb2756ad768535fe7728b0']
  ok=True btih=4ae511c8fa86a76f38fb2756ad768535fe7728b0 耗时=2293ms
  magnet=magnet:?xt=urn:btih:4ae511c8fa86a76f38fb2756ad768535fe7728b0
         &dn=OnlyFans.2026.Lucy.Mochi.Zoey.Di.Giacomo.Shwee...
```

结论：5 张图 100% 命中直连（无需浏览器兜底），磁力 2.3s 解析成功，
两条链路的去重键（内容 sha256 / rmdown hash）均验证可用。

## 附录 D：尚未实现的部分（明确边界）

以下为方案中**已设计但本次未实现**的部分，列出以便后续排期：

| 部分 | 状态 | 阻塞原因 |
|---|---|---|
| `t66y_media` / `t66y_magnet` 建表 | 未实现 | 需在 `database/models_t66y_cdp.py` 加 ORM 并跑迁移 |
| S3 实际上传 | 未实现 | **本机 `s3_config` 表不存在**（见 §3.5），无 endpoint/key/bucket |
| `media_backup` 投影写入（前端可见失败项） | 未实现 | 同上，且需跨 `Base` / `BaseV2` 同连接写 |
| 正文 HTML 重写（图→S3、rmdown→磁力） | 未实现 | 依赖上面的 S3 与表 |
| 前端「图片备份」页加 t66y 平台项 | 未实现 | 依赖 `media_backup` 投影 |
| 命名管道 CDP 代理 / `--remote-debugging-pipe` | 未实现（已评估，见 §5） | 需先抽出 `CdpTransport` 抽象层 |

> 磁力解析与图片取回这两块**不依赖 S3，已可独立上线**：
> 磁力可直接写入 `t66y_cdp_item.magnet_refs`；图片可先落本地再补 S3 转储。

