# -*- coding: utf-8 -*-
"""视频地址巡检（tools/video_url_sweep.py）判定标准单测。

判定口径（与图片巡检不同）：图片判"域名是否还活着"（403/404 也算活），
视频判"这个地址还能不能取到视频文件" —— 403/404/超时/HTML 防盗链页
一律算不可访问。
"""
from __future__ import annotations

import asyncio

import pytest

from tools import video_url_sweep as swp


# ---------------------------------------------------------------------------
# 响应判定
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("url,status,ctype,got,expected", [
    ("https://a/v.mp4", 200, "video/mp4", True, True),
    ("https://a/v.mp4", 206, "video/mp4", True, True),
    ("https://a/v.mp4", 200, "application/octet-stream", True, True),
    ("https://a/v.mp4", 200, "", True, True),                 # 无 content-type 但取到字节
    ("https://a/v.m3u8", 200, "text/plain", True, True),      # HLS 播放列表
    ("https://a/v.mp4", 200, "text/html", True, False),       # 防盗链页
    ("https://a/v.mp4", 200, "application/json", True, False),
    ("https://a/v.mp4", 403, "video/mp4", True, False),       # 对视频=取不到
    ("https://a/v.mp4", 404, "video/mp4", True, False),
    ("https://a/v.mp4", 200, "video/mp4", False, False),      # 空 body
])
def test_is_playable_response(url, status, ctype, got, expected):
    assert swp.is_playable_response(url, status, ctype, got) is expected


def test_probe_url_strips_iframeload_fragment():
    """`#iframeload` 是站点客户端标记，不该发给服务端。"""
    assert swp.probe_url_of("https://a/v.mp4#iframeload") == "https://a/v.mp4"
    assert swp.host_of("https://files.catbox.moe/x.mp4") == "files.catbox.moe"


# ---------------------------------------------------------------------------
# 判定顺序：本地 → 代理
# ---------------------------------------------------------------------------

def _stub(monkeypatch, *, local_ok, proxy_ok, calls):
    async def fake(url, *, proxy, timeout, referer):
        calls.append("proxy" if proxy else "local")
        ok = proxy_ok if proxy else local_ok
        return {"ok": ok, "status": 200 if ok else 403, "ctype": "", "error": ""}

    monkeypatch.setattr(swp, "_probe_once", fake)


def test_local_ok_does_not_touch_proxy(monkeypatch):
    calls: list = []
    _stub(monkeypatch, local_ok=True, proxy_ok=True, calls=calls)
    res = asyncio.run(swp.probe_url("https://a/v.mp4", proxy="socks5://p:1080",
                                    referer="r"))
    assert res["verdict"] == "local"
    assert calls == ["local"], "本地通时不应再探代理"


def test_local_fail_falls_back_to_proxy(monkeypatch):
    calls: list = []
    _stub(monkeypatch, local_ok=False, proxy_ok=True, calls=calls)
    res = asyncio.run(swp.probe_url("https://a/v.mp4", proxy="socks5://p:1080",
                                    referer="r"))
    assert res["verdict"] == "proxy"
    assert calls == ["local", "proxy"]


def test_both_fail_is_dead(monkeypatch):
    calls: list = []
    _stub(monkeypatch, local_ok=False, proxy_ok=False, calls=calls)
    res = asyncio.run(swp.probe_url("https://a/v.mp4", proxy="socks5://p:1080",
                                    referer="r"))
    assert res["verdict"] == "dead"


def test_no_proxy_cannot_conclude_dead(monkeypatch):
    """没有可用代理时只能判 unknown —— 不能把"我们出不去"当成"地址没了"。"""
    calls: list = []
    _stub(monkeypatch, local_ok=False, proxy_ok=False, calls=calls)
    res = asyncio.run(swp.probe_url("https://a/v.mp4", proxy="", referer="r"))
    assert res["verdict"] == "unknown"


def test_skip_local_goes_straight_to_proxy(monkeypatch):
    """域名已被证明本地不可达时，逐地址直接走代理（不再逐个等 6s 超时）。"""
    calls: list = []
    _stub(monkeypatch, local_ok=False, proxy_ok=True, calls=calls)
    res = asyncio.run(swp.probe_url("https://a/v.mp4", proxy="socks5://p:1080",
                                    referer="r", skip_local=True))
    assert res["verdict"] == "proxy"
    assert calls == ["proxy"]


# ---------------------------------------------------------------------------
# 真机：本地 HTTP 服务，验证 _probe_once 的响应解析
# ---------------------------------------------------------------------------

def _serve(body: bytes, headers: bytes):
    async def handler(reader, writer):
        await reader.read(4096)
        writer.write(b"HTTP/1.1 200 OK\r\n" + headers +
                     f"Content-Length: {len(body)}\r\n\r\n".encode() + body)
        await writer.drain()
        writer.close()

    return handler


def test_probe_once_reads_real_response():
    async def main():
        srv = await asyncio.start_server(
            _serve(b"\x00\x00\x00\x18ftypmp42", b"Content-Type: video/mp4\r\n"),
            "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            res = await swp._probe_once(f"http://127.0.0.1:{port}/v.mp4",
                                        proxy="", timeout=5, referer="r")
            assert res["ok"] is True and res["status"] == 200
            assert res["ctype"].startswith("video/mp4")
        finally:
            srv.close()

    asyncio.run(main())


def test_probe_once_rejects_html_page():
    async def main():
        srv = await asyncio.start_server(
            _serve(b"<html>blocked</html>", b"Content-Type: text/html\r\n"),
            "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            res = await swp._probe_once(f"http://127.0.0.1:{port}/v.mp4",
                                        proxy="", timeout=5, referer="r")
            assert res["ok"] is False
        finally:
            srv.close()

    asyncio.run(main())
