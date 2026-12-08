# -*- coding: utf-8 -*-
"""t66y 抓取按钮 → 定时任务委托。

钉住 2026-12-05 的两个症状：
  1. 按钮自己 spawn 子进程 → 日志只写独立文件，控制台/任务日志都看不到；
  2. 状态只存在 API 进程内存 → 进程换了/重启后按钮永远 loading。
现在 POST /t66y/cdp/crawl 必须委托 task_scheduler，状态读 scheduled_task_run。
"""
import asyncio
from types import SimpleNamespace

import pytest
from fastapi import HTTPException


class FakeScheduler:
    def __init__(self, tasks=None, runs=None, enqueue=None):
        self._tasks = tasks or []
        self._runs = runs or []
        self.calls = []
        self._enqueue = enqueue or {"status": "queued", "run_id": 42,
                                    "message": "已提交给抓取执行器"}

    async def list_tasks(self):
        return list(self._tasks)

    async def list_runs(self, task_id=None, limit=50, include_details=False):
        return list(self._runs)

    async def enqueue_run(self, task_id, trigger="manual"):
        self.calls.append((task_id, trigger))
        return dict(self._enqueue)


def _install(monkeypatch, fake):
    import api.services.task_scheduler as scheduler_module

    monkeypatch.setattr(scheduler_module, "task_scheduler", fake, raising=False)


def _t66y_task(**kw):
    base = {"id": 7, "platform": "t66y", "task_type": "board",
            "name": "草榴-板块", "enabled": True}
    base.update(kw)
    return base


def test_start_crawl_delegates_to_scheduler(monkeypatch):
    from api.routers import t66y_cdp

    fake = FakeScheduler(tasks=[_t66y_task()])
    _install(monkeypatch, fake)

    result = asyncio.run(t66y_cdp.start_crawl())

    assert fake.calls == [(7, "manual")]
    assert result["status"] == "queued" and result["run_id"] == 42
    assert result["task_id"] == 7


def test_start_crawl_prefers_enabled_board_task(monkeypatch):
    from api.routers import t66y_cdp

    fake = FakeScheduler(tasks=[
        _t66y_task(id=9, task_type="note", enabled=True),
        _t66y_task(id=8, task_type="board", enabled=False),
        _t66y_task(id=10, task_type="board", enabled=True),
    ])
    _install(monkeypatch, fake)

    asyncio.run(t66y_cdp.start_crawl())
    assert fake.calls == [(10, "manual")]


def test_start_crawl_without_task_returns_400(monkeypatch):
    from api.routers import t66y_cdp

    _install(monkeypatch, FakeScheduler(tasks=[]))

    with pytest.raises(HTTPException) as exc:
        asyncio.run(t66y_cdp.start_crawl())
    assert exc.value.status_code == 400
    assert "定时任务" in exc.value.detail


def test_status_maps_run_state(monkeypatch):
    from api.routers import t66y_cdp

    fake = FakeScheduler(tasks=[_t66y_task()], runs=[{
        "id": 99, "task_id": 7, "status": "running",
        "started_at": "2026-12-05T09:00:00", "finished_at": None,
        "duration_ms": None, "error_message": None,
    }])
    _install(monkeypatch, fake)

    status = asyncio.run(t66y_cdp.crawl_status())
    assert status["running"] is True and status["run_id"] == 99
    assert status["status"] == "running"


def test_status_idle_after_finish(monkeypatch):
    from api.routers import t66y_cdp

    fake = FakeScheduler(tasks=[_t66y_task()], runs=[{
        "id": 99, "task_id": 7, "status": "failed",
        "started_at": "2026-12-05T09:00:00", "finished_at": "2026-12-05T09:01:00",
        "duration_ms": 60000, "error_message": "子进程退出码 1",
    }])
    _install(monkeypatch, fake)

    status = asyncio.run(t66y_cdp.crawl_status())
    assert status["running"] is False
    assert status["error"] == "子进程退出码 1"


def test_log_filters_current_task(monkeypatch, tmp_path):
    from api.routers import t66y_cdp

    live = tmp_path / "scheduler_live.jsonl"
    live.write_text(
        '{"msg":"[定时任务#6] 别的任务"}\n'
        '{"msg":"[定时任务#7] 启动抓取"}\n'
        '{"msg":"[定时任务#7] 抓到 3 条"}\n', encoding="utf-8")
    monkeypatch.setattr(t66y_cdp, "LOG_DIR", tmp_path)
    _install(monkeypatch, FakeScheduler(tasks=[_t66y_task()]))

    result = asyncio.run(t66y_cdp.crawl_log(limit=10))
    assert len(result["lines"]) == 2
    assert all("#7" in line for line in result["lines"])
