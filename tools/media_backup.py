# -*- coding: utf-8 -*-
"""媒体自动备份服务（P4）：把帖子关联的图片/视频推到 S3 兼容存储。

访问链（与 API 层约定，顺序不可变）：
    1. 本地缓存   /api/data/raw/...（已下载到 DATA_DIR 的文件）
    2. 平台远程    source_url（CDN 防盗链/签名过期会裂图）
    3. S3 备份    /api/s3-backup/object/{object_key}

对象键保留本地目录语义：``{platform}/{media_type}/{content_id}/{filename}``，
即按平台、文件类型分文件夹，帖子删除后仍可按 key 取回。

可靠性：
- **入库前内容校验**：先算 sha256，查内容寻址仓库（tools/content_store.py）。
  命中已入库对象（表情包库 / 其它帖子的同图）就只改 object_key 引用，不再上传；
  未命中则直接上传到 emoji/{media_type}/{sha256}{ext} 规范键，后续同内容天然命中。
  这样 S3 里同一份内容永远只有一个对象，从源头避免冗余。
- 每张媒体一行 media_backup（uq media_id 幂等），pending → uploaded / failed
- 失败指数退避（60s × 2^n，最多 max_retries 次），耗尽转 failed 待手动重试
- 本地文件没了自动从 source_url 直取（httpx，带平台 Referer）
- **取回失败自动换出口**：直连失败（连接层故障 / 403 / 5xx / 防盗链页）时
  改用 FETCH_PROXY 通用代理重试一次，同一轮「直连+代理」仍只算一次尝试；
  单条最多 3 次尝试，到顶转 failed 且 ext.manual_required=true（需人工处理），
  失败明细（地址 / 来源 / 原因 / 次数 / 时间 / 状态）留在记录与 ext.attempts 里
- 上传后 head_object 校验大小，不一致按失败处理
"""
from __future__ import annotations

import asyncio
import hashlib
import os
import time
from pathlib import Path
from typing import Any, Dict, List, Optional, Tuple

from sqlalchemy import select

from database.models_v2 import MediaAttachment, MediaBackup, S3Config
from tools import fetch_proxy as _fetch_proxy
from tools.content_store import MAX_INLINE_HASH_BYTES

#: 启动时种子的默认配置（用户提供的 garage 实例）
SEED_S3_CONFIG: Dict[str, str] = {
    "name": "garage",
    "endpoint": "http://www.joyeuse.cn:3900",
    "access_key_id": "GK563d29829d5df54f3b0980b1",
    "secret_key": "7662debca53fa26135b49c172ed78029b7857f742287dd3bb37aa825dea76dbd",
    "region": "garage",
    "bucket": "photos",
    "addressing_style": "path",
}

#: 远端直取的体积上限（视频偏大，给 300MB）
_MAX_REMOTE_BYTES = 300 * 1024 * 1024
#: 单批处理数量 / 批内并发（环境变量可调；每次取用时读，改配置重启即生效）
#: 之前写死 100/8，实测吞吐被"必然失败的直连超时"吃掉，调参只能改代码。
BATCH_LIMIT_ENV = "MEDIA_BACKUP_BATCH_LIMIT"
BATCH_CONCURRENCY_ENV = "MEDIA_BACKUP_CONCURRENCY"
#: 队列调度顺序：newest=新图优先（默认），oldest=老积压优先
BATCH_ORDER_ENV = "MEDIA_BACKUP_ORDER"
_DEFAULT_BATCH_LIMIT = 100
_DEFAULT_BATCH_CONCURRENCY = 8


def batch_params() -> Tuple[int, int]:
    """(每批条数, 批内并发)，从环境变量读，非法值回退默认。"""
    def _int(name: str, default: int) -> int:
        raw = (os.getenv(name) or "").strip()
        try:
            val = int(raw)
        except (TypeError, ValueError):
            return default
        return val if val > 0 else default

    return (_int(BATCH_LIMIT_ENV, _DEFAULT_BATCH_LIMIT),
            _int(BATCH_CONCURRENCY_ENV, _DEFAULT_BATCH_CONCURRENCY))


def batch_order() -> str:
    """调度顺序：newest（默认）/ oldest。"""
    raw = (os.getenv(BATCH_ORDER_ENV) or "").strip().lower()
    return "oldest" if raw == "oldest" else "newest"


def order_columns():
    """返回 `_due_rows` 的排序表达式。

    新图优先（默认）：按「最近一次动静」倒序 —— `COALESCE(last_attempt_at, created_at)`。
    这样**刚入库的图**和**刚失败要重试的项**都排在前面，老积压（多半是死链）
    沉到尾部，不会把新图饿死；纯按 created_at 倒序会让重试项永远排不上。
    """
    from sqlalchemy import func

    if batch_order() == "oldest":
        return (MediaBackup.id.asc(),)
    return (func.coalesce(MediaBackup.last_attempt_at,
                          MediaBackup.created_at).desc(),)
#: 退避基数（秒）：60 × 2^retry_count
_RETRY_BACKOFF_SEC = 60

#: 配置缓存（10s TTL）：v2_sync 每个媒体都会问一次「备份开着吗」
_CFG_CACHE: Dict[str, Any] = {"at": 0.0, "settings": None, "config_id": None}
#: 同一时刻只允许一个批处理跑（定时循环与手动触发互斥）
_RUN_LOCK = asyncio.Lock()


# ---------------------------------------------------------------------------
# 配置
# ---------------------------------------------------------------------------

async def active_settings(session, force: bool = False) -> Optional[Dict[str, Any]]:
    """当前生效的 S3 连接参数（enabled 第一条，10s TTL 缓存）。

    返回 {"config_id": int, "settings": S3Settings, "name": str}；无启用配置返回 None。
    """
    global _CFG_CACHE
    now = time.monotonic()
    if not force and _CFG_CACHE["settings"] is not None and now - _CFG_CACHE["at"] < 10:
        return {"config_id": _CFG_CACHE["config_id"],
                "settings": _CFG_CACHE["settings"],
                "name": _CFG_CACHE.get("name")}
    row = (await session.execute(
        select(S3Config).where(S3Config.enabled.is_(True))
        .order_by(S3Config.id).limit(1)
    )).scalar_one_or_none()
    if row is None:
        _CFG_CACHE = {"at": now, "settings": None, "config_id": None, "name": None}
        return None
    from account.crypto import decrypt_text
    from tools.s3_client import S3Settings, invalidate_cache

    secret = decrypt_text(row.secret_cipher or "")
    settings = S3Settings(
        endpoint=row.endpoint or "",
        access_key_id=row.access_key_id or "",
        secret_access_key=secret,
        region=row.region or "garage",
        bucket=row.bucket or "photos",
        addressing_style=row.addressing_style or "path",
    )
    _CFG_CACHE = {"at": now, "settings": settings,
                  "config_id": row.id, "name": row.name}
    return {"config_id": row.id, "settings": settings, "name": row.name}


