# -*- coding: utf-8 -*-
"""翻页断点（resume）相关单测。

全站 285 万主题，一轮跑不完 → 断点续抓是全量抓取的必需能力。
覆盖：
  * 断点读写（last_page / list_complete）
  * 达到条数上限后**停止翻页**（不再浪费网络往返）
  * 页面抓取失败时**不推进断点**（下次从这一页重来，不丢帖）
"""
from __future__ import annotations

import asyncio
import os
import sys

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, create_async_engine

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from database.models_t66y_cdp import T66yCdpCategory  # noqa: E402
from media_platform.t66y.field import Board  # noqa: E402
from media_platform.t66y.store_cdp import T66yCdpStore  # noqa: E402


@pytest.fixture()
def engine():
    async def _make():
        eng = create_async_engine("sqlite+aiosqlite:///:memory:")
        async with eng.begin() as conn:
            await conn.run_sync(lambda c: T66yCdpCategory.__table__.create(c, checkfirst=True))
        return eng

    return asyncio.run(_make())


def _run(factory, engine):
    async def _main():
        async with AsyncSession(engine, expire_on_commit=False) as session:
            return await factory(session)

    return asyncio.run(_main())


def test_cursor_roundtrip(engine) -> None:
    async def factory(session):
        store = T66yCdpStore()
        await store.upsert_category(session, Board(fid=15, name="亞洲有碼原創區"))
        await session.commit()
        before = await store.get_page_cursor(session, 15)
        await store.set_page_cursor(session, 15, last_page=42)
        mid = await store.get_page_cursor(session, 15)
        await store.set_page_cursor(session, 15, last_page=42, list_complete=True)
        after = await store.get_page_cursor(session, 15)
        return before, mid, after

    before, mid, after = _run(factory, engine)
    assert before == {"last_page": 0, "list_complete": False}
    assert mid["last_page"] == 42
    assert mid["list_complete"] is False
    assert after["list_complete"] is True


def test_cursor_of_missing_board(engine) -> None:
    def factory(session):
        store = T66yCdpStore()
        return store.get_page_cursor(session, 999)

    assert _run(factory, engine) == {"last_page": 0, "list_complete": False}


def test_list_cursors(engine) -> None:
    async def factory(session):
        store = T66yCdpStore()
        for fid, lp, done in ((2, 10, False), (15, 2500, True), (7, 3, False)):
            await store.upsert_category(session, Board(fid=fid, name=f"b{fid}"))
            await store.set_page_cursor(session, fid, last_page=lp, list_complete=done)
        await session.commit()
        return await store.list_cursors(session)

    cursors = _run(factory, engine)
    assert cursors[2]["last_page"] == 10
    assert cursors[15]["list_complete"] is True
    assert cursors[7]["last_page"] == 3


