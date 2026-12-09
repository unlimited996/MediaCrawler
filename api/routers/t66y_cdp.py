# -*- coding: utf-8 -*-
"""草榴社區 CDP 抓取结果的数据接口。

前端「草榴社区 · CDP」标签页用的接口：
  GET  /t66y/cdp/overview       总览（条目数 / 分类数 / 最近抓取时间）
  GET  /t66y/cdp/categories     分类列表（含每个分类的条目数）
  GET  /t66y/cdp/groups         按分类分组聚合（前端分组展示）
  GET  /t66y/cdp/items          条目列表（分类筛选 / 关键词 / 时间范围 / 分页）
  GET  /t66y/cdp/items/{id}     条目详情（完整正文）
  POST /t66y/cdp/crawl          触发一次 CDP 抓取（子进程执行，不阻塞接口）
  GET  /t66y/cdp/crawl/status   抓取进程状态
  GET  /t66y/cdp/crawl/log      抓取进程实时输出
  POST /t66y/cdp/magnet         把磁链交给系统 BT 下载器（不经过浏览器）
  GET  /t66y/cdp/downloaders    探测到的 BT 下载器
"""
from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from pydantic import BaseModel, Field
from sqlalchemy.ext.asyncio import AsyncSession

router = APIRouter(prefix="/t66y/cdp", tags=["t66y-cdp"])

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOG_DIR = PROJECT_ROOT / "logs"


async def _session():
    """返回 (engine, session)；没有数据库时 session 为 None。"""
    from config.db_config import resolve_config_db_type
    from database.db_session import SharedEngineHandle, get_async_engine

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return None, None
    return SharedEngineHandle(engine), AsyncSession(engine, expire_on_commit=False)


async def _require_session():
    engine, session = await _session()
    if session is None:
        raise HTTPException(
            status_code=503,
            detail="未配置数据库存储（SAVE_DATA_OPTION 为文件模式且无 CONFIG_DB_TYPE）",
        )
    return engine, session


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------
async def _run_status() -> Dict[str, Any]:
    """抓取状态（供总览内联使用）。

    ⚠️ 之前 overview 里直接调用了一个**从未定义**的 `_run_status()` →
    NameError → /api/t66y/cdp/overview 直接 500（总览页打不开）。
    这里复用下面 crawl_status 的实现，别再出现两套口径。
    """
    return await crawl_status()


@router.get("/overview")
async def overview():
    """总览统计。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        stats = await store.count_items(session)
        groups = await store.group_by_category(session)
        return {
            **stats,
            "group_count": len(groups),
            "top_groups": sorted(groups, key=lambda g: -g["item_count"])[:8],
            "crawl": await _run_status(),
        }
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 分类 / 分组
# ---------------------------------------------------------------------------
@router.get("/categories")
async def categories():
    """分类列表（站点原始分类）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        items = await store.list_categories(session)
        return {"categories": items, "total": len(items)}
    finally:
        await session.close()


@router.get("/groups")
async def groups():
    """按分类分组聚合（前端分组展示用）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        data = await store.group_by_category(session)
        return {"groups": data, "total": len(data)}
    finally:
        await session.close()


@router.get("/cate-groups")
async def cate_groups():
    """按**首页栏目分组**（cateid）聚合 —— 与站点原版首页一致。

    例：cateid=1「BT電影下載」下挂 11 个板块；cateid=6「草榴休閑區」下挂 5 个。
    前端按这个结构折叠展示。
    """
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        data = await store.group_by_cate(session)
        return {"groups": data, "total": len(data)}
    finally:
        await session.close()


@router.get("/deleted")
async def deleted_list():
    """已删除的帖子列表（黑名单）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        rows = await store.list_deleted(session)
        return {"items": rows, "total": len(rows)}
    finally:
        await session.close()


