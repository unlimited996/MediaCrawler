# -*- coding: utf-8 -*-
"""S3 备份管理 API（P4）。

配置侧（s3_config）：
    GET    /s3-backup/configs            列表（Secret 掩码）
    POST   /s3-backup/configs            新增
    PUT    /s3-backup/configs/{id}       修改（secret 留空=不变）
    DELETE /s3-backup/configs/{id}       删除
    POST   /s3-backup/configs/{id}/toggle {enabled} 启用状态管理
    POST   /s3-backup/configs/{id}/test  连通性测试（落库探测结果）
    POST   /s3-backup/configs/test       保存前试用（不落库）

备份侧（media_backup）：
    GET    /s3-backup/stats              总览
    POST   /s3-backup/run                立即跑一批（后台）
    POST   /s3-backup/retry              重试失败项 {ids?}
    POST   /s3-backup/enqueue-missing    历史媒体入队
    GET    /s3-backup/items              备份记录（筛选/分页）
    POST   /s3-backup/items/{id}/retry   单条重试
    DELETE /s3-backup/items/{id}          删除记录（连同 S3 对象）
    POST   /s3-backup/stories/{id}/backup   把该帖媒体全部入队并立即执行
    GET    /s3-backup/stories/{id}/status   该帖备份进度

访问侧：
    GET    /s3-backup/object/{key}       代理 S3 对象（访问链第三级）
"""
import asyncio
import logging
from typing import Any, Dict, List, Optional

from fastapi import APIRouter, Body, HTTPException, Query, Request
from fastapi.responses import RedirectResponse, Response, StreamingResponse
from sqlalchemy import select

from database.models_v2 import MediaAttachment, MediaBackup, S3Config
from tools.media_backup import active_settings
from .story import _session

from ..service_paths import library_api

router = APIRouter(prefix="/s3-backup", tags=["s3-backup"])

#: 手动触发的批处理任务（同一时刻只跑一个）
_RUN_TASK: Optional[asyncio.Task] = None


# ---------------------------------------------------------------------------
# 配置 CRUD
# ---------------------------------------------------------------------------

def _mask_secret(plain: str) -> str:
    if not plain:
        return ""
    if len(plain) <= 8:
        return plain[:2] + "****"
    return f"{plain[:4]}****{plain[-4:]}"


def _config_out(c: S3Config, secret_plain: str = "") -> Dict[str, Any]:
    return {
        "id": c.id,
        "name": c.name,
        "endpoint": c.endpoint,
        "access_key_id": c.access_key_id,
        "secret_masked": _mask_secret(secret_plain),
        "has_secret": bool(c.secret_cipher),
        "region": c.region,
        "bucket": c.bucket,
        "addressing_style": c.addressing_style or "path",
        "enabled": bool(c.enabled),
        "last_check_at": c.last_check_at.isoformat() if c.last_check_at else None,
        "last_check_ok": c.last_check_ok,
        "last_error": c.last_error,
        "created_at": c.created_at.isoformat() if c.created_at else None,
    }


@router.get("/configs")
async def list_configs():
    """配置列表（Secret 只回掩码，明文永不出现在响应里）。"""
    engine, session = await _session()
    if session is None:
        return {"items": []}
    try:
        from account.crypto import decrypt_text

        rows = (await session.execute(
            select(S3Config).order_by(S3Config.id))).scalars().all()
        return {"items": [_config_out(c, decrypt_text(c.secret_cipher or ""))
                          for c in rows]}
    finally:
        await session.close()
        await engine.dispose()


