# -*- coding: utf-8 -*-
"""草榴社區 全量抓取运行器（列表层）。

为什么用 Python 而不是 bash 编排：
  Windows 的 Git Bash **fork 极贵** —— 每次 `$(date ...)` 命令替换都要
  fork 一个子 shell。全量抓取要跑近 1 小时、循环里几千次 fork，
  实测 10 分钟就攒到 `fork: Resource temporarily unavailable`，
  runner 直接崩掉、后面的板块全没跑。

为什么**不派生 CLI 子进程**（而是在本进程里直接调爬虫）：
  2026-12-02 实测：runner 用 `subprocess.run` 派生的 CLI 子进程，
  在跑过几个板块后会**连续返回退出码 5**（Windows ERROR_ACCESS_DENIED，
  进程被拒绝创建），且子进程零输出 —— 同一条命令手动跑却完全正常。
  本机进程数已达 330，后台进程派生子进程被系统/安全策略拒绝。
  改成在本进程里直接调 `T66yCdpCrawler`：
    * 不再派生进程 → 没有这个问题；
    * 浏览器连接只建一次 → 省掉每板块 4~15s 的连接开销；
    * 状态、进度、异常都在一个进程里 → 更好观测。

用法：
  python -m tools.t66y_full_crawl                    # 跑到全部板块翻完
  python -m tools.t66y_full_crawl --pages 100        # 每板块每轮最多翻 100 页
  python -m tools.t66y_full_crawl --boards 2,21      # 只抓指定板块
  python -m tools.t66y_full_crawl --rounds 1         # 只跑一轮
  python -m tools.t66y_full_crawl --status           # 只看进度

范围：首页两个栏目分组（cateid=1「BT電影下載」/ cateid=6「草榴休閑區」）
下**全部公开可访问板块**的列表层全量。
站点限制：游客态每板块只能翻前 100 页（第 101 页返回「您沒有登錄…請先登錄論壇」）。
"""
from __future__ import annotations

import argparse
import asyncio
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
LOG = os.path.join(LOG_DIR, "t66y_full_crawl.log")
PROGRESS = os.path.join(LOG_DIR, "t66y_full_crawl.progress")

#: 连接策略：优先复用自启实例（9223），不去连用户的 chrome://inspect 实例（9222）。
#: 9222 需要用户人工批准且批准有时效，每次连接要等 15s 超时才降级。
os.environ.setdefault("T66Y_CDP_PORT", "9223")
os.environ.setdefault("T66Y_CDP_CONNECT_EXISTING", "1")


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


class Logger:
    """同时写文件与控制台。"""

    def __init__(self, path: str) -> None:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        self.path = path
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


def db() -> sqlite3.Connection:
    conn = sqlite3.connect(DB, timeout=30)
    conn.execute("PRAGMA journal_mode=WAL")
    return conn


def list_boards(conn: sqlite3.Connection) -> List[int]:
    rows = conn.execute(
        "select fid from t66y_cdp_category order by sort_order, fid"
    ).fetchall()
    return [int(r[0]) for r in rows]


def is_complete(conn: sqlite3.Connection, fid: int) -> bool:
    r = conn.execute(
        "select list_complete from t66y_cdp_category where fid=?", (fid,)
    ).fetchone()
    return bool(r and r[0])


def progress_lines(conn: sqlite3.Connection) -> List[str]:
    rows = conn.execute(
        "select fid, name, cate_name, last_page, list_complete, thread_count "
        "from t66y_cdp_category order by sort_order, fid"
    ).fetchall()
    total = conn.execute("select count(*) from t66y_cdp_item").fetchone()[0]
    walls = conn.execute(
        "select count(*) from t66y_cdp_category where list_complete=1 and last_page>=100"
    ).fetchone()[0]
    done = sum(1 for r in rows if r[4])
    out = [
        f"--- 抓取进度 @ {_now()} ---",
        f"板块 {len(rows)} 个 | 已翻完 {done} 个 | 库内条目 {total:,} 条 "
        f"| {walls} 个板块触到游客翻页上限(100页)",
    ]
    for fid, name, cate, lp, lc, th in rows:
        flag = "OK" if lc else f"..第{lp}页"
        note = "  (游客上限100页)" if (lc and (lp or 0) >= 100) else ""
        out.append(
            f"  fid={fid:<4} {name:<14} {cate or '-':<12} {flag:<10} "
            f"(站点主题数 {th or 0:,}){note}"
        )
    return out


def write_progress(conn: sqlite3.Connection) -> None:
    try:
        with open(PROGRESS, "w", encoding="utf-8") as f:
            f.write("\n".join(progress_lines(conn)) + "\n")
    except Exception:  # noqa: BLE001
        pass


