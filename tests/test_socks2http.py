# -*- coding: utf-8 -*-
"""SOCKS→HTTP 桥（tools/socks2http.py）单测 + 集成测试。

覆盖：
  * 目标/请求行/上游地址的解析与非法输入；
  * SOCKS5 地址编码（域名 / IPv4 / IPv6）；
  * CONNECT 隧道端到端（经假 SOCKS5 服务连真实 echo 服务）；
  * absolute-form GET 改写为 origin-form；
  * 上游拒绝连接 → 502、非 absolute-form → 400、请求头超限 → 400；
  * 上游返回「拒绝所有认证」→ 502。

集成部分全部走真实 TCP 回环，不 mock socket 层 —— 桥的价值就在协议转换，
mock 掉就测不出握手细节了。
"""
from __future__ import annotations

import asyncio
import contextlib

import pytest

from tools import socks2http as s2h

# ---------------------------------------------------------------------------
# 工具：假 SOCKS5 服务 / 回环 echo / 一次性读取
# ---------------------------------------------------------------------------


async def _read_addr(reader, atyp: int) -> tuple:
    """按已读到的 ATYP 继续读地址（ATYP 由调用方从 4 字节头里取出）。"""
    if atyp == s2h._ATYP_IPV4:
        host = ".".join(str(b) for b in await reader.readexactly(4))
    elif atyp == s2h._ATYP_IPV6:
        import ipaddress

        host = str(ipaddress.ip_address(await reader.readexactly(16)))
    else:
        ln = (await reader.readexactly(1))[0]
        host = (await reader.readexactly(ln)).decode()
    port = int.from_bytes(await reader.readexactly(2), "big")
    return host, port


async def _fake_socks(reader, writer, *, reject: bool = False,
                      deny_auth: bool = False) -> None:
    """最小 SOCKS5 服务：握手后直连目标并转发（像真代理那样）。"""
    try:
        _ver, n = await reader.readexactly(2)
        await reader.readexactly(n)
        if deny_auth:
            writer.write(b"\x05\xff")
            await writer.drain()
            return
        writer.write(b"\x05\x00")
        await writer.drain()

        _v, _cmd, _rsv, atyp = await reader.readexactly(4)
        host, port = await _read_addr(reader, atyp)
        if reject:
            writer.write(b"\x05\x05\x00\x01" + b"\x00" * 6)   # connection refused
            await writer.drain()
            return

        ur, uw = await asyncio.open_connection(host, port)
        writer.write(b"\x05\x00\x00\x01" + b"\x00" * 4 + b"\x00\x00")
        await writer.drain()
        await asyncio.gather(s2h._pipe(reader, uw), s2h._pipe(ur, writer),
                             return_exceptions=True)
    except (asyncio.IncompleteReadError, ConnectionError):
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _echo(reader, writer) -> None:
    try:
        while True:
            data = await reader.read(4096)
            if not data:
                break
            writer.write(b"echo:" + data)
            await writer.drain()
    except ConnectionError:
        pass
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _one_shot(reader, writer, sink: list) -> None:
    """记录首行请求，再回一个 200。"""
    try:
        head, _rest = await s2h.read_head(reader)
        sink.append(head.split(b"\r\n", 1)[0].decode())
        writer.write(b"HTTP/1.1 200 OK\r\nContent-Length: 2\r\n\r\nok")
        await writer.drain()
    finally:
        with contextlib.suppress(Exception):
            writer.close()


async def _start(handler, **kw):
    server = await asyncio.start_server(handler, "127.0.0.1", 0, **kw)
    port = server.sockets[0].getsockname()[1]
    return server, port


async def _bridge(socks_port: int, **kw):
    upstream = s2h.Upstream("127.0.0.1", socks_port)
    server = await s2h.serve("127.0.0.1", 0, upstream, **kw)
    return server, server.sockets[0].getsockname()[1]