@router.post("/configs")
async def create_config(payload: Dict[str, Any] = Body(default={})):
    """新增配置。"""
    name = str(payload.get("name") or "").strip()
    endpoint = str(payload.get("endpoint") or "").strip()
    akid = str(payload.get("access_key_id") or "").strip()
    secret = str(payload.get("secret_key") or "").strip()
    if not name or not endpoint or not akid or not secret:
        raise HTTPException(status_code=400,
                            detail="name / endpoint / access_key_id / secret_key 必填")
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        dup = (await session.execute(
            select(S3Config).where(S3Config.name == name))).scalar_one_or_none()
        if dup is not None:
            raise HTTPException(status_code=409, detail=f"配置名 {name} 已存在")
        from account.crypto import encrypt_text

        row = S3Config(
            name=name, endpoint=endpoint, access_key_id=akid,
            secret_cipher=encrypt_text(secret),
            region=str(payload.get("region") or "garage"),
            bucket=str(payload.get("bucket") or "photos"),
            addressing_style=str(payload.get("addressing_style") or "path"),
            enabled=bool(payload.get("enabled", True)),
        )
        session.add(row)
        await session.commit()
        await session.refresh(row)
        from tools.media_backup import invalidate_config_cache

        invalidate_config_cache()
        return _config_out(row, secret)
    finally:
        await session.close()
        await engine.dispose()


@router.put("/configs/{config_id}")
async def update_config(config_id: int, payload: Dict[str, Any] = Body(default={})):
    """修改配置；secret_key 传空串表示不变。"""
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        row = (await session.execute(
            select(S3Config).where(S3Config.id == config_id))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="配置不存在")
        if "name" in payload:
            new_name = str(payload.get("name") or "").strip()
            if new_name and new_name != row.name:
                dup = (await session.execute(
                    select(S3Config).where(S3Config.name == new_name,
                                           S3Config.id != config_id)
                )).scalar_one_or_none()
                if dup is not None:
                    raise HTTPException(status_code=409,
                                        detail=f"配置名 {new_name} 已存在")
                row.name = new_name
        for field in ("endpoint", "access_key_id", "region", "bucket",
                      "addressing_style"):
            if field in payload and payload.get(field):
                setattr(row, field, str(payload.get(field)).strip())
        secret = str(payload.get("secret_key") or "").strip()
        plain = ""
        if secret:
            from account.crypto import encrypt_text, decrypt_text

            row.secret_cipher = encrypt_text(secret)
            plain = secret
        else:
            from account.crypto import decrypt_text

            plain = decrypt_text(row.secret_cipher or "")
        if "enabled" in payload:
            row.enabled = bool(payload.get("enabled"))
        await session.commit()
        await session.refresh(row)
        from tools.media_backup import invalidate_config_cache

        invalidate_config_cache()
        return _config_out(row, plain)
    finally:
        await session.close()
        await engine.dispose()


@router.delete("/configs/{config_id}")
async def delete_config(config_id: int):
    """删除配置（不删除已上传的 S3 对象与备份记录）。"""
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        row = (await session.execute(
            select(S3Config).where(S3Config.id == config_id))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="配置不存在")
        await session.delete(row)
        await session.commit()
        from tools.media_backup import invalidate_config_cache

        invalidate_config_cache()
        return {"success": True, "deleted_id": config_id}
    finally:
        await session.close()
        await engine.dispose()


@router.post("/configs/{config_id}/toggle")
async def toggle_config(config_id: int, payload: Dict[str, Any] = Body(default={})):
    """启用 / 停用。启用后自动把历史媒体补入备份队列。"""
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        row = (await session.execute(
            select(S3Config).where(S3Config.id == config_id))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="配置不存在")
        row.enabled = bool(payload.get("enabled", not row.enabled))
        await session.commit()
        from tools.media_backup import invalidate_config_cache

        invalidate_config_cache()
        if row.enabled:
            # 启用即开始补历史：后台入队 + 立即跑一批
            asyncio.create_task(_enqueue_then_run())
        return {"success": True, "id": config_id, "enabled": row.enabled}
    finally:
        await session.close()
        await engine.dispose()


