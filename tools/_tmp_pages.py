# -*- coding: utf-8 -*-
"""实证各板块到底抓到过第几页 —— 不用猜。

做法：翻第 N 页，把该页的 tid 拿去库里查。
库里有的比例越高，说明该页确实抓到过 → 可据此恢复 last_page。
"""
import asyncio
import sys

sys.path.insert(0, ".")

from media_platform.t66y.cdp_crawler import CdpBrowserSession
from media_platform.t66y.parser import parse_board_threads

# 被增量重置过的板块
FIDS = [2, 4, 5, 15, 21, 22, 25, 26, 28]
PAGES = [50, 90, 99, 100]


async def main() -> None:
    s = CdpBrowserSession(connect_existing=False)
    await s.start()
    try:
        for fid in FIDS:
            hits = []
            for page in PAGES:
                url = f"https://can.tcp.pp.ua/thread0806.php?fid={fid}&search=&page={page}"
                try:
                    h = await s.fetch_html(url, wait_selector="")
                except Exception as e:  # noqa: BLE001
                    hits.append(f"p{page}:ERR")
                    continue
                items = parse_board_threads(h, url, None)
                if not items:
                    hits.append(f"p{page}:0")
                    continue
                tids = [str(i.tid) for i in items]
                n = await s._count_in_db(fid, tids)
                hits.append(f"p{page}:{n}/{len(tids)}")
            print(f"  fid={fid:<3} " + "  ".join(hits))
    finally:
        await s.stop()


async def _count_in_db(self, fid, tids):
    """查库里有多少个 tid 已在（用 sqlite 本机库即可，同步源）。"""
    import sqlite3

    conn = sqlite3.connect("database/sqlite_tables.db")
    q = ",".join("?" * len(tids))
    n = conn.execute(
        f"select count(*) from t66y_cdp_item where category_fid=? and item_key in ({q})",
        [fid] + tids,
    ).fetchone()[0]
    conn.close()
    return n


CdpBrowserSession._count_in_db = _count_in_db

if __name__ == "__main__":
    asyncio.run(main())
