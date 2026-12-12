# -*- coding: utf-8 -*-
"""存量草榴帖子：补解析正文视频直链，并登记 S3 转储。

为什么需要
----------
`t66y_cdp_item.video_urls` 是 2026-12-12 新增的列。此前入库的 13 万条
（其中约 8600 条正文带 `.mp4`）字段为空 —— 详情页有「就地解析
content_html」的兜底，但**转储需要一条 video_asset 记录**，只靠兜底
永远不会进队列。这个工具就是一次性把存量补齐。

做法（幂等，可反复跑）：
  1. 只扫 `content_html` 里带 `<video` 的行（ilike 命中约 1%），不全表解析；
  2. `extract_videos()` 重新解析 → 回写 `video_urls`；
  3. `enqueue_video(platform="t66y", content_id=tid, ...)` 登记转储
     （同 (platform, content_id) 幂等，重复跑只补候选直链）。

用法：
    python -m tools.t66y_video_backfill              # 只统计，不写库
    python -m tools.t66y_video_backfill --apply      # 回写 + 登记
    python -m tools.t66y_video_backfill --apply --limit 500
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select

from database.models_t66y_cdp import T66yCdpItem
from media_platform.t66y.parser import extract_videos


async def _run(apply: bool, limit: int) -> Dict[str, Any]:
    from media_platform.t66y.store_cdp import T66yCdpStore

    store = T66yCdpStore()
    stats: Dict[str, Any] = {
        "scanned": 0, "parsed": 0, "updated": 0, "enqueued": 0, "failed": 0,
    }
    try:
        async with store.session() as session:
            if session is None:
                raise RuntimeError("数据库不可用（检查 POSTGRES_DB_* / CONFIG_DB_TYPE）")
            stmt = (
                select(T66yCdpItem)
                .where(T66yCdpItem.content_html.ilike("%<video%"))
                .order_by(T66yCdpItem.id)
            )
            if limit > 0:
                stmt = stmt.limit(limit)
            rows: List[T66yCdpItem] = list(
                (await session.execute(stmt)).scalars().all())
            stats["scanned"] = len(rows)

            for row in rows:
                urls = extract_videos(row.content_html or "")
                if not urls:
                    continue
                stats["parsed"] += 1
                if list(row.video_urls or []) != urls:
                    stats["updated"] += 1
                    if apply:
                        row.video_urls = urls
                if not apply:
                    continue
                try:
                    from tools.video_store import enqueue_video

                    vid = await enqueue_video(
                        session, platform="t66y", content_id=str(row.item_key),
                        source_url=urls[0], backup_urls=urls[1:])
                    if vid:
                        stats["enqueued"] += 1
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    print(f"  [warn] tid={row.item_key} 登记失败：{e}", flush=True)
            if not apply:
                await session.rollback()
        return stats
    finally:
        await store.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.t66y_video_backfill",
        description="存量草榴帖子补解析视频直链并登记 S3 转储（默认 dry-run）")
    parser.add_argument("--apply", action="store_true", help="真正写库 + 登记转储")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（0=不限）")
    args = parser.parse_args(argv)

    print(f"== 草榴视频回填（{'写库' if args.apply else 'dry-run'}）==", flush=True)
    stats = asyncio.run(_run(args.apply, args.limit))
    print(
        "扫描 {scanned} 条 / 解析到视频 {parsed} 条 / 需更新 {updated} 条 / "
        "登记 {enqueued} 条 / 失败 {failed} 条".format(**stats), flush=True)
    if not args.apply and stats["updated"]:
        print("（dry-run：加 --apply 才会写库并登记转储）", flush=True)
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
