# -*- coding: utf-8 -*-
"""t66y 正文图片的取回与转储准备。

职责边界（只做「取回 + 判定 + 去重」，**不上传 S3**）：
  * 判定图片是否「浏览器中可正常显示」（naturalWidth > 0）；
  * 三级取图：直连 → 浏览器 ctx.request → 失败；
  * 计算内容哈希（sha256）供内容寻址去重；
  * 统一错误分类，供上层决定重试与展示。

为什么不直接在页面里 fetch 图片：实测跨域图片的 `fetch` 会被 CORS 拦
（TypeError: Failed to fetch），而 canvas.toDataURL 又会因画布污染抛
SecurityError —— 唯一可行的浏览器兜底是 `ctx.request.get()`。
"""
from __future__ import annotations

import asyncio
import hashlib
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence

import httpx

from tools import utils

DEFAULT_UA = (
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/158.0.0.0 Safari/537.36"
)

#: 错误分类（决定是否重试 / 如何展示）
ERR_NOT_FOUND = "not_found"
ERR_RATE_LIMITED = "rate_limited"
ERR_NETWORK = "network"
ERR_BLOCKED = "blocked"
ERR_PARSE_CHANGED = "parse_changed"
ERR_NO_S3 = "no_s3"

#: 判定「浏览器中可正常显示」的最小尺寸（过滤 1x1 占位图与表情）
MIN_VISIBLE_EDGE = 40


@dataclass
class ImageCandidate:
    """正文里的一张候选图片。"""

    ordinal: int
    url: str
    #: 站点声明的真实地址（ess-data），url 可能是 CDN 重定向后的
    ess_url: str = ""
    natural_width: int = 0
    natural_height: int = 0
    browser_visible: bool = False

    @property
    def size_ok(self) -> bool:
        """尺寸是否够大（排除占位图/表情）。"""
        return max(self.natural_width, self.natural_height) >= MIN_VISIBLE_EDGE


@dataclass
class FetchOutcome:
    """一次取图的结果。"""

    url: str
    ok: bool = False
    data: bytes = b""
    content_type: str = ""
    sha256: str = ""
    size_bytes: int = 0
    #: direct / browser
    via: str = ""
    error: str = ""
    error_category: str = ""
    elapsed_ms: int = 0


