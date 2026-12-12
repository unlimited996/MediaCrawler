# -*- coding: utf-8 -*-
"""最小 HTTP 代理 → SOCKS5 桥（给 ffmpeg 用）。

为什么需要它
------------
ffmpeg 的 HTTP 协议（`libavformat/http.c`）只认 `-http_proxy` / `http_proxy`
环境变量，且只实现 **HTTP CONNECT**；`ALL_PROXY` / `HTTPS_PROXY` 一律不读。
而本项目的出口是 `awg-socks5-router` 提供的 `socks5://192.168.10.38:11111`，
协议不通用 —— 直接把 socks 地址塞给 ffmpeg 只会白等到超时。

`tools/fetch_proxy.ffmpeg_proxy()` 已经约定：ffmpeg 走 `FETCH_PROXY_HTTP`。
本模块就是那个 HTTP 入口：监听一个端口，把 CONNECT（https）与
absolute-form（http）请求转成 SOCKS5 隧道。

为什么不用现成的 gost / privoxy 镜像
------------------------------------
部署环境走镜像白名单，实测 `ginuerzh/gost`、`vimagick/privoxy`、
`dockurr/privoxy` **全部拉取被拒**（not in the allowlist）。纯标准库实现
可以复用应用镜像，不引入新的镜像依赖，也能被单测覆盖。

用法
----
    python -m tools.socks2http --listen 0.0.0.0:8118
    python -m tools.socks2http --listen 0.0.0.0:8118 --socks socks5://10.0.0.2:1080
    # 上游默认取 FETCH_PROXY（与环境变量同源），可用 --socks 覆盖

支持的请求形态
--------------
1. `CONNECT host:443 HTTP/1.1` —— ffmpeg 访问 **https** HLS 分片走这条；
2. `GET http://host/path HTTP/1.1` —— ffmpeg 访问 **http** 源走这条
   （absolute-form），本模块会改写为 origin-form 再转发。

限制（有意为之）
----------------
* 只做 CONNECT / absolute-form GET|HEAD|POST，不做缓存、不做鉴权、不做 ACL
  —— 它是给内网 ffmpeg 用的单向出口，不应对外暴露；
* SOCKS5 只支持「无认证」与「用户名口令」两种方式；
* 不转发 UDP ASSOCIATE（HTTP 代理本身也没有 UDP 语义）。
"""
from __future__ import annotations

import argparse
import asyncio
import contextlib
import ipaddress
import os
import sys
from dataclasses import dataclass
from typing import Optional, Sequence, Tuple
from urllib.parse import urlsplit

#: 单次请求头上限：正常代理请求头不会超过几 KB，超过基本是误连/攻击
MAX_HEAD_BYTES = 64 * 1024

#: SOCKS5 常量
_SOCKS_VER = 0x05
_AUTH_NONE = 0x00
_AUTH_USERPASS = 0x02
_CMD_CONNECT = 0x01
_ATYP_IPV4 = 0x01
_ATYP_DOMAIN = 0x03
_ATYP_IPV6 = 0x04

_REP_TEXT = {
    0x01: "general SOCKS server failure",
    0x02: "connection not allowed by ruleset",
    0x03: "network unreachable",
    0x04: "host unreachable",
    0x05: "connection refused",
    0x06: "TTL expired",
    0x07: "command not supported",
    0x08: "address type not supported",
}


class BridgeError(Exception):
    """桥接失败（用于返回 502）。"""


class BadRequest(Exception):
    """客户端请求不合法（用于返回 400）。"""


@dataclass(frozen=True)
class Target:
    host: str
    port: int


@dataclass(frozen=True)
class Upstream:
    """上游 SOCKS5 地址。"""

    host: str
    port: int
    username: str = ""
    password: str = ""

    def __str__(self) -> str:  # pragma: no cover - 仅日志
        auth = f"{self.username}@" if self.username else ""
        return f"socks5://{auth}{self.host}:{self.port}"


# ---------------------------------------------------------------------------
# 解析
# ---------------------------------------------------------------------------

