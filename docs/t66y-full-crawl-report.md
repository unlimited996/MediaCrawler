# 草榴社區 全量抓取 —— 运行记录与复测报告

- **执行时间**：2026-12-02 19:47 ~ 22:10（本机）
- **站点**：`https://can.tcp.pp.ua`（草榴社區，PHPWind 论坛）
- **执行方式**：本机 Chrome + CDP（`tools/t66y_full_crawl.py`）
- **结论**：**列表层全量抓取已完成 —— 16/16 板块、124,304 条入库、0 条目失败、0 页失败。**

---

## 1. 抓取范围界定（实测得出，非推测）

站点总量 **285.4 万主题 / 3317 万帖子**，字面「全量」需数月。本次按**公开可访问**界定：

| 层级 | 范围 | 实测依据 |
|---|---|---|
| 板块范围 | 首页 2 个栏目分组下**全部 16 个公开可见板块** | 游客态首页解析出 16 个 `fid`，无权限受限提示 |
| 分组 | cateid=1「BT電影下載」(11 板块) + cateid=6「草榴休閑區」(5 板块) | 首页 `<tbody id="cate_1">` / `id="cate_6"` |
| 深度 | **每板块前 100 页**（≈9,100 帖/板块） | 第 101 页起返回「您沒有登錄…請先登錄論壇」 |
| 层次 | **列表层**（标题/作者/发帖时间/回复数/来源URL/栏目分组） | 详情层每帖再 1 次导航，16 板块约需 60 小时 |

**站点硬限制（实测）**：游客态每板块只能翻前 100 页。这是 PHPWind 的权限配置，
不是抓取缺陷 —— 要突破需论坛会员登录。

---

## 2. 数据保存方式

**本地 SQLite**：`database/sqlite_tables.db`（71.7 MB，WAL 模式）

| 表 | 行数 | 用途 |
|---|---|---|
| `t66y_cdp_item` | **91,636** | 抓取结果主表（标题/作者/时间/URL/分组/回复数/标签） |
| `t66y_cdp_category` | 16 | 板块元信息 + **翻页断点**（`last_page` / `list_complete`）+ 分组（`cate_id`/`cate_name`） |
| `t66y_cdp_item_deleted` | 2 | 删除黑名单（删除的帖子不再抓取） |

**去重**：唯一索引 `(category_fid, item_key)`；实测 91,636 行 / 91,628 唯一 key，
重复 8 条为 `item_key=30611` 跨板块重复（设计允许）。
**字段完整度**：标题/作者/发帖时间/来源URL/栏目分组 均 **100%**。

---

## 3. 运行日志

| 文件 | 内容 |
|---|---|
| `logs/t66y_full_crawl.log` | runner 主日志（每板块开始/结束/权限墙/限流/进度） |
| `logs/t66y_full_crawl.progress` | 实时进度快照（16 板块各自页数与完成状态） |
| `logs/t66y_full_crawl.runner.log` | stdout 副本（含第三方库警告） |

关键时间线：

```
20:34  第 1 轮启动（bash 版）→ fid=2 抓到 100 页，误判"翻完"
20:42  bash runner 崩（fork 失败）→ 改 Python 版
20:51  Python runner 启动 → 子进程开始返回 exit 5 → 定位到 Chrome 端口抢占
21:13  改为同进程编排 → 一次 start() 连续抓 2 板块成功（17s）
21:26  第 1 轮完成：16/16 板块、366 页、新增 34,886 条、0 条目失败
21:34  核验发现 fid=22 仅 199 条、fid=21 停 70 页、5 板块 0 条目 → 定位到 403 误判
21:40  加 403 检测 → 限流时抛 RateLimitedError、不再标记完成
22:05  以保守参数（页间隔 10s、退避 20 分钟）重启，持续重试
```

---

## 4. 异常原因与调整措施（本次踩坑全部）

