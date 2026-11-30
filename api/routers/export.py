# -*- coding: utf-8 -*-
"""数据导出接口：PDF（需浏览器内核）与 CSV / JSON（纯 Python）。

三种部署形态下的行为（详见 api/services/pdf_export.py）：

    all / crawler 镜像   本进程有 Playwright            → 自己渲染
    library 精简镜像     没有 Playwright，但有 crawler  → 排版后委托 crawler 渲染
    仅有 library         连不到 crawler                → 503 + 可执行指引，前端降级 CSV/JSON

CSV / JSON 不依赖浏览器，任何镜像都能用，因此也是 PDF 不可用时的兜底出口。
"""
import re
import time
from pathlib import Path
from typing import List, Literal, Optional

from fastapi import APIRouter, HTTPException
from fastapi.responses import FileResponse
from pydantic import BaseModel, Field

from ..service_paths import library_api
from ..services import pdf_export
from ..services.pdf_export import PdfUnavailable

router = APIRouter(prefix="/export", tags=["export"])

# 数据目录与导出目录（data/exports/）
DATA_DIR = Path(__file__).parent.parent.parent / "data"
EXPORT_DIR = DATA_DIR / "exports"

# 允许导出的后缀（与 data.py 的预览能力保持一致）
SUPPORTED_SUFFIX = {".json", ".jsonl", ".csv"}

# 导出文件名只允许这些字符，避免路径穿越。pdf/csv/json 都允许下载
SAFE_NAME_RE = re.compile(r"^[\w.\-]+\.(pdf|csv|json)$")

#: 导出文件下载的 MIME
_MEDIA_TYPES = {
    ".pdf": "application/pdf",
    ".csv": "text/csv; charset=utf-8",
    ".json": "application/json; charset=utf-8",
}

#: PDF 不可用时告诉前端还能导出什么（响应头，便于前端做降级）
_FALLBACK_HEADERS = {"X-Fallback-Formats": "csv,json"}


def _unavailable(exc: PdfUnavailable) -> HTTPException:
    """把「没有渲染后端」翻译成带指引的 503，并标明可降级格式。"""
    return HTTPException(status_code=503, detail=exc.message,
                         headers=_FALLBACK_HEADERS)


async def _render_document(doc_html: str, out_path: Path) -> None:
    """把 HTML 落成 PDF：本地有浏览器就本地打印，否则交给 crawler。"""
    caps = await pdf_export.capabilities()
    backend = caps["pdf"]["backend"]
    if backend == "local":
        from exporters.pdf_exporter import render_html_to_pdf_bytes

        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(await render_html_to_pdf_bytes(doc_html))
        return
    if backend == "remote":
        data = await pdf_export.render_html(doc_html)
        out_path.parent.mkdir(parents=True, exist_ok=True)
        out_path.write_bytes(data)
        return

    raise PdfUnavailable(caps["pdf"]["message"] or "当前部署无法渲染 PDF")


class ExportPdfRequest(BaseModel):
    file_path: str = Field(..., description="相对于 data 目录的数据文件路径")
    limit: int = Field(200, ge=1, le=200, description="最多导出多少条记录")
    embed_images: bool = Field(True, description="是否下载图片并内嵌到 PDF（离线可读）")
    platform: Optional[str] = Field("", description="平台标识，留空则按路径推断")


def _resolve_data_file(file_path: str) -> Path:
    full_path = (DATA_DIR / file_path).resolve()
    try:
        full_path.relative_to(DATA_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied")
    if not full_path.exists() or not full_path.is_file():
        raise HTTPException(status_code=404, detail="File not found")
    if full_path.suffix.lower() not in SUPPORTED_SUFFIX:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type for PDF export: {full_path.suffix}",
        )
    return full_path


@router.get("/capabilities")
async def export_capabilities():
    """当前部署能导出什么格式、PDF 由谁渲染、不能用时该怎么改。

    前端据此在页面加载时决定按钮状态与提示，避免用户点了才知道不行。
    """
    caps = await pdf_export.capabilities()
    caps["download_formats"] = ["pdf", "csv", "json"]
    return caps


