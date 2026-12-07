# -*- coding: utf-8 -*-
"""草榴社區 详情层补采（正文 / 磁力 / 图片 / 标签）。

背景：
  列表层抓取只解析板块列表页 —— 有标题、作者、发帖时间、回复数、来源 URL，
  但**正文、图片、标签、磁力链接都在详情页**，列表层拿不到。
  所以列表层 124,304 条数据的 content_text / image_urls / tags / raw_json 全是空。

实测（2026-12-05）：详情页正文 HTML 里**直接就能提取 magnet: URI**
（`magnet:?xt=urn:btih:...`），**不需要额外的 rmdown 解析** ——
一次详情页导航同时拿到正文 + 磁力 + 图片 + 标签。

用法：
  python -m tools.t66y_enrich_content --status          # 看补采进度
  python -m tools.t66y_enrich_content                    # 持续补采（后台跑）
  python -m tools.t66y_enrich_content --max-items 200    # 本轮只补 200 条
  python -m tools.t66y_enrich_content --oldest-first     # 从最老的开始回溯

断点：判据是 `content_text IS NULL`，抓到正文后自动不再被选中，
      中断后重跑即从断点继续，不需要额外进度表。

限流：站点对连续请求会返回 403（实测列表层翻 366 页后触发）。
      这里复用列表层那套：页间隔 + 403 退避 + 不推进断点。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from typing import List, Optional

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DB = os.path.join(ROOT, "database", "sqlite_tables.db")
LOG_DIR = os.path.join(ROOT, "logs")
LOG = os.path.join(LOG_DIR, "t66y_enrich_content.log")

os.environ.setdefault("T66Y_CDP_PORT", "9223")
os.environ.setdefault("T66Y_CDP_CONNECT_EXISTING", "1")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _make_progress_cb(log, log_every: int):
    """进度回调：条数或时间任一达阈值就打印（保证再慢也定期有输出）。"""
    state = {"n": -1, "at": 0.0}

    def _cb(n: int, rec: dict) -> None:
        now = time.monotonic()
        if state["n"] < 0 or (n - state["n"] >= log_every) \
                or (now - state["at"] >= 15):
            state["n"] = n
            state["at"] = now
            title = (rec.get("title") or "")[:38] if rec else ""
            log(f"  已补采 {n:,} 条 | 最新: {title}")

    return _cb


class Logger:
    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.fh = open(path, "a", encoding="utf-8", buffering=1)

    def __call__(self, msg: str) -> None:
        line = f"[{_now()}] {msg}"
        self.fh.write(line + "\n")
        print(line, flush=True)

    def close(self) -> None:
        try:
            self.fh.close()
        except Exception:  # noqa: BLE001
            pass


def status() -> None:
    conn = sqlite3.connect(DB, timeout=30)
    total = conn.execute("select count(*) from t66y_cdp_item").fetchone()[0]
    got = conn.execute(
        "select count(*) from t66y_cdp_item where content_text is not null"
    ).fetchone()[0]
    mag = 0
    for (rj,) in conn.execute(
        "select raw_json from t66y_cdp_item where raw_json is not null"
    ):
        try:
            if json.loads(rj).get("magnet_links"):
                mag += 1
        except Exception:  # noqa: BLE001
            continue
    print(f"--- 详情补采进度 @ {_now()} ---")
    print(f"  总条目 {total:,}")
    print(f"  已有正文 {got:,} ({got*100//max(total,1)}%)")
    print(f"  已有磁力 {mag:,} ({mag*100//max(total,1)}%)")
    print(f"  待补采   {total-got:,}")
    # 按板块看
    rows = conn.execute("""
      select category_fid, max(category_name), count(*),
             sum(case when content_text is not null then 1 else 0 end)
      from t66y_cdp_item group by category_fid order by category_fid
    """).fetchall()
    for fid, name, cnt, done in rows:
        print(f"    fid={fid:<4} {name:<14} {done:>6,}/{cnt:<6,} ({done*100//max(cnt,1)}%)")
    conn.close()


async def run(args: argparse.Namespace) -> int:
    from config import t66y_config
    from media_platform.t66y.cdp_crawler import (
        CdpBrowserSession, RateLimitedError, T66yCdpCrawler,
    )
    from media_platform.t66y.store_cdp import T66yCdpStore

    store = T66yCdpStore()
    log = Logger(LOG)
    try:
        log("=== 开始详情层补采（正文 + 磁力 + 图片 + 标签）===")
        log(f"参数：page_interval={args.page_interval} max_items={args.max_items} "
            f"newest_first={not args.oldest_first}")

        session = CdpBrowserSession(
            host=t66y_config.T66Y_CDP_HOST,
            port=t66y_config.T66Y_CDP_PORT,
            headless=t66y_config.T66Y_CDP_HEADLESS,
            connect_existing=t66y_config.T66Y_CDP_CONNECT_EXISTING,
            nav_timeout=t66y_config.T66Y_CDP_NAV_TIMEOUT,
        )
        try:
            await session.start()
        except Exception as e:  # noqa: BLE001
            log(f"浏览器会话启动失败：{type(e).__name__}: {e}")
            return 1

        cat_fids = None
        if args.boards:
            cat_fids = [int(x) for x in args.boards.replace("，", ",").split(",") if x.strip()]
            log(f"限定板块：{cat_fids}")

        try:
            # 整个进程只建一次 session（多轮共用，避免 driver 被 stop 掉）
            while True:
                crawler = T66yCdpCrawler(
                    board_fids=cat_fids,
                    include_content=True,
                    resume=True,
                    page_interval=args.page_interval,
                    store=store,
                )
                started = time.time()
                try:
                    done = await crawler.enrich_missing_content(
                        session, store,
                        batch=args.batch,
                        max_items=args.max_items,
                        newest_first=not args.oldest_first,
                        category_fids=cat_fids,
                        concurrency=args.concurrency,
                        # ⚠️ 原来用 `n % log_every == 0` 判定打印：
                        #   n 是**累计成功数**，失败多时它长期停在 1~19 → 永远打不出；
                        #   而且并发分支以前整批才回调一次 → 要 5 分钟才有输出。
                        # 改成「条数 或 时间」双阈值：**再慢也最多 15 秒一条进度**。
                        progress_cb=_make_progress_cb(log, args.log_every),
                    )
                except RateLimitedError as e:
                    log(f"站点限流（403）：{e}")
                    log(f"暂停 {args.backoff}s 后重试（限流通常 20~40 分钟恢复；断点已保存）")
                    await asyncio.sleep(args.backoff)
                    continue
                except Exception as e:  # noqa: BLE001
                    log(f"本轮异常：{type(e).__name__}: {e}")
                    log(f"暂停 {args.backoff}s 后重试（断点已保存）")
                    await asyncio.sleep(args.backoff)
                    continue

                elapsed = time.time() - started
                rate = done / elapsed if elapsed else 0
                log(f"本轮补采完成 {done:,} 条（{elapsed:.0f}s，{rate:.2f} 条/s）")
                log(f"  失败 {crawler.stats.items_failed} 条")
                if done == 0:
                    log("没有待补采的帖子了，退出")
                    break
                if args.max_items and done >= args.max_items:
                    log(f"达到本轮上限 {args.max_items} 条，退出")
                    break
                await asyncio.sleep(2)
        finally:
            await session.stop()
    finally:
        log.close()
    return 0


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="草榴社區 详情层补采")
    p.add_argument("--page-interval", type=float, default=3.0,
                   help="详情页之间的间隔秒数（防限流，默认 3）")
    p.add_argument("--max-items", type=int, default=0, help="本轮最多补采多少条（0=不限）")
    p.add_argument("--batch", type=int, default=100, help="每次从库里取多少条待补")
    p.add_argument("--boards", type=str, default="", help="只补指定板块 fid，逗号分隔")
    p.add_argument("--backoff", type=int, default=60, help="限流/异常退避秒数")
    p.add_argument("--log-every", type=int, default=20, help="每 N 条打一条进度")
    p.add_argument("--concurrency", type=int, default=1,
                   help="并发协程数（每个协程独占一个标签页；>1 会更快但更易触发限流）")
    p.add_argument("--oldest-first", action="store_true", help="从最老的帖子开始回溯")
    p.add_argument("--status", action="store_true", help="只看进度")
    args = p.parse_args(argv)

    if args.status:
        status()
        return 0
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
