# -*- coding: utf-8 -*-
"""草榴社區增量爬虫。

从 https://can.tcp.pp.ua/index.php 出发：
    首页 → 板块列表 → 板块帖子列表（自动翻页）→ 帖子详情（自动翻评论页）

增量策略（按需求）：
  * 断点 = **发帖时间 + 帖子唯一标识**，按板块分别记录在 t66y_checkpoint；
  * 每轮只追加「比断点更新」的帖子，老帖直接跳过并记跳过原因；
  * 列表页默认按最后回复时间排序，所以额外记录一个扫描位置
    （scan_last_post_ts / scan_tid），用来判断"是否已经越过上次扫过的区域"，
    避免被顶帖的老帖反复把扫描拉回去；
  * 上一轮抓失败的帖子记在日志里，下一轮自动补抓（可恢复进度）。

健壮性：
  * 请求失败按指数退避重试，重试耗尽记 fetch_failed 并继续下一条；
  * 单个帖子解析失败不影响整轮；
  * 重复帖子按 tid 判重（DB 唯一索引 + 运行内集合双重保险）；
  * 不可访问（需登录/已被删）的板块与帖子记 skipped 并带原因码。
"""
from __future__ import annotations

import asyncio
import time
from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional, Sequence, Set

from tools import utils

from config import t66y_config

from .client import T66yClient
from .exception import AgeGateError, DataFetchError, ParseError, T66yError
from .field import Board, ThreadDetail, ThreadItem
from .media import ImageDownloader
from .parser import (
    is_login_page,
    parse_board_page_number,
    parse_board_threads,
    parse_boards,
    parse_thread_page,
    parse_thread_page_count,
)
from .store import (
    IMG_FAILED,
    IMG_OK,
    IMG_PENDING,
    IMG_PENDING_PROXY,
    IMG_SKIPPED,
    T66yStore,
)

#: 跳过原因码
REASON_DUPLICATE = "duplicate"
REASON_BEFORE_CHECKPOINT = "before_checkpoint"
REASON_PARSE_FAILED = "parse_failed"
REASON_FETCH_FAILED = "fetch_failed"
REASON_LOGIN_REQUIRED = "login_required"
REASON_NO_PROGRESS = "pagination_no_progress"
REASON_EMPTY_BOARD = "empty_board"
REASON_IMAGE_PROXY = "image_needs_proxy"


@dataclass
class CrawlStats:
    """一轮抓取的统计（也是最终交付里"完整结构化记录"的汇总）。"""

    boards_total: int = 0
    boards_done: int = 0
    boards_failed: int = 0
    threads_new: int = 0
    threads_updated: int = 0
    threads_skipped: int = 0
    threads_failed: int = 0
    duplicates: int = 0
    comments: int = 0
    images: int = 0
    images_downloaded: int = 0
    images_pending_proxy: int = 0
    images_failed: int = 0
    magnets: int = 0
    requests: int = 0
    started_at: float = field(default_factory=time.time)
    finished_at: float = 0.0

    def to_dict(self) -> Dict[str, Any]:
        data = {k: v for k, v in self.__dict__.items()}
        data["duration_sec"] = round((self.finished_at or time.time()) - self.started_at, 2)
        return data


