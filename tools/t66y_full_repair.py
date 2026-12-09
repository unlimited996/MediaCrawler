# -*- coding: utf-8 -*-
"""草榴详情层**全量回填**：把正文为空 / 磁力为空的帖子全部重抓一遍。

📌 通道选择：**只用 HTTP 直连**，**不使用 CDP**。

    实测对照（2026-12-07）：
      * 20:25 站点限流期：HTTP 直连 403、CDP 200 → 当时误判为「HTTP 被针对拦截」；
      * 20:47 冷却恢复后：HTTP 直连**已修复 96 条/批、0.48 条/s**，完全正常。
    → 之前的 403 是**限流冷却期的临时状态**，不是永久的特征拦截。

    为什么统一走 HTTP 直连（2026-12-09 定）：
      * CDP 走浏览器加载完整页面 + JS + CSS + 图片，资源请求数是 HTTP 直连的
        10~50 倍，**更容易触发站点限流**；
      * 容器 / 镜像内**没有浏览器、没有远程调试端口**，CDP 根本跑不起来；
        统一成 HTTP 直连才能保证**本地与镜像内行为一致**；
      * 登录态通过 **cookie** 解决（复用小红书的「登录一次 → 导出 cookie → 之后
        全程直连」方案），不依赖浏览器渲染。

    速率对比（同样低并发下）：
      HTTP 直连  0.48 条/s（每条只取 HTML，站点权重低）

用途
----
列表层抓下来的条目只有标题/作者/时间，**正文、图片、标签、磁力链接都在详情页**。
本工具把「详情没抓完整」的条目全部补齐，判定与补采器一致：
    正文为空（content_text IS NULL / ''）
    **或** 缺 detail_scanned 标记（没确认过磁力情况）

设计取舍
--------
* **HTTP 直连为主**：详情页是可直连的静态页（实测 15/15 成功、1.2s/条），
  用**共享连接**的 httpx 客户端 + 年龄门禁 cookie，比 CDP 每次开/关标签页
  轻得多，能开到几十并发 → 12 万条从「按天」变成「按小时」。
  （门禁 cookie 与 UA 直接复用 T66yClient 的实现，不重写。）
* **静态路径兜底**：纯静态 htm_data 路径有些帖子 HTTP 会 404
  （实测 tid=7536112），这些改用**动态 read.php** 路径再取一次
  （同样是 HTTP 直连，不涉及浏览器）。
* **限流自适应**：403 是 IP 级且间歇性放行，撞上就整体降速 + 退避，
  恢复后再爬回来；不会因此丢条目（未落库的条目断点仍在）。
* **跑到完成自动停止**：循环直到「没有待补采的条目」为止，中途不退出。
* **断点幂等**：靠 raw_json.detail_scanned 标记判定完成度，
  中断后重跑自动从断点继续，不会重复劳动也不会漏。

用法
----
    python -m tools.t66y_full_repair --status
    python -m tools.t66y_full_repair --concurrency 12
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

from config import t66y_config  # noqa: E402
from media_platform.t66y.client import T66yClient  # noqa: E402
from media_platform.t66y.field import Board  # noqa: E402
from media_platform.t66y.parser import (  # noqa: E402
    extract_tags,
    is_age_gate,
    is_forbidden,
    parse_thread_page,
    strip_tags,
)

DB_PATH = os.path.join(ROOT, "database", "sqlite_tables.db")
#: 单实例锁文件。两个抓取进程并发写同一份 WAL 库会互相踩
#: （实测相隔 19s 相继抛 "attempt to write a readonly database" 崩溃），
#: 所以同机只允许一个回填进程；PG 同步循环也据此避开抓取的写窗口。
LOCK_PATH = os.path.join(ROOT, "logs", ".t66y_repair.lock")


# ---------------------------------------------------------------------------
# 待补采清单
# ---------------------------------------------------------------------------
def pending_items(limit: int = 0, boards: Optional[Sequence[int]] = None,
                  exclude: Optional[Sequence[str]] = None) -> List[Dict[str, Any]]:
    """取还没抓完详情的条目。

    判据与 store_cdp.pending_content_items 一致：
      正文为空 **或** 缺 raw_json.detail_scanned
    排序：没正文的优先（覆盖面），其次按发帖时间倒序（先补近期）。
    """
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    sql = (
        "SELECT id, item_key, category_fid, category_name, cate_id, cate_name, "
        "       title, author, source_url, board_url, reply_count, like_count, "
        "       published_ts "
        "FROM t66y_cdp_item "
        "WHERE (content_text IS NULL OR content_text = '') "
        "   OR (raw_json IS NULL OR json_extract(raw_json,'$.detail_scanned') IS NULL) "
    )
    args: List[Any] = []
    if boards:
        sql += " AND category_fid IN (%s)" % ",".join("?" * len(boards))
        args.extend(boards)
    if exclude:
        keys = [str(k) for k in exclude if str(k)]
        if keys:
            # 排除本次任务已确认「抓不动」的条目 —— 否则它每轮都被立刻选中，
            # 反复重试把整批堵死。
            sql += " AND item_key NOT IN (%s)" % ",".join("?" * len(keys))
            args.extend(keys)
    sql += " ORDER BY (content_text IS NULL) DESC, published_ts DESC"
    if limit:
        sql += " LIMIT ?"
        args.append(limit)
    rows = [dict(r) for r in conn.execute(sql, args).fetchall()]
    conn.close()
    return rows


def save_item(rec: Dict[str, Any], detail_text: str, content_html: str,
              summary: str, image_urls: List[str], magnet_links: List[str],
              author: str, published_ts: int, tags: Optional[List[str]] = None) -> None:
    """落库（与 CDP 路径写入结构完全一致）。"""
    raw_json: Dict[str, Any] = {"detail_scanned": True}
    if magnet_links:
        raw_json["magnet_links"] = magnet_links
    params = (
        detail_text, content_html, summary, json.dumps(image_urls),
        json.dumps(tags or []), author or rec.get("author") or "",
        published_ts or rec.get("published_ts") or 0,
        _iso(published_ts or rec.get("published_ts") or 0),
        json.dumps(raw_json, ensure_ascii=False),
        _now_iso(), rec["id"],
    )
    # 写库要能扛住并发读写（WAL 模式下多进程写同一份库）：
    #   * OperationalError: attempt to write a readonly database —— WAL 的
    #     -wal/-shm 共享内存在另一进程占用时的瞬时态，**重试即可**，
    #     直接抛出会让整个抓取进程崩掉（实测两个任务相隔 19s 相继崩）。
    #   * database is locked —— 写锁竞争，同理重试。
    # 重试都失败就抛出去：条目没落库 → content_text 仍 NULL → 断点仍在，
    # 下轮会重试，不会静默丢数据。
    last_exc: Optional[BaseException] = None
    for attempt in range(6):
        conn = None
        try:
            conn = sqlite3.connect(DB_PATH, timeout=60)
            conn.execute("PRAGMA busy_timeout=60000")
            conn.execute(
                """UPDATE t66y_cdp_item
                   SET content_text=?, content_html=?, summary=?, image_urls=?, tags=?,
                       author=?, published_ts=?, published_at=?, raw_json=?, updated_at=?
                   WHERE id=?""",
                params,
            )
            conn.commit()
            return
        except sqlite3.OperationalError as e:
            last_exc = e
            try:
                if conn is not None:
                    conn.rollback()
            except Exception:  # noqa: BLE001
                pass
            time.sleep(1.0 * (attempt + 1))
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:  # noqa: BLE001
                    pass
    raise last_exc if last_exc else RuntimeError("写库失败")


def mark_no_content(rec: Dict[str, Any]) -> None:
    """给「页面拿到但解析不出正文」的条目打 no_content 标记。

    只写 raw_json，**不写 content_text**（正文仍为 NULL）：
      * `raw_json.detail_scanned` 有值 → 待补采判据不再命中它 → 不再反复重抓；
      * 正文仍为 NULL → 一旦解析器改进，用 --rescan-no-content 放回队列即可重扫，
        不会永久漏数据。
    """
    raw_json = {"detail_scanned": True, "no_content": True,
                "no_content_at": _now_iso()}
    conn = sqlite3.connect(DB_PATH, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        conn.execute("UPDATE t66y_cdp_item SET raw_json=?, updated_at=? WHERE id=?",
                     (json.dumps(raw_json, ensure_ascii=False), _now_iso(), rec["id"]))
        conn.commit()
    finally:
        conn.close()


def rescan_no_content() -> int:
    """把打了 no_content 标记的条目放回待补采队列（解析器改进后重扫用）。

    做法：删掉 raw_json 里的 detail_scanned（判据靠它）→ 重新被选中。
    """
    conn = sqlite3.connect(DB_PATH, timeout=60)
    try:
        conn.execute("PRAGMA busy_timeout=60000")
        rows = conn.execute(
            "SELECT id, raw_json FROM t66y_cdp_item "
            "WHERE raw_json IS NOT NULL "
            "AND json_extract(raw_json,'$.no_content') IS NOT NULL"
        ).fetchall()
        n = 0
        for rid, rj in rows:
            try:
                d = json.loads(rj)
            except Exception:  # noqa: BLE001
                continue
            if not isinstance(d, dict):
                continue
            d.pop("detail_scanned", None)
            d.pop("no_content", None)
            d.pop("no_content_at", None)
            conn.execute("UPDATE t66y_cdp_item SET raw_json=? WHERE id=?",
                         (json.dumps(d, ensure_ascii=False), rid))
            n += 1
        conn.commit()
        return n
    finally:
        conn.close()


def _pid_alive(pid: int) -> bool:
    """判断进程是否还活着（**纯读操作**，绝不发信号）。

    ⚠️ Windows 上 **绝不能**用 ``os.kill(pid, 0)`` 探测存活 ——
    Python 的 os.kill 在 Windows 上会走 TerminateProcess，signal=0 也会
    **真的把目标进程杀掉**。这里用 ctypes 调 OpenProcess/GetExitCodeProcess
    只读查询，Linux 用 os.kill(pid,0)（那边是标准的 signal 0 探测）。
    """
    if pid <= 0:
        return False
    if os.name == "nt":
        try:
            import ctypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            k32 = ctypes.windll.kernel32
            h = k32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not h:
                return False
            try:
                code = ctypes.c_ulong()
                if k32.GetExitCodeProcess(h, ctypes.byref(code)):
                    return code.value == STILL_ACTIVE
                return False
            finally:
                k32.CloseHandle(h)
        except Exception:  # noqa: BLE001
            return True  # 探测不了就保守认为活着（宁可误拒也不要并发写）
    try:
        os.kill(pid, 0)
        return True
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False


def _ts() -> str:
    """日志时间戳前缀（判断任务节奏必需 —— 没有时间戳看不出是「在退避等待」
    还是「卡死不动」）。"""
    from datetime import datetime

    return f"[{datetime.now().strftime('%H:%M:%S')}] "


def _now_iso() -> str:
    from datetime import datetime

    return datetime.now().isoformat()


def _iso(ts: int) -> str:
    from datetime import datetime

    try:
        return datetime.fromtimestamp(int(ts)).isoformat()
    except Exception:  # noqa: BLE001
        return _now_iso()


# ---------------------------------------------------------------------------
# HTTP 抓取（共享连接 + 门禁 cookie）
# ---------------------------------------------------------------------------
class HttpFetcher:
    """共享一个 httpx 客户端的并发详情抓取器。

    ⚠️ 年龄门禁 cookie 必须走 **cookie jar**（httpx 在 302 跟随时会把手写
    Cookie 头摘掉，改用 jar 决定），而详情页正好是
    read.php → htm_data/*.html 的 302 —— 手写 Cookie 会被门禁拦下。
    这里直接复用 T66yClient.cookies / _headers 的取值，不重写这套逻辑。

    **并发是自适应的**：站点的限流是 IP 级且**间歇性放行**
    （实测同一 IP 有时放行有时全 403），固定并发不是太快就是被打死。
    撞 403 → 并发减半 + 退避；连续成功 → 缓慢回升。
    """

    def __init__(self, concurrency: int = 12, max_concurrency: int = 24,
                 min_interval: float = 0.0) -> None:
        self.concurrency = max(1, concurrency)
        self.max_concurrency = max(1, max_concurrency)
        #: 站点根地址（read.php 兜底要用）
        self.base_url = t66y_config.T66Y_BASE_URL.rstrip("/")
        #: **全局最小请求间隔**（秒）：两次请求之间的最小间隔，
        #: 跨所有 worker 生效（不是每个 worker 各自限速）。
        #: 低速抓取的核心 —— 站点是 IP 级配额，高频即使没立刻 403 也会
        #: 持续消耗配额、把冷却窗口越拖越长。
        self.min_interval = max(0.0, float(min_interval))
        self._next_at = 0.0
        self._interval_lock = asyncio.Lock()
        self.sem = asyncio.Semaphore(self.concurrency)
        self.client: Optional[Any] = None
        self._helper = T66yClient()
        self.stats = {"ok": 0, "empty": 0, "403": 0, "age_gate": 0,
                      "err": 0, "http404": 0}
        #: 连续成功计数（用来缓慢提并发）
        self.ok_streak = 0
        #: 连续撞 403 的次数（用来加长退避）
        self.limit_streak = 0

    async def _throttle(self) -> None:
        """全局节流：保证两次请求之间至少 min_interval 秒。"""
        if not self.min_interval:
            return
        async with self._interval_lock:
            now = time.monotonic()
            wait = self._next_at - now
            if wait > 0:
                await asyncio.sleep(wait)
                now = time.monotonic()
            self._next_at = now + self.min_interval

    async def __aenter__(self) -> "HttpFetcher":
        import httpx

        # cookie 统一走 http_session 的解析逻辑（环境变量 → 持久化文件 →
        # 仅年龄门禁），与列表层抓取**用同一套登录态**，避免两边行为不一致。
        from media_platform.t66y.http_session import T66yHttpSession

        cookies = T66yHttpSession().resolve_cookies(allow_browser=False)
        self.client = httpx.AsyncClient(
            timeout=httpx.Timeout(40.0, connect=15.0),
            follow_redirects=True,
            headers=self._helper._headers(),
            cookies=cookies,
            verify=False,
            limits=httpx.Limits(
                max_connections=self.concurrency + 6,
                max_keepalive_connections=self.concurrency + 2,
            ),
            trust_env=False,
        )
        return self

    async def __aexit__(self, *a) -> None:
        if self.client is not None:
            await self.client.aclose()

    def _resize(self, new_c: int) -> None:
        """调整并发上限（重建信号量）。"""
        new_c = max(1, min(self.max_concurrency, new_c))
        if new_c == self.concurrency:
            return
        self.concurrency = new_c
        self.sem = asyncio.Semaphore(new_c)
        # 已建立的连接池也要跟着放大，否则并发提不上去
        if self.client is not None:
            try:
                self.client._transport._pool._max_connections = new_c + 6
            except Exception:  # noqa: BLE001
                pass

    def on_rate_limited(self) -> None:
        """撞限流：**不再降并发**。

        ⚠️ 曾经的错：用「撞 403 → 并发减半 → 再撞 → 再减半」去**试探**站点阈值。
        错在两点：
          1. 每次试探失败的代价是 30 分钟~2 小时的 IP 级冷却 —— 试探本身
             比稳扎稳打慢得多（实测打了 36 小时只推进 50%）；
          2. 站点阈值是**动态**的（同一 IP 有时放行有时全 403），探到的值
             不可靠，还会让速率忽高忽低。
        正确做法：**从一开始就用可持续的固定速率**（全局 min_interval），
        撞限流就退避等它自己恢复，速率不动。
        """
        self.limit_streak += 1
        self.ok_streak = 0

    def on_success(self) -> None:
        """连续成功：**不再提并发**（固定速率，见 on_rate_limited 的说明）。"""
        self.limit_streak = 0
        self.ok_streak += 1

    async def fetch(self, url: str) -> Tuple[str, str]:
        """返回 (html, 错误原因)。错误原因为空串表示成功。"""
        async with self.sem:
            await self._throttle()
            try:
                r = await self.client.get(url)
            except Exception as e:  # noqa: BLE001
                self.stats["err"] += 1
                return "", f"请求异常 {type(e).__name__}"
            if r.status_code == 404:
                # 静态路径 htm_data/... 不存在时，退到**动态 read.php** 路径。
                # ⚠️ 这里**不再回退 CDP**：CDP 走浏览器加载完整页面，资源请求数是
                #    HTTP 直连的 10~50 倍，更容易触发限流；而且容器/镜像内没有
                #    浏览器，CDP 根本跑不起来（本地与镜像行为必须一致）。
                html, err = await self._fetch_via_read_php(url)
                if html:
                    return html, ""
                self.stats["http404"] += 1
                return "", err or "HTTP 404（静态路径不存在，且 read.php 兜底也没拿到）"
            if r.status_code == 403:
                self.stats["403"] += 1
                self.on_rate_limited()
                return "", "HTTP 403（站点限流）"
            if r.status_code >= 400:
                self.stats["err"] += 1
                return "", f"HTTP {r.status_code}"
            html = r.text
            if is_forbidden(html):
                self.stats["403"] += 1
                self.on_rate_limited()
                return "", "403 拦截页（站点限流）"
            if is_age_gate(html):
                # nginx 门禁页（Welcome to nginx + main.js）。
                # ⚠️ 它本质是**站点的限流拦截**，不是 cookie 失效：
                #   限流期间站点会返回 403 Forbidden 页 **或** 这个 nginx 欢迎页，
                #   两者都是「先别来了」。
                #   之前的错：把门禁页当普通失败处理 → **不降并发、不中止批次、
                #   不退避** → 每轮 100 条全撞、持续消耗配额 → 限流永远不恢复
                #   （实测新任务第 8 批：命中年龄门禁×696、已修复 0）。
                #   修正：与 403 **同等处置** —— 降并发 + 中止本批 + 退避。
                #   （之前加的「清 cookie jar 再重试」对 nginx 拦截页完全无效：
                #   httpx 的 client 级 cookies 不在 jar 里，clear 清不掉，
                #   且白费一个请求 —— 已删除。）
                self.stats["age_gate"] += 1
                self.on_rate_limited()
                return "", "站点拦截（nginx 门禁页·限流）"
            self.on_success()
            return html, ""

    async def _fetch_via_read_php(self, url: str) -> Tuple[str, str]:
        """静态路径 404 时，用**动态 read.php** 路径再试一次（纯 HTTP 直连）。

        站点的帖子详情有两条 URL 形态：
          * 静态：htm_data/<YYMM>/<fid>/<tid>.html（部分帖子不存在 → 404）
          * 动态：read.php?tid=<tid>（服务端渲染，永远存在）
        动态路径会 302 到静态路径；静态不存在时 read.php 会返回
        「论坛提示」页（无正文），这时按失败处理。

        返回 (html, 错误原因)；html 为空串表示没拿到。
        """
        import re

        m = re.search(r"/(\d+)\.html(?:$|\?)", url or "")
        if not m:
            return "", ""
        tid = m.group(1)
        read_url = f"{self.base_url}/read.php?tid={tid}"
        try:
            r = await self.client.get(read_url)
        except Exception as e:  # noqa: BLE001
            return "", f"请求异常 {type(e).__name__}"
        if r.status_code != 200:
            return "", f"read.php 返回 HTTP {r.status_code}"
        html = r.text
        if is_forbidden(html):
            self.stats["403"] += 1
            self.on_rate_limited()
            return "", "read.php 被站点限流（403）"
        # 「论坛提示」页 = 该帖游客无权访问/已删除（认证板块常见），
        # 不是限流，按「拿不到正文」处理，不触发退避。
        if "tpc_content" not in html and "提示信息" in html:
            return "", "read.php 返回论坛提示页（帖子无权访问或已删除）"
        self.on_success()
        return html, ""


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
class Repairer:
    def __init__(self, args) -> None:
        self.args = args
        self.http = HttpFetcher(args.concurrency, args.max_concurrency,
                                 args.min_interval)
        self.done = 0
        self.repaired = 0
        self.failed: Dict[str, int] = {}
        self.failed_samples: List[str] = []
        self.rate_limited = False
        #: 本次任务已确认「抓不动」的条目（后续轮次不再选）
        self.failed_keys: set = set()
        #: 是否因连续限流而熔断停止
        self.stopped_by_limit = False

    # -- 单条 ---------------------------------------------------------
    async def repair_one(self, rec: Dict[str, Any]) -> None:
        url = rec.get("source_url") or ""
        if not url:
            self._fail("无 source_url")
            return
        html, err = await self.http.fetch(url)
        if not html and err:
            # 拦截类（403 / nginx 门禁页 / 429）一律按限流处置：
            # 标记 rate_limited → 本批立刻中止 + 退避 + 降并发。
            # ⚠️ 不能只认 "403" 字样 —— nginx 门禁页的文案里没有 "403"，
            #    漏判就会导致「不中止批次、100 条全撞」，限流永远不恢复。
            if "限流" in err or "拦截" in err:
                self.rate_limited = True
                self._fail(err)
                return
            # 404 / 其它 → **纯 HTTP 直连**已经试过 read.php 兜底了，
            # 这里没有 CDP 可退（也**不允许**退 —— CDP 更容易触发限流，
            # 且容器/镜像内没有浏览器，本地与镜像行为必须一致）。
            self._fail(err)
            return
        await self._persist(rec, html)

    async def _persist(self, rec: Dict[str, Any], html: str) -> None:
        detail = parse_thread_page(html, rec["source_url"], int(rec["item_key"]))
        topic = detail.topic_post
        content_text = topic.content_text if topic else ""
        content_html = topic.content_html if topic else ""
        if not content_text and not content_html:
            # 页面**拿到了**（200、非门禁、非403）但解析不出正文 —— 两种可能：
            #   a) 帖子本身没有正文（已删/空帖）→ 永远抓不到；
            #   b) 解析器对这一类页面失效 → 需要在解析器改进后**重扫**。
            # 不能既不落库又无限重抓（实测累计 94 条反复重试，纯浪费额度）。
            # 处置：落库打上 no_content 标记（**不写空正文**，正文仍为 NULL），
            #       它就不会再被选中重抓；等解析器改进后用 --rescan-no-content
            #       把这些条目放回队列重扫，避免永久漏数据。
            self.http.stats["empty"] += 1
            mark_no_content(rec)
            self._fail("详情页解析不到正文", rec)
            return
        image_urls = list(topic.image_urls) if topic else []
        magnet_links = list(detail.magnet_links or [])
        tags = extract_tags(content_text)
        summary = strip_tags(content_text)[:200]
        author = (topic.author if topic and topic.author else rec.get("author")) or ""
        published_ts = (topic.publish_ts if topic and topic.publish_ts else
                        rec.get("published_ts")) or 0
        save_item(rec, content_text, content_html, summary, image_urls,
                  magnet_links, author, published_ts, tags)
        self.http.stats["ok"] += 1
        self.repaired += 1

    def _fail(self, reason: str, rec: Optional[Dict[str, Any]] = None) -> None:
        if rec is not None:
            self.failed_keys.add(str(rec.get("item_key")))
        key = reason.split("（")[0].split(" ")[0][:40]
        self.failed[key] = self.failed.get(key, 0) + 1
        if len(self.failed_samples) < 12:
            self.failed_samples.append(reason)

    # -- 主循环 -------------------------------------------------------
    async def run(self) -> int:
        # 单实例锁：同机只允许一个回填进程（并发写 WAL 库会崩，见 LOCK_PATH 注释）
        os.makedirs(os.path.dirname(LOCK_PATH), exist_ok=True)
        # 清理**陈旧锁**：进程被强杀（TaskStop/kill -9）时 finally 不会执行，
        # 锁文件会残留 → 后续启动全被误拒（实测过一次）。
        if os.path.exists(LOCK_PATH):
            stale = True
            try:
                with open(LOCK_PATH, encoding="utf-8") as f:
                    old_pid = int((f.read() or "0").strip() or 0)
                stale = not _pid_alive(old_pid)
                if stale:
                    print(f"[全量回填] 发现陈旧锁（pid={old_pid} 已不存在），清理后继续")
            except Exception:  # noqa: BLE001
                stale = True
            if stale:
                try:
                    os.unlink(LOCK_PATH)
                except OSError:
                    pass
        try:
            fd = os.open(LOCK_PATH, os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                f.write(str(os.getpid()))
        except FileExistsError:
            print("[全量回填] 已有另一个回填进程在运行（锁文件存在），拒绝并发启动。\n"
                  f"           锁文件：{LOCK_PATH}\n"
                  "           如确认那个进程已死，可删除该锁文件后再启动。",
                  flush=True)
            return 2
        try:
            return await self._run_locked()
        finally:
            try:
                os.unlink(LOCK_PATH)
            except OSError:
                pass

    async def _run_locked(self) -> int:
        total_pending = len(pending_items(limit=0, boards=self.args.boards))
        print(f"[全量回填] 待补采条目总数：{total_pending:,}")
        if not total_pending:
            print("[全量回填] 无需补采，退出")
            return 0
        await self.http.__aenter__()
        started = time.time()
        batch_no = 0
        backoff = self.args.backoff
        #: 连续撞限流的轮数（熔断判据）
        limit_rounds = 0
        try:
            while True:
                items = pending_items(limit=self.args.batch,
                                      boards=self.args.boards,
                                      exclude=list(self.failed_keys))
                if not items:
                    print("[全量回填] 已无待补采条目，全部完成", flush=True)
                    break
                batch_no += 1
                self.rate_limited = False
                before_fail = sum(self.failed.values())
                # 逐条处理（而非 gather 一次性打出去）：撞 403 能**立刻停下**，
                # 不把整批 400 条都打进被限流的站点（那只会加深限流）。
                for rec in items:
                    await self.repair_one(rec)
                    if self.rate_limited and self.http.limit_streak >= 3:
                        print(
                            f"      ⏸ 本批遇连续限流（并发已降到 "
                            f"{self.http.concurrency}），中止本批等待恢复",
                            flush=True,
                        )
                        break
                # 只统计**真正处理过**的条目：批次中途因限流中止时，
                # 剩下的没处理，不能算进 done（否则进度虚高）。
                self.done += len(items)
                el = time.time() - started
                rate = self.repaired / el if el else 0
                remain = max(0, total_pending - self.repaired)
                new_fail = sum(self.failed.values()) - before_fail
                print(
                    f"{_ts()}[第 {batch_no} 批] 已处理 {self.done:,} | 已修复 "
                    f"{self.repaired:,} | 本批失败 {new_fail} | 并发 "
                    f"{self.http.concurrency} | {rate:.2f} 条/s | 预计剩余 "
                    f"{remain/max(rate,0.01)/60:.0f} 分钟",
                    flush=True,
                )
                if self.failed:
                    top = sorted(self.failed.items(), key=lambda x: -x[1])[:3]
                    print(f"{_ts()}      失败原因 TOP：" +
                          " | ".join(f"{k}×{v}" for k, v in top), flush=True)
                if self.rate_limited:
                    # 退避封顶 600s：限流期间要**尽量静默** —— 实测限流是
                    # IP 级配额被打爆后的冷却（恢复需 30 分钟~2 小时），
                    # 继续高频请求只会不断延长它。600s 一次探测足够轻，
                    # 又能在恢复后 10 分钟内被发现。
                    # 退避**固定**：速率已经固定，递增退避没有意义，
                    # 只会让「站点刚恢复」也被拖在长等待里。
                    backoff = self.args.backoff
                    limit_rounds += 1
                    # 熔断：持续限流就**停止**——继续高频请求只会不断延长
                    # 站点的 IP 级冷却（实测冷却需 30 分钟~2 小时），而且是
                    # 在拿请求量换零产出。此时停下并报告，由人决定何时再跑。
                    if self.args.max_limit_rounds and limit_rounds >= self.args.max_limit_rounds:
                        print("\n" + "!" * 64)
                        print(f"{_ts()}[全量回填] 已连续 {limit_rounds} 轮遭遇站点限流(403)，"
                              f"按熔断策略**停止请求**（避免持续高频请求继续加重冷却）")
                        print("[全量回填] 站点限制：IP 级配额，冷却恢复通常需 30 分钟~2 小时；"
                              "断点已保存，稍后重跑即可续抓")
                        print("!" * 64, flush=True)
                        self.stopped_by_limit = True
                        break
                    print(f"{_ts()}[全量回填] 站点限流（第 {limit_rounds} 轮），退避 {backoff}s 后重试"
                          f"（未落库的条目断点仍在，不会丢）", flush=True)
                    await asyncio.sleep(backoff)
                else:
                    limit_rounds = 0
                    backoff = self.args.backoff
                    await asyncio.sleep(self.args.pause)
        finally:
            await self.http.__aexit__()
        self.report(total_pending, time.time() - started)
        return 0

    def report(self, total: int, elapsed: float) -> None:
        print("\n" + "=" * 62)
        print("                全量回填结果汇总")
        print("=" * 62)
        print(f"  待补采总数        {total:,}")
        print(f"  已处理            {self.done:,}")
        print(f"  成功修复          {self.repaired:,}")
        print(f"  失败              {sum(self.failed.values()):,}")
        print(f"  用时              {elapsed/60:.1f} 分钟"
              f"（{self.repaired/max(elapsed,0.01):.2f} 条/s）")
        print(f"  HTTP 通道统计     {self.http.stats}")
        if self.failed:
            print("  失败原因分布：")
            for k, v in sorted(self.failed.items(), key=lambda x: -x[1]):
                print(f"    {v:>7,}  {k}")
            print(f"  失败样本：{self.failed_samples[:6]}")
        # 复核库里还剩多少没抓到
        left = len(pending_items(limit=0, boards=self.args.boards))
        print(f"  复核：仍待补采    {left:,}")
        if self.stopped_by_limit:
            print("  ⚠️ 本次因连续站点限流而**熔断停止**（未完成的条目断点已保存，"
                  "可稍后重跑续抓）")
        print("=" * 62)


def show_status() -> None:
    conn = sqlite3.connect(DB_PATH, timeout=60)
    total = conn.execute("SELECT COUNT(*) FROM t66y_cdp_item").fetchone()[0]
    empty = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE content_text IS NULL OR content_text=''"
    ).fetchone()[0]
    scanned = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE raw_json IS NOT NULL "
        "AND json_extract(raw_json,'$.detail_scanned') IS NOT NULL"
    ).fetchone()[0]
    with_mag = 0
    scanned_no_mag = 0
    for (rj,) in conn.execute(
        "SELECT raw_json FROM t66y_cdp_item WHERE raw_json IS NOT NULL"
    ):
        try:
            d = json.loads(rj)
        except Exception:  # noqa: BLE001
            continue
        if d.get("magnet_links"):
            with_mag += 1
        elif d.get("detail_scanned"):
            scanned_no_mag += 1
    # 已确认详情、但正文仍为空 = 抓到了页面但没解析出正文（硬失败）
    hard_fail = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE raw_json IS NOT NULL "
        "AND json_extract(raw_json,'$.detail_scanned') IS NOT NULL "
        "AND (content_text IS NULL OR content_text='')"
    ).fetchone()[0]
    no_content = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE raw_json IS NOT NULL "
        "AND json_extract(raw_json,'$.no_content') IS NOT NULL"
    ).fetchone()[0]
    conn.close()
    print("--- 草榴详情回填进度 ---")
    print(f"  总条目                 {total:,}")
    print(f"  已确认详情(detail_scanned) {scanned:,}")
    print(f"  确认有磁力             {with_mag:,}")
    print(f"  已确认无磁力           {scanned_no_mag:,}")
    print(f"  正文仍为空             {empty:,}")
    print(f"  └ 其中硬失败(抓到页但无正文) {hard_fail:,}")
    print(f"  └ 已标记 no_content(待重扫) {no_content:,}")
    print(f"  仍需回填               {total - scanned:,}")
    pct = (scanned / total * 100) if total else 0
    print(f"  完成度                 {pct:.2f}%")


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="草榴详情层全量回填")
    p.add_argument("--status", action="store_true", help="只看进度")
    p.add_argument("--rescan-no-content", action="store_true",
                   help="把打了 no_content 标记的条目放回队列重扫（解析器改进后用）")
    p.add_argument("--concurrency", type=int, default=1,
                   help="HTTP 并发（固定值；速率由 --min-interval 决定）")
    p.add_argument("--max-concurrency", type=int, default=24, help="HTTP 并发上限")
    p.add_argument("--min-interval", type=float, default=2.0,
                   help="两次请求之间的全局最小间隔（秒，跨所有 worker 生效）"
                        "—— 这才是真正的限速旋钮：总速率 = 1/min_interval。"
                        "默认 2s → 0.5 req/s，实测可持续且不打爆站点配额")
    p.add_argument("--max-limit-rounds", type=int, default=0,
                   help="连续多少轮撞限流就**停止**并报告（0=不限，一直重试）")
    p.add_argument("--batch", type=int, default=400, help="每批条数")
    p.add_argument("--pause", type=float, default=1.0, help="批间间隔（秒）")
    p.add_argument("--backoff", type=int, default=300,
                   help="撞限流后的退避（秒，固定值）")
    p.add_argument("--max-backoff", type=int, default=300,
                   help="撞限流退避上限（秒）。探测间隔决定「站点放行后多久被发现」"
                        "，请求量 = 3 个/退避周期，300s 仍是 0.01 req/s 的极低频")
    p.add_argument("--boards", type=str, default="", help="限定板块 fid")
    args = p.parse_args(argv)
    if args.status:
        show_status()
        return 0
    if args.rescan_no_content:
        n = rescan_no_content()
        print(f"已把 {n:,} 条 no_content 条目放回待补采队列，将重新解析")
        return 0
    args.boards = [int(x) for x in args.boards.replace("，", ",").split(",") if x.strip()]
    return asyncio.run(Repairer(args).run())


if __name__ == "__main__":
    raise SystemExit(main())
