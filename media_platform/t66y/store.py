# -*- coding: utf-8 -*-
"""草榴社區数据落库。

落库分三层：
  t66y_thread   帖子主体（来源 URL / 唯一标识 / 发帖时间 / 正文 / 点赞 / 推荐 /
                磁力链接 / 图片 URL 列表 / 图片下载状态）
  t66y_comment  楼层评论
  t66y_image    图片 URL + 下载状态

断点（t66y_checkpoint）与日志（t66y_crawl_log）也在这里写，
保证"抓一半崩了"时进度和原因都留痕，可恢复。
"""
from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence

from sqlalchemy import select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.models_t66y import (
    T66yBoard,
    T66yCheckpoint,
    T66yComment,
    T66yCrawlLog,
    T66yImage,
    T66yThread,
)
from .field import Board, PostItem, ThreadDetail, ThreadItem

#: 图片下载状态
IMG_PENDING = "pending"
IMG_OK = "ok"
IMG_FAILED = "failed"
#: 需要代理才能下载：只保存 URL，不重复直连
IMG_PENDING_PROXY = "pending_proxy"
#: 超过单帖图片下载上限，未尝试下载（URL 仍然保存）
IMG_SKIPPED = "skipped"


def _engine():
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine

    return get_async_engine(resolve_config_db_type())


