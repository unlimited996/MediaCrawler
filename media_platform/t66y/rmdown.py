# -*- coding: utf-8 -*-
"""rmdown.com 磁力链接解析。

站点形态（已实测确认，见 docs/t66y-cdp-media-plan.md）：
  1. 正文里的链接形如 ``https://www.rmdown.com/link.php?hash=<40位hex>``；
  2. 该页面里有个 ``#ref``（就是 hash 本身）和 ``#reff``（``a|b|c`` 形式）隐藏域；
  3. 页面 JS 的 ``magnet(copy)`` 走的是::

         $.get("download.php", {action:"magnet", ref:code, reff:reff})
           → 返回以 "magnet" 开头的字符串

     —— **磁力不写在 DOM 里**，DOM 里只有 COPY / MAGNET / DOWNLOAD 三个按钮；
  4. 因此**不需要点击按钮，也不需要读系统剪贴板**：直接调 download.php 即可。

实测结论：
  * 纯 HTTP（httpx，无浏览器）两步就能拿到磁力：GET link.php → 取 ref/reff
    → GET download.php?action=magnet&ref=&reff= → 返回 ``magnet:?xt=urn:btih:...``；
  * 页面内 ``fetch('download.php?action=magnet&...')``（带 cookie）同样成功；
  * 点 COPY 按钮后磁力进剪贴板（``navigator.clipboard.writeText``），
    但 **CDP 读剪贴板会被审批策略拦**，所以不作为主路径，只作兜底。

去重：同一 ``hash`` 只解析一次，结果按 hash 缓存（``rmdown_cache``）。
"""
from __future__ import annotations

import asyncio
import hashlib
import re
import time
from dataclasses import dataclass, field
from typing import Any, Callable, Dict, List, Optional, Tuple
from urllib.parse import urlparse

import httpx

from tools import utils

#: 正文里 rmdown 链接的形态。
#: ⚠️ hash 实测是 **43 位**，不是 40 位！形如
#:   ``26356a7150c09dbab2880c28aed7b3dc43aa3393f83``
#: 其中**前 3 位是前缀，后 40 位才是 btih**（40 位 hex = SHA1）。
#: 实证（2026-12-05，tid=7536055）：
#:   用这个 43 位 hash 走本模块解析出的 magnet 里 ``btih:`` 的值
#:   = ``56a7150c09dbab2880c28aed7b3dc43aa3393f83``
#:   = 该 hash 的**后 40 位**（公共后缀长度实测 40）。
#: 所以只想要 btih 的话，**直接取后 40 位拼 magnet 即可，零额外请求**；
#: 本模块的价值是额外拿到 ``dn=``（文件名）与 tracker 列表。
#: 正则放宽到 8~64 位十六进制，兼容历史/变体链接。
RMDOWN_LINK_RE = re.compile(
    r"https?://(?:www\.)?rmdown\.com/link\.php\?hash=([0-9a-fA-F]{8,64})", re.I
)

#: 页面里的隐藏域。注意 value 可能带引号、也可能紧跟其它属性，
#: 所以值部分用惰性匹配到引号/空白/标签结束为止。
_REF_RE = re.compile(
    r"id=[\"']ref[\"'][^>]*?value=[\"']?([0-9a-zA-Z]+)", re.I
)
_REFF_RE = re.compile(
    r"id=[\"']reff[\"'][^>]*?value=[\"']?([0-9a-zA-Z|_\-]+)", re.I
)

#: 磁力基本形态
_MAGNET_RE = re.compile(r"magnet:\?[^\s\"'<>]+", re.I)

#: download.php 返回体里的磁力（有时前后有空白/换行）
_MAGNET_IN_TEXT_RE = re.compile(r"magnet:\?[^\s\"'<>]+", re.I)

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)


class RmdownError(Exception):
    """rmdown 解析失败基类。"""


class RmdownNotFound(RmdownError):
    """链接不存在 / 已失效。"""


