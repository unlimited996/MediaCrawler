# -*- coding: utf-8 -*-
"""草榴社區（PHPWind）增量爬虫的解析器与增量判定单元测试。

不依赖网络：全部用内联 HTML 片段，覆盖
  * 板块列表解析（首页 → 板块）
  * 帖子列表解析（5 列 / 6 列两种布局，列数随板块变化）
  * 图片提取（ess-data 优先 + 站点表情/占位图过滤）
  * 磁力提取（残缺参数丢弃 + 按 btih 去重）
  * 详情页解析（楼层切分、点赞、时间戳）
  * 增量断点判定（发帖时间 + tid 复合断点、扫描游标、重复识别、失败补抓）
  * 年龄门禁 / 登录页识别
"""
from __future__ import annotations

import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from media_platform.t66y.core import (  # noqa: E402
    REASON_BEFORE_CHECKPOINT,
    REASON_DUPLICATE,
    T66yCrawler,
)
from media_platform.t66y.field import Board, ThreadItem  # noqa: E402
from media_platform.t66y.parser import (  # noqa: E402
    extract_images,
    extract_magnets,
    is_age_gate,
    is_login_page,
    parse_board_threads,
    parse_boards,
    parse_int,
    parse_recommend_count,
    parse_thread_page,
    parse_thread_page_count,
    split_cells,
    strip_tags,
)

BASE = "https://can.tcp.pp.ua"


# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "raw,expected",
    [
        ("3.5K", 3500),
        ("8,932", 8932),
        ("--", 0),
        ("", 0),
        ("12", 12),
        ("1.2M", 1_200_000),
    ],
)
def test_parse_int(raw: str, expected: int) -> None:
    assert parse_int(raw) == expected


def test_strip_tags_decodes_entities_and_keeps_breaks() -> None:
    assert strip_tags("<p>你好&nbsp;世界</p>") == "你好 世界"
    assert strip_tags("a<br>b") == "a\nb"
    assert strip_tags("<script>bad()</script>正文") == "正文"


def test_split_cells_handles_nested_tables() -> None:
    row = "<tr><td>1</td><td><table><tr><td>x</td></tr></table></td><td>3</td></tr>"
    cells = split_cells(row)
    assert len(cells) == 3
    assert cells[0].strip() == "1"
    assert cells[2].strip() == "3"


# ---------------------------------------------------------------------------
# 板块列表
# ---------------------------------------------------------------------------

_BOARD_HTML = """
<table>
<tr class="tr3 f_one">
  <td class="icon tac" width="5%"><a href="thread0806.php?fid=21&search=today" class="s3" title="今日：12，昨日：30">12</a></td>
  <th><a href="thread0806.php?fid=21" target="_blank"></a><h2><a href="thread0806.php?fid=21">HTTP下載區</a></h2>
    <br /><span class="smalltxt gray">電驢(eMule) 資源整合</span>
  </th>
  <td class="tac"><span class="f12">189654</span><br /></td>
  <td class="tac"><span class="f12">209321</span><br /></td>
  <th>
    <a href="htm_data/12/27/697932.html" class="a2" target="_blank">整合帖</a><br />
    <span class="f12">admin</span> <span class="f10 gray"> <span data-timestamp="1330327230">12-27 15:20</span></span>
  </th>
  <td class="tac"><a href="profile.php?action=show&username=admin">admin</a></td>
</tr>
</table>
"""


def test_parse_boards_extracts_fid_name_and_last_post() -> None:
    boards = parse_boards(_BOARD_HTML, BASE)
    assert len(boards) == 1
    b = boards[0]
    assert b.fid == 21
    assert b.name == "HTTP下載區"
    assert b.thread_count == 189654
    assert b.post_count == 209321
    assert b.today_count == 12
    assert b.last_post_ts == 1330327230
    # 最后发表人应取链接之后的 f12，而不是前面主题数所在的 f12
    assert b.last_post_author == "admin"
    assert b.url.startswith(BASE)


# ---------------------------------------------------------------------------
# 帖子列表：5 列（无「下载」列）与 6 列两种布局
# ---------------------------------------------------------------------------

