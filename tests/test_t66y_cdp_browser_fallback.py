# -*- coding: utf-8 -*-
"""CDP 浏览器自启回退：容器里没有系统 Chrome 时必须能退回 Playwright 内核。

2026-12-05 生产失败：容器内 127.0.0.1:9223 拒绝连接，自启又报
「未检测到 Chrome/Edge 浏览器」——因为只扫系统安装路径，而镜像里的浏览器是
`playwright install chromium` 装的内核。这里钉住三级回退与 headless 自适应。
"""
import os
import sys
from types import SimpleNamespace

import pytest

from media_platform.t66y.cdp_crawler import CdpBrowserSession


class FakeLauncher:
    def __init__(self, paths=None):
        self._paths = paths or []

    def detect_browser_paths(self):
        return list(self._paths)


class FakePW:
    def __init__(self, exe=""):
        self.chromium = SimpleNamespace(executable_path=exe)


def _session(pw_exe="", system_paths=None, headless=False):
    obj = object.__new__(CdpBrowserSession)
    obj._pw = FakePW(pw_exe)
    obj.headless = headless
    return obj


def test_env_override_wins(tmp_path, monkeypatch):
    exe = tmp_path / "chrome"
    exe.write_text("x", encoding="utf-8")
    monkeypatch.setenv("T66Y_CDP_BROWSER_PATH", str(exe))

    path, source = _session()._resolve_browser_path(FakeLauncher(["C:/System/chrome.exe"]))
    assert path == str(exe) and source == "环境变量"


def test_system_browser_preferred_over_playwright(tmp_path):
    exe = tmp_path / "chromium"
    exe.write_text("x", encoding="utf-8")
    path, source = _session(pw_exe=str(exe))._resolve_browser_path(
        FakeLauncher(["/usr/bin/google-chrome"]))
    assert path == "/usr/bin/google-chrome" and source == "系统安装"


def test_falls_back_to_playwright_chromium(tmp_path):
    """容器里没有系统 Chrome —— 必须退回镜像自带的 Chromium。"""
    exe = tmp_path / "chrome-linux64" / "chrome"
    exe.parent.mkdir()
    exe.write_text("x", encoding="utf-8")

    path, source = _session(pw_exe=str(exe))._resolve_browser_path(FakeLauncher([]))
    assert path == str(exe) and source == "Playwright Chromium"


def test_no_browser_reports_actionable_error():
    path, source = _session(pw_exe="/nonexistent/chrome")._resolve_browser_path(FakeLauncher([]))
    assert path is None and source == "未找到"
    msg = _session()._no_browser_error()
    for key in ("T66Y_CDP_BROWSER_PATH", "playwright install chromium", "T66Y_CDP_HOST"):
        assert key in msg


def test_headless_forced_without_display(monkeypatch):
    obj = _session(headless=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.delenv("DISPLAY", raising=False)
    monkeypatch.delenv("WAYLAND_DISPLAY", raising=False)
    monkeypatch.setattr(os, "name", "posix")
    assert obj._effective_headless() is True


def test_headless_not_forced_with_display(monkeypatch):
    obj = _session(headless=False)
    monkeypatch.setattr(sys, "platform", "linux")
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setenv("DISPLAY", ":0")
    assert obj._effective_headless() is False


def test_explicit_headless_flag_wins(monkeypatch):
    obj = _session(headless=True)
    monkeypatch.setattr(os, "name", "nt")
    assert obj._effective_headless() is True
