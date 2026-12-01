# -*- coding: utf-8 -*-
"""草榴社區（PHPWind 论坛）结构化数据模型。

与 v1（models.py，各平台内容/评论表）、v2（models_v2.py，故事聚合模型）
并存：草榴是**论坛帖子域**，字段语义跟社交平台差异大（磁力链接、图片下载
状态、断点续爬），硬塞进 v2 的 story/chapter/comment 会把磁力/图片状态
这类字段挤进 ext JSON，反而丢掉了「断点」这一等公民。

表清单：
  t66y_board       板块（从站点首页发现）
  t66y_thread      帖子主体（来源 URL / 唯一标识 / 发帖时间 / 正文 / 点赞 / 推荐 / 磁力 / 图片）
  t66y_comment     帖子评论（楼层）
  t66y_image       图片 URL + 下载状态（ok / pending / failed / pending_proxy）
  t66y_checkpoint  增量断点（发帖时间 + 帖子唯一标识 = 复合断点）
  t66y_crawl_log   抓取日志（失败原因 / 重复帖子 / 跳过原因）

JSON 字段用 JSON + PostgreSQL JSONB 变体，兼容 sqlite/mysql/postgres。
"""
from __future__ import annotations

from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, Index, Integer, JSON, String, Text, func,
)
from sqlalchemy.dialects.postgresql import JSONB

from database.models import Base

# PG 用 JSONB（可建 GIN 索引），其它方言退化为 JSON
JsonType = JSON().with_variant(JSONB(astext_type=Text()), "postgresql")


class T66yBoard(Base):
    """板块（PHPWind 的 fid 概念）。"""

    __tablename__ = "t66y_board"

    id = Column(Integer, primary_key=True, autoincrement=True)
    fid = Column(Integer, nullable=False, unique=True, index=True, comment="板块ID")
    name = Column(Text, comment="板块名")
    description = Column(Text, comment="板块简介")
    url = Column(Text, comment="板块列表页 URL")
    thread_count = Column(Integer, comment="板块主题总数")
    post_count = Column(Integer, comment="板块帖子总数")
    today_count = Column(Integer, comment="今日主题数")
    last_post_ts = Column(BigInteger, index=True, comment="最后发表时间戳")
    last_post_title = Column(Text)
    last_post_author = Column(Text)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_t66y_board_updated", "updated_at"),
    )


class T66yThread(Base):
    """帖子主体。

    唯一标识 tid + 来源 URL + 发帖时间 = 增量断点的三元组：
    每轮只追加 (publish_ts, tid) 大于上次断点的帖子。
    """

    __tablename__ = "t66y_thread"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tid = Column(BigInteger, nullable=False, unique=True, index=True, comment="帖子唯一标识")
    board_fid = Column(Integer, index=True, comment="所属板块")
    board_name = Column(Text, comment="板块名（冗余，便于展示）")

    title = Column(Text, comment="帖子标题")
    source_url = Column(Text, comment="来源 URL（帖子详情页）")
    author = Column(Text, comment="作者昵称")
    publish_ts = Column(BigInteger, index=True, comment="发帖时间戳")
    publish_time_text = Column(String(32), comment="发帖时间原始文本")
    last_post_ts = Column(BigInteger, comment="最后回复时间戳")

    like_count = Column(Integer, default=0, comment="点赞数（赞）")
    recommend_count = Column(Integer, default=0, comment="推荐数（推薦）")
    reply_count = Column(Integer, default=0, comment="站点声明的回复数")
    fetched_reply_count = Column(Integer, default=0, comment="实际抓到的评论数")
    download_count = Column(Integer, comment="下载数")
    is_digest = Column(Boolean, default=False, comment="是否精华帖")

    content_text = Column(Text, comment="正文纯文本")
    content_html = Column(Text, comment="正文 HTML")
    magnet_links = Column(JsonType, default=list, comment="磁力链接列表")
    image_urls = Column(JsonType, default=list, comment="图片 URL 列表")
    image_status = Column(JsonType, default=dict, comment="图片下载状态：url -> status")

    crawl_task_id = Column(BigInteger, index=True, comment="抓取任务ID")
    raw_json = Column(JsonType, comment="原始解析结果")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_t66y_thread_board_ts", "board_fid", "publish_ts"),
        Index("idx_t66y_thread_publish", "publish_ts"),
    )


