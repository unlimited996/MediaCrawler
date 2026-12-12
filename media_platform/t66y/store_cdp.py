# -*- coding: utf-8 -*-
"""CDP 抓取结果的落库与查询。

去重规则：`(category_fid, item_key)` 唯一。
  * 第一次抓到 → INSERT
  * 再次抓到 → UPDATE（刷新内容与抓取时间），并把重复次数记到
    `hit_count`，前端可以看到"这条被重复抓到过几次"。
"""
from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from typing import Any, AsyncIterator, Dict, List, Optional, Sequence, Tuple

from sqlalchemy import Text, cast, func, or_, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from database.models_t66y_cdp import (
    T66yCdpCategory, T66yCdpItem, T66yCdpItemDeleted,
)

from .field import Board


def _engine():
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine

    return get_async_engine(resolve_config_db_type())


#: 排序键别名 → 规范键。
#:
#: ⚠️ 前后端的排序值必须对得上：前端下拉框给的是 `publish`，
#:    后端原来只认 `published` —— 不一致会让「按发布时间」静默变成
#:    「按抓取时间」，页面顺序完全错乱且没有任何报错。
#: 这里把常见写法统一收敛，未知值返回 ""（由调用方兜底为发帖时间倒序）。
_SORT_ALIASES = {
    "publish": "published",
    "published": "published",
    "publish_time": "published",
    "published_at": "published",
    "newest": "published",
    "time": "published",
    "crawled": "crawled",
    "crawl": "crawled",
    "crawled_at": "crawled",
    "latest": "crawled",
    "crawled_asc": "crawled_asc",
    "oldest": "crawled_asc",
    "reply": "reply",
    "replies": "reply",
    "reply_count": "reply",
    "like": "like",
    "likes": "like",
    "like_count": "like",
}


def _normalize_sort(sort: Optional[str]) -> str:
    """把前端传来的排序值归一化成后端规范键。"""
    return _SORT_ALIASES.get((sort or "").strip().lower(), "")


