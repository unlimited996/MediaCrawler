# -*- coding: utf-8 -*-
"""rmdown 磁力解析器单元测试。

用静态样本模拟 link.php / download.php 的响应，验证：
  * 从正文提取 hash（去重、保序）；
  * 两步解析出磁力；
  * 去重：同一 hash 只请求一次；
  * 重试：前 N 次失败后成功；
  * 异常分类：404 → not_found、429 → rate_limited、结构变化 → 明确报错。
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_platform.t66y.rmdown import (  # noqa: E402
    RmdownNotFound, RmdownParser, RmdownRateLimited,
)

HASH = "2634ae511c8fa86a76f38fb2756ad768535fe7728b0"
REFF = "daa31ea6|8f362fb3|a869c1f6"
MAGNET = (
    "magnet:?xt=urn:btih:4ae511c8fa86a76f38fb2756ad768535fe7728b0"
    "&dn=OnlyFans.2026.Lucy.Mochi&tr=udp://tracker.opentrackr.org:1337/announce"
)

LINK_PAGE = f"""<!DOCTYPE html><html><head><title>File-Save 2009</title></head>
<body><form action="" method="get" id="dl">
<input type="hidden" name="x" id="ref" value="{HASH}">
<input type="hidden" name="y" id="reff" value="{REFF}">
<button type="button" class="btn" onclick="magnet(true)" id="cbtn" title="Copy MAGNET link">
  <i class="fa fa-magnet"></i> COPY</button>
</form></body></html>"""


def test_extract_hashes_dedups_and_keeps_order() -> None:
    # 实测站点 hash 是十六进制串（40 位 sha1），这里用短样本验证规则
    text = (
        "看这个 https://www.rmdown.com/link.php?hash=abc123def456 还有 "
        "https://www.rmdown.com/link.php?hash=ffaabbccdd99 重复的 "
        "https://www.rmdown.com/link.php?hash=ABC123DEF456 不算新的"
    )
    hashes = RmdownParser.extract_hashes(text)
    assert hashes == ["abc123def456", "ffaabbccdd99"], "应去重且保持出现顺序"


def test_extract_hashes_empty() -> None:
    assert RmdownParser.extract_hashes("没有任何链接") == []
    assert RmdownParser.extract_hashes("") == []


def _make_parser(link_html=LINK_PAGE, dl_text=MAGNET, calls=None):
    """构造一个注入式 parser（不走真实网络）。"""

    async def fetch_page(url: str) -> str:
        if calls is not None:
            calls.append(("page", url))
        return link_html

    async def fetch_text(url: str) -> str:
        if calls is not None:
            calls.append(("dl", url))
        return dl_text

    return RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text)


def test_resolve_returns_magnet() -> None:
    parser = _make_parser()
    r = asyncio.run(parser.resolve(HASH))
    assert r.ok, f"应解析成功：{r.error}"
    assert r.magnet.startswith("magnet:?xt=urn:btih:")
    assert r.btih == "4ae511c8fa86a76f38fb2756ad768535fe7728b0"
    assert r.via == "direct"


def test_resolve_dedups_by_hash() -> None:
    """同一 hash 解析两次 → 只真正请求一次（去重要求）。"""
    calls = []
    parser = _make_parser(calls=calls)
    asyncio.run(parser.resolve(HASH))
    n_after_first = len(calls)
    asyncio.run(parser.resolve(HASH))
    assert len(calls) == n_after_first, "重复解析不应再发请求"
    assert parser.stats["cache_hit"] == 1


def test_resolve_retries_then_succeeds() -> None:
    """前两次失败、第三次成功 → 应重试且最终拿到磁力。"""
    state = {"n": 0}
    calls = []

    async def fetch_page(url: str) -> str:
        state["n"] += 1
        calls.append(state["n"])
        if state["n"] < 3:
            raise ConnectionError("boom")
        return LINK_PAGE

    async def fetch_text(url: str) -> str:
        return MAGNET

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text,
                           retry_base_delay=0.01)
    r = asyncio.run(parser.resolve(HASH))
    assert r.ok, f"重试后应成功：{r.error}"
    assert state["n"] == 3, f"应请求 3 次，实际 {state['n']}"
    assert parser.stats["retries"] == 2


def test_resolve_gives_up_after_max_retries() -> None:
    async def fetch_page(url: str) -> str:
        raise ConnectionError("always down")

    async def fetch_text(url: str) -> str:
        return MAGNET

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text,
                           max_retries=2, retry_base_delay=0.01)
    r = asyncio.run(parser.resolve(HASH))
    assert not r.ok
    assert "ConnectionError" in r.error
    assert parser.stats["failed"] == 1


def test_not_found_is_not_retried() -> None:
    """404 类错误不该重试（重试无意义）。"""
    calls = []

    async def fetch_page(url: str) -> str:
        calls.append(url)
        raise RmdownNotFound("HTTP 404")

    async def fetch_text(url: str) -> str:
        return MAGNET

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text,
                           retry_base_delay=0.01)
    r = asyncio.run(parser.resolve(HASH))
    assert not r.ok
    assert "not_found" in r.error
    assert len(calls) == 1, "not_found 不应重试"


def test_rate_limited_is_classified() -> None:
    async def fetch_page(url: str) -> str:
        return LINK_PAGE

    async def fetch_text(url: str) -> str:
        return "Site limit reached, please try after 10 seconds"

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text,
                           max_retries=1)
    r = asyncio.run(parser.resolve(HASH))
    assert not r.ok
    assert "rate_limited" in r.error


def test_page_structure_change_is_reported() -> None:
    """页面结构变了（找不到 #ref）→ 明确报错，不静默失败。"""
    parser = _make_parser(link_html="<html><body>404 not found</body></html>")
    r = asyncio.run(parser.resolve(HASH))
    assert not r.ok
    assert r.error


def test_download_php_without_magnet_is_error() -> None:
    async def fetch_page(url: str) -> str:
        return LINK_PAGE

    async def fetch_text(url: str) -> str:
        return "<html>some html instead of magnet</html>"

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text, max_retries=1)
    r = asyncio.run(parser.resolve(HASH))
    assert not r.ok
    assert "未返回磁力" in r.error


def test_failed_result_is_not_cached() -> None:
    """失败结果不进缓存 → 下次可重试（成功的才缓存）。"""
    state = {"n": 0}

    async def fetch_page(url: str) -> str:
        state["n"] += 1
        if state["n"] == 1:
            raise ConnectionError("first fail")
        return LINK_PAGE

    async def fetch_text(url: str) -> str:
        return MAGNET

    parser = RmdownParser(fetch_page=fetch_page, fetch_text=fetch_text,
                           retry_base_delay=0.01, max_retries=1)
    r1 = asyncio.run(parser.resolve(HASH))
    assert not r1.ok
    assert HASH not in parser.cache
    r2 = asyncio.run(parser.resolve(HASH))
    assert r2.ok, "失败后应能重新解析"


def test_resolve_many() -> None:
    parser = _make_parser()
    out = asyncio.run(parser.resolve_many([HASH, HASH.upper()]))
    assert len(out) == 1
    assert list(out.values())[0].ok