class T66yComment(Base):
    """帖子评论（楼层）。

    pid 是楼层唯一标识；tid 关联帖子；floor 为楼层号（主题贴为 0）。
    pid 用字符串存：主楼是 "tpc"（PHPWind 的主楼锚点），回复是数字 pid。
    """

    __tablename__ = "t66y_comment"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tid = Column(BigInteger, nullable=False, index=True, comment="所属帖子 tid")
    pid = Column(String(32), nullable=False, comment="楼层唯一标识（主楼为 tpc）")
    floor = Column(Integer, default=0, comment="楼层号")
    author = Column(Text, comment="评论作者")
    content_text = Column(Text, comment="评论正文")
    like_count = Column(Integer, default=0, comment="楼层点赞数")
    publish_ts = Column(BigInteger, comment="评论时间戳")
    publish_time_text = Column(String(32))
    is_topic = Column(Boolean, default=False, comment="是否主题首帖")
    source_url = Column(Text, comment="楼层来源 URL")
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("uq_t66y_comment", "tid", "pid", unique=True),
        Index("idx_t66y_comment_floor", "tid", "floor"),
    )


class T66yImage(Base):
    """图片：URL + 下载状态。

    status: pending（待下载）/ ok（已落盘）/ failed（直连失败）
            / pending_proxy（需要代理才能下载，只存 URL）
    """

    __tablename__ = "t66y_image"

    id = Column(Integer, primary_key=True, autoincrement=True)
    tid = Column(BigInteger, nullable=False, index=True, comment="所属帖子")
    pid = Column(String(32), comment="所属楼层（主楼为 tpc）")
    url = Column(Text, nullable=False, comment="图片 URL")
    status = Column(String(16), nullable=False, default="pending", comment="下载状态")
    local_path = Column(Text, comment="本地保存路径")
    size_bytes = Column(BigInteger)
    error = Column(Text, comment="失败原因")
    checksum = Column(String(64), comment="sha256")
    retry_count = Column(Integer, default=0)
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("uq_t66y_image", "tid", "url", unique=True),
        Index("idx_t66y_image_status", "status"),
    )


class T66yCheckpoint(Base):
    """增量断点。

    last_publish_ts + last_tid = 复合断点（发帖时间 + 帖子唯一标识），
    表示"上次已完成到哪个帖子"。下一轮只抓比它更新的帖子。

    scan_last_post_ts / scan_tid 记录列表页的扫描位置：板块列表默认按
    最后回复时间排序，用它判断"是否已经越过上次扫过的区域"，避免因为
    老帖被顶帖而反复回扫同一片区域。
    """

    __tablename__ = "t66y_checkpoint"

    id = Column(Integer, primary_key=True, autoincrement=True)
    board_fid = Column(Integer, nullable=False, unique=True, index=True, comment="板块")
    board_name = Column(Text)

    last_publish_ts = Column(BigInteger, comment="断点：发帖时间")
    last_tid = Column(BigInteger, comment="断点：帖子唯一标识")
    last_title = Column(Text)

    scan_last_post_ts = Column(BigInteger, comment="扫描位置：最后回复时间")
    scan_tid = Column(BigInteger, comment="扫描位置：帖子唯一标识")
    scan_page = Column(Integer, default=1, comment="上次停在第几页")

    thread_count = Column(Integer, default=0, comment="累计抓到的帖子数")
    comment_count = Column(Integer, default=0, comment="累计抓到的评论数")
    image_count = Column(Integer, default=0, comment="累计图片数")
    last_run_at = Column(DateTime, server_default=func.now(), onupdate=func.now())
    last_error = Column(Text)
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())


class T66yCrawlLog(Base):
    """抓取日志：失败原因 / 重复帖子 / 跳过原因。

    level: info / warning / error
    event: fetch_failed / parse_failed / duplicate / skipped / retry / image_failed ...
    """

    __tablename__ = "t66y_crawl_log"

    id = Column(Integer, primary_key=True, autoincrement=True)
    level = Column(String(16), nullable=False, default="info")
    event = Column(String(64), index=True, comment="事件类型")
    message = Column(Text, comment="可读描述")
    reason = Column(String(128), index=True, comment="失败/跳过原因码")
    board_fid = Column(Integer, index=True)
    tid = Column(BigInteger, index=True)
    url = Column(Text)
    context_json = Column(JsonType, comment="附加上下文")
    created_at = Column(DateTime, server_default=func.now(), index=True)