async def _enqueue_then_run() -> None:
    """历史媒体入队后立刻跑一批（启用配置 / 手动入队共用）。"""
    try:
        from tools.media_backup import enqueue_missing, run_backup_batch

        await enqueue_missing(limit=500)
        await run_backup_batch()
    except Exception as e:
        print(f"[s3-backup] 入队/执行失败: {e}")


@router.post("/configs/{config_id}/test")
async def test_saved_config(config_id: int):
    """测试已保存配置的连通性，结果落库（last_check_ok / last_error）。"""
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        row = (await session.execute(
            select(S3Config).where(S3Config.id == config_id))).scalar_one_or_none()
        if row is None:
            raise HTTPException(status_code=404, detail="配置不存在")
        result = await _test_with_row(row)
        from datetime import datetime, timezone

        row.last_check_at = datetime.now(timezone.utc)
        row.last_check_ok = bool(result.get("ok"))
        row.last_error = None if result.get("ok") else str(result.get("error"))[:500]
        await session.commit()
        return result
    finally:
        await session.close()
        await engine.dispose()


@router.post("/configs/test")
async def test_unsaved_config(payload: Dict[str, Any] = Body(default={})):
    """保存前试用：用表单里的值直接试连，不落库。"""
    from account.crypto import decrypt_text
    from tools.s3_client import S3Settings, test_connection

    secret = str(payload.get("secret_key") or "").strip()
    config_id = payload.get("config_id")
    if not secret and config_id:
        engine, session = await _session()
        try:
            row = (await session.execute(
                select(S3Config).where(S3Config.id == int(config_id))
            )).scalar_one_or_none()
            if row is not None:
                secret = decrypt_text(row.secret_cipher or "")
        finally:
            await session.close()
            await engine.dispose()
    if not secret:
        raise HTTPException(status_code=400, detail="secret_key 必填（或带 config_id 取已存值）")
    settings = S3Settings(
        endpoint=str(payload.get("endpoint") or "").strip(),
        access_key_id=str(payload.get("access_key_id") or "").strip(),
        secret_access_key=secret,
        region=str(payload.get("region") or "garage"),
        bucket=str(payload.get("bucket") or "photos"),
        addressing_style=str(payload.get("addressing_style") or "path"),
    )
    if not settings.endpoint or not settings.access_key_id:
        raise HTTPException(status_code=400, detail="endpoint / access_key_id 必填")
    return await test_connection(settings)


async def _test_with_row(row: S3Config) -> Dict[str, Any]:
    from account.crypto import decrypt_text
    from tools.s3_client import S3Settings, test_connection

    return await test_connection(S3Settings(
        endpoint=row.endpoint or "",
        access_key_id=row.access_key_id or "",
        secret_access_key=decrypt_text(row.secret_cipher or ""),
        region=row.region or "garage",
        bucket=row.bucket or "photos",
        addressing_style=row.addressing_style or "path",
    ))


# ---------------------------------------------------------------------------
# 备份任务
# ---------------------------------------------------------------------------

@router.get("/stats")
async def stats():
    """备份总览（各状态条数 / 已备份体积 / 最近错误）。"""
    from tools.media_backup import backup_stats

    return await backup_stats()


@router.post("/run")
async def run_now(limit: int = Query(20, ge=1, le=200)):
    """立即执行一批备份（后台跑，锁互斥防重入）。"""
    global _RUN_TASK
    if _RUN_TASK is not None and not _RUN_TASK.done():
        return {"started": False, "note": "已有备份任务在运行"}

    async def _bg():
        from tools.media_backup import run_backup_batch

        await run_backup_batch(limit=limit)

    _RUN_TASK = asyncio.create_task(_bg())
    return {"started": True, "limit": limit}