@dataclass
class ImageFetcher:
    """正文图片取回器。

    ``browser_request`` 是可选的浏览器兜底通道（Playwright 的
    ``ctx.request.get``）。传了就用，不传就只走直连。
    """

    referer: str = "https://can.tcp.pp.ua/"
    timeout: float = 30.0
    max_retries: int = 3
    retry_base_delay: float = 2.0
    proxy: Optional[str] = None
    browser_request: Optional[Any] = None
    stats: Dict[str, int] = field(default_factory=lambda: {
        "direct_ok": 0, "browser_ok": 0, "failed": 0, "retries": 0,
        "dedup_hit": 0,
    })
    #: 已见过的内容哈希 → 已上传的对象键（内容寻址去重）
    seen_hashes: Dict[str, str] = field(default_factory=dict)

    # ------------------------------------------------------------------
    @staticmethod
    def collect_candidates(raw: Sequence[Dict[str, Any]]) -> List[ImageCandidate]:
        """把页面 evaluate 出来的原始 dict 转成候选列表（过滤不可见/占位图）。"""
        out: List[ImageCandidate] = []
        for item in raw or []:
            url = (item.get("currentSrc") or item.get("src") or "").strip()
            ess = (item.get("essData") or "").strip()
            w = int(item.get("naturalWidth") or 0)
            h = int(item.get("naturalHeight") or 0)
            c = ImageCandidate(
                ordinal=int(item.get("ordinal") or 0),
                url=url or ess,
                ess_url=ess,
                natural_width=w,
                natural_height=h,
                browser_visible=w > 0,
            )
            if not c.url:
                continue
            # 浏览器里都解码不出来（naturalWidth=0）→ 明确不可用，不尝试转储
            if not c.browser_visible:
                continue
            # 占位图 / 表情：尺寸过小
            if not c.size_ok:
                continue
            out.append(c)
        return out

    # ------------------------------------------------------------------
    async def fetch(self, cand: ImageCandidate) -> FetchOutcome:
        """取一张图（直连 → 浏览器兜底 → 失败）。"""
        out = FetchOutcome(url=cand.url)
        # 优先用站点声明的真实地址（ess-data），它才是原始图
        urls = [u for u in (cand.ess_url, cand.url) if u]
        seen: List[str] = []
        for u in urls:
            if u not in seen:
                seen.append(u)

        last_err = ""
        last_cat = ERR_NETWORK
        for u in seen:
            for attempt in range(self.max_retries):
                r = await self._fetch_once(u)
                if r.ok:
                    out.ok = True
                    out.data = r.data
                    out.content_type = r.content_type
                    out.sha256 = hashlib.sha256(r.data).hexdigest()
                    out.size_bytes = len(r.data)
                    out.via = r.via
                    out.url = u
                    out.elapsed_ms = r.elapsed_ms
                    self.stats["direct_ok" if r.via == "direct" else "browser_ok"] += 1
                    return out
                last_err = r.error
                last_cat = r.error_category
                # 只对可重试的错误重试；4xx(除 429) 与解析失败直接放弃
                if r.error_category not in (ERR_NETWORK, ERR_RATE_LIMITED):
                    break
                if attempt < self.max_retries - 1:
                    self.stats["retries"] += 1
                    delay = self.retry_base_delay * (2 ** attempt)
                    await asyncio.sleep(delay)

        out.error = last_err
        out.error_category = last_cat
        self.stats["failed"] += 1
        utils.logger.warning(
            f"[t66y-media] 图片取回失败({last_cat})：{cand.url[:100]} → {last_err[:120]}"
        )
        return out

    async def _fetch_once(self, url: str) -> FetchOutcome:
        """单次取图尝试（先直连，再浏览器兜底）。"""
        import time

        t0 = time.time()
        # 1) 直连
        try:
            async with httpx.AsyncClient(
                timeout=self.timeout, follow_redirects=True, proxy=self.proxy
            ) as c:
                r = await c.get(url, headers={
                    "Referer": self.referer,
                    "User-Agent": DEFAULT_UA,
                    "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
                })
                if r.status_code == 200 and r.content:
                    return FetchOutcome(
                        url=url, ok=True, data=r.content,
                        content_type=r.headers.get("content-type", ""),
                        via="direct",
                        elapsed_ms=int((time.time() - t0) * 1000),
                    )
                if r.status_code == 404:
                    return FetchOutcome(url=url, error="HTTP 404",
                                        error_category=ERR_NOT_FOUND)
                if r.status_code == 429:
                    return FetchOutcome(url=url, error="HTTP 429",
                                        error_category=ERR_RATE_LIMITED)
                if r.status_code in (401, 403):
                    # 直连被拒 → 交给浏览器兜底
                    last = FetchOutcome(url=url, error=f"HTTP {r.status_code}",
                                        error_category=ERR_BLOCKED)
                else:
                    last = FetchOutcome(url=url, error=f"HTTP {r.status_code}",
                                        error_category=ERR_NETWORK)
        except Exception as e:  # noqa: BLE001
            last = FetchOutcome(url=url, error=f"{type(e).__name__}: {e}",
                                error_category=ERR_NETWORK)

        # 2) 浏览器兜底（继承 cookie/指纹；跨域 fetch 与 canvas 都不可行）
        if self.browser_request is not None:
            try:
                r = await self.browser_request.get(url, headers={"Referer": self.referer})
                body = await r.body()
                if body:
                    return FetchOutcome(
                        url=url, ok=True, data=body,
                        content_type=(r.headers or {}).get("content-type", ""),
                        via="browser",
                        elapsed_ms=int((time.time() - t0) * 1000),
                    )
                last = FetchOutcome(url=url, error="浏览器兜底返回空",
                                    error_category=ERR_BLOCKED)
            except Exception as e:  # noqa: BLE001
                last = FetchOutcome(url=url, error=f"浏览器兜底失败: {e}",
                                    error_category=ERR_NETWORK)
        return last

    # ------------------------------------------------------------------
    def mark_uploaded(self, sha256: str, object_key: str) -> bool:
        """登记内容哈希 → 对象键。

        返回 True 表示**命中已有对象**（无需重复上传）。
        """
        if sha256 in self.seen_hashes:
            self.stats["dedup_hit"] += 1
            return True
        self.seen_hashes[sha256] = object_key
        return False
