# -*- coding: utf-8 -*-
"""给**已转储但没封面**的视频补生成封面。

背景：封面是 2026-12-12 之后才在转储流程里加的（抽第 1 秒一帧上传成
`xxx-cover.jpg`）。之前转储完成的记录没有 `ext.cover_key`，详情页就一直是
灰底 + 胶片图标 —— 而小红书能显示封面是因为它本来就有笔记配图。

做法：从 S3 把已转储的对象取回临时目录 → ffmpeg 抽帧 → 上传成同名
`-cover.jpg` → 写回 `ext.cover_key`。**不重新下载源站**，不碰视频对象本身。

用法：
    python -m tools.video_covers              # 只统计
    python -m tools.video_covers --apply      # 真正生成并上传
    python -m tools.video_covers --apply --limit 20 --platform t66y
"""
from __future__ import annotations

import argparse
import asyncio
import shutil
import sys
import tempfile
import time
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import select

from database.models_v2 import VideoAsset


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


async def _targets(session, platform: str, limit: int) -> List[VideoAsset]:
    stmt = (select(VideoAsset)
            .where(VideoAsset.platform == platform,
                   VideoAsset.status == "uploaded",
                   VideoAsset.object_key.isnot(None))
            .order_by(VideoAsset.id.desc()))
    if limit > 0:
        stmt = stmt.limit(limit)
    rows = list((await session.execute(stmt)).scalars().all())
    return [r for r in rows if not (r.ext or {}).get("cover_key")]


async def run(*, apply: bool, limit: int, platform: str) -> Dict[str, Any]:
    from media_platform.t66y.store_cdp import T66yCdpStore
    from tools import video_store
    from tools.s3_client import call, upload_file

    store = T66yCdpStore()
    stats = {"targets": 0, "done": 0, "skipped": 0, "failed": 0}
    started = time.monotonic()
    try:
        async with store.session() as session:
            if session is None:
                raise RuntimeError("数据库不可用")
            rows = await _targets(session, platform, limit)
            stats["targets"] = len(rows)
            _log(f"待补封面 {len(rows)} 条（{platform}，已转储且无 cover_key）")
            if not rows or not apply:
                return stats

            # 用**行里记录的桶**取对象：`video_target()` 会重新推导目标，
            # 当它判定"videos 桶不可建"时会回退到 photos/videos/ 前缀，
            # 与历史对象的真实位置（bucket=videos, key=t66y/...）不一致 → 403。
            try:
                settings, _ = await video_store.video_settings(
                    session, bucket=rows[0].bucket, internal=True)
            except Exception as e:  # noqa: BLE001
                _log(f"内网 endpoint 不可用，按公网继续：{str(e)[:100]}")
                settings, _ = await video_store.video_settings(
                    session, bucket=rows[0].bucket, internal=False)
            for row in rows:
                tmp_dir = Path(tempfile.mkdtemp(prefix="mc_cover_"))
                try:
                    video = tmp_dir / "v.mp4"
                    await call(settings, "download_file", Bucket=row.bucket,
                               Key=row.object_key, Filename=str(video))
                    cover = tmp_dir / "cover.jpg"
                    if not await video_store._extract_cover(video, cover):
                        stats["skipped"] += 1
                        _log(f"  - #{row.id} 抽帧失败（跳过）")
                        continue
                    cover_key = video_store.cover_key_for(str(row.object_key))
                    await upload_file(settings, str(cover), cover_key, "image/jpeg")
                    ext = dict(row.ext or {})
                    ext["cover_key"] = cover_key
                    row.ext = ext
                    await session.commit()
                    stats["done"] += 1
                    if stats["done"] % 10 == 0:
                        _log(f"  已补 {stats['done']}/{len(rows)}")
                except Exception as e:  # noqa: BLE001
                    stats["failed"] += 1
                    _log(f"  ! #{row.id} 失败：{type(e).__name__}: {str(e)[:120]}")
                finally:
                    shutil.rmtree(tmp_dir, ignore_errors=True)
        stats["elapsed_sec"] = round(time.monotonic() - started, 1)
        return stats
    finally:
        await store.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.video_covers",
        description="给已转储但缺封面的视频补生成封面")
    parser.add_argument("--apply", action="store_true", help="真正生成并上传")
    parser.add_argument("--limit", type=int, default=0)
    parser.add_argument("--platform", default="t66y")
    args = parser.parse_args(argv)

    _log(f"== 补封面（{args.platform}，{'写库' if args.apply else 'dry-run'}）==")
    stats = asyncio.run(run(apply=args.apply, limit=args.limit,
                            platform=args.platform))
    print("\n===== 结果 =====", flush=True)
    print(f"待补 {stats['targets']} 条，成功 {stats['done']}，"
          f"抽帧失败 {stats['skipped']}，出错 {stats['failed']}，"
          f"耗时 {stats.get('elapsed_sec', 0)}s")
    if not args.apply:
        print("（dry-run：加 --apply 才会生成并上传）")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