_THREAD_ROW_6COL = """
<tr class="tr3 t_one tac">
  <td class="f10">4</td>
  <td><h3><a href="htm_data/26/04/7299850.html" id="t7299850">标题甲</a></h3></td>
  <td class="f12"><a href="space-uid-1.html" class="bl">作者甲</a>
      <span data-timestamp="1777219301">2026-04-27 23:41:41</span></td>
  <td class="f10">10</td>
  <td class="f10">--</td>
  <td class="f12"><span data-timestamp="1777219400">2026-04-27 23:43:20</span></td>
</tr>
"""

_THREAD_ROW_5COL = """
<tr class="tr3 t_one tac">
  <td class="f10">11</td>
  <td><h3><a href="htm_data/22/02/266976.html" id="t266976">标题乙</a></h3></td>
  <td class="f12"><a href="space-uid-2.html" class="bl">作者乙</a>
      <span data-timestamp="1646377396">2022-02-03 20:03:16</span></td>
  <td class="f10">10</td>
  <td class="f12"><span data-timestamp="1646377400">2022-02-03 20:03:20</span></td>
</tr>
"""


def test_parse_board_threads_six_columns() -> None:
    items = parse_board_threads(_THREAD_ROW_6COL, BASE, Board(fid=21, name="HTTP下載區"))
    assert len(items) == 1
    it = items[0]
    assert it.tid == 7299850
    assert it.title == "标题甲"
    assert it.author == "作者甲"
    assert it.like_count == 4
    assert it.reply_count == 10
    assert it.download_count == 0  # 「--」→ 0
    assert it.publish_ts == 1777219301
    assert it.last_post_ts == 1777219400
    assert it.board_fid == 21


def test_parse_board_threads_five_columns_columns_shift_but_fields_stay_correct() -> None:
    """无「下载」列的板块，回复数不能错位成下载数。"""
    items = parse_board_threads(_THREAD_ROW_5COL, BASE, Board(fid=2, name="亞洲無碼原創區"))
    assert len(items) == 1
    it = items[0]
    assert it.tid == 266976
    assert it.like_count == 11
    assert it.reply_count == 10
    assert it.download_count == 0
    assert it.publish_ts == 1646377396


def test_parse_board_threads_ignores_non_thread_rows() -> None:
    assert parse_board_threads('<tr class="tr3 f_one"><td>x</td></tr>', BASE) == []


# ---------------------------------------------------------------------------
# 图片
# ---------------------------------------------------------------------------

_IMG_HTML = """
<img iyl-data='https://img.example.com/placeholder.png' ess-data='https://cdn.example.com/real1.jpg'>
<img src='https://cdn.example.com/real2.jpg'>
<img src='https://cdn.example.com/post/smile/emo_01.gif'>
<img src='https://img.redircdn.com/avatar.png'>
"""


def test_extract_images_prefers_ess_data_and_filters_chrome_assets() -> None:
    urls = extract_images(_IMG_HTML, BASE)
    assert "https://cdn.example.com/real1.jpg" in urls
    assert "https://cdn.example.com/real2.jpg" in urls
    # 占位图不作为正文图片
    assert not any("placeholder" in u for u in urls)
    # 站点表情与头像过滤掉
    assert not any("smile" in u or "redircdn" in u for u in urls)


def test_extract_images_resolves_relative_and_dedupes() -> None:
    html = "<img src='/upload/a.jpg'><img src='/upload/a.jpg'>"
    urls = extract_images(html, BASE)
    assert urls == ["https://can.tcp.pp.ua/upload/a.jpg"]


# ---------------------------------------------------------------------------
# 磁力
# ---------------------------------------------------------------------------

_MAGNET_HTML = """
<a href="read.php?tid=1&z">magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789</a>
<a href="read.php?tid=1&z">magnet:?xt=urn:btih:abcdef0123456789abcdef0123456789</a>
<a href="read.php?tid=1&z">magnet:?xt=urn:btih:11111111111111111111111111111111&dn=test</a>
"""


def test_extract_magnets_dedupes_by_btih_and_drops_broken_params() -> None:
    links = extract_magnets(_MAGNET_HTML)
    assert len(links) == 2
    assert links[0] == "magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789"
    assert links[1].endswith("&dn=test")


# ---------------------------------------------------------------------------
# 详情页
# ---------------------------------------------------------------------------