@router.post("/retry")
async def retry(payload: Dict[str, Any] = Body(default={})):
    """重试失败项：{ids: [..]} 指定单条，不带 ids 则全部 failed 重置。

    只处理失败项：已 uploaded 的记录即使被点名也跳过（skipped），
    不会重新下载或覆盖已成功转储的对象。
    """
    from tools.media_backup import retry_failed, run_backup_batch

    ids = payload.get("ids") if isinstance(payload, dict) else None
    if ids is not None and not isinstance(ids, list):
        raise HTTPException(status_code=400, detail="ids 必须是数组")
    res = await retry_failed(ids)
    # 兼容旧版 int 返回（若有其它调用方）
    if isinstance(res, int):
        res = {"reset": res, "healed": 0, "missing": res,
               "skipped": 0, "total": res}
    if res.get("reset"):
        asyncio.create_task(run_backup_batch())
    return res


@router.post("/enqueue-missing")
async def enqueue_missing_api():
    """历史媒体入队（把没有备份记录的媒体补成 pending），后台执行。"""
    asyncio.create_task(_enqueue_then_run())
    return {"started": True}


@router.get("/items")
async def list_items(
    status: Optional[str] = None,
    platform: Optional[str] = None,
    story_id: Optional[int] = None,
    manual: bool = Query(False, description="只看需人工处理的失败项"),
    page: int = Query(1, ge=1),
    page_size: int = Query(20, ge=1, le=200),
):
    """备份记录列表（管理页：待备份 / 失败明细 / 重试入口）。"""
    engine, session = await _session()
    if session is None:
        return {"items": [], "total": 0}
    try:
        from sqlalchemy import func

        q = select(MediaBackup)
        if status:
            q = q.where(MediaBackup.status == status)
        if platform:
            q = q.where(MediaBackup.platform == platform)
        if story_id:
            q = q.where(MediaBackup.story_id == story_id)
        if manual:
            # 自动重试已用尽：状态 failed（后台不再挑它，只能人工重试）
            q = q.where(MediaBackup.status == "failed")
        total = (await session.execute(
            select(func.count()).select_from(q.subquery()))).scalar() or 0
        rows = (await session.execute(
            q.order_by(MediaBackup.id.desc())
            .offset((page - 1) * page_size).limit(page_size)
        )).scalars().all()
        story_ids = {r.story_id for r in rows if r.story_id}
        titles: Dict[int, str] = {}
        if story_ids:
            from database.models_v2 import Story

            titles = {sid: (title or "") for sid, title in (await session.execute(
                select(Story.id, Story.title).where(Story.id.in_(story_ids)))).all()}
        return {
            "items": [_item_out(r, titles.get(r.story_id)) for r in rows],
            "total": total, "page": page, "page_size": page_size,
        }
    finally:
        await session.close()
        await engine.dispose()


def _item_out(r: MediaBackup, story_title: Optional[str] = None) -> Dict[str, Any]:
    ext = dict(r.ext or {})
    retry_count = int(r.retry_count or 0)
    max_retries = int(r.max_retries or 3)
    return {
        "id": r.id,
        "media_id": r.media_id,
        "story_id": r.story_id,
        "story_title": story_title or "",
        "platform": r.platform,
        "content_id": r.content_id,
        "media_type": r.media_type,
        "object_key": r.object_key,
        "object_url": library_api(f"s3-backup/object/{r.object_key}"),
        "source_url": r.source_url,
        "mime_type": r.mime_type,
        "size_bytes": r.size_bytes,
        "status": r.status,
        "retry_count": retry_count,
        "max_retries": max_retries,
        "next_retry_at": r.next_retry_at.isoformat() if r.next_retry_at else None,
        "last_error": r.last_error,
        # 失败明细（界面展示 地址/来源/原因/次数/时间/状态 的依据）
        "last_attempt_at": r.last_attempt_at.isoformat() if r.last_attempt_at else None,
        "manual_required": bool(ext.get("manual_required")) or (
            r.status == "failed" and retry_count >= max_retries),
        "attempts": list(ext.get("attempts") or []),
        "last_fetch_via_proxy": bool(ext.get("last_fetch_via_proxy")),
        "uploaded_at": r.uploaded_at.isoformat() if r.uploaded_at else None,
        "created_at": r.created_at.isoformat() if r.created_at else None,
    }


