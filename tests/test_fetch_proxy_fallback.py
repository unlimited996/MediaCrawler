# -*- coding: utf-8 -*-
"""FETCH_PROXY 代理退路：图片备份 / 视频转储失败后的重试策略。

覆盖四条硬约束：
1. 直连成功不碰代理；
2. 直连失败（连接层 / 403 / 防盗链）才走代理；404 这类换出口无意义的
   错误不浪费一次代理请求；
3. 单条最多 3 次尝试，到顶转 failed + manual_required（需人工处理）；
4. 重试只作用于失败项：uploaded 的记录在重试入口被跳过。
"""
from __future__ import annotations

import asyncio
import sys
from pathlib import Path

import httpx
import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from tools import fetch_proxy as fp  # noqa: E402


# ---------------------------------------------------------------------------
# 代理地址与判定
# ---------------------------------------------------------------------------

def test_proxy_url_default_and_disable(monkeypatch):
    monkeypatch.delenv("FETCH_PROXY", raising=False)
    monkeypatch.delenv("T66Y_IMAGE_FETCH_PROXY", raising=False)
    assert fp.proxy_url() == "socks5://192.168.10.38:11111"

    # 留空 = 用默认地址（compose 里 ${FETCH_PROXY:-默认} 的语义）
    monkeypatch.setenv("FETCH_PROXY", "")
    assert fp.proxy_url() == "socks5://192.168.10.38:11111"

    monkeypatch.setenv("FETCH_PROXY", "http://10.0.0.9:8080")
    assert fp.proxy_url() == "http://10.0.0.9:8080"
    assert fp.candidates() == ["", "http://10.0.0.9:8080"]

    for off in ("off", "none", "0"):
        monkeypatch.setenv("FETCH_PROXY", off)
        assert fp.proxy_url() == ""
        assert fp.candidates() == [""], "关闭代理后只允许直连"


def test_proxy_url_falls_back_to_legacy_env(monkeypatch):
    monkeypatch.delenv("FETCH_PROXY", raising=False)
    monkeypatch.setenv("T66Y_IMAGE_FETCH_PROXY", "http://legacy:3128")
    assert fp.proxy_url() == "http://legacy:3128"


def test_should_try_proxy_matrix():
    assert fp.should_try_proxy(httpx.ConnectError("boom"))
    assert fp.should_try_proxy(TimeoutError("slow"))
    # 代理地址本身不可用（协议不支持 / 缺 socksio）：这个出口就算废的
    assert fp.should_try_proxy(
        ImportError("Using SOCKS proxy, but the 'socksio' package is not installed"))
    assert fp.should_try_proxy(ValueError("Unknown scheme for proxy URL"))
    # 出口 IP 被限 / 防盗链：换出口有意义
    for code in (401, 403, 429, 500, 502, 503):
        assert fp.should_try_proxy(fp.FetchError("x", status=code)), code
    assert fp.should_try_proxy(fp.FetchError("html", status=200, kind="content"))
    # 真没了 / 超限：换出口没意义
    assert not fp.should_try_proxy(fp.FetchError("gone", status=404))
    assert not fp.should_try_proxy(fp.FetchError("big", kind="limit"))


# ---------------------------------------------------------------------------
# 代理协议：http 与 socks5 不能混用（httpx 要 socksio，ffmpeg 只认 http）
# ---------------------------------------------------------------------------

def test_normalize_proxy_adds_scheme_and_unifies_socks():
    assert fp.normalize_proxy("") == ""
    assert fp.normalize_proxy("  ") == ""
    # 裸 host:port 按 HTTP 处理（内网常配的就是 Privoxy/tinyproxy）
    assert fp.normalize_proxy("192.168.10.38:11111") == "http://192.168.10.38:11111"
    # httpx 只认 socks5:// 这个 scheme 名
    assert fp.normalize_proxy("socks5h://h:1080") == "socks5://h:1080"
    assert fp.normalize_proxy("socks4a://h:1080") == "socks4://h:1080"
    assert fp.normalize_proxy("SOCKS5://h:1080") == "SOCKS5://h:1080"


