# -*- coding: utf-8 -*-
"""通用取媒体代理（FETCH_PROXY）与失败退化策略。

图片备份（tools/media_backup.py）与视频转储（tools/video_store.py）共用：
下载阶段失败时（连接被拒 / 超时 / 大包被掐断 / CDN 按出口 IP 回 403 /
防盗链 HTML 页），改用内网通用代理再试一次。

代理地址取 compose 的 ``FETCH_PROXY``，缺省即群晖上的出口
``socks5://192.168.10.38:11111``（**该端口是 SOCKS5，写成 http:// 会让
代理退路完全失效**）；把它设成 ``off`` / 空串可关闭退路（只想直连的部署）。

三条硬约束：
1. **先直连、失败才走代理**：代理是退路不是默认出口，正常抓取不增加
   内网代理的带宽与延迟成本；同一轮「直连 + 代理」只算一次尝试。
2. **单条最多 3 次尝试**（``MAX_ATTEMPTS``，媒体表 ``max_retries`` 列）：
   到顶转 ``failed`` 并打 ``manual_required``（需人工处理），后台循环不再
   自动挑它，只能人工重试。
3. **重试只作用于失败项**：已 ``uploaded`` 的记录在重试入口处直接跳过，
   不重新下载、不覆盖已成功转储的对象。
"""
from __future__ import annotations

import os
from typing import Any, Dict, List, Optional
from urllib.parse import urlsplit, urlunsplit

#: compose 中 FETCH_PROXY 的默认值（群晖内网通用出口）
#:
#: ⚠️ 协议前缀不是装饰，写错等于没有代理（2026-12-12 实测）：
#:    192.168.10.38:11111 实际是 **SOCKS5** 出口。写成 ``http://`` 时
#:    HTTP CONNECT 会被直接掐断（Proxy CONNECT aborted），「直连失败 →
#:    改走代理」这条兜底永远失败，表现为图片备份大面积 ConnectError。
#:    默认值因此统一为 socks5（httpx 需 socksio，requirements-core 已带
#:    httpx[socks]）；ffmpeg 只认 HTTP，走 ``ffmpeg_proxy()`` 换算到
#:    ``FETCH_PROXY_HTTP``。
DEFAULT_FETCH_PROXY = "socks5://192.168.10.38:11111"
#: 单条记录的自动尝试上限（含首次；到顶即转「需人工处理」）
MAX_ATTEMPTS = 3
#: 每条记录保留的失败尝试明细条数上限（写进 ext.attempts）
ATTEMPT_KEEP = 10

#: 这些值等价于「显式关闭代理退路」（留空不算：留空回落到默认地址）
_DISABLED = {"0", "off", "none", "false", "no", "disable", "disabled"}

#: SOCKS 家族协议（httpx 支持 socks5/socks5h，但必须装 socksio）
_SOCKS_SCHEMES = {"socks5", "socks5h", "socks4", "socks4a"}
#: 只有 socksio 装好，httpx 才能建 SOCKS 连接；缺它会在构造客户端时抛
#: ImportError("Using SOCKS proxy, but the 'socksio' package is not installed")
_SOCKSIO_PROBE: Optional[bool] = None
#: socks 不可用时，同一台代理上是否有并行暴露的 HTTP 端口（ffmpeg 只能用它）
_WARNED: set = set()

#: 平台 Referer：图床/视频 CDN 普遍校验来源，缺了直接 403
_PLATFORM_REFERER = {
    "xhs": "https://www.xiaohongshu.com/",
    "dy": "https://www.douyin.com/",
    "ks": "https://www.kuaishou.com/",
    "bili": "https://www.bilibili.com/",
    "bilibili": "https://www.bilibili.com/",
    "wb": "https://weibo.com/",
    "tieba": "https://tieba.baidu.com/",
    "zhihu": "https://www.zhihu.com/",
    # 草榴：正文图走 CDN（image.acg.lol 等），带站点 Referer 更稳
    "t66y": "https://can.tcp.pp.ua/",
}

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")


class FetchError(RuntimeError):
    """取媒体失败：保留 HTTP 状态码与失败类别，决定要不要换出口重试。"""

    def __init__(self, message: str, *, status: Optional[int] = None,
                 kind: str = "http", url: str = ""):
        super().__init__(message)
        self.status = status
        #: transport(连接层) / http(状态码) / content(防盗链页等) / limit(超限)
        self.kind = kind
        self.url = url


