# -*- coding: utf-8 -*-
"""地址池（tools/host_policy.py）与视频暂存复用（video_store._reusable_stage）单测。

地址池的核心契约：
  * 只能走代理的域名 → 尝试序列里**不再出现直连**（这是本次优化的全部收益）；
  * 未知域名保持"先直连"的老语义；
  * 判 dead 的域名直接返回空序列（调用方不再浪费一次下载）；
  * 没有代理时永远只直连，绝不因为策略把任务卡死。
"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from tools import host_policy as hp
from tools.video_store import _reusable_stage

PROXY = "socks5://192.168.10.38:11111"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch):
    """每个用例都从干净的内存态开始，且不碰数据库。"""
    monkeypatch.setenv("HOST_POLICY_ENABLED", "1")
    hp.reset_cache()

    async def _no_db():
        return None

    monkeypatch.setattr(hp, "_db", _no_db)
    yield
    hp.reset_cache()


def test_unknown_host_keeps_direct_first():
    assert hp.host_of("https://imgly.net/a.mp4") == "imgly.net"
    assert hp.mode_of("https://imgly.net/a.mp4") is None
    assert __import__("asyncio").run(
        hp.candidates_for("https://imgly.net/a.mp4", proxy=PROXY)) == ["", PROXY]


def test_proxy_only_host_skips_direct():
    import asyncio

    asyncio.run(hp.record_success("https://files.catbox.moe/x.mp4", via_proxy=True))
    assert hp.mode_of("https://files.catbox.moe/x.mp4") == hp.MODE_PROXY
    assert asyncio.run(
        hp.candidates_for("https://files.catbox.moe/y.mp4", proxy=PROXY)) == [PROXY]


def test_direct_host_keeps_proxy_as_fallback():
    import asyncio

    asyncio.run(hp.record_success("https://23img.com/a.jpg", via_proxy=False))
    assert asyncio.run(
        hp.candidates_for("https://23img.com/b.jpg", proxy=PROXY)) == ["", PROXY]


def test_repeated_failure_marks_dead_and_stops_downloads():
    import asyncio

    url = "https://dead.example/a.mp4"
    for _ in range(hp.DEAD_THRESHOLD):
        asyncio.run(hp.record_failure(url, error="ConnectError"))
    assert hp.mode_of(url) == hp.MODE_DEAD
    assert asyncio.run(hp.candidates_for(url, proxy=PROXY)) == []


def test_failure_below_threshold_does_not_mark_dead():
    import asyncio

    url = "https://flaky.example/a.mp4"
    for _ in range(hp.DEAD_THRESHOLD - 1):
        asyncio.run(hp.record_failure(url, error="timeout"))
    assert hp.mode_of(url) is None
    assert asyncio.run(hp.candidates_for(url, proxy=PROXY)) == ["", PROXY]


def test_no_proxy_never_returns_proxy():
    import asyncio

    asyncio.run(hp.record_success("https://files.catbox.moe/x.mp4", via_proxy=True))
    assert asyncio.run(
        hp.candidates_for("https://files.catbox.moe/y.mp4", proxy="")) == [""]


def test_policy_expires_after_ttl(monkeypatch):
    import asyncio
    import time as _t

    asyncio.run(hp.record_success("https://files.catbox.moe/x.mp4", via_proxy=True))
    # 把缓存时间戳往回拨，模拟已过期（避免真的 sleep）
    hp._CACHE["files.catbox.moe"] = (hp.MODE_PROXY, _t.monotonic() - hp.TTL - 1)
    assert hp.mode_of("https://files.catbox.moe/x.mp4") is None
    assert asyncio.run(
        hp.candidates_for("https://files.catbox.moe/y.mp4", proxy=PROXY)) == ["", PROXY]


def test_snapshot_and_describe():
    import asyncio

    asyncio.run(hp.record_success("https://a.com/x", via_proxy=False))
    asyncio.run(hp.record_success("https://b.com/x", via_proxy=True))
    snap = hp.snapshot()
    assert snap["a.com"] == hp.MODE_DIRECT and snap["b.com"] == hp.MODE_PROXY
    assert "direct=1" in hp.describe() and "proxy=1" in hp.describe()


# ---------------------------------------------------------------------------
# 视频暂存复用：上传失败重试时不该重新下载
# ---------------------------------------------------------------------------

def _row(ext):
    return SimpleNamespace(ext=ext)


def test_reusable_stage_accepts_valid_file(tmp_path):
    f = tmp_path / "normalized.mp4"
    f.write_bytes(b"\x00\x00\x00\x18ftypmp42" + b"0" * 4096)
    assert _reusable_stage(_row({"staged_path": str(f)})) == f


def test_reusable_stage_rejects_missing_or_tiny(tmp_path):
    missing = tmp_path / "nope.mp4"
    assert _reusable_stage(_row({"staged_path": str(missing)})) is None
    tiny = tmp_path / "tiny.mp4"
    tiny.write_bytes(b"x" * 100)
    assert _reusable_stage(_row({"staged_path": str(tiny)})) is None
    assert _reusable_stage(_row({})) is None
    assert _reusable_stage(SimpleNamespace(ext=None)) is None


def test_stage_dir_is_per_row(tmp_path, monkeypatch):
    from tools import video_store

    monkeypatch.setenv("VIDEO_STAGE_DIR", str(tmp_path))
    assert video_store._stage_dir(42) == tmp_path / "42"
    assert video_store._stage_dir(7) == tmp_path / "7"
