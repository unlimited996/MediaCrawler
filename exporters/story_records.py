# -*- coding: utf-8 -*-
"""把「勾选的 story」从 v2 库表读成导出中立结构。

为什么单独一层：PDF（exporters/pdf_exporter）和 CSV/JSON
（exporters/table_exporter）用的是**同一份数据**，区别只在最后一步排版。
以前这段查询写在 pdf_exporter.export_stories_pdf 里，加 CSV 导出时要么复制
一遍 SQL，要么让 PDF 模块去承担表格导出 —— 都不合适。

产出结构与 pdf_exporter.normalize() 的返回值保持一致，渲染层不需要再适配。
"""
from __future__ import annotations

from typing import Any, Dict, List, Tuple


async def collect_story_records(story_ids: List[int]) -> Tuple[List[Dict[str, Any]], List[str]]:
    """按 story ID 读取内容 + 评论 + 标签 + 媒体，返回 (records, titles)。

    记录顺序：每条 story 先内容行，紧跟它的评论行（与 PDF 渲染的分组假设一致）。
    查询为空时抛 ValueError，由接口层转成 400。
    """
    from sqlalchemy import select

    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from database.models_v2 import (
        Author, Comment, MediaAttachment, SourceSite, Story, StoryChapter, StoryTag, Tag,
    )

    # 延迟导入：pdf_exporter 顶层 import 本模块，这里不能在顶层反向 import 它
    from .pdf_exporter import _fmt_time, session_ctx

    if not story_ids:
        raise ValueError("没有勾选任何数据")

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        raise RuntimeError("配置库不可用")

    records: List[Dict[str, Any]] = []
    titles: List[str] = []

    async with session_ctx(engine) as session:
        for story_id in story_ids:
            story = (await session.execute(
                select(Story).where(Story.id == story_id))).scalar_one_or_none()
            if not story:
                continue

            chapters = (await session.execute(
                select(StoryChapter).where(StoryChapter.story_id == story_id)
                .order_by(StoryChapter.seq_no))).scalars().all()
            comments = (await session.execute(
                select(Comment).where(Comment.story_id == story_id)
                .order_by(Comment.depth, Comment.like_count.desc()))).scalars().all()
            tags = (await session.execute(
                select(Tag.name).join(StoryTag, StoryTag.tag_id == Tag.id)
                .where(StoryTag.story_id == story_id))).scalars().all()

            author_name = None
            author_avatar = None
            if story.author_id:
                author_name = (await session.execute(
                    select(Author.nickname).where(Author.id == story.author_id))).scalar()
                author_avatar = (await session.execute(
                    select(Author.avatar_url).where(Author.id == story.author_id))).scalar()

            platform_code = ""
            if story.primary_site_id:
                platform_code = (await session.execute(
                    select(SourceSite.code).where(SourceSite.id == story.primary_site_id))).scalar() or ""

            media_urls: List[str] = []
            if chapters:
                media = (await session.execute(
                    select(MediaAttachment).where(
                        MediaAttachment.target_type == "chapter",
                        MediaAttachment.target_id.in_([c.id for c in chapters]),
                    ).order_by(MediaAttachment.sort_order))).scalars().all()
                media_urls = [m.source_url for m in media]

            main = chapters[0] if chapters else None
            titles.append(story.title)
            records.append({
                "kind": "content",
                "story_id": story.id,
                "platform": platform_code,
                "title": story.title,
                "body": (main.content_text if main else None) or story.summary or "",
                "author": author_name or "匿名",
                "author_avatar": author_avatar or "",
                # 必须走 _fmt_time：库里是毫秒时间戳，直接渲染会输出一串数字
                "time": _fmt_time(story.first_publish_ts or (main.publish_ts if main else None)),
                "liked": story.like_count,
                "comment": story.comment_count,
                "collected": main.collect_count if main else None,
                "shared": main.share_count if main else None,
                "tags": list(tags),
                "images": media_urls,
                "url": main.source_url if main else None,
            })

            author_ids = {c.author_id for c in comments if c.author_id}
            names: Dict[int, str] = {}
            avatars: Dict[int, str] = {}
            if author_ids:
                rows = (await session.execute(
                    select(Author.id, Author.nickname, Author.avatar_url)
                    .where(Author.id.in_(author_ids)))).all()
                names = {r[0]: r[1] for r in rows}
                avatars = {r[0]: r[2] for r in rows if r[2]}

            for c in comments:
                records.append({
                    "kind": "comment",
                    "story_id": story.id,
                    "platform": platform_code,
                    "id": str(c.id),
                    "author": names.get(c.author_id) or "匿名",
                    "author_avatar": avatars.get(c.author_id) or "",
                    "text": c.content_text,
                    "time": _fmt_time(c.publish_ts),
                    "like": c.like_count,
                    "is_sub": bool(c.parent_id),
                    "root_id": str(c.root_id) if c.root_id else "",
                })

    if not records:
        raise ValueError("勾选的数据不存在或已删除")

    return records, titles