def mask_proxy(url: str) -> str:
    """日志/记录里展示代理时抹掉凭据（内网代理常带 user:pass）。"""
    if not url:
        return ""
    try:
        p = urlsplit(url)
        if p.username or p.password:
            host = p.hostname or ""
            netloc = f"{host}:{p.port}" if p.port else host
            return urlunsplit((p.scheme, f"***@{netloc}", p.path, p.query, ""))
    except Exception:  # noqa: BLE001
        return "***"
    return url


def normalize_proxy(url: str) -> str:
    """把配置里写的代理串补成标准 URL，顺手统一 SOCKS 写法。

    - 缺协议前缀（``192.168.10.38:11111``）补 ``http://``：内网这两种代理
      里 HTTP/Privoxy 才是常配的默认形态，猜错也只是回落到「不可用」而
      不会是另一种协议的静默错连；
    - ``socks5h://`` → ``socks5://``：httpx 只认后者的 scheme 名（域名解析
      行为一致，都是远端解析）。
    """
    val = (url or "").strip()
    if not val:
        return ""
    if "://" not in val:
        val = "http://" + val
    low = val.lower()
    if low.startswith("socks5h://"):
        val = "socks5://" + val[len("socks5h://"):]
    elif low.startswith("socks4a://"):
        val = "socks4://" + val[len("socks4a://"):]
    return val


def scheme_of(url: str) -> str:
    """取代理协议名（小写，无协议串时按 http）。"""
    if not url:
        return ""
    try:
        return (urlsplit(url).scheme or "http").lower()
    except Exception:  # noqa: BLE001
        return ""


def is_socks(url: str) -> bool:
    return scheme_of(url) in _SOCKS_SCHEMES


def socksio_available() -> bool:
    """socksio 是否可用（httpx 走 SOCKS 的前置依赖，缺了必然 ImportError）。"""
    global _SOCKSIO_PROBE
    if _SOCKSIO_PROBE is None:
        try:
            import socksio  # noqa: F401
            _SOCKSIO_PROBE = True
        except Exception:  # noqa: BLE001
            _SOCKSIO_PROBE = False
    return _SOCKSIO_PROBE


def http_fallback_url(url: str) -> str:
    """给「只支持 HTTP 代理」的客户端（ffmpeg）找同一台代理的 HTTP 入口。

    SOCKS 端口和 HTTP 端口是两个不同协议的服务，不能互换；只有部署方明确
    告知并行暴露了 HTTP 端口（``FETCH_PROXY_HTTP``）才用它，否则返回空串
    （宁可不走代理，也不要拿 socks 地址去骗 ffmpeg 白等超时）。
    """
    raw = (os.getenv("FETCH_PROXY_HTTP") or "").strip()
    if raw.lower() in _DISABLED:
        return ""
    return normalize_proxy(raw)


def _warn_once(key: str, msg: str, *args: Any) -> None:
    """同一类告警整进程只打一次（批处理里每条记录重复刷屏没意义）。"""
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        from tools import utils
        utils.logger.warning(msg, *args)
    except Exception:  # noqa: BLE001
        pass


def httpx_proxy(proxy: str) -> str:
    """把配置代理转成 httpx 能真正连上的地址（否则返回空串 = 直连）。

    - HTTP/HTTPS 代理：原样用；
    - SOCKS + socksio 可用：原样用（httpx 支持）；
    - SOCKS + socksio 缺失：不用它（构造客户端就会抛 ImportError），
      有 ``FETCH_PROXY_HTTP`` 时改用它，否则直接放弃代理退路。
    """
    px = normalize_proxy(proxy)
    if not px:
        return ""
    if not is_socks(px):
        return px
    if socksio_available():
        return px
    alt = http_fallback_url(px)
    _warn_once(
        "socks-no-socksio",
        "[fetch-proxy] 配置的 %s 是 SOCKS 代理，但镜像内缺少 socksio 依赖，"
        "无法通过它取媒体；%s", mask_proxy(px),
        f"改走 FETCH_PROXY_HTTP={mask_proxy(alt)}" if alt else
        "已忽略该代理（请改用 http:// 的 Privoxy 端口，或安装 httpx[socks]）")
    return alt