class T66yStore:
    """草榴数据仓库（薄薄一层，SQL 直接写在函数里，方便阅读与排障）。"""

    def __init__(self) -> None:
        self.engine = _engine()

    # ------------------------------------------------------------------
    @asynccontextmanager
    async def session(self) -> AsyncIterator[Optional[AsyncSession]]:
        if self.engine is None:
            yield None
            return
        async with AsyncSession(self.engine, expire_on_commit=False) as session:
            try:
                yield session
                await session.commit()
            except Exception:
                await session.rollback()
                raise

    async def dispose(self) -> None:
        if self.engine is not None:
            await self.engine.dispose()

    # ------------------------------------------------------------------
    # 板块
    # ------------------------------------------------------------------
    async def upsert_board(self, session: AsyncSession, board: Board) -> None:
        row = (await session.execute(
            select(T66yBoard).where(T66yBoard.fid == board.fid)
        )).scalar_one_or_none()
        if row is None:
            row = T66yBoard(fid=board.fid)
            session.add(row)
        row.name = board.name
        row.description = board.description
        row.url = board.url
        row.thread_count = board.thread_count
        row.post_count = board.post_count
        row.today_count = board.today_count
        row.last_post_ts = board.last_post_ts
        row.last_post_title = board.last_post_title
        row.last_post_author = board.last_post_author
        row.updated_at = datetime.now()

    async def list_boards(self, session: AsyncSession) -> List[Dict[str, Any]]:
        rows = (await session.execute(
            select(T66yBoard).order_by(T66yBoard.fid)
        )).scalars().all()
        return [
            {
                "fid": r.fid, "name": r.name, "description": r.description, "url": r.url,
                "thread_count": r.thread_count, "post_count": r.post_count,
                "today_count": r.today_count, "last_post_ts": r.last_post_ts,
                "last_post_title": r.last_post_title, "last_post_author": r.last_post_author,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 帖子
    # ------------------------------------------------------------------
    async def get_thread(self, session: AsyncSession, tid: int) -> Optional[T66yThread]:
        return (await session.execute(
            select(T66yThread).where(T66yThread.tid == tid)
        )).scalar_one_or_none()

    async def thread_exists(self, session: AsyncSession, tid: int) -> bool:
        return (await session.execute(
            select(T66yThread.id).where(T66yThread.tid == tid).limit(1)
        )).scalar_one_or_none() is not None

    async def upsert_thread(
        self,
        session: AsyncSession,
        item: ThreadItem,
        detail: Optional[ThreadDetail] = None,
        *,
        image_status: Optional[Dict[str, str]] = None,
        task_id: Optional[int] = None,
    ) -> Tuple[int, bool]:
        """写入帖子。返回 (row_id, is_new)。已存在的帖子只更新统计字段。"""
        row = await self.get_thread(session, item.tid)
        is_new = row is None
        if row is None:
            row = T66yThread(tid=item.tid)
            session.add(row)

        row.board_fid = item.board_fid or row.board_fid
        row.board_name = item.board_name or row.board_name
        row.title = item.title or row.title
        row.source_url = item.url or row.source_url
        row.author = item.author or row.author
        row.publish_ts = item.publish_ts or row.publish_ts
        row.publish_time_text = item.publish_time_text or row.publish_time_text
        row.last_post_ts = item.last_post_ts or row.last_post_ts
        row.like_count = item.like_count if item.like_count else (row.like_count or 0)
        row.recommend_count = item.recommend_count or (row.recommend_count or 0)
        row.reply_count = item.reply_count if item.reply_count else (row.reply_count or 0)
        row.download_count = item.download_count
        row.is_digest = item.is_digest
        if task_id:
            row.crawl_task_id = task_id
        row.updated_at = datetime.now()

        if detail is not None:
            topic = detail.topic_post
            if topic is not None:
                row.content_text = topic.content_text
                row.content_html = topic.content_html
                row.author = topic.author or row.author
                row.publish_ts = topic.publish_ts or row.publish_ts
                row.publish_time_text = topic.publish_time_text or row.publish_time_text
                row.like_count = topic.like_count or row.like_count
            row.recommend_count = detail.recommend_count or row.recommend_count
            row.magnet_links = detail.magnet_links or []
            row.image_urls = detail.image_urls or []
            if image_status is not None:
                row.image_status = image_status
            elif not row.image_status:
                row.image_status = {u: IMG_PENDING for u in (detail.image_urls or [])}
            row.raw_json = detail.to_dict()

        await session.flush()
        return row.id, is_new

    async def save_comments(
        self,
        session: AsyncSession,
        tid: int,
        posts: Sequence[PostItem],
    ) -> int:
        """写入楼层（评论）。返回新增条数。

         * 主楼（is_topic）不写入评论表 —— 主楼正文归帖子主体，
            否则评论数会多一条，接口返回的评论列表里也会混进主楼。
        * 已存在的 pid 会被更新（自愈）：解析器修好之后重抓同一帖，
            之前写错的字段（如 is_topic、楼层号）能被纠正。
        """
        if not posts:
            return 0
        rows = (await session.execute(
            select(T66yComment).where(T66yComment.tid == tid)
        )).scalars().all()
        existing = {r.pid: r for r in rows}
        # 本批次已处理的 pid：列表分页有重叠，同一 pid 可能出现多次，
        # 不去重会撞 (tid, pid) 唯一索引。
        seen = set(existing.keys())
        added = 0
        for p in posts:
            if p.is_topic:
                # 主楼已存在的行：只纠正标记，不计入评论
                old = existing.get(p.pid)
                if old is not None and not old.is_topic:
                    old.is_topic = True
                continue
            old = existing.get(p.pid)
            if old is not None:
                old.floor = p.floor
                old.author = p.author
                old.content_text = p.content_text
                old.like_count = p.like_count
                old.publish_ts = p.publish_ts
                old.publish_time_text = p.publish_time_text
                continue
            if p.pid in seen:
                continue
            seen.add(p.pid)
            session.add(T66yComment(
                tid=tid,
                pid=p.pid,
                floor=p.floor,
                author=p.author,
                content_text=p.content_text,
                like_count=p.like_count,
                publish_ts=p.publish_ts,
                publish_time_text=p.publish_time_text,
                is_topic=False,
                source_url=f"read.php?tid={tid}",
            ))
            added += 1
        await session.flush()
        return added

    async def list_comments(self, session: AsyncSession, tid: int) -> List[Dict[str, Any]]:
        rows = (await session.execute(
            select(T66yComment).where(T66yComment.tid == tid).order_by(T66yComment.floor, T66yComment.id)
        )).scalars().all()
        return [
            {
                "pid": r.pid, "floor": r.floor, "author": r.author,
                "content_text": r.content_text, "like_count": r.like_count,
                "publish_ts": r.publish_ts, "publish_time_text": r.publish_time_text,
                "is_topic": r.is_topic,
            }
            for r in rows
        ]

    async def set_fetched_reply_count(self, session: AsyncSession, tid: int, count: int) -> None:
        """记录"实际抓到的评论数"，与站点声明的回复数对比可得完整率。"""
        await session.execute(
            update(T66yThread).where(T66yThread.tid == tid).values(fetched_reply_count=count)
        )

    # ------------------------------------------------------------------
    # 图片
    # ------------------------------------------------------------------
    async def save_images(
        self,
        session: AsyncSession,
        tid: int,
        pid: str,
        urls: Sequence[str],
    ) -> int:
        if not urls:
            return 0
        existing = set((await session.execute(
            select(T66yImage.url).where(T66yImage.tid == tid)
        )).scalars().all())
        added = 0
        for url in urls:
            if url in existing:
                continue
            session.add(T66yImage(tid=tid, pid=pid, url=url, status=IMG_PENDING))
            existing.add(url)
            added += 1
        await session.flush()
        return added

    async def update_image(
        self,
        session: AsyncSession,
        tid: int,
        url: str,
        *,
        status: str,
        local_path: Optional[str] = None,
        size_bytes: Optional[int] = None,
        checksum: Optional[str] = None,
        error: Optional[str] = None,
    ) -> None:
        await session.execute(
            update(T66yImage)
            .where(T66yImage.tid == tid, T66yImage.url == url)
            .values(
                status=status,
                local_path=local_path,
                size_bytes=size_bytes,
                checksum=checksum,
                error=(error or "")[:500] or None,
                updated_at=datetime.now(),
            )
        )

    async def list_images(self, session: AsyncSession, tid: int) -> List[Dict[str, Any]]:
        rows = (await session.execute(
            select(T66yImage).where(T66yImage.tid == tid).order_by(T66yImage.id)
        )).scalars().all()
        return [
            {
                "id": r.id, "url": r.url, "status": r.status, "local_path": r.local_path,
                "size_bytes": r.size_bytes, "error": r.error, "pid": r.pid,
            }
            for r in rows
        ]

    async def image_status_map(self, session: AsyncSession, tid: int) -> Dict[str, str]:
        """帖子已有图片的状态表（url -> status），用于断点续传时跳过已完成的。"""
        rows = (await session.execute(
            select(T66yImage.url, T66yImage.status).where(T66yImage.tid == tid)
        )).all()
        return {url: status for url, status in rows}

    async def set_thread_image_status(
        self, session: AsyncSession, tid: int, status_map: Dict[str, str]
    ) -> None:
        """把图片状态表写回帖子记录（供接口/导出直接读取）。"""
        await session.execute(
            update(T66yThread).where(T66yThread.tid == tid).values(image_status=status_map)
        )

    # ------------------------------------------------------------------
    # 断点
    # ------------------------------------------------------------------
    async def get_checkpoint(self, session: AsyncSession, board_fid: int) -> Optional[T66yCheckpoint]:
        return (await session.execute(
            select(T66yCheckpoint).where(T66yCheckpoint.board_fid == board_fid)
        )).scalar_one_or_none()

    async def update_checkpoint(
        self,
        session: AsyncSession,
        board_fid: int,
        *,
        board_name: str = "",
        publish_ts: int = 0,
        tid: int = 0,
        title: str = "",
        scan_last_post_ts: int = 0,
        scan_tid: int = 0,
        scan_page: int = 1,
        thread_delta: int = 0,
        comment_delta: int = 0,
        image_delta: int = 0,
        error: Optional[str] = None,
    ) -> None:
        row = await self.get_checkpoint(session, board_fid)
        if row is None:
            row = T66yCheckpoint(board_fid=board_fid)
            session.add(row)
        row.board_name = board_name or row.board_name
        if publish_ts:
            row.last_publish_ts = publish_ts
        if tid:
            row.last_tid = tid
            row.last_title = title or row.last_title
        if scan_last_post_ts:
            row.scan_last_post_ts = scan_last_post_ts
        if scan_tid:
            row.scan_tid = scan_tid
        row.scan_page = scan_page
        row.thread_count = (row.thread_count or 0) + thread_delta
        row.comment_count = (row.comment_count or 0) + comment_delta
        row.image_count = (row.image_count or 0) + image_delta
        row.last_run_at = datetime.now()
        row.last_error = (error or "")[:500] or None
        row.updated_at = datetime.now()
        await session.flush()

    async def list_checkpoints(self, session: AsyncSession) -> List[Dict[str, Any]]:
        rows = (await session.execute(
            select(T66yCheckpoint).order_by(T66yCheckpoint.board_fid)
        )).scalars().all()
        return [
            {
                "board_fid": r.board_fid, "board_name": r.board_name,
                "last_publish_ts": r.last_publish_ts, "last_tid": r.last_tid,
                "last_title": r.last_title, "scan_last_post_ts": r.scan_last_post_ts,
                "scan_tid": r.scan_tid, "scan_page": r.scan_page,
                "thread_count": r.thread_count, "comment_count": r.comment_count,
                "image_count": r.image_count, "last_run_at": r.last_run_at,
                "last_error": r.last_error,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    async def log_event(
        self,
        session: AsyncSession,
        level: str,
        event: str,
        message: str,
        *,
        reason: Optional[str] = None,
        board_fid: Optional[int] = None,
        tid: Optional[int] = None,
        url: Optional[str] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        session.add(T66yCrawlLog(
            level=level,
            event=event,
            message=(message or "")[:2000],
            reason=reason,
            board_fid=board_fid,
            tid=tid,
            url=url,
            context_json=context or {},
        ))
        await session.flush()

    async def list_logs(
        self,
        session: AsyncSession,
        *,
        level: Optional[str] = None,
        event: Optional[str] = None,
        board_fid: Optional[int] = None,
        limit: int = 200,
    ) -> List[Dict[str, Any]]:
        q = select(T66yCrawlLog).order_by(T66yCrawlLog.id.desc()).limit(max(1, min(limit, 1000)))
        if level:
            q = q.where(T66yCrawlLog.level == level)
        if event:
            q = q.where(T66yCrawlLog.event == event)
        if board_fid:
            q = q.where(T66yCrawlLog.board_fid == board_fid)
        rows = (await session.execute(q)).scalars().all()
        return [
            {
                "id": r.id, "level": r.level, "event": r.event, "message": r.message,
                "reason": r.reason, "board_fid": r.board_fid, "tid": r.tid,
                "url": r.url, "context": r.context_json, "created_at": r.created_at,
            }
            for r in rows
        ]

    async def log_counts(self, session: AsyncSession) -> Dict[str, int]:
        """按事件类型统计日志数量（失败 / 重复 / 跳过各多少条）。"""
        from sqlalchemy import func

        rows = (await session.execute(
            select(T66yCrawlLog.event, func.count(T66yCrawlLog.id))
            .group_by(T66yCrawlLog.event)
        )).all()
        return {event: cnt for event, cnt in rows}