class T66yCrawler:
    """草榴社區（PHPWind）增量爬虫。"""

    def __init__(
        self,
        *,
        board_fids: Optional[Sequence[int]] = None,
        max_board_pages: Optional[int] = None,
        max_thread_pages: Optional[int] = None,
        max_threads_per_board: Optional[int] = None,
        enable_comments: Optional[bool] = None,
        download_images: Optional[bool] = None,
        request_interval: Optional[float] = None,
        task_id: Optional[int] = None,
    ) -> None:
        self.base_url = t66y_config.T66Y_BASE_URL
        self.board_fids = list(board_fids) if board_fids else None
        self.max_board_pages = (
            t66y_config.T66Y_MAX_BOARD_PAGES if max_board_pages is None else max_board_pages
        )
        self.max_thread_pages = (
            t66y_config.T66Y_MAX_THREAD_PAGES if max_thread_pages is None else max_thread_pages
        )
        #: 单板块单轮最多抓多少个帖子（0/None = 不限）。用于控制一轮的耗时，
        #: 剩下的留给下一轮（断点会记住位置）。
        self.max_threads_per_board = max_threads_per_board or 0
        self.enable_comments = (
            t66y_config.T66Y_ENABLE_COMMENTS if enable_comments is None else enable_comments
        )
        self.download_images = (
            t66y_config.T66Y_DOWNLOAD_IMAGES if download_images is None else download_images
        )
        self.stats = CrawlStats()
        self.task_id = task_id
        self._seen_tids: Set[int] = set()
        self._store = T66yStore()
        #: --no-images 时只记一条汇总日志，避免逐张刷屏
        self._image_disabled_logged = False
        self._client = T66yClient(request_interval=request_interval, log_hook=self._log_hook)
        self._image_client = T66yClient(
            request_interval=t66y_config.T66Y_IMAGE_REQUEST_INTERVAL
        )
        self._downloader = ImageDownloader(
            self._image_client,
            proxy=t66y_config.T66Y_IMAGE_PROXY,
            enabled=self.download_images,
        )
        self._log_file = None

    # ------------------------------------------------------------------
    # 日志
    # ------------------------------------------------------------------
    def _open_log_file(self):
        if self._log_file is not None:
            return self._log_file
        try:
            path = t66y_config.t66y_log_path()
            path.parent.mkdir(parents=True, exist_ok=True)
            self._log_file = open(path, "a", encoding="utf-8")
        except Exception as e:
            utils.logger.warning(f"[t66y] 日志文件不可写，仅写数据库：{e}")
            self._log_file = None
        return self._log_file

    async def _log_hook(
        self,
        level: str,
        event: str,
        message: str,
        **ctx: Any,
    ) -> None:
        """客户端重试等内部事件走这里。"""
        await self.log(
            level,
            event,
            message,
            reason=ctx.get("reason"),
            url=ctx.get("url"),
            tid=ctx.get("tid"),
            board_fid=ctx.get("board_fid"),
            context={k: v for k, v in ctx.items() if k not in {"reason", "url", "tid", "board_fid"}},
        )

    async def log(
        self,
        level: str,
        event: str,
        message: str,
        *,
        reason: Optional[str] = None,
        url: Optional[str] = None,
        tid: Optional[int] = None,
        board_fid: Optional[int] = None,
        context: Optional[Dict[str, Any]] = None,
    ) -> None:
        """写日志：文件 + 数据库 + 标准输出。"""
        line = f"[{time.strftime('%Y-%m-%d %H:%M:%S')}][{level.upper()}][{event}] {message}"
        utils.logger.info(line)
        fh = self._open_log_file()
        if fh is not None:
            try:
                fh.write(line + "\n")
                fh.flush()
            except Exception:
                pass
        try:
            async with self._store.session() as session:
                if session is None:
                    return
                await self._store.log_event(
                    session,
                    level,
                    event,
                    message,
                    reason=reason,
                    board_fid=board_fid,
                    tid=tid,
                    url=url,
                    context=context,
                )
        except Exception as e:
            utils.logger.warning(f"[t66y] 写日志失败：{e}")

    # ------------------------------------------------------------------
    # 主流程
    # ------------------------------------------------------------------
    async def start(self) -> CrawlStats:
        """跑完一轮增量抓取。"""
        utils.logger.info(f"[t66y] 开始增量抓取：{t66y_config.T66Y_START_URL}")
        try:
            boards = await self.discover_boards()
            self.stats.boards_total = len(boards)
            for board in boards:
                try:
                    await self.crawl_board(board)
                    self.stats.boards_done += 1
                except Exception as e:  # noqa: BLE001 —— 单个板块失败不影响其它板块
                    self.stats.boards_failed += 1
                    await self.log(
                        "error",
                        "board_failed",
                        f"板块 fid={board.fid} 抓取失败：{e}",
                        reason=REASON_FETCH_FAILED,
                        board_fid=board.fid,
                        url=board.url,
                    )
        finally:
            self.stats.requests = self._client.stats["requests"]
            self.stats.finished_at = time.time()
            await self._store.dispose()
        utils.logger.info(f"[t66y] 本轮结束：{self.stats.to_dict()}")
        return self.stats

    # ------------------------------------------------------------------
    async def discover_boards(self) -> List[Board]:
        """从首页发现板块（可访问范围内的板块）。"""
        html = await self._client.fetch(t66y_config.T66Y_START_URL)
        boards = parse_boards(html, self.base_url)
        skip_words = [w.strip() for w in t66y_config.T66Y_SKIP_BOARD_KEYWORDS.split(",") if w.strip()]
        result: List[Board] = []
        async with self._store.session() as session:
            if session is not None:
                for b in boards:
                    await self._store.upsert_board(session, b)
        for b in boards:
            if self.board_fids is not None and b.fid not in self.board_fids:
                continue
            if any(w in b.name for w in skip_words):
                await self.log(
                    "info",
                    "skipped",
                    f"板块「{b.name}」按配置跳过（关键词过滤）",
                    reason="board_keyword_filtered",
                    board_fid=b.fid,
                )
                continue
            result.append(b)
        utils.logger.info(f"[t66y] 发现板块 {len(boards)} 个，本次抓取 {len(result)} 个")
        return result

    # ------------------------------------------------------------------
    async def crawl_board(self, board: Board) -> None:
        """抓一个板块：自动翻页 + 增量断点 + 去重。"""
        utils.logger.info(f"[t66y] 抓板块 fid={board.fid} {board.name}")
        async with self._store.session() as session:
            if session is None:
                await self.log(
                    "error",
                    "skipped",
                    "未配置数据库存储，跳过抓取（仅支持 sqlite/mysql/postgres）",
                    reason="no_database",
                    board_fid=board.fid,
                )
                return

            ck = await self._store.get_checkpoint(session, board.fid)
            ck_publish_ts = ck.last_publish_ts if ck else 0
            ck_tid = ck.last_tid if ck else 0
            ck_scan_ts = ck.scan_last_post_ts if ck else 0
            ck_scan_tid = ck.scan_tid if ck else 0
            # 上一轮失败、还没入库的帖子：本轮优先补抓
            retry_tids = await self._pending_retry_tids(session, board.fid)

        if ck is not None:
            await self.log(
                "info",
                "checkpoint",
                f"板块 fid={board.fid} 断点：发帖时间={ck_publish_ts} tid={ck_tid}",
                board_fid=board.fid,
                context={"last_title": ck.last_title},
            )

        stopped_by_checkpoint = False
        fetched_in_board = 0
        for page in range(1, max(1, self.max_board_pages) + 1):
            if stopped_by_checkpoint:
                break
            if self.max_threads_per_board and fetched_in_board >= self.max_threads_per_board:
                await self.log(
                    "info",
                    "checkpoint",
                    f"板块 fid={board.fid} 本轮已达上限 {self.max_threads_per_board} 个帖子，"
                    f"剩余部分留给下一轮",
                    board_fid=board.fid,
                )
                break
            url = f"thread0806.php?fid={board.fid}&search=&page={page}"
            full_url = f"{self.base_url}/{url}"
            try:
                html = await self._client.fetch(full_url, referer=t66y_config.T66Y_START_URL)
            except Exception as e:  # noqa: BLE001
                self.stats.threads_failed += 1
                await self.log(
                    "error",
                    "fetch_failed",
                    f"板块列表页抓取失败（第 {page} 页）：{e}",
                    reason=REASON_FETCH_FAILED,
                    board_fid=board.fid,
                    url=full_url,
                )
                break

            threads = parse_board_threads(html, self.base_url, board)
            if not threads:
                await self.log(
                    "info",
                    "skipped",
                    f"板块 fid={board.fid} 第 {page} 页没有帖子，停止翻页",
                    reason=REASON_EMPTY_BOARD,
                    board_fid=board.fid,
                    url=full_url,
                )
                break

            reached_old_region = False
            for item in threads:
                action, reason = self._decide(
                    item, ck_publish_ts, ck_tid, ck_scan_ts, ck_scan_tid, retry_tids
                )
                if action == "stop":
                    stopped_by_checkpoint = True
                    break
                if action == "skip":
                    self.stats.threads_skipped += 1
                    await self.log(
                        "info",
                        "skipped",
                        f"帖子 tid={item.tid} 早于断点（发帖时间={item.publish_ts} "
                        f"<= 断点 {ck_publish_ts}），跳过",
                        reason=REASON_BEFORE_CHECKPOINT,
                        board_fid=board.fid,
                        tid=item.tid,
                        url=item.url,
                        context={"title": item.title[:80], "publish_ts": item.publish_ts},
                    )
                    continue
                if action == "duplicate":
                    self.stats.duplicates += 1
                    await self.log(
                        "info",
                        "duplicate",
                        f"帖子 tid={item.tid} 已存在，跳过（重复帖子）",
                        reason=REASON_DUPLICATE,
                        board_fid=board.fid,
                        tid=item.tid,
                        url=item.url,
                        context={"title": item.title[:80]},
                    )
                    continue

                await self._crawl_thread(board, item)
                fetched_in_board += 1
                if self.max_threads_per_board and fetched_in_board >= self.max_threads_per_board:
                    break

            if stopped_by_checkpoint:
                await self.log(
                    "info",
                    "checkpoint",
                    f"板块 fid={board.fid} 已越过上次断点区域，停止翻页",
                    board_fid=board.fid,
                )
                break

    # ------------------------------------------------------------------
    def _decide(
        self,
        item: ThreadItem,
        ck_publish_ts: int,
        ck_tid: int,
        ck_scan_ts: int,
        ck_scan_tid: int,
        retry_tids: Set[int],
    ) -> tuple[str, str]:
        """决定这条帖子怎么处理：(动作, 原因)。

        动作 ∈ fetch / skip / duplicate / stop
          * fetch     —— 断点之后的新帖（或上一轮失败的帖子），抓详情
          * skip      —— 早于断点，按"只做增量"的要求跳过
          * duplicate —— 本轮内重复出现（列表分页重叠）
          * stop      —— 已经越过上次扫过的区域，后面都是老内容
        """
        if item.tid in self._seen_tids:
            return "duplicate", REASON_DUPLICATE
        self._seen_tids.add(item.tid)

        # 扫描位置：列表页按最后回复时间排序，越过上次的扫描位置说明后面
        # 都是上一轮已经看过的区域 —— 但仍要把"没入库的"抓走（上次失败的）。
        if ck_scan_ts and item.last_post_ts and (item.last_post_ts, item.tid) <= (ck_scan_ts, ck_scan_tid):
            if item.tid not in retry_tids:
                return "stop", "scan_cursor_passed"

        # 断点之前的老帖：按需求只追加断点之后的增量
        if ck_publish_ts and item.tid not in retry_tids:
            if (item.publish_ts, item.tid) <= (ck_publish_ts, ck_tid):
                return "skip", REASON_BEFORE_CHECKPOINT

        return "fetch", "new"

    async def _pending_retry_tids(self, session, board_fid: int) -> Set[int]:
        """上一轮抓失败、还没入库的帖子 tid（用于自动补抓）。"""
        from sqlalchemy import select

        from database.models_t66y import T66yCrawlLog, T66yThread

        failed = (await session.execute(
            select(T66yCrawlLog.tid).where(
                T66yCrawlLog.event == "fetch_failed",
                T66yCrawlLog.board_fid == board_fid,
                T66yCrawlLog.tid.is_not(None),
            )
        )).scalars().all()
        if not failed:
            return set()
        stored = set((await session.execute(
            select(T66yThread.tid).where(T66yThread.tid.in_(list(set(failed))))
        )).scalars().all())
        return {int(t) for t in set(failed) - stored}

    # ------------------------------------------------------------------
    async def _crawl_thread(self, board: Board, item: ThreadItem) -> None:
        """抓一个帖子的详情并落库。"""
        detail, extra_pages = await self._fetch_detail(item)
        if detail is None:
            self.stats.threads_failed += 1
            return

        image_status: Dict[str, str] = {}
        comments = detail.comments if self.enable_comments else []
        magnets = detail.magnet_links

        async with self._store.session() as session:
            if session is None:
                return
            exists = await self._store.thread_exists(session, item.tid)
            _, is_new = await self._store.upsert_thread(
                session, item, detail, task_id=self.task_id
            )
            added_comments = await self._store.save_comments(session, item.tid, comments)
            await self._store.set_fetched_reply_count(session, item.tid, len(comments))
            await self._store.save_images(session, item.tid, detail.topic_post.pid if detail.topic_post else "",
                                          detail.image_urls)
            # 图片状态：先写"待下载"占位，_handle_images 完成后会合并真实状态回写
            for url in detail.image_urls:
                image_status[url] = IMG_PENDING
            await self._store.update_checkpoint(
                session,
                board.fid,
                board_name=board.name,
                publish_ts=detail.publish_ts or item.publish_ts,
                tid=item.tid,
                title=detail.title or item.title,
                scan_last_post_ts=item.last_post_ts,
                scan_tid=item.tid,
                scan_page=1,
                thread_delta=1 if is_new else 0,
                comment_delta=added_comments,
                image_delta=len(detail.image_urls),
            )
            await session.commit()

        if is_new:
            self.stats.threads_new += 1
        else:
            self.stats.threads_updated += 1
        self.stats.comments += len(comments)
        self.stats.images += len(detail.image_urls)
        self.stats.magnets += len(magnets)

        await self.log(
            "info",
            "thread",
            f"抓取帖子 tid={item.tid}：评论 {len(comments)} 条 / 图片 {len(detail.image_urls)} 张 / "
            f"磁力 {len(magnets)} 条 / 翻页 {extra_pages} 次",
            board_fid=board.fid,
            tid=item.tid,
            url=item.url,
            context={
                "title": (detail.title or item.title)[:80],
                "like_count": detail.like_count or item.like_count,
                "recommend_count": detail.recommend_count,
                "is_new": is_new,
            },
        )

        await self._handle_images(board, item, detail)

    # ------------------------------------------------------------------
    async def _fetch_detail(self, item: ThreadItem) -> tuple[Optional[ThreadDetail], int]:
        """抓帖子详情（含评论翻页）。返回 (详情, 额外翻页次数)。"""
        url = f"{self.base_url}/read.php?tid={item.tid}"
        try:
            html = await self._client.fetch(url, referer=f"{self.base_url}/thread0806.php?fid={item.board_fid}")
        except AgeGateError as e:
            self.stats.threads_failed += 1
            await self.log(
                "error",
                "fetch_failed",
                f"帖子 tid={item.tid} 命中年龄门禁：{e}",
                reason=REASON_FETCH_FAILED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0
        except DataFetchError as e:
            self.stats.threads_failed += 1
            await self.log(
                "error",
                "fetch_failed",
                f"帖子 tid={item.tid} 抓取失败：{e}",
                reason=REASON_FETCH_FAILED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0
        except Exception as e:  # noqa: BLE001
            self.stats.threads_failed += 1
            await self.log(
                "error",
                "fetch_failed",
                f"帖子 tid={item.tid} 抓取异常：{e}",
                reason=REASON_FETCH_FAILED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0

        if is_login_page(html):
            self.stats.threads_skipped += 1
            await self.log(
                "info",
                "skipped",
                f"帖子 tid={item.tid} 需要登录才能访问，跳过",
                reason=REASON_LOGIN_REQUIRED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0

        try:
            detail = parse_thread_page(html, url, item.tid)
        except Exception as e:  # noqa: BLE001
            self.stats.threads_failed += 1
            await self.log(
                "error",
                "parse_failed",
                f"帖子 tid={item.tid} 解析失败：{e}",
                reason=REASON_PARSE_FAILED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0

        if not detail.posts:
            self.stats.threads_failed += 1
            await self.log(
                "warning",
                "parse_failed",
                f"帖子 tid={item.tid} 没解析到任何楼层（可能已被删除或需要登录）",
                reason=REASON_PARSE_FAILED,
                tid=item.tid,
                board_fid=item.board_fid,
                url=url,
            )
            return None, 0

        extra_pages = 0
        if self.enable_comments:
            extra_pages = await self._fetch_comment_pages(item, detail, html)
        return detail, extra_pages

    async def _fetch_comment_pages(
        self, item: ThreadItem, detail: ThreadDetail, first_page_html: str
    ) -> int:
        """翻评论页。静态页会遮挡分页（返回同一页），检测到无进展就停。"""
        total_pages = parse_thread_page_count(first_page_html, detail.source_url, item.tid)
        # 静态页里没有翻页链接，用站点声明的回复数兜底估算（每页 10 条）
        if item.reply_count:
            total_pages = max(total_pages, (item.reply_count + 9) // 10)
        if total_pages <= 1:
            return 0
        pages_fetched = 0
        known = {p.pid for p in detail.posts}
        for page in range(2, min(total_pages, self.max_thread_pages) + 1):
            url = f"{self.base_url}/read.php?tid={item.tid}&page={page}&fpage=1"
            try:
                html = await self._client.fetch(url, referer=detail.source_url)
            except Exception as e:  # noqa: BLE001
                await self.log(
                    "warning",
                    "fetch_failed",
                    f"帖子 tid={item.tid} 第 {page} 页评论抓取失败：{e}",
                    reason=REASON_FETCH_FAILED,
                    tid=item.tid,
                    board_fid=item.board_fid,
                    url=url,
                )
                break
            try:
                page_detail = parse_thread_page(html, url, item.tid)
            except Exception as e:  # noqa: BLE001
                await self.log(
                    "warning",
                    "parse_failed",
                    f"帖子 tid={item.tid} 第 {page} 页评论解析失败：{e}",
                    reason=REASON_PARSE_FAILED,
                    tid=item.tid,
                    board_fid=item.board_fid,
                    url=url,
                )
                break
            new_posts = [p for p in page_detail.posts if p.pid not in known]
            if not new_posts:
                await self.log(
                    "info",
                    "skipped",
                    f"帖子 tid={item.tid} 第 {page} 页没有新楼层（静态页遮挡分页），停止翻页",
                    reason=REASON_NO_PROGRESS,
                    tid=item.tid,
                    board_fid=item.board_fid,
                    url=url,
                )
                break
            for p in new_posts:
                known.add(p.pid)
            detail.posts.extend(new_posts)
            pages_fetched += 1
        return pages_fetched

    # ------------------------------------------------------------------
    async def _handle_images(self, board: Board, item: ThreadItem, detail: ThreadDetail) -> None:
        """下载图片；直连失败且无代理 → 标记待代理下载（URL 仍然保存）。

        断点续传：
          * 已经是 ok 的图片直接跳过，不重复下载；
          * 上一轮卡在 pending（进程被打断）的图片，本轮继续下载；
          * 超过单帖上限的记 skipped —— URL 已入库，只是没尝试下载。
        """
        if not detail.image_urls:
            return
        status_map: Dict[str, str] = {}
        cap = t66y_config.T66Y_MAX_IMAGES_PER_THREAD

        # 已有图片状态：ok 的不再下载，其余（pending / failed / pending_proxy）继续尝试
        existing: Dict[str, str] = {}
        async with self._store.session() as session:
            if session is not None:
                existing = await self._store.image_status_map(session, item.tid)

        attempted = 0
        for url in detail.image_urls:
            if existing.get(url) == IMG_OK:
                status_map[url] = IMG_OK
                continue
            # 超过上限的：只记 URL + 原因，不发起下载
            if cap and attempted >= cap:
                status, local_path, size, checksum, error = (
                    IMG_SKIPPED, None, 0, None,
                    f"超过单帖图片上限 {cap} 张，未尝试下载（URL 已保存）",
                )
            else:
                attempted += 1
                status, local_path, size, checksum, error = await self._downloader.download(
                    url, sub_dir=f"{board.fid}/{item.tid}"
                )
            status_map[url] = status
            if status == IMG_OK:
                self.stats.images_downloaded += 1
            elif status == IMG_PENDING_PROXY:
                self.stats.images_pending_proxy += 1
                # "未启用下载"（--no-images）不是失败，只是没尝试下载；
                # 逐张刷 warning 会淹没日志，这里只记一条汇总。
                if error and error.startswith("未启用图片下载"):
                    if not self._image_disabled_logged:
                        self._image_disabled_logged = True
                        await self.log(
                            "info",
                            "skipped",
                            f"帖子 tid={item.tid} 未启用图片下载（--no-images），"
                            f"共 {len(detail.image_urls)} 张图片仅保存 URL",
                            reason="image_download_disabled",
                            tid=item.tid,
                            board_fid=board.fid,
                            context={"image_count": len(detail.image_urls)},
                        )
                else:
                    await self.log(
                        "warning",
                        "image_failed",
                        f"帖子 tid={item.tid} 图片需代理下载，仅保存 URL：{error}",
                        reason=REASON_IMAGE_PROXY,
                        tid=item.tid,
                        board_fid=board.fid,
                        url=url,
                    )
            elif status == IMG_SKIPPED:
                await self.log(
                    "info",
                    "skipped",
                    f"帖子 tid={item.tid} 图片未下载：{error}",
                    reason="image_cap_exceeded",
                    tid=item.tid,
                    board_fid=board.fid,
                    url=url,
                )
            else:
                self.stats.images_failed += 1
                await self.log(
                    "warning",
                    "image_failed",
                    f"帖子 tid={item.tid} 图片下载失败：{error}",
                    reason=REASON_IMAGE_PROXY,
                    tid=item.tid,
                    board_fid=board.fid,
                    url=url,
                )
            async with self._store.session() as session:
                if session is None:
                    continue
                await self._store.update_image(
                    session, item.tid, url,
                    status=status,
                    local_path=local_path,
                    size_bytes=size or None,
                    checksum=checksum,
                    error=error,
                )

        # 帖子级图片状态表：合并历史状态，保证覆盖全部 URL
        merged = dict(existing)
        merged.update(status_map)
        async with self._store.session() as session:
            if session is None:
                return
            await self._store.set_thread_image_status(session, item.tid, merged)

    # ------------------------------------------------------------------
    async def close(self) -> None:
        if self._log_file is not None:
            try:
                self._log_file.close()
            except Exception:
                pass
            self._log_file = None
        await self._client.close()
