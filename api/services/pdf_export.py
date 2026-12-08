# -*- coding: utf-8 -*-
"""PDF 导出的「谁来渲染」决策层。

背景
----
PDF 只能由浏览器内核（Playwright/Chromium）渲染。精简版 library 镜像为了
瘦身只装 requirements-core.txt，没有 Playwright，所以历史实现对 PDF 导出直接
返回 503「请换 crawler / all 镜像」—— 用户部署了 library 就只能放弃 PDF。

现在改成三档自动选择（PDF_EXPORT_BACKEND=auto 时）：

    local  本进程装了 Playwright                      → 自己渲染
    remote 本进程没装，但能连到 crawler（含浏览器）    → 把 HTML 交给它渲染
    none   两者都没有                                  → 503 + 可执行指引，前端降级 CSV/JSON

设计约束
--------
* **只有一套渲染实现**（exporters/pdf_exporter.render_html_to_pdf_bytes）：
  library 负责「排版 HTML」（读文件/读库/下载图片），crawler 只负责「打印」，
  两个部署形态的排版结果完全一致，不会出现两套样式。
* crawler 不可达时绝不长阻塞：健康探测 2.5s、渲染超时由
  PDF_EXPORT_REMOTE_TIMEOUT 控制。
* 探测结果有短 TTL 缓存，避免每次导出都打一次健康检查。
"""
from __future__ import annotations

import time
from typing import Any, Dict, List, Optional, Tuple

import httpx

import config
from . import discovery

#: 允许的 PDF_EXPORT_BACKEND 取值
_MODES = ("auto", "local", "remote", "off")

#: 健康探测超时（秒）：只是判断「能不能用」，不承担实际渲染
_PROBE_TIMEOUT = 2.5

_probe_cache: Dict[str, Any] = {"at": 0.0, "base": None, "ok": False}


class PdfUnavailable(RuntimeError):
    """当前部署无法渲染 PDF（由接口层转成 503 + 降级提示）。"""

    def __init__(self, message: str, *, backend: str = "none"):
        super().__init__(message)
        self.message = message
        self.backend = backend


def _mode() -> str:
    mode = str(getattr(config, "PDF_EXPORT_BACKEND", "auto") or "auto").strip().lower()
    return mode if mode in _MODES else "auto"


def _crawler_service() -> str:
    return getattr(config, "CRAWLER_SERVICE_NAME", "mediacrawler-crawler")


def _remote_timeout() -> float:
    return float(getattr(config, "PDF_EXPORT_REMOTE_TIMEOUT", 240) or 240)


def local_engine_available() -> bool:
    """本进程能否自己渲染 PDF（= 装了 Playwright）。"""
    from exporters.pdf_exporter import pdf_engine_available

    return pdf_engine_available()


def _role() -> str:
    """当前进程扮演的角色（library / crawler / all），仅用于提示文案。"""
    import os

    return os.environ.get("APP_ROLE", "").strip().lower()


async def probe_remote(force: bool = False) -> Tuple[Optional[str], bool]:
    """探测 crawler 渲染服务：返回 (base_url, 是否可用)。

    缓存 PDF_EXPORT_PROBE_TTL 秒，避免一次导出流程里重复探测。
    """
    ttl = float(getattr(config, "PDF_EXPORT_PROBE_TTL", 10) or 10)
    now = time.time()
    if not force and _probe_cache["base"] is not None and now - _probe_cache["at"] < ttl:
        return _probe_cache["base"], bool(_probe_cache["ok"])

    base = discovery.pick(_crawler_service())
    ok = False
    if base:
        try:
            async with httpx.AsyncClient(timeout=_PROBE_TIMEOUT) as client:
                resp = await client.get(f"{base.rstrip('/')}/crawler/health")
                ok = resp.status_code == 200
        except Exception:
            ok = False

    _probe_cache.update({"at": now, "base": base, "ok": ok})
    return base, ok


def _none_message(role: str) -> str:
    """没有任何渲染后端时的提示：说清「为什么」和「怎么改」。"""
    where = {
        "library": "当前部署是精简版 library 服务（镜像内不含浏览器内核）",
        "crawler": "当前 crawler 服务未安装浏览器内核（Playwright 缺失）",
        "all": "当前一体化服务未安装浏览器内核（Playwright 缺失）",
    }.get(role, "当前部署不含浏览器内核")
    return (
        f"{where}，且未能连到可用于渲染 PDF 的 crawler 服务。"
        "可改用 CSV / JSON 导出（勾选导出旁的 CSV / JSON 按钮）；"
        "若必须导出 PDF：① 按拆分部署同时启动 crawler 容器"
        "（docker compose -f docker-compose.split.yml up -d，library 会自动把渲染转给 crawler）；"
        "② 或直接使用 crawler / all 镜像（内置 Playwright）。"
    )


