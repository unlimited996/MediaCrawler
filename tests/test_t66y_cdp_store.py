# -*- coding: utf-8 -*-
"""CDP 抓取结果存储层单元测试（去重 / 查询 / 分组聚合）。

不依赖网络：用内存 SQLite 跑真实的 ORM 读写，验证
  * 同一 (category_fid, item_key) 重复写入 → 更新而非新增（去重要求）；
  * 分类筛选 / 关键词 / 排序 / 分页；
  * 按分类分组聚合的条目数统计正确。
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.models_t66y_cdp import T66yCdpCategory, T66yCdpItem  # noqa: E402
from media_platform.t66y.field import Board  # noqa: E402
from media_platform.t66y.store_cdp import T66yCdpStore  # noqa: E402


@pytest.fixture()
def store():
    """内存库 + 建表 + 关闭。"""
    async def _make():
        engine = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with engine.begin() as conn:
            await conn.run_sync(
                lambda c: T66yCdpCategory.__table__.create(c, checkfirst=True)
            )
            await conn.run_sync(
                lambda c: T66yCdpItem.__table__.create(c, checkfirst=True)
            )
        return engine

    return asyncio.run(_make())


def _run(coro_factory, engine):
    """在同一个事件循环里跑协程（aiosqlite 内存库不能跨 loop）。"""

    async def _main():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await coro_factory(session)

    return asyncio.run(_main())


def test_duplicate_item_key_updates_instead_of_inserting(store) -> None:
    """同一 (分类, 标识) 抓两次 → 只存一行，第二次是更新。"""
    engine = store

    async def _scenario(session):
        s = T66yCdpStore()
        first = await s.upsert_item(
            session,
            item_key="123",
            category_fid=2,
            category_name="亞洲無碼原創區",
            title="原始标题",
            content_text="原始正文",
            source_url="https://example.com/a",
        )
        second = await s.upsert_item(
            session,
            item_key="123",
            category_fid=2,
            category_name="亞洲無碼原創區",
            title="更新后的标题",
            content_text="更新后的正文",
            source_url="https://example.com/a",
        )
        await session.commit()
        rows = (await session.execute(
            select_items(session, 2)
        )).scalars().all()
        return first, second, rows

    def select_items(session, fid):
        from sqlalchemy import select

        return select(T66yCdpItem).where(T66yCdpItem.category_fid == fid)

    first, second, rows = _run(_scenario, engine)
    assert first is True, "首次写入应返回新增"
    assert second is False, "重复写入应返回更新"
    assert len(rows) == 1, f"去重后应只有 1 行，实际 {len(rows)}"
    assert rows[0].title == "更新后的标题"
    assert rows[0].content_text == "更新后的正文"


def test_same_key_in_different_categories_coexists(store) -> None:
    """不同分类下的同一标识是两条记录（去重键含分类）。"""
    engine = store

    async def _scenario(session):
        s = T66yCdpStore()
        await s.upsert_item(session, item_key="123", category_fid=2,
                            title="A", source_url="u1")
        await s.upsert_item(session, item_key="123", category_fid=21,
                            title="B", source_url="u2")
        await session.commit()
        from sqlalchemy import func, select

        total = (await session.execute(
            select(func.count(T66yCdpItem.id))
        )).scalar_one()
        return total

    assert _run(_scenario, engine) == 2


def test_query_filters_and_paging(store) -> None:
    """分类筛选 / 关键词 / 排序 / 分页。"""
    engine = store

    async def _scenario(session):
        s = T66yCdpStore()
        await s.upsert_category(session, Board(fid=2, name="分類甲"), sort_order=0)
        await s.upsert_category(session, Board(fid=21, name="分類乙"), sort_order=1)
        for i in range(5):
            await s.upsert_item(
                session,
                item_key=str(100 + i),
                category_fid=2,
                category_name="分類甲",
                title=f"标题{i}",
                content_text=f"正文{i}",
                author="作者甲",
                source_url=f"u{i}",
                published_ts=1700000000 + i,
            )
        await s.upsert_item(
            session,
            item_key="999",
            category_fid=21,
            category_name="分類乙",
            title="别的分类",
            content_text="别的正文",
            author="作者乙",
            source_url="u999",
        )
        await session.commit()

        total_all, _ = await s.query_items(session, page=1, size=10)
        total_cat, cat_items = await s.query_items(session, category_fid=2, page=1, size=10)
        total_kw, kw_items = await s.query_items(session, keyword="标题1", page=1, size=10)
        total_page, page_items = await s.query_items(session, page=2, size=2)
        total_author, _ = await s.query_items(session, author="作者乙", page=1, size=10)
        groups = await s.group_by_category(session)
        return (total_all, total_cat, len(cat_items), total_kw, len(kw_items),
                total_page, len(page_items), total_author, groups)

    (total_all, total_cat, cat_len, total_kw, kw_len,
     total_page, page_len, total_author, groups) = _run(_scenario, engine)

    assert total_all == 6
    assert total_cat == 5 and cat_len == 5
    assert total_kw == 1 and kw_len == 1
    assert total_page == 6 and page_len == 2, "第 2 页每页 2 条"
    assert total_author == 1
    by_fid = {g["fid"]: g for g in groups}
    assert by_fid[2]["item_count"] == 5
    assert by_fid[21]["item_count"] == 1
    assert by_fid[2]["name"] == "分類甲"


def test_upsert_category_updates_counts(store) -> None:
    """分类重复写入 → 更新而不是新增。"""
    engine = store

    async def _scenario(session):
        s = T66yCdpStore()
        await s.upsert_category(session, Board(fid=2, name="旧名", thread_count=10), sort_order=0)
        await s.upsert_category(session, Board(fid=2, name="新名", thread_count=20), sort_order=0)
        await session.commit()
        from sqlalchemy import func, select

        cnt = (await session.execute(
            select(func.count(T66yCdpCategory.id))
        )).scalar_one()
        cats = await s.list_categories(session)
        return cnt, cats

    cnt, cats = _run(_scenario, engine)
    assert cnt == 1
    assert cats[0]["name"] == "新名"
    assert cats[0]["thread_count"] == 20
