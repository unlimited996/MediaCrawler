# -*- coding: utf-8 -*-
"""S3 备份循环与 t66y 图片接入的接缝测试。

钉住两件事：
1. `t66y_s3_step` 只做接入/回写，失败不影响其它备份；
2. `start_s3_backup()` 的循环确实按 enqueue → 上传 → sync 的顺序调用它，
   否则 t66y 图片永远不会进 MediaAttachment（这正是本次修复的 P0 缺口）。
"""
import asyncio
import sys
import types

import pytest

from api.services import boot_tasks


class _StopLoop(Exception):
    pass


class FakeSession:
    def __init__(self, engine, expire_on_commit=False):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


class FakeEngine:
    def __init__(self):
        self.disposed = False

    async def dispose(self):
        self.disposed = True


@pytest.fixture(autouse=True)
def _fake_async_session(monkeypatch):
    monkeypatch.setattr("sqlalchemy.ext.asyncio.AsyncSession", FakeSession)


def test_enqueue_phase_creates_media_rows(monkeypatch):
    calls = []

    async def _enqueue(session, limit):
        calls.append(("enqueue", limit))
        return {"media_added": 5}

    async def _sync(session):
        calls.append(("sync",))
        return 3

    monkeypatch.setitem(sys.modules, "tools.t66y_images_enqueue",
                        types.SimpleNamespace(enqueue_items=_enqueue, sync_s3_map=_sync))

    engine = FakeEngine()
    asyncio.run(boot_tasks.t66y_s3_step(engine, "enqueue"))

    assert calls == [("enqueue", boot_tasks.T66Y_S3_ENQUEUE_LIMIT)]
    assert engine.disposed is False  # engine 归调用方所有，helper 不 dispose


def test_sync_phase_writes_object_keys(monkeypatch):
    calls = []

    async def _enqueue(session, limit):
        calls.append("enqueue")

    async def _sync(session):
        calls.append("sync")
        return 2

    monkeypatch.setitem(sys.modules, "tools.t66y_images_enqueue",
                        types.SimpleNamespace(enqueue_items=_enqueue, sync_s3_map=_sync))

    asyncio.run(boot_tasks.t66y_s3_step(FakeEngine(), "sync"))

    assert calls == ["sync"]


def test_step_swallows_failures(monkeypatch):
    async def _boom(session, limit):
        raise RuntimeError("PG 连接断了")

    monkeypatch.setitem(sys.modules, "tools.t66y_images_enqueue",
                        types.SimpleNamespace(enqueue_items=_boom, sync_s3_map=_boom))

    # 不抛异常即通过：备份循环不能因为 t66y 接入失败而停摆
    asyncio.run(boot_tasks.t66y_s3_step(FakeEngine(), "enqueue"))


def test_step_skips_unknown_phase():
    asyncio.run(boot_tasks.t66y_s3_step(FakeEngine(), "bogus"))


def test_backup_loop_wires_enqueue_upload_sync(monkeypatch):
    """整条循环：enqueue → enqueue_missing → run_backup_batch → sync。"""
    seq = []

    async def fake_step(engine, phase):
        seq.append(phase)

    monkeypatch.setattr(boot_tasks, "t66y_s3_step", fake_step)

    captured = {}
    monkeypatch.setattr(boot_tasks.asyncio, "create_task",
                        lambda coro: captured.setdefault("coro", coro))

    async def _ok(*args, **kwargs):
        return 0

    monkeypatch.setitem(sys.modules, "tools.media_backup",
                        types.SimpleNamespace(ensure_seed_config=_ok,
                                              enqueue_missing=_ok,
                                              run_backup_batch=_ok,
                                              retry_orphaned_purges=_ok))
    monkeypatch.setitem(sys.modules, "config.db_config",
                        types.SimpleNamespace(resolve_config_db_type=lambda: "postgres"))
    monkeypatch.setitem(sys.modules, "database.db_session",
                        types.SimpleNamespace(get_async_engine=lambda db_type: FakeEngine()))

    async def _stop(_seconds):
        raise _StopLoop

    monkeypatch.setattr(boot_tasks.asyncio, "sleep", _stop)

    boot_tasks.start_s3_backup()
    with pytest.raises(_StopLoop):
        asyncio.run(captured["coro"])

    assert seq == ["enqueue", "sync"]
