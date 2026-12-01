# -*- coding: utf-8 -*-
"""针对已修复缺陷的回归测试（防止再退化）。

覆盖的历史缺陷：
  1. 楼层锚点带 `#` 前缀 → `is_topic` 恒为 False → 主楼正文被当成评论入库，
     且帖子的作者/点赞数丢失。
  2. 详情页板块名按 `class="cfont"` 匹配，但真实页面没有这个 class，
     板块名解析不到（真实结构是面包屑里的 `thread0806.php?fid=N` 链接）。
  3. 列表页列数随板块变化（5 列 / 6 列），固定下标会错位。
  4. 楼层号在静态页里没有「N 楼」字样，需要按出现顺序推导。
"""
from __future__ import annotations

import os
import sys

import pytest
from sqlalchemy import select

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_platform.t66y.parser import (  # noqa: E402
    parse_board_threads,
    parse_boards,
    parse_thread_page,
)
from media_platform.t66y.field import Board  # noqa: E402

BASE = "https://can.tcp.pp.ua"


def test_topic_post_is_not_treated_as_comment() -> None:
    """真实结构：锚点写成 `<a name=#tpc>`（带 #）。"""
    html = """
    <a name=#tpc></a>
    <div class="t t2"><table>
      <tr><th width="230"><b>楼主甲</b></th><td>
        <span data-timestamp="1700000000">2023-11-15 06:13:20</span></td></tr>
      <tr><td><div class="tpc_content do_not_catch" id="conttpc">主楼正文</div></td></tr>
      <tr><td><div class="t_like" id="like1">赞(42)</div></td></tr>
    </table></div>
    <a name=#998877></a>
    <div class="t t2"><table>
      <tr><th width="230"><b>路人乙</b></th><td>
        <span data-timestamp="1700000100">2023-11-15 06:15:00</span></td></tr>
      <tr><td><div class="tpc_content do_not_catch" id="cont998877">评论正文</div></td></tr>
    </table></div>
    """
    detail = parse_thread_page(html, f"{BASE}/read.php?tid=1", 1)
    assert detail.author == "楼主甲", "主楼作者必须被识别"
    assert detail.like_count == 42, "主楼点赞数必须被识别"
    assert detail.publish_ts == 1700000000
    # 评论列表不能包含主楼
    assert len(detail.comments) == 1
    assert detail.comments[0].content_text == "评论正文"
    # 主楼正文作为帖子正文
    assert detail.topic_post is not None
    assert detail.topic_post.content_text == "主楼正文"
    assert detail.topic_post.is_topic is True


def test_floor_numbers_are_derived_from_order() -> None:
    """静态页没有「N 楼」字样，楼层号按出现顺序推导。"""
    html = """
    <a name=#tpc></a>
    <div><table><tr><td><div class="tpc_content" id="conttpc">主楼</div></td></tr></table></div>
    <a name=#111></a>
    <div><table><tr><td><div class="tpc_content" id="cont111">一楼</div></td></tr></table></div>
    <a name=#222></a>
    <div><table><tr><td><div class="tpc_content" id="cont222">二楼</div></td></tr></table></div>
    """
    detail = parse_thread_page(html, f"{BASE}/read.php?tid=2", 2)
    assert [p.floor for p in detail.posts] == [0, 1, 2]
    assert [p.pid for p in detail.posts] == ["tpc", "111", "222"]


def test_board_name_from_breadcrumb_link() -> None:
    """真实详情页的板块名在面包屑链接里，没有 class="cfont"。"""
    html = """
    <div class="t3"><table><tr><td>
      .:. <b><a href="../../../index.php">草榴社區</a> &raquo;
      <a href="../../../thread0806.php?fid=16">達蓋爾的旗幟</a> &raquo; 某标题</b>
    </td></tr></table></div>
    <a name=#tpc></a>
    <div><table><tr><td><div class="tpc_content" id="conttpc">正文</div></td></tr></table></div>
    """
    detail = parse_thread_page(html, f"{BASE}/read.php?tid=3", 3)
    assert detail.board_fid == 16
    assert detail.board_name == "達蓋爾的旗幟"


def test_board_list_name_from_h2() -> None:
    """首页板块名在 `<h2><a>` 里。"""
    html = """
    <tr class="tr3 f_one">
      <td class="icon tac" width="5%"><a href="thread0806.php?fid=2&search=today" class="s3" title="今日：121，昨日：161">121</a></td>
      <th><h2><a href="thread0806.php?fid=2">亞洲無碼原創區</a></h2>
        <br /><span class="smalltxt gray">简介</span></th>
      <td class="tac"><span class="f12">189654</span><br /></td>
      <td class="tac"><span class="f12">474154</span><br /></td>
      <th><a href="htm_data/2611/2/7531650.html" class="a2">Re: xxx</a><br />
        <span class="f12">花与爱丽丝</span></th>
      <td class="tac"><a href="profile.php?action=show&username=carrot">carrot</a></td>
    </tr>
    """
    boards = parse_boards(html, BASE)
    assert len(boards) == 1
    assert boards[0].name == "亞洲無碼原創區"


