# -*- coding: utf-8 -*-
"""PDF 导出「谁来渲染」的回归测试。

背景：精简版 library 镜像不装 Playwright，历史实现直接 503 让用户换镜像。
现在改为「本地 → 委托 crawler → 降级 CSV/JSON」三档，这里把三档决策、
降级导出与错误提示都钉住，避免以后又退化成 500 / [object Object]。
"""
import asyncio
import csv
import io

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from api.routers import export as export_router
from api.routers import pdf_render as pdf_render_router
from api.services import pdf_export


@pytest.fixture
def client(monkeypatch, tmp_path):
    """只挂 export 路由的最小应用，导出目录指向 tmp。"""
    app = FastAPI()
    app.include_router(export_router.router)
    monkeypatch.setattr(export_router, "EXPORT_DIR", tmp_path)
    pdf_export._probe_cache.update({"at": 0.0, "base": None, "ok": False})
    with TestClient(app) as c:
        yield c


def _no_local_engine(monkeypatch):
    monkeypatch.setattr(pdf_export, "local_engine_available", lambda: False)


def _fake_probe(monkeypatch, base, ok):
    async def _probe(force: bool = False):
        return base, ok

    monkeypatch.setattr(pdf_export, "probe_remote", _probe)


def _capabilities(monkeypatch, backend: str, message: str = "无法渲染") -> None:
    """让 capabilities() 返回指定后端（避免测试依赖真实 Nacos/Playwright）。"""

    async def _caps(force: bool = False):
        return {
            "role": "library",
            "mode": "auto",
            "pdf": {"available": backend != "none", "backend": backend,
                    "render_service": None, "message": message},
            "formats": ["pdf", "csv", "json"] if backend != "none" else ["csv", "json"],
            "fallback_formats": ["csv", "json"],
        }

    monkeypatch.setattr(export_router.pdf_export, "capabilities", _caps)


# ---------------------------------------------------------------------------
# 后端选择
# ---------------------------------------------------------------------------
def test_capabilities_local_when_playwright_present(monkeypatch):
    monkeypatch.setattr(pdf_export, "local_engine_available", lambda: True)
    caps = asyncio.run(pdf_export.capabilities(force=True))

    assert caps["pdf"]["available"] is True
    assert caps["pdf"]["backend"] == "local"
    assert "pdf" in caps["formats"]


def test_capabilities_remote_when_library_has_no_browser(monkeypatch):
    _no_local_engine(monkeypatch)
    _fake_probe(monkeypatch, "http://crawler:8001", True)

    caps = asyncio.run(pdf_export.capabilities(force=True))

    assert caps["pdf"]["available"] is True
    assert caps["pdf"]["backend"] == "remote"
    assert caps["pdf"]["render_service"] == "http://crawler:8001"


def test_capabilities_none_says_how_to_fix(monkeypatch):
    _no_local_engine(monkeypatch)
    _fake_probe(monkeypatch, None, False)

    caps = asyncio.run(pdf_export.capabilities(force=True))

    assert caps["pdf"]["available"] is False
    assert caps["pdf"]["backend"] == "none"
    assert caps["formats"] == ["csv", "json"]
    # 提示必须说清替代方案与修复动作，而不是一句「不支持」
    assert "CSV" in caps["pdf"]["message"]
    assert "crawler" in caps["pdf"]["message"]


# ---------------------------------------------------------------------------
# 接口层：503 + 降级信息
# ---------------------------------------------------------------------------
def test_export_stories_returns_503_with_fallback_header(client, monkeypatch):
    _capabilities(monkeypatch, "none", message="当前部署无法渲染 PDF，可改用 CSV / JSON")

    resp = client.post("/export/stories", json={"ids": [1, 2]})

    assert resp.status_code == 503
    assert "CSV" in resp.json()["detail"]
    assert resp.headers["x-fallback-formats"] == "csv,json"


def test_export_pdf_file_returns_503_before_touching_data(client, monkeypatch):
    _capabilities(monkeypatch, "none", message="当前部署无法渲染 PDF，可改用 CSV / JSON")

    resp = client.post("/export/pdf", json={"file_path": "not-exist.json"})

    # 没有渲染后端时先判能力，不应该先报 404 让用户误以为文件丢了
    assert resp.status_code == 503


# ---------------------------------------------------------------------------
# CSV / JSON 降级导出
# ---------------------------------------------------------------------------
def _fake_records():
    return [
        {
            "kind": "content", "story_id": 1, "platform": "xhs", "title": "测试标题",
            "body": "正文内容", "author": "作者A", "author_avatar": "", "time": "2026-01-01 10:00",
            "liked": 10, "comment": 2, "collected": 3, "shared": 4,
            "tags": ["tag1", "tag2"], "images": [], "url": "https://example.com/1",
        },
        {
            "kind": "comment", "story_id": 1, "platform": "xhs", "id": "9",
            "author": "评论者B", "author_avatar": "", "text": "说得好",
            "time": "2026-01-01 11:00", "like": 4, "is_sub": False, "root_id": "",
        },
    ]


