# -*- coding: utf-8 -*-
"""小红书视频贴 → S3 `videos` 桶的转储链路。

与图片备份（tools/media_backup.py）刻意分开：图片那套内容寻址去重 / 表情包
收敛逻辑很复杂，视频不需要也不该去动它，保证现有功能零影响。

流程：
  抓取侧登记 pending（只写一行，不阻塞抓取）→ 后台/接口批量处理：
  流式下载源片 → ffprobe → ffmpeg 统一成 H.264/AAC progressive MP4（moov 前置）
  → 上传到 videos 桶（ContentType=video/mp4）→ head_object 校验大小 → 写回记录。

字段口径（页面展示以此为准）：
  original_size_bytes = **下载完成时源片的真实字节数**（转码前）
  stored_size_bytes   = 最终 S3 对象字节数（转码后）
两者不能混用；HLS 源没有单一原始文件，用转码产物大小并标 ext.source_kind=hls。
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import time
import os
import shutil
import tempfile
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Dict, List, Optional

import httpx
from sqlalchemy import select, update

from database.models_v2 import VideoAsset
from tools import utils
from tools.fetch_proxy import (
    FetchError, MAX_ATTEMPTS, append_attempt, clear_attempts,
)
from tools.v2_sync import _v2_session

#: 桶名只换 Bucket，endpoint / 密钥 / region 完全复用现有 S3Config
VIDEO_BUCKET = os.getenv("S3_VIDEO_BUCKET", "videos")
MAX_VIDEO_BYTES = int(os.getenv("S3_VIDEO_MAX_BYTES", str(500 * 1024 * 1024)))
DOWNLOAD_TIMEOUT_SEC = float(os.getenv("S3_VIDEO_DOWNLOAD_TIMEOUT", "600"))
USER_AGENT = (
    "Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/120.0.0.0 Safari/537.36"
)
_BAD_TYPES = ("text/html", "application/json", "text/plain")


def _now() -> datetime:
    return datetime.now(timezone.utc)


#: 每条转储的过程日志（JSONL，已随 ./logs 挂载，容器重启可回溯）
_EVENT_LOG = Path(__file__).resolve().parents[1] / "logs" / "video_transfer.jsonl"

#: 正在处理的任务（用于「界面终止」时取消协程）
_RUNNING: Dict[int, "asyncio.Task"] = {}
#: 已请求终止的记录 id
_CANCEL: set = set()


class VideoCancelled(Exception):
    """用户手动终止了转储。"""


def log_event(row_id: int, message: str) -> None:
    """追加一条转储过程日志（失败不影响主流程）。"""
    try:
        _EVENT_LOG.parent.mkdir(parents=True, exist_ok=True)
        rec = {"at": datetime.now(timezone.utc).astimezone()
                      .strftime("%Y-%m-%d %H:%M:%S"),
               "id": int(row_id), "msg": str(message)[:500]}
        with open(_EVENT_LOG, "a", encoding="utf-8") as f:
            f.write(json.dumps(rec, ensure_ascii=False) + "\n")
    except Exception:
        pass


def read_events(row_id: int, limit: int = 200) -> List[Dict[str, Any]]:
    """读某条记录最近的日志（倒序文件里最多扫 4000 行）。"""
    if not _EVENT_LOG.exists():
        return []
    try:
        lines = _EVENT_LOG.read_text(
            encoding="utf-8", errors="replace").splitlines()[-4000:]
    except Exception:
        return []
    out: List[Dict[str, Any]] = []
    for raw in lines:
        try:
            rec = json.loads(raw)
        except Exception:
            continue
        if int(rec.get("id") or 0) == int(row_id):
            out.append(rec)
    return out[-limit:]


def _check_cancel(row_id: int) -> None:
    if row_id in _CANCEL:
        raise VideoCancelled("已手动终止")


def internal_endpoint() -> str:
    """容器内直连对象存储的地址（``S3_INTERNAL_ENDPOINT``），未配置返回空串。

    群晖这类环境里，容器访问自家公网域名会走 NAT 回流：大包/长连接容易被掐断，
    表现为上传 ``ConnectionClosedError``、播放 0kb/s。配上局域网 IP 或同一个
    docker 网络的容器名（如 ``http://dxflrs-garage:3900``）后，容器内读写走内网，
    既快又稳。**预签名 URL 仍必须用公网 endpoint 生成**，否则浏览器访问不到。
    """
    return os.getenv("S3_INTERNAL_ENDPOINT", "").strip().rstrip("/")


async def video_settings(session, bucket: Optional[str] = None, *,
                         internal: bool = False):
    """复用当前启用的 S3 配置，只把 Bucket 换成视频桶（凭据不变）。

    `bucket` 传入时以它为准——数据库里记录的是「实际写进哪个桶」，
    读对象/删对象必须按记录走，不能再用默认视频桶去猜。
    `internal=True` 时把 endpoint 换成 `S3_INTERNAL_ENDPOINT`（容器内读写用）。
    """
    from tools.media_backup import active_settings
    from tools.s3_client import S3Settings

    cfg = await active_settings(session)
    if cfg is None:
        raise RuntimeError("未配置可用的 S3 存储")
    base: S3Settings = cfg["settings"]
    if internal:
        ep = internal_endpoint()
        if ep and ep != base.endpoint:
            # fast_fail：内网不通时 2s 内失败、不重试，立刻回退公网，
            # 避免每个 8MB 分片都耗 50s 把上传卡死
            base = replace(base, endpoint=ep, fast_fail=True)
    return replace(base, bucket=bucket or VIDEO_BUCKET), cfg.get("config_id")


async def _bucket_usable(settings) -> bool:
    """探测某个桶当前能否读写（head → list → create 三级尝试）。"""
    from tools.s3_client import call

    for op, kwargs in (
        ("head_bucket", {"Bucket": settings.bucket}),
        ("list_objects_v2", {"Bucket": settings.bucket, "MaxKeys": 1}),
        ("create_bucket", {"Bucket": settings.bucket}),
    ):
        try:
            await call(settings, op, **kwargs)
            return True
        except Exception:
            continue
    return False


async def video_target(session):
    """选定可写的视频落地目标，返回 `(settings, key_prefix)`。

    优先用独立的 `videos` 桶；但对象存储常常不给我们建桶权限
    （Garage 里这把 key 只被授权到某个已存在的桶，建桶会直接报错），
    此时自动退回**当前图片备份所用的桶**，用 `videos/` 前缀隔离，
    保证视频转储不会因为「没有独立桶」而整体不可用。
    """
    from tools.media_backup import active_settings
    from tools.s3_client import S3Settings

    cfg = await active_settings(session)
    if cfg is None:
        raise RuntimeError("未配置可用的 S3 存储")
    base: S3Settings = cfg["settings"]
    if VIDEO_BUCKET and VIDEO_BUCKET != base.bucket:
        candidate = replace(base, bucket=VIDEO_BUCKET)
        if await _bucket_usable(candidate):
            return candidate, ""
        utils.logger.warning(
            f"[video_store] 桶 {VIDEO_BUCKET} 不存在且建桶失败，"
            f"退回 {base.bucket}/videos/ 前缀（如需独立桶请在对象存储侧创建并授权）")
    return base, "videos/"


async def ensure_bucket(settings) -> None:
    from tools.s3_client import call

    try:
        await call(settings, "head_bucket", Bucket=settings.bucket)
        return
    except Exception:
        pass
    try:
        await call(settings, "create_bucket", Bucket=settings.bucket)
        utils.logger.info(f"[video_store] 已创建桶 {settings.bucket}")
    except Exception as e:
        raise RuntimeError(f"桶 {settings.bucket} 不存在且创建失败：{e}") from e


async def enqueue_video(session, *, platform: str, content_id: str,
                        source_url: str, story_id: Optional[int] = None,
                        backup_urls: Optional[List[str]] = None,
                        status: str = "pending",
                        ext: Optional[Dict[str, Any]] = None) -> Optional[int]:
    """登记一条待转储视频。同 (platform, content_id) 幂等：已存在只补候选直链。

    抓取侧在「开关打开」时调用，只写一行、不发任何视频请求，不阻塞抓取。

    Args:
        status: 初始状态。默认 ``pending``（批处理会立刻领取并开始下载）；
            传 ``deferred`` 表示「只登记、先不下载」—— ``claim_pending``
            只领取 pending/failed，deferred 会一直躺在队列里等人工放行
            （见 tools/t66y_video_relink.py --release）。
        ext:    附加元信息（如来源页面 URL、回填时间），并入 row.ext。
    """
    content_id, source_url = str(content_id or ""), str(source_url or "").strip()
    if not content_id or not source_url:
        return None
    # 草榴一条帖子可能有多段视频（正文里多个 <video>），按 source_url 各成一行；
    # 其它平台（小红书等）一条内容只有一个视频，仍按 (platform, content_id) 定位，
    # 这样同一个帖子重复登记只会补候选直链，不会凭空多出一行。
    conds = [VideoAsset.platform == platform, VideoAsset.content_id == content_id]
    if str(platform).lower() == "t66y":
        conds.append(VideoAsset.source_url == source_url)
    row = (await session.execute(
        select(VideoAsset).where(*conds).order_by(VideoAsset.id).limit(1)
    )).scalars().first()
    if row is None:
        row = VideoAsset(
            platform=platform, content_id=content_id, story_id=story_id,
            source_url=source_url, backup_urls=list(backup_urls or []),
            status=status or "pending", bucket=VIDEO_BUCKET,
            ext=dict(ext or {}),
        )
        session.add(row)
        await session.flush()
        return row.id
    if story_id and not row.story_id:
        row.story_id = story_id
    if ext:
        merged = dict(row.ext or {})
        merged.update(ext)
        row.ext = merged
    urls = list(row.backup_urls or [])
    for u in [source_url, *(backup_urls or [])]:
        if u and u not in urls and u != row.source_url:
            urls.append(u)
    row.backup_urls = urls
    # 已达上限（需人工处理）的不因重新抓取而自动复活：只能从界面手动重试，
    # 否则同一份坏链接会被反复抓取反复拉起，白白占住批处理槽位。
    if row.status == "failed" and not (row.ext or {}).get("manual_required"):
        row.status = "pending"
        row.last_error = None
        row.retry_count = 0
        row.ext = clear_attempts(row.ext)
    await session.flush()
    return row.id


async def _fetch_to_file(client: httpx.AsyncClient, url: str, dst: Path,
                        platform: str = "") -> Dict[str, Any]:
    """流式下载到临时文件；返回原始大小 / Content-Type，绝不整包读进内存。"""
    headers = {"User-Agent": USER_AGENT,
               "Referer": _referer_for_platform(url, platform)}
    size = 0
    ctype = ""
    async with client.stream("GET", url, headers=headers,
                             timeout=DOWNLOAD_TIMEOUT_SEC,
                             follow_redirects=True) as resp:
        if resp.status_code != 200:
            raise FetchError(f"视频源返回 HTTP {resp.status_code}",
                             status=resp.status_code,
                             kind=("transport" if resp.status_code >= 500 else "http"),
                             url=url)
        ctype = (resp.headers.get("content-type") or "").split(";")[0].strip().lower()
        if any(bad in ctype for bad in _BAD_TYPES):
            raise FetchError(f"视频源返回了非媒体内容（{ctype}），可能是防盗链页",
                             status=resp.status_code, kind="content", url=url)
        with open(dst, "wb") as fh:
            async for chunk in resp.aiter_bytes(chunk_size=256 * 1024):
                size += len(chunk)
                if size > MAX_VIDEO_BYTES:
                    raise FetchError(
                        f"源片超过 {MAX_VIDEO_BYTES // 1024 // 1024}MB 上限",
                        kind="limit", url=url)
                fh.write(chunk)
    if size < 1024:
        raise FetchError(f"源片过小（{size} 字节），疑似错误页",
                         kind="content", url=url)
    return {"size": size, "content_type": ctype, "source_kind": "file"}


def _referer_for_platform(url: str, platform: str = "") -> str:
    """按来源平台给 Referer（xhs CDN 缺 Referer 直接 403）。

    已知 `platform` 时优先用它：草榴正文视频挂在第三方图床（imgly.net /
    thumbsnap.com），从 URL 推不出站点，按域名推断只能退到 baidu 这个
    兜底值；而带站点 Referer 才是这些图床认可的口径（取图链路同此约定）。
    """
    from tools import fetch_proxy

    if platform and fetch_proxy.referer_for(platform) != fetch_proxy.referer_for(""):
        return fetch_proxy.referer_for(platform)
    return fetch_proxy.referer_for(fetch_proxy.platform_of_url(url))


async def _transcode_hls_url(url: str, dst: Path, proxy: str = "") -> Dict[str, Any]:
    """HLS 播放列表：ffmpeg 直接读 URL 分片并输出 H.264/AAC MP4。

    ``proxy`` 必须是 **HTTP 代理**：ffmpeg 的 ``-http_proxy`` /
    ``http_proxy`` 环境变量都不认 SOCKS 协议，传 ``socks5://`` 只会让转码
    白等一轮超时。调用方负责用 ``fetch_proxy.ffmpeg_proxy()`` 先换算，
    拿不到 HTTP 入口时传空串（直连）。
    """
    import os as _os

    from media_downloader.ffmpeg import ffmpeg_path
    from tools import fetch_proxy

    executable = ffmpeg_path()
    if not executable:
        raise RuntimeError("HLS 源需要 ffmpeg，但镜像内不可用")
    args = [executable, "-hide_banner", "-loglevel", "error", "-y"]
    env = None
    http_proxy = fetch_proxy.ffmpeg_proxy(proxy)
    if http_proxy:
        args += ["-http_proxy", http_proxy]
        env = dict(_os.environ)
        env.update({"http_proxy": http_proxy, "https_proxy": http_proxy,
                    "HTTP_PROXY": http_proxy, "HTTPS_PROXY": http_proxy})
    args += ["-i", url,
             "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
             "-pix_fmt", "yuv420p", "-c:a", "aac", "-b:a", "128k",
             "-movflags", "+faststart", "-f", "mp4", str(dst)]
    proc = await asyncio.create_subprocess_exec(
        *args,
        stdout=asyncio.subprocess.DEVNULL, stderr=asyncio.subprocess.PIPE,
        env=env,
    )
    _, err = await asyncio.wait_for(proc.communicate(), timeout=DOWNLOAD_TIMEOUT_SEC)
    if proc.returncode != 0 or not dst.exists() or dst.stat().st_size < 1024:
        detail = (err or b"").decode("utf-8", "replace")[-400:]
        raise RuntimeError(f"HLS 转码失败（{proc.returncode}）：{detail}")
    return {"size": dst.stat().st_size, "content_type": "application/vnd.apple.mpegurl",
            "source_kind": "hls"}


async def _pull_source(url: str, src: Path, out: Path, row_id: int,
                       platform: str = "") -> Dict[str, Any]:
    """取回并归一化单个候选地址：**直连优先，失败改走 FETCH_PROXY 代理**。

    代理只影响「下载/取流」这一段；上传仍走内网 endpoint 那套逻辑。
    返回 info（含 via_proxy 标记），供记录里留痕。
    """
    from media_downloader.ffmpeg import normalize_video, probe_video
    from tools import fetch_proxy

    from tools import host_policy

    # 地址池：只能走代理的域名直接走代理（跳过本地 6s 超时）；
    # 已判 dead 的域名直接失败，不再白等一次下载。
    candidates = await host_policy.candidates_for(
        url, proxy=fetch_proxy.proxy_url())
    if not candidates:
        raise RuntimeError(
            f"域名 {host_policy.host_of(url)} 已被判定不可达（host_policy=dead），跳过")

    last_exc: Optional[BaseException] = None
    for proxy in candidates:
        use_proxy = bool(proxy)
        kwargs: Dict[str, Any] = {"trust_env": False,
                                  **_fetch_proxy_timeout(proxy)}
        if proxy:
            kwargs["proxy"] = proxy
        try:
            async with httpx.AsyncClient(**kwargs) as client:
                # 先用 URL 后缀判断 HLS，避免把播放列表存成假视频
                if ".m3u8" in url.lower():
                    info = await _transcode_hls_url(url, src, proxy=proxy)
                    shutil.move(str(src), str(out))
                    info["via_proxy"] = use_proxy
                    await host_policy.record_success(url, via_proxy=use_proxy)
                    return info
                log_event(row_id, "下载中…" if not use_proxy
                          else f"下载中（经代理 {fetch_proxy.mask_proxy(proxy)}）…")
                info = await _fetch_to_file(client, url, src, platform)
                log_event(row_id, f"下载完成：{info.get('size')} 字节")
                _check_cancel(row_id)
                probe = await probe_video(src)
                log_event(row_id, f"归一化：源 {probe.get('codec_v') or '?'}/"
                                   f"{probe.get('codec_a') or '-'}")
                norm = await normalize_video(src, out, probe)
                log_event(row_id, "重封装完成（无需重编码）"
                          if norm.get("remuxed") else "转码完成")
                _check_cancel(row_id)
                final_out = Path(norm["path"])
                info["transcoded"] = bool(norm.get("transcoded"))
                if not norm.get("available"):
                    utils.logger.warning(
                        f"[video_store] ffmpeg 不可用，降级为原样转储 {url[:80]}")
                    final_out = src
                info.update(probe)
                info["via_proxy"] = use_proxy
                if final_out != out:
                    shutil.move(str(final_out), str(out))
                await host_policy.record_success(url, via_proxy=use_proxy)
                return info
        except VideoCancelled:
            raise
        except Exception as e:  # noqa: BLE001
            last_exc = e
            for p in (src, out):
                if p.exists():
                    p.unlink(missing_ok=True)
            if not use_proxy and fetch_proxy.should_try_proxy(e):
                utils.logger.info(
                    "[video_store] 直连失败(%s: %s)，改用代理重试：%s",
                    type(e).__name__, str(e)[:120], url)
                log_event(row_id, f"直连失败（{type(e).__name__}），改用代理重试")
                continue
            raise
    await host_policy.record_failure(
        url, error=f"{type(last_exc).__name__}: {str(last_exc)[:200]}")
    raise last_exc or RuntimeError("取回失败")  # pragma: no cover


def _reusable_stage(row) -> Optional[Path]:
    """上次下载/转码留下的产物是否还能直接复用（只重试上传，不重下）。"""
    ext = row.ext if isinstance(row.ext, dict) else {}
    raw = ext.get("staged_path")
    if not raw:
        return None
    path = Path(str(raw))
    try:
        if path.is_file() and path.stat().st_size > 1024:
            return path
    except OSError:
        return None
    return None


def cover_key_for(object_key: str) -> str:
    """封面对象键：与视频同目录、同名加 `-cover.jpg`。

    `videos/t66y/123/abc.mp4` → `videos/t66y/123/abc-cover.jpg`
    （放同目录便于按前缀清理，也避免不同视频的封面撞名）。
    """
    key = str(object_key or "")
    if key.lower().endswith(".mp4"):
        return key[:-4] + "-cover.jpg"
    return key + "-cover.jpg"


async def _extract_cover(video: Path, out: Path, at: float = 1.0) -> bool:
    """从视频里抽一帧做封面（转储成功后顺带生成，失败不影响转储）。

    为什么要封面：草榴帖子的视频没有可复用的配图，列表/播放器一直是灰底
    + 胶片图标；小红书能显示封面是因为它本来就有笔记配图。
    """
    from media_downloader.ffmpeg import ffmpeg_path

    exe = ffmpeg_path()
    if not exe:
        return False
    args = [exe, "-hide_banner", "-loglevel", "error", "-y",
            "-ss", str(at), "-i", str(video), "-frames:v", "1",
            # 宽 640 够做缩略图，体积通常 20~60KB
            "-vf", "scale=640:-2", "-q:v", "4", str(out)]
    try:
        proc = await asyncio.create_subprocess_exec(
            *args, stdout=asyncio.subprocess.DEVNULL,
            stderr=asyncio.subprocess.DEVNULL)
        await asyncio.wait_for(proc.wait(), timeout=60)
        return proc.returncode == 0 and out.exists() and out.stat().st_size > 512
    except Exception:  # noqa: BLE001
        return False


def _stage_dir(row_id: int) -> Path:
    """下载产物的暂存目录（跨重试复用；放在挂载卷里，容器重启也不丢）。"""
    base = Path(os.getenv("VIDEO_STAGE_DIR", "") or (Path("data") / "video_stage"))
    return base / str(int(row_id))


def _fetch_proxy_timeout(proxy: str) -> Dict[str, Any]:
    from tools import fetch_proxy

    return fetch_proxy.proxy_timeout_kwargs(proxy)


async def archive_video(session, row: VideoAsset, settings,
                        key_prefix: str = "") -> Dict[str, Any]:
    """单条转储：下载 → 归一化 → 上传 → 校验。成功写回准确的原始大小。"""
    from tools.s3_client import head_object, upload_file

    if row.status == "uploaded" and row.object_key:
        head = await head_object(settings, row.object_key)
        if head is not None:
            return {"ok": True, "skipped": True, "id": row.id}

    row.status = "uploading"
    # 记录"真正开始处理"的时间：列表页的「耗时」要用它算，
    # 不能用 created_at —— deferred 可能排了几小时，那个数只会越刷越大。
    _ext = dict(row.ext or {})
    _ext["started_at"] = _now().isoformat()
    row.ext = _ext
    await session.commit()
    log_event(row.id, f"开始转储：{row.source_url[:80]}")
    _check_cancel(row.id)

    # 暂存目录：**不随失败删除**。下载 45MB 要 8 分钟，一次上传超时就把产物丢掉、
    # 下次从零重下（实测同一视频重下 3 次）——这是最贵的浪费。
    # 放到 data/video_stage/<id>（挂载卷内），失败后下次直接复用产物，只重试上传。
    tmp_dir = _stage_dir(row.id)
    tmp_dir.mkdir(parents=True, exist_ok=True)
    reused = False
    try:
        urls = [row.source_url, *(row.backup_urls or [])]
        last_error = ""
        via_proxy = False
        # 上次已下载/转码完成、只是上传失败的产物：直接复用，跳过下载与转码
        staged = _reusable_stage(row)
        if staged is not None:
            out = staged
            reused = True
            log_event(row.id, f"复用上次已下载的产物（{out.stat().st_size} 字节），"
                              f"跳过下载与转码，直接重试上传")
            utils.logger.info(
                "[video_store] #%s 复用暂存产物 %s，跳过重新下载", row.id, out)
        for url in ([] if reused else [u for u in urls if u]):
            src = tmp_dir / "source.bin"
            out = tmp_dir / "normalized.mp4"
            try:
                # 直连优先，失败改用 FETCH_PROXY 代理再试一次（见 _pull_source）
                info = await _pull_source(url, src, out, row.id, row.platform)
                via_proxy = bool(info.pop("via_proxy", False))
                # 归一化产物落盘后统一用 out；ffmpeg 不可用时降级为源文件
                if not out.exists() and src.exists():
                    shutil.move(str(src), str(out))

                if not out.exists() or out.stat().st_size < 1024:
                    raise RuntimeError("转储产物为空")
                # 先落盘记录：后续上传失败/超时，下次可直接复用，不必重下
                _ext = dict(row.ext or {})
                _ext["staged_path"] = str(out)
                row.ext = _ext
                await session.commit()
                with open(out, "rb") as fh:
                    head = fh.read(64)
                if b"ftyp" not in head:
                    raise RuntimeError("产物不是 MP4（缺少 ftyp box）")

                original_size = int(info["size"])
                stored_size = out.stat().st_size
                checksum = await asyncio.to_thread(_sha256_file, out)
                key = f"{key_prefix}{row.platform}/{row.content_id}/{checksum[:16]}.mp4"

                log_event(row.id, f"上传 {stored_size} 字节 → {settings.bucket}/{key}")
                await ensure_bucket(settings)
                # 容器内上传优先走内网 endpoint（NAT 回流链路上大包长连接会被掐断，
                # 报 ConnectionClosedError）。内网不可用时自动回退公网配置。
                from tools.s3_client import _is_connection_error

                upload_settings, _ = await video_settings(
                    session, bucket=settings.bucket, internal=True)
                using_internal = upload_settings.endpoint != settings.endpoint
                log_event(row.id, "上传端点：" + (
                    f"内网 {upload_settings.endpoint}" if using_internal
                    else f"{upload_settings.endpoint}（未配置内网或与公网相同）"))
                upload_t0 = time.monotonic()
                # 上传阶段自带 3 次重试：产物已暂存，重试**只重传不重下**。
                # 之前一次上传抖动就让整条任务失败，下次从零下载 45MB（实测重下 3 次）。
                for up_attempt in range(3):
                    try:
                        try:
                            await upload_file(upload_settings, str(out), key, "video/mp4")
                        except Exception as e:
                            if using_internal and _is_connection_error(e):
                                utils.logger.warning(
                                    "[video_store] 内网上传失败，回退公网 endpoint：%s", e)
                                log_event(row.id, "内网不可用（"
                                          f"{type(e).__name__}），已回退公网，"
                                          f"耗时 {time.monotonic() - upload_t0:.1f}s")
                                upload_settings = settings
                                upload_t0 = time.monotonic()
                                await upload_file(settings, str(out), key, "video/mp4")
                            else:
                                raise
                        obj = await head_object(upload_settings, key)
                        if obj is None:
                            raise RuntimeError("上传后 head_object 查无此对象")
                        break
                    except Exception as e:
                        if up_attempt >= 2:
                            raise
                        delay = 5 * (2 ** up_attempt)
                        log_event(row.id,
                                  f"上传失败（{type(e).__name__}），{delay}s 后重试 "
                                  f"{up_attempt + 1}/3（产物已暂存，不会重新下载）")
                        utils.logger.warning(
                            "[video_store] #%s 上传失败，%ss 后重试：%s",
                            row.id, delay, str(e)[:150])
                        await asyncio.sleep(delay)
                # 封面：抽第 1 秒的一帧，单独上传成 -cover.jpg。
                # 失败只记日志，绝不影响"视频已转储"这个结论。
                cover_key = ""
                try:
                    cover_path = out.parent / "cover.jpg"
                    if await _extract_cover(out, cover_path):
                        cover_key = cover_key_for(key)
                        await upload_file(upload_settings, str(cover_path),
                                          cover_key, "image/jpeg")
                        log_event(row.id, f"封面已生成：{cover_key}")
                except Exception as e:  # noqa: BLE001
                    cover_key = ""
                    utils.logger.warning(
                        "[video_store] #%s 封面生成失败（不影响转储）：%s",
                        row.id, str(e)[:150])

                log_event(row.id, f"上传完成，耗时 {time.monotonic() - upload_t0:.1f}s"
                                  + ("（公网）" if upload_settings.endpoint == settings.endpoint
                                     else "（内网）"))
                if obj.get("ContentLength") is not None:
                    stored_size = int(obj["ContentLength"])

                row.object_key = key
                row.bucket = settings.bucket
                row.status = "uploaded"
                row.mime_type = "video/mp4"
                row.original_size_bytes = original_size
                row.stored_size_bytes = stored_size
                row.checksum = checksum
                row.codec_v = info.get("codec_v") or "h264"
                row.codec_a = info.get("codec_a") or "aac"
                row.duration_sec = info.get("duration_sec") or None
                row.uploaded_at = _now()
                row.last_error = None
                row.last_attempt_at = _now()
                ext = dict(row.ext or {})
                ext["source_kind"] = info.get("source_kind", "file")
                if cover_key:
                    ext["cover_key"] = cover_key
                ext["transcoded"] = bool(info.get("transcoded"))
                if via_proxy:
                    # 靠代理救回来的那次留痕，方便事后判断出口是否该常开
                    ext["last_fetch_via_proxy"] = True
                else:
                    ext.pop("last_fetch_via_proxy", None)
                ext.pop("staged_path", None)
                row.ext = clear_attempts(ext)
                await session.commit()
                shutil.rmtree(tmp_dir, ignore_errors=True)
                utils.logger.info(
                    f"[video_store] 已转储 {row.content_id} → {settings.bucket}/{key} "
                    f"原始 {original_size}B / 存储 {stored_size}B")
                log_event(row.id, f"转储完成：{settings.bucket}/{key}"
                                  f"（原始 {original_size}B / 存储 {stored_size}B）")
                return {"ok": True, "id": row.id,
                        "original_size_bytes": original_size,
                        "stored_size_bytes": stored_size}
            except VideoCancelled:
                raise
            except Exception as e:
                last_error = f"{type(e).__name__}: {e}"
                utils.logger.warning(
                    f"[video_store] 候选地址失败 {row.content_id}: {last_error}")
                # 复用的产物**不能删**（上传失败重试还要用它）；
                # 只有本次真下载出来的半成品才清掉。
                for p in ([src] if reused else [src, out]):
                    if p.exists():
                        p.unlink(missing_ok=True)
                continue
        raise RuntimeError(last_error or "没有可用的视频源地址")
    except VideoCancelled:
        row.status = "cancelled"
        row.last_error = "已手动终止"
        await session.commit()
        log_event(row.id, "已手动终止")
        return {"ok": False, "id": row.id, "error": "已手动终止", "cancelled": True}
    except Exception as e:
        row.retry_count = int(row.retry_count or 0) + 1
        row.last_error = str(e)[:1000]
        row.last_attempt_at = _now()
        max_retries = int(row.max_retries or MAX_ATTEMPTS)
        ext = append_attempt(
            row.ext, url=row.source_url or "", platform=row.platform or "",
            via_proxy=False, proxy="", error=str(e),
            at=row.last_attempt_at.isoformat())
        row.status = "failed"
        if row.retry_count >= max_retries:
            # 自动重试到顶：停止自动重试，转「需人工处理」，界面给手动重试入口
            ext["manual_required"] = True
            ext["exhausted_at"] = row.last_attempt_at.isoformat()
            log_event(row.id, f"失败（已达 {max_retries} 次上限，需人工重试）："
                              f"{row.last_error[:200]}")
        else:
            ext["manual_required"] = False
            log_event(row.id, f"失败（第 {row.retry_count}/{max_retries} 次）："
                              f"{row.last_error[:200]}")
        row.ext = ext
        await session.commit()
        # 重试到顶才清暂存；还有重试机会就留着，下次只重传不重下
        if row.retry_count >= max_retries:
            ext.pop("staged_path", None)
            row.ext = ext
            await session.commit()
            shutil.rmtree(tmp_dir, ignore_errors=True)
        return {"ok": False, "id": row.id, "error": row.last_error}
    finally:
        # 取消/异常退出时不删暂存（下次还要复用）；成功路径自己清理
        pass


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        for chunk in iter(lambda: fh.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


async def _story_video_sources(session, story_id: int) -> Dict[str, Any]:
    """解析某条 story 可用的视频源。

    优先用抓取时已落在 `story_chapter.ext.video_url` 的直链（抓取当时最可信）；
    存量帖没有该字段时（早期 SSR 驼峰字段解析为空）再免登录拉一次详情页补解析。
    返回 `{"platform","content_id","source_url","backup_urls"}` 或 `{"error": ...}`。
    """
    from database.models_v2 import SourceSite, StoryChapter

    row = (await session.execute(
        select(StoryChapter, SourceSite.code)
        .join(SourceSite, SourceSite.id == StoryChapter.source_site_id)
        .where(StoryChapter.story_id == story_id,
               StoryChapter.deleted_at.is_(None))
        .order_by(StoryChapter.seq_no)
        .limit(1)
    )).first()
    if row is None:
        return {"error": "内容不存在或已删除"}
    chapter, platform = row[0], row[1]
    ext = chapter.ext if isinstance(chapter.ext, dict) else {}
    note_type = str(ext.get("type") or "")
    content_id = str(chapter.source_content_id or "")
    urls = [u.strip() for u in
            str(ext.get("video_url") or "").split(",") if u.strip()]

    # 已知是图文帖就别白跑一次网络请求
    if note_type and note_type != "video":
        return {"error": "该内容不是视频帖"}

    # 优先重新解析 SSR：ext.video_url 是抓取当时写死的候选顺序，老数据把
    # originVideoKey（HEVC 原片）排在最前，必然触发重编码；SSR 能拿到 h264
    # 兼容档，下载后直接 `-c copy`。只有 SSR 不可用（token 过期/网络）才退回 ext。
    if chapter.source_url:
        try:
            from media_platform.xhs.media import extract_video_urls
            from media_platform.xhs.ssr import fetch_note_by_url

            data = await fetch_note_by_url(chapter.source_url)
            item = data.get("note_item") or {}
            note_type = str(item.get("type") or note_type)
            ssr_urls = extract_video_urls(item)
            if ssr_urls:
                urls = ssr_urls
        except Exception as e:
            utils.logger.warning(
                "[video_store] SSR 重解析失败，退回 ext 直链：%s", e)

    if note_type and note_type != "video":
        return {"error": "该内容不是视频帖"}
    if not urls:
        return {"error": "没有解析到可用的视频直链"}
    return {"platform": platform or "xhs", "content_id": content_id,
            "source_url": urls[0], "backup_urls": urls[1:]}


async def backfill_story(session, story_id: int) -> Dict[str, Any]:
    """按 story 补建一条转储登记（幂等）。视频下载交给批处理，不阻塞请求。"""
    info = await _story_video_sources(session, story_id)
    if info.get("error"):
        return {"ok": False, "error": info["error"]}
    vid = await enqueue_video(
        session, platform=info["platform"], content_id=info["content_id"],
        source_url=info["source_url"], story_id=story_id,
        backup_urls=info.get("backup_urls") or [])
    await session.commit()
    if vid is None:
        return {"ok": False, "error": "视频登记失败"}
    row = (await session.execute(
        select(VideoAsset).where(VideoAsset.id == vid)
    )).scalar_one()
    return {"ok": True, "id": row.id, "status": row.status,
            "content_id": info["content_id"]}


_STALE_UPLOAD_MIN = int(os.getenv("VIDEO_STALE_UPLOAD_MIN", "15"))
_ARCHIVE_TIMEOUT = float(os.getenv("VIDEO_ARCHIVE_TIMEOUT", "1800"))
#: 批内并发：下载+转码是 IO/CPU 混合型，2 太保守（实测单条 8~18 分钟时
#: 吞吐只有 1~2 条/小时），默认提到 3；带宽/CPU 富余可调到 4。
_BATCH_CONCURRENCY = int(os.getenv("VIDEO_BATCH_CONCURRENCY", "3"))


#: 本进程正在处理的记录 → 领取时刻（monotonic）。用于区分「真在跑」与「僵尸」。
_STARTED_AT: Dict[int, float] = {}


async def reap_stale_uploading(session) -> int:
    """回收僵尸 uploading 记录。

    进程崩溃 / 容器重启会把记录永久留在 uploading（批量只捡 pending/failed），
    表现为「一直转码中」且永不重试，超过阈值就重新排队。

    注意判据必须是「本进程没在跑」而不是只看 created_at —— 一条排队很久的
    pending 被领取后 created_at 仍是旧的，只看时间会把它立刻打回 pending，
    造成同一条被反复领取、永远跑不完。
    """
    cutoff = datetime.now(timezone.utc) - timedelta(minutes=_STALE_UPLOAD_MIN)
    rows = (await session.execute(
        select(VideoAsset.id).where(
            VideoAsset.status == "uploading",
            VideoAsset.created_at < cutoff,
        )
    )).scalars().all()
    stale = [rid for rid in rows if rid not in _STARTED_AT]
    if not stale:
        return 0
    res = await session.execute(
        update(VideoAsset)
        .where(VideoAsset.id.in_(stale), VideoAsset.status == "uploading")
        .values(status="pending", last_error="上传中断，已重新排队")
    )
    await session.commit()
    reaped = res.rowcount or 0
    if reaped:
        utils.logger.warning("[video_store] 回收 %d 条僵尸 uploading 记录", reaped)
    return reaped


async def _mark_failed(row_id: int, message: str) -> None:
    """把一条记录标记为失败（独立 session，失败不影响批处理）。"""
    try:
        async with _v2_session() as s:
            if s is None:
                return
            row = (await s.execute(
                select(VideoAsset).where(VideoAsset.id == row_id)
            )).scalar_one_or_none()
            if row is None or row.status == "uploaded":
                return
            row.status = "failed"
            row.last_error = message[:500]
            row.retry_count = (row.retry_count or 0) + 1
            row.last_attempt_at = _now()
            max_retries = int(row.max_retries or MAX_ATTEMPTS)
            ext = append_attempt(
                row.ext, url=row.source_url or "", platform=row.platform or "",
                via_proxy=False, proxy="", error=message,
                at=row.last_attempt_at.isoformat())
            ext["manual_required"] = row.retry_count >= max_retries
            if ext["manual_required"]:
                ext["exhausted_at"] = row.last_attempt_at.isoformat()
            row.ext = ext
            await s.commit()
    except Exception as e:
        utils.logger.warning("[video_store] 标记失败记录出错 #%s: %s", row_id, e)


async def _mark_cancelled(row_id: int) -> None:
    """把一条记录标记为手动终止（独立 session）。"""
    try:
        async with _v2_session() as s:
            if s is None:
                return
            row = (await s.execute(
                select(VideoAsset).where(VideoAsset.id == row_id)
            )).scalar_one_or_none()
            if row is None or row.status in ("uploaded", "cancelled"):
                return
            row.status = "cancelled"
            row.last_error = "已手动终止"
            await s.commit()
            log_event(row_id, "已手动终止")
    except Exception as e:
        utils.logger.warning("[video_store] 标记终止记录出错 #%s: %s", row_id, e)


async def cancel_video(session, row_id: int) -> Dict[str, Any]:
    """手动终止一条转储：标记取消 + 中断正在跑的协程。

    `pending` 的直接落库；`uploading` 的会取消对应协程（下载/上传中也会中断），
    协程被取消后 `_one` 负责把状态落成 cancelled。
    """
    row = (await session.execute(
        select(VideoAsset).where(VideoAsset.id == row_id)
    )).scalar_one_or_none()
    if row is None:
        return {"ok": False, "error": "记录不存在"}
    if row.status == "uploaded":
        return {"ok": False, "error": "该视频已转储完成，无需终止"}

    _CANCEL.add(row_id)
    task = _RUNNING.get(row_id)
    if task is not None and not task.done():
        task.cancel()
    row.status = "cancelled"
    row.last_error = "已手动终止"
    await session.commit()
    log_event(row_id, "手动终止")
    return {"ok": True, "id": row_id, "status": "cancelled"}


async def cancel_pending(session) -> Dict[str, Any]:
    """把所有排队中/处理中的转储全部终止（界面「全部终止」）。"""
    rows = (await session.execute(
        select(VideoAsset).where(
            VideoAsset.status.in_(("pending", "uploading", "failed")))
    )).scalars().all()
    for row in rows:
        _CANCEL.add(row.id)
        task = _RUNNING.get(row.id)
        if task is not None and not task.done():
            task.cancel()
        row.status = "cancelled"
        row.last_error = "已手动终止"
        log_event(row.id, "手动终止（批量）")
    await session.commit()
    return {"ok": True, "cancelled": len(rows)}


_EXEC_SEM: Optional[asyncio.Semaphore] = None


def _exec_sem() -> asyncio.Semaphore:
    """全局执行并发上限（跨批次共享）。"""
    global _EXEC_SEM
    if _EXEC_SEM is None:
        _EXEC_SEM = asyncio.Semaphore(max(1, _BATCH_CONCURRENCY))
    return _EXEC_SEM


async def claim_pending(session, limit: int) -> List[int]:
    """原子领取待处理记录：pending/failed → uploading，返回真正领到的 id。

    用「条件 UPDATE + RETURNING」而不是先查后改：多个批次（后台循环 +
    手动触发 + 多标签页）同时跑时不会重复处理同一条。
    """
    cand = (await session.execute(
        select(VideoAsset.id).where(
            VideoAsset.status.in_(("pending", "failed")),
            VideoAsset.retry_count < VideoAsset.max_retries,
        ).order_by(VideoAsset.id).limit(limit)
    )).scalars().all()
    if not cand:
        return []
    res = await session.execute(
        update(VideoAsset)
        .where(
            VideoAsset.id.in_(cand),
            VideoAsset.status.in_(("pending", "failed")),
        )
        .values(status="uploading")
        .returning(VideoAsset.id)
    )
    claimed = [int(x) for x in res.scalars().all()]
    await session.commit()
    return claimed


async def run_video_batch(limit: int = 5) -> Dict[str, Any]:
    """领取并处理一批待转储记录。

    **不再整批持锁**：以前一批没跑完，后面所有 ``run`` 都返回
    ``{"running": true}`` 空转；一条卡住（内网不可达 / 上传重试）就把整个
    队列堵死，界面上表现为「全部卡在排队」。现在改成
    「原子领取 + 全局并发信号量」：
      - 领取靠 DB 条件 UPDATE，多批次并发也不会重复；
      - 执行受 ``_exec_sem`` 限制总并发（``VIDEO_BATCH_CONCURRENCY`` 默认 2）；
      - 上一批还在跑，后续批次照样能领走剩余记录。
    每条用独立 AsyncSession（AsyncSession 不能并发共用），单条超时后标记
    失败继续，不会拖死整批。
    """
    async with _v2_session() as session:
        if session is None:
            return {"processed": 0, "error": "配置库不可用"}
        await reap_stale_uploading(session)
        claimed = await claim_pending(session, limit)
        if not claimed:
            return {"processed": 0}
        try:
            settings, prefix = await video_target(session)
        except Exception as e:
            # 领取了却拿不到存储配置：退回 pending，别让它们卡在 uploading
            await session.execute(
                update(VideoAsset).where(VideoAsset.id.in_(claimed))
                .values(status="pending", last_error=f"存储不可用：{e}")
            )
            await session.commit()
            return {"processed": 0, "error": str(e)}

    sem = _exec_sem()

    async def _one(row_id: int) -> bool:
        async with sem:
            _STARTED_AT[row_id] = time.monotonic()
            task = asyncio.current_task()
            if task is not None:
                _RUNNING[row_id] = task
            try:
                if row_id in _CANCEL:
                    await _mark_cancelled(row_id)
                    return False
                async with _v2_session() as s2:
                    if s2 is None:
                        return False
                    row = (await s2.execute(
                        select(VideoAsset).where(VideoAsset.id == row_id)
                    )).scalar_one_or_none()
                    if row is None or row.status == "uploaded":
                        return bool(row is not None)
                    if row.status == "cancelled":
                        return False
                    res = await asyncio.wait_for(
                        archive_video(s2, row, settings, prefix),
                        timeout=_ARCHIVE_TIMEOUT)
                    return bool(res.get("ok"))
            except asyncio.CancelledError:
                await _mark_cancelled(row_id)
                return False
            except asyncio.TimeoutError:
                utils.logger.warning(
                    "[video_store] #%s 处理超时（>%ds），标记失败继续",
                    row_id, int(_ARCHIVE_TIMEOUT))
                await _mark_failed(row_id, f"处理超时（>{int(_ARCHIVE_TIMEOUT)}s）")
                return False
            except Exception as e:
                utils.logger.warning(
                    "[video_store] #%s 处理失败：%s: %s",
                    row_id, type(e).__name__, str(e)[:200])
                await _mark_failed(row_id, f"{type(e).__name__}: {str(e)[:200]}")
                return False
            finally:
                _STARTED_AT.pop(row_id, None)
                _RUNNING.pop(row_id, None)
                _CANCEL.discard(row_id)

    results = await asyncio.gather(*[_one(rid) for rid in claimed])
    ok = sum(1 for x in results if x)
    utils.logger.info("[video_store] 批处理完成：%d 条，成功 %d 条",
                      len(claimed), ok)
    return {"processed": len(claimed), "succeeded": ok}


_BATCH_LOCK = asyncio.Lock()


async def restore_videos(session, ids: Optional[List[int]] = None) -> Dict[str, Any]:
    """把**终态失败**的视频批量恢复回队列（手动操作）。

    终态 = 自动重试已用尽（`ext.manual_required`）或 `retry_count >= max_retries`。
    这类记录 `claim_pending` 不会再挑，必须人工放行；界面「恢复」按钮与
    `POST /videos/restore` 都走这里。

    `ids` 为空时恢复**全部**终态失败项（谨慎：可能一次放回上万条）。
    uploaded / uploading / pending 一律跳过，不会重下已完成的对象。
    """
    from sqlalchemy import or_, update

    conds = [VideoAsset.status == "failed"]
    if ids:
        conds.append(VideoAsset.id.in_([int(i) for i in ids]))
    else:
        conds.append(or_(
            VideoAsset.retry_count >= VideoAsset.max_retries,
            VideoAsset.ext["manual_required"].as_boolean().is_(True),
        ))
    res = await session.execute(
        update(VideoAsset).where(*conds).values(
            status="pending", retry_count=0, last_error=None,
            next_retry_at=None, last_attempt_at=None,
        )
    )
    await session.commit()
    return {"ok": True, "restored": int(res.rowcount or 0)}


async def retry_video(session, video_id: int) -> Dict[str, Any]:
    """手动重试单条视频转储（界面入口）。

    **只作用于失败项**：``uploaded`` 的直接跳过（不重新下载、不覆盖已成功的
    对象），``uploading`` 的拒绝（正在跑）。重试即把 retry_count 归零、
    清掉失败明细，重新交给后台批处理。
    """
    row = (await session.execute(
        select(VideoAsset).where(VideoAsset.id == video_id)
    )).scalar_one_or_none()
    if row is None:
        return {"ok": False, "error": "视频记录不存在"}
    if row.status == "uploaded":
        return {"ok": False, "skipped": True,
                "error": "该视频已转储完成，重试已跳过"}
    if row.status == "uploading":
        return {"ok": False, "error": "该视频正在处理中，请先终止再重试"}
    row.status = "pending"
    row.retry_count = 0
    row.last_error = None
    row.ext = clear_attempts(row.ext)
    await session.commit()
    log_event(row.id, "人工重试：已重新排队")
    return {"ok": True, "id": video_id, "status": "pending"}


async def purge_video(session, video_id: int) -> Dict[str, Any]:
    """删除视频：先删 S3 对象，再删记录；对象删失败不阻断记录删除（同 delete_item 风格）。"""
    from tools.s3_client import delete_object

    row = (await session.execute(
        select(VideoAsset).where(VideoAsset.id == video_id)
    )).scalar_one_or_none()
    if row is None:
        return {"success": False, "error": "视频记录不存在"}
    deleted = False
    error = ""
    if row.object_key:
        try:
            settings, _ = await video_settings(
                session, bucket=row.bucket, internal=True)
            await delete_object(settings, row.object_key)
            deleted = True
        except Exception as e:
            error = f"S3 删除失败：{e}"
    await session.delete(row)
    await session.commit()
    return {"success": True, "id": video_id, "object_deleted": deleted,
            "warning": error or None}


def elapsed_seconds(row: VideoAsset) -> Optional[float]:
    """这条转储「本次处理」耗时（秒）；未开始返回 None。

    为什么不用 created_at → now：
      * `deferred`（抓取时登记、等用户勾选）和 `pending`（排队）**还没开始**，
        用 created_at 算出来的数每刷新一次就涨一次，看起来像"卡住了"；
      * 真正开始处理的时刻写在 `ext.started_at`（archive_video 里写入），
        老数据没有这个字段时回退 created_at。
    """
    status = str(row.status or "")
    if status in ("deferred", "pending"):
        return None

    def _aware(dt):
        if dt is None:
            return None
        return dt if dt.tzinfo is not None else dt.replace(tzinfo=timezone.utc)

    ext = row.ext if isinstance(row.ext, dict) else {}
    started = None
    raw_started = ext.get("started_at")
    if isinstance(raw_started, str) and raw_started:
        try:
            started = _aware(datetime.fromisoformat(raw_started))
        except ValueError:
            started = None
    started = started or _aware(row.created_at)
    if started is None:
        return None

    if status == "uploading":
        end = _now()
    else:
        end = _aware(row.uploaded_at) or _aware(row.last_attempt_at) or _now()
    return max(0.0, (end - started).total_seconds())


def video_fields(row: VideoAsset) -> Dict[str, Any]:
    """供接口复用的字段序列化（不含拼 URL，URL 由 router 按服务前缀生成）。"""
    return {
        "id": row.id,
        "story_id": row.story_id,
        "content_id": row.content_id,
        "platform": row.platform,
        "source_url": row.source_url,
        "object_key": row.object_key,
        # 封面对象键（转储时抽帧上传；老数据可能为空）
        "cover_key": (row.ext or {}).get("cover_key"),
        "bucket": row.bucket,
        "status": row.status,
        "mime_type": row.mime_type,
        "original_size_bytes": row.original_size_bytes,
        "stored_size_bytes": row.stored_size_bytes,
        "codec_v": row.codec_v,
        "codec_a": row.codec_a,
        "duration_sec": float(row.duration_sec) if row.duration_sec is not None else None,
        "checksum": row.checksum,
        "retry_count": row.retry_count,
        "max_retries": row.max_retries,
        "last_error": row.last_error,
        # 失败项的「时间 / 需人工」：界面据此展示并要求手动重试
        "last_attempt_at": (row.last_attempt_at.isoformat()
                            if row.last_attempt_at else None),
        "manual_required": bool((row.ext or {}).get("manual_required")),
        "attempts": list((row.ext or {}).get("attempts") or []),
        "uploaded_at": row.uploaded_at.isoformat() if row.uploaded_at else None,
        "created_at": row.created_at.isoformat() if row.created_at else None,
    }
