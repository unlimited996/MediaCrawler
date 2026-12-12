# -*- coding: utf-8 -*-
"""草榴「含视频帖子」批量重抓正文视频链接 → 入视频备份队列（**不下载**）。

背景
----
`t66y_cdp_item.video_urls` 是 2026-12-12 新增的列。存量帖子（正文里有
`<video src=...>` 的共 1479 条）的链接没有系统性地收过一遍；同时旧数据
的 `content_text` 里还留着站点给不支持 video 的浏览器写的兜底文案
「您的浏览器不支持 video 标签」——正文看着像坏了。

本工具做三件事（幂等，可反复跑）：
  1. **重抓**：按 1 条/秒的节奏逐条请求详情页，重新解析正文视频直链；
     请求失败时退回「已存 content_html」本地解析，保证不会空手而归；
  2. **恢复正文占位**：把 `<video>` 整段替换成 `[视频]` 后重算
     `content_text`，那句兜底文案不再出现在正文里；
  3. **入队**：写 `video_asset`（platform=t66y，status=**deferred**）。
     deferred 不在 `claim_pending` 的领取范围（只领 pending/failed），
     所以**不会触发下载**；等容器更新完，用 `--release` 一次性放行。

抓取范围
--------
* 只取 `content_html ilike '%<video%'` 的帖子 —— 即**仅限已有视频的帖子**；
* `--only-missing`（默认开）：跳过 `video_urls` 已有值的，只补没抓过的；
  需要全量刷新时加 `--refresh`。
* 跳过黑名单（`t66y_cdp_item_deleted`）里的帖子。

去重规则
--------
* 同一条帖子内：按 URL 去重（`extract_videos` 已按出现顺序去重），
  首个作为 `source_url`，其余进 `backup_urls`；
* 跨帖子：`video_asset` 唯一索引 `(platform, content_id)`，
  同一帖子重复跑只会补候选直链，不会产生重复行；
* 同一 URL 出现在多个帖子：**不去重**（不同帖子各自成一条转储记录，
  因为详情页要按帖子回填播放地址）。

风控与失败处理
--------------
* 速率：`--interval`（默认 1.0s，全局最小间隔，由 T66yHttpSession 保证）；
* 单条失败：403/429/5xx 由 session 内部指数退避重试（`--max-retries`，默认 3）；
* 整批暂停：单条重试用尽仍是被限流 → 全批暂停 `--cooldown`（默认 60s，
  每次再犯翻倍，上限 600s），然后继续；
* 熔断：连续 `--max-consecutive`（默认 5）条都撞限流 → 立即停止整批，
  已处理的落库、未处理的保持原样，下次从断点继续；
* 兜底：限流/网络失败时用已存 `content_html` 本地解析，仍算「已处理」，
  但会在概览里单独计数（`fallback`），便于判断链接是否可能过期。

用法
----
    python -m tools.t66y_video_relink                 # dry-run：只统计不写库
    python -m tools.t66y_video_relink --apply         # 重抓 + 写库 + 入队(deferred)
    python -m tools.t66y_video_relink --apply --limit 100
    python -m tools.t66y_video_relink --release       # 容器更新后：deferred → pending
    python -m tools.t66y_video_relink --apply --offline  # 完全不联网，只用已存正文

`--offline` 用于**站点已开始限流**时收尾：链接从已存 `content_html` 解析
（与上次抓取时一致），仍然完成「恢复占位 + 入队」，只是不刷新链接。
"""
from __future__ import annotations

import argparse
import asyncio
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

from sqlalchemy import func, or_, select

from database.models_t66y_cdp import T66yCdpItem, T66yCdpItemDeleted
from media_platform.t66y.exception import RateLimitError
from media_platform.t66y.parser import (
    extract_videos, parse_thread_page, strip_gate_text, strip_tags,
    strip_video_fallback,
)

#: 正文视频占位符（替代站点那句「您的浏览器不支持 video 标签」）
VIDEO_PLACEHOLDER = "[视频]"


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


