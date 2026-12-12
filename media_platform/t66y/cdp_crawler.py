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
import os
import sys
import time
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, TYPE_CHECKING

from tools import utils

from config import t66y_config

from .parser import (
    extract_tags,
    is_age_gate,
    is_forbidden,
    is_login_wall,
    parse_board_threads,
    parse_boards,
    parse_homepage_groups,
    parse_thread_page,
    strip_tags,
)
from .field import Board, ThreadDetail, ThreadItem

if TYPE_CHECKING:  # pragma: no cover —— 仅类型标注用，运行时不导入
    from tools.cdp_browser import CDPBrowserManager


def _cdp_manager():
    """**惰性**构造 CDPBrowserManager。

    ⚠️ 为什么必须惰性：`tools.cdp_browser` 在**模块级** import playwright，
    而 playwright 只在**真正要用浏览器**时才需要。
    现在抓取内容统一走 HTTP 直连（见 http_session.py），
    所以容器/镜像内**不必**安装 playwright 与 Chromium —— 镜像更小、启动更快，
    且本地与镜像内行为完全一致。

    只有「从浏览器导出 cookie」这一步才会走到这里（tools/t66y_export_cookies.py，
    本机专用，容器内不需要）。
    """
    from tools.cdp_browser import CDPBrowserManager

    return CDPBrowserManager()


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
    #: 增量模式下「已完整入库」而跳过详情页的帖子数
    items_skipped_known: int = 0
    #: 本轮补采（空正文/缺磁力）成功条数
    items_enriched: int = 0
    pages_opened: int = 0
    #: 抓取失败的页数（网络/解析异常）
    pages_failed: int = 0
    #: 命中游客权限墙的板块数（游客最多翻 100 页，需登录才能更深）
    boards_login_wall: int = 0
    #: 遭遇站点限流（403）的次数
    boards_rate_limited: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        data = {k: v for k, v in self.__dict__.items()}
        data["duration_sec"] = round((self.finished_at or time.time()) - self.started_at, 2)
        return data


async def _mark_no_content(item_key: Any) -> None:
    """给「详情页拿到但解析不出正文」的条目打 no_content 标记。

    只写 raw_json（detail_scanned + no_content + 时间戳），**不写正文**：
      * detail_scanned 有值 → 待补采判据不再命中 → 不再反复重抓；
      * 正文仍为 NULL → 解析器改进后可用
        `tools/t66y_full_repair --rescan-no-content` 放回队列重扫，不永久漏数据。

    实现：用 SQLAlchemy 按 item_key 更新，SQLite / PG 通用
    （raw_json 是 JsonType，赋 dict 而不是 JSON 字符串）。
    """
    from datetime import datetime

    from sqlalchemy import update

    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from database.models_t66y_cdp import T66yCdpItem
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return
    payload = {
        "detail_scanned": True,
        "no_content": True,
        "no_content_at": datetime.now().isoformat(),
    }
    try:
        async with AsyncSession(engine, expire_on_commit=False) as sess:
            await sess.execute(
                update(T66yCdpItem)
                .where(T66yCdpItem.item_key == str(item_key))
                .values(raw_json=payload)
            )
            await sess.commit()
    finally:
        await engine.dispose()