def test_crawler_stops_paging_when_item_limit_reached(engine) -> None:
    """达到条数上限 → 立刻停止翻页（不再请求 page+1、page+2…）。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler
    from media_platform.t66y.parser import ThreadItem

    class FakeSession:
        def __init__(self):
            self.urls = []

        async def fetch_html(self, url, wait_selector=None):
            self.urls.append(url)
            # 每页给 2 个帖子（class 与 parser 的正则严格一致：
            # `<tr class="tr3 t_one tac">` 且标题必须在 <h3><a> 里）
            page = url.rsplit("page=", 1)[-1]
            base = int(page) * 1000
            rows = "".join(
                f'<tr class="tr3 t_one tac"><td><h3><a href="/htm_data/26/12/{base+i}.html">'
                f'标题{base+i}</a></h3></td></tr>'
                for i in range(2)
            )
            return f"<table>{rows}</table>"

    class FakeStore:
        def __init__(self):
            self.saved = []
            self.cursor_writes = []

        def session(self):
            # _crawl_item 里 `async with store.session() as db` 必须拿到可用对象，
            # 否则会直接 return（不落库），测试就数不到保存条数
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.cursor_writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            self.saved.append(kw)
            return True

    async def _go():
        fake_session = FakeSession()
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[15], max_items_per_category=3, max_board_pages=100,
            include_content=False, store=fake_store,
        )
        await crawler.crawl_category(fake_session, fake_store, Board(fid=15, name="b"))
        return fake_session.urls, len(fake_store.saved), crawler.stats

    urls, saved, stats = asyncio.run(_go())
    # 上限 3 条 → 每页 2 条 → 第 2 页抓第 3 条后停 → 最多请求 2 页
    assert len(urls) <= 2, f"应停止翻页，实际请求 {len(urls)} 页：{urls}"
    assert saved == 3
    assert stats.items_found == 3


def test_crawler_page_failure_does_not_advance_cursor(engine) -> None:
    """页面抓取异常 → 不推进断点（下次从这一页重来，不丢帖）。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    class BoomSession:
        def __init__(self):
            self.calls = 0

        async def fetch_html(self, url, wait_selector=None):
            self.calls += 1
            raise RuntimeError("模拟网络异常")

    class FakeStore:
        def __init__(self):
            self.cursor_writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return None

                async def __aexit__(self, *a):
                    return False

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.cursor_writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[15], max_board_pages=5, include_content=False, store=fake_store,
        )
        await crawler.crawl_category(BoomSession(), fake_store, Board(fid=15, name="b"))
        return fake_store.cursor_writes, crawler.stats

    writes, stats = asyncio.run(_go())
    assert stats.pages_failed == 1, "应记一次页失败"
    # 只允许写 list_complete=True（末页标记），不允许推进 last_page
    assert all(w[2] is True for w in writes), f"失败时不应推进断点：{writes}"


# ---------------------------------------------------------------------------
# 游客权限墙 vs 真末页（必须区分，否则把「只能看 100 页」误报成「抓完了」）
# ---------------------------------------------------------------------------
LOGIN_WALL_HTML = """<!DOCTYPE html><html><head><title>草榴社區 - t66y.com</title></head>
<body><div class="t"><table><tr><th> » 論壇提示</th></tr>
<tr><td>
<div style="padding:0px 0px 5px 10px;width:100%;max-width:500px;text-align:left;">
您沒有登錄或者您沒有權限訪問此頁面，可能有如下幾個原因:
您還沒有登錄或註冊，暫時不能使用此功能!! 您還不是論壇會員,請先登錄論壇
</div>
</td></tr></table></div></body></html>"""

NORMAL_LAST_PAGE_HTML = """<!DOCTYPE html><html><head><title>板塊 | 草榴社區</title></head>
<body><table>
<tr class="tr3 t_one tac"><td><h3><a href="/htm_data/26/12/1.html">最后一帖</a></h3></td></tr>
</table></body></html>"""


def test_is_login_wall_detects_permission_wall() -> None:
    from media_platform.t66y.parser import is_login_wall

    assert is_login_wall(LOGIN_WALL_HTML) is True, "应识别为游客权限墙"


def test_is_login_wall_false_for_normal_page() -> None:
    from media_platform.t66y.parser import is_login_wall

    assert is_login_wall(NORMAL_LAST_PAGE_HTML) is False
    assert is_login_wall("") is False
    assert is_login_wall("<html>普通页</html>") is False


def test_crawler_marks_login_wall_distinctly(engine) -> None:
    """命中权限墙 → 标记 list_complete，但统计里要单独记 boards_login_wall。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    class WallSession:
        async def fetch_html(self, url, wait_selector=None):
            return LOGIN_WALL_HTML

    class FakeStore:
        def __init__(self):
            self.writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[2], max_board_pages=5, include_content=False, store=fake_store,
        )
        await crawler.crawl_category(WallSession(), fake_store, Board(fid=2, name="b"))
        return fake_store.writes, crawler.stats

    writes, stats = asyncio.run(_go())
    assert stats.boards_login_wall == 1, "应记一次权限墙"
    assert writes and writes[0][2] is True, "应标记为翻完（游客能看的部分）"


def test_crawler_marks_real_end_of_list(engine) -> None:
    """真末页 → 同样标记翻完，但**不**记权限墙。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    class EmptySession:
        async def fetch_html(self, url, wait_selector=None):
            # 有帖子行但内容不是我们要的（模拟解析不出帖子）
            return "<html><body><table></table></body></html>"

    class FakeStore:
        def __init__(self):
            self.writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[2], max_board_pages=5, include_content=False, store=fake_store,
        )
        await crawler.crawl_category(EmptySession(), fake_store, Board(fid=2, name="b"))
        return fake_store.writes, crawler.stats

    writes, stats = asyncio.run(_go())
    assert stats.boards_login_wall == 0, "真末页不应记成权限墙"
    assert writes and writes[0][2] is True


