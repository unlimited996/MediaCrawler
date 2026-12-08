# -*- coding: utf-8 -*-
"""草榴社區抓取包。

对外只暴露一个入口：T66yCrawler。

    from media_platform.t66y import T66yCrawler
    crawler = T66yCrawler()
    stats = await crawler.start()
"""
from .client import T66yClient
from .core import CrawlStats, T66yCrawler
from .exception import (
    AgeGateError,
    DataFetchError,
    ParseError,
    RateLimitError,
    T66yError,
)
from .field import Board, PostItem, ThreadDetail, ThreadItem
from .store import T66yStore

__all__ = [
    "T66yCrawler",
    "CrawlStats",
    "T66yClient",
    "T66yStore",
    "Board",
    "ThreadItem",
    "PostItem",
    "ThreadDetail",
    "T66yError",
    "DataFetchError",
    "AgeGateError",
    "ParseError",
    "RateLimitError",
]