#: 正文里出现即视为「可能含视频」的模式（catbox 有大量 .mov，只认 .mp4 会漏）
#: 用**单条正则**而不是多个 ILIKE：6 个 OR 的 ILIKE 会把 13 万行扫 6 遍，
#: 实测直接把连接拖到超时（statement timeout）。
_VIDEO_HINT_RE = r"<video|\.(?:mp4|mov|m4v|webm|m3u8)"


async def _select_targets(session, *, only_missing: bool, limit: int,
                          ids: Optional[Sequence[int]] = None,
                          include_gate: bool = False) -> List[T66yCdpItem]:
    """选出「正文里确实有视频」的帖子（可选：只要还没收过链接的）。

    `include_gate=True` 额外纳入「以下內容被隱藏」这类站点提示条帖子 ——
    它们多半是第三方播放页（拿不到直链），但正文文案需要清理，供 --fix-text 用。
    """
    deleted = select(T66yCdpItemDeleted.item_key)
    conds = [T66yCdpItem.content_html.op("~*")(_VIDEO_HINT_RE)]
    if include_gate:
        conds.append(T66yCdpItem.content_html.ilike("%以下內容被隱藏%"))
    stmt = (
        select(T66yCdpItem)
        .where(or_(*conds))
        .where(T66yCdpItem.item_key.not_in(deleted))
        .order_by(T66yCdpItem.id)
    )
    if ids:
        stmt = stmt.where(T66yCdpItem.id.in_([int(i) for i in ids]))
    if only_missing:
        stmt = stmt.where(
            (T66yCdpItem.video_urls.is_(None))
            | (func.jsonb_array_length(T66yCdpItem.video_urls) == 0)
        )
    if limit > 0:
        stmt = stmt.limit(limit)
    return list((await session.execute(stmt)).scalars().all())


async def _crawl_one(http, row: T66yCdpItem, max_retries: int) -> Dict[str, Any]:
    """抓一条详情页并解析视频链接；失败抛异常由调用方分类处理。"""
    url = row.source_url or ""
    if not url:
        raise ValueError("缺少 source_url")
    html = await http.fetch_html(url)
    detail = parse_thread_page(html, url, int(row.item_key))
    topic = detail.topic_post
    videos = list(getattr(topic, "video_urls", []) or []) if topic else []
    return {"videos": videos, "html": html}