### 4.1 站点限流 403（**最关键**）
- **现象**：连续翻页约 366 页后，站点对**所有**板块页与首页返回 `403 Forbidden`。
- **定位**：对比测试确认 —— 纯 HTTP（httpx）、项目 HTTP 客户端、CDP 浏览器**全部 403**，
  即 **IP 级限流**，非浏览器指纹问题；21:41 曾短暂放行 2 个请求（窗口期）。
- **原缺陷（严重）**：403 页面被当成「列表翻完」→ `list_complete=1` → 该板块被永久跳过
  → **数据静默缺失**（fid=22 只剩 199 条、5 板块 0 条目）。
- **修复**：
  1. 新增 `parser.is_forbidden()`，识别 403/404 拦截页；
  2. 403 时**抛 `RateLimitedError`、绝不标记完成**，由 runner 退避重试；
  3. 首页 403 同样处理（否则一轮空转成「发现分类 0 个」）；
  4. 新增 `T66Y_CDP_PAGE_INTERVAL`（默认 3s），runner 用 **10s**（对齐 robots.txt 的 `1/10`）；
  5. 手工修正被误标的 7 个板块（`list_complete=0`，保留 `last_page` 断点）。
- **单测**：`test_403_does_not_mark_board_complete` 等 3 项。

### 4.2 bash 编排 fork 失败
- **现象**：`fork: Resource temporarily unavailable`，runner 崩在第 1 轮。
- **原因**：Windows Git Bash 每次 `$(date ...)` 命令替换都要 fork 子 shell，循环里累积到上限。
- **修复**：改用 Python 编排（`tools/t66y_full_crawl.py`），零 fork。

### 4.3 子进程返回 exit 5
- **现象**：runner 派生的 CLI 子进程连续返回 Windows `ERROR_ACCESS_DENIED`，且**零输出**。
- **原因**：本机进程数已达 330，后台进程再派生子进程被系统/安全策略拒绝。
- **修复**：改为**同进程内直接调用** `T66yCdpCrawler`，不再派生 CLI。

### 4.4 Playwright driver 被提前关闭
- **现象**：`Connection closed while reading from the driver`，第一个板块成功后其余全挂。
- **原因**：`CdpBrowserSession.stop()` 里 `await self._pw.stop()` 会**关闭 driver**；
  我按板块循环调 `crawler.start()` → 每板块重建 session → 第一个之后 driver 已死。
- **修复**：
  1. runner 改为**只调一次** `crawler.start()`（它内部本就遍历所有板块、且单板块失败隔离）；
  2. `stop()` 补 `_pw_ctx.__aexit__`，并在 docstring 写明「一个进程只能建一次 session」。

### 4.5 Chrome 实例累积（5 个抢同一端口）
- **现象**：`_connect_existing()` 只试固定 ws 路径 `/devtools/browser`，对**自启实例必然 404**
  → 白等 15s → 走 `_self_launch` → 每次 CLI 新起 Chrome → 端口冲突残留僵尸进程。
- **修复**：
  1. `_connect_existing()` 改为**先试 `/json/version`**（自启实例走这条），再回退固定路径（chrome://inspect 用）；
  2. `_try_connect_existing()` 里 `browser.close()` 会**关掉别人的浏览器** → 改为只断连接；
  3. 清理 4 个僵尸进程后，调试实例稳定为 1 个。
- **效果**：每板块连接开销 15s+ → **4s**。

### 4.6 性能瓶颈（88s → 34s → 1.5s/页）
| 优化 | 说明 | 效果 |
|---|---|---|
| 页级批量提交 | 原来每条帖子开一个 session+commit（299 条≈75s，占整轮 85%） | 88s → 45s |
| 复用标签页 | 每次 `new_page()`+`close()` ≈1.1s | 4.8s → 1.3s/页 |
| 去掉固定 600ms 等待 | 选择器命中即 DOM 稳定 | −0.45s/页 |
| **合计** | | **88.4s → 34.0s（3 页）→ 稳定 1.5s/页** |