@router.post("/items/{item_id}/retry")
async def retry_item(item_id: int):
    """单条手动重试：重置为 pending 并立即执行一批。

    已成功（uploaded）的记录不会被重试：返回 skipped=True，前端提示即可。
    """
    from tools.media_backup import retry_failed, run_backup_batch

    res = await retry_failed([item_id])
    if isinstance(res, int):  # 兼容旧返回
        res = {"reset": res, "healed": 0, "missing": res,
               "skipped": 0, "total": res}
    if res.get("reset"):
        asyncio.create_task(run_backup_batch())
    res["skipped"] = bool(res.get("skipped"))
    return res


@router.post("/items/{item_id}/purge")
async def purge_item(item_id: int):
    """手动清理单条备份：删 S3 对象 + 删记录。

    主要用于 orphaned（删帖时 S3 删除失败）的兜底；
    对象仍被其它记录引用时只删记录、保留对象。
    """
    from tools.media_backup import purge_backup_item

    result = await purge_backup_item(item_id)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error") or "清理失败")
    return result


@router.delete("/items/{item_id}")
async def delete_item(item_id: int):
    """删除单条备份记录：连同 S3 对象一起清除。

    对象仍被其它记录引用时只删记录、保留对象；S3 删除失败不阻断
    （记录仍被删除，对象成为桶内孤儿，可重新上传覆盖同键）。
    """
    from tools.media_backup import purge_backup_item

    result = await purge_backup_item(item_id)
    if not result.get("success"):
        raise HTTPException(status_code=404, detail=result.get("error") or "删除失败")
    return result


@router.post("/purge-orphaned")
async def purge_orphaned():
    """清理全部孤立备份（删帖时 S3 删除失败转来的那批）。"""
    from tools.media_backup import retry_orphaned_purges

    return await retry_orphaned_purges(limit=500)


@router.post("/stories/{story_id}/backup")
async def backup_story(story_id: int, run: bool = True):
    """把该帖全部媒体加入备份队列；run=true 时立即执行一批。"""
    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        from sqlalchemy import or_

        from database.models_v2 import SourceSite, StoryChapter
        from tools.media_backup import enqueue_backup, run_backup_batch

        chapters = (await session.execute(
            select(StoryChapter).where(StoryChapter.story_id == story_id)
        )).scalars().all()
        chapter_ids = [c.id for c in chapters]
        site_ids = {c.source_site_id for c in chapters if c.source_site_id}
        site_code: Dict[int, str] = {}
        if site_ids:
            site_code = {s.id: s.code for s in (await session.execute(
                select(SourceSite).where(SourceSite.id.in_(site_ids))
            )).scalars().all()}
        conds = [MediaAttachment.target_type == "story",
                 MediaAttachment.target_id == story_id]
        if chapter_ids:
            conds.append(MediaAttachment.target_type == "chapter")
            conds.append(MediaAttachment.target_id.in_(chapter_ids))
        media = (await session.execute(
            select(MediaAttachment).where(or_(*conds))
        )).scalars().all()
        media_ids = [m.id for m in media]
        # 已入队的不重复计数
        already = {r[0] for r in (await session.execute(
            select(MediaBackup.media_id).where(MediaBackup.media_id.in_(media_ids))
        )).all()} if media_ids else set()
        ch_by_id = {c.id: c for c in chapters}
        queued = 0
        for m in media:
            if m.target_type == "chapter" and m.target_id in ch_by_id:
                c = ch_by_id[m.target_id]
                platform = site_code.get(c.source_site_id) or "unknown"
                content_id = str(c.source_content_id or "")
            else:
                platform, content_id = "story", str(story_id)
            row = await enqueue_backup(session, m, platform, content_id, story_id)
            if row is not None and m.id not in already:
                queued += 1
        await session.commit()
        if run and queued:
            asyncio.create_task(run_backup_batch())
        return {"queued": queued, "media_total": len(media)}
    finally:
        await session.close()
        await engine.dispose()