async def _run(args: argparse.Namespace) -> Dict[str, Any]:
    from media_platform.t66y.http_session import T66yHttpSession
    from media_platform.t66y.store_cdp import T66yCdpStore
    from tools.video_store import enqueue_video

    store = T66yCdpStore()
    stats: Dict[str, Any] = {
        "targets": 0, "crawled": 0, "fallback": 0, "updated": 0,
        "enqueued": 0, "skipped": 0, "failed": 0, "no_video": 0,
        "rate_limited": 0,
        "pauses": 0, "videos": 0, "aborted": False,
    }
    started = time.monotonic()
    http = None
    try:
        async with store.session() as session:
            if session is None:
                raise RuntimeError("数据库不可用（检查 POSTGRES_DB_* / CONFIG_DB_TYPE）")
            rows = await _select_targets(
                session, only_missing=not args.refresh, limit=args.limit,
                ids=args.ids, include_gate=bool(args.fix_text))
            stats["targets"] = len(rows)
            _log(f"待处理 {len(rows)} 条（仅含 <video> 的帖子"
                 f"{'，且尚未收过链接' if not args.refresh else '，全量刷新'}）")
            if not rows:
                return stats

            if not args.offline:
                http = T66yHttpSession(
                    request_interval=args.interval,
                    max_retries=max(0, args.max_retries),
                )
                await http.start()

            cooldown = float(args.cooldown)
            consecutive_limited = 0
            for idx, row in enumerate(rows, 1):
                if args.apply is False:
                    # dry-run 也要走网络，但只统计不写库
                    pass
                videos: List[str] = []
                used_fallback = False
                if args.fix_text:
                    body = row.content_html or ""
                    if body:
                        row.content_text = strip_gate_text(strip_tags(
                            strip_video_fallback(body, VIDEO_PLACEHOLDER)))
                        row.summary = (row.content_text or "")[:200]
                        stats["updated"] += 1
                    continue
                if args.offline:
                    # 不联网：直接用已存正文，等价于「上次抓取时的链接」
                    videos = extract_videos(row.content_html or "")
                    used_fallback = True
                else:
                    try:
                        info = await _crawl_one(http, row, args.max_retries)
                        videos = info["videos"]
                        stats["crawled"] += 1
                        consecutive_limited = 0
                    except RateLimitError as e:
                        stats["rate_limited"] += 1
                        consecutive_limited += 1
                        _log(f"  ! 限流：tid={row.item_key} {e}")
                        if consecutive_limited >= args.max_consecutive:
                            stats["aborted"] = True
                            _log(f"连续 {consecutive_limited} 条限流，熔断停止；"
                                 f"已处理的已落库，可用 --offline 收尾")
                            break
                        pause = min(600.0, cooldown * (2 ** (consecutive_limited - 1)))
                        stats["pauses"] += 1
                        _log(f"  整批暂停 {pause:.0f}s 后继续（第 {consecutive_limited} 次）")
                        await asyncio.sleep(pause)
                        videos = extract_videos(row.content_html or "")
                        used_fallback = True
                    except Exception as e:  # noqa: BLE001
                        _log(f"  ! 抓取失败：tid={row.item_key} {type(e).__name__}: {e}")
                        videos = extract_videos(row.content_html or "")
                        used_fallback = True

                if used_fallback:
                    stats["fallback"] += 1
                if not videos:
                    # 正文里只有文件名/缩略图提及（如 "File name....mp4"），
                    # 不是可播视频 —— 计入 no_video，不算失败。
                    stats["no_video"] += 1
                    continue

                stats["videos"] += len(videos)
                if not args.apply:
                    continue

                # 恢复正文占位：以**已存的 content_html** 为基准重算纯文本，
                # 保证与详情页渲染的分块同源（不掺入本次抓到的 HTML）。
                body = row.content_html or ""
                if body:
                    row.content_text = strip_gate_text(strip_tags(
                        strip_video_fallback(body, VIDEO_PLACEHOLDER)))
                if list(row.video_urls or []) != videos:
                    stats["updated"] += 1
                row.video_urls = videos
                row.summary = (row.content_text or "")[:200]
                # 每条视频**各占一行**（video_asset 唯一键已含 source_url）：
                # 一条帖子可能有多段视频，合成一行会让除第一段外的视频永远不转储。
                # 不写 backup_urls —— 那是「同一段视频的备用直链」语义，
                # 与「多条不同视频」不是一回事。
                for url in videos:
                    try:
                        vid = await enqueue_video(
                            session, platform="t66y", content_id=str(row.item_key),
                            source_url=url, backup_urls=[],
                            status="deferred",      # 只登记，不触发下载
                            ext={
                                "origin_page": row.source_url or "",
                                "relinked_at": datetime.now().isoformat(timespec="seconds"),
                                "relink_source": "stored" if used_fallback else "crawl",
                                "relink_batch": "t66y_video_relink",
                            },
                        )
                        if vid:
                            stats["enqueued"] += 1
                    except Exception as e:  # noqa: BLE001
                        stats["failed"] += 1
                        _log(f"  ! 入队失败：tid={row.item_key} {url[:60]} {e}")
                await session.commit()

                if idx % 50 == 0 or idx == len(rows):
                    elapsed = time.monotonic() - started
                    rate = idx / elapsed if elapsed else 0
                    eta = (len(rows) - idx) / rate if rate else 0
                    _log(f"  进度 {idx}/{len(rows)}（{rate:.2f} 条/s，"
                         f"预计剩余 {eta / 60:.1f} 分钟）")
                # 兜底：session 内部已按 interval 节流，这里不再额外 sleep

            if not args.apply:
                await session.rollback()
                _log("dry-run：未写库（加 --apply 生效）")
        stats["elapsed_sec"] = round(time.monotonic() - started, 1)
        return stats
    finally:
        if http is not None:
            try:
                await http.stop()
            except Exception:  # noqa: BLE001
                pass
        await store.dispose()


