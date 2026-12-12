# -*- coding: utf-8 -*-
"""命令行日志格式化：全量可读 + 敏感值打码。

为什么单独成模块
----------------
抓取命令既要在**任务日志**里能看懂（排障），又不能把 `--cookies` 原文落库
（登录态泄露）。两个需求必须同时满足，而原先两个调用方各写一套：
  * `api/services/profile_crawler.py` 只打 `cmd[:6]` —— 关键参数被截断，
    2026-12-12「浏览器被有头启动」排障时，`--headless false` 永远看不到；
  * `api/services/crawler_manager.py` 打全量 —— 但把 Cookie 明文写进了日志。

放在 tools/ 而不是服务层：纯标准库、无第三方依赖，抓取侧、API 侧、
将来的运维脚本都能直接复用，不必为了打一行日志去 import pydantic。
"""
from __future__ import annotations

from typing import List, Sequence

#: 值需要打码的参数名（Cookie / token / 口令一律不进日志）
SENSITIVE_ARG_FLAGS = frozenset({
    "--cookies", "--cookie", "--token", "--password", "--secret",
    "--api-key", "--apikey",
})

#: 打码占位符
MASK = "<已隐藏>"


def mask_command(cmd: Sequence[str]) -> str:
    """把 argv 拼成可读字符串，敏感参数的值替换成 `<已隐藏>`。

    支持两种写法：
        `["--cookies", "a1=xxx"]`  → `--cookies <已隐藏>`
        `["--cookies=a1=xxx"]`     → `--cookies=<已隐藏>`

    非敏感参数原样保留（包括 `--headless false` 这种排障关键信息）。
    """
    out: List[str] = []
    hide_next = False
    for arg in cmd:
        text = str(arg)
        if hide_next:
            # 保留长度信息有助于判断「到底传没传」，但内容不落日志
            out.append(f"<{len(text)}字符已隐藏>" if text else "''")
            hide_next = False
            continue
        name, sep, _value = text.partition("=")
        if name in SENSITIVE_ARG_FLAGS:
            if sep:
                out.append(f"{name}={MASK}")
            else:
                out.append(text)
                hide_next = True
            continue
        out.append(text)
    return " ".join(out)
