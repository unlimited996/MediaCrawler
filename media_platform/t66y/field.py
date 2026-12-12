# -*- coding: utf-8 -*-
"""草榴社區抓取的数据结构。

统一用 dataclass 承载"解析结果"，存储层再决定落到哪张表 —— 解析与存储
解耦，测试解析不需要连库。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Dict, List, Optional


@dataclass
class Board:
    """板块。"""

    fid: int
    name: str = ""
    description: str = ""
    url: str = ""
    thread_count: int = 0
    post_count: int = 0
    today_count: int = 0
    last_post_ts: int = 0
    last_post_title: str = ""
    last_post_author: str = ""
    #: 首页栏目分组 ID（PHPWind 的 cateid）；0 = 无分组
    cate_id: int = 0
    #: 首页栏目分组名（如「BT電影下載」）
    cate_name: str = ""

    def to_dict(self) -> Dict[str, Any]:
        return {
            "fid": self.fid,
            "name": self.name,
            "description": self.description,
            "url": self.url,
            "thread_count": self.thread_count,
            "post_count": self.post_count,
            "today_count": self.today_count,
            "last_post_ts": self.last_post_ts,
            "last_post_title": self.last_post_title,
            "last_post_author": self.last_post_author,
        }


@dataclass
class ThreadItem:
    """列表页里的帖子条目（尚未抓详情）。"""

    tid: int
    title: str = ""
    url: str = ""
    board_fid: int = 0
    board_name: str = ""
    author: str = ""
    publish_ts: int = 0
    publish_time_text: str = ""
    last_post_ts: int = 0
    like_count: int = 0
    recommend_count: int = 0
    reply_count: int = 0
    download_count: int = 0
    is_digest: bool = False

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tid": self.tid,
            "title": self.title,
            "url": self.url,
            "board_fid": self.board_fid,
            "board_name": self.board_name,
            "author": self.author,
            "publish_ts": self.publish_ts,
            "publish_time_text": self.publish_time_text,
            "last_post_ts": self.last_post_ts,
            "like_count": self.like_count,
            "recommend_count": self.recommend_count,
            "reply_count": self.reply_count,
            "download_count": self.download_count,
            "is_digest": self.is_digest,
        }


@dataclass
class PostItem:
    """楼层（主题首帖 + 评论）。"""

    pid: str
    floor: int = 0
    author: str = ""
    content_text: str = ""
    content_html: str = ""
    like_count: int = 0
    publish_ts: int = 0
    publish_time_text: str = ""
    is_topic: bool = False
    image_urls: List[str] = field(default_factory=list)
    #: 正文里的视频直链（`<video src=...>`），按出现顺序、已去重
    video_urls: List[str] = field(default_factory=list)
    magnet_links: List[str] = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        return {
            "pid": self.pid,
            "floor": self.floor,
            "author": self.author,
            "content_text": self.content_text,
            "content_html": self.content_html,
            "like_count": self.like_count,
            "publish_ts": self.publish_ts,
            "publish_time_text": self.publish_time_text,
            "is_topic": self.is_topic,
            "image_urls": list(self.image_urls),
            "video_urls": list(self.video_urls),
            "magnet_links": list(self.magnet_links),
        }


@dataclass
class ThreadDetail:
    """帖子详情（详情页解析结果）。"""

    tid: int = 0
    title: str = ""
    source_url: str = ""
    board_fid: int = 0
    board_name: str = ""
    author: str = ""
    publish_ts: int = 0
    publish_time_text: str = ""
    like_count: int = 0
    recommend_count: int = 0
    posts: List[PostItem] = field(default_factory=list)

    @property
    def topic_post(self) -> Optional[PostItem]:
        for p in self.posts:
            if p.is_topic:
                return p
        return self.posts[0] if self.posts else None

    @property
    def comments(self) -> List[PostItem]:
        return [p for p in self.posts if not p.is_topic]

    @property
    def magnet_links(self) -> List[str]:
        out: List[str] = []
        for p in self.posts:
            for m in p.magnet_links:
                if m not in out:
                    out.append(m)
        return out

    @property
    def image_urls(self) -> List[str]:
        out: List[str] = []
        for p in self.posts:
            for u in p.image_urls:
                if u not in out:
                    out.append(u)
        return out

    def to_dict(self) -> Dict[str, Any]:
        return {
            "tid": self.tid,
            "title": self.title,
            "source_url": self.source_url,
            "board_fid": self.board_fid,
            "board_name": self.board_name,
            "author": self.author,
            "publish_ts": self.publish_ts,
            "publish_time_text": self.publish_time_text,
            "like_count": self.like_count,
            "recommend_count": self.recommend_count,
            "magnet_links": self.magnet_links,
            "image_urls": self.image_urls,
            "posts": [p.to_dict() for p in self.posts],
        }
