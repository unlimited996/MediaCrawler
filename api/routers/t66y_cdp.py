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
"""
from __future__ import annotations

import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query
from sqlalchemy.ext.asyncio import AsyncSession

from ._python_exec import (
    child_env as _child_env,
    pid_alive as _pid_alive,
    python_exe as _python_exe,
)

router = APIRouter(prefix="/t66y/cdp", tags=["t66y-cdp"])

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
RUN_LOG = LOG_DIR / "t66y_cdp_crawl_run.log"

#: 运行状态（API 进程内）
_RUN_STATE: Dict[str, Any] = {
    "running": False,
    "pid": None,
    "started_at": None,
    "finished_at": None,
    "returncode": None,
    "cmd": None,
}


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
            "crawl": _run_status(),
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
    sort: str = "crawled",
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=200),
):
    """条目列表（支持分类/分组筛选、关键词、作者、标签、时间范围、排序、分页）。"""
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
# 触发抓取
# ---------------------------------------------------------------------------
def _pid_alive(pid: int) -> bool:
    """进程是否还活着（Windows 下 os.kill(pid,0) 不可靠，见 _python_exec.pid_alive）。"""
    from ._python_exec import pid_alive

    return pid_alive(pid)


def _run_status() -> Dict[str, Any]:
    pid = _RUN_STATE.get("pid")
    if _RUN_STATE.get("running") and pid:
        if not _pid_alive(int(pid)):
            _RUN_STATE["running"] = False
            _RUN_STATE["finished_at"] = (
                _RUN_STATE.get("finished_at") or datetime.now().isoformat()
            )
    return dict(_RUN_STATE)


@router.post("/crawl")
async def start_crawl(
    boards: Optional[str] = Query(None, description="分类 fid，逗号分隔；留空=全部"),
    max_categories: int = Query(0, ge=0, le=100),
    max_items: int = Query(0, ge=0, le=500, description="每个分类本轮最多抓多少条，0=不限"),
    list_only: bool = Query(False, description="只抓列表层，不进详情页"),
):
    """触发一次 CDP 抓取（子进程跑，不阻塞接口）。"""
    if _run_status().get("running"):
        raise HTTPException(status_code=400, detail="已有抓取任务在运行")

    cmd = [_python_exe(), "-m", "tools.t66y_cdp_cli"]
    # -u：子进程输出不缓冲，日志能实时看到（否则要等进程退出才落盘）
    cmd.insert(1, "-u")
    if boards:
        cmd += ["--boards", boards]
    if max_categories:
        cmd += ["--max-categories", str(max_categories)]
    if max_items:
        cmd += ["--max-items", str(max_items)]
    if list_only:
        cmd += ["--list-only"]

    LOG_DIR.mkdir(parents=True, exist_ok=True)
    try:
        out = open(RUN_LOG, "ab")
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"无法写入日志文件：{e}")

    try:
        proc = subprocess.Popen(
            cmd,
            stdout=out,
            stderr=subprocess.STDOUT,
            cwd=str(PROJECT_ROOT),
            env=_child_env(),
        )
    except Exception as e:  # noqa: BLE001
        out.close()
        raise HTTPException(status_code=500, detail=f"启动抓取进程失败：{e}")

    _RUN_STATE.update({
        "running": True,
        "pid": proc.pid,
        "started_at": datetime.now().isoformat(),
        "finished_at": None,
        "returncode": None,
        "cmd": " ".join(cmd),
    })
    return {
        "status": "started",
        "pid": proc.pid,
        "cmd": " ".join(cmd),
        "log_file": str(RUN_LOG),
        "note": "首次连接本机浏览器时，Chrome 会弹出「允许远程调试」确认框，需要点击允许",
    }


@router.get("/crawl/status")
async def crawl_status():
    """抓取进程状态。"""
    return _run_status()


@router.get("/crawl/log")
async def crawl_log(limit: int = Query(200, ge=1, le=2000)):
    """抓取进程的实时输出。"""
    if not RUN_LOG.exists():
        return {"lines": []}
    try:
        content = RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取日志失败：{e}")
    return {"lines": content[-limit:]}