@router.get("/stories/{story_id}/status")
async def story_status(story_id: int):
    """单帖备份进度（详情页徽标 / 「备份此帖」按钮状态）。"""
    engine, session = await _session()
    if session is None:
        return {"total": 0, "uploaded": 0, "complete": False}
    try:
        from tools.media_backup import story_backup_detail

        return await story_backup_detail(session, story_id)
    finally:
        await session.close()
        await engine.dispose()


# ---------------------------------------------------------------------------
# 存储去重（内容寻址合并重复图片）
# ---------------------------------------------------------------------------

#: 去重后台任务（同一时刻只跑一个）与最近一次运行结果
_DEDUP_TASK: Optional[asyncio.Task] = None
_DEDUP_LAST: Optional[Dict[str, Any]] = None


@router.get("/dedup/report")
async def dedup_report():
    """去重分析报告（只读，随时可跑）：重复组数 / 冗余对象数 / 可收回体积，及分组明细。

    附带上次执行结果（last_run），前端执行后可轮询此处查看进度与结果。
    """
    engine, session = await _session()
    if session is None:
        return {"error": "配置库不可用", "last_run": _DEDUP_LAST}
    try:
        from tools.media_dedup import analyze_duplicates

        rep = await analyze_duplicates(session)
        rep["last_run"] = _DEDUP_LAST
        return rep
    finally:
        await session.close()
        await engine.dispose()


@router.post("/dedup/run")
async def dedup_run(payload: Dict[str, Any] = Body(default={})):
    """执行去重合并。

    :param execute: true 才真正改键 + 删除冗余 S3 对象；缺省/ false 仅返回
                    与报告一致的处理量（dry-run），不改动任何数据。
    删除 S3 对象有风险，故默认只读；前端「执行去重」按钮带 confirm 后传 execute=true。
    """
    global _DEDUP_TASK, _DEDUP_LAST
    if _DEDUP_TASK is not None and not _DEDUP_TASK.done():
        return {"started": False, "note": "已有去重任务在运行"}

    execute = bool(payload.get("execute", False))
    # 用户排除、不应被清理的对象键（UI 里勾掉的单张副本）
    exclude_keys = set(payload.get("exclude_keys") or [])

    async def _bg():
        global _DEDUP_LAST
        from tools.media_dedup import dedup_backups

        engine, session = await _session()
        if session is None:
            _DEDUP_LAST = {"ok": False, "execute": execute,
                           "error": "配置库不可用"}
            return
        try:
            cfg = await active_settings(session)
            if cfg is None or not cfg["settings"].secret_access_key:
                _DEDUP_LAST = {"ok": False, "execute": execute,
                               "error": "未配置可用的 S3 存储"}
                return
            res = await dedup_backups(session, cfg["settings"],
                                     dry_run=not execute,
                                     exclude_keys=exclude_keys or None)
            _DEDUP_LAST = {"ok": True, "execute": execute, **res,
                           "at": _now_iso()}
        except Exception as e:
            _DEDUP_LAST = {"ok": False, "execute": execute,
                           "error": f"{type(e).__name__}: {e}"[:500]}
        finally:
            await session.close()
            await engine.dispose()

    _DEDUP_TASK = asyncio.create_task(_bg())
    return {"started": True, "execute": execute,
            "note": "去重任务已在后台启动" if execute else "仅分析（dry-run）"}


def _now_iso() -> str:
    from datetime import datetime, timezone

    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# S3 对象代理（访问链第三级）
# ---------------------------------------------------------------------------