@router.post("/pdf")
async def export_pdf(req: ExportPdfRequest):
    """把数据文件导出为 PDF"""
    from exporters.pdf_exporter import build_file_document

    # 先判能力再干活：没有渲染后端时不该白下载一轮图片
    caps = await pdf_export.capabilities()
    if caps["pdf"]["backend"] == "none":
        raise _unavailable(PdfUnavailable(caps["pdf"]["message"] or "当前部署无法渲染 PDF"))

    source = _resolve_data_file(req.file_path)

    # 导出文件名：原文件名 + 时间戳，避免覆盖
    stamp = time.strftime("%Y%m%d-%H%M%S")
    safe_stem = re.sub(r"[^\w.\-]", "_", source.stem)[:60]
    out_name = f"{safe_stem}-{stamp}.pdf"
    out_path = EXPORT_DIR / out_name

    try:
        doc_html, record_count, image_count = await build_file_document(
            source, limit=req.limit, platform=req.platform or "",
            embed_images=req.embed_images,
        )
        await _render_document(doc_html, out_path)
    except PdfUnavailable as exc:
        raise _unavailable(exc)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF export failed: {type(e).__name__}: {e}")

    return {
        "success": True,
        "name": out_name,
        "size": out_path.stat().st_size if out_path.exists() else 0,
        "record_count": record_count,
        "image_count": image_count,
        "download_url": library_api(f"export/download/{out_name}"),
    }


class ExportStoriesRequest(BaseModel):
    ids: List[int] = Field(..., description="勾选的故事 ID 列表")
    embed_images: bool = Field(True, description="是否内嵌图片（离线可读）")


@router.post("/stories")
async def export_stories(req: ExportStoriesRequest):
    """按勾选的条目导出 PDF（数据管理页用）。"""
    if not req.ids:
        raise HTTPException(status_code=400, detail="请先勾选要导出的数据")
    if len(req.ids) > 200:
        raise HTTPException(status_code=400, detail="一次最多导出 200 条")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_name = f"stories-{len(req.ids)}items-{stamp}.pdf"
    out_path = EXPORT_DIR / out_name

    caps = await pdf_export.capabilities()
    backend = caps["pdf"]["backend"]

    try:
        if backend == "remote":
            # 远程渲染：数据在 crawler 侧读取，避免把大 HTML 跨网络搬运
            data, stats = await pdf_export.render_stories(req.ids, req.embed_images)
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(data)
            record_count = stats.get("record_count", 0)
            image_count = stats.get("image_count", 0)
        elif backend == "local":
            from exporters.pdf_exporter import export_stories_pdf

            result = await export_stories_pdf(req.ids, out_path,
                                              embed_images=req.embed_images)
            record_count = result["record_count"]
            image_count = result["image_count"]
        else:
            raise PdfUnavailable(caps["pdf"]["message"] or "当前部署无法渲染 PDF")
    except PdfUnavailable as exc:
        raise _unavailable(exc)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500, detail=f"PDF export failed: {type(e).__name__}: {e}")

    return {
        "success": True,
        "name": out_name,
        "size": out_path.stat().st_size if out_path.exists() else 0,
        "record_count": record_count,
        "image_count": image_count,
        "download_url": library_api(f"export/download/{out_name}"),
    }


class ExportStoriesTableRequest(BaseModel):
    ids: List[int] = Field(..., description="勾选的故事 ID 列表")
    format: Literal["csv", "json"] = Field("csv", description="导出格式")


@router.post("/stories/table")
async def export_stories_table(req: ExportStoriesTableRequest):
    """把勾选的条目导出为 CSV / JSON（不依赖浏览器，任何镜像都可用）。"""
    from exporters.table_exporter import export_stories_table as do_export

    if not req.ids:
        raise HTTPException(status_code=400, detail="请先勾选要导出的数据")
    if len(req.ids) > 200:
        raise HTTPException(status_code=400, detail="一次最多导出 200 条")

    stamp = time.strftime("%Y%m%d-%H%M%S")
    out_name = f"stories-{len(req.ids)}items-{stamp}.{req.format}"
    out_path = EXPORT_DIR / out_name

    try:
        result = await do_export(req.ids, out_path, fmt=req.format)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except Exception as e:
        raise HTTPException(status_code=500,
                            detail=f"{req.format.upper()} export failed: {type(e).__name__}: {e}")

    return {
        "success": True,
        "name": result["name"],
        "format": result["format"],
        "size": result["size"],
        "record_count": result["record_count"],
        "comment_count": result["comment_count"],
        "download_url": library_api(f"export/download/{result['name']}"),
    }


@router.get("/download/{file_name}")
async def download_export(file_name: str):
    """下载已生成的导出文件（PDF / CSV / JSON）"""
    if not SAFE_NAME_RE.match(file_name):
        raise HTTPException(status_code=400, detail="Invalid file name")

    full_path = (EXPORT_DIR / file_name).resolve()
    try:
        full_path.relative_to(EXPORT_DIR.resolve())
    except ValueError:
        raise HTTPException(status_code=403, detail="Access denied")
    if not full_path.exists():
        raise HTTPException(status_code=404, detail="File not found")

    return FileResponse(
        path=full_path,
        filename=file_name,
        media_type=_MEDIA_TYPES.get(full_path.suffix.lower(), "application/octet-stream"),
    )