def test_thread_list_columns_shift_between_boards() -> None:
    """有的板块没有「下载」列，回复数不能错位。"""
    five_cols = """
    <tr class="tr3 t_one tac">
      <td class="f10">11</td>
      <td><h3><a href="htm_data/22/02/266976.html" id="t266976">标题</a></h3></td>
      <td class="f12"><a href="space-uid-2.html" class="bl">作者</a>
        <span data-timestamp="1646377396">2022-02-03</span></td>
      <td class="f10">10</td>
      <td class="f12"><span data-timestamp="1646377400">2022-02-03</span></td>
    </tr>
    """
    six_cols = """
    <tr class="tr3 t_one tac">
      <td class="f10">4</td>
      <td><h3><a href="htm_data/26/04/7299850.html" id="t7299850">标题</a></h3></td>
      <td class="f12"><a href="space-uid-1.html" class="bl">作者</a>
        <span data-timestamp="1777219301">2026-04-27</span></td>
      <td class="f10">10</td>
      <td class="f10">--</td>
      <td class="f12"><span data-timestamp="1777219400">2026-04-27</span></td>
    </tr>
    """
    a = parse_board_threads(five_cols, BASE, Board(fid=2, name="亞洲無碼原創區"))[0]
    b = parse_board_threads(six_cols, BASE, Board(fid=21, name="HTTP下載區"))[0]
    assert (a.reply_count, a.download_count) == (10, 0)
    assert (b.reply_count, b.download_count) == (10, 0)
    assert a.like_count == 11
    assert b.like_count == 4


def test_reply_count_parsed_from_list_page() -> None:
    """列表页的回复数（站点声明值）必须被解析出来 —— 这是增量翻页的依据。"""
    html = """
    <tr class="tr3 t_one tac">
      <td class="f10">3514</td>
      <td><h3><a href="htm_data/06/12/5877.html" id="t5877">标题</a></h3></td>
      <td class="f12"><a href="thread0806.php?fid=21&search=62" class="bl">vonder</a>
        <div class="f12"><span title="2006-12-17 02:31" data-timestamp="1166293905s">19 年前</span></div></td>
      <td class="f10">8932</td>
      <td class="f10"><a href="read.php?tid=5877&page=e&fpage=1" class="f10" data-timestamp="1795497180">11-24</a></td>
    </tr>
    """
    item = parse_board_threads(html, BASE, Board(fid=21, name="HTTP下載區"))[0]
    assert item.tid == 5877
    assert item.reply_count == 8932
    assert item.publish_ts == 1166293905
    assert item.last_post_ts == 1795497180


def test_comment_pids_deduplicated_within_one_batch() -> None:
    """列表分页重叠会让同一 pid 出现两次，写库时必须去重（唯一索引 tid+pid）。

    历史上因为没去重，UNIQUE constraint failed: t66y_comment.tid, t66y_comment.pid
    导致整个板块抓取失败。
    """
    import asyncio

    from media_platform.t66y.field import PostItem
    from media_platform.t66y.store import T66yStore

    posts = [
        PostItem(pid="3062", floor=1, author="a", content_text="第一条"),
        PostItem(pid="3062", floor=1, author="a", content_text="第一条（重复）"),
        PostItem(pid="3095", floor=2, author="b", content_text="第二条"),
        PostItem(pid="tpc", floor=0, author="楼主", content_text="主楼", is_topic=True),
    ]

    async def run() -> int:
        store = T66yStore()
        try:
            async with store.session() as session:
                if session is None:
                    pytest.skip("未配置数据库，跳过")
                # 先清掉这个 tid 的历史数据
                from sqlalchemy import delete

                from database.models_t66y import T66yComment

                await session.execute(delete(T66yComment).where(T66yComment.tid == 99999))
                added = await store.save_comments(session, 99999, posts)
                await session.commit()
                rows = (await session.execute(
                    select(T66yComment).where(T66yComment.tid == 99999)
                )).scalars().all()
                # 主楼不写进评论表
                assert all(r.pid != "tpc" for r in rows)
                assert len(rows) == 2
                assert {str(r.pid) for r in rows} == {"3062", "3095"}
                assert all(not r.is_topic for r in rows)
                await session.execute(delete(T66yComment).where(T66yComment.tid == 99999))
                await session.commit()
                return added
        finally:
            await store.dispose()

    added = asyncio.run(run())
    assert added == 2, "重复 pid 只应计入一次"


def test_browser_rendered_anchor_format_is_supported() -> None:
    """浏览器渲染后的楼层锚点会被规范化成 `<a name="#tpc">`。

    原始 HTTP 响应是 `<a name=#tpc>`（无引号）；浏览器 DOM 里是
    `<a name="#tpc">`。两种写法都要能切出楼层，否则 CDP 抓回来的详情页
    一个楼层都解析不到（posts=0）。
    """
    html = """
    <a name="#tpc"></a>
    <div class="t t2"><table>
      <tr><th width="230"><b>楼主甲</b></th><td>
        <span data-timestamp="1700000000">2023-11-15 06:13:20</span></td></tr>
      <tr><td><div class="tpc_content do_not_catch" id="conttpc">主楼正文</div></td></tr>
      <tr><td><div class="t_like" id="like1">赞(42)</div></td></tr>
    </table></div>
    <a name="#998877"></a>
    <div class="t t2"><table>
      <tr><th width="230"><b>路人乙</b></th><td>
        <span data-timestamp="1700000100">2023-11-15 06:15:00</span></td></tr>
      <tr><td><div class="tpc_content do_not_catch" id="cont998877">评论正文</div></td></tr>
    </table></div>
    """
    detail = parse_thread_page(html, f"{BASE}/read.php?tid=7", 7)
    assert len(detail.posts) == 2
    assert detail.author == "楼主甲"
    assert detail.like_count == 42
    assert detail.topic_post is not None
    assert detail.topic_post.content_text == "主楼正文"
    assert [p.pid for p in detail.posts] == ["tpc", "998877"]
    assert [p.floor for p in detail.posts] == [0, 1]
    assert len(detail.comments) == 1