def start_page_for(incremental: bool, cursor: Dict[str, Any],
                   fill_missing: bool = False) -> int:
    """本板块从第几页开始翻。

    增量：永远从第 1 页开始 —— 新帖只会在列表最前面，
    从 last_page+1 续抓等于永远看不到新帖（2026-12-06 实测整轮 0 条）。
    补齐：也必须从第 1 页开始 —— 目的是「找出库里没有的」，
    只从断点往后翻会漏掉断点之前的历史缺失。
    全量续抓：从断点下一页继续。
    """
    if incremental or fill_missing:
        return 1
    return int((cursor or {}).get("last_page") or 0) + 1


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
        self.manager: Optional["CDPBrowserManager"] = None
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
        #: 复用的标签页（全量抓取时每页新建+关闭标签页是纯开销）
        self._page = None

    async def _profile_is_isolated(self) -> bool:
        """校验当前实例用的是**本项目独立 profile**，而不是用户的默认 profile。

        为什么必须校验：CDP 调试端口上跑的 Chrome 未必是本项目起的。
        端口（尤其 9222 这种常用端口）很容易撞上用户**自己**开的浏览器，
        连上去会连带继承它的登录态、扩展、以及各种弹窗
        （使用须知 / 年龄门禁 / 环境检测）—— 自动化时干扰极大，
        之前排查「页面为什么老弹窗」就是踩了这个。

        校验方式：打开 ``chrome://version``，读页面里的「配置文件路径」
        （``#profile_path``），与配置的 ``T66Y_CDP_USER_DATA_DIR`` 比对。
        读不到（页面结构变了 / 权限不足）时**按不隔离处理**（保守）。
        """
        if not t66y_config.T66Y_CDP_REQUIRE_ISOLATED_PROFILE:
            return True
        want = os.path.normcase(os.path.abspath(str(
            t66y_config.T66Y_CDP_USER_DATA_DIR
        )))
        try:
            page = await self.context.new_page()
        except Exception as e:  # noqa: BLE001
            utils.logger.warning(
                f"[t66y-cdp] 无法校验浏览器 profile（开页失败：{e}），按不隔离处理"
            )
            return False
        try:
            await page.goto("chrome://version", timeout=15000,
                            wait_until="domcontentloaded")
            actual = await page.evaluate(
                "() => { const el = document.getElementById('profile_path');"
                " return el ? (el.textContent || el.innerText || '') : ''; }"
            )
        except Exception as e:  # noqa: BLE001
            utils.logger.warning(
                f"[t66y-cdp] 读 chrome://version 失败（{e}），按不隔离处理"
            )
            return False
        finally:
            try:
                await asyncio.wait_for(page.close(), timeout=10)
            except Exception:  # noqa: BLE001
                pass
        actual = (actual or "").strip()
        if not actual:
            utils.logger.warning(
                "[t66y-cdp] chrome://version 没读到「配置文件路径」，按不隔离处理"
            )
            return False
        got = os.path.normcase(os.path.abspath(actual))
        ok = got == want or got.startswith(want + os.sep)
        if ok:
            utils.logger.info(f"[t66y-cdp] 浏览器 profile 校验通过：{actual}")
        else:
            utils.logger.warning(
                f"[t66y-cdp] 浏览器 profile 不是本项目的独立目录，放弃复用："
                f"实际={actual} 期望={want}"
                f"（连用户的默认浏览器会带来弹窗/登录态干扰）"
            )
        return ok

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

        两种模式的 ws 端点形态不同，两条都要试：
          * **自启实例**（`--remote-debugging-port`）：`/json/version` 可用，
            ws 地址带 UUID（`/devtools/browser/<uuid>`）。固定路径
            `/devtools/browser` 在这里返回 **404**。
          * **chrome://inspect 模式**（Chrome 136+）：HTTP 端点全 404，
            只有固定路径 `ws://host:port/devtools/browser` 可用
            （需要用户在弹出的确认框点允许）。

        早期版本这里**只试固定路径**，对自启实例必然 404 → 白等 15s 超时 →
        接着走 `_self_launch` → 每次 CLI 都新起一个 Chrome（端口冲突时
        残留一堆僵尸进程，2026-12-02 实测积到 5 个抢同一端口）。
        现在两条路径都试，且**先试 /json/version**（自启实例走这条，快且准）。
        """
        errors: List[str] = []
        for ws_url in (await self._ws_url_for_port(self.port),
                       f"ws://{self.host}:{self.port}/devtools/browser"):
            if not ws_url:
                continue
            try:
                browser = await self._pw.chromium.connect_over_cdp(ws_url, timeout=15000)
                contexts = browser.contexts
                if not contexts:
                    # ⚠️ 这里**不能** browser.close()：它是别人（用户/自启实例）
                    # 已经开着的浏览器，close 会把它整个关掉。
                    # 只断开我们的 CDP 连接即可。
                    try:
                        await browser.close()
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                if not contexts:
                    contexts = [await browser.new_context()]
                self.manager = _cdp_manager()
                self.manager.browser = browser
                self.manager.browser_context = contexts[0]
                self.manager.debug_port = self.port
                self.manager.connect_existing = True
                self.manager._keep_browser_open = True
                self.context = contexts[0]
                # profile 隔离校验：连上的必须是用本项目独立 profile 起的实例，
                # 否则会继承用户默认浏览器的弹窗/登录态/扩展（干扰自动化）。
                if not await self._profile_is_isolated():
                    try:
                        await browser.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self.manager = None
                    self.context = None
                    raise RuntimeError(
                        "连上的调试实例不是本项目的独立 profile，已断开（避免弹窗干扰）"
                    )
                return
            except Exception as e:  # noqa: BLE001
                errors.append(f"{ws_url}: {e}")
        raise RuntimeError("；".join(errors) or "无可用调试端点")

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
        browser_path, source = self._resolve_browser_path(launcher)
        if not browser_path:
            raise RuntimeError(self._no_browser_error())
        port = self._free_port()
        profile_dir = Path(t66y_config.T66Y_CDP_USER_DATA_DIR)
        if not profile_dir.is_absolute():
            profile_dir = Path(__file__).resolve().parent.parent.parent / profile_dir
        profile_dir.mkdir(parents=True, exist_ok=True)
        # 容器里没有 DISPLAY，非 headless 必然启不来
        headless = self._effective_headless()
        utils.logger.info(
            f"[t66y-cdp] 自启浏览器（{source}）：{browser_path} 端口={port} "
            f"headless={headless} profile={profile_dir}"
        )
        launcher.browser_process = launcher.launch_browser(
            browser_path=browser_path,
            debug_port=port,
            headless=headless,
            user_data_dir=str(profile_dir),
        )
        if not launcher.wait_for_browser_ready(port, timeout=60):
            raise RuntimeError(f"自启浏览器在 60s 内未就绪（端口 {port}）")

        self.manager = _cdp_manager()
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

    def _effective_headless(self) -> bool:
        """无图形环境（容器 / 无 DISPLAY）时强制 headless，否则浏览器起不来。"""
        if self.headless:
            return True
        if os.name == "nt" or sys.platform == "darwin":
            return False
        return not (os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY"))

    def _resolve_browser_path(self, launcher):
        """按优先级找可执行浏览器：env 指定 → 系统 Chrome/Edge → Playwright 自带 Chromium。

        镜像里没有 /usr/bin/google-chrome，但有 `playwright install chromium`
        装好的内核；原来只扫系统路径，于是报「未检测到 Chrome/Edge 浏览器」。
        返回 (路径, 来源说明)。
        """
        override = (os.getenv("T66Y_CDP_BROWSER_PATH")
                    or os.getenv("CDP_BROWSER_PATH") or "").strip()
        if override:
            if Path(override).exists():
                return override, "环境变量"
            utils.logger.warning(
                f"[t66y-cdp] T66Y_CDP_BROWSER_PATH={override} 不存在，继续自动探测")

        system_paths = launcher.detect_browser_paths()
        if system_paths:
            return system_paths[0], "系统安装"

        try:
            exe = self._pw.chromium.executable_path  # type: ignore[union-attr]
        except Exception as e:  # noqa: BLE001
            utils.logger.warning(f"[t66y-cdp] 取 Playwright Chromium 路径失败：{e}")
            exe = ""
        if exe and Path(exe).exists():
            return exe, "Playwright Chromium"
        return None, "未找到"

    def _no_browser_error(self) -> str:
        return (
            "无法拉起浏览器：未找到可用的 Chrome/Edge/Playwright Chromium。\n"
            "  已尝试：环境变量 T66Y_CDP_BROWSER_PATH / CDP_BROWSER_PATH、"
            "系统 Chrome/Edge、Playwright 自带 Chromium。\n"
            "  修复方式：\n"
            "    a) 指定可执行文件：T66Y_CDP_BROWSER_PATH=/path/to/chrome\n"
            "    b) 安装内核：playwright install chromium（镜像已内置，缺失时执行一次）\n"
            "    c) 连宿主机浏览器：T66Y_CDP_HOST=<宿主IP> T66Y_CDP_PORT=9222 并开启远程调试"
        )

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
                    # ⚠️ 不能 browser.close()：这是别人已经开着的浏览器实例，
                    # close 会把它整个关掉（自启实例被关 → 下次又要重起、
                    # 端口冲突残留僵尸进程）。只断开 CDP 连接。
                    try:
                        await browser.close()
                    except Exception:  # noqa: BLE001
                        pass
                    continue
                self.manager = _cdp_manager()
                self.manager.browser = browser
                self.manager.browser_context = contexts[0]
                self.manager.debug_port = port
                self.manager.connect_existing = True
                self.manager._keep_browser_open = True
                self.context = contexts[0]
                # profile 隔离校验（与 _connect_existing 同一套理由）：
                # 端口上跑的可能是用户自己的浏览器，连上去会继承它的弹窗/
                # 登录态/扩展。自启前的端口扫描同样不能放过这种情况。
                if not await self._profile_is_isolated():
                    try:
                        await browser.close()
                    except Exception:  # noqa: BLE001
                        pass
                    self.manager = None
                    self.context = None
                    continue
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

    async def fetch_html(self, url: str, *, wait_selector: str = "",
                         isolated: bool = False) -> str:
        """打开 URL 并返回渲染后的 HTML。

        年龄门禁：站点对未声明年龄的访问返回 nginx 欢迎页 + JS 挑战脚本。
        这里先用站点自己的 cookie（``ismob=0``）过门禁；拿不到就等
        挑战脚本执行完再重试一次。

        标签页复用：原来每次都 new_page() + close()，实测 new_page 约 1.1s
        —— 全量抓取要翻几万页，这部分是纯开销。现在复用同一个标签页，
        出错时丢弃重建（页面崩了/被关掉都能自愈）。

        ``isolated=True``：本次请求**独占**一个新标签页（用完关闭）。
        并发抓详情页时必须开这个 —— 否则多个协程共用同一个复用标签页，
        彼此的导航会互相打断（`net::ERR_ABORTED` /
        "Navigation ... is interrupted by another navigation"）。
        """
        if self.context is None:
            raise RuntimeError("浏览器会话未启动")
        await self._ensure_age_gate()
        # 页面被关掉（Target page/context/browser has been closed）是**瞬时**故障：
        # 复用标签页时偶发（别的标签页被关、CDP 重连等）。
        # 丢弃重建后重试一次即可自愈，不必让整条帖子失败。
        last_exc: Optional[Exception] = None
        for attempt in range(2):
            if isolated:
                # 独占标签页：并发时各协程互不干扰（用完即关）
                page = await self.context.new_page()
            else:
                page = await self._get_page()
            try:
                html = await self._load(page, url, wait_selector)
                if is_age_gate(html):
                    # 挑战脚本可能需要时间执行，等它跑完再刷新一次
                    utils.logger.info(f"[t66y-cdp] 命中年龄门禁，等待 JS 挑战后重试：{url}")
                    await page.wait_for_timeout(3000)
                    html = await self._load(page, url, wait_selector)
                return html
            except Exception as e:  # noqa: BLE001
                last_exc = e
                if not isolated:
                    # 标签页可能已崩/被关：丢弃，下次重新开
                    await self._drop_page()
                if attempt == 0 and not isinstance(e, RateLimitedError):
                    utils.logger.info(
                        f"[t66y-cdp] 页面异常，重建标签页后重试一次：{e}"
                    )
                    continue
                raise
            finally:
                if isolated:
                    try:
                        if not page.is_closed():
                            # close() 在页面还有进行中导航时可能挂住 →
                            # 必须限时，否则整个抓取会静默卡死
                            # （2026-12-05 实测：脚本卡了 2 小时无任何进展，
                            #   日志停在最后一次退避那一行）。
                            await asyncio.wait_for(page.close(), timeout=10)
                    except Exception:  # noqa: BLE001
                        pass
        raise last_exc if last_exc else RuntimeError("fetch_html 失败")

    async def _get_page(self):
        """取可复用的标签页（不存在则新建）。"""
        if self._page is not None:
            try:
                if not self._page.is_closed():
                    return self._page
            except Exception:  # noqa: BLE001
                pass
            self._page = None
        self._page = await self.context.new_page()
        return self._page

    async def _drop_page(self) -> None:
        """丢弃复用的标签页（出错时调用，下次会重建）。"""
        if self._page is None:
            return
        try:
            if not self._page.is_closed():
                await self._page.close()
        except Exception:  # noqa: BLE001
            pass
        self._page = None

    async def _load(self, page, url: str, wait_selector: str) -> str:
        """导航 + 等待渲染 + 取 DOM。"""
        resp = await page.goto(
            url, timeout=int(self.nav_timeout * 1000), wait_until="domcontentloaded"
        )
        # 站点限流时返回 403（nginx 拦截页）。这时**不要**等选择器 ——
        # 403 页里根本没有帖子行，等满 8 秒纯属浪费。
        # 直接把 HTML 交回去，让上层识别 403 并退避重试。
        if resp is not None and getattr(resp, "status", 0) == 403:
            return await page.content()
        if wait_selector:
            try:
                await page.wait_for_selector(wait_selector, timeout=8000)
            except Exception:  # noqa: BLE001 —— 站点改版时选择器可能失效，不中断
                utils.logger.warning(f"[t66y-cdp] 选择器未出现：{wait_selector}")
        # 站点有 JS 渲染的痕迹（时间戳替换成「19 年前」等）。
        # 等渲染稳定：选择器命中说明目标节点已就绪，再给一点余量让
        # 站点自己的 JS 把时间戳/计数替换完 —— 但别写死 600ms，
        # 全量抓取几万页时这 0.6s/页就是好几小时。
        await page.wait_for_timeout(150)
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
        """断开连接（不关闭用户的浏览器）。

        ⚠️ 这里会关闭 **Playwright driver**（`self._pw.stop()`）。
        所以**一个进程里只能建一次 session**：每建一次就 stop 一次，
        第二个板块开始就会报
        `Connection closed while reading from the driver`
        （2026-12-02 实测：按板块循环调 crawler.start() 就是这么挂的）。
        要跑多个板块，请在**同一次 start() 里**跑完（crawler.start()
        内部本来就会遍历所有板块），或复用同一个 session。
        """
        await self._drop_page()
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
        if self._pw_ctx is not None:
            try:
                await self._pw_ctx.__aexit__(None, None, None)
            except Exception:  # noqa: BLE001
                pass
            self._pw_ctx = None


class CdpUnavailableError(RuntimeError):
    """本机浏览器 CDP 不可用。"""


class RateLimitedError(RuntimeError):
    """被站点限流（403 Forbidden 等）。

    2026-12-02 实测：连续翻页过快后站点对所有板块页返回 403，
    约半小时后自动恢复 —— 是**临时**限流，不是永久封禁。
    所以遇到它必须：中断当前板块、**不标记完成**、退避后重试。
    """


class ContentParseError(RuntimeError):
    """详情页解析不到正文。

    抛它而不是落库空正文：断点判据是 `content_text IS NULL`，
    落空就等于把这一条标记成「已补采」、永远不再重试 → 数据静默缺失。
    """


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
        resume: bool = False,
        incremental: bool = False,
        fill_missing: bool = False,
        enrich_limit: int = 0,
        incremental_stop_after: int = 20,
        page_interval: Optional[float] = None,
        max_page_repeat: int = 3,
        detail_timeout: float = 90.0,
        store=None,
        cookies: Optional[Dict[str, str]] = None,
        request_interval: Optional[float] = None,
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
        #: 全量抓取的中断续抓（从 last_page+1 开始）。**增量模式忽略它**
        self.resume = resume
        #: 增量：从第 1 页扫，连续 N 条已完整入库即停（新帖永远在第 1 页）
        self.incremental = incremental
        #: **全量补齐**：把每个板块**所有页**都扫一遍，
        #: 但只对「库里没有 / 库里有但正文缺失」的条目开详情页。
        #:
        #: 为什么需要这个独立模式（不能直接用全量模式）：
        #   全量模式（incremental=False）会**无条件**给列表上每个条目
        #   开详情页 —— 12.5 万条 × 10s/条 ≈ **350 小时**，纯粹重复劳动，
        #   而且会把站点打限流。
        #:   增量模式虽然跳过已入库的，但它**只从第 1 页扫**，
        #:   第 2 页之后的历史缺失永远补不上。
        #: 补齐模式 = 全量翻页(找全) + 增量跳过(免重复)，
        #:   两者兼得：翻页成本低(列表页 10s/页)，详情页只花在缺失条目上。
        self.fill_missing = fill_missing
        #: 每轮先补采多少条「空正文/缺磁力」历史条目（0 = 不补）
        self.enrich_limit = max(0, int(enrich_limit or 0))
        #: 连续多少条「已完整」判定增量到头
        self.incremental_stop_after = max(1, int(incremental_stop_after or 20))
        #: 列表页之间的间隔（秒）—— 防站点限流（403）
        self.page_interval = max(0.0, float(page_interval or 0))
        #: **自适应间隔**：连续成功就加快，撞上 403 就减速。
        #: 站点限流阈值是动态的（实测同一 IP 有时放行有时全 403），
        #: 固定间隔不是快就是慢 —— 自适应能自动逼近阈值最大化吞吐。
        #: 同一页内容连续出现多少次就判定「分页失效」（防循环分页白翻几千页）
        self.max_page_repeat = max(1, int(max_page_repeat or 3))
        #: 单条详情抓取的整体限时（秒）—— 防止某个 await 挂死拖垮整个补采
        self.detail_timeout = max(30.0, float(detail_timeout or 90.0))
        #: **自适应间隔**：连续成功就加快，撞上 403 就减速。
        #: 站点限流阈值是动态的（实测同一 IP 有时放行有时全 403），
        #: 固定间隔不是快就是慢 —— 自适应能自动逼近阈值最大化吞吐。
        self._adaptive_min = 0.5
        self._adaptive_max = 30.0
        self._ok_streak = 0
        self._interval_lock = asyncio.Lock()
        self.stats = CdpCrawlStats()
        self._store = store
        self._session: Optional[Any] = None
        #: HTTP 直连用的额外 cookie（登录态）。**不使用浏览器**，
        #: cookie 来自环境变量 / 持久化文件 / 显式传入。
        self._extra_cookies: Dict[str, str] = dict(cookies or {})
        #: HTTP 直连的全局最小请求间隔（秒）；None → 用配置默认值
        self.request_interval: Optional[float] = request_interval

    # ------------------------------------------------------------------
    async def start(self) -> CdpCrawlStats:
        """跑完一轮抓取（**HTTP 直连**，自建 session，用完即销）。

        ⚠️ **不再使用 CDP**：
          * CDP 走浏览器加载完整页面 + JS + CSS + 图片，资源请求数是
            HTTP 直连的 10~50 倍，**更容易触发站点限流**；
          * 容器/镜像内没有浏览器、没有远程调试端口，CDP 根本跑不起来
            —— 统一走 HTTP 直连才能保证**本地与镜像内行为一致**。
          * 需要登录态时只从「浏览器导出 cookie」这一步借力（可选、一次性），
            抓取本身全程 httpx 直连，**任何情况下都不回退 CDP**。

        ⚠️ 一个进程里**只能调一次**：`session.stop()` 会关闭连接池，
        第二次 start() 可能拿到已失效的连接。
        要在同一个进程里跑多轮，请改用 `crawl_boards()` +
        外部自建并复用的 session（见 tools/t66y_full_crawl.py）。
        """
        from .http_session import T66yHttpSession
        from .store_cdp import T66yCdpStore

        store = self._store or T66yCdpStore()
        session = T66yHttpSession(
            base_url=self.base_url,
            request_interval=self.request_interval or None,
            cookies=self._extra_cookies or None,
        )
        self._session = session
        try:
            await session.start()
            # 每轮先补一批「已入库但正文为空 / 缺磁力标记」的历史条目。
            # 为什么必须独立于翻页：空正文的帖子可能在很深的页码，
            # 增量从头扫或全量受 max_board_pages 限制时都碰不到它们，
            # 只靠翻页永远补不上（2026-12-06 反馈「正文/磁力为空没被重抓」）。
            if self.enrich_limit:
                try:
                    done = await self.enrich_missing_content(
                        session, store, max_items=self.enrich_limit
                    )
                    self.stats.items_enriched = int(done or 0)
                    if done:
                        utils.logger.info(f"[t66y-cdp] 补采空正文/缺磁力 {done} 条")
                except RateLimitedError as e:
                    utils.logger.warning(f"[t66y-cdp] 补采遇限流，本轮跳过补采：{e}")
            await self.crawl_boards(session, store)
        finally:
            self.stats.finished_at = time.time()
            await session.stop()
        utils.logger.info(f"[t66y-cdp] 本轮结束：{self.stats.to_dict()}")
        return self.stats

    async def enrich_missing_content(
        self,
        session: Any,
        store,
        *,
        batch: int = 100,
        max_items: int = 0,
        newest_first: bool = True,
        category_fids: Optional[Sequence[int]] = None,
        progress_cb=None,
        concurrency: int = 1,
    ) -> int:
        """详情层补采：给**已入库但还没有正文**的帖子补详情页内容。

        为什么需要单独一层：
          * 列表层抓取只解析列表页 —— 有标题/作者/时间/回复数，但
            **正文、图片、标签、磁力链接都在详情页**，列表层拿不到；
          * 站点实测：详情页正文 HTML 里**直接就能提取 magnet: URI**
            （`magnet:?xt=urn:btih:...`），不需要额外的 rmdown 解析 ——
            一次详情页导航同时拿到正文 + 磁力 + 图片 + 标签。

        断点：判据是 `content_text IS NULL`，抓到正文后自动不再被选中，
        中断后重跑即从断点继续（无需额外进度表）。

        返回本次成功补采的条数。
        """
        done = 0
        # 本次最多补采多少条（0 = 不限）。用独立的 max_items，
        # 不复用 max_items_per_category（那是列表层「每板块上限」语义）。
        limit = max_items or 0
        workers = max(1, int(concurrency or 1))

        async def _one(rec: Dict[str, Any]) -> Tuple[int, Optional[Exception]]:
            board = Board(
                fid=rec["category_fid"],
                name=rec["category_name"],
                cate_id=rec["cate_id"],
                cate_name=rec["cate_name"],
            )
            item = ThreadItem(
                tid=int(rec["item_key"]),
                title=rec["title"],
                url=rec["source_url"],
                board_fid=rec["category_fid"],
                board_name=rec["category_name"],
                author=rec["author"],
                reply_count=rec["reply_count"],
                like_count=rec["like_count"],
                publish_ts=rec["published_ts"],
            )
            try:
                # isolated=True：并发时每条帖子独占一个标签页 ——
                # 否则多个协程共用同一个复用标签页，导航会互相打断
                # （net::ERR_ABORTED / "interrupted by another navigation"）。
                # 整体限时：任何一处 await 挂住都不能拖死整个补采。
                await asyncio.wait_for(
                    self._crawl_item(session, store, board, item,
                                     isolated=(workers > 1)),
                    timeout=self.detail_timeout,
                )
                return 1, None
            except RateLimitedError as e:
                return 0, e
            except Exception as e:  # noqa: BLE001
                self.stats.items_failed += 1
                utils.logger.warning(
                    f"[t66y-cdp] 详情补采失败 tid={rec['item_key']}：{e}"
                )
                return 0, e

        #: 本进程内确认「抓不动」的条目（详情页解析不出正文等）。
        #: 只在本次任务里排除，任务结束后下轮仍可重试（可能站点临时异常）。
        self._failed_keys: set = set()
        while True:
            if limit and done >= limit:
                break
            async with store.session() as db:
                if db is None:
                    break
                pending = await store.pending_content_items(
                    db, limit=batch, newest_first=newest_first,
                    category_fids=category_fids,
                    exclude_keys=list(self._failed_keys),
                )
            if not pending:
                break
            if limit and done + len(pending) > limit:
                pending = pending[: max(0, limit - done)]

            self.stats.items_found += len(pending)
            if workers == 1:
                for rec in pending:
                    if limit and done >= limit:
                        return done
                    await self._sleep_interval(self.page_interval)
                    ok, exc = await _one(rec)
                    if isinstance(exc, RateLimitedError):
                        await self._on_rate_limited()
                        raise exc
                    if ok:
                        await self._on_success()
                    if isinstance(exc, ContentParseError):
                        # 记入本进程失败集合，后续轮次不再选它：
                        # 否则它每轮都被立刻选中 → 反复重试堵死整批。
                        self._failed_keys.add(str(rec.get("item_key")))
                        try:
                            await _mark_no_content(rec.get("item_key"))
                        except Exception:  # noqa: BLE001
                            pass
                        utils.logger.warning(
                            f"[t66y-cdp] 详情补采解析失败（已标记 no_content，本次不再重试）"
                            f"tid={rec.get('item_key')}：{exc}"
                        )
                    done += ok
                    if progress_cb:
                        progress_cb(done, rec)
            else:
                # 并发：分片给 workers 个协程，每个协程串行自己的分片
                shards: List[List[Dict[str, Any]]] = [[] for _ in range(workers)]
                for i, rec in enumerate(pending):
                    shards[i % workers].append(rec)
                # ⚠️ 并发分支的进度回调以前**只在整批结束时调一次**（batch=100
                # 且每条约 6s → 要 5 分钟才有一条输出），而且传的是批末那条，
                # 看着像「有产出却没进度日志」。改成：每个分片**每成功一条**就回调，
                # 共享一个计数器 → 实时进度。
                counter = {"n": 0}

                async def _run_shard(shard):
                    return await self._shard_worker(
                        session, store, shard, self.page_interval,
                        progress_cb=progress_cb, counter=counter,
                    )

                results = await asyncio.gather(*[
                    _run_shard(shard) for shard in shards if shard
                ])
                for shard_done, shard_exc in results:
                    done += shard_done
                    if isinstance(shard_exc, RateLimitedError):
                        raise shard_exc
        return done

    async def _shard_worker(
        self, session: Any, store, shard, page_interval: float,
        progress_cb=None, counter: Optional[Dict[str, int]] = None,
    ) -> Tuple[int, Optional[Exception]]:
        """并发补采的一个分片（串行处理自己那批）。"""
        done = 0
        for rec in shard:
            await self._sleep_interval(page_interval)
            board = Board(
                fid=rec["category_fid"],
                name=rec["category_name"],
                cate_id=rec["cate_id"],
                cate_name=rec["cate_name"],
            )
            item = ThreadItem(
                tid=int(rec["item_key"]),
                title=rec["title"],
                url=rec["source_url"],
                board_fid=rec["category_fid"],
                board_name=rec["category_name"],
                author=rec["author"],
                reply_count=rec["reply_count"],
                like_count=rec["like_count"],
                publish_ts=rec["published_ts"],
            )
            try:
                await asyncio.wait_for(
                    self._crawl_item(session, store, board, item, isolated=True),
                    timeout=self.detail_timeout,
                )
                done += 1
                await self._on_success()
                # 实时进度回调（并发分支共用计数器）
                if progress_cb is not None:
                    counter["n"] += 1
                    try:
                        progress_cb(counter["n"], rec)
                    except Exception:  # noqa: BLE001
                        pass
            except RateLimitedError as e:
                await self._on_rate_limited()
                return done, e
            except ContentParseError as e:
                # 解析不到正文 → 不落库（content_text 保持 NULL）。
                # ⚠️ 必须记入失败集合：否则它每轮都被立刻选中 → 反复重试，
                #    把整批堵死（实测一个坏条目连续两轮各卡 3 分钟）。
                self.stats.items_failed += 1
                self._failed_keys.add(str(rec["item_key"]))
                # 再打 no_content 标记：写了 detail_scanned → 判据不再命中它，
                # 下一轮也不会被重新选中（帖子本身可能确实没正文/已删）。
                # 解析器改进后可用 tools.t66y_full_repair --rescan-no-content 重扫。
                try:
                    await _mark_no_content(rec["item_key"])
                except Exception:  # noqa: BLE001
                    pass
                utils.logger.warning(
                    f"[t66y-cdp] 详情补采解析失败（已标记 no_content，本次不再重试）"
                    f"tid={rec['item_key']}：{e}"
                )
            except Exception as e:  # noqa: BLE001
                self.stats.items_failed += 1
                utils.logger.warning(
                    f"[t66y-cdp] 详情补采失败 tid={rec['item_key']}：{e}"
                )
        return done, None

    async def _sleep_interval(self, base: float) -> None:
        """按当前自适应间隔等待（并发下用锁避免同时改）。"""
        async with self._interval_lock:
            interval = self.page_interval
        if interval:
            await asyncio.sleep(interval)

    async def _on_success(self) -> None:
        """连续成功 → 间隔缩小（下限 _adaptive_min）。"""
        async with self._interval_lock:
            self._ok_streak += 1
            if self._ok_streak >= 8 and self.page_interval > self._adaptive_min:
                self.page_interval = max(
                    self._adaptive_min, self.page_interval * 0.7
                )
                self._ok_streak = 0

    async def _on_rate_limited(self) -> None:
        """撞上 403 → 间隔放大（上限 _adaptive_max）。"""
        async with self._interval_lock:
            self._ok_streak = 0
            self.page_interval = min(self._adaptive_max, self.page_interval * 2 + 1)

    async def crawl_boards(self, session: Any, store) -> CdpCrawlStats:
        """用**已有 session** 跑一轮（不建也不销 session）。

        供长任务在同一进程里反复调用：session 只建一次，
        避免 Playwright driver 被 stop() 关闭后重建失败。
        """
        boards = await self.discover_categories(session, store)
        self.stats.categories_found = len(boards)
        for idx, board in enumerate(boards):
            if self.max_categories and idx >= self.max_categories:
                break
            try:
                await self.crawl_category(session, store, board)
                self.stats.categories_crawled += 1
            except RateLimitedError as e:
                # 限流：整个站点都被挡了，继续抓下一个板块也是 403。
                # 直接中止本轮，让上层退避后重来（断点已保留）。
                self.stats.boards_rate_limited += 1
                utils.logger.warning(f"[t66y-cdp] 站点限流，中止本轮：{e}")
                raise
            except Exception as e:  # noqa: BLE001 —— 单个分类失败不影响其它
                self.stats.categories_failed += 1
                utils.logger.warning(f"[t66y-cdp] 分类 fid={board.fid} 抓取失败：{e}")
        return self.stats

    # ------------------------------------------------------------------
    async def discover_categories(self, session: Any, store) -> List[Board]:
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
        # 首页本身也被限流时（403）：必须中止，不能当成「站点没有板块」。
        # 否则一轮什么都没抓到就结束 → 上层立刻进下一轮 → 高频空转，
        # 而且真正的原因（限流）被掩盖成「发现分类 0 个」。
        if is_forbidden(html) or not boards:
            if is_forbidden(html):
                self.stats.boards_rate_limited += 1
                utils.logger.warning(
                    "[t66y-cdp] 首页被站点限流（403），中止本轮并退避"
                )
                raise RateLimitedError("首页返回 403（站点限流）")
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
        self, session: Any, store, board: Board
    ) -> None:
        """抓一个分类：翻页 → 帖子列表 → 详情 → 落库。

        翻页断点：全站 285 万主题，一轮跑不完，中断后必须能从上次的位置继续。
        断点存在 t66y_cdp_category.last_page（已抓到的最大页码），
        list_complete=1 表示已翻到末页，下次直接跳过该板块。
        """
        utils.logger.info(f"[t66y-cdp] 抓分类 fid={board.fid} {board.name}")
        crawled = 0
        # 已删除帖子的黑名单：这些帖子不再抓取（需求：删除后不再抓取该 id 的帖子）
        # ⚠️ session 只能在它自己的 with 块里用。原来把 db 带到块外继续查游标，
        # 连接已归还却被继续使用，SQLAlchemy 会在 GC 时刷
        # 「non-checked-in connection ... will be terminated」并掐断连接。
        async with store.session() as db:
            deleted = await store.deleted_keys(db) if db is not None else set()

        # 翻页断点（只有**全量续抓**才用；增量/补齐模式必须从第 1 页开始）
        cursor = {"last_page": 0, "list_complete": False}
        if self.resume and not self.incremental and not self.fill_missing:
            async with store.session() as db_cursor:
                if db_cursor is not None:
                    cursor = await store.get_page_cursor(db_cursor, board.fid)
            if cursor.get("list_complete"):
                utils.logger.info(
                    f"[t66y-cdp] fid={board.fid} 全量抓取已完成（断点标记），跳过"
                )
                return
            if cursor.get("last_page"):
                utils.logger.info(
                    f"[t66y-cdp] fid={board.fid} 从第 {cursor['last_page'] + 1} 页续抓"
                )
        if deleted:
            utils.logger.info(
                f"[t66y-cdp] 跳过已删除帖子 {len(deleted)} 个（黑名单）"
            )
        # 增量模式：新帖永远出现在第 1 页，必须从头扫；last_page/list_complete
        # 都不能当「以后不用抓」的永久标记（2026-12-06 实测整轮 20s 抓 0 条，
        # 11 个板块全被判「已翻完」）。
        # 补齐模式同理：从第 1 页扫每一页，才能找出历史缺失。
        start_page = start_page_for(self.incremental, cursor, self.fill_missing)
        last_done = start_page - 1
        #: 连续「已完整入库」计数（增量到头判据）
        known_streak = 0
        # 已见过的页内容指纹（用于检测分页失效/循环）
        seen_page_keys: set = set()
        repeat_hits = 0
        # DB session **按页开**（页末 commit），不是整个板块共用一个。
        # 为什么不是板块级：长期持有一个 session 会让 SQLAlchemy 连接池
        # 一直挂着不归还，GC 时刷
        # 「The garbage collector is trying to clean up non-checked-in connection」
        # 警告（实测刷了 26 次，把真实错误都淹了）。
        # 为什么不是逐条开：逐条开+commit 时 299 条要 75s（占整轮 88s 的 85%），
        # 全量抓取根本跑不完。页级是折中：每页一次事务提交，连接用完即归还。
        for page_no in range(start_page, start_page + self.max_board_pages):
            url = f"{self.base_url}/thread0806.php?fid={board.fid}&search=&page={page_no}"
            # 页间隔：防站点限流（403）。不设间隔时连续翻页约 1.5s/页，
            # 跑满几个板块后站点会对所有板块页返回 403（2026-12-02 实测）。
            if self.page_interval and page_no > start_page:
                await asyncio.sleep(self.page_interval)
            try:
                t_page = time.time()
                html = await session.fetch_html(url, wait_selector="tr.tr3.t_one.tac")
                utils.logger.info(
                    f"[t66y-cdp] fid={board.fid} 第 {page_no} 页列表获取成功"
                    f"（{len(html)} 字节，耗时 {time.time() - t_page:.1f}s）"
                )
            except Exception as e:  # noqa: BLE001
                # 网络/解析异常：不推进断点，下次从这一页重来
                self.stats.pages_failed += 1
                utils.logger.warning(
                    f"[t66y-cdp] fid={board.fid} 第 {page_no} 页抓取失败：{e}"
                )
                break
            self.stats.pages_opened += 1
            items = parse_board_threads(html, self.base_url, board)
            if not items:
                # 空列表有三种原因，处置完全不同，**必须区分**：
                #   a) 403 限流 —— 站点暂时拦截，等会儿重试还能拿到。
                #      绝不能标记完成，否则该板块被永久跳过、数据静默缺失。
                #   b) 权限墙 —— 游客只能翻前 100 页，后面有内容但要登录。
                #   c) 真末页 —— 确实翻到底了。
                if is_forbidden(html):
                    self.stats.boards_rate_limited += 1
                    utils.logger.warning(
                        f"[t66y-cdp] fid={board.fid} 第 {page_no} 页被站点限流"
                        f"（403），**不标记完成**，稍后重试该板块"
                    )
                    raise RateLimitedError(
                        f"fid={board.fid} 第 {page_no} 页返回 403（站点限流）"
                    )
                if is_login_wall(html):
                    self.stats.boards_login_wall += 1
                    utils.logger.info(
                        f"[t66y-cdp] fid={board.fid} 第 {page_no} 页命中游客权限墙"
                        f"（站点限制：游客最多翻 100 页），该板块公开可访问部分已抓完"
                    )
                    async with store.session() as db_end:
                        await self._set_cursor(
                            store, db_end, board.fid,
                            last_page=last_done, list_complete=True,
                        )
                        if db_end is not None:
                            await db_end.commit()
                    break
                utils.logger.info(
                    f"[t66y-cdp] fid={board.fid} 第 {page_no} 页无内容，列表翻完"
                )
                async with store.session() as db_end:
                    await self._set_cursor(
                        store, db_end, board.fid,
                        last_page=last_done, list_complete=True,
                    )
                    if db_end is not None:
                        await db_end.commit()
                break
            # ---- 分页失效检测 ----
            # 有些板块的分页是「循环」的：无论翻到第几页，返回的帖子列表都
            # 是同一批（实测 fid=27「綜合分享區」：第 1/10/50 页都是同样 3 个 tid，
            # 站点声明该板块只有 1 个主题）。不检测就会一路翻到 2500 页，
            # 白白浪费几千次请求（10s 间隔下就是好几个小时）。
            # 判据：同一组 item_key 连续出现多次 → 分页已无新内容。
            page_keys = tuple(str(i.tid) for i in items)
            if page_keys in seen_page_keys:
                repeat_hits += 1
                if repeat_hits >= self.max_page_repeat:
                    utils.logger.info(
                        f"[t66y-cdp] fid={board.fid} 第 {page_no} 页内容与前面重复"
                        f"（连续 {repeat_hits} 次，{len(page_keys)} 帖），判定分页已无新内容，停止"
                    )
                    async with store.session() as db_end:
                        await self._set_cursor(
                            store, db_end, board.fid,
                            last_page=last_done, list_complete=True,
                        )
                        if db_end is not None:
                            await db_end.commit()
                    break
            else:
                repeat_hits = 0
            seen_page_keys.add(page_keys)
            # 本页哪些条目已「完整入库」（有正文 + 详情已扫过）。
            # 这类条目不必再开详情页。
            #   * 增量模式：连续命中到阈值即判定增量到头，停止翻页；
            #   * 补齐模式：命中只**跳过详情页**，**继续翻页**
            #     （翻页是「找全」的关键，必须扫完每一页）。
            known_complete: set = set()
            if self.incremental or self.fill_missing:
                async with store.session() as db_known:
                    if db_known is not None:
                        known_complete = await store.known_complete_keys(
                            db_known, board.fid, [str(i.tid) for i in items]
                        )

            # ── 增量模式的**板块结束判据**（页级判重）────────────────
            # 语义（需求原文）：「当某一页中出现已抓取过的数据时，视为该
            #   板块已抓取完毕，立即停止该板块并切换到下一个板块」。
            #
            # 为什么是**页级**而不是「逐条连续命中 N 条」：
            #   站点列表按发帖时间**倒序**（新→旧）。翻到某一页时若该页
            #   已经出现「以前抓过的条目」，说明再往后的页只会更旧 ——
            #   这个板块的新帖已经全部拿到，没有继续翻的必要。
            #   逐条判（连续 N 条）会误判：列表里混着置顶帖/回帖冒头，
            #   旧帖会零星插在新帖中间，连续判据要到攒够 N 条才停，
            #   反而多翻许多页、也容易在旧帖区里空转。
            #
            # ⚠️ 为什么不是「命中就立刻 return」（一字不改需求也会漏数据）：
            #   置顶帖会让**旧帖插在新帖中间**。实测 fid=22 第 1 页：
            #     第 1 位 = 新帖(tid=5877)
            #     第 2~6 位 = 已抓过的**置顶帖**
            #     第 7 位起 = 又是一批新帖
            #   若命中第一个已抓条目就 return，本页那 94 条新帖**全漏**。
            #   所以：命中即标记「本页之后不再翻页」，但**本页剩余新帖
            #   仍要抓完** —— 兼顾「不漏新帖」与「命中即停该板块」。
            #
            # 判重标识用「库中已存在」（不要求正文完整）：
            #   若用「完整入库」判，「有行但正文空」的条目永远命中不了，
            #   板块就停不下来。
            page_has_known = False
            if self.incremental:
                async with store.session() as db_exist:
                    if db_exist is not None:
                        existing = await store.known_existing_keys(
                            db_exist, board.fid, [str(i.tid) for i in items]
                        )
                if existing:
                    page_has_known = True
                    utils.logger.info(
                        f"[t66y-cdp] fid={board.fid} 第 {page_no} 页出现 "
                        f"{len(existing)} 条已抓取过的数据 → 判定该板块已抓完，"
                        f"抓完本页剩余新帖后停止翻页"
                    )

            # 本页数据落库：页级 session，用完即归还
            async with store.session() as db:
                for item in items:
                    if self.max_items_per_category and crawled >= self.max_items_per_category:
                        # 达到本板块上限 → **停止翻页**。
                        # 原来只 break 内层，外层还会继续翻 page_no+1、page_no+2…
                        # 每页一次网络往返，纯属浪费（全量抓取时这是数量级的浪费）。
                        utils.logger.info(
                            f"[t66y-cdp] fid={board.fid} 已达本轮上限 "
                            f"{self.max_items_per_category} 条，停止翻页"
                        )
                        await self._set_cursor(
                            store, db, board.fid, last_page=last_done
                        )
                        if db is not None:
                            await db.commit()
                        return
                    # 黑名单命中 → 直接跳过，不再进详情页（省掉一次网络往返）
                    if str(item.tid) in deleted:
                        self.stats.items_skipped_deleted += 1
                        continue

                    # 已完整入库的帖子跳过详情页（避免重复抓取）。
                    #   * 增量模式：页级判重已在上面把「命中已抓过数据」的页
                    #     整个拦下并结束该板块，走到这里说明本页全是新帖；
                    #     这里再命中 = 新帖但正文/磁力不全 → 仍要重抓详情。
                    #   * 补齐模式：只跳过详情页，**继续翻页**
                    #     （后面可能还有没入库的条目，必须扫完）。
                    if (self.incremental or self.fill_missing) \
                            and str(item.tid) in known_complete:
                        self.stats.items_skipped_known += 1
                        known_streak += 1
                        continue
                    known_streak = 0

                    self.stats.items_found += 1
                    # 计数放在 try 之前：单条失败不能让它无限重来
                    crawled += 1
                    try:
                        await self._crawl_item(session, store, board, item, db=db)
                    except Exception as e:  # noqa: BLE001
                        self.stats.items_failed += 1
                        utils.logger.warning(
                            f"[t66y-cdp] 帖子 tid={item.tid} 处理失败：{e}"
                        )
                # 本页处理完 → 推进断点（中断后从下一页继续）并提交本页数据
                last_done = page_no
                await self._set_cursor(store, db, board.fid, last_page=last_done)
                if db is not None:
                    await db.commit()
                # 增量：本页出现过已抓过的数据 → 该板块已抓完，
                # **不再翻下一页**，立即切到下一个板块。
                if page_has_known:
                    utils.logger.info(
                        f"[t66y-cdp] fid={board.fid} 该板块已抓取完毕"
                        f"（第 {page_no} 页命中已抓数据），切换下一板块"
                    )
                    return

    async def _set_cursor(
        self, store, db, fid: int, *, last_page: int, list_complete: bool = False
    ) -> None:
        """更新翻页断点 —— **增量模式一律不写**。

        为什么增量不能写断点（2026-12-06 实测踩过）：
          * 增量从第 1 页开始扫，只翻几页就「到头」，此时 ``last_done`` 是个
            很小的数（本轮扫过的页数）。写回去等于**把该板块全量抓取攒下的
            last_page 覆盖成 0~3**；
          * 于是之后跑全量时 ``start_page = last_page+1`` 又从第 4 页重来，
            而全量跑到第 101 页（游客权限墙）会把 last_page 设成 100 并标
            list_complete —— **增量与全量互相破坏断点**，表现为
            「怎么跑都拿不到完整数据」；
          * 实测生产库 fid=2 有 9131 条（全量早该到第 91 页左右），
            last_page 却被增量跑重置成 3。
        增量只是「扫新帖」，不推进全量断点 —— 断点只由全量模式维护。
        补齐模式同理：它也是「从第 1 页重扫全站」，写 last_page 会把
        全量攒的断点覆盖成补齐本轮翻的页数，两者互相破坏。
        """
        if self.incremental or self.fill_missing:
            return
        if db is None:
            return
        await store.set_page_cursor(
            db, fid, last_page=last_page, list_complete=list_complete
        )

    async def _crawl_item(
        self, session: Any, store, board: Board, item: ThreadItem,
        db=None, isolated: bool = False,
    ) -> None:
        """抓单条：详情页正文 → 落库（去重）。

        ``db`` 传入时复用外层 session（页级批量提交）；为 None 时自开一个。
        """
        content_text = ""
        content_html = ""
        summary = ""
        image_urls: List[str] = []
        video_urls: List[str] = []
        magnet_links: List[str] = []
        published_ts = item.publish_ts
        author = item.author
        source_url = item.url or f"{self.base_url}/read.php?tid={item.tid}"

        if self.include_content:
            detail: Optional[ThreadDetail] = None
            t_detail = time.time()
            html = await session.fetch_html(
                source_url, wait_selector="div.tpc_content", isolated=isolated
            )
            utils.logger.info(
                f"[t66y-cdp] tid={item.tid} 详情获取成功"
                f"（{len(html)} 字节，耗时 {time.time() - t_detail:.1f}s）"
            )
            # ⚠️ 403 必须在这里识别并抛出去 —— 不能静默往下走：
            # 403 页里没有帖子行，解析出来是空正文，落库后 content_text=''，
            # 而断点判据是 `content_text IS NULL` → 这一条会被当成
            # 「已补采」而**永远不再重试**，数据静默丢失。
            if is_forbidden(html):
                self.stats.boards_rate_limited += 1
                raise RateLimitedError(
                    f"tid={item.tid} 详情页返回 403（站点限流）"
                )
            self.stats.pages_opened += 1
            detail = parse_thread_page(html, source_url, item.tid)
            topic = detail.topic_post
            if topic is not None:
                content_text = topic.content_text
                content_html = topic.content_html
                image_urls = topic.image_urls
                video_urls = list(getattr(topic, "video_urls", []) or [])
                published_ts = topic.publish_ts or published_ts
                author = topic.author or author
            # 磁力链接：详情页正文 HTML 里**直接就有** magnet: URI
            # （`magnet:?xt=urn:btih:...`），不需要额外的 rmdown 解析。
            magnet_links = list(detail.magnet_links or [])
            summary = strip_tags(content_text)[:200]

        # 正文为空 → **不落库**（content_text 保持 NULL，断点才能重试）。
        # 落库空正文等于把这一条标记成「已补采」，而断点判据是
        # `content_text IS NULL` —— 一旦落空就永远不会再抓，
        # 数据静默缺失（实测踩过：403 页解析出空正文）。
        if self.include_content and not content_text and not content_html:
            raise ContentParseError(
                f"tid={item.tid} 详情页解析不到正文（content_text/content_html 皆空）"
            )

        raw_json = None
        # raw_json 记录详情层的抓取结论：
        #   magnet_links   —— 磁力链接列表（可能为空）
        #   detail_scanned —— true 表示「详情页已完整解析过，确认磁力情况」
        # 有了这个标记，补采器才能区分「确认无磁力」与「还没抓到磁力」——
        # 后者必须重抓（rmdown 形态的磁力曾经被漏解析过）。
        # ⚠️ 只在**真有磁力**时才写 magnet_links；无磁力也写 detail_scanned，
        #    这样「无磁力帖」不会被反复重抓。
        if self.include_content:
            raw_json = {"detail_scanned": True}
            if magnet_links:
                raw_json["magnet_links"] = magnet_links

        if db is not None:
            await self._save_item(db, store, board, item, content_text, content_html,
                                 summary, image_urls, published_ts, author, source_url,
                                 raw_json, video_urls)
            # ⚠️ **每条抓完立即提交**（页级 session 只是为了复用连接，
            # 不是为了攒一个大事务）。
            # 之前是「整页 100 条处理完才 commit」，而详情页每条要 10s
            # （robots.txt 1/10）→ 一页的事务要开 **十几分钟**。
            # 后果实测（2026-12-09）：
            #   * 抓取中途被 kill/断网 → 这一页已抓的几十条**全部丢失**，
            #     源库计数纹丝不动，日志却显示「已落库」，极具迷惑性；
            #   * 外部读源库看到的是旧数据，无法判断进度。
            # 逐条 commit 后：抓到即落盘，中断只丢当前这一条。
            await db.commit()
            return

        async with store.session() as own_db:
            if own_db is None:
                return
            await self._save_item(own_db, store, board, item, content_text, content_html,
                                  summary, image_urls, published_ts, author, source_url,
                                  raw_json, video_urls)

    async def _save_item(
        self, db, store, board: Board, item: ThreadItem,
        content_text: str, content_html: str, summary: str,
        image_urls: List[str], published_ts: int, author: str, source_url: str,
        raw_json: Optional[Dict[str, Any]] = None,
        video_urls: Optional[List[str]] = None,
    ) -> None:
        """把一条帖子落库（去重），并把正文视频登记到 S3 转储队列。"""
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
            video_urls=video_urls,
            source_url=source_url,
            board_url=board.url,
            source_site=self.base_url,
            published_ts=published_ts,
            crawled_at=datetime.now(),
            raw_json=raw_json,
        )
        if is_new:
            self.stats.items_new += 1
        else:
            self.stats.items_updated += 1
        utils.logger.info(
            f"[t66y-cdp] tid={item.tid} 已落库"
            f"（{'新增' if is_new else '更新'}，累计新增 {self.stats.items_new}）"
        )
        await self._enqueue_videos(db, str(item.tid), video_urls, source_url)

    async def _enqueue_videos(
        self, db, tid: str, video_urls: Optional[List[str]],
        page_url: str = "",
    ) -> None:
        """把正文视频登记到 `video_asset`（复用小红书的 S3 转储链路）。

        只写一行、**不发任何视频请求**，所以不会拖慢抓取节奏（站点
        robots.txt 声明 1/10）。真正的下载 → 转码 H.264/AAC → 上传
        `videos` 桶由 library 的批处理（tools/video_store.run_video_batch）
        异步完成，完成后详情页自动可播。

        失败只告警不抛出：转储是增强能力，不能让「登记失败」把已抓到的
        正文一起回滚掉（例如 video_asset 表还没建、S3 未配置）。
        """
        if not video_urls:
            return
        if not getattr(t66y_config, "T66Y_VIDEO_BACKUP", True):
            return
        try:
            from tools.video_store import enqueue_video

            # 每条视频各占一行（video_asset 唯一键含 source_url），
            # status=deferred：只进「视频备份列表」，不自动下载 ——
            # 抓一轮可能带出上千段视频，自动下载会瞬间打满带宽与桶容量。
            # 由用户在列表里勾选后点「开始备份」放行为 pending。
            vids = []
            for url in video_urls:
                vids.append(await enqueue_video(
                    db,
                    platform="t66y",
                    content_id=tid,
                    source_url=url,
                    backup_urls=[],
                    status="deferred",
                    ext={"origin_page": page_url or "",
                         "relink_source": "crawl"},
                ))
            got = [v for v in vids if v]
            if got:
                utils.logger.info(
                    f"[t66y-cdp] tid={tid} 视频已加入备份列表"
                    f"（{len(video_urls)} 段，待备份 {len(got)} 条）"
                )
        except Exception as e:  # noqa: BLE001
            utils.logger.warning(
                f"[t66y-cdp] tid={tid} 视频登记失败（不影响入库）：{e}")