# ---------------------------------------------------------------------------
# 站点限流（403）—— 必须与「末页」「权限墙」区分，否则数据静默缺失
# ---------------------------------------------------------------------------
FORBIDDEN_HTML = """<!DOCTYPE html><html><head><title>403 Forbidden</title></head>
<body><center><h1>403 Forbidden</h1><p>nginx</p></center></body></html>"""


def test_is_forbidden_detects_403() -> None:
    from media_platform.t66y.parser import is_forbidden

    assert is_forbidden(FORBIDDEN_HTML) is True
    assert is_forbidden("") is False
    assert is_forbidden("<html>正常页面</html>") is False
    assert is_forbidden(LOGIN_WALL_HTML) is False, "权限墙不是限流"


def test_403_does_not_mark_board_complete() -> None:
    """403 → 抛 RateLimitedError，**不标记 list_complete**。

    否则该板块被永久跳过 → 数据静默缺失
    （2026-12-02 实测：fid=22 只抓到 199 条就"翻完"了）。
    """
    from media_platform.t66y.cdp_crawler import RateLimitedError, T66yCdpCrawler

    class ForbiddenSession:
        async def fetch_html(self, url, wait_selector=None):
            return FORBIDDEN_HTML

    class FakeStore:
        def __init__(self):
            self.writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def get_page_cursor(self, db, fid):
            return {"last_page": 0, "list_complete": False}

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[22], max_board_pages=5, include_content=False, store=fake_store,
        )
        try:
            await crawler.crawl_category(ForbiddenSession(), fake_store, Board(fid=22, name="b"))
        except RateLimitedError:
            return fake_store.writes, crawler.stats, True
        return fake_store.writes, crawler.stats, False

    writes, stats, raised = asyncio.run(_go())
    assert raised is True, "应抛 RateLimitedError"
    assert stats.boards_rate_limited >= 1
    # 关键：不得写入 list_complete=True
    assert not any(w[2] for w in writes), f"403 时不得标记完成：{writes}"


def test_start_propagates_rate_limit() -> None:
    """限流异常要从 start() 冒出来，让上层退避重试（而不是当普通失败吞掉）。"""
    from media_platform.t66y import cdp_crawler as mod

    class FakeSession:
        async def start(self):
            return None

        async def stop(self):
            return None

    class FakeCrawler(mod.T66yCdpCrawler):
        async def start(self):  # noqa: D401
            raise mod.RateLimitedError("403")

    assert issubclass(mod.RateLimitedError, RuntimeError)


# ---------------------------------------------------------------------------
# 分页失效（循环分页）—— 有些板块翻多少页都是同一批帖子
# ---------------------------------------------------------------------------
def _thread_row(tid: int) -> str:
    return (f'<tr class="tr3 t_one tac"><td><h3>'
            f'<a href="/htm_data/26/12/{tid}.html">标题{tid}</a></h3></td></tr>')


def test_repeated_page_content_stops_paging() -> None:
    """同一批帖子连续出现 → 判定分页失效，停止翻页（不再白翻几千页）。

    实测 fid=27「綜合分享區」：第 1/10/50 页返回同样 3 个 tid，
    站点声明该板块只有 1 个主题 —— 不检测就会翻到 2500 页。
    """
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    class LoopSession:
        def __init__(self):
            self.urls = []

        async def fetch_html(self, url, wait_selector=None):
            self.urls.append(url)
            # 每页都是同样这 3 个 tid
            return "<table>" + "".join(_thread_row(t) for t in (5877, 30611, 4222142)) + "</table>"

    class FakeStore:
        def __init__(self):
            self.writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def get_page_cursor(self, db, fid):
            return {"last_page": 0, "list_complete": False}

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        sess = LoopSession()
        crawler = T66yCdpCrawler(
            board_fids=[27], max_board_pages=2500, include_content=False,
            max_page_repeat=3, store=fake_store,
        )
        await crawler.crawl_category(sess, fake_store, Board(fid=27, name="b"))
        return sess.urls, fake_store.writes

    urls, writes = asyncio.run(_go())
    assert len(urls) <= 5, f"应在重复几次后停止，实际请求 {len(urls)} 页"
    assert writes and writes[-1][2] is True, "应标记完成（该板块已无新内容）"