# ---------------------------------------------------------------------------
# 单元：解析
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("raw,expected", [
    ("example.com:443", ("example.com", 443)),
    ("example.com", ("example.com", 80)),
    ("127.0.0.1:8080", ("127.0.0.1", 8080)),
    ("[::1]:443", ("::1", 443)),
    ("[::1]", ("::1", 80)),
])
def test_parse_authority_ok(raw, expected):
    t = s2h.parse_authority(raw)
    assert (t.host, t.port) == expected


@pytest.mark.parametrize("raw", ["", "  ", "host:", "host:abc", "host:0",
                                 "host:70000", "::1:443", "[::1"])
def test_parse_authority_rejects(raw):
    with pytest.raises(s2h.BadRequest):
        s2h.parse_authority(raw)


def test_parse_authority_default_port_for_connect():
    # CONNECT 默认端口应为 443（调用方传 443）
    assert s2h.parse_authority("example.com", 443).port == 443


@pytest.mark.parametrize("line,expected", [
    ("CONNECT example.com:443 HTTP/1.1", ("CONNECT", "example.com:443", "HTTP/1.1")),
    ("get http://a/b HTTP/1.0", ("GET", "http://a/b", "HTTP/1.0")),
])
def test_parse_request_line_ok(line, expected):
    assert s2h.parse_request_line(line) == expected


@pytest.mark.parametrize("line", ["", "CONNECT", "CONNECT a:1", "CONNECT a:1 SPDY/3"])
def test_parse_request_line_rejects(line):
    with pytest.raises(s2h.BadRequest):
        s2h.parse_request_line(line)


@pytest.mark.parametrize("raw,host,port", [
    ("socks5://1.2.3.4:1080", "1.2.3.4", 1080),
    ("socks5h://1.2.3.4:11111", "1.2.3.4", 11111),
    ("1.2.3.4:1080", "1.2.3.4", 1080),
    ("socks5://u:p@1.2.3.4:1080", "1.2.3.4", 1080),
])
def test_parse_upstream_ok(raw, host, port):
    up = s2h.parse_upstream(raw)
    assert (up.host, up.port) == (host, port)


@pytest.mark.parametrize("raw", ["", "http://1.2.3.4:8080", "socks5://"])
def test_parse_upstream_rejects(raw):
    with pytest.raises(ValueError):
        s2h.parse_upstream(raw)


def test_encode_addr_domain_ipv4_ipv6():
    assert s2h._encode_addr(s2h.Target("example.com", 443))[:2] == bytes([3, 11])
    assert s2h._encode_addr(s2h.Target("127.0.0.1", 80))[:1] == bytes([1])
    assert s2h._encode_addr(s2h.Target("::1", 80))[:1] == bytes([4])


def test_encode_addr_rejects_overlong_domain():
    with pytest.raises(s2h.BadRequest):
        s2h._encode_addr(s2h.Target("a" * 300, 80))


def test_build_origin_request_rewrites_absolute_form():
    target, payload = s2h.build_origin_request(
        "GET", "http://example.com/a/b?x=1&y=2", "HTTP/1.1", b"Host: example.com\r\n\r\n")
    assert (target.host, target.port) == ("example.com", 80)
    assert payload.startswith(b"GET /a/b?x=1&y=2 HTTP/1.1\r\n")
    assert b"Host: example.com" in payload


def test_build_origin_request_rejects_relative_target():
    with pytest.raises(s2h.BadRequest):
        s2h.build_origin_request("GET", "/a/b", "HTTP/1.1", b"")


# ---------------------------------------------------------------------------
# 集成：CONNECT 隧道
# ---------------------------------------------------------------------------