@router.delete("/items/{item_id}")
async def delete_item(item_id: int):
    """删除一条帖子：删条目 + 记黑名单（后续抓取不再收录该 id）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        result = await store.delete_item(session, item_id)
        await session.commit()
        if not result.get("deleted"):
            raise HTTPException(status_code=404, detail=f"条目 {item_id} 不存在")
        return result
    finally:
        await session.close()


@router.post("/items/{item_id}/restore")
async def restore_item(item_id: int):
    """从黑名单恢复一条帖子（恢复后重新抓取会被收录）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        row = await store.get_item(session, item_id)
        key = row.get("item_key") if row else None
        if not key:
            # 条目已删，只能按 key 恢复 —— 这里以 item_id 找不到为准
            raise HTTPException(status_code=404, detail=f"条目 {item_id} 不存在")
        ok = await store.restore_item(session, key)
        await session.commit()
        return {"restored": ok, "item_key": key}
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 条目
# ---------------------------------------------------------------------------
@router.get("/items")
async def items(
    category_fid: Optional[int] = None,
    cate_id: Optional[int] = None,
    keyword: str = "",
    author: str = "",
    tags: Optional[str] = Query(None, description="标签，逗号分隔"),
    tag_match: str = Query("any", description="any=任一标签 / all=同时满足"),
    start_time: Optional[str] = None,
    end_time: Optional[str] = None,
    sort: str = Query(
        "publish",
        description="排序：publish=按发帖时间倒序（默认，第一页最新）/ "
                    "crawled=按抓取时间 / reply=按回复数 / like=按点赞数",
    ),
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=200),
):
    """条目列表（支持分类/分组筛选、关键词、作者、标签、时间范围、排序、分页）。

    ⚠️ 默认排序是**发帖时间倒序**：第一页展示最新发布的帖子，依次到最旧。
    排序键的别名收敛在 `store_cdp._normalize_sort`（前端传 `publish`、
    后端原本只认 `published`，不匹配会静默变成按抓取时间排序）。
    """
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        st = _parse_dt(start_time)
        et = _parse_dt(end_time)
        tag_list = [t.strip() for t in (tags or "").split(",") if t.strip()]
        total, rows = await store.query_items(
            session,
            category_fid=category_fid,
            cate_id=cate_id,
            keyword=keyword,
            author=author,
            tags=tag_list,
            tag_match=tag_match,
            start_time=st,
            end_time=et,
            sort=sort,
            page=page,
            size=size,
        )
        return {"total": total, "page": page, "size": size, "items": rows}
    finally:
        await session.close()


@router.get("/items/{item_id}")
async def item_detail(item_id: int):
    """条目详情（含完整正文）。"""
    from media_platform.t66y.store_cdp import T66yCdpStore

    engine, session = await _require_session()
    try:
        store = T66yCdpStore()
        row = await store.get_item(session, item_id)
        if row is None:
            raise HTTPException(status_code=404, detail=f"条目 {item_id} 不存在")
        return row
    finally:
        await session.close()


def _parse_dt(raw: Optional[str]) -> Optional[datetime]:
    if not raw:
        return None
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(raw, fmt)
        except ValueError:
            continue
    return None


# ---------------------------------------------------------------------------
# 触发抓取（统一走定时任务）
# ---------------------------------------------------------------------------
# 为什么不自己 spawn 子进程：
#   2026-12-05 的问题——按钮自己起 `tools.t66y_cdp_cli`，日志只写
#   logs/t66y_cdp_crawl_run.log，控制台/任务日志都看不到；状态只存在 API 进程
#   内存里，进程换了或重启后按钮永远停在「抓取中」。
#   现在统一委托给定时任务：日志进 scheduler_live.jsonl（控制台可见）+
#   scheduled_task_run.log_json（任务日志可见），状态与其它平台同源。
async def _t66y_task() -> Optional[Dict[str, Any]]:
    """找到负责抓取的 t66y 定时任务（优先板块类型、优先启用中的）。"""
    from api.services.task_scheduler import task_scheduler

    tasks = [t for t in await task_scheduler.list_tasks()
             if str(t.get("platform") or "") == "t66y"]
    if not tasks:
        return None
    tasks.sort(key=lambda t: (not t.get("enabled"), t.get("task_type") != "board", t.get("id")))
    return tasks[0]