_THREAD_HTML = """
<html><head><title>标题甲 - 草榴</title></head><body>
<h4 class="f16">标题甲</h4>
<a href="thread0806.php?fid=21" class="cfont">HTTP下載區</a>
<a name=#tpc></a>
<table>
 <tr><th class="f12"><b>作者甲</b></th><td>
   <span data-timestamp="1777219301">2026-04-27 23:41:41</span>
 </td></tr>
 <tr><td>
   <div class="tpc_content" id="conttpc">
     正文内容第一行<br>第二行
     <img iyl-data='ph' ess-data='https://cdn.example.com/pic1.jpg'>
     <a href="read.php?tid=1&z">magnet:?xt=urn:btih:ABCDEF0123456789ABCDEF0123456789</a>
   </div>
 </td></tr>
 <tr><td>赞 (12)</td></tr>
</table>
<a name=#123></a>
<table>
 <tr><th class="f12"><b>路人乙</b></th><td>
   <span data-timestamp="1777219500">2026-04-27 23:45:00</span>
 </td></tr>
 <tr><td><div class="tpc_content" id="cont123">评论内容</div></td></tr>
</table>
</body></html>
"""


def test_parse_thread_page_extracts_topic_and_comments() -> None:
    detail = parse_thread_page(_THREAD_HTML, f"{BASE}/read.php?tid=7299850", 7299850)
    assert detail.title == "标题甲"
    assert detail.board_fid == 21
    assert detail.board_name == "HTTP下載區"
    assert detail.author == "作者甲"
    assert detail.publish_ts == 1777219301
    assert detail.like_count == 12
    assert len(detail.posts) == 2
    assert detail.topic_post is not None
    assert detail.topic_post.is_topic is True
    assert "正文内容第一行" in detail.topic_post.content_text
    assert "第二行" in detail.topic_post.content_text
    # 评论列表
    assert len(detail.comments) == 1
    assert detail.comments[0].author == "路人乙"
    assert detail.comments[0].content_text == "评论内容"
    # 图片与磁力聚合
    assert detail.image_urls == ["https://cdn.example.com/pic1.jpg"]
    assert len(detail.magnet_links) == 1


def test_parse_thread_page_count_reads_pagination_links() -> None:
    html = '<a href="read.php?tid=1&amp;page=3">3</a>'
    assert parse_thread_page_count(html, BASE, 1) == 3
    assert parse_thread_page_count("<p>没有分页</p>", BASE, 1) == 1


def test_parse_recommend_count_defaults_to_zero_when_absent() -> None:
    # 站点不公开推荐计数器 → 0
    assert parse_recommend_count("<div>没有任何推荐标记</div>") == 0
    assert parse_recommend_count("推薦（7）") == 7
    assert parse_recommend_count("推荐 (3)") == 3


# ---------------------------------------------------------------------------
# 门禁识别
# ---------------------------------------------------------------------------


def test_is_age_gate_detects_nginx_welcome_page() -> None:
    assert is_age_gate("<html><title>Welcome to nginx!</title></html>") is True
    assert is_age_gate("") is True
    assert is_age_gate("<html><body>正常页面</body></html>") is False


def test_is_login_page() -> None:
    assert is_login_page('<form action="login.php"><input name="pwuser"></form>') is True
    assert is_login_page("<div>正常帖子</div>") is False


# ---------------------------------------------------------------------------
# 增量断点判定
# ---------------------------------------------------------------------------


def _crawler() -> T66yCrawler:
    """构造一个不触网的爬虫实例用于测试 _decide。"""
    crawler = T66yCrawler(board_fids=[21])
    return crawler


def _item(tid: int, publish_ts: int, last_post_ts: int = 0) -> ThreadItem:
    return ThreadItem(
        tid=tid,
        title=f"t{tid}",
        url=f"{BASE}/htm_data/00/00/{tid}.html",
        board_fid=21,
        board_name="HTTP下載區",
        author="a",
        publish_ts=publish_ts,
        last_post_ts=last_post_ts or publish_ts,
    )


def test_decide_new_post_after_checkpoint_is_fetched() -> None:
    c = _crawler()
    action, reason = c._decide(_item(100, 2000), 1000, 50, 0, 0, set())
    assert action == "fetch"
    assert reason == "new"