@router.get("/object/{key:path}")
async def serve_backup_object(key: str, request: Request):
    """读 S3 备份对象（默认 307 到预签名 URL，浏览器直连 S3）。

    群晖这类环境里，容器回源自家公网 S3 会走 NAT 回流：小图（1KB）秒回，
    大图（≥1MB）回 200 但 0 字节、几十秒不吐数据（实测 2MB 图 25s / 0B，
    而本机直连同一对象只要 0.38s）。所以默认让浏览器直连 S3，
    与视频播放同一套按 Host 分流的预签名逻辑。

    签名失败自动退回原来的字节代理；``S3_BACKUP_READ_MODE=proxy``
    可强制代理（排障用）。
    """
    import os

    from api.lib.s3_presign import presign_settings_for
    from tools.media_backup import active_settings
    from tools.s3_client import (
        _guess_type, call, get_client, internal_settings_for,
    )

    engine, session = await _session()
    if session is None:
        raise HTTPException(status_code=503, detail="配置库不可用")
    try:
        cfg = await active_settings(session)
        if cfg is None:
            raise HTTPException(status_code=503, detail="未配置可用的 S3 存储")
        settings: S3Settings = cfg["settings"]

        # 查库拿该对象的真实 mime：很多 emoji 存成 .bin + octet-stream，
        # 预签名时用 ResponseContentType 覆盖，保证浏览器按图片渲染。
        mime = ""
        try:
            row = (await session.execute(
                select(MediaBackup.mime_type).where(
                    MediaBackup.object_key == key).limit(1)
            )).scalar_one_or_none()
            if row:
                mime = str(row)
        except Exception:
            pass
        if not mime or mime == "application/octet-stream":
            # 按扩展名/路径判，不做额外 S3 请求（那会在 NAT 回流环境又卡一次）。
            # 历史表情包是 .bin + octet-stream，实测文件头是 WebP。
            guess = _guess_type(key)
            if guess != "application/octet-stream":
                mime = guess
            elif "/image/" in key or key.lower().endswith(".bin"):
                mime = "image/webp"
            else:
                mime = ""

        if os.getenv("S3_BACKUP_READ_MODE", "presign").strip().lower() != "proxy":
            try:
                # 图片沿用同一个 bucket（photos 等），只切内网 endpoint；
                # 不能用 video_settings()——那个会把桶换成 videos。
                internal = internal_settings_for(settings) or settings
                sign = presign_settings_for(request, settings, internal)
                client = await get_client(sign)
                params = {"Bucket": sign.bucket, "Key": key}
                if mime:
                    params["ResponseContentType"] = mime
                url = await asyncio.to_thread(
                    lambda: client.generate_presigned_url(
                        "get_object", Params=params, ExpiresIn=3600))
                # no-store：防止浏览器缓存已经过期的签名 URL
                return RedirectResponse(
                    url, status_code=307,
                    headers={"Cache-Control": "no-store",
                             "X-Backup-Source": "s3-presigned"})
            except Exception as e:
                logging.getLogger(__name__).warning(
                    "[s3_backup] 预签名失败，回退字节代理：%s: %s",
                    type(e).__name__, str(e)[:160])

        # 回退：原字节代理（大文件边下边吐，不整包读内存）
        try:
            resp = await call(settings, "get_object",
                              Bucket=settings.bucket, Key=key)
        except Exception as e:
            code = ""
            try:
                code = str(e.response.get("Error", {}).get("Code", ""))
            except Exception:
                pass
            if code in ("404", "NoSuchKey"):
                raise HTTPException(status_code=404, detail="备份对象不存在")
            raise HTTPException(status_code=502, detail=f"S3 读取失败: {e}")

        body = resp.get("Body")
        ctype = (mime or resp.get("ContentType")
                 or "application/octet-stream")
        if body is None:
            raise HTTPException(status_code=404, detail="备份对象为空")

        def _iter():
            try:
                while True:
                    chunk = body.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
            finally:
                try:
                    body.close()
                except Exception:
                    pass

        return StreamingResponse(
            _iter(), media_type=ctype,
            headers={"Cache-Control": "public, max-age=86400",
                     "X-Backup-Source": "s3-proxy"})
    finally:
        await session.close()
        await engine.dispose()
