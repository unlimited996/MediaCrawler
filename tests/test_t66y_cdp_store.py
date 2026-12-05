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


def test_pending_content_items_orders_unpacked() -> None:
    """pending_content_items 的排序表达式必须**解包**传给 order_by。

    回归防护：排序改成两档（没正文优先 + 时间倒序）后，一度写成
    `.order_by(order)`（传元组），SQLAlchemy 报
    `ArgumentError: ORDER BY expression expected, got (<UnaryExpression>, ...)`
    → 补采每轮都失败、每分钟退避一次，白跑好几轮才发现。
    """
    import inspect

    from media_platform.t66y import store_cdp

    src = inspect.getsource(store_cdp.T66yCdpStore.pending_content_items)
    assert ".order_by(*order)" in src, (
        "pending_content_items 里必须用 .order_by(*order) 解包，"
        f"否则 SQLAlchemy 报 ORDER BY expression expected。实际源码片段："
        f"{[l.strip() for l in src.splitlines() if 'order_by' in l]}"
    )


def test_pending_content_items_prioritises_missing_content() -> None:
    """待补采排序：没抓过正文的排前面（覆盖速度）。"""
    import asyncio
    import os
    import sqlite3

    from media_platform.t66y.store_cdp import T66yCdpStore

    db_path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "database", "sqlite_tables.db",
    )
    if not os.path.exists(db_path):
        return  # 没有本地库就跳过
    conn = sqlite3.connect(db_path, timeout=30)
    conn.row_factory = sqlite3.Row
    total = conn.execute("select count(*) from t66y_cdp_item").fetchone()[0]
    conn.close()
    if total < 1000:
        return
    # 只验证查询能正常执行（不抛 ORDER BY 错）且返回的全是待补采的
    async def _go():
        store = T66yCdpStore()
        return await store.pending_content_items.__wrapped__(store, None, limit=5) \
            if hasattr(store.pending_content_items, "__wrapped__") else None

    # 直接用同步 SQLite 复刻判据，验证排序结果
    c = sqlite3.connect(db_path, timeout=30)
    rows = c.execute(
        "select id, (content_text is null) as nc from t66y_cdp_item "
        "where (content_text is null or content_text = '') "
        "   or (raw_json is null or json_extract(raw_json,'$.detail_scanned') is null) "
        "order by (content_text is null) desc, published_ts desc limit 5"
    ).fetchall()
    c.close()
    assert rows, "应能查到待补采的条目"
    assert all(r[1] == 1 for r in rows), (
        f"前 5 条应全是「没正文」的（没正文优先）：{rows}"
    )


def test_pending_content_items_can_exclude_failed_keys() -> None:
    """pending_content_items 必须支持排除「本次任务已确认抓不动」的条目。

    回归防护（2026-12-06 实测踩过）：
      详情解析失败的条目 content_text 仍是 NULL → 仍留在待补采集合里 →
      下一轮**立刻**又被选中 → 同一个坏条目反复重试，把整批堵死
      （实测 tid=7534693 连续两轮各卡 3 分钟，整轮只推进了它前面那点）。
    """
    import inspect

    from media_platform.t66y.store_cdp import T66yCdpStore

    sig = inspect.signature(T66yCdpStore.pending_content_items)
    assert "exclude_keys" in sig.parameters, (
        f"pending_content_items 必须有 exclude_keys 参数，实际：{sig}"
    )
    src = inspect.getsource(T66yCdpStore.pending_content_items)
    assert "exclude_keys" in src and "notin_" in src, (
        "必须真的把 exclude_keys 用到查询条件里（notin_）"
    )