def test_connect_tunnel_echoes_both_ways():
    async def main():
        echo_srv, echo_port = await _start(_echo)
        socks_srv, socks_port = await _start(_fake_socks)
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write(f"CONNECT 127.0.0.1:{echo_port} HTTP/1.1\r\n"
                         f"Host: 127.0.0.1:{echo_port}\r\n\r\n".encode())
            await writer.drain()
            head, _ = await s2h.read_head(reader)
            assert head.startswith(b"HTTP/1.1 200")
            writer.write(b"hello")
            await writer.drain()
            assert await reader.readexactly(10) == b"echo:hello"
            writer.close()
        finally:
            for s in (br_srv, socks_srv, echo_srv):
                s.close()

    asyncio.run(main())


# ---------------------------------------------------------------------------
# 集成：absolute-form 改写
# ---------------------------------------------------------------------------


def test_absolute_form_get_is_rewritten_to_origin_form():
    async def main():
        seen: list = []
        origin_srv, origin_port = await _start(lambda r, w: _one_shot(r, w, seen))
        socks_srv, socks_port = await _start(_fake_socks)
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write((f"GET http://127.0.0.1:{origin_port}/a/b?x=1 HTTP/1.1\r\n"
                          f"Host: 127.0.0.1:{origin_port}\r\n\r\n").encode())
            await writer.drain()
            resp = await reader.read(200)
            assert b"200 OK" in resp
            assert seen == [f"GET /a/b?x=1 HTTP/1.1"]
            writer.close()
        finally:
            for s in (br_srv, socks_srv, origin_srv):
                s.close()

    asyncio.run(main())


# ---------------------------------------------------------------------------
# 集成：错误路径
# ---------------------------------------------------------------------------


def test_relative_target_returns_400():
    async def main():
        socks_srv, socks_port = await _start(_fake_socks)
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write(b"GET /a/b HTTP/1.1\r\n\r\n")
            await writer.drain()
            data = await reader.read(200)
            assert b"400" in data
            writer.close()
        finally:
            for s in (br_srv, socks_srv):
                s.close()

    asyncio.run(main())


def test_upstream_refuses_returns_502():
    async def main():
        socks_srv, socks_port = await _start(
            lambda r, w: _fake_socks(r, w, reject=True))
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            data = await reader.read(300)
            assert b"502" in data
            writer.close()
        finally:
            for s in (br_srv, socks_srv):
                s.close()

    asyncio.run(main())


def test_upstream_denies_all_auth_returns_502():
    async def main():
        socks_srv, socks_port = await _start(
            lambda r, w: _fake_socks(r, w, deny_auth=True))
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write(b"CONNECT example.com:443 HTTP/1.1\r\n\r\n")
            await writer.drain()
            data = await reader.read(300)
            assert b"502" in data
            writer.close()
        finally:
            for s in (br_srv, socks_srv):
                s.close()

    asyncio.run(main())


def test_oversized_header_returns_400():
    async def main():
        socks_srv, socks_port = await _start(_fake_socks)
        br_srv, br_port = await _bridge(socks_port)
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", br_port)
            writer.write(b"CONNECT example.com:443 HTTP/1.1\r\n")
            writer.write(b"X-Pad: " + b"a" * (s2h.MAX_HEAD_BYTES + 1024))
            await writer.drain()
            data = await reader.read(300)
            assert b"400" in data
            writer.close()
        finally:
            for s in (br_srv, socks_srv):
                s.close()

    asyncio.run(main())


def test_bridge_reports_counters():
    async def main():
        socks_srv, socks_port = await _start(_fake_socks)
        bridge = s2h.BridgeServer(s2h.Upstream("127.0.0.1", socks_port))
        srv = await asyncio.start_server(bridge.handle, "127.0.0.1", 0)
        port = srv.sockets[0].getsockname()[1]
        try:
            reader, writer = await asyncio.open_connection("127.0.0.1", port)
            writer.write(b"GET /relative HTTP/1.1\r\n\r\n")
            await writer.drain()
            await reader.read(200)
            assert bridge.connections == 1
            assert bridge.failures == 1
            writer.close()
        finally:
            srv.close()
            socks_srv.close()

    asyncio.run(main())