def parse_authority(authority: str, default_port: int = 80) -> Target:
    """解析 `host:port` / `host` / `[::1]:443` / `[::1]`。"""
    text = (authority or "").strip()
    if not text:
        raise BadRequest("空的目标地址")
    if text.startswith("["):                     # IPv6 字面量
        end = text.find("]")
        if end == -1:
            raise BadRequest(f"IPv6 地址缺少 ']'：{authority}")
        host = text[1:end]
        rest = text[end + 1:]
        if rest.startswith(":"):
            return Target(host, _parse_port(rest[1:], authority))
        if rest:
            raise BadRequest(f"IPv6 地址格式非法：{authority}")
        return Target(host, default_port)
    if text.count(":") == 1:
        host, _, port = text.partition(":")
        return Target(host, _parse_port(port, authority))
    if ":" in text:                              # 未加方括号的 IPv6
        raise BadRequest(f"IPv6 地址必须加方括号：{authority}")
    return Target(text, default_port)


def _parse_port(raw: str, authority: str) -> int:
    if not raw:
        raise BadRequest(f"端口为空：{authority}")
    try:
        port = int(raw)
    except ValueError:
        raise BadRequest(f"端口非数字：{authority}") from None
    if not (0 < port < 65536):
        raise BadRequest(f"端口越界：{authority}")
    return port


def parse_request_line(line: str) -> Tuple[str, str, str]:
    """拆 `METHOD TARGET VERSION`。"""
    parts = (line or "").strip().split()
    if len(parts) != 3:
        raise BadRequest(f"请求行格式非法：{line!r}")
    method, target, version = parts
    if not version.upper().startswith("HTTP/"):
        raise BadRequest(f"不是 HTTP 请求：{line!r}")
    return method.upper(), target, version


def parse_upstream(raw: str) -> Upstream:
    """解析 `socks5://[user:pass@]host:port`（也接受裸 `host:port`）。"""
    text = (raw or "").strip()
    if not text:
        raise ValueError("未配置上游 SOCKS5 地址（--socks 或 FETCH_PROXY）")
    if "://" not in text:
        text = "socks5://" + text
    parts = urlsplit(text)
    scheme = parts.scheme.lower()
    if scheme not in ("socks5", "socks5h", "socks"):
        raise ValueError(f"上游必须是 SOCKS5：{raw}")
    host = parts.hostname or ""
    port = parts.port or 1080
    if not host:
        raise ValueError(f"上游地址缺少主机：{raw}")
    return Upstream(host=host, port=port,
                    username=parts.username or "",
                    password=parts.password or "")


def build_origin_request(method: str, target: str, version: str,
                         rest_headers: bytes) -> Tuple[Target, bytes]:
    """把 absolute-form 请求改写成 origin-form。

    ffmpeg 走 http 源时发的是 `GET http://host/path HTTP/1.1`；
    SOCKS5 隧道只负责建连接，请求行必须是 `GET /path HTTP/1.1`。
    """
    parts = urlsplit(target)
    if parts.scheme.lower() not in ("http", "https"):
        raise BadRequest(f"非 absolute-form 请求，无法代理：{target}")
    host = parts.hostname or ""
    if not host:
        raise BadRequest(f"URL 缺少主机：{target}")
    port = parts.port or (443 if parts.scheme.lower() == "https" else 80)
    path = parts.path or "/"
    if parts.query:
        path += "?" + parts.query
    line = f"{method} {path} {version}\r\n".encode("latin-1")
    return Target(host, port), line + rest_headers


async def read_head(reader: asyncio.StreamReader,
                    limit: int = MAX_HEAD_BYTES) -> Tuple[bytes, bytes]:
    """读到 `\\r\\n\\r\\n` 为止，返回 (头部, 头部之后已读到的多余字节)。"""
    buf = b""
    while True:
        idx = buf.find(b"\r\n\r\n")
        if idx != -1:
            end = idx + 4
            return buf[:end], buf[end:]
        chunk = await reader.read(4096)
        if not chunk:
            raise BadRequest("客户端在请求头结束前断开")
        buf += chunk
        if len(buf) > limit:
            raise BadRequest("请求头超过 64KB")


def split_head(head: bytes) -> Tuple[str, bytes]:
    """返回 (请求行, 其余头部字节)。"""
    text = head.split(b"\r\n", 1)
    first = text[0].decode("latin-1", "replace")
    rest = text[1] if len(text) > 1 else b""
    return first, rest


