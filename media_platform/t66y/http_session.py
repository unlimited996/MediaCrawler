# -*- coding: utf-8 -*-
"""草榴社區 **HTTP 直连** 会话（取内容的唯一通道）。

设计目标
--------
**彻底不依赖浏览器**：容器/镜像内没有 Chrome、没有远程调试端口，
CDP 链路在那里根本跑不起来；而 CDP 走浏览器加载完整页面 + JS + CSS + 图片，
资源请求数是 HTTP 直连的 10~50 倍，**更容易触发站点限流**。

本模块提供与 ``CdpBrowserSession`` **同接口**的 ``fetch_html``，
让上层抓取逻辑（列表翻页、详情解析）一行不改就能切到 HTTP 直连。

方案来源：复用小红书（xhs）的做法
---------------------------------
小红书是「**登录一次 → 导出 cookie → 之后全部直连**」：
  * `config.COOKIES`（环境变量）→ `XhsClient(cookie_str=...)`；
  * 登录成功后 `update_cookies()` 把浏览器 cookie 同步给 client；
  * 后续所有请求都是 httpx 直连，浏览器只在需要登录时才用。

草榴同理：
  * **cookie 三级来源**（优先级从高到低）：
      1. 环境变量 `T66Y_COOKIES`（容器/镜像内的标准做法 —— 与 xhs 的 `COOKIES` 对齐）；
      2. 持久化文件 `data/t66y/cookies.json`（本机浏览器登录态导出一次，之后复用）；
      3. 仅年龄门禁 cookie `ismob=0`（匿名可访问的站点才够用）。
  * **浏览器只在「取 cookie」这一步可选用一次**，且失败不阻断 ——
    拿不到就退到文件/环境变量，**绝不会回退成用 CDP 抓内容**。

稳定性处理（复用 xhs 的请求配置）
--------------------------------
  * 统一的 `httpx.AsyncClient`（`tools/httpx_util.make_async_client`），
    SSL 校验开关走配置，不各写一套；
  * **全局最小请求间隔**（`T66Y_REQUEST_INTERVAL`，robots.txt 声明 1/10）——
    跨所有 worker 生效，这是避免限流的核心旋钮；
  * 指数退避重试：5xx / 429 / 网络异常重试，4xx 直接失败（重试无意义）；
  * 命中年龄门禁 → 带上 `ismob=0` 重试；命中 Cloudflare 拦截 → 明确报错
    提示需要更新 cookie，而不是静默返回空页面。
"""
from __future__ import annotations

import asyncio
import json
import os
import random
import time
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx

from tools import utils
from tools.httpx_util import make_async_client

from .exception import AgeGateError, DataFetchError, RateLimitError
from .parser import is_age_gate

ROOT = Path(__file__).resolve().parent.parent.parent
#: 浏览器登录态的持久化文件（容器内可挂载 / 注入环境变量代替）。
COOKIE_FILE = ROOT / "data" / "t66y" / "cookies.json"

#: 只保留这些域的 cookie（站点自己的域）。
_COOKIE_DOMAINS = ("tcp.pp.ua",)


class HttpSessionUnavailable(RuntimeError):
    """HTTP 直连无法获取内容（与 CdpUnavailableError 对应的异常类型）。"""


