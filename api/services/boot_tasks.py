# -*- coding: utf-8 -*-
"""应用启动期的后台引导任务（三个应用共用）。

拆分成 crawler / data 两个独立服务后，各自需要启动的后台任务不一样：

    crawler 服务：抓取执行器（worker）/ 调度器
    data    服务：立场回填、标签库、S3 备份循环、菜谱建表
    单体 main.py ：两者全部（本地开发用）

把这些逻辑集中在这里，避免三份实现漂移。
**所有函数都必须「失败不影响主流程」**：服务起不来的代价远大于某个后台任务缺席。
"""
from __future__ import annotations

import asyncio
import os

import config as config_module


def _log(tag: str, msg: str) -> None:
    print(f"[{tag}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 通用
# ---------------------------------------------------------------------------

def install_loop_exception_handler() -> None:
    """忽略客户端断开引发的 ConnectionResetError（Windows asyncio 会刷屏）。"""

    def _ignore_connection_reset(loop, context):
        exc = context.get("exception")
        if isinstance(exc, (ConnectionResetError, BrokenPipeError)):
            return
        loop.default_exception_handler(context)

    try:
        asyncio.get_running_loop().set_exception_handler(_ignore_connection_reset)
    except Exception as e:
        _log("boot", f"安装事件循环异常处理器失败：{e}")


def start_storage_warmup() -> None:
    """预热存储方式探测缓存，避免第一个打开配置页的用户干等超时。"""
    try:
        from .storage_probe import warmup

        asyncio.create_task(warmup())
    except Exception as e:
        _log("boot", f"存储探测预热失败（不影响 API）：{e}")


# ---------------------------------------------------------------------------
# crawler 服务
# ---------------------------------------------------------------------------

def start_crawler_runtime() -> None:
    """启动抓取运行时：默认由独立 worker 承担，`SCHEDULER_IN_API=1` 时在进程内跑。"""
    try:
        if not config_module.SCHEDULER_ENABLED:
            _log("scheduler", "SCHEDULER_ENABLED=0，执行器未启动"
                              "（手动触发会排队，但没人执行）")
            return
        asyncio.create_task(_start_crawler_runtime_async())
    except Exception as e:
        _log("scheduler", f"启动异常（不影响 API）：{e}")


async def _start_crawler_runtime_async() -> None:
    try:
        if getattr(config_module, "SCHEDULER_IN_API", False):
            from .task_scheduler import task_scheduler

            ok = await task_scheduler.start()
            if ok:
                _log("scheduler", "调度器运行在本进程内（SCHEDULER_IN_API=1）")
            else:
                _log("scheduler", f"启动失败：{task_scheduler.last_error}")
            return

        from .worker_control import ensure_worker, worker_info

        action = ensure_worker(auto_spawn=bool(
            getattr(config_module, "WORKER_AUTO_SPAWN", True)))
        info = worker_info()
        if action == "absent":
            _log("worker", "抓取执行器未运行 → 手动触发会排队等它上线。"
                           "启动方式：python -m worker")
        else:
            _log("worker", f"抓取执行器{'已在运行' if action == 'running' else '已拉起'}"
                           f"（pid={info.get('pid')}），抓取与接口已解耦")
    except Exception as e:
        _log("scheduler", f"启动异常（不影响 API）：{e}")


# ---------------------------------------------------------------------------
# data 服务
# ---------------------------------------------------------------------------

def start_stance_backfill() -> None:
    """评论情感/立场回填：老数据入库时没这些判定，启动补一次。"""
    try:
        from tools.v2_sync import (backfill_comment_sentiments,
                                   backfill_comment_stances)

        async def _bg():
            try:
                n1 = await backfill_comment_sentiments()
                n2 = await backfill_comment_stances()
                if n1 or n2:
                    _log("stance", f"启动回填完成：情感 {n1} 条，立场 {n2} 条")
            except Exception as e:
                _log("stance", f"启动回填失败（不影响使用，查询时按需补齐）：{e}")

        asyncio.create_task(_bg())
    except Exception as e:
        _log("stance", f"回填任务启动失败（不影响 API）：{e}")


def start_stance_library() -> None:
    """态度标签库：库空时写入内置标签并预热进程内缓存。"""
    try:
        from tools.stance import ensure_seeded, load_library

        async def _bg():
            try:
                n = await ensure_seeded()
                lib = await load_library(force=True)
                _log("stance", f"标签库就绪：{n} 个标签，version={lib.get('version')}")
            except Exception as e:
                _log("stance", f"标签库初始化失败（判定时会重试）：{e}")

        asyncio.create_task(_bg())
    except Exception as e:
        _log("stance", f"标签库启动失败（不影响 API）：{e}")


def start_video_batch() -> None:
    """视频转储批处理循环。

    抓取侧只负责「登记 pending」，没有调度器时它会一直躺着不动
    （线上出现过 pending 挂 8 分钟没人处理）。这里每 N 秒捞一批，
    由 video_store 自己的进程内锁保证同一时刻只跑一批。
    """
    try:
        from tools import video_store

        async def _bg():
            interval = int(os.getenv("VIDEO_BATCH_INTERVAL", "20") or 20)
            await asyncio.sleep(10)  # 等服务完全起来
            while True:
                try:
                    res = await video_store.run_video_batch(limit=2)
                    if res.get("processed"):
                        _log("video-batch",
                             f"处理 {res['processed']} 条，成功 {res.get('succeeded', 0)} 条")
                except Exception as e:
                    _log("video-batch", f"批处理异常（继续下一轮）：{e}")
                await asyncio.sleep(interval)

        asyncio.create_task(_bg())
    except Exception as e:
        _log("video-batch", f"启动失败：{e}")


#: 每轮最多把多少张 t66y 图片接入 media_attachment（小于单批上传量，避免 pending 堆积）
T66Y_S3_ENQUEUE_LIMIT = int(os.getenv("T66Y_S3_ENQUEUE_LIMIT", "60"))
#: 每轮最多补建多少条备份任务（小于上传产能，队列才会下降）
MEDIA_BACKUP_ENQUEUE_LIMIT = int(os.getenv("MEDIA_BACKUP_ENQUEUE_LIMIT", "60"))
#: 备份循环间隔（秒）：调小可提高吞吐，但每轮都有固定开销
MEDIA_BACKUP_INTERVAL_SEC = int(os.getenv("MEDIA_BACKUP_INTERVAL_SEC", "60"))


async def t66y_s3_step(engine, phase: str) -> None:
    """t66y 图片接入 S3 备份：只做「建媒体行 / 回写对象键」，不碰上传逻辑。

    这是 S3 备份循环与 t66y 之间的唯一接缝：
      enqueue → t66y_cdp_item.image_urls 写成 MediaAttachment
                （随后 enqueue_missing 才会为它们建 MediaBackup 任务）
      sync    → run_backup_batch 上传成功后，把 object_key 回写 raw_json.s3_images
                （前端 _item_dict 据此把图片切到 S3 路径）

    失败只记日志，绝不影响其它平台的备份，更不影响 API 启动。
    """
    if phase not in ("enqueue", "sync"):
        return
    try:
        from tools.t66y_images_enqueue import enqueue_items, sync_s3_map
        from sqlalchemy.ext.asyncio import AsyncSession

        async with AsyncSession(engine, expire_on_commit=False) as session:
            if phase == "enqueue":
                result = await enqueue_items(session, limit=T66Y_S3_ENQUEUE_LIMIT)
                added = int((result or {}).get("media_added") or 0)
                if added:
                    _log("s3-backup", f"t66y 图片入队 {added} 条")
            else:
                written = int(await sync_s3_map(session) or 0)
                if written:
                    _log("s3-backup", f"t66y S3 映射回写 {written} 条")
    except ImportError as e:
        # 老镜像没有这个模块：跳过即可，不影响既有备份
        _log("s3-backup", f"t66y S3 接入模块不可用（跳过）：{e}")
    except Exception as e:
        _log("s3-backup", f"t66y S3 {phase} 失败（不影响其它备份）："
                          f"{type(e).__name__}: {e}")


def start_s3_backup() -> None:
    """S3 媒体备份：建表 + 种子配置，然后起 60s 循环。"""
    try:
        from tools.media_backup import (ensure_seed_config, enqueue_missing,
                                        retry_orphaned_purges, run_backup_batch)

        async def _bg():
            # 代理协议自检：配成 http:// 而端口其实是 SOCKS5 时给一次明确告警
            try:
                from tools import fetch_proxy as _fp

                await _fp.warn_if_protocol_mismatch()
            except Exception:
                pass
            try:
                from config.db_config import resolve_config_db_type
                from database.db_session import get_async_engine
                from sqlalchemy.ext.asyncio import AsyncSession

                engine = get_async_engine(resolve_config_db_type())
                if engine is None:
                    _log("s3-backup", "非数据库存储，备份功能未启用")
                    return
                try:
                    async with AsyncSession(engine, expire_on_commit=False) as s:
                        seeded = await ensure_seed_config(s)
                    if seeded:
                        _log("s3-backup", "已写入种子配置 garage")
                finally:
                    await engine.dispose()
            except Exception as e:
                _log("s3-backup", f"初始化失败（不影响 API）：{e}")

            while True:
                engine = None
                try:
                    from config.db_config import resolve_config_db_type
                    from database.db_session import get_async_engine

                    db_type = resolve_config_db_type()
                    # t66y 的 media_attachment / media_backup / s3_config 只在 PG 上，
                    # 本机 sqlite 开发模式直接跳过接入步骤（既有备份照跑）
                    if db_type not in (None, "", "sqlite"):
                        engine = get_async_engine(db_type)
                    if engine is not None:
                        # ① t66y 图片 → MediaAttachment（enqueue_missing 才会看到它们）
                        await t66y_s3_step(engine, "enqueue")

                    # ② 入队量必须小于每批上传量，否则 pending 只涨不消
                    # （原来 200 入队 vs 20 上传，队列 10:1 爆炸）
                    await enqueue_missing(limit=MEDIA_BACKUP_ENQUEUE_LIMIT)
                    await run_backup_batch()

                    if engine is not None:
                        # ③ 上传成功的 object_key 回写 t66y_cdp_item.raw_json.s3_images
                        await t66y_s3_step(engine, "sync")
                    await retry_orphaned_purges(limit=50)
                except Exception as e:
                    _log("s3-backup", f"备份循环异常（继续运行）：{e}")
                finally:
                    if engine is not None:
                        try:
                            await engine.dispose()
                        except Exception:
                            pass
                await asyncio.sleep(max(5, MEDIA_BACKUP_INTERVAL_SEC))

        asyncio.create_task(_bg())
    except Exception as e:
        _log("s3-backup", f"启动失败（不影响 API）：{e}")


def start_t66y_boot() -> None:
    """草榴社區：建表幂等（t66y_* 系列表）+ 列类型迁移 + 打印库内统计。"""
    try:
        from sqlalchemy.ext.asyncio import AsyncSession

        from config.db_config import resolve_config_db_type
        from database.db_session import create_tables, get_async_engine

        # 存量表可能还是旧列类型（如 t66y_comment.pid 是 BIGINT，
        # 但主楼锚点是 "tpc"），需要迁移成字符串列。
        # 迁移是同步 IO（SQLite 重建表），放在协程外执行，避免阻塞事件循环。
        try:
            from tools.t66y_migrate import migrate

            changed = migrate()
            if changed:
                _log("t66y", f"表结构迁移完成（{changed} 处）")
        except Exception as e:
            _log("t66y", f"表结构迁移失败（不影响抓取）：{e}")

        async def _bg():
            db_type = resolve_config_db_type()
            await create_tables(db_type)
            engine = get_async_engine(db_type)
            if engine is None:
                _log("t66y", "非数据库存储，草榴数据接口不可用")
                return
            try:
                from sqlalchemy import func, select

                from database.models_t66y import T66yBoard, T66yThread

                async with AsyncSession(engine, expire_on_commit=False) as s:
                    boards = (await s.execute(select(func.count(T66yBoard.id)))).scalar_one()
                    threads = (await s.execute(select(func.count(T66yThread.id)))).scalar_one()
                _log("t66y", f"表就绪：板块 {boards} 个 / 帖子 {threads} 条")
            except Exception as e:
                _log("t66y", f"初始化失败（不影响其它 API）：{e}")
            finally:
                await engine.dispose()

        asyncio.create_task(_bg())
    except Exception as e:
        _log("t66y", f"启动任务创建失败（不影响 API）：{e}")


def start_recipe_boot() -> None:
    """菜谱域：建表幂等 + 打印库内统计。"""
    try:
        from sqlalchemy.ext.asyncio import AsyncSession

        from config.db_config import resolve_config_db_type
        from database.db_session import get_async_engine
        from tools.recipe_import import ensure_schema, verify

        async def _bg():
            engine = get_async_engine(resolve_config_db_type())
            if engine is None:
                _log("recipe", "非数据库存储，菜谱接口不可用")
                return
            try:
                sch = await ensure_schema(engine)
                async with AsyncSession(engine, expire_on_commit=False) as s:
                    rep = await verify(s)
                c = rep["counts"]
                _log("recipe", f"表就绪 {sch['tables']} 张：{c['recipes']} 菜谱 / "
                               f"{c['ingredients']} 配料 / {c['steps']} 步骤 / "
                               f"{c['tagLinks']} 标签关联")
            except Exception as e:
                _log("recipe", f"初始化失败（不影响其它 API）：{e}")
            finally:
                await engine.dispose()

        asyncio.create_task(_bg())
    except Exception as e:
        _log("recipe", f"启动任务创建失败（不影响 API）：{e}")
