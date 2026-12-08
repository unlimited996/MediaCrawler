# -*- coding: utf-8 -*-
"""t66y 图片取回模块单元测试。

覆盖：
  * 候选过滤：浏览器不可见（naturalWidth=0）、占位图（尺寸过小）要被剔除；
  * 取图：直连成功 / 直连 403 走浏览器兜底 / 全失败；
  * 错误分类：404 → not_found（不重试）、429 → rate_limited（重试）；
  * 内容寻址去重：同 sha256 第二次命中。
"""
from __future__ import annotations

import asyncio
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_platform.t66y.image_fetch import (  # noqa: E402
    ERR_BLOCKED, ERR_NOT_FOUND, ERR_RATE_LIMITED,
    ImageCandidate, ImageFetcher,
)


def _fetcher(**kw):
    return ImageFetcher(**kw)


def test_collect_candidates_filters_invisible_and_tiny() -> None:
    raw = [
        {"ordinal": 0, "currentSrc": "https://x/a.jpg", "naturalWidth": 160, "naturalHeight": 160},
        {"ordinal": 1, "currentSrc": "https://x/broken.jpg", "naturalWidth": 0, "naturalHeight": 0},
        {"ordinal": 2, "currentSrc": "https://x/emoji.gif", "naturalWidth": 20, "naturalHeight": 20},
        {"ordinal": 3, "currentSrc": "", "essData": "https://x/only-ess.jpg",
         "naturalWidth": 800, "naturalHeight": 600},
    ]
    cands = ImageFetcher.collect_candidates(raw)
    urls = [c.url for c in cands]
    assert "https://x/a.jpg" in urls
    assert "https://x/broken.jpg" not in urls, "naturalWidth=0 应剔除"
    assert "https://x/emoji.gif" not in urls, "占位图/表情应剔除"
    assert "https://x/only-ess.jpg" in urls, "只有 ess-data 时也应保留"


def test_collect_candidates_keeps_browser_visible_flag() -> None:
    raw = [{"ordinal": 0, "currentSrc": "https://x/a.jpg",
            "naturalWidth": 100, "naturalHeight": 100}]
    c = ImageFetcher.collect_candidates(raw)[0]
    assert c.browser_visible is True
    assert c.size_ok is True


def test_fetch_direct_success() -> None:
    f = _fetcher(max_retries=1)

    async def fake_get(url, headers=None):
        class R:
            status_code = 200
            content = b"\xff\xd8\xff\xe0fakejpeg"
            headers = {"content-type": "image/jpeg"}

        return R()

    # 替换 httpx 客户端
    import media_platform.t66y.image_fetch as mod

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            return await fake_get(url, headers)

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = FakeClient
    try:
        cand = ImageCandidate(ordinal=0, url="https://x/a.jpg",
                              natural_width=100, natural_height=100)
        out = asyncio.run(f.fetch(cand))
    finally:
        mod.httpx.AsyncClient = orig

    assert out.ok, out.error
    assert out.via == "direct"
    assert out.sha256 and len(out.sha256) == 64
    assert out.size_bytes == len(b"\xff\xd8\xff\xe0fakejpeg")
    assert f.stats["direct_ok"] == 1


def test_fetch_403_falls_back_to_browser() -> None:
    """直连 403 → 浏览器兜底成功。"""
    import media_platform.t66y.image_fetch as mod

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            class R:
                status_code = 403
                content = b""
                headers = {}

            return R()

    class FakeBrowserReq:
        async def get(self, url, headers=None):
            payload = b"\x89PNGbinary"

            class R:
                ok = True
                headers = {"content-type": "image/png"}

                async def body(self):
                    return payload

            return R()

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = FakeClient
    try:
        f = _fetcher(max_retries=1, browser_request=FakeBrowserReq())
        cand = ImageCandidate(ordinal=0, url="https://x/a.jpg",
                              natural_width=100, natural_height=100)
        out = asyncio.run(f.fetch(cand))
    finally:
        mod.httpx.AsyncClient = orig

    assert out.ok, out.error
    assert out.via == "browser"
    assert f.stats["browser_ok"] == 1


def test_fetch_404_is_not_retried_and_classified() -> None:
    import media_platform.t66y.image_fetch as mod

    calls = {"n": 0}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            calls["n"] += 1
            class R:
                status_code = 404
                content = b""
                headers = {}

            return R()

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = FakeClient
    try:
        f = _fetcher(max_retries=3, retry_base_delay=0.01)
        cand = ImageCandidate(ordinal=0, url="https://x/a.jpg",
                              natural_width=100, natural_height=100)
        out = asyncio.run(f.fetch(cand))
    finally:
        mod.httpx.AsyncClient = orig

    assert not out.ok
    assert out.error_category == ERR_NOT_FOUND
    assert calls["n"] == 1, "not_found 不应重试"


def test_fetch_429_is_retried() -> None:
    import media_platform.t66y.image_fetch as mod

    calls = {"n": 0}

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            calls["n"] += 1
            if calls["n"] < 3:
                class R:
                    status_code = 429
                    content = b""
                    headers = {}

                return R()
            class R2:
                status_code = 200
                content = b"ok"
                headers = {"content-type": "image/jpeg"}

            return R2()

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = FakeClient
    try:
        f = _fetcher(max_retries=3, retry_base_delay=0.01)
        cand = ImageCandidate(ordinal=0, url="https://x/a.jpg",
                              natural_width=100, natural_height=100)
        out = asyncio.run(f.fetch(cand))
    finally:
        mod.httpx.AsyncClient = orig

    assert out.ok, out.error
    assert calls["n"] == 3, "429 应重试"
    assert f.stats["retries"] == 2


def test_content_addressed_dedup() -> None:
    f = _fetcher()
    sha = "a" * 64
    assert f.mark_uploaded(sha, "t66y/image/1/0.jpg") is False, "首次应为新对象"
    assert f.mark_uploaded(sha, "t66y/image/2/0.jpg") is True, "同哈希应命中"
    assert f.stats["dedup_hit"] == 1


def test_fetch_all_failure_reports_category() -> None:
    import media_platform.t66y.image_fetch as mod

    class FakeClient:
        def __init__(self, *a, **k):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *a):
            return False

        async def get(self, url, headers=None):
            class R:
                status_code = 403
                content = b""
                headers = {}

            return R()

    orig = mod.httpx.AsyncClient
    mod.httpx.AsyncClient = FakeClient
    try:
        f = _fetcher(max_retries=1)
        cand = ImageCandidate(ordinal=0, url="https://x/a.jpg",
                              natural_width=100, natural_height=100)
        out = asyncio.run(f.fetch(cand))
    finally:
        mod.httpx.AsyncClient = orig

    assert not out.ok
    assert out.error_category == ERR_BLOCKED
    assert f.stats["failed"] == 1