def invalidate_config_cache() -> None:
    global _CFG_CACHE
    _CFG_CACHE = {"at": 0.0, "settings": None, "config_id": None, "name": None}
    try:
        from tools.s3_client import invalidate_cache
        invalidate_cache()
    except Exception:
        pass


async def backup_enabled(session) -> bool:
    """备份功能是否可用（有启用配置且密钥解得出来）。"""
    try:
        cfg = await active_settings(session)
        return bool(cfg and cfg["settings"].secret_access_key)
    except Exception:
        return False


async def ensure_seed_config(session) -> bool:
    """库为空时写入种子配置（幂等，按 name 判重）。"""
    exists = (await session.execute(
        select(S3Config).where(S3Config.name == SEED_S3_CONFIG["name"])
    )).scalar_one_or_none()
    if exists is not None:
        return False
    from account.crypto import encrypt_text

    session.add(S3Config(
        name=SEED_S3_CONFIG["name"],
        endpoint=SEED_S3_CONFIG["endpoint"],
        access_key_id=SEED_S3_CONFIG["access_key_id"],
        secret_cipher=encrypt_text(SEED_S3_CONFIG["secret_key"]),
        region=SEED_S3_CONFIG["region"],
        bucket=SEED_S3_CONFIG["bucket"],
        addressing_style=SEED_S3_CONFIG["addressing_style"],
        enabled=True,
    ))
    await session.commit()
    invalidate_config_cache()
    return True


# ---------------------------------------------------------------------------
# 对象键
# ---------------------------------------------------------------------------

def object_key_for(platform: str, media_type: str, content_id: str,
                   filename: str) -> str:
    """对象键：{platform}/{media_type}/{content_id}/{filename}。

    与本地 data/{platform}/media/{content_id}/ 布局对齐，按平台与
    文件类型分文件夹；片段全部过 sanitize_component 防路径穿越。
    """
    from media_downloader.paths import sanitize_component

    p = sanitize_component(platform or "unknown", "unknown")
    mt = media_type if media_type in ("image", "video", "audio") else "image"
    cid = sanitize_component(str(content_id or ""), "unknown")
    fn = sanitize_component(filename or "media", "media")
    return f"{p}/{mt}/{cid}/{fn}"


def _fallback_filename(media: MediaAttachment) -> str:
    """无本地文件时的对象文件名：序号 + 从 URL 推断的扩展名。

    CDN 直链常带 `!nd_dft_wlteh_webp_3` 这类处理参数（无普通后缀），
    guess_extension 认不出来时会退 .bin；这里对 URL 尾部补一层格式
    关键词匹配，尽量保住真实扩展名。
    """
    from media_downloader.paths import guess_extension

    ext = guess_extension(media.source_url or "", media.mime_type)
    if ext == ".bin":
        tail = (media.source_url or "").lower()
        for marker, real in (("_webp_", ".webp"), ("_jpg_", ".jpg"),
                             ("_jpeg_", ".jpeg"), ("_png_", ".png"),
                             ("_gif_", ".gif"), ("_mp4_", ".mp4")):
            if marker in tail:
                ext = real
                break
    return f"{(media.sort_order or 0) + 1:03d}{ext}"


def backup_key_for_media(media: MediaAttachment, platform: str,
                         content_id: str) -> str:
    filename = (Path(media.local_path).name if media.local_path
                else _fallback_filename(media))
    return object_key_for(platform, media.media_type or "image",
                          content_id, filename)



#: content_id → 分区目录（进程内缓存，避免每张图都查一次 t66y_cdp_item）
_T66Y_PARTITION_CACHE: Dict[str, str] = {}


async def _t66y_partition(session, content_id: str) -> str:
    """t66y 图片的分区目录：``fid-<板块 fid>``。

    用 fid 而不是中文板块名：路径片段必须 ASCII 稳定，
    中文经 sanitize_component 会变成一串下划线，既难读又容易撞名。
    """
    key = str(content_id or "")
    if not key.isdigit():
        return "unknown"
    cached = _T66Y_PARTITION_CACHE.get(key)
    if cached:
        return cached
    fid = None
    try:
        from media_platform.t66y.store_cdp import T66yCdpItem

        fid = (await session.execute(
            select(T66yCdpItem.category_fid)
            .where(T66yCdpItem.item_key == key).limit(1)
        )).scalar_one_or_none()
    except Exception:  # noqa: BLE001
        pass
    part = f"fid-{int(fid)}" if fid else "unknown"
    if len(_T66Y_PARTITION_CACHE) > 4096:
        _T66Y_PARTITION_CACHE.clear()
    _T66Y_PARTITION_CACHE[key] = part
    return part


# ---------------------------------------------------------------------------
# 入队
# ---------------------------------------------------------------------------