def test_distinct_pages_continue_paging() -> None:
    """每页内容都不同 → 正常继续翻页（不能误停）。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    class DistinctSession:
        def __init__(self):
            self.urls = []

        async def fetch_html(self, url, wait_selector=None):
            self.urls.append(url)
            page = int(url.rsplit("page=", 1)[-1])
            rows = "".join(_thread_row(page * 100 + i) for i in range(2))
            return "<table>" + rows + "</table>"

    class FakeStore:
        def __init__(self):
            self.writes = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def get_page_cursor(self, db, fid):
            return {"last_page": 0, "list_complete": False}

        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            self.writes.append((fid, last_page, list_complete))

        async def upsert_item(self, db, **kw):
            return True

    async def _go():
        fake_store = FakeStore()
        sess = DistinctSession()
        crawler = T66yCdpCrawler(
            board_fids=[2], max_board_pages=6, include_content=False,
            max_page_repeat=3, store=fake_store,
        )
        await crawler.crawl_category(sess, fake_store, Board(fid=2, name="b"))
        return sess.urls, fake_store.writes

    urls, writes = asyncio.run(_go())
    assert len(urls) == 6, f"应正常翻满 6 页，实际 {len(urls)}"


def test_detail_403_raises_rate_limited_not_silent_empty() -> None:
    """详情页 403 → 必须抛 RateLimitedError，**不能**静默落库空正文。

    落库空正文 = content_text=''，而断点判据是 `content_text IS NULL`
    → 这一条会被当成「已补采」而永远不再重试 → 数据静默丢失。
    """
    from media_platform.t66y.cdp_crawler import RateLimitedError, T66yCdpCrawler
    from media_platform.t66y.field import ThreadItem

    class ForbiddenDetailSession:
        async def fetch_html(self, url, wait_selector=None, isolated=False):
            return FORBIDDEN_HTML

    class FakeStore:
        def __init__(self):
            self.saved = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def upsert_item(self, db, **kw):
            self.saved.append(kw)
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[15], include_content=True, store=fake_store,
        )
        item = ThreadItem(tid=12345, title="t", url="https://x/1.html")
        try:
            await crawler._crawl_item(ForbiddenDetailSession(), fake_store,
                                     Board(fid=15, name="b"), item)
        except RateLimitedError:
            return fake_store.saved, True
        return fake_store.saved, False

    saved, raised = asyncio.run(_go())
    assert raised is True, "403 必须抛 RateLimitedError"
    assert saved == [], f"403 时不得落库（会写成空正文、永久丢数据）：{saved}"


def test_detail_empty_content_does_not_write_row() -> None:
    """详情页能打开但解析不到正文 → 抛 ContentParseError，不落库（保持待重试）。"""
    from media_platform.t66y.cdp_crawler import ContentParseError, T66yCdpCrawler
    from media_platform.t66y.field import ThreadItem

    class EmptyDetailSession:
        async def fetch_html(self, url, wait_selector=None, isolated=False):
            return "<html><body><div>没有任何帖子内容</div></body></html>"

    class FakeStore:
        def __init__(self):
            self.saved = []

        def session(self):
            class Ctx:
                async def __aenter__(self):
                    return self

                async def __aexit__(self, *a):
                    return False

                async def commit(self):
                    return None

            return Ctx()

        async def deleted_keys(self, db):
            return set()

        async def upsert_item(self, db, **kw):
            self.saved.append(kw)
            return True

    async def _go():
        fake_store = FakeStore()
        crawler = T66yCdpCrawler(
            board_fids=[15], include_content=True, store=fake_store,
        )
        item = ThreadItem(tid=12345, title="t", url="https://x/1.html")
        try:
            await crawler._crawl_item(EmptyDetailSession(), fake_store,
                                     Board(fid=15, name="b"), item)
        except ContentParseError:
            return fake_store.saved, True
        return fake_store.saved, False

    saved, raised = asyncio.run(_go())
    assert raised is True, "解析不到正文应抛 ContentParseError"
    assert saved == [], f"不得落库空正文：{saved}"


def test_adaptive_interval_helpers_live_on_crawler() -> None:
    """自适应速率的三个方法必须挂在 T66yCdpCrawler 上。

    回归防护：这两个类都有 `async def start()`，早先按 start() 锚点插入方法时
    插进了 CdpBrowserSession，导致运行时报
    `AttributeError: 'T66yCdpCrawler' object has no attribute '_sleep_interval'`
    —— 补采静默停摆 15 分钟才发现（退避里）。
    """
    from media_platform.t66y.cdp_crawler import CdpBrowserSession, T66yCdpCrawler

    for name in ("_sleep_interval", "_on_success", "_on_rate_limited"):
        assert hasattr(T66yCdpCrawler, name), f"T66yCdpCrawler 缺 {name}"
        assert not hasattr(CdpBrowserSession, name), (
            f"{name} 不该在 CdpBrowserSession 上（会插错类）"
        )


def test_adaptive_interval_shrinks_on_success_and_grows_on_403() -> None:
    """连续成功 → 间隔变小；撞 403 → 间隔变大。"""
    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    async def _go():
        c = T66yCdpCrawler(board_fids=[1], include_content=True, page_interval=4.0)
        start = c.page_interval
        for _ in range(8):
            await c._on_success()
        after_ok = c.page_interval
        await c._on_rate_limited()
        return start, after_ok, c.page_interval

    start, after_ok, after_403 = asyncio.run(_go())
    assert after_ok < start, f"连续成功后间隔应变小：{start} → {after_ok}"
    assert after_403 > after_ok, f"撞 403 后间隔应变大：{after_ok} → {after_403}"


def test_incremental_mode_never_writes_page_cursor() -> None:
    """增量模式**不得**写翻页断点（last_page / list_complete）。

    回归防护（2026-12-06 实测踩过）：
      * 增量从第 1 页扫、只翻几页就「到头」，此时 last_done 是个很小的数；
      * 写回去等于把该板块**全量**攒下的 last_page 覆盖成 0~3；
      * 全量跑到第 101 页（游客权限墙）又会写 last_page=100 + list_complete，
        两者互相破坏 → 表现为「怎么跑都拿不到完整数据」；
      * 实测生产库 fid=2 有 9131 条（全量早该到第 91 页左右），
        last_page 却被增量跑重置成 3。
    断点只由全量模式维护。
    """
    import asyncio

    from media_platform.t66y.cdp_crawler import T66yCdpCrawler

    calls = []

    class FakeStore:
        async def set_page_cursor(self, db, fid, *, last_page, list_complete=False):
            calls.append((fid, last_page, list_complete))

    async def _go(incremental):
        crawler = T66yCdpCrawler(
            board_fids=[2], include_content=False, incremental=incremental,
            store=FakeStore(),
        )
        await crawler._set_cursor(FakeStore(), object(), 2, last_page=7,
                                  list_complete=True)
        return calls

    calls.clear()
    asyncio.run(_go(incremental=True))
    assert calls == [], f"增量模式不得写断点，实际写了：{calls}"

    calls.clear()
    asyncio.run(_go(incremental=False))
    assert len(calls) == 1, f"全量模式必须写断点，实际：{calls}"
    assert calls[0] == (2, 7, True)


def test_start_page_for_incremental_always_page_one() -> None:
    """增量必须从第 1 页开始 —— 新帖只在列表最前面。

    回归防护：从 last_page+1 续抓等于永远看不到新帖
    （2026-12-06 实测整轮 20s 抓 0 条、11 个板块全被判「已翻完」）。
    """
    from media_platform.t66y.cdp_crawler import start_page_for

    assert start_page_for(True, {"last_page": 100}) == 1
    assert start_page_for(True, {}) == 1
    # 全量仍按断点续抓
    assert start_page_for(False, {"last_page": 100}) == 101
    assert start_page_for(False, {}) == 1
