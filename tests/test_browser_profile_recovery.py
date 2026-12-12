# -*- coding: utf-8 -*-
"""Chromium persistent profile 的互斥与陈旧锁恢复契约。"""
import socket

import pytest

from tools import proc_lock
from tools.crawler_util import (
    BrowserProfileInUseError,
    launch_persistent_context_with_recovery,
)


class _FakeContext:
    def __init__(self):
        self._close_callbacks = []

    def once(self, event, callback):
        assert event == "close"
        self._close_callbacks.append(callback)

    async def close(self):
        callbacks, self._close_callbacks = self._close_callbacks, []
        for callback in callbacks:
            callback(None)


class _FakeChromium:
    def __init__(self, error=None):
        self.calls = []
        self.contexts = []
        self.error = error

    async def launch_persistent_context(self, **kwargs):
        self.calls.append(kwargs)
        if self.error is not None:
            raise self.error
        context = _FakeContext()
        self.contexts.append(context)
        return context


def _write_locks(profile, owner):
    profile.mkdir(parents=True, exist_ok=True)
    (profile / "SingletonLock").write_text(owner, encoding="utf-8")
    (profile / "SingletonCookie").write_text("cookie-lock", encoding="utf-8")
    (profile / "SingletonSocket").write_text("socket-lock", encoding="utf-8")


@pytest.mark.asyncio
async def test_cross_container_stale_lock_is_quarantined_and_data_is_preserved(
        tmp_path, monkeypatch):
    profile = tmp_path / "xhs_user_data_dir"
    _write_locks(profile, "d3e77f73bfb2-3391")
    cookies = profile / "Default" / "Cookies"
    cookies.parent.mkdir()
    cookies.write_bytes(b"login-database-must-survive")
    monkeypatch.setattr("tools.crawler_util._process_uses_profile",
                        lambda pid, path: False)
    monkeypatch.setattr("tools.crawler_util._running_in_container", lambda: True)
    monkeypatch.setattr("tools.crawler_util._login_session_active", lambda: False)
    chromium = _FakeChromium()

    context = await launch_persistent_context_with_recovery(
        chromium, str(profile), headless=True)

    assert chromium.calls[0]["user_data_dir"] == str(profile.absolute())
    assert chromium.calls[0]["headless"] is True
    assert not (profile / "SingletonLock").exists()
    assert not (profile / "SingletonCookie").exists()
    assert not (profile / "SingletonSocket").exists()
    backups = list(profile.glob("Singleton*.stale-*"))
    assert len(backups) == 3, "三个锁文件应改名保留，而不是永久删除"
    assert cookies.read_bytes() == b"login-database-must-survive"
    await context.close()


@pytest.mark.asyncio
@pytest.mark.parametrize("owner_alive", [True, None])
async def test_same_host_live_or_unverifiable_process_never_clears_lock(
        tmp_path, monkeypatch, owner_alive):
    profile = tmp_path / "xhs_user_data_dir"
    _write_locks(profile, f"{socket.gethostname()}-1234")
    monkeypatch.setattr("tools.crawler_util._process_uses_profile",
                        lambda pid, path: owner_alive)
    chromium = _FakeChromium()

    with pytest.raises(BrowserProfileInUseError, match="正被占用"):
        await launch_persistent_context_with_recovery(chromium, str(profile))

    assert chromium.calls == []
    assert (profile / "SingletonLock").read_text(encoding="utf-8") == \
        f"{socket.gethostname()}-1234"
    assert list(profile.glob("Singleton*.stale-*")) == []


@pytest.mark.asyncio
@pytest.mark.parametrize("in_container,login_active", [(False, False), (True, True)])
async def test_cross_host_lock_is_not_cleared_when_safety_check_fails(
        tmp_path, monkeypatch, in_container, login_active):
    profile = tmp_path / "xhs_user_data_dir"
    _write_locks(profile, "another-host-3391")
    monkeypatch.setattr("tools.crawler_util._process_uses_profile",
                        lambda pid, path: False)
    monkeypatch.setattr("tools.crawler_util._running_in_container",
                        lambda: in_container)
    monkeypatch.setattr("tools.crawler_util._login_session_active",
                        lambda: login_active)
    chromium = _FakeChromium()

    with pytest.raises(BrowserProfileInUseError):
        await launch_persistent_context_with_recovery(chromium, str(profile))

    assert chromium.calls == []
    assert (profile / "SingletonLock").read_text(encoding="utf-8") == \
        "another-host-3391"
    assert list(profile.glob("Singleton*.stale-*")) == []


@pytest.mark.asyncio
async def test_profile_lease_blocks_second_context_until_first_closes(tmp_path):
    profile = tmp_path / "xhs_user_data_dir"
    first = _FakeChromium()
    second = _FakeChromium()
    context = await launch_persistent_context_with_recovery(first, str(profile))

    with pytest.raises(BrowserProfileInUseError, match="另一个抓取或登录会话"):
        await launch_persistent_context_with_recovery(second, str(profile))
    assert second.calls == []

    await context.close()
    replacement = await launch_persistent_context_with_recovery(second, str(profile))
    assert len(second.calls) == 1
    await replacement.close()


@pytest.mark.asyncio
async def test_launch_failure_releases_profile_lease(tmp_path):
    profile = tmp_path / "xhs_user_data_dir"
    broken = _FakeChromium(error=RuntimeError("simulated launch failure"))

    with pytest.raises(RuntimeError, match="simulated launch failure"):
        await launch_persistent_context_with_recovery(broken, str(profile))

    assert not proc_lock.is_locked(profile / ".mediacrawler_browser.lock")
    working = _FakeChromium()
    context = await launch_persistent_context_with_recovery(working, str(profile))
    await context.close()


@pytest.mark.asyncio
async def test_unparseable_lock_is_preserved(tmp_path):
    profile = tmp_path / "xhs_user_data_dir"
    profile.mkdir()
    (profile / "SingletonLock").write_text("not-an-owner", encoding="utf-8")
    chromium = _FakeChromium()

    with pytest.raises(BrowserProfileInUseError, match="无法核验"):
        await launch_persistent_context_with_recovery(chromium, str(profile))

    assert chromium.calls == []
    assert (profile / "SingletonLock").read_text(encoding="utf-8") == "not-an-owner"