def test_proxy_url_normalizes_bare_host(monkeypatch):
    monkeypatch.setenv("FETCH_PROXY", "10.0.0.9:3128")
    assert fp.proxy_url() == "http://10.0.0.9:3128"
    assert fp.candidates() == ["", "http://10.0.0.9:3128"]


def test_socks_without_socksio_is_dropped(monkeypatch):
    """镜像里没有 socksio 时，宁可放弃代理退路，也不能构造客户端就崩。"""
    monkeypatch.setattr(fp, "_SOCKSIO_PROBE", False)
    monkeypatch.delenv("FETCH_PROXY_HTTP", raising=False)
    monkeypatch.setenv("FETCH_PROXY", "socks5://192.168.10.38:11111")
    assert fp.socksio_available() is False
    assert fp.httpx_proxy("socks5://h:1080") == ""
    assert fp.proxy_url() == ""
    assert fp.candidates() == [""]


def test_socks_without_socksio_uses_http_side_port(monkeypatch):
    """同机并行暴露了 HTTP 端口时，缺 socksio 也能继续走代理。"""
    monkeypatch.setattr(fp, "_SOCKSIO_PROBE", False)
    monkeypatch.setenv("FETCH_PROXY_HTTP", "192.168.10.38:8080")
    assert fp.httpx_proxy("socks5://192.168.10.38:11111") == "http://192.168.10.38:8080"
    # 显式关掉备用入口就回到「无代理」
    monkeypatch.setenv("FETCH_PROXY_HTTP", "off")
    assert fp.httpx_proxy("socks5://192.168.10.38:11111") == ""


def test_socks_with_socksio_is_kept(monkeypatch):
    monkeypatch.setattr(fp, "_SOCKSIO_PROBE", True)
    monkeypatch.delenv("FETCH_PROXY_HTTP", raising=False)
    monkeypatch.setenv("FETCH_PROXY", "socks5://192.168.10.38:11111")
    assert fp.proxy_url() == "socks5://192.168.10.38:11111"
    assert fp.candidates() == ["", "socks5://192.168.10.38:11111"]


def test_ffmpeg_proxy_only_accepts_http(monkeypatch):
    monkeypatch.delenv("FETCH_PROXY_HTTP", raising=False)
    # HTTP 代理：ffmpeg 能直接用
    assert fp.ffmpeg_proxy("http://10.0.0.9:3128") == "http://10.0.0.9:3128"
    # SOCKS：ffmpeg 的 -http_proxy 不认，没备用 HTTP 入口就直连
    assert fp.ffmpeg_proxy("socks5://10.0.0.9:1080") == ""
    monkeypatch.setenv("FETCH_PROXY_HTTP", "http://10.0.0.9:8080")
    assert fp.ffmpeg_proxy("socks5://10.0.0.9:1080") == "http://10.0.0.9:8080"
    assert fp.ffmpeg_proxy("") == ""


def test_mask_proxy_hides_credentials():
    assert fp.mask_proxy("http://u:p@1.2.3.4:8080") == "http://***@1.2.3.4:8080"
    assert fp.mask_proxy("http://1.2.3.4:8080") == "http://1.2.3.4:8080"


def test_platform_of_url():
    assert fp.platform_of_url("https://sns-img.xhscdn.com/a.jpg") == "xhs"
    assert fp.platform_of_url("https://upos-sz.bilivideo.com/a.m4s") == "bili"
    assert fp.platform_of_url("https://i.acg.lol/a.jpg") == "t66y"
    assert fp.platform_of_url("") == "unknown"


# ---------------------------------------------------------------------------
# 图片备份：_fetch_remote 的直连 → 代理
# ---------------------------------------------------------------------------