def _snapshot(role: str, mode: str, backend: str, base: Optional[str],
              message: str) -> Dict[str, Any]:
    """统一的能力快照结构（前端按 pdf.available / pdf.backend 决策）。"""
    available = backend != "none"
    return {
        "role": role,
        "mode": mode,
        "pdf": {
            "available": available,
            "backend": backend,
            "render_service": base if backend == "remote" else None,
            "message": message,
        },
        "formats": ["pdf", "csv", "json"] if available else ["csv", "json"],
        "fallback_formats": ["csv", "json"],
    }


async def capabilities(force: bool = False) -> Dict[str, Any]:
    """能力快照：前端据此决定按钮状态与提示文案。"""
    role = _role()
    mode = _mode()

    if mode == "off":
        return _snapshot(role, mode, "none", None,
                         "PDF 导出已通过 PDF_EXPORT_BACKEND=off 关闭，仅保留 CSV / JSON 导出。")

    # 显式 local：只认本进程的 Playwright，不回退远程（便于排障/受控场景）
    if mode == "local":
        if local_engine_available():
            return _snapshot(role, mode, "local", None,
                             "当前服务自带浏览器内核，可直接渲染 PDF。")
        return _snapshot(
            role, mode, "none", None,
            "PDF_EXPORT_BACKEND=local，但本进程未安装浏览器内核（Playwright）。"
            "请改成 auto（library 会自动委托 crawler 渲染）或 off（仅保留 CSV / JSON）。")

    # auto / remote：本进程有浏览器就本地渲染；否则找 crawler
    if mode == "auto" and local_engine_available():
        return _snapshot(role, mode, "local", None,
                         "当前服务自带浏览器内核，可直接渲染 PDF。")

    base, ok = await probe_remote(force=force)
    if ok:
        return _snapshot(role, mode, "remote", base,
                         f"当前服务不含浏览器内核，PDF 由 crawler 渲染服务（{base}）生成。")
    return _snapshot(role, mode, "none", None, _none_message(role))


async def render_html(html: str) -> bytes:
    """把已排版好的 HTML 交给 crawler 渲染成 PDF 字节流。"""
    base = discovery.pick(_crawler_service())
    if not base:
        raise PdfUnavailable(_none_message(_role()), backend="none")

    url = f"{base.rstrip('/')}/crawler/api/internal/export/print"
    try:
        async with httpx.AsyncClient(timeout=_remote_timeout()) as client:
            resp = await client.post(url, json={"html": html})
    except httpx.HTTPError as exc:
        raise PdfUnavailable(
            f"PDF 渲染服务（crawler {base}）调用失败：{type(exc).__name__}。"
            "可先确认 crawler 容器在运行；其后端仍会保留 CSV / JSON 导出。",
            backend="remote") from exc

    return _read_pdf_response(resp, base)


async def render_stories(story_ids: List[int],
                         embed_images: bool = True) -> Tuple[bytes, Dict[str, int]]:
    """让 crawler 直接按 story ID 读取并渲染 PDF（避免大 HTML 跨网络传输）。

    返回 (pdf_bytes, {"record_count": n, "image_count": m})。
    """
    base = discovery.pick(_crawler_service())
    if not base:
        raise PdfUnavailable(_none_message(_role()), backend="none")

    url = f"{base.rstrip('/')}/crawler/api/internal/export/stories"
    try:
        async with httpx.AsyncClient(timeout=_remote_timeout()) as client:
            resp = await client.post(
                url, json={"ids": list(story_ids), "embed_images": bool(embed_images)})
    except httpx.HTTPError as exc:
        raise PdfUnavailable(
            f"PDF 渲染服务（crawler {base}）调用失败：{type(exc).__name__}。"
            "可先确认 crawler 容器在运行；其后端仍会保留 CSV / JSON 导出。",
            backend="remote") from exc

    data = _read_pdf_response(resp, base)
    stats = {
        "record_count": _int_header(resp, "x-record-count"),
        "image_count": _int_header(resp, "x-image-count"),
    }
    return data, stats


def _int_header(resp: httpx.Response, name: str) -> int:
    raw = resp.headers.get(name, "")
    try:
        return int(raw)
    except (TypeError, ValueError):
        return 0


def _read_pdf_response(resp: httpx.Response, base: str) -> bytes:
    """校验上游响应并取出 PDF 字节；失败时转成可读的 PdfUnavailable。"""
    if resp.status_code == 200 and resp.content[:4] == b"%PDF":
        return resp.content

    if resp.status_code == 200:
        raise PdfUnavailable(
            "PDF 渲染服务返回了非 PDF 内容，可能渲染进程异常退出。"
            "请查看 crawler 容器日志；其后端仍会保留 CSV / JSON 导出。",
            backend="remote")

    detail = ""
    try:
        payload = resp.json()
        detail = payload.get("detail") if isinstance(payload, dict) else ""
        if isinstance(detail, dict):
            detail = detail.get("message", "")
    except Exception:
        detail = (resp.text or "")[:200]

    raise PdfUnavailable(
        f"PDF 渲染服务（crawler {base}）返回 HTTP {resp.status_code}"
        f"{'：' + str(detail) if detail else ''}。"
        "可改用 CSV / JSON 导出，或检查 crawler 容器状态。",
        backend="remote")
