# -*- coding: utf-8 -*-
"""草榴正文图片 → **复用现有 S3 推送链路**入库。

设计原则：**不另起一套上传流程**。
现有能力（tools/media_backup.py）已经完整覆盖本需求，直接复用：
  * 配置    —— `active_settings()` 读 s3_config 表（Fernet 解密）
                + `ensure_seed_config()` 写种子配置
  * 数据结构—— `MediaAttachment`（媒体）+ `MediaBackup`（备份任务行）
  * 入队    —— `enqueue_missing()`（扫「有 media_attachment 没 media_backup」的补建）
  * 推送    —— `run_backup_batch()`：远端直取 → 内容寻址去重 → 上传 →
                head_object 校验 → 指数退避（60s × 2^n）
  * 对象键  —— `content_store.canonical_object_key()` 内容寻址规范键
                （emoji/{media_type}/{sha256}{ext}，同内容全站只有一份）

本工具只做两件**接入**的事（不含任何上传逻辑）：
  1. 把 t66y_cdp_item 的图片写成 MediaAttachment 行（数据接入）；
     备份任务由**现有**的 `enqueue_missing()` 补建（已加 t66y 分支）；
  2. 备份成功后把 S3 对象键回写到 t66y_cdp_item.raw_json.s3_images
     （{原站URL: /library/api/s3-backup/object/<object_key>}），
     后端 `_item_dict` 据此把 image_urls 换成 S3 路径 → 前端直接读 S3。

⚠️ media_backup 需要能解密 s3_config 的 secret（Fernet，密钥在
   data/.cookie_key）—— 那个文件**只在服务器上**。本机跑会看到
   `backup_enabled=False`（enqueue_missing 不建任务），这是现有逻辑的
   正确行为，不是 bug；本机只负责抓详情，图片推送在服务器上做。

用法：
  python -m tools.t66y_images_enqueue --status     # 看进度
  python -m tools.t66y_images_enqueue --enqueue-only  # 只入队，不推送
  python -m tools.t66y_images_enqueue                # 入队 + 推送 + 回写
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

#: 目标类型（media_attachment.target_type，String(16) 无枚举约束）
TARGET_TYPE = "t66y"
#: 平台键（决定 object_key 前缀与远端直取时的 Referer）
PLATFORM = "t66y"
#: 前端读取 S3 对象的路径前缀（与 api/routers/s3_backup.py 的路由一致）
S3_PUBLIC_PREFIX = "/library/api/s3-backup/object"


#: URL 后缀 → MIME（内容寻址键靠 mime 决定扩展名，
#: 不给的话规范键会退化成 .bin）
_EXT_MIME = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".gif": "image/gif", ".webp": "image/webp", ".bmp": "image/bmp",
    ".avif": "image/avif", ".svg": "image/svg+xml",
}


def _mime_of(url: str) -> str:
    """按 URL 后缀推断 MIME（CDN 直链通常保留原扩展名）。"""
    path = (url or "").split("?")[0].split("#")[0].lower()
    for ext, mime in _EXT_MIME.items():
        if path.endswith(ext):
            return mime
    return "image/jpeg"


def _sessionmaker():
    """按项目现有的 db_session 配置建 session 工厂（与 media_backup 一致）。

    ⚠️ media_attachment / media_backup / s3_config 三张表**只在生产 PG 里有**
    （本机 SQLite 只有 t66y_cdp_* 那几张），所以这个工具必须跑在 PG 库上。
    用环境变量指过去即可（与项目其它工具一致）：
        CONFIG_DB_TYPE=postgres
        POSTGRES_DB_HOST=... POSTGRES_DB_PORT=... POSTGRES_DB_USER=...
        POSTGRES_DB_PWD=... POSTGRES_DB_NAME=...
    """
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import async_sessionmaker

    db_type = resolve_config_db_type()
    # 注意：项目里的类型名是 "postgres"（不是 "postgresql"）
    if db_type == "postgresql":
        db_type = "postgres"
    if db_type == "sqlite":
        print("⚠️ 当前 CONFIG_DB_TYPE=sqlite —— media_attachment / media_backup / "
              "s3_config 三张表不在 SQLite 里。\n"
              "   请用 CONFIG_DB_TYPE=postgres（及 POSTGRES_DB_* 环境变量）指向生产 PG。")
        return None, None
    engine = get_async_engine(db_type)
    if engine is None:
        return None, None
    return async_sessionmaker(engine, expire_on_commit=False), engine


# ---------------------------------------------------------------------------
# 入队
# ---------------------------------------------------------------------------
async def enqueue_items(session, limit: int) -> Dict[str, int]:
    """把 t66y_cdp_item 的图片写成 MediaAttachment（**只建媒体行**）。

    备份任务的创建交给**现有**的 `media_backup.enqueue_missing()` ——
    它专门扫「有 media_attachment 但没有 media_backup 行」的补建 pending，
    是既有的入队入口，本工具不另起一套。

    幂等：`media_attachment` 有 `uq_media_src(target_type, target_id, source_url)`，
    重复跑不会产生重复行。
    """
    from sqlalchemy import select

    from database.models_v2 import MediaAttachment

    rows = (await session.execute(
        select(
            MediaAttachment.id,
            MediaAttachment.source_url,
            MediaAttachment.target_id,
        ).where(MediaAttachment.target_type == TARGET_TYPE)
    )).all()
    have = {(str(r[1]), int(r[2])) for r in rows}
    known_media = {int(r[0]) for r in rows}

    # 取有图片、且尚未入队的帖子
    from database.models_t66y_cdp import T66yCdpItem

    items = (await session.execute(
        select(
            T66yCdpItem.item_key,
            T66yCdpItem.image_urls,
            T66yCdpItem.title,
        ).where(
            # ⚠️ image_urls 在 SQLite 是 Text（JSON 字符串）、在 PG 是 jsonb，
            # 直接 `!= '[]'` 在 PG 会报 `operator does not exist: jsonb <> varchar`。
            # 用 SQLAlchemy 的 JSON 索引表达式，两边都能跑：
            #   SQLite → json_extract(image_urls, 0) IS NOT NULL
            #   PG     → image_urls ->> 0 IS NOT NULL
            # ⚠️ 索引必须是**整数**：PG 的 `->>` 对数组只能用整数下标
            # （文本键取数组元素返回 NULL），SQLite 同理（`$."0"` 是对象键路径）。
            T66yCdpItem.image_urls.is_not(None),
            T66yCdpItem.image_urls[0].as_string().is_not(None),
        ).order_by(T66yCdpItem.id)
    )).all()

    added = 0
    queued = 0
    for item_key, image_urls, title in items:
        try:
            urls = json.loads(image_urls) if isinstance(image_urls, str) else (image_urls or [])
        except Exception:  # noqa: BLE001
            continue
        for idx, url in enumerate(urls or []):
            url = (url or "").strip()
            if not url or not url.startswith("http"):
                continue
            if (url, int(item_key)) in have:
                continue
            media = MediaAttachment(
                target_type=TARGET_TYPE,
                target_id=int(item_key),
                media_type="image",
                source_url=url,
                mime_type=_mime_of(url),
                storage_type="url",
                source_status="unknown",
                download_status="pending",
                sort_order=idx,
            )
            session.add(media)
            await session.flush()
            have.add((url, int(item_key)))
            added += 1
            if added >= limit:
                await session.commit()
                return {"media_added": added, "queued": queued,
                        "known_media": len(known_media)}
        if added >= limit:
            break
    await session.commit()
    return {"media_added": added, "known_media": len(known_media)}


# ---------------------------------------------------------------------------
# 回写 S3 键
# ---------------------------------------------------------------------------
async def sync_s3_map(session) -> int:
    """把已上传成功的备份行的 object_key 回写到 t66y_cdp_item.raw_json.s3_images。

    只处理 platform='t66y' 且 status='uploaded' 的行；按 source_url 匹配
    到对应帖子，把 {原站URL: /library/api/s3-backup/object/<object_key>} 合并进去。
    """
    from sqlalchemy import select

    from database.models_t66y_cdp import T66yCdpItem
    from database.models_v2 import MediaBackup

    rows = (await session.execute(
        select(MediaBackup.source_url, MediaBackup.object_key, MediaBackup.content_id)
        .where(
            MediaBackup.platform == PLATFORM,
            MediaBackup.status == "uploaded",
            MediaBackup.object_key.is_not(None),
        )
    )).all()
    if not rows:
        return 0

    by_item: Dict[int, Dict[str, str]] = {}
    for source_url, object_key, content_id in rows:
        if not source_url or not object_key:
            continue
        try:
            key = int(content_id)
        except Exception:  # noqa: BLE001
            continue
        by_item.setdefault(key, {})[source_url] = f"{S3_PUBLIC_PREFIX}/{object_key}"
    if not by_item:
        return 0

    changed = 0
    for item_key, mapping in by_item.items():
        item = (await session.execute(
            select(T66yCdpItem).where(T66yCdpItem.item_key == str(item_key))
        )).scalar_one_or_none()
        if item is None:
            continue
        raw = item.raw_json
        if not isinstance(raw, dict):
            raw = {}
        cur = dict(raw.get("s3_images") or {})
        merged = dict(cur)
        merged.update(mapping)
        if merged != cur:
            # ⚠️ 必须**赋一个新 dict**，不能原地改：
            # SQLAlchemy 的 JSON 列默认不做深度比较，原地改（raw["x"]=...）
            # identity 没变 → 不会被标记为 dirty → commit 后库里没变化。
            # （踩过：计数显示写了 1 条，库里查不到。）
            new_raw = dict(raw)
            new_raw["s3_images"] = merged
            item.raw_json = new_raw
            changed += 1
    await session.commit()
    return changed


# ---------------------------------------------------------------------------
# 状态
# ---------------------------------------------------------------------------
async def show_status() -> None:
    maker, engine = _sessionmaker()
    if maker is None:
        print("数据库不可用")
        return
    try:
        async with maker() as session:
            from sqlalchemy import func, select

            from database.models_t66y_cdp import T66yCdpItem
            from database.models_v2 import MediaAttachment, MediaBackup

            total_items = (await session.execute(
                select(func.count()).select_from(T66yCdpItem)
            )).scalar_one()
            with_img = (await session.execute(
                select(func.count()).select_from(T66yCdpItem)
                .where(T66yCdpItem.image_urls.is_not(None),
                       T66yCdpItem.image_urls[0].as_string().is_not(None))
            )).scalar_one()
            media_n = (await session.execute(
                select(func.count()).select_from(MediaAttachment)
                .where(MediaAttachment.target_type == TARGET_TYPE)
            )).scalar_one()
            by_status = (await session.execute(
                select(MediaBackup.status, func.count())
                .where(MediaBackup.platform == PLATFORM)
                .group_by(MediaBackup.status)
            )).all()
            with_s3 = (await session.execute(
                select(func.count()).select_from(T66yCdpItem)
                .where(T66yCdpItem.raw_json["s3_images"].as_string().is_not(None))
            )).scalar_one()

            print("--- 草榴图片 S3 备份进度 ---")
            print(f"  帖子总数            {total_items:,}")
            print(f"  有图片的帖子        {with_img:,}")
            print(f"  已建 media_attachment {media_n:,}")
            for st, n in sorted(by_status, key=lambda x: -x[1]):
                print(f"    备份状态 {st:<10} {n:,}")
            print(f"  已回写 S3 映射的帖子 {with_s3:,}")
    finally:
        if engine is not None:
            await engine.dispose()


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------
async def run(args) -> int:
    maker, engine = _sessionmaker()
    if maker is None:
        print("数据库不可用")
        return 1
    try:
        async with maker() as session:
            # 库为空时写入种子配置（与现有流程一致）
            from tools.media_backup import ensure_seed_config

            seeded = await ensure_seed_config(session)
            if seeded:
                print("  已写入种子 S3 配置（garage）")

            stats = await enqueue_items(session, args.limit or 10 ** 9)
            print(f"  新增 media_attachment {stats['media_added']:,} 行"
                  f"（已有 {stats['known_media']:,} 行）")

        # 备份任务的创建走**现有**入口 enqueue_missing（它会为
        # 「有 media_attachment 但没有 media_backup 行」的补建 pending）
        from tools.media_backup import enqueue_missing

        queued = await enqueue_missing(session, limit=args.batch)
        print(f"  enqueue_missing 补建备份任务：{queued:,} 条")

        if not args.enqueue_only:
            # 推送走现有批处理（含内容寻址去重、上传、head 校验、指数退避）
            from tools.media_backup import run_backup_batch

            res = await run_backup_batch(limit=args.batch, concurrency=args.concurrency)
            print(f"  现有推送流程结果：{res}")

        async with maker() as session:
            changed = await sync_s3_map(session)
            print(f"  回写 S3 映射：{changed:,} 个帖子")
    finally:
        if engine is not None:
            await engine.dispose()
    return 0


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="草榴图片 → 现有 S3 推送链路")
    p.add_argument("--status", action="store_true", help="只看进度")
    p.add_argument("--enqueue-only", action="store_true", help="只入队，不推送")
    p.add_argument("--limit", type=int, default=0, help="本次最多入队多少张图")
    p.add_argument("--batch", type=int, default=100, help="推批处理单批数量")
    p.add_argument("--concurrency", type=int, default=8, help="推批处理并发")
    args = p.parse_args(argv)
    if args.status:
        return asyncio.run(show_status())
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
