# -*- coding: utf-8 -*-
"""把抓到的草榴帖子导出成完整结构化记录（JSON）。

一条记录 = 一个帖子，字段与需求一一对应：
    source_url      来源 URL
    tid             唯一标识
    publish_ts/time 发帖时间
    content_text    正文内容
    like_count      点赞数
    recommend_count 推荐数
    comments        评论列表
    magnet_links    磁力链接
    image_urls      图片 URL 列表
    image_status    图片下载状态（url -> ok / pending / failed / pending_proxy）
"""
from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

from sqlalchemy import select

from database.models_t66y import T66yCheckpoint, T66yCrawlLog, T66yImage, T66yThread


async def collect_records(session) -> List[Dict[str, Any]]:
    """把所有帖子连同评论、图片状态导出成结构化记录。"""
    threads = (await session.execute(
        select(T66yThread).order_by(T66yThread.publish_ts.desc(), T66yThread.id.desc())
    )).scalars().all()

    records: List[Dict[str, Any]] = []
    for t in threads:
        images = (await session.execute(
            select(T66yImage).where(T66yImage.tid == t.tid).order_by(T66yImage.id)
        )).scalars().all()
        status_map = {i.url: i.status for i in images}
        records.append({
            "source_url": t.source_url,
            "tid": t.tid,
            "board_fid": t.board_fid,
            "board_name": t.board_name,
            "title": t.title,
            "author": t.author,
            "publish_ts": t.publish_ts,
            "publish_time": t.publish_time_text,
            "content_text": t.content_text,
            "like_count": t.like_count or 0,
            "recommend_count": t.recommend_count or 0,
            "reply_count_declared": t.reply_count or 0,
            "reply_count_fetched": t.fetched_reply_count or 0,
            "magnet_links": t.magnet_links or [],
            "image_urls": t.image_urls or [],
            "image_status": status_map or (t.image_status or {}),
            "images": [
                {
                    "url": i.url,
                    "status": i.status,
                    "local_path": i.local_path,
                    "size_bytes": i.size_bytes,
                    "error": i.error,
                }
                for i in images
            ],
            "created_at": t.created_at.isoformat() if t.created_at else None,
        })
    return records


async def collect_comments(session) -> Dict[int, List[Dict[str, Any]]]:
    """所有楼层的评论列表（按 tid 分组）。"""
    from database.models_t66y import T66yComment

    rows = (await session.execute(
        select(T66yComment).order_by(T66yComment.tid, T66yComment.floor, T66yComment.id)
    )).scalars().all()
    grouped: Dict[int, List[Dict[str, Any]]] = {}
    for r in rows:
        grouped.setdefault(r.tid, []).append({
            "pid": r.pid,
            "floor": r.floor,
            "author": r.author,
            "content_text": r.content_text,
            "like_count": r.like_count or 0,
            "publish_ts": r.publish_ts,
            "publish_time": r.publish_time_text,
            "is_topic": bool(r.is_topic),
            "source_url": r.source_url,
        })
    return grouped


async def collect_checkpoints(session) -> List[Dict[str, Any]]:
    rows = (await session.execute(select(T66yCheckpoint))).scalars().all()
    return [
        {
            "board_fid": r.board_fid,
            "board_name": r.board_name,
            "last_publish_ts": r.last_publish_ts,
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


async def collect_logs(session, limit: int = 2000) -> List[Dict[str, Any]]:
    rows = (await session.execute(
        select(T66yCrawlLog).order_by(T66yCrawlLog.id.desc()).limit(limit)
    )).scalars().all()
    return [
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


async def export_all(session, path: Optional[str] = None) -> Dict[str, Any]:
    """导出完整结构化记录（含评论、断点、日志）。"""
    records = await collect_records(session)
    comments = await collect_comments(session)
    for rec in records:
        rec["comments"] = comments.get(rec["tid"], [])

    payload = {
        "generated_at": datetime.now().isoformat(),
        "source": "https://can.tcp.pp.ua/index.php",
        "total": len(records),
        "records": records,
        "checkpoints": await collect_checkpoints(session),
        "logs": await collect_logs(session),
    }
    if path:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        with open(target, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload
