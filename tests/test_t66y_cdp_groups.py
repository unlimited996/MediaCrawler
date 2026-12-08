# -*- coding: utf-8 -*-
"""分组解析 / 删除黑名单 / 标签提取 的单元测试。

覆盖需求里的三处新行为：
  * 首页栏目分组（cateid）解析 —— 「BT電影下載」「草榴休閑區」及其子分区；
  * 删除后不再抓取（黑名单）+ 分组聚合 + 标签/作者/时间查询；
  * 正文标签提取（#话题 / [标签]）。
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.models_t66y_cdp import (  # noqa: E402
    T66yCdpCategory, T66yCdpItem, T66yCdpItemDeleted,
)
from media_platform.t66y.field import Board  # noqa: E402
from media_platform.t66y.parser import extract_tags, parse_homepage_groups  # noqa: E402
from media_platform.t66y.store_cdp import T66yCdpStore  # noqa: E402


# ---------------------------------------------------------------------------
# 首页分组解析
# ---------------------------------------------------------------------------
HOME_HTML = """
<div class="t"><table cellspacing="0" cellpadding="0" width="100%"><tbody>
<tr><th class="h" colspan="6"> » <h2><a href="index.php?cateid=1" class="cfont">BT電影下載</a></h2></th></tr>
<tr></tr><tr class="tr2 tac"><td>論壇</td></tr></tbody>
<tbody id="cate_1" style="">
  <tr class="tr3 f_one"><td class="icon tac"><a href="thread0806.php?fid=2&search=">亞洲無碼原創區</a></td></tr>
  <tr class="tr3 f_one"><td class="icon tac"><a href="thread0806.php?fid=15&search=">亞洲有碼原創區</a></td></tr>
  <tr class="tr3 f_one"><td class="icon tac"><a href="thread0806.php?fid=21&search=">HTTP下載區</a></td></tr>
</tbody></div>
<div class="t"><table cellspacing="0" cellpadding="0" width="100%"><tbody>
<tr><th class="h" colspan="6"> » <h2><a href="index.php?cateid=6" class="cfont">草榴休閑區</a></h2></th></tr>
</tbody>
<tbody id="cate_6" style="">
  <tr class="tr3 f_one"><td class="icon tac"><a href="thread0806.php?fid=7&search=">技術討論區</a></td></tr>
  <tr class="tr3 f_one"><td class="icon tac"><a href="thread0806.php?fid=8&search=">新時代的我們</a></td></tr>
</tbody></div>
"""


def test_parse_homepage_groups() -> None:
    groups = parse_homepage_groups(HOME_HTML, "https://can.tcp.pp.ua")
    assert len(groups) == 2
    by_cid = {g["cate_id"]: g for g in groups}
    assert by_cid[1]["name"] == "BT電影下載"
    assert [b["fid"] for b in by_cid[1]["boards"]] == [2, 15, 21]
    assert by_cid[1]["boards"][0]["name"] == "亞洲無碼原創區"
    assert by_cid[6]["name"] == "草榴休閑區"
    assert [b["fid"] for b in by_cid[6]["boards"]] == [7, 8]


def test_parse_homepage_groups_empty() -> None:
    assert parse_homepage_groups("", "https://x") == []
    assert parse_homepage_groups("<html>没有分组</html>", "https://x") == []


# ---------------------------------------------------------------------------
# 标签提取
# ---------------------------------------------------------------------------
def test_extract_tags() -> None:
    # 只带 # 或 [] 的才算标签；裸词"下载"不是标签
    tags = extract_tags("正文 #电影 下载 #未分類 [高清] [2024] 内容")
    assert "电影" in tags
    assert "未分類" in tags
    assert "高清" in tags
    assert "下载" not in tags, "不带 # / [] 的词不算标签"
    assert "2024" not in tags, "纯数字应被过滤"
    assert len(tags) == len(set(tags)), "应去重"


def test_extract_tags_empty() -> None:
    assert extract_tags("") == []
    assert extract_tags("没有任何标签的正文") == []


def test_extract_tags_filters_forum_noise() -> None:
    """论坛正文常混进 tid=123 / /tid 这类残片，不该当标签。"""
    tags = extract_tags("正文 #sigh脚本 tid=2619980 /tid [tid=2102481] #真实标签")
    assert "真实标签" in tags
    assert "sigh脚本" in tags
    assert not any("tid=" in t for t in tags), f"应过滤键值残片：{tags}"
    assert "/tid" not in tags, "应过滤路径残片"
    assert "tid=2102481" not in tags


# ---------------------------------------------------------------------------
# Store：删除黑名单 / 分组聚合 / 查询维度
# ---------------------------------------------------------------------------
@pytest.fixture()
def engine():
    async def _make():
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with eng.begin() as conn:
            await conn.run_sync(lambda c: T66yCdpCategory.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: T66yCdpItem.__table__.create(c, checkfirst=True))
            await conn.run_sync(lambda c: T66yCdpItemDeleted.__table__.create(c, checkfirst=True))
        return eng

    return asyncio.run(_make())


def _run(factory, engine):
    async def _main():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await factory(session)

    return asyncio.run(_main())


async def _seed(session):
    """种数据：两个分组、三个板块、四条帖子。"""
    store = T66yCdpStore()
    await store.upsert_category(session, Board(fid=2, name="亞洲無碼原創區"),
                                sort_order=0, cate_id=1, cate_name="BT電影下載")
    await store.upsert_category(session, Board(fid=21, name="HTTP下載區"),
                                sort_order=1, cate_id=1, cate_name="BT電影下載")
    await store.upsert_category(session, Board(fid=7, name="技術討論區"),
                                sort_order=2, cate_id=6, cate_name="草榴休閑區")
    await store.upsert_item(session, item_key="100", category_fid=2,
                            category_name="亞洲無碼原創區", cate_id=1,
                            cate_name="BT電影下載", title="片子A",
                            author="作者甲", tags=["电影", "高清"],
                            content_text="正文 电影", summary="摘要A",
                            published_ts=1700000000, source_url="https://x/100")
    await store.upsert_item(session, item_key="200", category_fid=21,
                            category_name="HTTP下載區", cate_id=1,
                            cate_name="BT電影下載", title="种子B",
                            author="作者乙", tags=["下载"],
                            content_text="正文 下载", summary="摘要B",
                            published_ts=1700001000, source_url="https://x/200")
    await store.upsert_item(session, item_key="300", category_fid=7,
                            category_name="技術討論區", cate_id=6,
                            cate_name="草榴休閑區", title="讨论C",
                            author="作者甲", tags=["电影"],
                            content_text="正文 讨论", summary="摘要C",
                            published_ts=1700002000, source_url="https://x/300")
    await session.commit()
    return store


def test_group_by_cate(engine) -> None:
    async def factory(session):
        store = await _seed(session)
        return await store.group_by_cate(session)

    groups = _run(factory, engine)
    assert len(groups) == 2
    by_cid = {g["cate_id"]: g for g in groups}
    assert by_cid[1]["name"] == "BT電影下載"
    assert by_cid[1]["board_count"] == 2
    assert by_cid[1]["item_count"] == 2
    assert [b["fid"] for b in by_cid[1]["boards"]] == [2, 21]
    assert by_cid[6]["name"] == "草榴休閑區"
    assert by_cid[6]["item_count"] == 1


def test_query_by_cate_and_author_and_tag(engine) -> None:
    async def factory(session):
        store = await _seed(session)
        return (
            await store.query_items(session, cate_id=1, page=1, size=10),
            await store.query_items(session, author="作者甲", page=1, size=10),
            await store.query_items(session, tags=["电影"], page=1, size=10),
            await store.query_items(session, tags=["电影", "下载"], tag_match="all", page=1, size=10),
        )

    (cat_total, cat_items), (au_total, _), (tag_total, _), (all_total, _) = _run(factory, engine)
    assert cat_total == 2
    assert {i["item_key"] for i in cat_items} == {"100", "200"}
    assert au_total == 2, "作者甲有两条"
    assert tag_total == 2, "标签 电影 命中两条"
    assert all_total == 0, "同时满足两个标签应无结果"


def test_delete_item_adds_blacklist_and_hides_it(engine) -> None:
    async def factory(session):
        from sqlalchemy import select

        store = await _seed(session)
        row = (await session.execute(
            select(T66yCdpItem).where(T66yCdpItem.item_key == "100")
        )).scalar_one()
        item_id = row.id
        res = await store.delete_item(session, item_id)
        await session.commit()
        is_deleted = await store.is_deleted(session, "100")
        keys = await store.deleted_keys(session)
        total, items = await store.query_items(session, page=1, size=10)
        deleted_list = await store.list_deleted(session)
        return res, is_deleted, keys, total, items, deleted_list

    res, is_deleted, keys, total, items, deleted_list = _run(factory, engine)
    assert res["deleted"] is True
    assert res["item_key"] == "100"
    assert is_deleted is True
    assert "100" in keys
    assert total == 2, "删除后应只剩 2 条"
    assert "100" not in {i["item_key"] for i in items}
    assert deleted_list[0]["item_key"] == "100"


def test_delete_nonexistent_returns_false(engine) -> None:
    def factory(session):
        store = T66yCdpStore()
        return store.delete_item(session, 999999)

    res = _run(factory, engine)
    assert res["deleted"] is False


def test_restore_item_removes_from_blacklist(engine) -> None:
    async def factory(session):
        from sqlalchemy import select

        store = await _seed(session)
        row = (await session.execute(
            select(T66yCdpItem).where(T66yCdpItem.item_key == "100")
        )).scalar_one()
        await store.delete_item(session, row.id)
        await session.commit()
        ok = await store.restore_item(session, "100")
        await session.commit()
        return ok, await store.is_deleted(session, "100")

    ok, still = _run(factory, engine)
    assert ok is True
    assert still is False