def ffmpeg_proxy(proxy: str) -> str:
    """ffmpeg 用的代理：它只认 HTTP，SOCKS 必须换同机 HTTP 端口。"""
    px = normalize_proxy(proxy)
    if not px:
        return ""
    if not is_socks(px):
        return px
    alt = http_fallback_url(px)
    if not alt:
        _warn_once(
            "ffmpeg-socks",
            "[fetch-proxy] HLS 转码需要 ffmpeg，它不支持 SOCKS 代理 %s；"
            "如需转码走代理请设置 FETCH_PROXY_HTTP=http://<host>:<port>",
            mask_proxy(px))
    return alt


def proxy_url() -> str:
    """当前通用代理地址；未配置或显式关闭返回空串。

    优先 ``FETCH_PROXY``；老部署只配了 ``T66Y_IMAGE_FETCH_PROXY`` 时
    沿用它（语义上就是同一个内网出口），两者都没写则用默认地址。
    返回值已做协议归一化，且已验证当前进程能否真正使用该协议。
    """
    raw = os.getenv("FETCH_PROXY")
    if raw is None:
        raw = os.getenv("T66Y_IMAGE_FETCH_PROXY")
    val = (raw or "").strip()
    if val.lower() in _DISABLED:
        return ""
    return httpx_proxy(val or DEFAULT_FETCH_PROXY)


async def warn_if_protocol_mismatch(timeout: float = 6.0) -> str:
    """启动自检：配置成 http:// 但端口其实是 SOCKS5 时给出明确告警。

    背景（2026-12-12 实测）：`FETCH_PROXY=http://192.168.10.38:11111`，而该
    端口实际是 **SOCKS5**。HTTP CONNECT 会被直接掐断（`Proxy CONNECT aborted`），
    于是「直连失败 → 改走代理」这一步永远失败 —— 表现为图片备份 42% 的
    `ConnectError`，而配置看起来完全正常，极难排查。

    这里只在启动时探测一次：http 不通、同端口 socks5h 通 → 打一条明确告警。
    不改任何运行行为（协议该由配置决定），只把"沉默的错配"变成可见的提示。

    返回可用的替代地址；配置本身没问题、或两个协议都不通时返回空串。
    """
    px = proxy_url()
    if not px or not px.lower().startswith(("http://", "https://")):
        return ""
    hostport = px.split("://", 1)[1]
    alt = f"socks5h://{hostport}"
    check = os.getenv("FETCH_PROXY_CHECK_URL", "https://23img.com/")

    async def _head(proxy: str) -> bool:
        # 注意：httpx 0.28 的 proxy 只能给到 AsyncClient，不能给请求方法
        try:
            import httpx

            async with httpx.AsyncClient(trust_env=False, timeout=timeout,
                                         follow_redirects=True,
                                         proxy=proxy) as c:
                await c.head(check)
                return True
        except Exception:
            return False

    if await _head(px):
        return ""          # 配置的 http 代理可用，无需干预
    if not await _head(alt):
        return ""          # 两种协议都不通：可能是代理本身挂了，不臆测
    _warn_once(
        "proxy-protocol-mismatch",
        "[fetch-proxy] 配置的 %s 不是可用的 HTTP 代理，但同端口的 %s 可用 —— "
        "说明该端口实际是 SOCKS5。请把 FETCH_PROXY 改成 %s，"
        "否则「直连失败改走代理」会一直失败（大量 ConnectError）。",
        mask_proxy(px), mask_proxy(alt), alt)
    # 自愈：把纠正后的地址写回进程环境，下游（media_backup / video_store /
    # t66y 各 client）都通过 proxy_url() 取值，一处修正全链路生效。
    # 不想要这种"自动纠正"的部署可设 FETCH_PROXY_AUTOFIX=0。
    if os.getenv("FETCH_PROXY_AUTOFIX", "1").strip().lower() not in _DISABLED:
        os.environ["FETCH_PROXY"] = alt
        _warn_once(
            "proxy-protocol-autofix",
            "[fetch-proxy] 已自动改用 %s 作为取媒体代理"
            "（设 FETCH_PROXY_AUTOFIX=0 可关闭该自动纠正）", alt)
    return alt