# ---------------------------------------------------------------------------
# SOCKS5 客户端
# ---------------------------------------------------------------------------

async def socks5_connect(reader: asyncio.StreamReader, writer: asyncio.StreamWriter,
                         target: Target, upstream: Upstream) -> None:
    """在已建立的 TCP 连接上完成 SOCKS5 握手 + CONNECT。失败抛 BridgeError。"""
    if upstream.username:
        writer.write(bytes([_SOCKS_VER, 2, _AUTH_NONE, _AUTH_USERPASS]))
    else:
        writer.write(bytes([_SOCKS_VER, 1, _AUTH_NONE]))
    await writer.drain()

    ver, method = await _read_exact(reader, 2)
    if ver != _SOCKS_VER:
        raise BridgeError(f"上游不是 SOCKS5（version={ver}）")
    if method == 0xFF:
        raise BridgeError("上游拒绝了所有认证方式")
    if method == _AUTH_USERPASS:
        if not upstream.username:
            raise BridgeError("上游要求用户名口令，但未配置")
        user = upstream.username.encode()
        pwd = upstream.password.encode()
        writer.write(bytes([0x01, len(user)]) + user + bytes([len(pwd)]) + pwd)
        await writer.drain()
        _v, status = await _read_exact(reader, 2)
        if status != 0:
            raise BridgeError("SOCKS5 用户名口令认证失败")
    elif method != _AUTH_NONE:
        raise BridgeError(f"上游返回不支持的认证方式：{method}")

    writer.write(bytes([_SOCKS_VER, _CMD_CONNECT, 0x00]) + _encode_addr(target))
    await writer.drain()

    _ver, rep, _rsv, atyp = await _read_exact(reader, 4)
    if rep != 0:
        raise BridgeError(_REP_TEXT.get(rep, f"CONNECT 失败（rep={rep}）"))
    # 读掉 BND.ADDR + BND.PORT
    if atyp == _ATYP_IPV4:
        await _read_exact(reader, 4 + 2)
    elif atyp == _ATYP_IPV6:
        await _read_exact(reader, 16 + 2)
    elif atyp == _ATYP_DOMAIN:
        (ln,) = await _read_exact(reader, 1)
        await _read_exact(reader, ln + 2)
    else:
        raise BridgeError(f"CONNECT 回复的地址类型非法：{atyp}")


def _encode_addr(target: Target) -> bytes:
    host = target.host
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        raw = host.encode("idna") if not host.isascii() else host.encode()
        if len(raw) > 255:
            raise BadRequest(f"域名过长：{host}") from None
        return bytes([_ATYP_DOMAIN, len(raw)]) + raw + target.port.to_bytes(2, "big")
    if ip.version == 4:
        return bytes([_ATYP_IPV4]) + ip.packed + target.port.to_bytes(2, "big")
    return bytes([_ATYP_IPV6]) + ip.packed + target.port.to_bytes(2, "big")


async def _read_exact(reader: asyncio.StreamReader, n: int) -> bytes:
    try:
        return await reader.readexactly(n)
    except asyncio.IncompleteReadError:
        raise BridgeError("上游提前断开连接") from None


# ---------------------------------------------------------------------------
# 转发
# ---------------------------------------------------------------------------

