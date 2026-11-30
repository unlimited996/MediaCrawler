# -*- coding: utf-8 -*-
"""PDF 渲染的内部接口（服务间调用，不对外暴露）。

为什么存在：精简版 library 镜像不装 Playwright，但 PDF 又必须由浏览器渲染。
于是 library 只做「排版 HTML / 读库读文件」，把最后一步打印委托给装了
Chromium 的 crawler 服务，通过本接口拿回 PDF 字节流。

只有 crawler / all 镜像会挂这个路由（api/crawler_app.py）。library 即使误挂
也会因为 PDF_EXPORT_BACKEND=remote 走不到这里；真被调用时返回 503 说明原因，
而不是 500 堆栈。
"""
from __future__ import annotations

import time
from pathlib import Path
from typing import List

from fastapi import APIRouter, HTTPException
from fastapi.responses import Response
from pydantic import BaseModel, Field

router = APIRouter(prefix="/internal/export", tags=["internal"])

EXPORT_DIR = Path(__file__).parent.parent.parent / "data" / "exports"

#: HTML 上限（字符数）。超限基本等于图片内嵌失控，宁可 413 也不要把内存打爆。
#: 24 张图 * ~130KB base64 ≈ 3MB，8MB 留足余量又挡住恶意大包。
MAX_HTML_CHARS = 8 * 1024 * 1024
#: 一次最多渲染多少条（与对外导出接口的上限保持一致）
MAX_STORIES = 200

_PDF_HEADERS = {
    "Cache-Control": "no-store",
    # 让跨域调用方（浏览器直连排障时）也能读到统计头
    "Access-Control-Expose-Headers": "X-Record-Count, X-Image-Count",
}


class PrintHtmlRequest(BaseModel):
    html: str = Field(..., description="已排版好的 HTML（含内嵌图片 data URI）")


class PrintStoriesRequest(BaseModel):
    ids: List[int] = Field(..., description="勾选的 story ID 列表")
    embed_images: bool = Field(True, description="是否内嵌图片（离线可读）")


def _require_engine() -> None:
    from exporters.pdf_exporter import pdf_engine_available

    if not pdf_engine_available():
        raise HTTPException(
            status_code=503,
            detail="本服务未安装浏览器内核（Playwright），无法渲染 PDF；"
                   "请使用 crawler / all 镜像，或部署含 Playwright 的运行环境。",
        )


@router.post("/print")
async def print_html(req: PrintHtmlRequest):
    """把 HTML 打印成 PDF，直接回传字节流。"""
    _require_engine()

    if not req.html.strip():
        raise HTTPException(status_code=400, detail="HTML 内容为空")
    if len(req.html) > MAX_HTML_CHARS:
        raise HTTPException(status_code=413, detail="HTML 过大，请减少导出条数或关闭图片内嵌")

    from exporters.pdf_exporter import render_html_to_pdf_bytes

    try:
        data = await render_html_to_pdf_bytes(req.html)
    except Exception as exc:  # 浏览器启动/渲染失败都要带原因回去
        raise HTTPException(
            status_code=500, detail=f"Chromium 渲染失败：{type(exc).__name__}: {exc}")

    return Response(content=data, media_type="application/pdf", headers=_PDF_HEADERS)


@router.post("/stories")
async def print_stories(req: PrintStoriesRequest):
    """按 story ID 读取数据并渲染 PDF（数据不出 crawler，省一次大 HTML 传输）。"""
    _require_engine()

    if not req.ids:
        raise HTTPException(status_code=400, detail="请先勾选要导出的数据")
    if len(req.ids) > MAX_STORIES:
        raise HTTPException(status_code=400, detail=f"一次最多导出 {MAX_STORIES} 条")

    from exporters.pdf_exporter import export_stories_pdf

    stamp = time.strftime("%Y%m%d-%H%M%S")
    tmp_path = EXPORT_DIR / f"_render-{stamp}-{len(req.ids)}items.pdf"
    try:
        result = await export_stories_pdf(req.ids, tmp_path,
                                          embed_images=req.embed_images)
        data = tmp_path.read_bytes()
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc))
    except Exception as exc:
        raise HTTPException(
            status_code=500, detail=f"PDF 渲染失败：{type(exc).__name__}: {exc}")
    finally:
        # 中间文件不留在共享卷上：library 会把字节流落到自己的 exports 目录
        tmp_path.unlink(missing_ok=True)

    headers = dict(_PDF_HEADERS)
    headers["X-Record-Count"] = str(result.get("record_count", 0))
    headers["X-Image-Count"] = str(result.get("image_count", 0))
    return Response(content=data, media_type="application/pdf", headers=headers)
