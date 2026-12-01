# -*- coding: utf-8 -*-
"""草榴社區 —— 通过**本机浏览器（CDP）**抓取板块与帖子。

与 `media_platform/t66y/client.py` 的 HTTP 直连链路互补：
  * 直连链路要自己处理年龄门禁 cookie、限速、代理；
  * CDP 链路直接驱动用户已经打开远程调试的浏览器 —— 复用真实浏览器的
    Cookie（已过年龄门禁）、登录态与指纹，站点返回的就是真实页面。

工作方式：
  1. `CDPBrowserManager` 连上本机浏览器（默认 127.0.0.1:9222）；
  2. 新开一个标签页访问站点首页 → 解析出原始分类（板块）；
  3. 逐个分类打开板块列表页 → 解析帖子列表 → 抓帖子详情正文；
  4. 结果交给 store 落库（按 (category_fid, item_key) 去重）。

页面内容用 `page.content()` 取 DOM 快照，再交给已有的正则解析器 ——
解析逻辑与 HTTP 链路完全一致，不重复实现。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from tools import utils
from tools.cdp_browser import CDPBrowserManager

from config import t66y_config

from .parser import (
    extract_tags,
    is_age_gate,
    parse_board_threads,
    parse_boards,
    parse_homepage_groups,
    parse_thread_page,
    strip_tags,
)
from .field import Board, ThreadDetail, ThreadItem


@dataclass
class CdpCrawlStats:
    """一轮 CDP 抓取的统计。"""

    categories_found: int = 0
    categories_crawled: int = 0
    categories_failed: int = 0
    items_found: int = 0
    items_new: int = 0
    items_updated: int = 0
    items_failed: int = 0
    #: 因已被用户删除而跳过的帖子数
    items_skipped_deleted: int = 0
    pages_opened: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        data = {k: v for k, v in self.__dict__.items()}
        data["duration_sec"] = round((self.finished_at or time.time()) - self.started_at, 2)
        return data


class CdpBrowserSession:
    """本机浏览器会话（CDP）。

    连接策略是**三级降级**，保证链路在各种环境下都能跑通：

      1. 连接用户已开远程调试的浏览器（首选，复用真实登录态/指纹）；
      2. 用户浏览器拒绝连接时，自己拉起一个带 ``--remote-debugging-port``
         的浏览器实例（仍是 CDP，仍然走本机）；
      3. 都不行则抛错，由调用方决定是否回退到 HTTP 直连链路。

    负责：连接 → 开页 → 取 DOM → 关页。不负责业务解析。
    """

    def __init__(
        self,
        *,
        host: str = "",
        port: Optional[int] = None,
        headless: bool = False,
        connect_existing: bool = True,
        nav_timeout: float = 45.0,
        allow_self_launch: bool = True,
    ) -> None:
        self.host = host or t66y_config.T66Y_CDP_HOST
        self.port = int(port or t66y_config.T66Y_CDP_PORT)
        self.headless = headless
        self.connect_existing = connect_existing
        self.nav_timeout = nav_timeout
        #: 连不上用户浏览器时，是否自己拉起一个（CDP 模式下推荐开启）
        self.allow_self_launch = allow_self_launch
        self.manager: Optional[CDPBrowserManager] = None
        self.context = None
        self._pw = None
        self._pw_ctx = None
        #: 实际生效的连接方式：existing / self_launched
        self.mode = ""
        #: 站点域名（用于种年龄门禁 cookie）
        self.base_host = (t66y_config.T66Y_BASE_URL.split("//")[-1].split("/")[0]
                          or "can.tcp.pp.ua")
        #: 年龄门禁 cookie 是否已设置
        self._age_gate_ready = False

    async def start(self) -> None:
        """连接浏览器（优先连已有的，失败则自启一个）。"""
        from playwright.async_api import async_playwright

        self._pw_ctx = async_playwright()
        self._pw = await self._pw_ctx.start()

        errors: List[str] = []
        if self.connect_existing:
            try:
                await self._connect_existing()
                self.mode = "existing"
                await self._log_connected()
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"连接已开浏览器失败：{e}")
                utils.logger.warning(f"[t66y-cdp] {errors[-1]}")

        if self.allow_self_launch:
            try:
                await self._self_launch()
                self.mode = "self_launched"
                await self._log_connected()
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"自启浏览器失败：{e}")
                utils.logger.warning(f"[t66y-cdp] {errors[-1]}")

        await self.stop()
        raise CdpUnavailableError(self._hint(errors))

    async def _log_connected(self) -> None:
        info = await self.manager.get_browser_info() if self.manager else {}
        label = "用户已开浏览器" if self.mode == "existing" else "自启浏览器实例"
        utils.logger.info(f"[t66y-cdp] 已连接{label}：{info}")

    async def _connect_existing(self) -> None:
        """连接用户已开远程调试的浏览器。

        关键：Chrome 136+ 的 `chrome://inspect/#remote-debugging` 开启后，
        **HTTP 端点（/json/version、/json/list）全部 404**，但 WebSocket
        固定路径 `ws://host:port/devtools/browser` 是可用的（需要用户在
        弹出的确认框点允许）。

        所以这里不走项目 cdp_browser 的"先试 ws 失败再回落 /json/version"
        路径（那条路在本机必然失败并白等 60 秒），直接用短超时的 ws 直连。
        """
        ws_url = f"ws://{self.host}:{self.port}/devtools/browser"
        browser = await self._pw.chromium.connect_over_cdp(ws_url, timeout=15000)
        contexts = browser.contexts
        if not contexts:
            contexts = [await browser.new_context()]
        self.manager = CDPBrowserManager()
        self.manager.browser = browser
        self.manager.browser_context = contexts[0]
        self.manager.debug_port = self.port
        self.manager.connect_existing = True
        self.manager._keep_browser_open = True
        self.context = contexts[0]

    async def _self_launch(self) -> None:
        """自己拉起一个带调试端口的浏览器（复用项目的 BrowserLauncher）。

        先扫一遍常用调试端口：若已有**可用的**调试实例，直接连它，
        不再新起一个 —— 否则新实例会因为占用同一个 user-data-dir
        （profile 锁）而起不来。

        自启时用**独立的 profile 目录**（t66y_cdp_profile），避免和
        项目里其它平台（如 xhs）的浏览器数据目录互相抢锁。
        """
        for port in self._candidate_ports():
            if await self._try_connect_existing(port):
                utils.logger.info(f"[t66y-cdp] 复用已在运行的调试实例：{self.host}:{port}")
                return

        from tools.browser_launcher import BrowserLauncher

        launcher = BrowserLauncher()
        browser_path = launcher.detect_browser_paths()
        if not browser_path:
            raise RuntimeError("未检测到 Chrome/Edge 浏览器")
        port = self._free_port()
        profile_dir = Path(t66y_config.T66Y_CDP_USER_DATA_DIR)
        if not profile_dir.is_absolute():
            profile_dir = Path(__file__).resolve().parent.parent.parent / profile_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        utils.logger.info(
            f"[t66y-cdp] 自启浏览器：{browser_path[0]} 端口={port} profile={profile_dir}"
        )
        launcher.browser_process = launcher.launch_browser(
            browser_path=browser_path[0],
            debug_port=port,
            headless=self.headless,
            user_data_dir=str(profile_dir),
        )
        if not launcher.wait_for_browser_ready(port, timeout=60):
            raise RuntimeError(f"自启浏览器在 60s 内未就绪（端口 {port}）")

        self.manager = CDPBrowserManager()
        self.manager.launcher = launcher
        self.manager.debug_port = port
        self.manager.connect_existing = True
        self.manager._keep_browser_open = True
        # 自启实例（带 --remote-debugging-port）的 WebSocket 路径带 UUID，
        # 从 /json/version 取完整地址。
        ws_url = await self.manager._get_browser_websocket_url(port)
        browser = await self._pw.chromium.connect_over_cdp(ws_url, timeout=20000)
        contexts = browser.contexts
        self.manager.browser = browser
        self.manager.browser_context = contexts[0] if contexts else await browser.new_context()
        self.context = self.manager.browser_context

    def _free_port(self) -> int:
        """挑一个没人占的调试端口（从配置端口往后找）。"""
        import socket

        for port in self._candidate_ports():
            with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
                s.settimeout(1)
                if s.connect_ex((self.host, port)) != 0:
                    return port
        # 全被占 → 交给 BrowserLauncher 自己找
        return self.port

    def _candidate_ports(self) -> List[int]:
        """候选调试端口：配置的端口 + 紧接着的几个（避开占用）。"""
        base = self.port
        return [base + i for i in range(0, 5)]

    async def _try_connect_existing(self, port: int) -> bool:
        """尝试连某个端口上的调试实例，失败返回 False。

        两条路径都试（谁通用用谁）：
          1. WebSocket 固定路径 `/devtools/browser` —— Chrome 136+ 的
             `chrome://inspect` 模式只有这条能用（HTTP 端点全 404）；
          2. `/json/version` 取 `webSocketDebuggerUrl` —— 自启实例
             （带 `--remote-debugging-port`）用这条，路径带 UUID。
        """
        for ws_url in (f"ws://{self.host}:{port}/devtools/browser", None):
            try:
                if ws_url is None:
                    ws_url = await self._ws_url_for_port(port)
                    if not ws_url:
                        continue
                browser = await self._pw.chromium.connect_over_cdp(ws_url, timeout=8000)
                contexts = browser.contexts
                if not contexts:
                    await browser.close()
                    continue
                self.manager = CDPBrowserManager()
                self.manager.browser = browser
                self.manager.browser_context = contexts[0]
                self.manager.debug_port = port
                self.manager.connect_existing = True
                self.manager._keep_browser_open = True
                self.context = contexts[0]
                return True
            except Exception:  # noqa: BLE001
                continue
        return False

    async def _ws_url_for_port(self, port: int) -> Optional[str]:
        """取某端口的 CDP WebSocket 地址；取不到返回 None。"""
        import httpx

        try:
            async with httpx.AsyncClient(timeout=5) as client:
                r = await client.get(f"http://{self.host}:{port}/json/version")
                if r.status_code != 200:
                    return None
                url = r.json().get("webSocketDebuggerUrl")
                if not url:
                    return None
                # Chrome 回报的可能是 localhost，容器/多网卡场景要换成本机 host
                from urllib.parse import urlparse, urlunparse

                u = urlparse(url)
                if u.hostname in ("localhost", "127.0.0.1", "::1"):
                    url = urlunparse(u._replace(netloc=f"{self.host}:{u.port or port}"))
                return url
        except Exception:  # noqa: BLE001
            return None

    def _hint(self, errors: Sequence[str]) -> str:
        detail = "\n".join(f"  - {e}" for e in errors)
        return (
            f"无法连接本机浏览器 CDP（{self.host}:{self.port}）：\n{detail}\n"
            "请确认：\n"
            "  1. Chrome/Edge 已启动，且在 chrome://inspect/#remote-debugging "
            "勾选了「Allow remote debugging for this browser instance」\n"
            f"  2. 页面显示的端口与 T66Y_CDP_PORT（当前 {self.port}）一致\n"
            "  3. Chrome 136+ 起，远程调试连接需要用户在弹出的确认框中点击允许；\n"
            "     若浏览器拒绝连接，本程序会自动改用自己拉起的浏览器实例（--remote-debugging-port）"
        )

    async def fetch_html(self, url: str, *, wait_selector: str = "") -> str:
        """打开 URL 并返回渲染后的 HTML。

        年龄门禁：站点对未声明年龄的访问返回 nginx 欢迎页 + JS 挑战脚本。
        这里先用站点自己的 cookie（``ismob=0``）过门禁；拿不到就等
        挑战脚本执行完再重试一次。
        """
        if self.context is None:
            raise RuntimeError("浏览器会话未启动")
        page = None
        try:
            await self._ensure_age_gate()
            page = await self.context.new_page()
            html = await self._load(page, url, wait_selector)
            if is_age_gate(html):
                # 挑战脚本可能需要时间执行，等它跑完再刷新一次
                utils.logger.info(f"[t66y-cdp] 命中年龄门禁，等待 JS 挑战后重试：{url}")
                await page.wait_for_timeout(3000)
                html = await self._load(page, url, wait_selector)
            return html
        finally:
            if page is not None:
                try:
                    await page.close()
                except Exception:  # noqa: BLE001
                    pass

    async def _load(self, page, url: str, wait_selector: str) -> str:
        """导航 + 等待渲染 + 取 DOM。"""
        await page.goto(
            url, timeout=int(self.nav_timeout * 1000), wait_until="domcontentloaded"
        )
        if wait_selector:
            try:
                await page.wait_for_selector(wait_selector, timeout=8000)
            except Exception:  # noqa: BLE001 —— 站点改版时选择器可能失效，不中断
                utils.logger.warning(f"[t66y-cdp] 选择器未出现：{wait_selector}")
        # 站点有 JS 渲染的痕迹（时间戳替换成「19 年前」等），等一小会儿让 DOM 稳定
        await page.wait_for_timeout(600)
        return await page.content()

    async def _ensure_age_gate(self) -> None:
        """给站点种上年龄确认 cookie（幂等）。"""
        if self._age_gate_ready:
            return
        name, _, value = t66y_config.T66Y_AGE_GATE_COOKIE.partition("=")
        name = name.strip() or "ismob"
        value = value.strip() or "0"
        host = self.base_host
        try:
            await self.context.add_cookies([{
                "name": name,
                "value": value,
                "domain": host,
                "path": "/",
            }])
            self._age_gate_ready = True
        except Exception as e:  # noqa: BLE001
            utils.logger.warning(f"[t66y-cdp] 设置年龄门禁 cookie 失败：{e}")

    async def stop(self) -> None:
        """断开连接（不关闭用户的浏览器）。"""
        if self.manager is not None:
            try:
                await self.manager.cleanup(auto_close=False)
            except Exception:  # noqa: BLE001
                pass
            self.manager = None
        if self._pw is not None:
            try:
                await self._pw.stop()
            except Exception:  # noqa: BLE001
                pass
            self._pw = None


class CdpUnavailableError(RuntimeError):
    """本机浏览器 CDP 不可用。"""


class T66yCdpCrawler:
    """CDP 抓取编排：首页 → 分类 → 帖子列表 → 帖子详情 → 落库。"""

    def __init__(
        self,
        *,
        board_fids: Optional[Sequence[int]] = None,
        max_categories: int = 0,
        max_items_per_category: int = 0,
        max_board_pages: int = 1,
        include_content: bool = True,
        store=None,
    ) -> None:
        self.base_url = t66y_config.T66Y_BASE_URL
        self.board_fids = list(board_fids) if board_fids else None
        #: 本轮最多抓多少个分类（0 = 不限）
        self.max_categories = max_categories or 0
        #: 每个分类本轮最多抓多少条（0 = 不限）
        self.max_items_per_category = max_items_per_category or 0
        self.max_board_pages = max(1, max_board_pages)
        #: 是否抓帖子正文（False = 只抓列表层，快很多）
        self.include_content = include_content
        self.stats = CdpCrawlStats()
        self._store = store
        self._session: Optional[CdpBrowserSession] = None

    # ------------------------------------------------------------------
    async def start(self) -> CdpCrawlStats:
        """跑完一轮 CDP 抓取。"""
        from .store_cdp import T66yCdpStore

        store = self._store or T66yCdpStore()
        session = CdpBrowserSession(
            host=t66y_config.T66Y_CDP_HOST,
            port=t66y_config.T66Y_CDP_PORT,
            headless=t66y_config.T66Y_CDP_HEADLESS,
            connect_existing=t66y_config.T66Y_CDP_CONNECT_EXISTING,
            nav_timeout=t66y_config.T66Y_CDP_NAV_TIMEOUT,
        )
        self._session = session
        try:
            await session.start()
            boards = await self.discover_categories(session, store)
            self.stats.categories_found = len(boards)
            for idx, board in enumerate(boards):
                if self.max_categories and idx >= self.max_categories:
                    break
                try:
                    await self.crawl_category(session, store, board)
                    self.stats.categories_crawled += 1
                except Exception as e:  # noqa: BLE001 —— 单个分类失败不影响其它
                    self.stats.categories_failed += 1
                    utils.logger.warning(f"[t66y-cdp] 分类 fid={board.fid} 抓取失败：{e}")
        finally:
            self.stats.finished_at = time.time()
            await session.stop()
        utils.logger.info(f"[t66y-cdp] 本轮结束：{self.stats.to_dict()}")
        return self.stats

    # ------------------------------------------------------------------
    async def discover_categories(self, session: CdpBrowserSession, store) -> List[Board]:
        """首页 → 原始分类（板块）。"""
        html = await session.fetch_html(
            f"{self.base_url}/index.php", wait_selector="tr.tr3.f_one"
        )
        self.stats.pages_opened += 1
        if is_age_gate(html):
            raise CdpUnavailableError(
                "浏览器会话未通过年龄门禁（拿到的是欢迎页）。\n"
                "请在本机浏览器里打开一次 https://can.tcp.pp.ua/index.php，"
                "确认年龄提示后重试。"
            )
        boards = parse_boards(html, self.base_url)
        # 首页栏目分组（cateid）：「BT電影下載」「草榴休閑區」等 ——
        # 站点原版就是按这个分组的，前端照原样折叠展示。
        groups = parse_homepage_groups(html, self.base_url)
        fid_to_cate: Dict[int, tuple] = {}
        for g in groups:
            for b in g.get("boards", []):
                fid_to_cate[int(b["fid"])] = (int(g["cate_id"]), g.get("name") or "")
        skip_words = [
            w.strip()
            for w in t66y_config.T66Y_SKIP_BOARD_KEYWORDS.split(",")
            if w.strip()
        ]
        result: List[Board] = []
        for order, b in enumerate(boards):
            if self.board_fids is not None and b.fid not in self.board_fids:
                continue
            if any(w in b.name for w in skip_words):
                continue
            b.url = b.url or f"{self.base_url}/thread0806.php?fid={b.fid}"
            cid, cname = fid_to_cate.get(b.fid, (0, ""))
            b.cate_id = cid
            b.cate_name = cname
            result.append(b)
        # 分类落库（需要 DB session，单独开一次）
        async with store.session() as session:
            if session is not None:
                for order, b in enumerate(result):
                    await store.upsert_category(
                        session, b,
                        sort_order=order,
                        cate_id=b.cate_id,
                        cate_name=b.cate_name,
                    )
        utils.logger.info(
            f"[t66y-cdp] 发现分类 {len(boards)} 个（首页分组 {len(groups)} 个），"
            f"本次抓取 {len(result)} 个"
        )
        return result

    async def crawl_category(
        self, session: CdpBrowserSession, store, board: Board
    ) -> None:
        """抓一个分类：翻页 → 帖子列表 → 详情 → 落库。"""
        utils.logger.info(f"[t66y-cdp] 抓分类 fid={board.fid} {board.name}")
        crawled = 0
        # 已删除帖子的黑名单：这些帖子不再抓取（需求：删除后不再抓取该 id 的帖子）
        async with store.session() as db:
            deleted = await store.deleted_keys(db) if db is not None else set()
        if deleted:
            utils.logger.info(
                f"[t66y-cdp] 跳过已删除帖子 {len(deleted)} 个（黑名单）"
            )
        for page_no in range(1, self.max_board_pages + 1):
            url = f"{self.base_url}/thread0806.php?fid={board.fid}&search=&page={page_no}"
            html = await session.fetch_html(url, wait_selector="tr.tr3.t_one.tac")
            self.stats.pages_opened += 1
            items = parse_board_threads(html, self.base_url, board)
            if not items:
                break
            for item in items:
                if self.max_items_per_category and crawled >= self.max_items_per_category:
                    break
                # 黑名单命中 → 直接跳过，不再进详情页（省掉一次网络往返）
                if str(item.tid) in deleted:
                    self.stats.items_skipped_deleted += 1
                    continue
                self.stats.items_found += 1
                # 计数放在 try 之前：单条失败不能让它无限重来
                crawled += 1
                try:
                    await self._crawl_item(session, store, board, item)
                except Exception as e:  # noqa: BLE001
                    self.stats.items_failed += 1
                    utils.logger.warning(
                        f"[t66y-cdp] 帖子 tid={item.tid} 处理失败：{e}"
                    )

    async def _crawl_item(
        self, session: CdpBrowserSession, store, board: Board, item: ThreadItem
    ) -> None:
        """抓单条：详情页正文 → 落库（去重）。"""
        content_text = ""
        content_html = ""
        summary = ""
        image_urls: List[str] = []
        published_ts = item.publish_ts
        author = item.author
        source_url = item.url or f"{self.base_url}/read.php?tid={item.tid}"

        if self.include_content:
            detail: Optional[ThreadDetail] = None
            html = await session.fetch_html(
                source_url, wait_selector="div.tpc_content"
            )
            self.stats.pages_opened += 1
            detail = parse_thread_page(html, source_url, item.tid)
            topic = detail.topic_post
            if topic is not None:
                content_text = topic.content_text
                content_html = topic.content_html
                image_urls = topic.image_urls
                published_ts = topic.publish_ts or published_ts
                author = topic.author or author
            summary = strip_tags(content_text)[:200]

        async with store.session() as db:
            if db is None:
                return
            is_new = await store.upsert_item(
                db,
                item_key=str(item.tid),
                category_fid=board.fid,
                category_name=board.name,
                cate_id=board.cate_id,
                cate_name=board.cate_name,
                title=item.title,
                content_text=content_text,
                content_html=content_html,
                summary=summary or item.title[:200],
                author=author,
                tags=extract_tags(content_text),
                reply_count=item.reply_count,
                like_count=item.like_count,
                image_urls=image_urls,
                source_url=source_url,
                board_url=board.url,
                source_site=self.base_url,
                published_ts=published_ts,
                crawled_at=datetime.now(),
            )
            if is_new:
                self.stats.items_new += 1
            else:
                self.stats.items_updated += 1
