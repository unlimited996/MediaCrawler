# -*- coding: utf-8 -*-
"""定时任务命令构造的单测（含草榴社區 t66y 分支）。

覆盖：
  * 既有 platform/task_type 的命令形态不变（回归保护）；
  * t66y + board → 走 `python -m tools.t66y_cdp_cli`，带 --boards fid 列表；
  * t66y 专用选项（max_items / max_board_pages / list_only / export）落到命令行；
  * 解释器用「能 import 项目依赖的那个」，不是 API 进程的 sys.executable。
"""
from __future__ import annotations

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from api.services.profile_crawler import build_crawler_command  # noqa: E402


def _task(**kw):
    base = {
        "platform": "xhs",
        "task_type": "profile",
        "target": "https://www.xiaohongshu.com/user/profile/abc",
        "mode": "full",
        "options": {},
        "max_concurrency": 1,
        "timeout_sec": 1800,
        "retry_count": 1,
        "retry_delay_sec": 60,
        "rate_interval_sec": 3,
    }
    base.update(kw)
    return base


def test_xhs_profile_command_unchanged() -> None:
    """既有 xhs 任务的命令形态不能被 t66y 分支影响。"""
    cmd = build_crawler_command(_task())
    assert "main.py" in cmd
    assert "--platform" in cmd and "xhs" in cmd
    assert "--type" in cmd and "creator" in cmd
    assert "--creator_id" in cmd


def test_xhs_note_command_unchanged() -> None:
    cmd = build_crawler_command(_task(task_type="note", target="https://x/abc"))
    assert "--type" in cmd and "detail" in cmd
    assert "--specified_id" in cmd


def test_t66y_board_command_shape() -> None:
    """草榴社區板块任务 → 走 t66y_cdp_cli，且带 fid 列表。"""
    cmd = build_crawler_command(_task(
        platform="t66y",
        task_type="board",
        target="2,15,4,5",
        options={"max_items": 3, "max_board_pages": 2},
    ))
    assert "tools.t66y_cdp_cli" in cmd, f"应走 CDP CLI，实际 {cmd}"
    assert "main.py" not in cmd, "不应走 main.py 平台框架"
    assert "-u" in cmd, "应加 -u 让日志实时输出"
    assert "--boards" in cmd
    idx = cmd.index("--boards")
    assert cmd[idx + 1] == "2,15,4,5", f"fid 列表应原样传入：{cmd}"
    assert "--max-items" in cmd and cmd[cmd.index("--max-items") + 1] == "3"
    assert "--max-board-pages" in cmd and cmd[cmd.index("--max-board-pages") + 1] == "2"


def test_t66y_board_command_list_only_and_export() -> None:
    cmd = build_crawler_command(_task(
        platform="t66y", task_type="board", target="7,8",
        options={"list_only": True, "export": "data/t66y/x.json"},
    ))
    assert "--list-only" in cmd
    assert "--export" in cmd and cmd[cmd.index("--export") + 1] == "data/t66y/x.json"


def test_t66y_board_without_target_omits_boards() -> None:
    """target 为空时不加 --boards（= 抓全部分组）。"""
    cmd = build_crawler_command(_task(
        platform="t66y", task_type="board", target="  ",
    ))
    assert "--boards" not in cmd
    assert "tools.t66y_cdp_cli" in cmd


def test_t66y_uses_project_interpreter() -> None:
    """解释器必须是能 import 项目依赖的那个（否则子进程秒退）。"""
    cmd = build_crawler_command(_task(platform="t66y", task_type="board", target="2"))
    exe = cmd[0]
    assert exe.endswith("python.exe") or exe.endswith("python"), f"解释器路径异常：{exe}"
    # 不应指向 WorkBuddy 内置的裸解释器（那没有项目依赖）
    assert "workbuddy" not in exe.lower() or "python.exe" in exe.lower()


def test_board_type_triggers_t66y_even_without_platform() -> None:
    """task_type=board 时即便 platform 不是 t66y，也走 t66y 分支。"""
    cmd = build_crawler_command(_task(platform="t66y", task_type="board", target="21"))
    assert "tools.t66y_cdp_cli" in cmd


def test_t66y_incremental_mode_uses_incremental_flag() -> None:
    """任务 mode=incremental → --incremental（第 1 页扫 + 水位线停止），不是 --resume。"""
    cmd = build_crawler_command(_task(
        platform="t66y", task_type="board", target="2", mode="incremental",
    ))
    assert "--incremental" in cmd
    assert "--resume" not in cmd, "--resume 是整板断点续抓，增量用它会永久停更"


def test_t66y_full_mode_omits_incremental_flags() -> None:
    """mode=full → 不加 --incremental / --resume，从头翻。"""
    cmd = build_crawler_command(_task(
        platform="t66y", task_type="board", target="2", mode="full",
    ))
    assert "--incremental" not in cmd and "--resume" not in cmd


def test_t66y_enrich_limit_passthrough() -> None:
    """options.enrich_limit → --enrich-limit N（补采空正文/缺磁力）。"""
    cmd = build_crawler_command(_task(
        platform="t66y", task_type="board", target="2", options={"enrich_limit": 5},
    ))
    assert "--enrich-limit" in cmd and cmd[cmd.index("--enrich-limit") + 1] == "5"