def test_export_stories_table_csv(client, monkeypatch):
    async def _collect(ids):
        return _fake_records(), ["测试标题"]

    monkeypatch.setattr("exporters.story_records.collect_story_records", _collect)

    resp = client.post("/export/stories/table", json={"ids": [1], "format": "csv"})

    assert resp.status_code == 200, resp.text
    body = resp.json()
    assert body["record_count"] == 1
    assert body["comment_count"] == 1
    assert body["name"].endswith(".csv")

    raw = (export_router.EXPORT_DIR / body["name"]).read_bytes()
    # 带 BOM，Excel 打开中文不乱码
    assert raw.startswith(b"\xef\xbb\xbf")

    rows = list(csv.reader(io.StringIO(raw.decode("utf-8-sig"))))
    assert rows[0][:3] == ["标题", "平台", "作者"]
    assert rows[1][0] == "测试标题"
    assert "说得好" in rows[1][-1]


def test_export_stories_table_json(client, monkeypatch):
    async def _collect(ids):
        return _fake_records(), ["测试标题"]

    monkeypatch.setattr("exporters.story_records.collect_story_records", _collect)

    resp = client.post("/export/stories/table", json={"ids": [1], "format": "json"})

    assert resp.status_code == 200, resp.text
    name = resp.json()["name"]
    assert name.endswith(".json")
    assert (export_router.EXPORT_DIR / name).exists()


def test_download_serves_csv_and_rejects_other_types(client, monkeypatch):
    async def _collect(ids):
        return _fake_records(), ["测试标题"]

    monkeypatch.setattr("exporters.story_records.collect_story_records", _collect)
    created = client.post("/export/stories/table", json={"ids": [1], "format": "csv"}).json()

    ok = client.get(f"/export/download/{created['name']}")
    assert ok.status_code == 200
    assert "text/csv" in ok.headers["content-type"]

    assert client.get("/export/download/evil.txt").status_code == 400


# ---------------------------------------------------------------------------
# crawler 侧渲染接口
# ---------------------------------------------------------------------------
def test_render_endpoint_503_without_browser(monkeypatch):
    monkeypatch.setattr("exporters.pdf_exporter.pdf_engine_available", lambda: False)

    app = FastAPI()
    app.include_router(pdf_render_router.router)
    with TestClient(app) as c:
        resp = c.post("/internal/export/print", json={"html": "<p>hi</p>"})

    assert resp.status_code == 503
    assert "Playwright" in resp.json()["detail"]


def test_remote_render_without_crawler_instance(monkeypatch):
    monkeypatch.setattr(pdf_export.discovery, "pick", lambda svc: None)

    with pytest.raises(pdf_export.PdfUnavailable):
        asyncio.run(pdf_export.render_stories([1], True))


class _FakeResponse:
    def __init__(self, status_code: int, content: bytes, headers=None, payload=None):
        self.status_code = status_code
        self.content = content
        self.headers = headers or {}
        self._payload = payload

    def json(self):
        if self._payload is None:
            raise ValueError("not json")
        return self._payload

    @property
    def text(self):
        return self.content.decode("utf-8", "replace")


def _fake_client(monkeypatch, response):
    calls = {}

    class _Client:
        def __init__(self, *args, **kwargs):
            pass

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            return False

        async def post(self, url, json=None):
            calls["url"] = url
            calls["json"] = json
            return response

    monkeypatch.setattr(pdf_export.discovery, "pick", lambda svc: "http://crawler:8001")
    monkeypatch.setattr(pdf_export.httpx, "AsyncClient", _Client)
    return calls


def test_remote_render_posts_html_and_returns_pdf_bytes(monkeypatch):
    calls = _fake_client(monkeypatch, _FakeResponse(200, b"%PDF-1.7 fake"))

    data = asyncio.run(pdf_export.render_html("<p>x</p>"))

    assert data.startswith(b"%PDF")
    assert calls["url"] == "http://crawler:8001/crawler/api/internal/export/print"
    assert calls["json"] == {"html": "<p>x</p>"}


def test_remote_render_rejects_non_pdf_body(monkeypatch):
    _fake_client(monkeypatch, _FakeResponse(200, b"<html>oops</html>"))

    with pytest.raises(pdf_export.PdfUnavailable) as exc:
        asyncio.run(pdf_export.render_html("<p>x</p>"))

    assert "非 PDF" in str(exc.value)


def test_remote_render_surfaces_upstream_error_detail(monkeypatch):
    payload = {"detail": {"code": "render_failed", "message": "Chromium 启动失败"}}
    _fake_client(monkeypatch, _FakeResponse(500, b"{}", payload=payload))

    with pytest.raises(pdf_export.PdfUnavailable) as exc:
        asyncio.run(pdf_export.render_html("<p>x</p>"))

    assert "Chromium 启动失败" in str(exc.value)
