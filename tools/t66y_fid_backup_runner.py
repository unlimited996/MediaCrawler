# -*- coding: utf-8 -*-
"""按板块 fid 定向跑 media_backup 转储（下载图床 → 内容寻址 → 上传 S3）。

与通用 run_backup_batch 的区别：后者按 backup.id asc 取，历史 pending 会
挡在前面；本脚本只取指定 fid 板块的 pending，便于分批验证与推进。

复用既有 backup_one（已含：直连失败走 T66Y_IMAGE_FETCH_PROXY 代理回退、
canonical_object_key 分区 t66y/fid-<fid>/、上传后 head 校验）。

用法::

    python -m tools.t66y_fid_backup_runner --fid 8 --limit 200 --concurrency 16
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)


def _sessionmaker():
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker

    db_type = resolve_config_db_type()
    if db_type == "postgresql":
        db_type = "postgres"
    engine = get_async_engine(db_type)
    if engine is None:
        return None, None
    return async_sessionmaker(engine, expire_on_commit=False), engine


async def run(fid: int, limit: int, concurrency: int) -> dict:
    from sqlalchemy import select
    from database.models_v2 import MediaBackup
    from database.models_t66y_cdp import T66yCdpItem
    from tools.media_backup import backup_one, active_settings

    maker, engine = _sessionmaker()
    if maker is None:
        return {"error": "no_db"}
    stats = {"picked": 0, "ok": 0, "fail": 0}
    try:
        async with maker() as s:
            cfg = await active_settings(s)
            if cfg is None or not cfg["settings"].secret_access_key:
                return {"error": "no_config"}
            keys = (await s.execute(
                select(T66yCdpItem.item_key)
                .where(T66yCdpItem.category_fid == fid)
            )).scalars().all()
            keys = set(str(k) for k in keys)
            rows = (await s.execute(
                select(MediaBackup.id).where(
                    MediaBackup.platform == "t66y",
                    MediaBackup.status == "pending",
                    MediaBackup.content_id.in_(keys),
                ).order_by(MediaBackup.id.asc()).limit(limit)
            )).scalars().all()
        stats["picked"] = len(rows)
        sem = asyncio.Semaphore(concurrency)

        async def work(rid: int) -> bool:
            async with sem:
                async with maker() as s2:
                    r = (await s2.execute(
                        select(MediaBackup).where(MediaBackup.id == rid)
                    )).scalar_one_or_none()
                    if r is None:
                        return False
                    try:
                        ok, _ = await backup_one(s2, r, cfg["settings"])
                        return ok
                    except Exception:
                        return False

        results = await asyncio.gather(*[work(i) for i in rows],
                                       return_exceptions=True)
        for r in results:
            if r is True:
                stats["ok"] += 1
            else:
                stats["fail"] += 1
    finally:
        await engine.dispose()
    return stats


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="按 fid 定向转储 t66y 图片")
    ap.add_argument("--fid", type=int, required=True)
    ap.add_argument("--limit", type=int, default=200)
    ap.add_argument("--concurrency", type=int, default=16)
    args = ap.parse_args(argv)
    r = asyncio.run(run(args.fid, args.limit, args.concurrency))
    print(r)
    return 0 if not r.get("error") else 1


if __name__ == "__main__":
    raise SystemExit(main())
