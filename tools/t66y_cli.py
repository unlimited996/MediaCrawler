# -*- coding: utf-8 -*-
"""草榴社區增量爬虫命令行入口。

用法（在项目根目录执行）：
    python -m tools.t66y_cli                          # 抓所有板块（增量）
    python -m tools.t66y_cli --boards 2,16 --max-board-pages 2
    python -m tools.t66y_cli --no-images              # 不下载图片，只存 URL
    python -m tools.t66y_cli --export-only --export data/t66y/records.json

行为：
  * 断点存在 t66y_checkpoint 表（按板块），每轮只追加断点之后的新帖；
  * 进度可恢复：中途失败/被打断，下次运行自动续跑并补抓失败帖子；
  * 每条帖子都写完整结构化字段，末尾可导出 JSON 记录 + 日志。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

# 保证以 `python tools/t66y_cli.py` 直接运行也能 import 到项目包
_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from config import t66y_config  # noqa: E402
from media_platform.t66y import T66yCrawler  # noqa: E402
from media_platform.t66y.exporter import export_all  # noqa: E402
from media_platform.t66y.store import T66yStore  # noqa: E402


def parse_args(argv=None) -> argparse.Namespace:
    p = argparse.ArgumentParser(description="草榴社區（PHPWind）增量爬虫")
    p.add_argument("--boards", type=str, default="",
                   help="只抓指定板块 fid，逗号分隔，例如 2,16；留空=全部")
    p.add_argument("--max-board-pages", type=int, default=None,
                   help="每个板块最多翻几页列表")
    p.add_argument("--max-thread-pages", type=int, default=None,
                   help="每个帖子最多翻几页评论")
    p.add_argument("--max-threads", type=int, default=None,
                   help="每个板块本轮最多抓多少个帖子（剩余留给下一轮）")
    p.add_argument("--no-comments", action="store_true", help="不抓评论")
    p.add_argument("--no-images", action="store_true", help="不下载图片（只存 URL）")
    p.add_argument("--request-interval", type=float, default=None,
                   help="请求最小间隔（秒），默认取配置里的 10s（robots.txt 要求）")
    p.add_argument("--export", type=str, default="",
                   help="抓取结束后把完整结构化记录导出到该 JSON 路径")
    p.add_argument("--export-only", action="store_true",
                   help="只导出已有数据，不抓取")
    p.add_argument("--skip-keywords", type=str, default=None,
                   help="板块名包含这些关键字就跳过，逗号分隔")
    return p.parse_args(argv)


async def run(args: argparse.Namespace) -> int:
    if args.skip_keywords is not None:
        t66y_config.T66Y_SKIP_BOARD_KEYWORDS = args.skip_keywords

    boards = None
    if args.boards.strip():
        boards = [int(x) for x in args.boards.replace("，", ",").split(",") if x.strip().isdigit()]

    if not args.export_only:
        # 建表（幂等）：t66y_* 系列表挂在同一个 Base 上
        try:
            from config.db_config import resolve_config_db_type
            from database.db_session import create_tables

            await create_tables(resolve_config_db_type())
        except Exception as e:  # noqa: BLE001
            print(f"[t66y] 建表失败（继续，可能是已存在）：{e}")

        crawler = T66yCrawler(
            board_fids=boards,
            max_board_pages=args.max_board_pages,
            max_thread_pages=args.max_thread_pages,
            max_threads_per_board=args.max_threads,
            enable_comments=not args.no_comments,
            download_images=not args.no_images,
            request_interval=args.request_interval,
        )
        stats = await crawler.start()
        await crawler.close()
        print(json.dumps(stats.to_dict(), ensure_ascii=False, indent=2))

    if args.export:
        store = T66yStore()
        async with store.session() as session:
            if session is None:
                print("[t66y] 未配置数据库，无法导出", file=sys.stderr)
                return 1
            payload = await export_all(session, args.export)
            await session.commit()
        print(f"[t66y] 已导出 {payload['total']} 条结构化记录 → {args.export}")
        await store.dispose()
    return 0


def main(argv=None) -> int:
    args = parse_args(argv)
    try:
        return asyncio.run(run(args))
    except KeyboardInterrupt:
        print("\n[t66y] 已中断（进度已保存，下次运行会续跑）")
        return 130


if __name__ == "__main__":
    raise SystemExit(main())
