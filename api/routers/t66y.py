# -*- coding: utf-8 -*-
"""草榴社區（PHPWind）数据接口。

前端「草榴社区」标签页用的全部接口都在这里：
  GET  /t66y/overview        总览（帖子/评论/图片/磁力/待代理图片统计）
  GET  /t66y/boards          板块列表 + 各自的增量断点
  GET  /t66y/threads         帖子列表（支持板块、关键词、分页）
  GET  /t66y/threads/{tid}   帖子详情（正文、磁力、图片状态、评论列表）
  GET  /t66y/checkpoints     增量断点（发帖时间 + 帖子唯一标识）
  GET  /t66y/logs            抓取日志（失败原因 / 重复帖子 / 跳过原因）
  POST /t66y/crawl           触发一次增量抓取（子进程执行，不阻塞接口）
  GET  /t66y/crawl/status    抓取进程状态
  GET  /t66y/export          导出完整结构化记录（JSON）
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, HTTPException, Query

from ._python_exec import (
    child_env as _child_env,
    pid_alive as _pid_alive,
    python_exe as _python_exe,
)
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from database.models_t66y import (
    T66yBoard,
    T66yCheckpoint,
    T66yComment,
    T66yCrawlLog,
    T66yImage,
    T66yThread,
)

router = APIRouter(prefix="/t66y", tags=["t66y"])

PROJECT_ROOT = Path(__file__).resolve().parent.parent.parent
LOG_DIR = PROJECT_ROOT / "logs"
RUN_LOG = LOG_DIR / "t66y_crawl_run.log"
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


def _ts_to_text(ts: Optional[int]) -> str:
    if not ts:
        return ""
    try:
        return datetime.fromtimestamp(int(ts)).strftime("%Y-%m-%d %H:%M:%S")
    except (TypeError, ValueError, OSError):
        return ""


# ---------------------------------------------------------------------------
# 总览
# ---------------------------------------------------------------------------
@router.get("/overview")
async def overview():
    """总览统计：帖子、评论、图片、磁力、断点、待代理图片。"""
    engine, session = await _require_session()
    try:
        thread_count = (await session.execute(
            select(func.count(T66yThread.id))
        )).scalar_one()
        comment_count = (await session.execute(
            select(func.count(T66yComment.id))
        )).scalar_one()
        image_count = (await session.execute(
            select(func.count(T66yImage.id))
        )).scalar_one()
        magnet_count = (await session.execute(
            select(func.count(T66yThread.id)).where(
                func.length(func.coalesce(T66yThread.magnet_links, "[]")) > 2
            )
        )).scalar_one()
        pending_proxy = (await session.execute(
            select(func.count(T66yImage.id)).where(T66yImage.status == "pending_proxy")
        )).scalar_one()
        pending = (await session.execute(
            select(func.count(T66yImage.id)).where(T66yImage.status == "pending")
        )).scalar_one()
        downloaded = (await session.execute(
            select(func.count(T66yImage.id)).where(T66yImage.status == "ok")
        )).scalar_one()
        boards = (await session.execute(
            select(func.count(T66yBoard.id))
        )).scalar_one()

        by_event = (await session.execute(
            select(T66yCrawlLog.event, func.count(T66yCrawlLog.id))
            .group_by(T66yCrawlLog.event)
        )).all()
        ck = (await session.execute(
            select(T66yCheckpoint).order_by(T66yCheckpoint.updated_at.desc()).limit(1)
        )).scalar_one_or_none()
        return {
            "boards": boards,
            "threads": thread_count,
            "comments": comment_count,
            "images": image_count,
            "images_downloaded": downloaded,
            "images_pending_proxy": pending_proxy,
            "images_pending": pending,
            "threads_with_magnet": magnet_count,
            "log_counts": {event: cnt for event, cnt in by_event},
            "last_checkpoint": (
                {
                    "board_fid": ck.board_fid,
                    "board_name": ck.board_name,
                    "last_publish_ts": ck.last_publish_ts,
                    "last_publish_time": _ts_to_text(ck.last_publish_ts),
                    "last_tid": ck.last_tid,
                    "last_title": ck.last_title,
                    "updated_at": ck.updated_at.isoformat() if ck.updated_at else None,
                }
                if ck else None
            ),
            "crawl": _run_status(),
        }
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 板块 + 断点
# ---------------------------------------------------------------------------
@router.get("/boards")
async def boards():
    """板块列表（带各自的增量断点）。"""
    engine, session = await _require_session()
    try:
        rows = (await session.execute(select(T66yBoard).order_by(T66yBoard.fid))).scalars().all()
        cks = (await session.execute(select(T66yCheckpoint))).scalars().all()
        ck_map = {c.board_fid: c for c in cks}
        counts = (await session.execute(
            select(T66yThread.board_fid, func.count(T66yThread.id))
            .group_by(T66yThread.board_fid)
        )).all()
        count_map = {int(fid): cnt for fid, cnt in counts}
        items = []
        for r in rows:
            ck = ck_map.get(r.fid)
            items.append({
                "fid": r.fid,
                "name": r.name,
                "description": r.description,
                "url": r.url,
                "thread_count": r.thread_count,
                "post_count": r.post_count,
                "today_count": r.today_count,
                "last_post_ts": r.last_post_ts,
                "last_post_time": _ts_to_text(r.last_post_ts),
                "last_post_title": r.last_post_title,
                "crawled_threads": count_map.get(r.fid, 0),
                "checkpoint": (
                    {
                        "last_publish_ts": ck.last_publish_ts,
                        "last_publish_time": _ts_to_text(ck.last_publish_ts),
                        "last_tid": ck.last_tid,
                        "last_title": ck.last_title,
                        "scan_last_post_ts": ck.scan_last_post_ts,
                        "scan_tid": ck.scan_tid,
                        "thread_count": ck.thread_count,
                        "comment_count": ck.comment_count,
                        "image_count": ck.image_count,
                        "last_run_at": ck.last_run_at.isoformat() if ck.last_run_at else None,
                        "last_error": ck.last_error,
                    }
                    if ck else None
                ),
            })
        return {"boards": items, "total": len(items)}
    finally:
        await session.close()


@router.get("/checkpoints")
async def checkpoints():
    """增量断点列表：发帖时间 + 帖子唯一标识。"""
    engine, session = await _require_session()
    try:
        rows = (await session.execute(
            select(T66yCheckpoint).order_by(T66yCheckpoint.board_fid)
        )).scalars().all()
        return {
            "checkpoints": [
                {
                    "board_fid": r.board_fid,
                    "board_name": r.board_name,
                    "last_publish_ts": r.last_publish_ts,
                    "last_publish_time": _ts_to_text(r.last_publish_ts),
                    "last_tid": r.last_tid,
                    "last_title": r.last_title,
                    "scan_last_post_ts": r.scan_last_post_ts,
                    "scan_tid": r.scan_tid,
                    "thread_count": r.thread_count or 0,
                    "comment_count": r.comment_count or 0,
                    "image_count": r.image_count or 0,
                    "last_run_at": r.last_run_at.isoformat() if r.last_run_at else None,
                    "last_error": r.last_error,
                }
                for r in rows
            ]
        }
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 帖子
# ---------------------------------------------------------------------------
@router.get("/threads")
async def threads(
    board_fid: Optional[int] = None,
    keyword: Optional[str] = None,
    has_magnet: Optional[bool] = None,
    page: int = Query(1, ge=1),
    size: int = Query(20, ge=1, le=200),
):
    """帖子列表（按发帖时间倒序）。"""
    engine, session = await _require_session()
    try:
        q = select(T66yThread)
        count_q = select(func.count(T66yThread.id))
        if board_fid:
            q = q.where(T66yThread.board_fid == board_fid)
            count_q = count_q.where(T66yThread.board_fid == board_fid)
        if keyword:
            like = f"%{keyword}%"
            q = q.where(
                T66yThread.title.like(like) | T66yThread.author.like(like)
                | T66yThread.content_text.like(like)
            )
            count_q = count_q.where(
                T66yThread.title.like(like) | T66yThread.author.like(like)
                | T66yThread.content_text.like(like)
            )
        if has_magnet:
            q = q.where(func.length(func.coalesce(T66yThread.magnet_links, "[]")) > 2)
            count_q = count_q.where(
                func.length(func.coalesce(T66yThread.magnet_links, "[]")) > 2
            )
        total = (await session.execute(count_q)).scalar_one()
        rows = (await session.execute(
            q.order_by(T66yThread.publish_ts.desc(), T66yThread.id.desc())
            .offset((page - 1) * size).limit(size)
        )).scalars().all()
        return {
            "total": total,
            "page": page,
            "size": size,
            "items": [
                {
                    "tid": r.tid,
                    "title": r.title,
                    "source_url": r.source_url,
                    "board_fid": r.board_fid,
                    "board_name": r.board_name,
                    "author": r.author,
                    "publish_ts": r.publish_ts,
                    "publish_time": _ts_to_text(r.publish_ts),
                    "publish_time_text": r.publish_time_text,
                    "like_count": r.like_count or 0,
                    "recommend_count": r.recommend_count or 0,
                    "reply_count": r.reply_count or 0,
                    "fetched_reply_count": r.fetched_reply_count or 0,
                    "magnet_count": len(r.magnet_links or []),
                    "image_count": len(r.image_urls or []),
                    "content_preview": (r.content_text or "")[:160],
                }
                for r in rows
            ],
        }
    finally:
        await session.close()


@router.get("/threads/{tid}")
async def thread_detail(tid: int):
    """帖子详情：正文、磁力链接、图片状态、评论列表。"""
    engine, session = await _require_session()
    try:
        row = (await session.execute(
            select(T66yThread).where(T66yThread.tid == tid)
        )).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail=f"帖子 {tid} 不存在")
        comments = (await session.execute(
            select(T66yComment).where(T66yComment.tid == tid)
            .order_by(T66yComment.floor, T66yComment.id)
        )).scalars().all()
        images = (await session.execute(
            select(T66yImage).where(T66yImage.tid == tid).order_by(T66yImage.id)
        )).scalars().all()
        return {
            "tid": row.tid,
            "title": row.title,
            "source_url": row.source_url,
            "board_fid": row.board_fid,
            "board_name": row.board_name,
            "author": row.author,
            "publish_ts": row.publish_ts,
            "publish_time": _ts_to_text(row.publish_ts),
            "publish_time_text": row.publish_time_text,
            "last_post_ts": row.last_post_ts,
            "like_count": row.like_count or 0,
            "recommend_count": row.recommend_count or 0,
            "reply_count": row.reply_count or 0,
            "fetched_reply_count": row.fetched_reply_count or 0,
            "content_text": row.content_text,
            "content_html": row.content_html,
            "magnet_links": row.magnet_links or [],
            "image_urls": row.image_urls or [],
            "image_status": row.image_status or {},
            "created_at": row.created_at.isoformat() if row.created_at else None,
            "updated_at": row.updated_at.isoformat() if row.updated_at else None,
            "comments": [
                {
                    "pid": c.pid,
                    "floor": c.floor,
                    "author": c.author,
                    "content_text": c.content_text,
                    "like_count": c.like_count or 0,
                    "publish_ts": c.publish_ts,
                    "publish_time": _ts_to_text(c.publish_ts),
                    "is_topic": bool(c.is_topic),
                }
                for c in comments
            ],
            "images": [
                {
                    "id": i.id,
                    "url": i.url,
                    "status": i.status,
                    "local_path": i.local_path,
                    "size_bytes": i.size_bytes,
                    "error": i.error,
                }
                for i in images
            ],
        }
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 日志
# ---------------------------------------------------------------------------
@router.get("/logs")
async def logs(
    level: Optional[str] = None,
    event: Optional[str] = None,
    board_fid: Optional[int] = None,
    tid: Optional[int] = None,
    limit: int = Query(100, ge=1, le=1000),
):
    """抓取日志：失败原因 / 重复帖子 / 跳过原因。"""
    engine, session = await _require_session()
    try:
        q = select(T66yCrawlLog).order_by(T66yCrawlLog.id.desc()).limit(limit)
        if level:
            q = q.where(T66yCrawlLog.level == level)
        if event:
            q = q.where(T66yCrawlLog.event == event)
        if board_fid:
            q = q.where(T66yCrawlLog.board_fid == board_fid)
        if tid:
            q = q.where(T66yCrawlLog.tid == tid)
        rows = (await session.execute(q)).scalars().all()
        return {
            "logs": [
                {
                    "id": r.id,
                    "level": r.level,
                    "event": r.event,
                    "reason": r.reason,
                    "message": r.message,
                    "board_fid": r.board_fid,
                    "tid": r.tid,
                    "url": r.url,
                    "context": r.context_json,
                    "created_at": r.created_at.isoformat() if r.created_at else None,
                }
                for r in rows
            ]
        }
    finally:
        await session.close()


# ---------------------------------------------------------------------------
# 触发抓取
# ---------------------------------------------------------------------------
def _run_status() -> Dict[str, Any]:
    pid = _RUN_STATE.get("pid")
    if _RUN_STATE.get("running") and pid:
        # 进程可能已经自己退出了（接口没被调用过）。
        # 注意 os.kill(pid, 0) 在 Windows 上对存活进程也会抛错，改用公共实现。
        if not _pid_alive(int(pid)):
            _RUN_STATE["running"] = False
            _RUN_STATE["finished_at"] = _RUN_STATE.get("finished_at") or datetime.now().isoformat()
    return dict(_RUN_STATE)


@router.get("/crawl/status")
async def crawl_status():
    """抓取进程状态。"""
    return _run_status()


@router.post("/crawl")
async def start_crawl(
    boards: Optional[str] = Query(None, description="板块 fid，逗号分隔；留空=全部"),
    max_board_pages: int = Query(2, ge=1, le=50),
    max_threads: int = Query(0, ge=0, le=500, description="每个板块本轮最多抓多少帖，0=不限"),
    max_thread_pages: int = Query(3, ge=1, le=50),
    enable_comments: bool = Query(True),
    download_images: bool = Query(True),
):
    """触发一次增量抓取（子进程跑，不阻塞接口）。"""
    if _run_status().get("running"):
        raise HTTPException(status_code=400, detail="已有抓取任务在运行")

    cmd = [_python_exe(), "-m", "tools.t66y_cli",
           "--max-board-pages", str(max_board_pages),
           "--max-thread-pages", str(max_thread_pages)]
    if boards:
        cmd += ["--boards", boards]
    if max_threads:
        cmd += ["--max-threads", str(max_threads)]
    if not enable_comments:
        cmd += ["--no-comments"]
    if not download_images:
        cmd += ["--no-images"]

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
    }


@router.get("/crawl/log")
async def crawl_log(limit: int = Query(200, ge=1, le=2000)):
    """抓取进程的实时输出（stdout 落盘文件）。"""
    if not RUN_LOG.exists():
        return {"lines": []}
    try:
        content = RUN_LOG.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError as e:
        raise HTTPException(status_code=500, detail=f"读取日志失败：{e}")
    return {"lines": content[-limit:]}


@router.get("/export")
async def export_records(limit: Optional[int] = Query(None, ge=1, le=5000)):
    """导出完整结构化记录（JSON，与 CLI --export 同构）。"""
    from media_platform.t66y.exporter import export_all

    engine, session = await _require_session()
    try:
        payload = await export_all(session, None)
        if limit:
            payload["records"] = payload["records"][:limit]
            payload["total"] = len(payload["records"])
        return payload
    finally:
        await session.close()