async def _pipe(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        while True:
            data = await reader.read(65536)
            if not data:
                break
            writer.write(data)
            await writer.drain()
    except (ConnectionError, asyncio.IncompleteReadError):
        pass
    finally:
        with contextlib.suppress(Exception):
            if writer.can_write_eof():
                writer.write_eof()


async def _relay(a: asyncio.StreamReader, aw: asyncio.StreamWriter,
                 b: asyncio.StreamReader, bw: asyncio.StreamWriter) -> None:
    await asyncio.gather(_pipe(a, bw), _pipe(b, aw), return_exceptions=True)


def _reply(writer: asyncio.StreamWriter, status: str, body: bytes = b"") -> None:
    payload = (f"HTTP/1.1 {status}\r\n"
               f"Content-Length: {len(body)}\r\n"
               "Connection: close\r\n\r\n").encode("latin-1") + body
    writer.write(payload)


# ---------------------------------------------------------------------------
# 服务
# ---------------------------------------------------------------------------

class BridgeServer:
    """把 HTTP 代理请求转成 SOCKS5 隧道。"""

    def __init__(self, upstream: Upstream, *, verbose: bool = False) -> None:
        self.upstream = upstream
        self.verbose = verbose
        self.connections = 0
        self.failures = 0

    def _log(self, msg: str) -> None:
        if self.verbose:
            print(f"[socks2http] {msg}", flush=True)

    async def handle(self, creader: asyncio.StreamReader,
                     cwriter: asyncio.StreamWriter) -> None:
        self.connections += 1
        ureader = uwriter = None
        try:
            try:
                head, leftover = await read_head(creader)
                first, rest = split_head(head)
                method, target_text, version = parse_request_line(first)
            except BadRequest as e:
                self.failures += 1
                self._log(f"400 {e}")
                _reply(cwriter, "400 Bad Request", str(e).encode())
                return

            if method == "CONNECT":
                try:
                    target = parse_authority(target_text, 443)
                except BadRequest as e:
                    self.failures += 1
                    _reply(cwriter, "400 Bad Request", str(e).encode())
                    return
                payload = b""
            else:
                try:
                    target, payload = build_origin_request(
                        method, target_text, version, rest)
                except BadRequest as e:
                    self.failures += 1
                    self._log(f"400 {e}")
                    _reply(cwriter, "400 Bad Request", str(e).encode())
                    return

            try:
                ureader, uwriter = await asyncio.open_connection(
                    self.upstream.host, self.upstream.port)
                await socks5_connect(ureader, uwriter, target, self.upstream)
            except (BridgeError, OSError) as e:
                self.failures += 1
                self._log(f"502 {target.host}:{target.port} {e}")
                _reply(cwriter, "502 Bad Gateway", str(e).encode())
                return

            self._log(f"{method} {target.host}:{target.port}")
            if method == "CONNECT":
                cwriter.write(b"HTTP/1.1 200 Connection Established\r\n\r\n")
                await cwriter.drain()
                if leftover:
                    uwriter.write(leftover)
                    await uwriter.drain()
            else:
                uwriter.write(payload + leftover)
                await uwriter.drain()

            await _relay(creader, cwriter, ureader, uwriter)
        finally:
            for w in (cwriter, uwriter):
                if w is not None:
                    with contextlib.suppress(Exception):
                        w.close()


async def serve(listen_host: str, listen_port: int, upstream: Upstream,
                *, verbose: bool = False) -> asyncio.AbstractServer:
    server_bridge = BridgeServer(upstream, verbose=verbose)
    return await asyncio.start_server(
        server_bridge.handle, listen_host, listen_port, reuse_address=True)


def _parse_listen(raw: str) -> Tuple[str, int]:
    host, _, port = (raw or "").rpartition(":")
    if not host:
        host = "0.0.0.0"
    return host, _parse_port(port, raw)


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.socks2http",
        description="HTTP 代理 → SOCKS5 桥（给 ffmpeg 的 -http_proxy 用）")
    parser.add_argument("--listen", default=os.getenv("SOCKS2HTTP_LISTEN", "0.0.0.0:8118"),
                        help="监听地址（默认 0.0.0.0:8118）")
    parser.add_argument("--socks", default="",
                        help="上游 SOCKS5（默认取 FETCH_PROXY）")
    parser.add_argument("--verbose", action="store_true", help="打印每条连接")
    args = parser.parse_args(argv)

    raw_upstream = args.socks or os.getenv("FETCH_PROXY", "")
    try:
        upstream = parse_upstream(raw_upstream)
        host, port = _parse_listen(args.listen)
    except (ValueError, BadRequest) as e:
        print(f"[socks2http] 启动失败：{e}", file=sys.stderr, flush=True)
        return 2

    async def _main() -> None:
        server = await serve(host, port, upstream, verbose=args.verbose)
        print(f"[socks2http] 监听 {host}:{port} → {upstream}", flush=True)
        async with server:
            await server.serve_forever()

    try:
        asyncio.run(_main())
    except KeyboardInterrupt:
        return 0
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