async def enqueue_backup(session, media: MediaAttachment, platform: str,
                         content_id: str, story_id: Optional[int] = None) -> Optional[MediaBackup]:
    """把一条媒体加入备份队列（幂等；无启用配置时跳过，不产生 pending 垃圾）。"""
    if not await backup_enabled(session):
        return None
    exists = (await session.execute(
        select(MediaBackup).where(MediaBackup.media_id == media.id)
    )).scalar_one_or_none()
    if exists is not None:
        return exists
    cfg = await active_settings(session)
    media_type = media.media_type or "image"
    default_key = backup_key_for_media(media, platform, content_id)

    # 入库前校验（快速路径）：本地图片能读就直接算内容指纹，若内容寻址仓库
    # 里已有规范对象，只建一条引用记录，连 pending 都不产生。规范键由本项目
    # 固化过，最可靠；业务键仍交给 backup_one 做 head 校验后再引用。
    checksum = ""
    try:
        if media_type == "image" and media.local_path:
            lp = Path(media.local_path)
            if lp.is_file() and lp.stat().st_size <= MAX_INLINE_HASH_BYTES:
                checksum = await asyncio.to_thread(_sha256_file, str(lp))
    except Exception:
        checksum = ""
    if checksum:
        from tools import content_store as cs

        canon = await cs.find_canonical(session, checksum)
        if (canon and cs.is_canonical_key(canon["object_key"])
                and await cs.object_exists(
                    cfg["settings"] if cfg else None, canon["object_key"])):
            row = MediaBackup(
                media_id=media.id, story_id=story_id,
                s3_config_id=cfg["config_id"] if cfg else None,
                platform=platform, content_id=str(content_id or ""),
                media_type=media_type,
                object_key=canon["object_key"],
                source_url=media.source_url, mime_type=media.mime_type,
                checksum=checksum, size_bytes=canon["size_bytes"] or None,
                status="uploaded", uploaded_at=_now(),
                ext={"dedup_ref": True, "ref_source": canon["source"]},
            )
            session.add(row)
            return row

    row = MediaBackup(
        media_id=media.id,
        story_id=story_id,
        s3_config_id=cfg["config_id"] if cfg else None,
        platform=platform,
        content_id=str(content_id or ""),
        media_type=media_type,
        object_key=default_key,
        source_url=media.source_url,
        mime_type=media.mime_type,
        checksum=checksum or None,
        status="pending",
    )
    session.add(row)
    return row


async def enqueue_missing(session=None, limit: int = 500) -> int:
    """历史媒体入队：扫出没有备份记录的 media_attachment，补建 pending 行。

    平台/内容 ID 按 target_type 回查（chapter 用章节的，story 用主帖 ID，
    comment 用评论 ID）；只增不删，重复跑安全。
    不传 session 时自建（后台循环 / API 触发用）。
    """
    if session is not None:
        return await _enqueue_missing(session, limit)
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return 0
    try:
        async with AsyncSession(engine, expire_on_commit=False) as s:
            return await _enqueue_missing(s, limit)
    finally:
        await engine.dispose()


async def _enqueue_missing(session, limit: int = 500) -> int:
    if not await backup_enabled(session):
        return 0
    from database.models_v2 import Comment, SourceSite, Story, StoryChapter

    done_ids = {r[0] for r in (await session.execute(
        select(MediaBackup.media_id))).all()}

    site_code = {s.id: s.code for s in (await session.execute(
        select(SourceSite))).scalars().all()}

    rows = (await session.execute(
        select(MediaAttachment).where(
            MediaAttachment.media_type.in_(("image", "video", "audio"))
        ).order_by(MediaAttachment.id.desc()).limit(limit * 4)
    )).scalars().all()

    chapter_map: Dict[int, Tuple[str, str, int]] = {}
    chapter_ids = [m.target_id for m in rows if m.target_type == "chapter"]
    if chapter_ids:
        for cid, sid, ccid, story_id in (await session.execute(
            select(StoryChapter.id, StoryChapter.source_site_id,
                   StoryChapter.source_content_id, StoryChapter.story_id)
            .where(StoryChapter.id.in_(chapter_ids))
        )).all():
            chapter_map[cid] = (site_code.get(sid) or "unknown",
                                str(ccid or ""), story_id)

    story_platform: Dict[int, str] = {}
    story_ids = [m.target_id for m in rows if m.target_type == "story"]
    if story_ids:
        for sid, psid in (await session.execute(
            select(Story.id, Story.primary_site_id).where(Story.id.in_(story_ids))
        )).all():
            story_platform[sid] = site_code.get(psid) or "unknown"

    comment_map: Dict[int, Tuple[str, str, int]] = {}
    comment_ids = [m.target_id for m in rows if m.target_type == "comment"]
    if comment_ids:
        for cid, sid, scid, story_id in (await session.execute(
            select(Comment.id, Comment.source_site_id,
                   Comment.source_comment_id, Comment.story_id)
            .where(Comment.id.in_(comment_ids))
        )).all():
            comment_map[cid] = (site_code.get(sid) or "unknown",
                                str(scid or ""), story_id)

    added = 0
    for m in rows:
        if m.id in done_ids:
            continue
        if m.target_type == "chapter" and m.target_id in chapter_map:
            platform, content_id, story_id = chapter_map[m.target_id]
        elif m.target_type == "story":
            platform = story_platform.get(m.target_id, "unknown")
            content_id, story_id = str(m.target_id), m.target_id
        elif m.target_type == "comment" and m.target_id in comment_map:
            platform, content_id, story_id = comment_map[m.target_id]
        elif m.target_type == "t66y":
            # 草榴正文图：platform/content_id 直接来自 target_type/target_id
            # （target_id = t66y_cdp_item.item_key），没有 story/comment 概念。
            platform = "t66y"
            content_id = str(m.target_id)
            story_id = None
        else:
            continue
        row = MediaBackup(
            media_id=m.id, story_id=story_id,
            s3_config_id=None,
            platform=platform, content_id=content_id,
            media_type=m.media_type or "image",
            object_key=backup_key_for_media(m, platform, content_id),
            source_url=m.source_url, mime_type=m.mime_type,
            status="pending",
        )
        session.add(row)
        added += 1
        if added >= limit:
            break
    if added:
        await session.commit()
    return added


# ---------------------------------------------------------------------------
# 上传执行
# ---------------------------------------------------------------------------

