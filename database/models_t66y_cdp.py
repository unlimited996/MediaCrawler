# -*- coding: utf-8 -*-
"""草榴社區（PHPWind 论坛）**CDP 浏览器抓取**专用数据模型。

与 t66y_* 系列（HTTP 直连增量爬虫）是两条并行的采集链路：
  * t66y_*      —— httpx 直连，按断点做增量追加，字段细到楼层/磁力/图片状态；
  * t66y_cdp_*  —— 走本机已开远程调试的浏览器（CDP），复用真实浏览器会话
                   （登录态、Cookie、指纹），抓"板块 → 帖子列表"这一层，
                   结果单独落在这张表里，供前端独立展示。

表：t66y_cdp_category / t66y_cdp_item
    category —— 站点原始分类（板块），抓取结果的分组维度
    item     —— 单条抓取结果：核心内容 + 来源信息 + 抓取时间

去重：
    item 用 (category_fid, item_key) 唯一约束 —— item_key 是站点帖子的
    稳定标识（tid）。同一帖子被抓多次只会更新，不会产生重复行。
"""
from __future__ import annotations

from sqlalchemy import (
    BigInteger, Boolean, Column, DateTime, Index, Integer, JSON, String, Text, func,
)
from sqlalchemy.dialects.postgresql import JSONB

from database.models import Base

JsonType = JSON().with_variant(JSONB(astext_type=Text()), "postgresql")


class T66yCdpCategory(Base):
    """站点原始分类（PHPWind 的 fid 板块）。

    分组（cateid）：站点首页把板块按「栏目」分组展示，如
      cateid=1 「BT電影下載」  → 板块 2,15,4,5,25,26,28,21,22,27,10
      cateid=6 「草榴休閑區」  → 板块 7,8,16,20,9
    前端按这个分组折叠展示，所以这里冗余存一份 cateid / cate_name。
    """

    __tablename__ = "t66y_cdp_category"

    id = Column(Integer, primary_key=True, autoincrement=True)
    fid = Column(Integer, nullable=False, unique=True, index=True, comment="站点板块ID")
    name = Column(Text, comment="板块名（原始分类）")
    description = Column(Text, comment="板块简介")
    url = Column(Text, comment="板块列表页 URL")
    parent_fid = Column(Integer, index=True, comment="上级板块 ID（0=顶级）")
    thread_count = Column(Integer, comment="板块主题总数（站点声明）")
    post_count = Column(Integer, comment="板块帖子总数（站点声明）")
    today_count = Column(Integer, comment="今日主题数")
    sort_order = Column(Integer, default=0, comment="排序序号（按首页出现顺序）")
    #: 首页分组 ID（PHPWind 的 cateid）；0 = 无分组
    cate_id = Column(Integer, default=0, index=True, comment="首页分组ID（cateid）")
    #: 首页分组名（如「BT電影下載」）
    cate_name = Column(Text, comment="首页分组名（cateid 对应的标题）")
    last_crawled_at = Column(DateTime, comment="最近一次抓取该分类的时间")
    #: 翻页断点：上次抓到的页码（全量抓取必备 —— 285 万主题不可能一轮跑完，
    #: 中断后必须能从上次的位置继续，而不是从头翻）。
    last_page = Column(Integer, default=0, comment="上次抓到的列表页码（断点续抓用）")
    #: 该板块是否已翻到最后一页（1 = 翻完了，下次可跳过）
    list_complete = Column(Boolean, default=False, comment="列表是否已翻完（到末页）")
    created_at = Column(DateTime, server_default=func.now())
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    __table_args__ = (
        Index("idx_t66y_cdp_category_sort", "sort_order"),
        Index("idx_t66y_cdp_category_cate", "cate_id", "sort_order"),
    )


