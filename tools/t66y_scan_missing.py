# -*- coding: utf-8 -*-
"""统计草榴各板块列表层有多少条目是「库里没有的」。

用途：补齐抓取前先摸清真实缺口 —— 全站有多少条目需要开详情页。
只抓列表层（--list-only 等价），不落库、不开详情页，代价最小。

用法：
    python -m tools.t66y_scan_missing            # 扫所有板块
    python -m tools.t66y_scan_missing --boards 2,7
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sqlite3
import sys
from typing import Dict, List, Optional, Tuple

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from config import t66y_config  # noqa: E402
from media_platform.t66y.client import T66yClient  # noqa: E402
from media_platform.t66y.field import Board  # noqa: E402
from media_platform.t66y.parser import parse_board_threads  # noqa: E402

DEFAULT_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "database", "sqlite_tables.db",
)
#: 每页条目数（站点列表页固定 30 条/页左右）
PAGE_SIZE = 30


def load_cookies() -> Dict[str, str]:
    """按 http_session 的同一套顺序取 cookie。"""
    env = os.environ.get("T66Y_COOKIES", "").strip()
    if env:
        out = {}
        for part in env.split(";"):
            if "=" in part:
                k, v = part.split("=", 1)
                out[k.strip()] = v.strip()
        if out:
            return out
    path = os.path.join(
        os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
        "data", "t66y", "cookies.json",
    )
    if os.path.exists(path):
        import json
        try:
            with open(path, encoding="utf-8") as f:
                return json.load(f) or {}
        except Exception:  # noqa: BLE001
            pass
    return {}


async def scan(
    boards: List[Tuple[int, str]],
    src_path: str,
    max_pages: int,
    request_interval: float,
    page_interval: float,
) -> Dict[int, Dict[str, int]]:
    import httpx

    conn = sqlite3.connect(f"file:{src_path}?mode=ro", uri=True, timeout=60)
    helper = T66yClient()
    cookies = {**helper.cookies, **load_cookies()}

    # 库里已有的 (fid, item_key)
    have: Dict[int, set] = {}
    for fid, key in conn.execute(
        "SELECT category_fid, item_key FROM t66y_cdp_item"
    ):
        have.setdefault(fid, set()).add(str(key))

    # 库里「有行但正文缺失/详情没扫过」的条目 —— 这些也要重抓
    incomplete: Dict[int, set] = {}
    for fid, key in conn.execute(
        "SELECT category_fid, item_key FROM t66y_cdp_item "
        "WHERE content_text IS NULL OR content_text='' OR raw_json IS NULL "
        "OR json_extract(raw_json,'$.detail_scanned') IS NULL"
    ):
        incomplete.setdefault(fid, set()).add(str(key))

    conn.close()

    stats: Dict[int, Dict[str, int]] = {}
    limits = httpx.Limits(max_connections=4, max_keepalive_connections=2)
    async with httpx.AsyncClient(
        timeout=httpx.Timeout(40.0, connect=15.0),
        follow_redirects=True,
        headers=helper._headers(),
        cookies=cookies,
        verify=False,
        limits=limits,
        trust_env=False,
    ) as client:

        async def get(url: str) -> Optional[str]:
            await asyncio.sleep(request_interval)
            try:
                r = await client.get(url)
            except Exception as e:  # noqa: BLE001
                print(f"    ! 请求异常 {type(e).__name__}: {str(e)[:80]}", flush=True)
                return None
            if r.status_code != 200:
                print(f"    ! HTTP {r.status_code}", flush=True)
                return None
            return r.text

        for fid, name in boards:
            print(f"\n=== fid={fid} {name} ===", flush=True)
            seen_keys: set = set()
            page_keys_prev: set = set()
            repeat = 0
            missing_total = 0
            incomplete_total = 0
            pages = 0
            for page in range(1, max_pages + 1):
                url = (f"{t66y_config.T66Y_BASE_URL}"
                       f"/thread0806.php?fid={fid}&search=&page={page}")
                html = await get(url)
                if html is None:
                    break
                items = parse_board_threads(html, t66y_config.T66Y_BASE_URL,
                                           Board(fid=fid, name=name, url=""))
                if not items:
                    print(f"    第 {page} 页无内容 → 列表到底", flush=True)
                    break
                page_keys = {str(i.tid) for i in items}
                if page_keys == page_keys_prev:
                    repeat += 1
                    if repeat >= 2:
                        print(f"    第 {page} 页与上页内容相同 → 分页失效，停止",
                              flush=True)
                        break
                else:
                    repeat = 0
                page_keys_prev = page_keys
                seen_keys |= page_keys
                pages += 1
                if page > 1:
                    await asyncio.sleep(page_interval)

            have_set = have.get(fid, set())
            inc_set = incomplete.get(fid, set())
            missing = seen_keys - have_set
            # 有行但正文缺失的，也算需要抓
            need_incomplete = (seen_keys & have_set) & inc_set
            missing_total = len(missing)
            incomplete_total = len(need_incomplete)
            print(f"    列表层可见条目: {len(seen_keys)}（扫了 {pages} 页）", flush=True)
            print(f"    库里有条目但正文缺失/详情未扫: {incomplete_total}", flush=True)
            print(f"    ★ 库里完全没有、需抓取: {missing_total}", flush=True)
            stats[fid] = {
                "visible": len(seen_keys),
                "pages": pages,
                "missing": missing_total,
                "incomplete": incomplete_total,
                "have": len(have_set),
            }
    return stats


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="扫描草榴列表层，统计库里缺失的条目")
    p.add_argument("--src", default=DEFAULT_SRC, help="本地 SQLite 路径")
    p.add_argument("--boards", default="", help="限定板块 fid，逗号分隔（默认全部）")
    p.add_argument("--max-pages", type=int, default=100, help="每板块最多扫几页")
    p.add_argument("--request-interval", type=float, default=10.0,
                   help="两次请求最小间隔（秒），默认 10（robots.txt 1/10）")
    p.add_argument("--page-interval", type=float, default=10.0,
                   help="翻页间隔（秒）")
    args = p.parse_args(argv)

    conn = sqlite3.connect(f"file:{args.src}?mode=ro", uri=True, timeout=60)
    rows = list(conn.execute(
        "SELECT fid, name FROM t66y_cdp_category ORDER BY fid"))
    conn.close()
    if args.boards:
        want = {int(x) for x in args.boards.split(",") if x.strip()}
        rows = [(f, n) for f, n in rows if f in want]
    if not rows:
        print("没有可扫的板块", file=sys.stderr)
        return 1

    print(f"扫描 {len(rows)} 个板块，每板块最多 {args.max_pages} 页，"
          f"请求间隔 {args.request_interval}s", flush=True)
    stats = asyncio.run(scan(rows, args.src, args.max_pages,
                              args.request_interval, args.page_interval))

    print("\n" + "=" * 72)
    print(f"{'fid':<5}{'板块':<20}{'列表可见':>10}{'需抓(缺失)':>12}"
          f"{'正文缺失':>10}")
    print("-" * 72)
    tot_missing = tot_incomplete = 0
    for fid, s in sorted(stats.items()):
        name = next((n for f, n in rows if f == fid), "")
        tot_missing += s["missing"]
        tot_incomplete += s["incomplete"]
        print(f"{fid:<5}{str(name)[:18]:<20}{s['visible']:>10,}"
              f"{s['missing']:>12,}{s['incomplete']:>10,}")
    print("-" * 72)
    print(f"{'合计':<25}{'':>10}{tot_missing:>12,}{tot_incomplete:>10,}")
    print(f"\n★ 需要开详情页抓取的条目总数：{tot_missing + tot_incomplete:,}")
    print(f"  按 10s/条估算，约需 {(tot_missing + tot_incomplete) * 10 / 3600:.1f} 小时")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