def _sha256_file(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


#: 历史兼容：平台 Referer 表已抽到 tools/fetch_proxy.py（视频转储共用）
_PLATFORM_REFERER = _fetch_proxy._PLATFORM_REFERER


def _is_transport_error(exc: Exception) -> bool:
    """连接层故障（可换出口重试）；HTTP 状态码错误不算。

    httpx 的 ConnectError / ConnectTimeout / ReadTimeout / ReadError 等属于
    TransportError；远端返回 4xx/5xx 不是异常，由其 status_code 单独判定。
    """
    return _fetch_proxy.is_transport_error(exc)


async def _fetch_remote(url: str, platform: str,
                        meta: Optional[Dict[str, Any]] = None) -> bytes:
    """本地文件缺失时，从平台远程地址取回字节（带平台 Referer 过防盗链）。

    策略是**直连优先、失败才走代理**（代理 = compose 的 FETCH_PROXY，
    默认 socks5://192.168.10.38:11111 —— 该端口是 SOCKS5，协议写错等于没代理）：

      - 直连成功 → 返回，不碰代理；
      - 直连失败且换出口有意义（连接层故障 / 401 / 403 / 429 / 5xx /
        防盗链 HTML）→ 用代理重试一次；
      - 404 / 410 / 体积超限这类换出口无效的错误 → 直接按失败处理。

    xhs / bili / dy 的 CDN 会按出口 IP 回 403 或吐防盗链页，t66y 图床
    在服务端网络常直接 ConnectTimeout——两者都在这里被代理接住。

    :param meta: 可选出参；成功取回时写入 ``via_proxy`` / ``proxy``，
                 供上层把「这次是靠代理救回来的」记进备份记录。
    """
    import httpx
    from tools import utils  # 局部导入：本模块其它 logger 调用点在各自函数内导入

    headers = {"User-Agent": _fetch_proxy.UA,
               "Referer": _fetch_proxy.referer_for(platform)}
    # 地址池：只能走代理的域名**直接走代理**，不再为每条图片等一次本地超时。
    from tools import host_policy

    candidates = await host_policy.candidates_for(
        url, proxy=_fetch_proxy.proxy_url())
    if not candidates:
        raise _fetch_proxy.FetchError(
            f"域名 {host_policy.host_of(url)} 已被判定不可达（host_policy=dead），跳过",
            kind="host_dead", url=url)
    last_exc: Optional[BaseException] = None

    for idx, proxy in enumerate(candidates):
        is_last = idx == len(candidates) - 1
        kwargs: Dict[str, Any] = {"follow_redirects": True, "trust_env": False,
                                  **_fetch_proxy.proxy_timeout_kwargs(proxy)}
        if proxy:
            kwargs["proxy"] = proxy
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                resp = await client.get(url, headers=headers)
            if resp.status_code != 200:
                raise _fetch_proxy.FetchError(
                    f"远端返回 {resp.status_code}", status=resp.status_code,
                    kind="http", url=url)
            ctype = (resp.headers.get("content-type") or "").lower()
            if any(bad in ctype for bad in ("text/html", "application/json")):
                raise _fetch_proxy.FetchError(
                    f"远端返回非媒体内容（{ctype.split(';')[0] or '?'}），疑似防盗链页",
                    status=resp.status_code, kind="content", url=url)
            if len(resp.content) > _MAX_REMOTE_BYTES:
                raise _fetch_proxy.FetchError(
                    f"远端文件超过 {_MAX_REMOTE_BYTES // 1024 // 1024}MB 上限",
                    kind="limit", url=url)
            if meta is not None:
                meta["via_proxy"] = bool(proxy)
                meta["proxy"] = proxy
            await host_policy.record_success(url, via_proxy=bool(proxy))
            return resp.content
        except Exception as exc:  # noqa: BLE001
            last_exc = exc
            if is_last or not _fetch_proxy.should_try_proxy(exc):
                raise
            utils.logger.info(
                "[s3-backup] %s 直连失败(%s: %s)，改用代理 %s 重试：%s",
                platform or "unknown", type(exc).__name__, str(exc)[:120],
                _fetch_proxy.mask_proxy(candidates[-1]), url)
    await host_policy.record_failure(
        url, error=f"{type(last_exc).__name__}: {str(last_exc)[:200]}")
    raise last_exc or RuntimeError("取回失败")  # pragma: no cover


async def _upload_with_fallback(settings, *, local_path: str = "",
                                data: Optional[bytes] = None,
                                key: str = "", mime: str = "") -> Dict[str, Any]:
    """上传优先走内网 endpoint；只有连接类错误才回退公网。

    图片备份历史上大量 ``ConnectionClosedError`` 都发生在公网 endpoint：
    容器访问自家公网域名走 NAT 回流，大包/长连接被掐断。内网 endpoint
    配上以后直连稳定；没配或真不通时必须在 2s 内失败并回退，不能让
    ``connect_timeout=10 × retries=5`` 把每张图拖几十秒。
    """
    from tools import utils
    from tools.s3_client import (
        _is_connection_error, head_object, internal_settings_for,
        upload_bytes, upload_file,
    )

    candidates = []
    internal = internal_settings_for(settings)
    if internal is not None:
        candidates.append(internal)
    candidates.append(settings)  # 公网兜底

    last_error: Optional[Exception] = None
    for idx, st in enumerate(candidates):
        try:
            if local_path:
                result = await upload_file(st, local_path, key, mime)
            else:
                if data is None:
                    raise RuntimeError("无内容可上传")
                result = await upload_bytes(st, data, key, mime)
            size = int(result["size"])

            # 上传后校验：对象必须存在且大小一致（用同一 endpoint 校验）
            head = await head_object(st, key)
            if head is None:
                raise RuntimeError("上传后 head_object 查无此对象")
            if head.get("ContentLength") is not None and int(head["ContentLength"]) != size:
                raise RuntimeError(
                    f"大小不一致：本地 {size} / 远端 {head['ContentLength']}")
            return result
        except Exception as e:
            last_error = e
            if idx < len(candidates) - 1 and _is_connection_error(e):
                utils.logger.warning(
                    "[media_backup] 内网上传失败，回退公网：%s: %s",
                    type(e).__name__, str(e)[:160])
                continue
            raise
    raise last_error  # pragma: no cover


async def backup_one(session, row: MediaBackup, settings) -> Tuple[bool, str]:
    """备份单条媒体：**入库前先按内容校验**，命中已入库对象就只引用不上传。

    流程：
      1. 算内容 sha256（本地流式 / 远端先查同 URL 已备份、否则取回字节）
      2. find_canonical 查内容寻址仓库（表情包库 > 已 uploaded 记录）
      3. 命中且对象确实存在 → 把 object_key 指向规范对象，标记 dedup_ref，
         不产生任何新 S3 对象；详情页 backup_url 由 object_key 拼出，于是
         帖子里的图片自动导向已入库的表情包
      4. 未命中 → 直接上传到内容寻址键 emoji/{media_type}/{sha256}{ext}，
         后续同内容天然命中，S3 里始终只有一份
    同一 checksum 的处理用进程内锁串行，避免并发批次各自上传同一张图。
    """
    from tools import content_store as cs
    from tools import utils  # 下方 dedup 日志用到；缺此导入会 NameError
    # 上传统一走 _upload_with_fallback（内网直连 + 公网回退）

    media = (await session.execute(
        select(MediaAttachment).where(MediaAttachment.id == row.media_id)
    )).scalar_one_or_none()

    # 草榴：按帖子所属板块分区存放（t66y/fid-N/...），不复用 emoji 公共对象
    is_t66y = str(row.platform or "").lower() == "t66y"
    partition = await _t66y_partition(session, row.content_id or "") if is_t66y else ""

    row.status = "uploading"
    await session.commit()

    checksum = ""
    size = 0
    local_path = ""
    data: Optional[bytes] = None
    url_hit: Optional[Dict[str, Any]] = None
    #: 本次取回是否靠代理救回（直连失败 → 代理成功时置位，失败登记要用）
    fetch_meta: Dict[str, Any] = {}
    try:
        if media is not None and media.local_path and Path(media.local_path).is_file():
            local_path = str(media.local_path)
            checksum = await asyncio.to_thread(_sha256_file, local_path)
            size = Path(local_path).stat().st_size
        elif row.source_url:
            # 同一 CDN 地址已备份过：直接复用，连远端字节都不用再下
            url_hit = await cs.find_canonical_by_url(
                session, row.source_url, exclude_media_id=row.media_id)
            if is_t66y and url_hit and not str(
                    url_hit.get("object_key") or "").startswith("t66y/"):
                url_hit = None
            if url_hit and await cs.object_exists(settings, url_hit["object_key"]):
                checksum = url_hit.get("checksum") or ""
            else:
                url_hit = None
                data = await _fetch_remote(row.source_url, row.platform or "",
                                           fetch_meta)
                checksum = hashlib.sha256(data).hexdigest()
                size = len(data)
        else:
            raise RuntimeError("无本地文件且无远端地址，无法备份")

        async with await cs.checksum_lock(checksum):
            # 二次查库：拿锁期间可能已有别的 worker 上传了同一份内容
            canon = (url_hit or await cs.find_canonical(
                session, checksum, exclude_media_id=row.media_id))
            if (canon and (not is_t66y or str(
                    canon.get("object_key") or "").startswith("t66y/"))
                    and await cs.object_exists(settings, canon["object_key"])):
                row.object_key = canon["object_key"]
                row.status = "uploaded"
                row.checksum = checksum
                row.size_bytes = int(canon["size_bytes"] or size) or size
                row.uploaded_at = _now()
                row.last_error = None
                row.next_retry_at = None
                row.last_attempt_at = _now()
                ext = dict(row.ext or {})
                ext["dedup_ref"] = True
                ext["ref_source"] = canon.get("source") or "backup"
                ext["original_key"] = backup_key_for_media(
                    media, row.platform or "", row.content_id or "") if media else row.object_key
                row.ext = _fetch_proxy.clear_attempts(ext)
                await session.commit()
                return True, ""

            key = cs.canonical_object_key(
                checksum, row.media_type or "image", row.mime_type,
                platform=row.platform, partition=partition)
            if row.object_key != key:
                utils.logger.info(
                    f"[s3-backup] 修正 t66y 分区对象键：{row.object_key} -> {key}")
            row.object_key = key
            result = await _upload_with_fallback(
                settings, local_path=local_path, data=data,
                key=key, mime=row.mime_type or "")
            size = int(result["size"])

        row.status = "uploaded"
        row.size_bytes = size
        row.checksum = checksum
        row.uploaded_at = _now()
        row.last_error = None
        row.next_retry_at = None
        row.last_attempt_at = _now()
        ext = dict(row.ext or {})
        ext.pop("dedup_ref", None)
        if fetch_meta.get("via_proxy"):
            # 靠代理救回来的那次值得留痕：下次同类失败可直接排查出口
            ext["last_fetch_via_proxy"] = True
            ext["last_fetch_proxy"] = _fetch_proxy.mask_proxy(
                str(fetch_meta.get("proxy") or ""))
        else:
            ext.pop("last_fetch_via_proxy", None)
            ext.pop("last_fetch_proxy", None)
        row.ext = _fetch_proxy.clear_attempts(ext)
        # 自愈：历史表情包档案可能指着已被去重删掉的旧业务键。既然这次
        # 把内容重新固化到了规范键，就同步修正档案，避免以后每次都重传。
        try:
            from database.models_v2 import EmojiAsset

            stale = (await session.execute(
                select(EmojiAsset).where(
                    EmojiAsset.checksum == checksum,
                    EmojiAsset.deleted_at.is_(None))
            )).scalar_one_or_none()
            if stale is not None and stale.object_key != key:
                stale.object_key = key
        except Exception:
            pass
        await session.commit()
        return True, ""
    except Exception as e:
        return await _mark_failure(
            session, row, e,
            via_proxy=bool(fetch_meta.get("via_proxy")),
            proxy=str(fetch_meta.get("proxy") or ""))



def _now():
    from datetime import datetime, timezone

    return datetime.now(timezone.utc)


async def _mark_failure(session, row: MediaBackup, exc: Exception,
                        *, via_proxy: bool = False,
                        proxy: str = "") -> Tuple[bool, str]:
    """失败登记：指数退避；次数耗尽转 failed（需人工处理，保留记录待手动重试）。

    记录里必须留全四要素，管理页才能据此判断「这次失败该不该人工介入」：
      - 地址 → row.source_url（记录原有列）
      - 来源 → row.platform（记录原有列）
      - 原因 → row.last_error + ext.attempts[-1].error
      - 次数 → row.retry_count / row.max_retries
      - 时间 → row.last_attempt_at（本次尝试时间）
      - 状态 → row.status（pending=还会自动重试；failed=需人工）
    """
    err = f"{type(exc).__name__}: {exc}"
    max_retries = int(row.max_retries or _fetch_proxy.MAX_ATTEMPTS)
    row.retry_count = int(row.retry_count or 0) + 1
    row.last_error = err[:500]
    row.last_attempt_at = _now()

    ext = _fetch_proxy.append_attempt(
        row.ext, url=row.source_url or "", platform=row.platform or "",
        via_proxy=via_proxy, proxy=proxy, error=err,
        at=row.last_attempt_at.isoformat())
    if row.retry_count >= max_retries:
        row.status = "failed"          # 需人工处理：后台循环不再自动挑它
        row.next_retry_at = None
        ext["manual_required"] = True
        ext["exhausted_at"] = row.last_attempt_at.isoformat()
    else:
        row.status = "pending"
        row.next_retry_at = _now() + _backoff(row.retry_count)
        ext["manual_required"] = False
    row.ext = ext
    try:
        await session.commit()
    except Exception:
        await session.rollback()
    return False, err


def _backoff(retry_count: int):
    from datetime import timedelta

    return timedelta(seconds=_RETRY_BACKOFF_SEC * (2 ** max(0, retry_count - 1)))


async def _due_rows(session, limit: int):
    """选出到期该处理的条目：pending 且（无退避约束 或 已到重试时间）。"""
    from datetime import datetime, timezone

    now = datetime.now(timezone.utc)
    q = (select(MediaBackup)
         .where(MediaBackup.status.in_(("pending", "uploading")))
         .where((MediaBackup.next_retry_at.is_(None))
                | (MediaBackup.next_retry_at <= now))
         .order_by(*order_columns()).limit(limit))
    return (await session.execute(q)).scalars().all()


async def run_backup_batch(limit: Optional[int] = None,
                           concurrency: Optional[int] = None) -> Dict[str, int]:
    """跑一批备份（定时循环与手动触发共用，锁互斥）。

    自管 session（与 story.py 的 _session 同模式）。每条目在独立 session 里
    按 id 重取后再处理——ORM 对象不能跨 session 改，否则提交直接被回滚，
    状态会永远停在 pending（实测踩坑）。
    """
    if limit is None or concurrency is None:
        _limit, _conc = batch_params()
        limit = _limit if limit is None else limit
        concurrency = _conc if concurrency is None else concurrency
    async with _RUN_LOCK:
        from config.db_config import resolve_config_db_type
        from database.db_session import get_async_engine
        from sqlalchemy.ext.asyncio import AsyncSession

        engine = get_async_engine(resolve_config_db_type())
        if engine is None:
            return {"picked": 0, "ok": 0, "fail": 0, "skipped": "db_unavailable"}
        stats = {"picked": 0, "ok": 0, "fail": 0}
        try:
            async with AsyncSession(engine, expire_on_commit=False) as session:
                cfg = await active_settings(session)
                if cfg is None or not cfg["settings"].secret_access_key:
                    return {"picked": 0, "ok": 0, "fail": 0, "skipped": "no_config"}
                rows = await _due_rows(session, limit)
                stats["picked"] = len(rows)
                row_ids = [r.id for r in rows]
                sem = asyncio.Semaphore(concurrency)

                async def _work(rid: int):
                    async with sem:
                        # 独立 session + 按 id 重取：避免跨 session 改对象被回滚
                        async with AsyncSession(engine, expire_on_commit=False) as s2:
                            r = (await s2.execute(
                                select(MediaBackup).where(MediaBackup.id == rid)
                            )).scalar_one_or_none()
                            if r is None:
                                return False
                            try:
                                ok, _err = await backup_one(s2, r, cfg["settings"])
                                return ok
                            except Exception:
                                return False

                results = await asyncio.gather(
                    *[_work(rid) for rid in row_ids], return_exceptions=True)
                for res in results:
                    if res is True:
                        stats["ok"] += 1
                    else:
                        stats["fail"] += 1
        except Exception as e:
            stats["error"] = f"{type(e).__name__}: {e}"[:300]
        finally:
            await engine.dispose()
        return stats


async def retry_failed(ids: Optional[List[int]] = None):
    """重试失败项：先按 S3 事实自愈，剩下的才重置为 pending 重跑。

    线上出现过「记录标 failed 但对象其实已上传成功」（上传完成后写库那一步
    因连接抖动失败），盲目重置会重复下载已失效的 CDN 链接、再次 403。
    这里先用 object_key 做 head_object 校验：
      - 对象在（且大小一致）→ 直接转 uploaded，零下载零重传；
      - 对象不在 / 尺寸不符 → 重置 pending，后台重新下载上传。

    **只作用于失败项**：``uploaded`` / ``uploading`` / ``orphaned`` 的记录一律
    跳过（不重下载、不覆盖已成功转储的对象），计入返回值的 ``skipped``。

    返回 dict {reset, healed, missing, skipped, total}。
    """
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return {"reset": 0, "healed": 0, "missing": 0, "skipped": 0, "total": 0}
    #: 允许人工重试的状态：失败（需人工）与待备份；已成功/上传中/待清理都不动
    retryable = ("failed", "pending")
    try:
        from tools.s3_client import head_object

        async with AsyncSession(engine, expire_on_commit=False) as session:
            cfg = await active_settings(session)
            settings = cfg["settings"] if cfg else None
            q = select(MediaBackup).where(MediaBackup.status == "failed")
            if ids:
                q = select(MediaBackup).where(MediaBackup.id.in_(ids))
            rows = (await session.execute(q)).scalars().all()

            healed = reset = missing = skipped = 0
            for r in rows:
                if (r.status or "") not in retryable:
                    # 已成功转储（或正在上传/待清理）的记录绝不被重试波及
                    skipped += 1
                    continue
                obj = None
                if settings is not None and r.object_key:
                    try:
                        obj = await head_object(settings, r.object_key)
                    except Exception:
                        obj = None
                if obj is not None:
                    # 对象已在 S3，直接收敛状态；大小不符时才当缺失重传
                    remote = obj.get("ContentLength")
                    if (remote is None or not r.size_bytes
                            or int(remote) == int(r.size_bytes)):
                        r.status = "uploaded"
                        r.uploaded_at = _now()
                        r.last_error = None
                        r.next_retry_at = None
                        r.last_attempt_at = _now()
                        r.ext = _fetch_proxy.clear_attempts(r.ext)
                        if remote is not None:
                            r.size_bytes = int(remote)
                        healed += 1
                        continue
                r.status = "pending"
                r.retry_count = 0
                r.next_retry_at = None
                r.last_error = None
                # 手动重试重开计数：失败明细清空，人工处理痕迹不残留
                r.ext = _fetch_proxy.clear_attempts(r.ext)
                reset += 1
                missing += 1
            await session.commit()
            return {"reset": reset, "healed": healed, "missing": missing,
                    "skipped": skipped, "total": len(rows)}
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 联动清除：原贴硬删除 → S3 备份对象一并删除
# ---------------------------------------------------------------------------

def purge_with_story() -> bool:
    """删帖时是否联动删 S3 备份（默认开，S3_BACKUP_PURGE_WITH_STORY 可关）。"""
    import config

    return bool(getattr(config, "S3_BACKUP_PURGE_WITH_STORY", True))


async def purge_media_backups(session, media_ids: List[int],
                              concurrency: int = 4) -> Dict[str, int]:
    """删除指定媒体的 S3 备份对象与记录（删帖联动，不自行 commit）。

    语义：
    - pending / failed → 从未上传成功，无对象，直接删记录；
    - uploaded / uploading / orphaned → 尝试删 S3 对象，成功才删记录；
    - object_key 仍被本次范围之外的备份记录引用（跨帖同键）→ 保留对象，
      只删自己的记录，避免误删别人还在用的备份；
    - S3 删除失败 → 记录转 orphaned（原帖已删、对象待清理），不阻断删帖，
      由后台循环重试或管理页手动清理。

    返回 {"purged": 已删对象+记录, "orphaned": 待清理, "kept_ref": 保留对象,
          "skipped": 无配置/无记录}
    """
    stats = {"purged": 0, "orphaned": 0, "kept_ref": 0, "skipped": 0}
    if not media_ids:
        return stats

    from sqlalchemy import func as sa_func

    from tools.s3_client import delete_object

    rows = (await session.execute(
        select(MediaBackup).where(MediaBackup.media_id.in_(media_ids))
    )).scalars().all()
    if not rows:
        return stats

    row_ids = [r.id for r in rows]
    # 交叉引用保护：这些 object_key 有没有被未删除的备份记录指着
    ref_counts = (await session.execute(
        select(MediaBackup.object_key, sa_func.count(MediaBackup.id))
        .where(MediaBackup.object_key.in_([r.object_key for r in rows]),
               MediaBackup.id.not_in(row_ids))
        .group_by(MediaBackup.object_key)
    )).all()
    ref_keys = {k for k, n in ref_counts if (n or 0) > 0}

    # 内容寻址规范对象（emoji/ 表情包库 / dedup/ 历史规范键）是**公共资产**：
    # 即使本次删掉了最后一个引用它的媒体记录，也必须保留对象，否则表情包库
    # 预览会 404，后续抓到同图还得重新上传。归档表还没建时静默降级。
    from tools.content_store import is_canonical_key

    for r in rows:
        if is_canonical_key(r.object_key):
            ref_keys.add(r.object_key)
    try:
        from database.models_v2 import EmojiAsset

        asset_keys = set((await session.execute(
            select(EmojiAsset.object_key).where(
                EmojiAsset.object_key.in_(list({r.object_key for r in rows})),
                EmojiAsset.deleted_at.is_(None))
        )).scalars().all())
        ref_keys |= asset_keys
    except Exception:
        pass

    cfg = await active_settings(session)

    # S3 删除是网络调用，并发执行；session 的写操作全部串行在 gather 之后，
    # 避免 AsyncSession 被并发使用
    sem = asyncio.Semaphore(max(1, concurrency))
    need_s3 = [r for r in rows
               if r.status in ("uploaded", "uploading", "orphaned")
               and r.object_key not in ref_keys]

    async def _try(r: MediaBackup):
        async with sem:
            try:
                await delete_object(cfg["settings"], r.object_key)
                return r, True, ""
            except Exception as e:
                return r, False, f"{type(e).__name__}: {str(e)[:200]}"

    s3_results: Dict[int, tuple] = {}
    if need_s3 and cfg is not None and cfg["settings"].secret_access_key:
        for res in await asyncio.gather(*[_try(r) for r in need_s3],
                                        return_exceptions=True):
            if isinstance(res, Exception):
                continue
            r, ok, err = res
            s3_results[r.id] = (ok, err)
    elif need_s3:
        # 没有可用配置：对象动不了，全部转 orphaned 留线索
        for r in need_s3:
            s3_results[r.id] = (False, "无可用 S3 配置，对象待手动清理")

    for r in rows:
        if r.object_key in ref_keys:
            # 对象仍被其它媒体引用：保留对象，只删自己的记录
            await session.delete(r)
            stats["kept_ref"] += 1
        elif r.status in ("uploaded", "uploading", "orphaned"):
            ok, err = s3_results.get(r.id, (False, "未执行"))
            if ok:
                await session.delete(r)
                stats["purged"] += 1
            else:
                r.status = "orphaned"
                r.last_error = err[:500]
                r.next_retry_at = None
                stats["orphaned"] += 1
        else:
            # pending / failed：没有对象，直接删记录
            await session.delete(r)
            stats["purged"] += 1
    return stats


async def retry_orphaned_purges(limit: int = 20) -> Dict[str, int]:
    """重试孤立备份的 S3 删除（删帖时删失败的那批）。

    后台循环每次 tick 调用；成功即删记录。自管 session。
    """
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return {"picked": 0, "purged": 0, "still": 0}
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            cfg = await active_settings(session)
            if cfg is None or not cfg["settings"].secret_access_key:
                return {"picked": 0, "purged": 0, "still": 0, "skipped": "no_config"}
            rows = (await session.execute(
                select(MediaBackup).where(MediaBackup.status == "orphaned")
                .order_by(MediaBackup.id.asc()).limit(limit)
            )).scalars().all()
            if not rows:
                return {"picked": 0, "purged": 0, "still": 0}
            stat = await purge_media_backups(
                session, [r.media_id for r in rows])
            await session.commit()
            return {"picked": len(rows), "purged": stat["purged"],
                    "still": stat["orphaned"]}
    except Exception as e:
        return {"picked": 0, "purged": 0, "still": 0, "error": str(e)[:200]}
    finally:
        await engine.dispose()


async def purge_backup_item(item_id: int) -> Dict[str, Any]:
    """手动清理单条备份记录（管理页用）：删 S3 对象 + 删记录。

    对 orphaned / uploaded 都适用（上传错的也能手动撤）。
    """
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import AsyncSession

    from tools.s3_client import delete_object

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return {"success": False, "error": "配置库不可用"}
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            row = (await session.execute(
                select(MediaBackup).where(MediaBackup.id == item_id)
            )).scalar_one_or_none()
            if row is None:
                return {"success": False, "error": "记录不存在"}
            object_key = row.object_key
            # 对象仍被其它记录引用时不删对象
            from sqlalchemy import func as sa_func

            refs = (await session.execute(
                select(sa_func.count(MediaBackup.id)).where(
                    MediaBackup.object_key == object_key,
                    MediaBackup.id != item_id)
            )).scalar() or 0
            cfg = await active_settings(session)
            s3_ok = None
            if refs == 0 and cfg is not None and cfg["settings"].secret_access_key:
                try:
                    await delete_object(cfg["settings"], object_key)
                    s3_ok = True
                except Exception as e:
                    s3_ok = False
                    err = f"{type(e).__name__}: {str(e)[:200]}"
            await session.delete(row)
            await session.commit()
            return {"success": True, "object_deleted": s3_ok,
                    "kept_for_refs": refs > 0,
                    "error": None if s3_ok is not False else err}
    finally:
        await engine.dispose()


# ---------------------------------------------------------------------------
# 查询
# ---------------------------------------------------------------------------

async def backup_stats() -> Dict[str, Any]:
    """备份总览：各状态条数、已备份体积、最近错误。"""
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy import func as sa_func
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return {"configured": False}
    try:
        async with AsyncSession(engine, expire_on_commit=False) as session:
            rows = (await session.execute(
                select(MediaBackup.status, sa_func.count(MediaBackup.id),
                       sa_func.coalesce(sa_func.sum(MediaBackup.size_bytes), 0))
                .group_by(MediaBackup.status)
            )).all()
            by_status = {r[0]: {"count": int(r[1]), "bytes": int(r[2] or 0)}
                         for r in rows}
            # 最近错误：仅当该错误之后没有任何成功上传时才展示。
            # 连接/远端恢复后（后续备份持续成功），历史失败自动隐藏，
            # 不再长期占据「最近错误」横幅；未解决的失败仍可在记录表
            # 按状态筛选查看，统计卡也有对应计数。
            last_err = (await session.execute(
                select(MediaBackup.last_error, MediaBackup.updated_at)
                .where(MediaBackup.last_error.isnot(None),
                       MediaBackup.status.in_(("pending", "uploading",
                                               "failed", "orphaned")))
                .order_by(MediaBackup.updated_at.desc()).limit(1)
            )).first()
            last_ok_at = (await session.execute(
                select(sa_func.max(MediaBackup.uploaded_at))
            )).scalar()
            err_stale = bool(last_ok_at and last_err
                             and last_err[1] is not None
                             and last_err[1] <= last_ok_at)
            if err_stale:
                last_err = None
            cfg = await active_settings(session)
            return {
                "configured": cfg is not None,
                "config_name": (cfg or {}).get("name"),
                "by_status": by_status,
                "pending": by_status.get("pending", {}).get("count", 0),
                "uploading": by_status.get("uploading", {}).get("count", 0),
                "uploaded": by_status.get("uploaded", {}).get("count", 0),
                "failed": by_status.get("failed", {}).get("count", 0),
                # failed 即「自动重试已用尽、需人工处理」的那批（界面用同一数字）
                "manual_required": by_status.get("failed", {}).get("count", 0),
                # orphaned：原帖已删但 S3 对象删除失败，待重试/手动清理
                "orphaned": by_status.get("orphaned", {}).get("count", 0),
                "uploaded_bytes": by_status.get("uploaded", {}).get("bytes", 0),
                "last_error": (last_err[0] if last_err else None),
                "last_error_at": (last_err[1].isoformat() if last_err and last_err[1] else None),
            }
    finally:
        await engine.dispose()


async def story_backup_state(session, story_ids: List[int]) -> Dict[int, Dict[str, int]]:
    """批量查帖子的备份进度（列表页徽标用）：{story_id: {total, uploaded}}。

    total   = 该帖全部媒体（图/视频/音频，经章节关联）
    uploaded= 其中已上传 S3 的条数
    """
    if not story_ids:
        return {}
    from sqlalchemy import and_, func as sa_func

    from database.models_v2 import StoryChapter

    out: Dict[int, Dict[str, int]] = {}
    total_rows = (await session.execute(
        select(StoryChapter.story_id, sa_func.count(MediaAttachment.id))
        .join(MediaAttachment, and_(
            MediaAttachment.target_id == StoryChapter.id,
            MediaAttachment.target_type == "chapter"))
        .where(StoryChapter.story_id.in_(story_ids))
        .group_by(StoryChapter.story_id)
    )).all()
    for sid, n in total_rows:
        out[sid] = {"total": int(n or 0), "uploaded": 0}

    up_rows = (await session.execute(
        select(StoryChapter.story_id, sa_func.count(MediaBackup.id))
        .join(MediaAttachment, and_(
            MediaAttachment.target_id == StoryChapter.id,
            MediaAttachment.target_type == "chapter"))
        .join(MediaBackup, MediaBackup.media_id == MediaAttachment.id)
        .where(StoryChapter.story_id.in_(story_ids),
               MediaBackup.status == "uploaded")
        .group_by(StoryChapter.story_id)
    )).all()
    for sid, n in up_rows:
        if sid in out:
            out[sid]["uploaded"] = int(n or 0)
    return out


async def story_backup_detail(session, story_id: int) -> Dict[str, Any]:
    """单帖备份明细（详情页/手动触发用）。"""
    from sqlalchemy import and_, func as sa_func

    from database.models_v2 import StoryChapter

    total = (await session.execute(
        select(sa_func.count(MediaAttachment.id))
        .join(StoryChapter, and_(
            MediaAttachment.target_id == StoryChapter.id,
            MediaAttachment.target_type == "chapter"))
        .where(StoryChapter.story_id == story_id)
    )).scalar() or 0
    uploaded = (await session.execute(
        select(sa_func.count(MediaBackup.id))
        .join(MediaAttachment, MediaBackup.media_id == MediaAttachment.id)
        .join(StoryChapter, and_(
            MediaAttachment.target_id == StoryChapter.id,
            MediaAttachment.target_type == "chapter"))
        .where(StoryChapter.story_id == story_id,
               MediaBackup.status == "uploaded")
    )).scalar() or 0
    return {"total": int(total), "uploaded": int(uploaded),
            "complete": int(total) > 0 and int(uploaded) >= int(total)}