async def crawl_all(
    log: Logger,
    conn: sqlite3.Connection,
    pages: int,
    boards: str,
    rounds: int,
    max_fail: int,
    backoff: int,
    page_interval: float = 3.0,
) -> None:
    """在**本进程内**跑全量抓取（不派生 CLI 子进程）。

    关键：**只调一次 `crawler.start()`**，让它把全部板块抓完。
    早期版本每个板块调一次 start()，而 `CdpBrowserSession.stop()` 里
    有 `await self._pw.stop()` —— 那是**关闭 Playwright driver**，
    于是第一个板块跑完后 driver 就没了，后面全是
    `Connection closed while reading from the driver`。
    crawler.start() 内部本来就会：
      * 建一次 session（一次连接）、跑一次 discover_categories；
      * 逐板块抓（`crawl_category` 内已有 try/except，单板块失败不影响其它）；
      * 每板块内部按 last_page 断点续抓、遇权限墙标记完成。
    """
    from media_platform.t66y.cdp_crawler import (
        CdpBrowserSession, RateLimitedError, T66yCdpCrawler,
    )
    from media_platform.t66y.store_cdp import T66yCdpStore
    from config import t66y_config

    store = T66yCdpStore()
    log("=== 开始全量抓取（列表层）===")
    log(f"参数：pages={pages} boards={boards or '全部'} rounds={rounds}")
    log("范围：首页两个栏目分组（BT電影下載 / 草榴休閑區）下全部公开可访问板块")
    log("站点限制：游客态每板块只能翻前 100 页（第 101 页起需论坛会员登录）")

    board_fids = None
    if boards:
        board_fids = [int(x) for x in boards.replace("，", ",").split(",") if x.strip()]
        log(f"限定板块：{board_fids}")

    # ⚠️ 整个进程**只建一次 session**，所有轮次共用。
    # `CdpBrowserSession.stop()` 会关闭 Playwright driver，
    # 每轮重建 session → 第二轮起就
    # `Connection closed while reading from the driver`（2026-12-02 实测）。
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
        raise

    try:
        for rnd in range(1, rounds + 1):
            log(f"--- 第 {rnd} 轮 ---")
            crawler = T66yCdpCrawler(
                board_fids=board_fids,
                max_categories=0,          # 不限
                max_board_pages=pages,
                include_content=False,     # 列表层
                resume=True,
                page_interval=page_interval,
                store=store,
            )
            try:
                # 用已有 session 跑这一轮（不建也不销 session）
                stats = await crawler.crawl_boards(session, store)
            except RateLimitedError as e:
                # 站点限流（403）：2026-12-02 实测约半小时后自动恢复。
                # 退避时间要给够，否则重试还是 403、白跑一轮。
                log(f"  站点限流（403）：{e}")
                log(f"  暂停 {backoff}s 后重试（限流通常半小时内恢复；断点已保存）")
                await asyncio.sleep(backoff)
                continue
            except Exception as e:  # noqa: BLE001
                log(f"  本轮异常：{type(e).__name__}: {e}")
                log(f"  暂停 {backoff}s 后重试（断点已保存）")
                await asyncio.sleep(backoff)
                continue

            log(
                f"  本轮结束：分类 {stats.categories_crawled}/{stats.categories_found} "
                f"(失败 {stats.categories_failed}) | 新增 {stats.items_new} "
                f"| 更新 {stats.items_updated} | 跳过(已删除) {stats.items_skipped_deleted} "
                f"| 条目失败 {stats.items_failed} | 页 {stats.pages_opened}(失败 {stats.pages_failed}) "
                f"| 权限墙 {stats.boards_login_wall} | 限流 {stats.boards_rate_limited}"
            )
            write_progress(conn)
            remaining = sum(1 for f in list_boards(conn) if not is_complete(conn, f))
            log(f"进度已刷新（剩余 {remaining} 个板块未翻完）")
            if remaining == 0:
                log("全部板块已翻完，退出")
                break
            if stats.categories_failed or stats.pages_failed:
                log(f"  有失败（分类 {stats.categories_failed} / 页 {stats.pages_failed}），"
                    f"暂停 {backoff}s 后重试")
                await asyncio.sleep(backoff)
            else:
                await asyncio.sleep(2)
    finally:
        await session.stop()

    log("=== 全量抓取结束 ===")
    for line in progress_lines(conn):
        log(line)


def main(argv: Optional[List[str]] = None) -> int:
    p = argparse.ArgumentParser(description="草榴社區 全量抓取运行器")
    p.add_argument("--pages", type=int, default=2500, help="每板块每轮最多翻几页")
    p.add_argument("--boards", type=str, default="", help="只抓指定 fid，逗号分隔")
    p.add_argument("--rounds", type=int, default=100, help="最多跑几轮")
    p.add_argument("--max-fail", type=int, default=3,
                   help="一轮内连续失败多少个板块就退避（0=不退避）")
    p.add_argument("--backoff", type=int, default=60, help="失败退避秒数")
    p.add_argument("--page-interval", type=float, default=3.0,
                   help="列表页间隔秒数（防站点限流 403，默认 3）")
    p.add_argument("--status", action="store_true", help="只看进度")
    args = p.parse_args(argv)

    conn = db()
    if args.status:
        print("\n".join(progress_lines(conn)))
        conn.close()
        return 0

    log = Logger(LOG)
    try:
        asyncio.run(crawl_all(
            log, conn, args.pages, args.boards, args.rounds,
            args.max_fail, args.backoff, args.page_interval,
        ))
    except KeyboardInterrupt:
        log("收到中断，退出（断点已保存，重跑可续抓）")
    finally:
        log.close()
        conn.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
