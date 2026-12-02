# -*- coding: utf-8 -*-
"""t66y 全量抓取的辅助 CLI（供 shell 脚本调用）。

为什么单独一个脚本：全量抓取的 shell 循环里如果每次都
`python - <<EOF` 起一个进程，Windows 的 Git Bash 会 fork 失败
（`fork: Resource temporarily unavailable`）—— 进程/句柄开销累积。
把这个脚本里所有「查库/读进度」的操合并成一个入口，
shell 侧每次循环只起 **一个** python 进程。

用法：
  python -m tools.t66y_crawl_helper boards      # 输出待抓板块 fid 列表
  python -m tools.t66y_crawl_helper progress    # 输出进度摘要
  python -m tools.t66y_crawl_helper remaining   # 输出未翻完板块数
  python -m tools.t66y_crawl_helper done <fid>  # 该板块是否已翻完（1/0）
"""
from __future__ import annotations

import os
import sqlite3
import sys
from datetime import datetime

DB = os.path.join("database", "sqlite_tables.db")


def _conn() -> sqlite3.Connection:
    return sqlite3.connect(DB)


def cmd_boards() -> int:
    with _conn() as c:
        rows = c.execute(
            "select fid from t66y_cdp_category order by sort_order, fid"
        ).fetchall()
    print(",".join(str(r[0]) for r in rows))
    return 0


def cmd_progress() -> int:
    with _conn() as c:
        rows = c.execute(
            "select fid, name, cate_name, last_page, list_complete, thread_count "
            "from t66y_cdp_category order by sort_order, fid"
        ).fetchall()
        total = c.execute("select count(*) from t66y_cdp_item").fetchone()[0]
        walls = c.execute(
            "select count(*) from t66y_cdp_category where list_complete=1 and last_page>=100"
        ).fetchone()[0]
    done = sum(1 for r in rows if r[4])
    print(f"--- 抓取进度 @ {datetime.now():%Y-%m-%d %H:%M:%S} ---")
    print(f"板块 {len(rows)} 个 | 已翻完 {done} 个 | 库内条目 {total:,} 条 "
          f"| 其中 {walls} 个板块触到游客翻页上限(100页)")
    for fid, name, cate, lp, lc, th in rows:
        flag = "✓翻完" if lc else f"…第{lp}页"
        note = "  (游客上限100页)" if (lc and (lp or 0) >= 100) else ""
        print(f"  fid={fid:<4} {name:<14} {cate or '-':<12} {flag:<10} "
              f"(站点主题数 {th or 0:,}){note}")
    return 0


def cmd_remaining() -> int:
    with _conn() as c:
        rows = c.execute("select list_complete from t66y_cdp_category").fetchall()
    print(sum(1 for (lc,) in rows if not lc))
    return 0


def cmd_done(fid: int) -> int:
    with _conn() as c:
        r = c.execute(
            "select list_complete from t66y_cdp_category where fid=?", (fid,)
        ).fetchone()
    print("1" if (r and r[0]) else "0")
    return 0


def main(argv: list[str]) -> int:
    if not argv:
        print(__doc__)
        return 1
    cmd = argv[0]
    if cmd == "boards":
        return cmd_boards()
    if cmd == "progress":
        return cmd_progress()
    if cmd == "remaining":
        return cmd_remaining()
    if cmd == "done" and len(argv) > 1:
        return cmd_done(int(argv[1]))
    print(__doc__)
    return 1


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