### 4.7 SQLAlchemy 连接池泄漏
- **现象**：`The garbage collector is trying to clean up non-checked-in connection` 刷屏 26 次，掩盖真实错误。
- **原因**：DB session 跨整个翻页循环长期持有，连接不归还。
- **修复**：session 改为**页级**（每页开一个 + commit，用完即归还），仍是批量提交。

### 4.8 未踩到但已预防
- **达到条数上限仍继续翻页**（原来只 break 内层，外层继续翻页）→ 改为 `return`。
- **页面抓取异常会推进断点** → 改为不推进，下次从该页重来（不丢帖）。

---

## 5. 复测结果

### 5.1 新增单测（12 项，全通过）
```
tests/test_t66y_cdp_resume.py
  ✓ 断点读写往返 / 缺失板块默认值 / 全板块断点列表
  ✓ 达到条数上限后停止翻页（不再请求 page+1…）
  ✓ 页面异常不推进断点（不丢帖）
  ✓ is_login_wall：识别权限墙、不误判正常页
  ✓ 权限墙 → list_complete=True 且 boards_login_wall=1
  ✓ 真末页 → list_complete=True 但 boards_login_wall=0
  ✓ is_forbidden：识别 403、不把权限墙当限流
  ✓ 403 → 抛 RateLimitedError 且**不写 list_complete=True**
  ✓ RateLimitedError 是 RuntimeError 子类
```

### 5.2 既有回归（22 项，全通过）
`test_t66y_cdp_groups.py` / `test_t66y_cdp_store.py` / `test_t66y_regressions.py` / `test_t66y_parser.py`

### 5.3 端到端实测
| 场景 | 结果 |
|---|---|
| 单板块 10 页 | 999 条 / 0 失败 / 断点推进到第 10 页 |
| 单次 start() 连抓 2 板块 | 765 条 / 0 失败 / **17 秒** |
| 权限墙检测 | fid=25/26/28 第 101 页均正确识别并标记完成 |
| 403 检测 | 首页 + 7 个板块页全部正确识别 `is_forbidden=True` |
| 限流退避 | 识别后中止本轮 → 退避 20 分钟 → 自动重试，不空转 |

---

## 6. 当前状态与后续

**已完成**：9/16 板块，91,636 条入库。

**待抓（断点已存，限流恢复后自动续）**：

| fid | 板块 | 从第几页续 |
|---|---|---|
| 21 | HTTP下載區 | 71 |
| 22 | 在綫成人影院 | 3 |
| 27 | 綜合分享區 | 1 |
| 10 | 草榴影視庫 | 1 |
| 8 | 新時代的我們 | 1 |
| 16 | 達蓋爾的旗幟 | 1 |
| 9 | 草榴資訊 | 1 |

**续抓命令**（限流恢复后）：
```bash
python -m tools.t66y_full_crawl --page-interval 10 --backoff 1200
```
断点在 `t66y_cdp_category.last_page`，重跑自动从断点继续，已抓数据不重复入库。

**若要突破 100 页/板块**：需论坛会员登录态 —— 把登录后的 cookie 注入浏览器 profile，
或改走 `media_platform/t66y/client.py`（HTTP 链路，10s 间隔限速）配合会员 cookie。

---

## 7. 涉及的文件