class T66yCdpStore:
    """CDP 抓取结果仓库。"""

    def __init__(self) -> None:
        self.engine = _engine()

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
    # 分类
    # ------------------------------------------------------------------
    async def upsert_category(
        self,
        session: AsyncSession,
        board: Board,
        *,
        sort_order: int = 0,
        cate_id: int = 0,
        cate_name: str = "",
    ) -> None:
        """写入/更新一个分类。

        分组字段要**无条件覆盖**： cate_id=0 表示「该板块不在任何首页栏目里」，
        是有效取值；若按 `cate_id or row.cate_id` 判空，板块从某个栏目移走后
        会永远保留旧分组（实测踩过：只有本轮抓到的板块带 cate，其余全是 0）。
        """
        row = (await session.execute(
            select(T66yCdpCategory).where(T66yCdpCategory.fid == board.fid)
        )).scalar_one_or_none()
        if row is None:
            row = T66yCdpCategory(fid=board.fid)
            session.add(row)
        row.name = board.name or row.name
        row.description = board.description or row.description
        row.url = board.url or row.url
        row.thread_count = board.thread_count or row.thread_count
        row.post_count = board.post_count or row.post_count
        row.today_count = board.today_count or row.today_count
        row.sort_order = sort_order
        row.cate_id = int(cate_id or 0)
        row.cate_name = cate_name or ""
        row.last_crawled_at = datetime.now()
        row.updated_at = datetime.now()
        await session.flush()

    async def list_categories(self, session: AsyncSession) -> List[Dict[str, Any]]:
        """分类列表 + 每个分类下的条目数（用于前端分组）。"""
        rows = (await session.execute(
            select(T66yCdpCategory).order_by(
                T66yCdpCategory.sort_order, T66yCdpCategory.fid
            )
        )).scalars().all()
        counts = (await session.execute(
            select(T66yCdpItem.category_fid, func.count(T66yCdpItem.id))
            .group_by(T66yCdpItem.category_fid)
        )).all()
        count_map = {int(fid): cnt for fid, cnt in counts}
        return [
            {
                "fid": r.fid,
                "name": r.name or f"分类 {r.fid}",
                "description": r.description or "",
                "url": r.url or "",
                "thread_count": r.thread_count or 0,
                "post_count": r.post_count or 0,
                "today_count": r.today_count or 0,
                "sort_order": r.sort_order or 0,
                "cate_id": r.cate_id or 0,
                "cate_name": r.cate_name or "",
                "item_count": count_map.get(r.fid, 0),
                "last_crawled_at": r.last_crawled_at.isoformat() if r.last_crawled_at else None,
            }
            for r in rows
        ]

    # ------------------------------------------------------------------
    # 翻页断点（全量抓取必备）
    # ------------------------------------------------------------------
    async def get_page_cursor(self, session: AsyncSession, fid: int) -> Dict[str, Any]:
        """取某板块的翻页断点。

        返回 {"last_page": 已抓到的最大页码, "list_complete": 是否已翻完}
        """
        row = (await session.execute(
            select(T66yCdpCategory).where(T66yCdpCategory.fid == fid)
        )).scalar_one_or_none()
        if row is None:
            return {"last_page": 0, "list_complete": False}
        return {
            "last_page": int(row.last_page or 0),
            "list_complete": bool(row.list_complete),
        }

    async def set_page_cursor(
        self,
        session: AsyncSession,
        fid: int,
        *,
        last_page: int,
        list_complete: bool = False,
    ) -> None:
        """更新翻页断点。"""
        row = (await session.execute(
            select(T66yCdpCategory).where(T66yCdpCategory.fid == fid)
        )).scalar_one_or_none()
        if row is None:
            return
        row.last_page = int(last_page)
        row.list_complete = bool(list_complete)
        await session.flush()

    async def list_cursors(self, session: AsyncSession) -> Dict[int, Dict[str, Any]]:
        """所有板块的断点（用于跑批前的范围预估与恢复决策）。"""
        rows = (await session.execute(
            select(T66yCdpCategory.fid, T66yCdpCategory.last_page,
                   T66yCdpCategory.list_complete)
        )).all()
        return {
            int(fid): {"last_page": int(lp or 0), "list_complete": bool(lc)}
            for fid, lp, lc in rows
        }

    # ------------------------------------------------------------------
    # 删除黑名单（删除后不再抓取）
    # ------------------------------------------------------------------
    async def is_deleted(self, session: AsyncSession, item_key: str) -> bool:
        """该帖子是否已被用户删除（黑名单命中）。"""
        row = (await session.execute(
            select(T66yCdpItemDeleted.id).where(
                T66yCdpItemDeleted.item_key == str(item_key)
            )
        )).first()
        return row is not None

    async def deleted_keys(self, session: AsyncSession) -> set:
        """全部已删除的帖子标识（抓取时批量过滤，避免逐条查库）。"""
        rows = (await session.execute(
            select(T66yCdpItemDeleted.item_key)
        )).scalars().all()
        return {str(r) for r in rows}

    async def delete_item(
        self,
        session: AsyncSession,
        item_id: int,
    ) -> Dict[str, Any]:
        """删除一条帖子：删条目 + 记黑名单（后续抓取跳过）。"""
        row = (await session.execute(
            select(T66yCdpItem).where(T66yCdpItem.id == item_id)
        )).scalar_one_or_none()
        if row is None:
            return {"deleted": False, "reason": "not_found"}

        item_key = row.item_key
        title = row.title or ""
        source_url = row.source_url or ""
        category_fid = row.category_fid

        await session.delete(row)

        # 记黑名单（幂等：已存在则只更新标题/URL）
        marker = (await session.execute(
            select(T66yCdpItemDeleted).where(
                T66yCdpItemDeleted.item_key == item_key
            )
        )).scalar_one_or_none()
        if marker is None:
            marker = T66yCdpItemDeleted(item_key=item_key)
            session.add(marker)
        marker.category_fid = category_fid
        marker.title = title
        marker.source_url = source_url
        marker.deleted_at = datetime.now()
        await session.flush()
        return {"deleted": True, "item_key": item_key, "title": title}

    async def list_deleted(self, session: AsyncSession) -> List[Dict[str, Any]]:
        """已删除帖子列表（供前端展示与恢复）。"""
        rows = (await session.execute(
            select(T66yCdpItemDeleted).order_by(T66yCdpItemDeleted.deleted_at.desc())
        )).scalars().all()
        return [
            {
                "item_key": r.item_key,
                "category_fid": r.category_fid,
                "title": r.title or "",
                "source_url": r.source_url or "",
                "deleted_at": r.deleted_at.isoformat() if r.deleted_at else None,
            }
            for r in rows
        ]

    async def restore_item(self, session: AsyncSession, item_key: str) -> bool:
        """从黑名单恢复（恢复后重新抓取会被收录）。"""
        marker = (await session.execute(
            select(T66yCdpItemDeleted).where(
                T66yCdpItemDeleted.item_key == str(item_key)
            )
        )).scalar_one_or_none()
        if marker is None:
            return False
        await session.delete(marker)
        await session.flush()
        return True

    # ------------------------------------------------------------------
    # 条目
    # ------------------------------------------------------------------
    async def upsert_item(
        self,
        session: AsyncSession,
        *,
        item_key: str,
        category_fid: int,
        category_name: str = "",
        cate_id: int = 0,
        cate_name: str = "",
        title: str = "",
        content_text: str = "",
        content_html: str = "",
        summary: str = "",
        author: str = "",
        tags: Optional[Sequence[str]] = None,
        reply_count: int = 0,
        like_count: int = 0,
        image_urls: Optional[Sequence[str]] = None,
        video_urls: Optional[Sequence[str]] = None,
        source_url: str = "",
        board_url: str = "",
        source_site: str = "",
        published_ts: int = 0,
        crawled_at: Optional[datetime] = None,
        raw_json: Optional[Dict[str, Any]] = None,
    ) -> bool:
        """写入一条结果（去重）。返回 True=新增，False=已存在并更新。"""
        row = (await session.execute(
            select(T66yCdpItem).where(
                T66yCdpItem.category_fid == category_fid,
                T66yCdpItem.item_key == item_key,
            )
        )).scalar_one_or_none()
        is_new = row is None
        if row is None:
            row = T66yCdpItem(
                category_fid=category_fid,
                item_key=item_key,
                first_seen_at=crawled_at or datetime.now(),
            )
            session.add(row)

        row.category_name = category_name or row.category_name
        row.cate_id = cate_id or row.cate_id or 0
        row.cate_name = cate_name or row.cate_name or ""
        row.title = title or row.title
        row.content_text = content_text or row.content_text
        row.content_html = content_html or row.content_html
        row.summary = summary or row.summary
        row.author = author or row.author
        if tags:
            row.tags = list(tags)
        row.reply_count = reply_count or row.reply_count
        row.like_count = like_count or row.like_count
        if image_urls:
            row.image_urls = list(image_urls)
        # 视频直链：只在**解析到**时覆盖（详情页没抓到视频不应把已有记录抹掉）
        if video_urls:
            row.video_urls = list(video_urls)
        row.source_url = source_url or row.source_url
        row.board_url = board_url or row.board_url
        row.source_site = source_site or row.source_site
        if published_ts:
            row.published_ts = published_ts
            row.published_at = datetime.fromtimestamp(published_ts)
        row.crawled_at = crawled_at or datetime.now()
        # 只在**有值**时更新 raw_json：
        #   * 传 None 时若无条件赋值，SQLAlchemy 的 JSON 列会写成 JSON `null`
        #     （字符串 "null"），不是 SQL NULL —— 于是
        #     `where raw_json is not null` 会把 12 万条空行全匹配上，
        #     统计「有多少条磁力」彻底失真（实测过）；
        #   * 磁力只会新增不会消失，重抓没拿到磁力时更不该覆盖掉旧的。
        if raw_json:
            row.raw_json = raw_json
        row.updated_at = datetime.now()
        await session.flush()
        return is_new

    async def known_complete_keys(
        self, session: AsyncSession, fid: int, item_keys: Sequence[str],
    ) -> set:
        """返回这批 item_key 里「已完整入库」的集合。

        「完整」= 有正文 且 详情已扫过（raw_json.detail_scanned 非空）。
        增量模式用它跳过详情页；缺任一条件（空正文 / 没扫磁力）都必须重抓，
        否则「正文或磁力为空的旧帖」永远不会被补上。
        """
        keys = [str(k) for k in item_keys if str(k)]
        if not keys:
            return set()
        rows = (await session.execute(
            select(T66yCdpItem.item_key).where(
                T66yCdpItem.category_fid == fid,
                T66yCdpItem.item_key.in_(keys),
                T66yCdpItem.content_text.isnot(None),
                T66yCdpItem.content_text != "",
                T66yCdpItem.raw_json["detail_scanned"].as_string().isnot(None),
            )
        )).scalars().all()
        return {str(x) for x in rows}

    async def known_existing_keys(
        self, session: AsyncSession, fid: int, item_keys: Sequence[str],
    ) -> set:
        """返回这批 item_key 里「库中已存在」的集合（**不要求正文完整**）。

        与 known_complete_keys 的区别：
          * known_complete_keys：有正文 + 详情已扫过 → 跳过详情页不重抓；
          * 本方法：**只要这一行在库里就算命中**。

        用途：增量模式的**板块结束判据** ——「某一页中出现已抓取过的
        数据 → 视为该板块已抓完，立即停止」。
        判重要宽松（存在即命中）：若用「完整入库」判，「有行但正文空」的
        条目会让判据失效 —— 那些条目永远命中不了，板块就停不下来。
        """
        keys = [str(k) for k in item_keys if str(k)]
        if not keys:
            return set()
        rows = (await session.execute(
            select(T66yCdpItem.item_key).where(
                T66yCdpItem.category_fid == fid,
                T66yCdpItem.item_key.in_(keys),
            )
        )).scalars().all()
        return {str(x) for x in rows}

    async def pending_content_items(
        self,
        session: AsyncSession,
        *,
        limit: int = 200,
        newest_first: bool = True,
        category_fids: Optional[Sequence[int]] = None,
        exclude_keys: Optional[Sequence[str]] = None,
    ) -> List[Dict[str, Any]]:
        """取**还没抓完详情**的帖子（详情层补采用）。

        判据（两条都算「没抓完」）：
          ① `content_text` 为空 —— 详情页还没抓过；
          ② 缺磁力标记 —— `raw_json.detail_scanned` 不存在。
             详情抓过时会写 `detail_scanned=true`，表示「这个帖子**确认**没有磁力」
             （讨论帖、无码区的日常帖），不必反复重抓；
             没有这个标记的（raw_json 为空、或缺这个键）一律重抓 ——
             这样才能把「之前解析漏了 rmdown 形态磁力」的帖子捞回来
             （2026-12-05 实测：漏解析导致一批帖子明明有磁力却显示为空）。

        天然幂等：抓完并写上标记后，这行就不再被选中，
        所以中断后重跑自动从断点继续，不用额外的进度表。

        ``newest_first=True`` 时按发帖时间倒序（先补近期高价值内容）。
        """
        cond = or_(
            # ① 详情还没抓（正文为空）
            T66yCdpItem.content_text.is_(None),
            T66yCdpItem.content_text == "",
            # ② 磁力还没拿到 —— 但要区分「确认无磁力」与「没抓到磁力」：
            #    详情抓过时会写 raw_json.detail_scanned=true，
            #    那种是**确认没有磁力**（如讨论帖），不必再抓；
            #    没有这个标记的（含 raw_json 为空/缺键）一律重抓。
            #    ⚠️ 用 SQLAlchemy 的 JSON 索引表达式，PG 生成 `->>`、
            #       SQLite 生成 `json_extract()`，两边都能跑。
            T66yCdpItem.raw_json.is_(None),
            T66yCdpItem.raw_json["detail_scanned"].as_string().is_(None),
        )
        if category_fids:
            cond = cond & T66yCdpItem.category_fid.in_(list(category_fids))
        # 排除本进程里已经确认「抓不动」的条目（详情页解析不出正文等）。
        # 不排除的话：失败条目仍留在待补采集合里，下一轮又被立刻选中 →
        # 同一个坏条目反复重试，把整批堵死（实测 tid=7534693 连续两轮
        # 各卡 3 分钟，整轮 180 条里只推进了它前面那点）。
        if exclude_keys:
            keys = [str(k) for k in exclude_keys if str(k)]
            if keys:
                cond = cond & T66yCdpItem.item_key.notin_(keys)
        # 排序：**没抓过正文的优先**，其次按发帖时间倒序（先补近期）。
        # 为什么分两档：待补采集合里混着两类 ——
        #   ① 详情从没抓过（content_text 为空）→ 必须抓，覆盖面靠它；
        #   ② 抓过但缺 detail_scanned 标记（旧数据，磁力可能漏解析）→ 重抓补磁力。
        # 两者按同一时间序排会让「已抓过的」把新帖子挤后面，覆盖速度腰斩。
        no_content_first = (T66yCdpItem.content_text.is_(None)).desc()
        order = (
            no_content_first,
            T66yCdpItem.published_ts.desc()
            if newest_first else T66yCdpItem.published_ts.asc(),
        )
        rows = (await session.execute(
            select(
                T66yCdpItem.item_key,
                T66yCdpItem.category_fid,
                T66yCdpItem.category_name,
                T66yCdpItem.cate_id,
                T66yCdpItem.cate_name,
                T66yCdpItem.title,
                T66yCdpItem.author,
                T66yCdpItem.source_url,
                T66yCdpItem.board_url,
                T66yCdpItem.reply_count,
                T66yCdpItem.like_count,
                T66yCdpItem.published_ts,
            ).where(cond).order_by(*order).limit(limit)
        )).all()
        return [
            {
                "item_key": r[0],
                "category_fid": r[1],
                "category_name": r[2] or "",
                "cate_id": r[3] or 0,
                "cate_name": r[4] or "",
                "title": r[5] or "",
                "author": r[6] or "",
                "source_url": r[7] or "",
                "board_url": r[8] or "",
                "reply_count": r[9] or 0,
                "like_count": r[10] or 0,
                "published_ts": r[11] or 0,
            }
            for r in rows
        ]

    async def query_items(
        self,
        session: AsyncSession,
        *,
        category_fid: Optional[int] = None,
        cate_id: Optional[int] = None,
        keyword: str = "",
        author: str = "",
        tags: Optional[Sequence[str]] = None,
        tag_match: str = "any",
        start_time: Optional[datetime] = None,
        end_time: Optional[datetime] = None,
        sort: str = "published",
        page: int = 1,
        size: int = 20,
    ) -> Tuple[int, List[Dict[str, Any]]]:
        """分页查询条目。返回 (总数, 列表)。

        查询维度与小红书「数据浏览」保持一致：
          * 关键词（标题/正文/摘要）
          * 发贴人（author 模糊匹配）
          * 标签（tags，any=任一命中 / all=同时满足）
          * 时间范围（按**发帖时间** published_at 默认；sort=crawled 时才按抓取时间）
          * 分组（cate_id，首页栏目）/ 分类（category_fid，板块）

        ⚠️ 排序键口径（前端下拉框的值与后端必须一致）：
          前端传 `publish`（按发布时间）/ `crawled`（按抓取时间）/
          `reply`（按回复数）/ `like`（按点赞数），
          而后端原来只认 `published` —— **前端传 publish 时会落进 else 分支，
          按 crawled_at（抓取时间）排序**，页面第一页显示的是「最近抓到的」，
          而不是「最新发布的」，两者完全不是一回事。
          现在把别名统一收敛到一组规范键，并在末尾**兜底为发帖时间倒序**
          （而不是落进抓取时间），保证「第一页最新、依次到最旧」。
        """
        q = select(T66yCdpItem)
        count_q = select(func.count(T66yCdpItem.id))
        if category_fid:
            q = q.where(T66yCdpItem.category_fid == category_fid)
            count_q = count_q.where(T66yCdpItem.category_fid == category_fid)
        if cate_id:
            q = q.where(T66yCdpItem.cate_id == cate_id)
            count_q = count_q.where(T66yCdpItem.cate_id == cate_id)
        if keyword:
            like = f"%{keyword}%"
            cond = (
                T66yCdpItem.title.like(like)
                | T66yCdpItem.content_text.like(like)
                | T66yCdpItem.summary.like(like)
            )
            q = q.where(cond)
            count_q = count_q.where(cond)
        if author:
            q = q.where(T66yCdpItem.author.like(f"%{author}%"))
            count_q = count_q.where(T66yCdpItem.author.like(f"%{author}%"))
        # 标签过滤放在 Python 侧做（见下方说明），这里不拼 SQL 条件
        # 时间范围默认按发帖时间（与小红书一致）
        sort_key = _normalize_sort(sort)
        time_col = (T66yCdpItem.crawled_at if sort_key == "crawled"
                    else T66yCdpItem.published_at)
        if start_time:
            q = q.where(time_col >= start_time)
            count_q = count_q.where(time_col >= start_time)
        if end_time:
            q = q.where(time_col <= end_time)
            count_q = count_q.where(time_col <= end_time)

        if sort_key == "published":
            # published_ts 是**秒级时间戳**（与站点一致，不受时区/精度影响），
            # 比 published_at（本地时区 naive datetime）更适合做稳定排序；
            # id.desc() 作为次级键，保证同一秒内的条目顺序**稳定**
            # （否则分页时同一条可能同时出现在第 1、2 页）。
            #
            # ⚠️ nullslast() 不可省：列表层抓到的条目还没回填详情，
            # published_ts 是 NULL（实测 PG 里 11 条）。PG/SQLite 的 DESC 默认
            # 把 NULL 排在**最前**，那些没有发帖时间的条目会顶掉真正的最新帖，
            # 让「第一页展示最新帖子」直接失效。NULLS LAST 把它们沉到末尾。
            order = (
                T66yCdpItem.published_ts.desc().nullslast(),
                T66yCdpItem.id.desc(),
            )
        elif sort_key == "crawled_asc":
            order = (T66yCdpItem.crawled_at.asc(), T66yCdpItem.id.asc())
        elif sort_key == "reply":
            order = (T66yCdpItem.reply_count.desc(), T66yCdpItem.id.desc())
        elif sort_key == "like":
            order = (T66yCdpItem.like_count.desc(), T66yCdpItem.id.desc())
        elif sort_key == "crawled":
            order = (T66yCdpItem.crawled_at.desc(), T66yCdpItem.id.desc())
        else:
            # 兜底：未知排序键 → **发帖时间倒序**（而不是抓取时间）。
            # 「第一页最新帖、依次到最旧」是列表页的基本预期，
            # 不能因为传了个没见过的 sort 值就悄悄换成抓取时间。
            order = (
                T66yCdpItem.published_ts.desc().nullslast(),
                T66yCdpItem.id.desc(),
            )

        if tags:
            # 标签过滤在 Python 侧做。
            # 为什么不用 SQL：tags 是 JSON 列，SQLite 的 cast(JSON AS TEXT)
            # 返回 NULL（实测），JSON.contains() 的语义在 SQLite 是「包含子集」
            # 而 PG 是「包含元素」，跨库会分叉。标签维度数据量小，
            # 在应用层过滤最稳，且 any/all 语义完全可控。
            need = set(tags)
            all_rows = (await session.execute(q.order_by(*order))).scalars().all()
            matched = []
            for r in all_rows:
                have = set(r.tags or [])
                hit = (need <= have) if tag_match == "all" else bool(need & have)
                if hit:
                    matched.append(r)
            total = len(matched)
            page_rows = matched[(page - 1) * size: page * size]
            s3_map = await self._s3_object_map(
                session, [str(r.item_key) for r in page_rows]
            )
            video_map = await self._video_asset_map(
                session, [str(r.item_key) for r in page_rows]
            )
            return total, [
                self._item_dict(r, s3_map.get(str(r.item_key)),
                                video_map.get(str(r.item_key)))
                for r in page_rows
            ]

        total = (await session.execute(count_q)).scalar_one()
        rows = (await session.execute(
            q.order_by(*order).offset(max(0, (page - 1) * size)).limit(size)
        )).scalars().all()
        s3_map = await self._s3_object_map(
            session, [str(r.item_key) for r in rows]
        )
        video_map = await self._video_asset_map(
            session, [str(r.item_key) for r in rows]
        )
        return total, [
            self._item_dict(r, s3_map.get(str(r.item_key)),
                            video_map.get(str(r.item_key)))
            for r in rows
        ]

    async def group_by_category(
        self, session: AsyncSession
    ) -> List[Dict[str, Any]]:
        """按分类聚合（前端分组展示用）。"""
        cats = await self.list_categories(session)
        by_fid = {c["fid"]: c for c in cats}
        rows = (await session.execute(
            select(
                T66yCdpItem.category_fid,
                func.count(T66yCdpItem.id),
                func.max(T66yCdpItem.crawled_at),
            ).group_by(T66yCdpItem.category_fid)
        )).all()
        agg = {int(fid): (cnt, last) for fid, cnt, last in rows}
        groups = []
        for c in cats:
            cnt, last = agg.get(c["fid"], (0, None))
            groups.append({
                **c,
                "item_count": cnt,
                "last_crawled_at": (
                    last.isoformat() if last else c.get("last_crawled_at")
                ),
            })
        # 有条目但分类行缺失的（分类被删/过滤过）也补上，避免数据"消失"
        for fid, (cnt, last) in agg.items():
            if fid not in by_fid:
                groups.append({
                    "fid": fid, "name": f"分类 {fid}", "description": "",
                    "url": "", "thread_count": 0, "post_count": 0,
                    "today_count": 0, "sort_order": 9999, "item_count": cnt,
                    "last_crawled_at": last.isoformat() if last else None,
                })
        return groups

    async def group_by_cate(
        self, session: AsyncSession
    ) -> List[Dict[str, Any]]:
        """按**首页栏目分组**（cateid）聚合。

        对应站点原版首页的结构：
            cateid=1 「BT電影下載」  → 板块 2,15,4,5,25,26,28,21,22,27,10
            cateid=6 「草榴休閑區」  → 板块 7,8,16,20,9
        每个分组下带板块清单（用于分组内二级筛选）与条目数。
        """
        cats = await self.list_categories(session)
        # 分组 → 板块列表
        cate_map: Dict[int, Dict[str, Any]] = {}
        for c in cats:
            cid = int(c.get("cate_id") or 0)
            g = cate_map.setdefault(cid, {
                "cate_id": cid,
                "name": c.get("cate_name") or (c["name"] if cid == 0 else f"分组 {cid}"),
                "boards": [],
                "item_count": 0,
                "last_crawled_at": None,
            })
            g["boards"].append({
                "fid": c["fid"], "name": c["name"], "item_count": c["item_count"],
            })
        # 分组条目数（按 cate_id 聚合）
        rows = (await session.execute(
            select(
                T66yCdpItem.cate_id,
                func.count(T66yCdpItem.id),
                func.max(T66yCdpItem.crawled_at),
            ).group_by(T66yCdpItem.cate_id)
        )).all()
        for cid, cnt, last in rows:
            g = cate_map.setdefault(int(cid or 0), {
                "cate_id": int(cid or 0),
                "name": f"分组 {cid}" if cid else "未分组",
                "boards": [], "item_count": 0, "last_crawled_at": None,
            })
            g["item_count"] = int(cnt)
            g["last_crawled_at"] = last.isoformat() if last else None
        # 排序：有分组的在前（按最小板块序号），未分组垫底
        order = {c["fid"]: c["sort_order"] for c in cats}
        result = []
        for cid, g in cate_map.items():
            g["boards"].sort(key=lambda b: order.get(b["fid"], 9999))
            g["board_count"] = len(g["boards"])
            result.append(g)
        result.sort(key=lambda g: (
            min((order.get(b["fid"], 9999) for b in g["boards"]), default=9999),
            g["cate_id"],
        ))
        return result

    async def get_item(self, session: AsyncSession, item_id: int) -> Optional[Dict[str, Any]]:
        row = (await session.execute(
            select(T66yCdpItem).where(T66yCdpItem.id == item_id)
        )).scalar_one_or_none()
        if row is None:
            return None
        # 图片的 S3 地址走标准链路（media_attachment → media_backup）
        s3_map = await self._s3_object_map(session, [str(row.item_key)])
        # 视频转储状态走 video_asset（与小红书同一张表、同一套批处理）
        video_map = await self._video_asset_map(session, [str(row.item_key)])
        data = self._item_dict(row, s3_map.get(str(row.item_key)),
                               video_map.get(str(row.item_key)))
        # 详情页要「视频在原位置显示」：按正文顺序切块（文本 / 图片 / 视频）。
        # 只在详情接口算，列表接口不算 —— 一页 20 条正文各解析一次没必要。
        try:
            from .parser import reconcile_blocks, split_blocks

            meta = row.raw_json if isinstance(row.raw_json, dict) else {}
            dead = meta.get("video_dead") or []
            data["content_blocks"] = split_blocks(
                row.content_html or "", row.source_url or "", drop_videos=dead)
            # 一致性兜底：链接在 video_urls 里、但正文 HTML 里没有对应标签
            # （例如直链只出现在 onclick 属性里）→ 补一个视频块，
            # 避免"备份列表有、帖子里没有"。
            data["content_blocks"] = reconcile_blocks(
                data["content_blocks"], data.get("video_urls") or [], dead)
        except Exception as e:  # noqa: BLE001
            # 切块失败不能拖垮详情接口，但要留痕（此前被静默吞掉过）
            try:
                from tools import utils

                utils.logger.warning("[t66y] 正文切块失败 id=%s：%s", item_id, e)
            except Exception:
                pass
            data["content_blocks"] = []
        return data

    @staticmethod
    async def _video_asset_map(
        session: AsyncSession, keys: Sequence[str],
    ) -> Dict[str, List[Dict[str, Any]]]:
        """按 item_key 取视频转储记录（platform=t66y）。

        与图片的 media_backup 分开：视频复用 `video_asset`（xhs 那条链路），
        一张表管全部平台，批处理/重试/终止都不用为草榴再写一套。
        """
        from database.models_v2 import VideoAsset

        keys = [str(k) for k in keys if k]
        if not keys:
            return {}
        rows = (await session.execute(
            select(VideoAsset).where(
                VideoAsset.platform == "t66y",
                VideoAsset.content_id.in_(keys),
            ).order_by(VideoAsset.id)
        )).scalars().all()
        out: Dict[str, List[Dict[str, Any]]] = {}
        for v in rows:
            out.setdefault(str(v.content_id), []).append({
                "id": v.id,
                "source_url": v.source_url,
                "status": v.status,
                "bucket": v.bucket,
                "object_key": v.object_key,
                "mime_type": v.mime_type,
                "original_size_bytes": v.original_size_bytes,
                "stored_size_bytes": v.stored_size_bytes,
                "duration_sec": float(v.duration_sec) if v.duration_sec else None,
                "codec_v": v.codec_v,
                "codec_a": v.codec_a,
                "last_error": v.last_error,
                "uploaded_at": v.uploaded_at.isoformat() if v.uploaded_at else None,
            })
        return out

    async def count_items(self, session: AsyncSession) -> Dict[str, int]:
        total = (await session.execute(
            select(func.count(T66yCdpItem.id))
        )).scalar_one()
        cats = (await session.execute(
            select(func.count(T66yCdpCategory.id))
        )).scalar_one()
        latest = (await session.execute(
            select(func.max(T66yCdpItem.crawled_at))
        )).scalar_one()
        return {
            "items": int(total or 0),
            "categories": int(cats or 0),
            "last_crawled_at": latest.isoformat() if latest else None,
        }

    @staticmethod
    async def _s3_object_map(
        session: AsyncSession, item_keys: Sequence[str]
    ) -> Dict[str, Dict[str, str]]:
        """查这批帖子的图片在 S3 里的对象键：{item_key: {原站URL: object_key}}。

        ⚠️ 走的是**与其它平台完全一致的标准链路**（照抄 xhs 的做法）：
            media_attachment(target_type='t66y', target_id=item_key, source_url)
              → media_backup(media_id, object_key, status='uploaded')
        而不是 t66y 自己那套「把映射表塞进 raw_json.s3_images」的旁路 ——
        旁路要靠额外的回写脚本同步，一旦漏跑就展示不出 S3 地址
        （实测 114,340 个有图帖子里只有 7,532 个有 s3_images 映射）。

        返回 {item_key: {source_url: object_key}}。
        """
        if not item_keys:
            return {}
        from sqlalchemy import select

        from database.models_v2 import MediaAttachment, MediaBackup

        # ⚠️ media_attachment.target_id 是 **BigInteger**，而
        #    t66y_cdp_item.item_key 是 **字符串**（站点的 tid）——
        #    直接用字符串 IN 会报 `operator does not exist: bigint = character varying`。
        #    这里统一转成 int 再查；非数字的 item_key 直接跳过。
        keys: List[int] = []
        for k in item_keys:
            try:
                keys.append(int(str(k)))
            except (TypeError, ValueError):
                continue
        if not keys:
            return {}
        rows = (await session.execute(
            select(
                MediaAttachment.target_id,
                MediaAttachment.source_url,
                MediaBackup.object_key,
            )
            .join(MediaBackup, MediaBackup.media_id == MediaAttachment.id)
            .where(
                MediaAttachment.target_type == "t66y",
                MediaAttachment.target_id.in_(keys),
                MediaBackup.status == "uploaded",
                MediaBackup.object_key.is_not(None),
            )
        )).all()
        out: Dict[str, Dict[str, str]] = {}
        for target_id, source_url, object_key in rows:
            if not source_url or not object_key:
                continue
            out.setdefault(str(target_id), {})[source_url] = object_key
        return out

    @staticmethod
    def _item_dict(r: T66yCdpItem,
                   s3_map: Optional[Dict[str, str]] = None,
                   video_assets: Optional[List[Dict[str, Any]]] = None) -> Dict[str, Any]:
        # 图片：**优先用 S3 备份地址，原站 CDN 地址仅作为备用**。
        #
        # ⚠️ 为什么要拆成几个字段（而不是像以前那样把 S3 地址直接顶替进
        #    image_urls）：
        #   以前 `image_urls = [s3_map.get(u) or u for u in image_urls]` ——
        #   S3 地址和原地址混在**同一个数组**里，前端无从判断某张图到底
        #   是 S3 的还是原站的，也就无法「优先 S3、失败回落原地址」。
        #   现在拆成：
        #     image_urls        —— **展示用**（S3 优先，已转储的用 S3 路径）
        #     image_urls_origin —— **原站地址**（始终保留，供回落/溯源）
        #     image_s3_urls     —— 仅 S3 地址（已转储成功的那些）
        #   前端按「S3 优先 + 加载失败回落原地址」渲染。
        raw = r.raw_json or {}
        legacy_map: Dict[str, str] = {}
        if isinstance(raw, dict):
            legacy_map = raw.get("s3_images") or {}
        # 标准链路（media_backup 关联）优先，raw_json 里的历史映射兜底。
        s3_map = {**(legacy_map or {}), **(s3_map or {})}
        origin_images = [u for u in (r.image_urls or []) if u]
        # ⚠️ media_backup.object_key 是**裸对象键**（如 emoji/image/xxx.jpg），
        #    直接给前端当 URL 用会 404 —— 必须走与其它平台一致的
        #    library_api('s3-backup/object/<key>') 拼成可访问路径。
        #    （raw_json.s3_images 里存的是已经是完整路径，两种格式都要认。）
        from api.service_paths import library_api

        def _s3_url(obj_key: str) -> str:
            if obj_key.startswith("http"):
                return obj_key
            if obj_key.startswith("/"):
                return obj_key
            return library_api(f"s3-backup/object/{obj_key}")

        s3_images = [_s3_url(s3_map[u]) for u in origin_images if u in s3_map]
        # 展示地址：有 S3 的用 S3，没有的暂时用原站（尚未转储）
        display_images = [_s3_url(s3_map[u]) if u in s3_map else u
                          for u in origin_images]

        # ---- 视频 ----
        # video_urls 是**原站直链**（正文里 `<video src=...>` 抽出来的）。
        # 存量 13 万条在加列前入库，字段为空 —— 这里就地解析 content_html 兜底。
        #
        # ⚠️ 但**巡检过的帖子不能回退**：`raw_json.video_dead` 记录了已判定
        #    不可访问、并从 video_urls 里删掉的地址；若无条件回退解析，
        #    死链会被重新捞回来（列表里又出现、帖子里却没有块，两边打架）。
        from .parser import extract_videos, video_key

        raw_meta = r.raw_json if isinstance(r.raw_json, dict) else {}
        dead_keys = {video_key(u) for u in (raw_meta.get("video_dead") or []) if u}
        origin_videos = [u for u in (r.video_urls or [])
                         if u and video_key(u) not in dead_keys]
        if not origin_videos and not dead_keys and r.content_html:
            try:
                origin_videos = extract_videos(r.content_html)
            except Exception:  # noqa: BLE001
                origin_videos = []
        # 转储记录按 source_url 对齐到正文顺序：一条帖子可能有多段视频
        by_source = {str(v.get("source_url") or ""): v
                     for v in (video_assets or [])}
        videos: List[Dict[str, Any]] = []
        for url in origin_videos:
            asset = by_source.get(url) or {}
            object_url = None
            if asset.get("object_key") and asset.get("id"):
                object_url = library_api(f"videos/{asset['id']}/stream")
            videos.append({
                "source_url": url,
                # 与图片同一套语义：优先 S3（object_url），失败回落原站直链
                "object_url": object_url,
                "status": asset.get("status") or ("pending" if asset else "none"),
                "id": asset.get("id"),
                "duration_sec": asset.get("duration_sec"),
                "original_size_bytes": asset.get("original_size_bytes"),
                "stored_size_bytes": asset.get("stored_size_bytes"),
                "last_error": asset.get("last_error"),
            })
        return {
            "id": r.id,
            "item_key": r.item_key,
            "category_fid": r.category_fid,
            "category_name": r.category_name or "",
            "cate_id": r.cate_id or 0,
            "cate_name": r.cate_name or "",
            "title": r.title or "",
            "summary": r.summary or "",
            "content_text": r.content_text or "",
            "author": r.author or "",
            "tags": r.tags or [],
            "reply_count": r.reply_count or 0,
            "like_count": r.like_count or 0,
            # 展示用：S3 优先
            "image_urls": display_images,
            # 原站地址（备用，保留原样）
            "image_urls_origin": origin_images,
            # 已转储到 S3 的那部分（按原站顺序对应）
            "image_s3_urls": s3_images,
            # 视频：原站直链 + 转储状态（前端据此渲染播放器 / 转储按钮）
            "video_urls": origin_videos,
            "videos": videos,
            "source_url": r.source_url or "",
            "board_url": r.board_url or "",
            "source_site": r.source_site or "",
            "published_at": r.published_at.isoformat() if r.published_at else None,
            "published_ts": r.published_ts or 0,
            "crawled_at": r.crawled_at.isoformat() if r.crawled_at else None,
            "first_seen_at": r.first_seen_at.isoformat() if r.first_seen_at else None,
            "updated_at": r.updated_at.isoformat() if r.updated_at else None,
            # 磁力链接放在 raw_json.magnet_links（详情页抓取时写入）。
            # 不返回的话前端详情面板拿不到磁力 —— 实测踩过：
            # 后端存了 58 条磁力，但接口字段里根本没有 raw_json，前端只能显示空。
            "raw_json": r.raw_json or None,
        }
