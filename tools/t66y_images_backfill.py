# -*- coding: utf-8 -*-
"""高效补入队：把「有图但从未进 media_attachment」的 t66y 帖子图片补建媒体行。

与 t66y_images_enqueue.py 的区别（后者全表扫描 + Python 集合判重，百万级跑不动）：
  本脚本用 SQL ``NOT EXISTS`` 反连接，**只取真正缺失的 (tid, url)**，
  按 fid 过滤、分页推进，避免每次从头扫全表。

入队后备份任务仍由既有 ``enqueue_missing()`` 补建，上传走既有
``run_backup_batch()``；本脚本只负责补 media_attachment 行，不重复造轮子。

用法::

    # 先看缺口（不写库）
    python -m tools.t66y_images_backfill --fid 8 --status

    # 补 fid=8 的 attachment（每批 5000，可重复跑直到 status 归零）
    python -m tools.t66y_images_backfill --fid 8 --limit 5000

    # 补全部缺失板块
    python -m tools.t66y_images_backfill --limit 10000
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
from typing import Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

TARGET_TYPE = "t66y"

_EXT_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".avif": "image/avif", ".svg": "image/svg+xml",
}


def _mime_of(url: str) -> str:
    path = (url or "").split("?")[0].split("#")[0].lower()
    for ext, mime in _EXT_MIME.items():
        if path.endswith(ext):
            return mime
    return "image/jpeg"


def _sessionmaker():
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker

    db_type = resolve_config_db_type()
    if db_type == "postgresql":
        db_type = "postgres"
    if db_type == "sqlite":
        print("需要 CONFIG_DB_TYPE=postgres（media_attachment 只在 PG 里）")
        return None, None
    engine = get_async_engine(db_type)
    if engine is None:
        return None, None
    return async_sessionmaker(engine, expire_on_commit=False), engine


async def status(fid: Optional[int]) -> None:
    from sqlalchemy import text

    maker, engine = _sessionmaker()
    if maker is None:
        return
    try:
        async with maker() as s:
            cond = "and i.category_fid = :fid" if fid else ""
            p = {"fid": fid} if fid else {}
            r = (await s.execute(text(f"""
                with att as (
                    select target_id::bigint tid, source_url
                    from media_attachment where target_type='{TARGET_TYPE}'
                )
                select count(*) as posts,
                       sum(jsonb_array_length(i.image_urls)) as imgs
                from t66y_cdp_item i
                where i.image_urls->>0 is not null
                  and not exists (
                      select 1 from att a where a.tid = i.item_key::bigint)
                  {cond}
            """), p)).one()
            print(f"fid={fid or 'ALL'}: 缺附件帖子={r[0]}, 缺图片={r[1] or 0}")
    finally:
        await engine.dispose()


async def backfill(fid: Optional[int], limit: int) -> int:
    """用 SQL 反连接取缺失 (tid,url)，批量 INSERT ... ON CONFLICT DO NOTHING。"""
    from sqlalchemy import text

    maker, engine = _sessionmaker()
    if maker is None:
        return 0
    cond = "and i.category_fid = :fid" if fid else ""
    p: dict = {"lim": limit}
    if fid:
        p["fid"] = fid
    total = 0
    try:
        # 一次性取全部缺失行（单次快照，避免循环重查时重复取同批）。
        # fid=8 约 37 万行 ≈ 50MB 内存，可接受；全量约 100 万行分批由调用方
        # 按 fid 控制。反连接靠 uq_media_src(target_type,target_id,source_url)。
        async with maker() as s:
            rows = (await s.execute(text(f"""
                with flat as (
                    select i.item_key::bigint as tid,
                           trim(both '"' from CAST(u.url AS TEXT)) as url,
                           (u.ord-1)::int as sort_order
                    from t66y_cdp_item i
                    cross join lateral jsonb_array_elements(i.image_urls)
                        with ordinality as u(url, ord)
                    where i.image_urls->>0 is not null
                      {cond}
                )
                select f.tid, f.url, f.sort_order
                from flat f
                where f.url like 'http%'
                  and not exists (
                      select 1 from media_attachment a
                      where a.target_type='{TARGET_TYPE}'
                        and a.target_id=f.tid and a.source_url=f.url)
            """), p)).all()
        print(f"待补 {len(rows)} 条，开始批量插入")
        # 分批 INSERT ... ON CONFLICT DO NOTHING（幂等）
        vals = [{"tid": tid, "url": url, "order": order, "mime": _mime_of(url)}
                for tid, url, order in rows]
        for i in range(0, len(vals), limit):
            chunk = vals[i:i + limit]
            async with maker() as s:
                await s.execute(text("""
                    insert into media_attachment
                        (target_type, target_id, media_type, source_url,
                         mime_type, storage_type, source_status,
                         download_status, sort_order, ext)
                    values
                        ('t66y', :tid, 'image', :url, :mime, 'url',
                         'unknown', 'pending', :order, '{}'::jsonb)
                    on conflict (target_type, target_id, source_url) do nothing
                """), chunk)
                await s.commit()
            total += len(chunk)
            print(f"  +{len(chunk)}, 累计 {total}/{len(vals)}")
    finally:
        await engine.dispose()
    return total


async def enqueue_backup(fid: Optional[int], batch: int) -> int:
    """把 fid 板块「有 attachment 无 backup」的行补建 pending backup。

    复用既有字段口径（platform/content_id/object_key 中间键），最终对象键
    由上传时的 canonical_object_key 覆盖成 t66y/fid-<fid>/<sha>。
    """
    from sqlalchemy import text

    maker, engine = _sessionmaker()
    if maker is None:
        return 0
    cond = "and i.category_fid = :fid" if fid else ""
    p: dict = {"fid": fid} if fid else {}
    total = 0
    try:
        async with maker() as s:
            rows = (await s.execute(text(f"""
                select a.id, a.target_id, a.source_url, a.mime_type, a.media_type
                from media_attachment a
                join t66y_cdp_item i on i.item_key::bigint = a.target_id
                where a.target_type='t66y'
                  and not exists (
                      select 1 from media_backup b where b.media_id=a.id)
                  {cond}
            """), p)).all()
        print(f"待补 backup {len(rows)} 条")
        vals = []
        for aid, tid, url, mime, mtype in rows:
            fname = url.rsplit("/", 1)[-1].split("?")[0] or f"{aid}.jpg"
            vals.append({
                "media_id": aid, "tid": str(tid),
                "key": f"t66y/{mtype or 'image'}/{tid}/{fname}",
                "url": url, "mime": mime or "image/jpeg",
            })
        for i in range(0, len(vals), batch):
            chunk = vals[i:i + batch]
            async with maker() as s:
                await s.execute(text("""
                    insert into media_backup
                        (media_id, s3_config_id, platform, content_id,
                         media_type, object_key, source_url, mime_type,
                         status, ext)
                    values
                        (:media_id, null, 't66y', :tid, 'image',
                         :key, :url, :mime, 'pending', '{}'::jsonb)
                    on conflict (media_id) do nothing
                """), chunk)
                await s.commit()
            total += len(chunk)
            if (i // batch) % 10 == 0:
                print(f"  +{len(chunk)}, 累计 {total}/{len(vals)}")
    finally:
        await engine.dispose()
    return total


def main(argv: Optional[Sequence[str]] = None) -> int:
    ap = argparse.ArgumentParser(description="t66y 缺失附件高效补入队")
    ap.add_argument("--fid", type=int, default=None, help="只补某个板块 fid")
    ap.add_argument("--limit", type=int, default=5000, help="每批数量")
    ap.add_argument("--status", action="store_true", help="只看缺口不写库")
    ap.add_argument("--enqueue-backup", action="store_true",
                    help="补建 media_backup 而非 attachment")
    args = ap.parse_args(argv)
    if args.status:
        asyncio.run(status(args.fid))
        return 0
    if args.enqueue_backup:
        n = asyncio.run(enqueue_backup(args.fid, args.limit))
        print(f"补 backup 完成：{n} 条")
        return 0
    n = asyncio.run(backfill(args.fid, args.limit))
    print(f"补入队完成：{n} 条")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
