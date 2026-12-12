# -*- coding: utf-8 -*-
"""草榴社區 HTTP 客户端。

要点：
1. 年龄门禁：源站对未声明年龄的访问返回 nginx 欢迎页 + /main.js，
   带 `ismob=0` cookie 才是真实论坛内容。请求一律带上该 cookie。
2. 限速：robots.txt 声明 `Request-rate: 1/10`，客户端强制两个请求之间
   至少间隔 request_interval 秒（默认 10s），不可被调用方绕过。
3. 重试：网络错误 / 5xx / 429 走指数退避重试；4xx 直接失败（重试无意义）。
4. 代理：页面请求与图片下载各自可配代理；图片直连失败时由上层决定
   是否改走代理重试一次。
"""
from __future__ import annotations

import asyncio
import random
import time
from typing import Any, Awaitable, Callable, Dict, Optional
from urllib.parse import urljoin

import httpx

import config
from config import t66y_config
from tools import utils

from .exception import AgeGateError, DataFetchError, RateLimitError

LogHook = Callable[..., Awaitable[None]]


class T66yClient:
    """站点 HTTP 客户端（限速 + 重试 + 年龄门禁 cookie）。"""

    def __init__(
        self,
        base_url: str = "",
        *,
        request_interval: Optional[float] = None,
        max_retries: Optional[int] = None,
        timeout: Optional[float] = None,
        proxy: Optional[str] = None,
        log_hook: Optional[LogHook] = None,
    ) -> None:
        self.base_url = (base_url or t66y_config.T66Y_BASE_URL).rstrip("/")
        self.request_interval = (
            t66y_config.T66Y_REQUEST_INTERVAL if request_interval is None else request_interval
        )
        self.max_retries = t66y_config.T66Y_MAX_RETRIES if max_retries is None else max_retries
        self.timeout = t66y_config.T66Y_TIMEOUT if timeout is None else timeout
        self.proxy = proxy if proxy is not None else t66y_config.T66Y_PROXY
        self.log_hook = log_hook
        self._last_request_at = 0.0
        self._lock = asyncio.Lock()
        self.stats = {"requests": 0, "retries": 0, "failures": 0}

    # ------------------------------------------------------------------
    # 内部工具
    # ------------------------------------------------------------------
    async def _log(self, level: str, event: str, message: str, **ctx: Any) -> None:
        if not self.log_hook:
            return
        try:
            await self.log_hook(level, event, message, **ctx)
        except Exception as e:  # 日志失败不能影响抓取
            utils.logger.warning(f"[t66y] 日志回调异常：{e}")

    async def _wait_turn(self) -> None:
        """限速：保证两次请求之间至少间隔 request_interval 秒。"""
        async with self._lock:
            now = time.monotonic()
            wait = self._last_request_at + self.request_interval - now
            if wait > 0:
                await asyncio.sleep(wait)
            self._last_request_at = time.monotonic()

    def _headers(self, referer: Optional[str] = None) -> Dict[str, str]:
        headers = {
            "User-Agent": t66y_config.T66Y_USER_AGENT,
            "Accept": "text/html,application/xhtml+xml,application/xml;q=0.9,image/avif,image/webp,*/*;q=0.8",
            "Accept-Language": "zh-CN,zh;q=0.9,en;q=0.8",
            "Cache-Control": "no-cache",
        }
        if referer:
            headers["Referer"] = referer
        return headers

    @property
    def cookies(self) -> Dict[str, str]:
        """年龄门禁 cookie。

        必须走 httpx 的 cookie jar 而不是手写 Cookie 头：httpx 在 302 跟随时
        会把请求头里的 Cookie 摘掉（改用 cookie jar 决定），
        而帖子详情正好是 read.php → htm_data/*.html 的 302，
        手写 Cookie 会导致跳转后被年龄门禁拦下。
        """
        name, _, value = t66y_config.T66Y_AGE_GATE_COOKIE.partition("=")
        return {name.strip(): (value.strip() if value else "0")}

    def _client_kwargs(self, proxy: Optional[str] = None) -> Dict[str, Any]:
        use_proxy = proxy if proxy is not None else self.proxy
        if use_proxy:
            # 统一归一化协议：配置成 http:// 而端口是 SOCKS5 时会静默失败
            from tools import fetch_proxy as _fp

            use_proxy = _fp.httpx_proxy(use_proxy)
        kwargs: Dict[str, Any] = {
            "timeout": self.timeout,
            "follow_redirects": True,
            "headers": self._headers(),
            "cookies": self.cookies,
            "verify": False,
        }
        if use_proxy:
            kwargs["proxy"] = use_proxy
        return kwargs

    # ------------------------------------------------------------------
    # 对外接口
    # ------------------------------------------------------------------
    async def fetch(
        self,
        url: str,
        *,
        referer: Optional[str] = None,
        allow_age_gate: bool = False,
    ) -> str:
        """抓一个页面，返回 HTML 文本。失败按重试策略重试后抛异常。"""
        target = urljoin(f"{self.base_url}/", url) if not url.startswith("http") else url
        last_error: Optional[Exception] = None

        for attempt in range(self.max_retries + 1):
            await self._wait_turn()
            try:
                async with httpx.AsyncClient(**self._client_kwargs()) as client:
                    resp = await client.get(target, headers=self._headers(referer))
                self.stats["requests"] += 1
                if resp.status_code >= 500 or resp.status_code == 429:
                    raise RateLimitError(
                        f"HTTP {resp.status_code}",
                        url=target,
                        reason="http_" + str(resp.status_code),
                    )
                if resp.status_code >= 400:
                    raise DataFetchError(
                        f"HTTP {resp.status_code}",
                        url=target,
                        reason="http_" + str(resp.status_code),
                    )
                html = resp.text
                if not html.strip():
                    raise DataFetchError("响应为空", url=target, reason="empty_body")

                from .parser import is_age_gate

                if not allow_age_gate and is_age_gate(html):
                    raise AgeGateError(
                        "命中年龄门禁（未拿到真实论坛页面）", url=target, reason="age_gate"
                    )
                return html
            except Exception as e:  # noqa: BLE001 —— 统一按重试策略处理
                last_error = e
                self.stats["failures"] += 1
                if attempt >= self.max_retries:
                    break
                self.stats["retries"] += 1
                delay = t66y_config.T66Y_RETRY_BACKOFF * (2 ** attempt) + random.uniform(0, 1.5)
                await self._log(
                    "warning",
                    "retry",
                    f"请求失败，第 {attempt + 1}/{self.max_retries} 次重试：{e}",
                    url=target,
                    reason=getattr(e, "reason", type(e).__name__),
                    attempt=attempt + 1,
                )
                await asyncio.sleep(delay)

        assert last_error is not None
        raise last_error

    async def fetch_bytes(
        self,
        url: str,
        *,
        proxy: Optional[str] = None,
        max_retries: int = 1,
    ) -> tuple[bytes, str]:
        """下载二进制（图片）。返回 (内容, content-type)。"""
        target = urljoin(f"{self.base_url}/", url) if not url.startswith("http") else url
        last_error: Optional[Exception] = None
        for attempt in range(max_retries + 1):
            await self._wait_turn()
            try:
                async with httpx.AsyncClient(**self._client_kwargs(proxy)) as client:
                    resp = await client.get(target)
                self.stats["requests"] += 1
                if resp.status_code >= 400:
                    raise DataFetchError(
                        f"HTTP {resp.status_code}",
                        url=target,
                        reason="http_" + str(resp.status_code),
                    )
                return resp.content, resp.headers.get("content-type", "")
            except Exception as e:  # noqa: BLE001
                last_error = e
                self.stats["failures"] += 1
                if attempt >= max_retries:
                    break
                await asyncio.sleep(t66y_config.T66Y_RETRY_BACKOFF * (2 ** attempt))
        assert last_error is not None
        raise last_error

    async def close(self) -> None:
        """占位：客户端是短生命周期的（每次请求新建连接池）。"""
        return None