def test_decide_post_before_checkpoint_is_skipped_with_reason() -> None:
    c = _crawler()
    action, reason = c._decide(_item(10, 500), 1000, 50, 0, 0, set())
    assert action == "skip"
    assert reason == REASON_BEFORE_CHECKPOINT


def test_decide_same_timestamp_lower_tid_is_skipped() -> None:
    """复合断点：发帖时间相同则比 tid。"""
    c = _crawler()
    assert c._decide(_item(49, 1000), 1000, 50, 0, 0, set())[0] == "skip"
    assert c._decide(_item(51, 1000), 1000, 50, 0, 0, set())[0] == "fetch"


def test_decide_scan_cursor_passed_stops_board_scan() -> None:
    c = _crawler()
    action, reason = c._decide(_item(10, 500, last_post_ts=900), 0, 0, 1000, 100, set())
    assert action == "stop"
    assert reason == "scan_cursor_passed"


def test_decide_retry_tid_is_fetched_even_when_scan_cursor_passed() -> None:
    """上一轮失败的帖子，即使越过扫描位置也要补抓（可恢复进度）。"""
    c = _crawler()
    action, _ = c._decide(_item(10, 500, last_post_ts=900), 1000, 50, 1000, 100, {10})
    assert action == "fetch"


def test_decide_duplicate_within_same_round() -> None:
    c = _crawler()
    assert c._decide(_item(77, 5000), 0, 0, 0, 0, set())[0] == "fetch"
    action, reason = c._decide(_item(77, 5000), 0, 0, 0, 0, set())
    assert action == "duplicate"
    assert reason == REASON_DUPLICATE


# ---------------------------------------------------------------------------
# rmdown 形态的磁力（正文里没有 magnet URI，只有 rmdown 跳转链接）
# ---------------------------------------------------------------------------
def test_extract_magnets_from_rmdown_link() -> None:
    """rmdown 链接 → 取 hash 后 40 位当 btih。

    实测（2026-12-05，草榴 tid=7536055）：
      详情页 ``magnet:`` 出现 0 次，只有
      ``<a id="rmlink" href="https://www.rmdown.com/link.php?hash=26356a7150c09dbab2880c28aed7b3dc43aa3393f83">``
      这个 hash 是 **43 位**（3 位前缀 + 40 位 btih）。
    用它请求 rmdown 的 download.php 拿回的 magnet 里，btih 与其后 40 位
    **完全一致**（公共后缀长度实测 40）→ 所以直接取后 40 位即可，
    零额外请求。
    """
    from media_platform.t66y.parser import extract_magnets

    html = (
        '<a class="sgreen" id="rmlink" '
        'href="https://www.rmdown.com/link.php?hash=26356a7150c09dbab2880c28aed7b3dc43aa3393f83">'
        "https://www.rmdown.com/link.php?hash=26356a7150c09dbab2880c28aed7b3dc43aa3393f83</a>"
    )
    out = extract_magnets(html)
    assert len(out) == 1, out
    assert out[0] == "magnet:?xt=urn:btih:56A7150C09DBAB2880C28AED7B3DC43AA3393F83", out[0]
    # 必须是 40 位 btih
    assert out[0].split("btih:")[1] == "56A7150C09DBAB2880C28AED7B3DC43AA3393F83"
    assert len(out[0].split("btih:")[1]) == 40


def test_extract_magnets_rmdown_and_direct_dedup() -> None:
    """同一帖既有 magnet URI 又有 rmdown 链接 → 按 btih 去重，不重复。"""
    from media_platform.t66y.parser import extract_magnets

    btih = "56A7150C09DBAB2880C28AED7B3DC43AA3393F83"
    html = (
        f"magnet:?xt=urn:btih:{btih}&dn=abc "
        "<a id=\"rmlink\" href=\"https://www.rmdown.com/link.php?hash=26356a7150c09dbab2880c28aed7b3dc43aa3393f83\">x</a>"
    )
    out = extract_magnets(html)
    assert len(out) == 1, f"应去重成 1 条：{out}"
    assert "dn=abc" in out[0]


def test_extract_magnets_ignores_short_rmdown_hash() -> None:
    """短 hash（不是 40 位 btih）不应产出磁力。"""
    from media_platform.t66y.parser import extract_magnets

    html = '<a href="https://www.rmdown.com/link.php?hash=abc123">x</a>'
    assert extract_magnets(html) == []