class T66yCdpItemDeleted(Base):
    """被用户删除的帖子（黑名单）。

    需求：「每个分组内抓取到的帖子要允许删除，删除后不再抓取被删除id的帖子」。
    做法：删除时把 tid 记到这里；抓取时先查这张表，命中的帖子直接跳过，
    不再入库（也不占用去重表的行）。

    单独建表而不是给 t66y_cdp_item 加个软删除标记：
      * 黑名单需要**独立于正文条目**存在 —— 条目可能还没抓到就被标记；
      * 抓取去重逻辑要能在「入库前」就判断，保持表干净。
    """

    __tablename__ = "t66y_cdp_item_deleted"

    id = Column(Integer, primary_key=True, autoincrement=True)
    item_key = Column(String(64), nullable=False, index=True, comment="站点帖子唯一标识（tid）")
    category_fid = Column(Integer, index=True, comment="所属板块 ID")
    title = Column(Text, comment="删除时的标题（便于回看）")
    source_url = Column(Text, comment="来源 URL")
    deleted_at = Column(DateTime, server_default=func.now(), comment="删除时间")
    created_at = Column(DateTime, server_default=func.now())

    __table_args__ = (
        Index("uq_t66y_cdp_deleted", "item_key", unique=True),
    )


class T66yCdpItem(Base):
    """CDP 抓取到的单条结果。

    字段对应需求里的四要素：
      * 原始分类 —— category_fid / category_name
      * 核心内容 —— title / content_text / content_html / summary
      * 来源信息 —— source_url / item_key / author / board_url
      * 抓取时间 —— published_at（站点发帖时间）/ crawled_at（本机抓取时间）
    """

    __tablename__ = "t66y_cdp_item"

    id = Column(Integer, primary_key=True, autoincrement=True)

    # ---- 去重键：站点帖子唯一标识 ----
    item_key = Column(String(64), nullable=False, index=True, comment="站点帖子唯一标识（tid）")

    # ---- 原始分类 ----
    category_fid = Column(Integer, nullable=False, index=True, comment="所属板块 ID")
    category_name = Column(Text, comment="所属板块名（冗余，便于展示）")
    #: 首页分组（cateid），冗余存一份便于按分组聚合查询
    cate_id = Column(Integer, default=0, index=True, comment="首页分组ID（cateid）")
    cate_name = Column(Text, comment="首页分组名")

    # ---- 核心内容 ----
    title = Column(Text, comment="帖子标题")
    content_text = Column(Text, comment="正文纯文本")
    content_html = Column(Text, comment="正文 HTML")
    summary = Column(Text, comment="内容摘要（列表页展示用）")
    author = Column(Text, index=True, comment="作者昵称")
    #: 标签（正文里的 #话题 / 分类标签），支持按标签查询
    tags = Column(JsonType, default=list, comment="标签列表")
    reply_count = Column(Integer, comment="回复数（站点声明）")
    like_count = Column(Integer, comment="点赞数")
    image_urls = Column(JsonType, default=list, comment="正文图片 URL 列表")
    #: 正文里的视频直链（`<video src='...mp4'>`），按正文出现顺序去重。
    #: 站点把视频内嵌在正文 HTML 里，抽正文时只留下兜底文案
    #: 「您的浏览器不支持 video 标签」，所以必须单独解析出来：
    #: 详情页据此渲染播放器，抓取时据此登记 S3 转储。
    video_urls = Column(JsonType, default=list, comment="正文视频直链列表")

    # ---- 来源信息 ----
    source_url = Column(Text, nullable=False, comment="来源 URL（帖子详情页）")
    board_url = Column(Text, comment="来源分类 URL（板块列表页）")
    source_site = Column(String(64), index=True, comment="来源站点标识")

    # ---- 时间 ----
    published_at = Column(DateTime, index=True, comment="站点发帖时间")
    published_ts = Column(BigInteger, index=True, comment="站点发帖时间戳")
    crawled_at = Column(DateTime, nullable=False, index=True, comment="本机抓取时间")
    first_seen_at = Column(DateTime, server_default=func.now(), comment="首次入库时间")
    updated_at = Column(DateTime, server_default=func.now(), onupdate=func.now())

    raw_json = Column(JsonType, comment="原始解析结果")

    __table_args__ = (
        # 去重的核心约束：同一分类下同一 item_key 只存一条
        Index("uq_t66y_cdp_item", "category_fid", "item_key", unique=True),
        Index("idx_t66y_cdp_item_crawled", "crawled_at"),
        Index("idx_t66y_cdp_item_cat_time", "category_fid", "published_ts"),
    )