@router.post("/crawl")
async def start_crawl():
    """触发一次抓取。

    抓取节奏 / 全量增量 / 分类范围一律由定时任务配置决定，这里不再接受
    临时参数，避免「页面点一下是一种抓法、定时任务又是另一种」。
    """
    task = await _t66y_task()
    if task is None:
        raise HTTPException(
            status_code=400,
            detail="没有可用的草榴社区定时任务。请先在「定时任务」里新建："
                   "平台=t66y、类型=板块、目标=板块 fid（如 2,15）。",
        )

    from api.services.task_scheduler import task_scheduler

    result = await task_scheduler.enqueue_run(int(task["id"]), trigger="manual")
    status = result.get("status")
    if status == "failed":
        raise HTTPException(status_code=503, detail=result.get("message") or "触发失败")
    return {
        "status": status,
        "run_id": result.get("run_id"),
        "task_id": task["id"],
        "task_name": task.get("name") or "",
        "message": result.get("message") or "",
        "log_file": str(LOG_DIR / "scheduler_live.jsonl"),
    }


@router.get("/crawl/status")
async def crawl_status():
    """抓取状态：读 scheduled_task_run，不再依赖 API 进程内存。"""
    from api.services.task_scheduler import task_scheduler

    task = await _t66y_task()
    if task is None:
        return {"running": False, "status": "no_task", "task_id": None,
                "run_id": None, "started_at": None, "finished_at": None,
                "duration_ms": None, "error": None}

    runs = await task_scheduler.list_runs(task_id=int(task["id"]), limit=1)
    run = runs[0] if runs else None
    if run is None:
        return {"running": False, "status": "idle", "task_id": task["id"],
                "run_id": None, "started_at": None, "finished_at": None,
                "duration_ms": None, "error": None}

    status = str(run.get("status") or "")
    return {
        "running": status in ("queued", "running"),
        "status": status,
        "task_id": task["id"],
        "run_id": run.get("id"),
        "started_at": run.get("started_at"),
        "finished_at": run.get("finished_at"),
        "duration_ms": run.get("duration_ms"),
        "error": run.get("error_message"),
    }


@router.get("/crawl/log")
async def crawl_log(limit: int = Query(200, ge=1, le=2000)):
    """抓取实时输出：从共享日志桥 logs/scheduler_live.jsonl 取本轮任务的行。"""
    live = LOG_DIR / "scheduler_live.jsonl"
    if not live.exists():
        return {"lines": []}
    try:
        lines = live.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取日志失败：{e}")

    task = await _t66y_task()
    marker = f"[定时任务#{task['id']}]" if task else None
    if marker:
        matched = [ln for ln in lines if marker in ln]
        if matched:
            return {"lines": matched[-limit:]}
    return {"lines": lines[-limit:]}


# ---------------------------------------------------------------------------
# 磁链 → 系统 BT 下载器
# ---------------------------------------------------------------------------

class MagnetRequest(BaseModel):
    """把磁链交给 BT 下载器的请求。"""

    magnet: str = Field(..., description="magnet:?xt=urn:btih:... 链接")
    #: 可选：强制指定用哪个下载器（留空则自动探测）
    downloader: Optional[str] = Field(default=None, description="下载器名称（可选）")


@router.post("/magnet")
async def open_magnet(req: MagnetRequest) -> Dict[str, Any]:
    """把磁链交给**系统 BT 下载器**处理。

    为什么不让浏览器处理：前端若用 `<a href="magnet:...">`，协议会由**浏览器**
    接管 —— 实测会弹出夸克浏览器，而不是我们要的 BT 下载器。
    这里在后端显式调用下载器命令行，全程不经过浏览器的协议处理。
    """
    from tools import bt_downloader

    if not bt_downloader.is_magnet(req.magnet):
        raise HTTPException(status_code=400, detail="不是合法的 magnet 链接")
    if req.downloader:
        # 显式指定：只允许用探测到的下载器名称/路径，防止任意程序执行
        import os

        os.environ["T66Y_BT_DOWNLOADER"] = req.downloader
        try:
            result = bt_downloader.open_magnet(req.magnet)
        finally:
            os.environ.pop("T66Y_BT_DOWNLOADER", None)
    else:
        result = bt_downloader.open_magnet(req.magnet)
    if not result.get("ok"):
        raise HTTPException(status_code=503, detail=str(result.get("detail") or "调用失败"))
    return result


@router.get("/downloaders")
async def list_downloaders() -> Dict[str, Any]:
    """列出探测到的 BT 下载器（前端可提示用户当前会用哪个）。"""
    from tools import bt_downloader

    return {"downloaders": bt_downloader.list_downloaders()}