async def _release() -> Dict[str, int]:
    """把 deferred 的草榴视频放行成 pending（容器更新后执行）。"""
    from sqlalchemy import update

    from database.models_v2 import VideoAsset
    from media_platform.t66y.store_cdp import T66yCdpStore

    store = T66yCdpStore()
    try:
        async with store.session() as session:
            if session is None:
                raise RuntimeError("数据库不可用")
            res = await session.execute(
                update(VideoAsset)
                .where(VideoAsset.platform == "t66y",
                       VideoAsset.status == "deferred")
                .values(status="pending")
            )
            await session.commit()
            return {"released": int(res.rowcount or 0)}
    finally:
        await store.dispose()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.t66y_video_relink",
        description="草榴含视频帖子：重抓视频链接 + 恢复正文占位 + 入备份队列（不下载）")
    parser.add_argument("--apply", action="store_true", help="写库并入队（默认 dry-run）")
    parser.add_argument("--limit", type=int, default=0, help="最多处理多少条（0=全部）")
    parser.add_argument("--interval", type=float, default=1.0,
                        help="全局最小请求间隔秒数（默认 1.0）")
    parser.add_argument("--max-retries", type=int, default=3, help="单条重试次数")
    parser.add_argument("--cooldown", type=float, default=60.0,
                        help="撞限流时整批暂停基数秒（指数增长，上限 600）")
    parser.add_argument("--max-consecutive", type=int, default=5,
                        help="连续多少条限流后熔断停止")
    parser.add_argument("--ids", default="",
                        help="只处理这些条目 id（逗号分隔），用于定点修数")
    parser.add_argument("--refresh", action="store_true",
                        help="连已有 video_urls 的帖子也重抓（默认只补缺失）")
    parser.add_argument("--fix-text", action="store_true",
                        help="只按已存正文重算 content_text（[视频] 占位），不抓取也不入队")
    parser.add_argument("--offline", action="store_true",
                        help="不联网，只解析已存 content_html（限流时收尾用）")
    parser.add_argument("--release", action="store_true",
                        help="把 deferred 队列放行为 pending（容器更新后执行）")
    args = parser.parse_args(argv)
    args.ids = [int(x) for x in str(args.ids or "").replace("，", ",").split(",")
                if x.strip().isdigit()]

    if args.release:
        out = asyncio.run(_release())
        print(f"已放行 {out['released']} 条 deferred → pending", flush=True)
        return 0

    _log(f"== 草榴视频链接重抓（{'写库' if args.apply else 'dry-run'}，"
         f"间隔 {args.interval}s，重试 {args.max_retries}，"
         f"熔断阈值 {args.max_consecutive}）==")
    stats = asyncio.run(_run(args))
    print("\n===== 处理结果概览 =====", flush=True)
    print(f"目标帖子      {stats['targets']}")
    print(f"网络抓取成功  {stats['crawled']}")
    print(f"本地兜底解析  {stats['fallback']}")
    print(f"命中限流      {stats['rate_limited']}（整批暂停 {stats['pauses']} 次）")
    print(f"链接已更新    {stats['updated']}")
    print(f"入队行(deferred) {stats['enqueued']}（每段视频一行）")
    print(f"视频链接总数  {stats['videos']}")
    print(f"无视频(正常跳过) {stats['no_video']}")
    print(f"失败          {stats['failed']}")
    print(f"耗时          {stats.get('elapsed_sec', 0)}s")
    if stats["aborted"]:
        print("⚠ 因连续限流提前熔断，未处理的帖子保持原样，可直接重跑续上")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