def proxy_timeout_kwargs(proxy: str) -> Dict[str, Any]:
    """httpx 超时参数：走代理时连接超时收紧，代理不可用要立刻失败。

    代理是内网地址，跨网络环境时可能完全不可达；若沿用 60s 的连接超时，
    每个失败项都要多等一分钟才登记失败，批处理会被拖死。
    """
    import httpx

    if proxy:
        return {"timeout": httpx.Timeout(connect=5.0, read=60.0,
                                         write=30.0, pool=10.0)}
    return {"timeout": 60}


def referer_for(platform: str) -> str:
    return _PLATFORM_REFERER.get(str(platform or "").lower(),
                                 "https://www.baidu.com/")


def is_transport_error(exc: BaseException) -> bool:
    """连接层故障（换出口可能有效）；HTTP 状态码错误不算在这里。

    代理地址本身不可用（协议不受支持 / scheme 写错 / 缺 socksio）也归到
    这一类：对这个出口来说就是"连不通"，换成直连或下一个出口才可能成功。
    """
    import httpx

    if isinstance(exc, (ImportError, ValueError)):
        text = str(exc).lower()
        return "socks" in text or "proxy" in text
    return isinstance(exc, (httpx.TransportError, ConnectionError,
                            TimeoutError, OSError))


def should_try_proxy(exc: BaseException) -> bool:
    """这次失败换出口还有没有意义。

    - 连接层故障：直连不通，代理大概率能通 → 试；
    - 401/403/407/408/429、5xx：出口 IP 被限流/地域封锁的典型表现 → 试；
    - 防盗链 HTML、内容类型不对：换个出口常能拿到真图 → 试；
    - 404 / 410 / 体积超限：换出口没意义 → 不试（直接按失败登记）。
    """
    if isinstance(exc, FetchError):
        if exc.kind in ("transport", "content"):
            return True
        if exc.kind == "limit":
            return False
        code = int(exc.status or 0)
        return code in (401, 403, 407, 408, 425, 429) or code >= 500
    return is_transport_error(exc)


def candidates() -> List[str]:
    """尝试序列：``["", proxy]``；代理关闭时只有直连（空串代表直连）。"""
    px = proxy_url()
    return ["", px] if px else [""]


def append_attempt(ext: Optional[Dict[str, Any]], *, url: str, platform: str,
                   via_proxy: bool, proxy: str, error: str,
                   at: str) -> Dict[str, Any]:
    """把一次失败尝试追加到记录 ext.attempts（保留最近 N 条）。"""
    out = dict(ext or {})
    items = list(out.get("attempts") or [])
    items.append({
        "at": at,
        "platform": platform or "",
        "url": (url or "")[:1000],
        "via_proxy": bool(via_proxy),
        "proxy": mask_proxy(proxy) if via_proxy else "",
        "error": (error or "")[:400],
    })
    out["attempts"] = items[-ATTEMPT_KEEP:]
    return out


def clear_attempts(ext: Optional[Dict[str, Any]]) -> Dict[str, Any]:
    """成功转储后清掉失败痕迹（manual_required 一并复位）。"""
    out = dict(ext or {})
    out.pop("attempts", None)
    out.pop("manual_required", None)
    out.pop("exhausted_at", None)
    return out


def attempts_of(ext: Optional[Dict[str, Any]]) -> List[Dict[str, Any]]:
    return list((ext or {}).get("attempts") or [])


def needs_manual(ext: Optional[Dict[str, Any]]) -> bool:
    return bool((ext or {}).get("manual_required"))


def platform_of_url(url: str) -> str:
    """从媒体地址猜来源平台（记录里 platform 为空时的兜底）。"""
    host = ""
    try:
        host = (urlsplit(url or "").hostname or "").lower()
    except Exception:  # noqa: BLE001
        return "unknown"
    if not host:
        return "unknown"
    table = (
        ("xhscdn", "xhs"), ("xiaohongshu", "xhs"),
        ("bilivideo", "bili"), ("bilibili", "bili"), ("hdslb", "bili"),
        ("douyin", "dy"), ("douyinvod", "dy"), ("iesdouyin", "dy"),
        ("kuaishou", "ks"), ("kwimgs", "ks"),
        ("weibo", "wb"), ("sinaimg", "wb"),
        ("tieba", "tieba"), ("baidu", "tieba"),
        ("zhimg", "zhihu"), ("zhihu", "zhihu"),
        ("t66y", "t66y"), ("acg.lol", "t66y"), ("tcp.pp.ua", "t66y"),
    )
    for marker, code in table:
        if marker in host:
            return code
    return "unknown"
