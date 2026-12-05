# -*- coding: utf-8 -*-
"""平台清单与校验的漂移守卫。

2026-12-05 的事故：`cmd_arg.PlatformEnum` 没有 t66y，接口层有 → 定时任务
把 `--platform t66y` 塞进 main.py，子进程抛
`BadParameter: 't66y' is not one of 'xhs', ...`，退出码 1 且日志看不懂。
这里钉住：两份枚举必须与 constant.platforms 一致，且非 main 平台被明确拦下。
"""
import asyncio
from types import SimpleNamespace

import pytest
import typer

from constant.platforms import (ALL_PLATFORM_VALUES, MAIN_PLATFORM_VALUES,
                                T66Y_PLATFORM)


def test_cmd_arg_enum_matches_main_platforms():
    from cmd_arg.arg import PlatformEnum

    assert tuple(item.value for item in PlatformEnum) == MAIN_PLATFORM_VALUES
    assert T66Y_PLATFORM not in tuple(item.value for item in PlatformEnum)


def test_api_enum_matches_all_platforms():
    from api.schemas.crawler import PlatformEnum

    assert tuple(item.value for item in PlatformEnum) == ALL_PLATFORM_VALUES
    assert T66Y_PLATFORM in tuple(item.value for item in PlatformEnum)


def test_cli_rejects_t66y_with_actionable_message(capsys):
    from cmd_arg.arg import parse_cmd

    with pytest.raises(typer.Exit) as exc:
        asyncio.run(parse_cmd(["--platform", "t66y"]))
    assert exc.value.exit_code == 2
    out = capsys.readouterr().err
    assert "t66y" in out and "tools.t66y_cdp_cli" in out


def test_cli_platform_extraction_handles_equals_form():
    from cmd_arg.arg import _argv_platform

    assert _argv_platform(["--platform", "xhs"]) == "xhs"
    assert _argv_platform(["--platform=t66y"]) == "t66y"
    assert _argv_platform([]) == ""


def test_manual_command_builder_refuses_t66y():
    from api.services.crawler_manager import CrawlerManager

    manager = CrawlerManager()
    config = SimpleNamespace(platform=SimpleNamespace(value="t66y"))
    with pytest.raises(ValueError) as exc:
        manager._build_command(config)
    assert "t66y" in str(exc.value)
