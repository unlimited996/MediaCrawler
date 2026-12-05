# -*- coding: utf-8 -*-
"""平台清单的唯一来源。

历史问题（2026-12-05）：平台支持列表散落在三处且不一致 ——
  * `cmd_arg/arg.py::PlatformEnum`：main.py 的 CLI 校验（无 t66y）
  * `api/schemas/crawler.py::PlatformEnum`：WebUI 接口校验（有 t66y）
  * 调度器 `build_crawler_command` 的 t66y 分支
结果：t66y 被塞进 `main.py --platform t66y`，typer 直接抛
`BadParameter: 't66y' is not one of 'xhs', 'dy', ...`，任务退出码 1。

约定：
  * MAIN_PLATFORM_VALUES —— 由 main.py 平台框架实现的平台，可用 `--platform` 指定；
  * T66Y_PLATFORM —— 独立链路（CDP 浏览器 CLI / HTTP 直连 CLI），**不走 main.py**；
  * ALL_PLATFORM_VALUES —— 接口层允许出现的全部平台值。
新增平台时必须同时更新这里，`tests/test_platform_registry.py` 会盯着两处枚举不漂移。
"""
from __future__ import annotations

#: main.py 平台框架支持的平台（CLI `--platform` 的合法取值）
MAIN_PLATFORM_VALUES = ("xhs", "dy", "ks", "bili", "wb", "tieba", "zhihu")

#: 草榴社區：独立抓取链路，不走 main.py
T66Y_PLATFORM = "t66y"

#: 接口/调度层允许的全部平台
ALL_PLATFORM_VALUES = MAIN_PLATFORM_VALUES + (T66Y_PLATFORM,)

#: 平台中文名（日志/提示用）
PLATFORM_LABELS = {
    "xhs": "小红书",
    "dy": "抖音",
    "ks": "快手",
    "bili": "哔哩哔哩",
    "wb": "微博",
    "tieba": "百度贴吧",
    "zhihu": "知乎",
    "t66y": "草榴社区",
}


def is_main_platform(value: str) -> bool:
    return (value or "").strip().lower() in MAIN_PLATFORM_VALUES


def is_t66y(value: str) -> bool:
    return (value or "").strip().lower() == T66Y_PLATFORM