class RmdownRateLimited(RmdownError):
    """触发站点限流（实测页面里有 "Site limit reached, please try after 10 seconds"）。"""


@dataclass
class RmdownResult:
    """一次解析的结果。"""

    hash: str
    magnet: Optional[str] = None
    source_url: str = ""
    #: 解析方式：direct（纯 HTTP）/ browser（浏览器兜底）
    via: str = "direct"
    error: str = ""
    elapsed_ms: int = 0

    @property
    def ok(self) -> bool:
        return bool(self.magnet)

    @property
    def btih(self) -> str:
        """磁力的 btih（40 位 hex）。"""
        if not self.magnet:
            return ""
        m = re.search(r"xt=urn:btih:([0-9a-fA-F]{40})", self.magnet)
        return m.group(1).lower() if m else ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "hash": self.hash,
            "magnet": self.magnet,
            "btih": self.btih,
            "source_url": self.source_url,
            "via": self.via,
            "error": self.error,
            "elapsed_ms": self.elapsed_ms,
        }


@dataclass
class RmdownParser:
    """rmdown 磁力解析器。

    * ``fetch_page`` —— 可注入的"取页面 HTML"函数。默认用 httpx 直连；
      需要浏览器环境（过 Cloudflare / 带 cookie）时注入浏览器版实现，
      解析逻辑完全不变（**这是本模块支持浏览器兜底的关键**）。
    * ``cache`` —— ``hash → RmdownResult`` 的进程内缓存，实现去重：
      同一 hash 只真正请求一次。
    """

    base_url: str = "https://www.rmdown.com"
    timeout: float = 20.0
    max_retries: int = 3
    retry_base_delay: float = 2.0
    proxy: Optional[str] = None
    #: 可注入的页面获取器：async (url) -> html
    fetch_page: Optional[Callable[[str], Any]] = None
    #: 可注入的接口调用器：async (url) -> text（用于 download.php）
    fetch_text: Optional[Callable[[str], Any]] = None
    cache: Dict[str, RmdownResult] = field(default_factory=dict)
    #: 解析统计
    stats: Dict[str, int] = field(default_factory=lambda: {
        "cache_hit": 0, "parsed": 0, "failed": 0, "retries": 0,
    })

    # ------------------------------------------------------------------
    @staticmethod
    def extract_hashes(text: str) -> List[str]:
        """从正文里提取所有 rmdown 的 hash（按出现顺序去重）。"""
        seen: List[str] = []
        for h in RMDOWN_LINK_RE.findall(text or ""):
            k = h.lower()
            if k not in seen:
                seen.append(k)
        return seen

    @staticmethod
    def build_link_url(hash_value: str, base_url: str = "https://www.rmdown.com") -> str:
        return f"{base_url.rstrip('/')}/link.php?hash={hash_value}"

    # ------------------------------------------------------------------
    async def resolve(self, hash_value: str) -> RmdownResult:
        """解析一个 hash → 磁力（带缓存、重试、异常分类）。"""
        key = (hash_value or "").strip().lower()
        if not key:
            return RmdownResult(hash=key, error="空 hash")

        cached = self.cache.get(key)
        if cached is not None and cached.ok:
            self.stats["cache_hit"] += 1
            return cached

        t0 = time.time()
        result = RmdownResult(
            hash=key,
            source_url=self.build_link_url(key, self.base_url),
        )
        try:
            magnet = await self._resolve_with_retry(key)
            result.magnet = magnet
            result.via = "direct"
            self.stats["parsed"] += 1
        except RmdownNotFound as e:
            result.error = f"not_found: {e}"
            self.stats["failed"] += 1
        except RmdownRateLimited as e:
            result.error = f"rate_limited: {e}"
            self.stats["failed"] += 1
        except Exception as e:  # noqa: BLE001
            result.error = f"{type(e).__name__}: {e}"
            self.stats["failed"] += 1
        result.elapsed_ms = int((time.time() - t0) * 1000)
        # 失败结果不进缓存（下次可重试）；成功进缓存（去重）
        if result.ok:
            self.cache[key] = result
        return result

    async def resolve_many(self, hashes: List[str]) -> Dict[str, RmdownResult]:
        """批量解析（并发受限，逐个去重）。"""
        out: Dict[str, RmdownResult] = {}
        uniq = list(dict.fromkeys(h.lower() for h in hashes if h))
        for h in uniq:
            if h in out:
                continue
            out[h] = await self.resolve(h)
        return out

    # ------------------------------------------------------------------
    async def _resolve_with_retry(self, hash_value: str) -> str:
        """带指数退避重试的解析。"""
        last_exc: Optional[Exception] = None
        for attempt in range(self.max_retries):
            try:
                return await self._resolve_once(hash_value)
            except RmdownNotFound:
                raise
            except RmdownRateLimited as e:
                last_exc = e
            except Exception as e:  # noqa: BLE001
                last_exc = e
            if attempt < self.max_retries - 1:
                self.stats["retries"] += 1
                delay = self.retry_base_delay * (2 ** attempt)
                utils.logger.warning(
                    f"[rmdown] hash={hash_value} 第 {attempt + 1} 次失败：{last_exc}，"
                    f"{delay:.0f}s 后重试"
                )
                await asyncio.sleep(delay)
        raise last_exc or RmdownError("未知失败")

    async def _resolve_once(self, hash_value: str) -> str:
        """单次解析：link.php → ref/reff → download.php → magnet。"""
        link_url = self.build_link_url(hash_value, self.base_url)
        html = await self._get(link_url)
        if not html:
            raise RmdownNotFound("link.php 返回空")

        # 页面可能直接报"文件不存在"
        low = html.lower()
        if "not found" in low or "no such file" in low or "已失效" in html:
            raise RmdownNotFound("页面提示文件不存在")

        m_ref = _REF_RE.search(html)
        if not m_ref:
            raise RmdownNotFound("页面里找不到 #ref 隐藏域（结构可能已变）")
        code = m_ref.group(1)
        m_reff = _REFF_RE.search(html)
        reff = m_reff.group(1) if m_reff else ""

        magnet = await self._fetch_magnet(code, reff, link_url)
        return magnet

    async def _fetch_magnet(self, code: str, reff: str, referer: str) -> str:
        """调 download.php?action=magnet 取磁力。"""
        url = (
            f"{self.base_url.rstrip('/')}/download.php"
            f"?action=magnet&ref={code}&reff={reff}"
        )
        text = await self._get_text(url, referer=referer)
        if not text:
            raise RmdownError("download.php 返回空")
        if "site limit reached" in text.lower() or "429" in text[:20]:
            raise RmdownRateLimited(text[:120])
        m = _MAGNET_IN_TEXT_RE.search(text)
        if not m:
            raise RmdownError(f"download.php 未返回磁力：{text[:120]!r}")
        return m.group(0)

    # ------------------------------------------------------------------
    async def _get(self, url: str) -> str:
        if self.fetch_page is not None:
            return await self.fetch_page(url)
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, proxy=self.proxy
        ) as c:
            r = await c.get(url, headers={
                "User-Agent": DEFAULT_UA,
                "Accept": "text/html,application/xhtml+xml,*/*",
            })
            if r.status_code == 404:
                raise RmdownNotFound("HTTP 404")
            if r.status_code == 429:
                raise RmdownRateLimited("HTTP 429")
            r.raise_for_status()
            return r.text

    async def _get_text(self, url: str, referer: str = "") -> str:
        if self.fetch_text is not None:
            return await self.fetch_text(url)
        async with httpx.AsyncClient(
            timeout=self.timeout, follow_redirects=True, proxy=self.proxy
        ) as headers_client:
            r = await headers_client.get(url, headers={
                "User-Agent": DEFAULT_UA,
                "Referer": referer,
                "X-Requested-With": "XMLHttpRequest",
            })
            if r.status_code == 429:
                raise RmdownRateLimited("HTTP 429")
            r.raise_for_status()
            return r.text