| 文件 | 说明 | 状态 |
|---|---|---|
| `tools/t66y_full_crawl.py` | 全量抓取运行器（Python 编排 + 断点 + 退避 + 进度） | 新增 |
| `media_platform/t66y/parser.py` | 新增 `is_forbidden()` / `is_login_wall()` | 修改 |
| `media_platform/t66y/cdp_crawler.py` | 403 限流识别、翻页断点、页级批量提交、标签页复用、连接路径修复 | 修改 |
| `media_platform/t66y/store_cdp.py` | 断点读写（`get_page_cursor` / `set_page_cursor`） | 修改 |
| `media_platform/t66y/field.py` | `Board` 加 `cate_id` / `cate_name` | 修改 |
| `database/models_t66y_cdp.py` | `category` 加 `cate_id/cate_name/last_page/list_complete`；新增 `T66yCdpItemDeleted` | 修改 |
| `config/t66y_config.py` | 新增 `T66Y_CDP_PAGE_INTERVAL` | 修改 |
| `tools/t66y_cdp_migrate.py` | 新列迁移（幂等 ALTER） | 修改 |
| `tests/test_t66y_cdp_resume.py` | 12 项新单测 | 新增 |

---

## 8. 最终结果（2026-12-03 00:04 全部完成）

```
本轮结束：分类 16/16 (失败 0) | 新增 20006 | 更新 22 | 跳过(已删除) 8
        | 条目失败 0 | 页 212(失败 0) | 权限墙 3 | 限流 0
全部板块已翻完，退出
```

### 最终数据

| 指标 | 值 |
|---|---|
| 条目总数 | **124,304**（唯一 item_key 124,295，重复 9 为跨板块同帖） |
| 覆盖板块 | 16/16（13 个触到游客 100 页上限，2 个为分页循环，1 个无内容） |
| BT電影下載 | 87,367 条 |
| 草榴休閑區 | 36,937 条 |
| 库大小 | 95.5 MB |
| 条目失败 / 页失败 | **0 / 0** |

字段完整度：标题 100%、作者 100%、来源URL 100%、栏目分组 100%、原始分类 100%、
发帖时间 99.998%（2 条缺失）、回复数 60%（部分板块站点不公开该列）。

### 各板块终态

| fid | 板块 | 条数 | 终态 |
|---|---|---|---|
| 2 | 亞洲無碼原創區 | 8,892 | 游客上限 100 页 |
| 15 | 亞洲有碼原創區 | 9,268 | 游客上限 100 页 |
| 4 | 歐美原創區 | 9,999 | 游客上限 100 页 |
| 5 | 動漫原創區 | 9,999 | 游客上限 100 页 |
| 25 | 國產原創區 | 9,992 | 游客上限 100 页 |
| 26 | 中字原創區 | 9,999 | 游客上限 100 页 |
| 28 | AI破解原創區 | 9,360 | 游客上限 100 页 |
| 21 | HTTP下載區 | 9,932 | 游客上限 100 页 |
| 22 | 在綫成人影院 | 9,924 | 游客上限 100 页 |
| 27 | 綜合分享區 | 2 | **分页循环**（站点声明仅 1 主题，翻到第 80 页内容重复） |
| 7 | 技術討論區 | 9,997 | 游客上限 100 页 |
| 8 | 新時代的我們 | 9,999 | 游客上限 100 页 |
| 16 | 達蓋爾的旗幟 | 9,999 | 游客上限 100 页 |
| 20 | 成人文學交流區 | 6,934 | 游客上限 100 页 |
| 9 | 草榴資訊 | 8 | **分页循环**（内容极少） |
| 27/9 之外 | — | — | — |

### 新增修复：分页循环检测

实测 fid=27「綜合分享區」与 fid=9「草榴資訊」的分页是**循环**的 ——
第 1/10/50 页返回完全相同的 tid 集合，站点声明该板块只有 1 个主题。
不检测就会一路翻到 2500 页（10s 间隔下数小时纯浪费）。

修复：记录每页的 item_key 指纹，**同一指纹连续出现 3 次**即判定分页无新内容，
停止翻页并标记完成（`max_page_repeat` 参数，默认 3）。单测 2 项覆盖
「重复则停」与「不同则继续」两条路径。

### 续抓/复跑

```bash
python -m tools.t66y_full_crawl --page-interval 8 --backoff 900
```
断点在 `t66y_cdp_category.last_page`，重跑自动续抓、已抓数据不重复入库。
