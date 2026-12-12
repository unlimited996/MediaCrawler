# -*- coding: utf-8 -*-
"""浏览器环境策略单测（tools/browser_env.py）。

覆盖 2026-12-12 事故的修复点：
  * 容器（Linux 且无 DISPLAY）里「配置要求有头」必须被收敛成无头；
  * 本地有图形时行为不变（不能把开发机的有头需求也吃掉）；
  * 逃生开关 BROWSER_ALLOW_HEADED 生效；
  * 命令行日志打码不泄露 Cookie。
"""
import sys

import pytest

from tools import browser_env


@pytest.fixture
def linux_no_display(monkeypatch):
    """模拟容器：Linux + 没有 DISPLAY/WAYLAND_DISPLAY。"""
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.delenv(browser_env.ALLOW_HEADED_ENV, raising=False)
    return monkeypatch


@pytest.fixture
def linux_with_display(linux_no_display):
    linux_no_display.setenv("DISPLAY", ":0")
    return linux_no_display


def test_has_display_false_without_x(linux_no_display):
    assert browser_env.has_display() is False
    assert browser_env.headless_required() is True


def test_has_display_true_with_x(linux_with_display):
    assert browser_env.has_display() is True
    assert browser_env.headless_required() is False


def test_headless_forced_in_container(linux_no_display):
    """核心修复：配置说要有头，环境给不了 → 强制无头。"""
    assert browser_env.resolve_headless(False, reason="--headless", quiet=True) is True
    assert browser_env.resolve_headless(None, reason="default", quiet=True) is True
    assert browser_env.resolve_headless(True, reason="--headless", quiet=True) is True


def test_headless_respected_when_display_exists(linux_with_display):
    """本地有图形时不能乱改，否则开发机再也看不到窗口。"""
    assert browser_env.resolve_headless(False, reason="--headless", quiet=True) is False
    assert browser_env.resolve_headless(True, reason="--headless", quiet=True) is True


def test_escape_hatch_allows_headed(linux_no_display):
    """逃生开关：自建 xvfb / 真机桌面调试时不该被策略挡住。"""
    linux_no_display.setenv(browser_env.ALLOW_HEADED_ENV, "1")
    assert browser_env.headless_required() is False
    assert browser_env.resolve_headless(False, reason="--headless", quiet=True) is False


def test_enforce_kwargs_rewrites_headless(linux_no_display):
    kwargs = {"headless": False, "accept_downloads": True}
    out = browser_env.enforce_kwargs(kwargs, reason="persistent_context", logger=None)
    assert out["headless"] is True
    assert out["accept_downloads"] is True          # 其它参数不能被吃掉
    # 缺省 headless 的调用方按「无头」处理，同样安全
    assert browser_env.enforce_kwargs({})["headless"] is True


def test_mask_command_hides_cookies():
    from tools.cmd_mask import mask_command

    cmd = [
        "python", "main.py", "--platform", "xhs",
        "--cookies", "a1=secret; web_session=very-secret",
        "--headless", "false",
    ]
    shown = mask_command(cmd)
    assert "secret" not in shown
    assert "已隐藏" in shown
    # 关键排障信息必须保留：这正是事故里被截断掉的那一段
    assert "--headless false" in shown
    assert "--platform xhs" in shown


def test_mask_command_handles_eq_form():
    from tools.cmd_mask import mask_command

    shown = mask_command(["python", "--cookies=a1=x", "--headless", "true"])
    assert "a1=x" not in shown
    assert "--cookies=<已隐藏>" in shown


def test_runtime_report_shape(linux_no_display, monkeypatch):
    """自检报告必须始终返回可用结构（非 Linux 上也不能抛）。"""
    monkeypatch.setattr(browser_env, "browser_processes", lambda root=None: [])
    monkeypatch.setattr(browser_env, "inotify_used", lambda: 0)
    report = browser_env.runtime_report(clean_orphans=False)
    for key in ("has_display", "container", "headless_required",
                "killed_orphans", "inotify", "warnings"):
        assert key in report
    assert report["headless_required"] is True
