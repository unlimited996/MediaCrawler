# -*- coding: utf-8 -*-
"""草榴社區 CDP 浏览器抓取 —— 命令行入口。

用法（在项目根目录执行）：
    python -m tools.t66y_cdp_cli                       # 抓所有分类（CDP 浏览器）
    python -m tools.t66y_cdp_cli --boards 21,2         # 只抓指定分类
    python -m tools.t66y_cdp_cli --max-categories 3 --max-items 5
    python -m tools.t66y_cdp_cli --list-only           # 只抓列表层（不抓正文，快）
    python -m tools.t66y_cdp_cli --export data/t66y/cdp_records.json

与 `tools/t66y_cli.py`（HTTP 直连增量爬虫）是两条独立链路：
  * t66y_cli      —— httpx 直连，按断点做增量追加；
  * t66y_cdp_cli  —— 驱动本机浏览器（CDP），抓到的结果落 t66y_cdp_* 表。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from media_platform.t66y.cdp_crawler import CdpUnavailableError, T66yCdpCrawler  # noqa: E402
from media_platform.t66y.store_cdp import T66yCdpStore  # noqa: E402


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="草榴社區 CDP 浏览器抓取")
    p.add_argument("--boards", type=str, default="",
                   help="只抓指定分类 fid，逗号分隔，例如 21,2；留空=全部")
    p.add_argument("--max-categories", type=int, default=None,
                   help="本轮最多抓多少个分类（默认取配置，0=不限）")
    p.add_argument("--max-items", type=int, default=None,
                   help="每个分类本轮最多抓多少条（默认取配置，0=不限）")
    p.add_argument("--max-board-pages", type=int, default=None,
                   help="每个分类最多翻几页列表")
    p.add_argument("--list-only", action="store_true",
                   help="只抓列表层，不进详情页（快很多）")
    p.add_argument("--incremental", action="store_true",
                   help="增量模式：从第 1 页扫，连续 N 条已完整入库即停"
                        "（新帖永远在第 1 页）；与 --resume 互斥语义")
    p.add_argument("--enrich-limit", type=int, default=20,
                   help="每轮先补采多少条「空正文/缺磁力」历史条目（0=不补）")
    p.add_argument("--resume", action="store_true",
                   help="从翻页断点续抓（t66y_cdp_category.last_page）；"
                        "全量抓取必备：中断后从上次位置继续，不从头翻")
    p.add_argument("--headless", action="store_true", help="自启浏览器时无头运行")
    p.add_argument("--export", type=str, default="",
                   help="抓取结束后把结果导出到该 JSON 路径")
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    from config import t66y_config

    boards = None
    if args.boards.strip():
        boards = [int(x) for x in args.boards.replace("，", ",").split(",") if x.strip().isdigit()]

    crawler = T66yCdpCrawler(
        board_fids=boards,
        max_categories=(args.max_categories
                        if args.max_categories is not None
                        else t66y_config.T66Y_CDP_MAX_CATEGORIES),
        max_items_per_category=(args.max_items
                                if args.max_items is not None
                                else t66y_config.T66Y_CDP_MAX_ITEMS),
        max_board_pages=(args.max_board_pages
                         if args.max_board_pages is not None
                         else t66y_config.T66Y_CDP_MAX_BOARD_PAGES),
        include_content=not args.list_only and t66y_config.T66Y_CDP_INCLUDE_CONTENT,
        resume=args.resume,
        incremental=args.incremental,
        enrich_limit=args.enrich_limit,
    )
    try:
        stats = await crawler.start()
    except CdpUnavailableError as e:
        print(f"[t66y-cdp] 抓取中止：{e}", file=sys.stderr)
        return 2

    print(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2))

    if args.export:
        store = T66yCdpStore()
        async with store.session() as session:
            if session is None:
                print("[t66y-cdp] 未配置数据库，无法导出", file=sys.stderr)
                return 1
            payload = await export_cdp_records(session, args.export)
            await session.commit()
        print(f"[t66y-cdp] 已导出 {payload['total']} 条 → {args.export}")
        await store.dispose()
    return 0


async def export_cdp_records(session, path: str) -> dict:
    """导出 CDP 抓取结果（分类 + 条目）。"""
    import json
    from datetime import datetime
    from pathlib import Path

    from media_platform.t66y.store_cdp import T66yCdpStore

    store = T66yCdpStore()
    groups = await store.group_by_category(session)
    total, items = await store.query_items(session, page=1, size=5000)
    payload = {
        "generated_at": datetime.now().isoformat(),
        "source": "https://can.tcp.pp.ua/index.php",
        "total": total,
        "categories": groups,
        "records": items,
    }
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    with open(target, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False, indent=2)
    return payload


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n[t66y-cdp] 已中断")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