class T66yHttpSession:
    """HTTP 直连会话：接口与 CdpBrowserSession 一致（fetch_html / start / stop）。

    与 CDP 会话的差异：
      * 不连浏览器、不开标签页 —— 只是 httpx 直连；
      * 有全局最小请求间隔（跨协程生效），避免打爆站点配额；
      * 失败时抛 RateLimitError / DataFetchError，由上层按既有策略退避。
    """

    def __init__(
        self,
        base_url: str = "",
        *,
        request_interval: Optional[float] = None,
        max_retries: Optional[int] = None,
        timeout: Optional[float] = None,
        proxy: Optional[str] = None,
        cookies: Optional[Dict[str, str]] = None,
    ) -> None:
        from config import t66y_config

        self.base_url = (base_url or t66y_config.T66Y_BASE_URL).rstrip("/")
        self.request_interval = (
            t66y_config.T66Y_REQUEST_INTERVAL
            if request_interval is None else request_interval
        )
        self.max_retries = (
            t66y_config.T66Y_MAX_RETRIES if max_retries is None else max_retries
        )
        self.timeout = t66y_config.T66Y_TIMEOUT if timeout is None else timeout
        self.proxy = proxy if proxy is not None else t66y_config.T66Y_PROXY
        self._extra_cookies = dict(cookies or {})
        self._client: Optional[httpx.AsyncClient] = None
        self._next_at = 0.0
        self._interval_lock = asyncio.Lock()
        self.stats = {"requests": 0, "retries": 0, "failures": 0}
        self._cookie_source = ""

    # ------------------------------------------------------------------
    # cookie 获取（三级来源）
    # ------------------------------------------------------------------
    @staticmethod
    def _parse_cookie_str(raw: str) -> Dict[str, str]:
        """解析 "a=1; b=2" 形式的 cookie 串。"""
        out: Dict[str, str] = {}
        for part in (raw or "").split(";"):
            part = part.strip()
            if not part or "=" not in part:
                continue
            name, _, value = part.partition("=")
            name = name.strip()
            if name:
                out[name] = value.strip()
        return out

    def _cookies_from_env(self) -> Dict[str, str]:
        """环境变量 T66Y_COOKIES（容器内标准做法，与 xhs 的 COOKIES 对齐）。"""
        raw = os.getenv("T66Y_COOKIES", "")
        return self._parse_cookie_str(raw)

    def _cookies_from_file(self) -> Dict[str, str]:
        """持久化文件 data/t66y/cookies.json（浏览器登录态导出一次即可复用）。"""
        path = COOKIE_FILE
        if not path.exists():
            return {}
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {}
        if isinstance(data, dict):
            # 支持两种形态：{"name": "value"} 或 {"cookies": {...}}
            inner = data.get("cookies")
            if isinstance(inner, dict):
                return {str(k): str(v) for k, v in inner.items()}
            return {str(k): str(v) for k, v in data.items() if isinstance(v, str)}
        return {}

    def _cookies_from_browser(self) -> Dict[str, str]:
        """**可选**的一次性：从本机浏览器导出登录态 cookie。

        ⚠️ 这是「取 cookie」，**不是用浏览器抓内容** —— 浏览器不参与任何
        页面渲染，抓取全程走 HTTP 直连。
        拿不到就返回空字典（不抛异常）：容器内本来就没有浏览器。
        """
        try:
            from .cdp_crawler import CdpBrowserSession

            async def _grab() -> Dict[str, str]:
                from config import t66y_config

                sess = CdpBrowserSession(
                    connect_existing=t66y_config.T66Y_CDP_CONNECT_EXISTING,
                    nav_timeout=t66y_config.T66Y_CDP_NAV_TIMEOUT,
                )
                try:
                    await sess.start()
                    ctx = getattr(sess, "context", None)
                    if ctx is None:
                        return {}
                    out: Dict[str, str] = {}
                    for c in await ctx.cookies():
                        dom = str(c.get("domain") or "")
                        if any(d in dom for d in _COOKIE_DOMAINS):
                            out[str(c["name"])] = str(c["value"])
                    return out
                finally:
                    try:
                        await sess.stop()
                    except Exception:  # noqa: BLE001
                        pass

            return _run_sync(_grab())
        except Exception as e:  # noqa: BLE001 —— 取 cookie 失败不阻断直连
            utils.logger.info(f"[t66y-http] 从浏览器导出 cookie 失败（忽略）：{e}")
            return {}

    def resolve_cookies(self, *, allow_browser: bool = False) -> Dict[str, str]:
        """按优先级解析 cookie：环境变量 → 持久化文件 →（可选）浏览器。

        ``allow_browser=False`` 时**绝不**碰浏览器 —— 容器内就是这种情况，
        浏览器既不存在也不该被依赖。
        """
        from config import t66y_config

        base: Dict[str, str] = {}
        # 年龄门禁 cookie 永远带上（httpx 走 cookie jar，302 跟随时才不会被摘掉）
        name, _, value = t66y_config.T66Y_AGE_GATE_COOKIE.partition("=")
        if name.strip():
            base[name.strip()] = value.strip() or "0"

        env = self._cookies_from_env()
        if env:
            base.update(env)
            self._cookie_source = "环境变量 T66Y_COOKIES"
        else:
            file_ck = self._cookies_from_file()
            if file_ck:
                base.update(file_ck)
                self._cookie_source = f"文件 {COOKIE_FILE}"
            elif allow_browser:
                b = self._cookies_from_browser()
                if b:
                    base.update(b)
                    self._cookie_source = "本机浏览器导出"
        base.update(self._extra_cookies)
        return base

    # ------------------------------------------------------------------
    # 会话生命周期
    # ------------------------------------------------------------------
    async def start(self) -> None:
        """建立 HTTP 客户端（与 CdpBrowserSession.start 同样的调用点）。"""
        if self._client is not None:
            return
        from config import t66y_config

        cookies = self.resolve_cookies(allow_browser=False)
        headers = {
            "User-Agent": t66y_config.T66Y_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,"
                      "image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        }
        kwargs: Dict[str, Any] = {
            "timeout": httpx.Timeout(self.timeout, connect=15.0),
            "follow_redirects": True,
            "headers": headers,
            "cookies": cookies,
            "limits": httpx.Limits(max_connections=8, max_keepalive_connections=4),
            "trust_env": False,
        }
        # 统一经 fetch_proxy 归一化：配置里写成 http:// 但端口实际是 SOCKS5 时
        # 直接用会让 httpx 发 HTTP CONNECT 被掐断（2026-12-12 实测踩过）。
        if self.proxy:
            from tools import fetch_proxy

            normalized = fetch_proxy.httpx_proxy(self.proxy)
            if normalized:
                kwargs["proxy"] = normalized
        self._client = make_async_client(**kwargs)
        utils.logger.info(
            f"[t66y-http] HTTP 直连会话就绪（cookie 来源：{self._cookie_source or '仅年龄门禁'}，"
            f"请求间隔 {self.request_interval}s）"
        )

    async def stop(self) -> None:
        if self._client is not None:
            try:
                await self._client.aclose()
            finally:
                self._client = None

    # ------------------------------------------------------------------
    # 取内容
    # ------------------------------------------------------------------
    async def _throttle(self) -> None:
        """全局最小请求间隔（跨所有协程生效）—— 避免限流的核心旋钮。"""
        if not self.request_interval:
            return
        async with self._interval_lock:
            now = time.monotonic()
            wait = self._next_at - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._next_at = time.monotonic() + self.request_interval

    async def fetch_html(self, url: str, *, wait_selector: str = "",
                         isolated: bool = False) -> str:
        """取页面 HTML。

        ⚠️ 签名与 ``CdpBrowserSession.fetch_html`` 完全一致，上层无需区分。
        ``wait_selector`` 在直连模式下被忽略（HTML 本身就是最终结果，
        不需要等 JS 渲染）—— 这正是直连比 CDP 快的根本原因。

        失败分类（与上层既有的处置逻辑对齐）：
          * 5xx / 429 / 网络异常 → 指数退避重试，仍失败抛 RateLimitError；
          * 4xx → 直接抛 DataFetchError（重试无意义）；
          * 年龄门禁 → 抛 AgeGateError。
        """
        if self._client is None:
            await self.start()
        assert self._client is not None
        last_exc: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            await self._throttle()
            try:
                resp = await self._client.get(url)
                self.stats["requests"] += 1
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise RateLimitError(
                        f"HTTP {resp.status_code}", url=url,
                        reason="http_" + str(resp.status_code),
                    )
                if resp.status_code == 403:
                    # ⚠️ 403 在本站是**限流信号**，不是「无权访问」——
                    # 实测同一个列表页 URL 上一分钟 403、下一分钟就 200，
                    # 说明是 Cloudflare 的**临时**拦截，重试有意义。
                    #
                    # 之前把它归到「4xx 直接失败」，落进下面那个**无日志**的
                    # 通用异常分支：连续 3 次重试（每次 5/10/20s 退避），
                    # 整个过程**日志里一行都没有** —— 表现为「抓取卡住、
                    # 20 分钟无任何输出」，极难排查（2026-12-09 实测踩过）。
                    # 现在按限流处理：退避重试 + 明确日志。
                    raise RateLimitError(
                        f"HTTP 403（站点限流）", url=url, reason="http_403",
                    )
                if resp.status_code >= 400:
                    raise DataFetchError(
                        f"HTTP {resp.status_code}", url=url,
                        reason="http_" + str(resp.status_code),
                    )
                html = resp.text
                if not html.strip():
                    raise DataFetchError("响应为空", url=url, reason="empty_body")
                if is_age_gate(html):
                    raise AgeGateError(
                        "命中年龄门禁（未拿到真实论坛页面）", url=url, reason="age_gate"
                    )
                return html
            except (RateLimitError, AgeGateError):
                # 限流/门禁：退避后重试（限流是**间歇性**的，重试有意义）
                last_exc = sys_exc()
                self.stats["failures"] += 1
                if attempt >= self.max_retries:
                    break
                self.stats["retries"] += 1
                delay = 5.0 * (2 ** attempt) + random.uniform(0, 1.5)
                utils.logger.warning(
                    f"[t66y-http] 请求失败（{last_exc}），{delay:.0f}s 后重试 "
                    f"（第 {attempt + 1}/{self.max_retries} 次）"
                )
                await asyncio.sleep(delay)
            except Exception as e:  # noqa: BLE001
                # 通用异常（网络抖动/超时/4xx 非 403）：
                # ⚠️ 之前这个分支**不打任何日志** —— 重试过程完全静默，
                # 表现就是「进程在跑、日志一行不动」，无法判断是在退避
                # 还是真卡死（2026-12-09 实测踩过）。
                # 现在每次重试都记一行，重试耗尽时抛出前也记一行。
                last_exc = e
                self.stats["failures"] += 1
                if attempt >= self.max_retries:
                    utils.logger.warning(
                        f"[t66y-http] 请求重试耗尽（{type(e).__name__}: "
                        f"{str(e)[:80]}），放弃：{url[:120]}"
                    )
                    break
                self.stats["retries"] += 1
                delay = 5.0 * (2 ** attempt) + random.uniform(0, 1.5)
                utils.logger.warning(
                    f"[t66y-http] 请求异常（{type(e).__name__}: {str(e)[:80]}），"
                    f"{delay:.0f}s 后重试（第 {attempt + 1}/{self.max_retries} 次）"
                    f"：{url[:100]}"
                )
                await asyncio.sleep(delay)

        assert last_exc is not None
        raise last_exc

    async def fetch_bytes(self, url: str, *, proxy: Optional[str] = None,
                          max_retries: int = 1) -> tuple[bytes, str]:
        """下载二进制（图片），返回 (内容, content-type)。"""
        if self._client is None:
            await self.start()
        assert self._client is not None
        last_exc: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            await self._throttle()
            try:
                resp = await self._client.get(url)
                self.stats["requests"] += 1
                if resp.status_code >= 400:
                    raise DataFetchError(
                        f"HTTP {resp.status_code}", url=url,
                        reason="http_" + str(resp.status_code),
                    )
                return resp.content, resp.headers.get("content-type", "")
            except Exception as e:  # noqa: BLE001
                last_exc = e
                self.stats["failures"] += 1
                if attempt >= max_retries:
                    break
                await asyncio.sleep(5.0 * (2 ** attempt))
        assert last_exc is not None
        raise last_exc


def _run_sync(coro) -> Any:
    """在**没有运行中的事件循环**时同步执行协程。

    （浏览器导出 cookie 是个「一次性」辅助动作，不能在已有事件循环里
    再开一个 —— 会直接抛 RuntimeError。）
    """
    try:
        loop = asyncio.get_running_loop()
    except RuntimeError:
        loop = None
    if loop is not None and loop.is_running():
        raise RuntimeError("事件循环运行中，无法同步执行浏览器导出")
    return asyncio.new_event_loop().run_until_complete(coro)


def sys_exc() -> BaseException:
    """取当前异常（用于日志）。"""
    import sys

    return sys.exc_info()[1] or RuntimeError("未知错误")


__all__ = [
    "T66yHttpSession",
    "HttpSessionUnavailable",
    "COOKIE_FILE",
]
