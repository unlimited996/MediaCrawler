# -*- coding: utf-8 -*-
"""草榴社區抓取的类型化异常。

客户端只看到规范化错误信息，不把堆栈或内部细节透出去。
"""
from __future__ import annotations


class T66yError(Exception):
    """草榴抓取异常基类。"""

    def __init__(self, message: str, *, url: str | None = None, reason: str | None = None):
        super().__init__(message)
        self.message = message
        self.url = url
        self.reason = reason or self.__class__.__name__


class DataFetchError(T66yError):
    """请求失败（网络错误 / 非 2xx / 空响应）。"""


class AgeGateError(T66yError):
    """命中年龄门禁：拿到的不是真实论坛页面。"""


class ParseError(T66yError):
    """页面结构与预期不符，解析不出关键字段。"""


class RateLimitError(T66yError):
    """触发限速，等待后重试。"""
