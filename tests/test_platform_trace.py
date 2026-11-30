# -*- coding: utf-8 -*-
"""六个平台客户端的请求级追踪接线测试（一平台一例）。

目的不是测业务逻辑，而是钉住「每个平台的每次真实 HTTP 调用都会落一条
`platform=http 记录`」——漏一个平台，事后排查那家平台就又变成翻文本日志。

实现方式：用 `object.__new__` 造一个只带必要属性的实例，把 HTTP 层替换成假响应，
直接调真实的 `request()`。这样验的是**生产代码路径**，而不是测试里另写的副本。

依赖缺失（CI 只装 core）时自动 skip，不让测试套件变红。
"""
import asyncio
import importlib
import json

import pytest
from tenacity import RetryError, wait_fixed


@pytest.fixture(autouse=True)
def _trace_env(tmp_path, monkeypatch):
    """每个用例独立 trace 目录，避免与其它测试的统计串味。"""
    monkeypatch.setenv("CRAWL_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("CRAWL_TRACE", "1")
    for key in ("MC_RUN_ID", "MC_TASK_ID", "MC_PLATFORM", "MC_TRIGGER", "MC_TRACE_PROC"):
        monkeypatch.delenv(key, raising=False)
    from tools import crawl_trace

    crawl_trace._stats.reset()
    crawl_trace._endpoint_seq.clear()
    yield
    crawl_trace._stats.reset()
    crawl_trace._endpoint_seq.clear()


class FakeResponse:
    def __init__(self, status=200, payload=None, text=None, headers=None):
        self.status_code = status
        self._payload = {} if payload is None else payload
        self.text = text if text is not None else json.dumps(self._payload)
        self.content = self.text.encode("utf-8")
        self.headers = headers or {}

    def json(self):
        return self._payload


class FakeAsyncClient:
    """替身：httpx.AsyncClient 的上下文管理器协议 + request()。"""

    def __init__(self, response):
        self._response = response

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def request(self, *args, **kwargs):
        return self._response


def _load(platform: str):
    """按平台导入客户端模块；依赖不全就跳过（CI 精简环境）。"""
    for mod in ("playwright.async_api", "pydantic", "httpx", "tenacity"):
        pytest.importorskip(mod)
    try:
        return importlib.import_module(f"media_platform.{platform}.client")
    except ModuleNotFoundError as exc:  # pandas / execjs / parsel 等平台专属依赖
        pytest.skip(f"{platform} 依赖缺失：{exc}")


def _bare_instance(cls):
    """不走 __init__（要 browser/page/cookie），只补 request() 用到的属性。"""
    obj = object.__new__(cls)

    async def _noop_refresh():
        return None

    obj.proxy = None
    obj.timeout = 5
    obj._refresh_proxy_if_expired = _noop_refresh
    return obj


def _records(tmp_path):
    files = sorted(tmp_path.glob("crawl-*.jsonl"))
    assert files, "没有生成 trace 文件"
    return [json.loads(line) for line in files[-1].read_text("utf-8").splitlines() if line.strip()]


def _http(records, platform):
    hits = [r for r in records if r["kind"] == "http" and r.get("platform") == platform]
    assert hits, f"{platform} 没有产生 http 记录：{records}"
    return hits[-1]


# ---------------------------------------------------------------------------
# B 站：HTTP 200 + code=-352（风控校验）
# ---------------------------------------------------------------------------
def test_bilibili_request_is_traced_and_risk_code_marked(tmp_path, monkeypatch):
    mod = _load("bilibili")
    client = _bare_instance(mod.BilibiliClient)
    response = FakeResponse(200, {"code": -352, "message": "风控校验失败"})
    monkeypatch.setattr(mod, "make_async_client", lambda **kw: FakeAsyncClient(response))

    with pytest.raises(mod.DataFetchError):
        asyncio.run(client.request(
            "GET", "https://api.bilibili.com/x/web-interface/view?bvid=BV1xx411c7mD"))

    records = _records(tmp_path)
    http = _http(records, "bili")
    assert http["endpoint"] == "/x/web-interface/view?bvid=BV1xx411c7mD"
    assert http["status"] == 200 and http["ok"] is True  # HTTP 正常，业务码异常
    assert any(r["kind"] == "biz_error" and r.get("code") == "-352" for r in records)
    assert any(r["kind"] == "risk" and r.get("code") == "-352" for r in records)


# ---------------------------------------------------------------------------
# 抖音：HTTP 200 但 body=blocked（软风控）
# ---------------------------------------------------------------------------
def test_douyin_blocked_body_is_traced_as_risk(tmp_path, monkeypatch):
    mod = _load("douyin")
    client = _bare_instance(mod.DouYinClient)
    response = FakeResponse(200, payload={}, text="blocked")
    monkeypatch.setattr(mod, "make_async_client", lambda **kw: FakeAsyncClient(response))

    with pytest.raises(mod.DataFetchError):
        asyncio.run(client.request(
            "GET", "https://www.douyin.com/aweme/v1/web/search/item/?keyword=test&offset=0"))

    records = _records(tmp_path)
    http = _http(records, "dy")
    assert http["endpoint"].startswith("/aweme/v1/web/search/item/")
    assert any(r["kind"] == "risk" and r.get("signal") == "blocked" for r in records)


# ---------------------------------------------------------------------------
# 快手：GraphQL errors
# ---------------------------------------------------------------------------
def test_kuaishou_graphql_error_is_traced(tmp_path, monkeypatch):
    mod = _load("kuaishou")
    client = _bare_instance(mod.KuaiShouClient)
    response = FakeResponse(200, {"errors": [{"message": "risk control"}]})
    monkeypatch.setattr(mod, "make_async_client", lambda **kw: FakeAsyncClient(response))

    with pytest.raises(mod.DataFetchError):
        asyncio.run(client.request(
            "POST", "https://www.kuaishou.com/graphql?page=2"))

    records = _records(tmp_path)
    http = _http(records, "ks")
    assert http["method"] == "POST" and http["endpoint"] == "/graphql?page=2"
    assert any(r["kind"] == "biz_error" and r.get("code") == "graphql_errors" for r in records)


# ---------------------------------------------------------------------------
# 微博：432 限流（HTTP 层风控）
# ---------------------------------------------------------------------------
def test_weibo_http_432_is_traced_as_risk(tmp_path, monkeypatch):
    mod = _load("weibo")
    client = _bare_instance(mod.WeiboClient)
    response = FakeResponse(432, payload={"ok": -100, "msg": "请求过于频繁"}, text="{}")
    monkeypatch.setattr(mod, "make_async_client", lambda **kw: FakeAsyncClient(response))
    # 默认 wait_fixed(3) 会把这个用例拖到 12s，这里只把等待置零，重试次数保持 5
    monkeypatch.setattr(mod.WeiboClient.request.retry, "wait", wait_fixed(0))

    with pytest.raises(RetryError):
        asyncio.run(client.request(
            "GET", "https://weibo.com/ajax/statuses/searchProfile?uid=123&page=1"))

    records = _records(tmp_path)
    hits = [r for r in records if r["kind"] == "http" and r.get("platform") == "wb"]
    # 5 次自动重试各留一条，retry_seq 递增＝「重试次数」可直接从 trace 读出来
    assert len(hits) == 5
    assert [h["retry_seq"] for h in hits] == [1, 2, 3, 4, 5]
    assert all(h["status"] == 432 and h["ok"] is False for h in hits)
    assert any(r["kind"] == "risk" and r.get("signal") == "http_block" for r in records)


# ---------------------------------------------------------------------------
# 知乎：403 风控
# ---------------------------------------------------------------------------
def test_zhihu_403_is_traced_as_risk(tmp_path, monkeypatch):
    mod = _load("zhihu")
    client = _bare_instance(mod.ZhiHuClient)
    response = FakeResponse(403, payload={}, text="forbidden")
    monkeypatch.setattr(mod, "make_async_client", lambda **kw: FakeAsyncClient(response))
    monkeypatch.setattr(mod.ZhiHuClient.request.retry, "wait", wait_fixed(0))

    with pytest.raises(RetryError):
        asyncio.run(client.request(
            "GET", "https://www.zhihu.com/api/v4/questions/123/answers?limit=20"))

    records = _records(tmp_path)
    http = _http(records, "zhihu")
    assert http["status"] == 403 and http["ok"] is False
    assert http["endpoint"] == "/api/v4/questions/123/answers?limit=20"
    assert any(r["kind"] == "risk" and r.get("signal") == "http_block" for r in records)


# ---------------------------------------------------------------------------
# 贴吧：同步 requests 走线程池，span 仍要落在同一条链路上
# ---------------------------------------------------------------------------
def test_tieba_sync_request_is_traced(tmp_path):
    mod = _load("tieba")
    client = _bare_instance(mod.BaiduTieBaClient)
    client.default_ip_proxy = None
    response = FakeResponse(200, {"no": 0, "data": {"ok": 1}})
    client._sync_request = lambda *args, **kwargs: response  # 同步层替身

    result = asyncio.run(client.request(
        "GET", "https://tieba.baidu.com/mo/q/newmoindex?kw=test&pn=0"))

    assert result["data"]["ok"] == 1
    records = _records(tmp_path)
    http = _http(records, "tieba")
    assert http["endpoint"] == "/mo/q/newmoindex?kw=test&pn=0"
    assert http["status"] == 200 and http["ok"] is True