class _Resp:
    def __init__(self, status=200, content=b"x" * 4096,
                 ctype="image/jpeg"):
        self.status_code = status
        self.content = content
        self.headers = {"content-type": ctype}


class _FakeClient:
    """按是否带 proxy 决定行为，并记录每次调用。"""

    calls: list = []

    def __init__(self, direct_error=None, direct_resp=None,
                 proxy_resp=None, **kw):
        self.proxy = kw.get("proxy")
        self._direct_error = direct_error
        self._direct_resp = direct_resp
        self._proxy_resp = proxy_resp
        _FakeClient.calls.append(self.proxy)

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def get(self, url, headers=None):
        if self.proxy:
            if isinstance(self._proxy_resp, Exception):
                raise self._proxy_resp
            return self._proxy_resp or _Resp()
        if isinstance(self._direct_error, Exception):
            raise self._direct_error
        return self._direct_resp or _Resp()


@pytest.fixture(autouse=True)
def _clean_calls():
    _FakeClient.calls = []
    yield
    _FakeClient.calls = []


def _patch_client(monkeypatch, **kw):
    monkeypatch.setattr(httpx, "AsyncClient",
                        lambda **k: _FakeClient(**kw, **k))


def test_fetch_remote_direct_ok_no_proxy(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    _patch_client(monkeypatch)
    meta: dict = {}
    data = asyncio.run(mb._fetch_remote("https://img/x.jpg", "xhs", meta))
    assert data == b"x" * 4096
    assert meta["via_proxy"] is False
    assert _FakeClient.calls == [None], "直连成功不应该再请求代理"


def test_fetch_remote_falls_back_to_proxy_on_connect_error(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    _patch_client(monkeypatch, direct_error=httpx.ConnectError("refused"))
    meta: dict = {}
    data = asyncio.run(mb._fetch_remote("https://img/x.jpg", "bili", meta))
    assert data == b"x" * 4096
    assert meta["via_proxy"] is True
    assert meta["proxy"] == "http://192.168.10.38:11111"
    assert _FakeClient.calls == [None, "http://192.168.10.38:11111"]


def test_fetch_remote_falls_back_on_403(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    _patch_client(monkeypatch, direct_resp=_Resp(status=403))
    meta: dict = {}
    data = asyncio.run(mb._fetch_remote("https://img/x.jpg", "t66y", meta))
    assert data == b"x" * 4096
    assert meta["via_proxy"] is True


def test_fetch_remote_404_does_not_use_proxy(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    _patch_client(monkeypatch, direct_resp=_Resp(status=404))
    with pytest.raises(fp.FetchError):
        asyncio.run(mb._fetch_remote("https://img/gone.jpg", "xhs"))
    assert _FakeClient.calls == [None], "404 换出口无意义，不该打代理"


def test_fetch_remote_both_fail_raises_proxy_error(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    _patch_client(monkeypatch, direct_error=httpx.ConnectError("refused"),
                  proxy_resp=_Resp(status=502))
    with pytest.raises(fp.FetchError) as ei:
        asyncio.run(mb._fetch_remote("https://img/x.jpg", "xhs"))
    assert ei.value.status == 502


# ---------------------------------------------------------------------------
# 失败登记：3 次到顶 → 需人工处理
# ---------------------------------------------------------------------------

class _Row:
    def __init__(self):
        self.retry_count = 0
        self.max_retries = 3
        self.last_error = None
        self.last_attempt_at = None
        self.next_retry_at = None
        self.status = "pending"
        self.source_url = "https://img/x.jpg"
        self.platform = "xhs"
        self.ext = {}


class _Sess:
    async def commit(self):
        return None

    async def rollback(self):
        return None


def test_mark_failure_exhausts_after_three_attempts(monkeypatch):
    from tools import media_backup as mb

    monkeypatch.setattr(mb, "MAX_ATTEMPTS", fp.MAX_ATTEMPTS, raising=False)
    row, sess = _Row(), _Sess()

    for i in (1, 2):
        ok, err = asyncio.run(mb._mark_failure(sess, row, RuntimeError("boom"),
                                               via_proxy=True,
                                               proxy="http://192.168.10.38:11111"))
        assert ok is False and "boom" in err
        assert row.status == "pending"
        assert row.retry_count == i
        assert row.next_retry_at is not None, "未到顶应安排退避重试"

    asyncio.run(mb._mark_failure(sess, row, RuntimeError("boom")))
    assert row.retry_count == 3
    assert row.status == "failed", "达到 3 次上限必须停止自动重试"
    assert row.next_retry_at is None
    assert row.ext["manual_required"] is True
    assert len(row.ext["attempts"]) == 3
    assert row.ext["attempts"][0]["via_proxy"] is True
    assert row.ext["attempts"][0]["proxy"].endswith(":11111")
    assert row.last_attempt_at is not None


def test_clear_attempts_resets_manual_flag():
    ext = {"attempts": [{"at": "x"}], "manual_required": True,
           "exhausted_at": "y", "keep": 1}
    out = fp.clear_attempts(ext)
    assert out == {"keep": 1}


# ---------------------------------------------------------------------------
# 重试只作用于失败项
# ---------------------------------------------------------------------------

def test_retry_failed_skips_uploaded_rows():
    """源码级断言：retry_failed 必须挡掉非失败状态，避免覆盖已成功的对象。"""
    import inspect

    from tools import media_backup as mb

    src = inspect.getsource(mb.retry_failed)
    assert "retryable" in src and "failed" in src
    assert "skipped" in src
    assert 'if (r.status or "") not in retryable' in src


# ---------------------------------------------------------------------------
# 视频转储：直连失败改走代理（同一轮只算一次尝试）
# ---------------------------------------------------------------------------

def test_video_pull_source_falls_back_to_proxy(monkeypatch, tmp_path):
    from tools import video_store as vs

    monkeypatch.setenv("FETCH_PROXY", "http://192.168.10.38:11111")
    seen: list = []

    class _Client:
        def __init__(self, **kw):
            self.proxy = kw.get("proxy")

        async def __aenter__(self):
            return self

        async def __aexit__(self, *exc):
            return False

    async def fake_fetch(client, url, dst, platform=""):
        seen.append(client.proxy)
        if not client.proxy:
            raise httpx.ConnectError("refused")
        Path(dst).write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 2048)
        return {"size": 2064, "content_type": "video/mp4", "source_kind": "file"}

    async def fake_probe(path):
        return {"codec_v": "h264", "codec_a": "aac", "duration_sec": 3.0}

    async def fake_normalize(src, out, probe):
        Path(out).write_bytes(Path(src).read_bytes())
        return {"path": str(out), "available": True,
                "transcoded": False, "remuxed": True}

    import media_downloader.ffmpeg as ff
    monkeypatch.setattr(vs.httpx, "AsyncClient", _Client)
    monkeypatch.setattr(vs, "_fetch_to_file", fake_fetch)
    monkeypatch.setattr(ff, "probe_video", fake_probe)
    monkeypatch.setattr(ff, "normalize_video", fake_normalize)
    monkeypatch.setattr(vs, "_check_cancel", lambda rid: None)
    monkeypatch.setattr(vs, "log_event", lambda rid, msg: None)

    src = tmp_path / "source.bin"
    out = tmp_path / "normalized.mp4"
    info = asyncio.run(vs._pull_source("https://sns-video.xhscdn.com/a.mp4",
                                       src, out, 1))
    assert info["via_proxy"] is True
    assert seen == [None, "http://192.168.10.38:11111"], "先直连、失败才代理"
    assert out.exists() and out.stat().st_size > 1024


def test_video_retry_video_skips_uploaded():
    import inspect

    from tools import video_store as vs

    src = inspect.getsource(vs.retry_video)
    assert 'row.status == "uploaded"' in src and "skipped" in src
