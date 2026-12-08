# -*- coding: utf-8 -*-
"""定时拉取任务 API。"""

from typing import Any, Dict, List

from fastapi import APIRouter, Body, HTTPException

from ..schemas.scheduler import (ScheduledTaskCreate, ScheduledTaskOut,
                                 ScheduledTaskRunOut, ScheduledTaskUpdate,
                                 SchedulerStatusOut)
from ..services.task_scheduler import task_scheduler

router = APIRouter(prefix="/scheduler", tags=["scheduler"])


def _normalize_options(opts: Dict[str, Any]) -> Dict[str, Any]:
    """options 归一化：枚举转字符串，账号维度字段原样透传。"""
    behaviors = opts.get("behaviors") or ["likes", "collects"]
    behaviors = [str(b) for b in behaviors if str(b) in ("likes", "collects")]
    if not behaviors:
        behaviors = ["likes", "collects"]
    normalized = {
        "login_type": getattr(opts.get("login_type"), "value", opts.get("login_type")),
        "enable_comments": bool(opts.get("enable_comments", True)),
        "enable_sub_comments": bool(opts.get("enable_sub_comments", False)),
        "enable_media": bool(opts.get("enable_media", False)),
        "enable_video": bool(opts.get("enable_video", False)),
        "save_option": getattr(opts.get("save_option"), "value", opts.get("save_option")),
        "headless": bool(opts.get("headless", True)),
        "cookies": opts.get("cookies") or "",
        "max_comments_count": opts.get("max_comments_count"),
        "behaviors": behaviors,
        "account_id": opts.get("account_id"),
        "account_name": opts.get("account_name"),
        # 抓取上限必须显式保留。原先这里是固定白名单，max_notes 不在其中 ——
        # 用户在「本次抓取上限」里填了 100 也会被静默丢弃，任务跑起来永远
        # 按配置默认走，于是「设了 100 却只更新 20 篇」（2026-10-29 修）。
        # build_crawler_env 用它同时驱动新帖额度与评论补抓预算，别删。
        "max_notes": opts.get("max_notes"),
        # 抓取模式：顶层 task.mode 列才是主来源，这里仅兼容存进 options 的情况
        "mode": opts.get("mode"),
    }
    # 未知键原样透传。这里是「schema → 归一化 → 落库」的第三道白名单，
    # 任何一层把字段吞掉，表现都是「前端填了/勾了，保存后毫无变化」，
    # 而且完全静默、没有任何报错。宁可多存一个用不上的键，也别再丢字段。
    for k, v in opts.items():
        normalized.setdefault(k, v)
    return normalized


@router.get("/status", response_model=SchedulerStatusOut)
async def get_status():
    """调度器运行状态（是否启动、任务数、并发上限等）。"""
    return await task_scheduler.get_status()


@router.get("/dimensions")
async def list_dimensions(platform: str = "xhs"):
    """任务维度元信息 + 账号维度的可选扫码登录账号。

    前端「新建任务」面板用它一次性拿到：三个维度的定义、账号池里
    可用于「登录用户」维度的账号列表（可能同时扫码登录多个）。
    """
    from account import AccountPool

    accounts: List[Dict[str, Any]] = []
    try:
        pool = AccountPool()
        rows = await pool.list_accounts(platform)
        accounts = [
            {
                "id": r["id"],
                "account_name": r.get("account_name") or f"账号{r['id']}",
                "status": r.get("status"),
                "health_score": r.get("health_score"),
                "has_cookie": r.get("has_cookie"),
            }
            for r in rows if r.get("has_cookie")
        ]
    except Exception:
        accounts = []

    return {
        "dimensions": [
            {"key": "author", "task_type": "profile",
             "target_kind": "profile_url"},
            {"key": "note", "task_type": "note",
             "target_kind": "note_url"},
            {"key": "account", "task_type": "account",
             "target_kind": "account_id",
             "behaviors": ["likes", "collects"]},
            # 草榴社區：按板块（fid）抓取。target 是逗号分隔的板块 fid 列表，
            # 走独立的 CDP 浏览器链路（tools/t66y_cdp_cli），不走 main.py 平台框架。
            {"key": "board", "task_type": "board",
             "target_kind": "board_fids",
             "platforms": ["t66y"]},
        ],
        "accounts": accounts,
    }


@router.get("/tasks", response_model=List[ScheduledTaskOut])
async def list_tasks():
    """定时任务列表。"""
    return await task_scheduler.list_tasks()


@router.post("/tasks", response_model=ScheduledTaskOut)
async def create_task(payload: ScheduledTaskCreate):
    """创建定时任务。"""
    data = payload.model_dump()
    # options 里的枚举转成字符串，落库前统一形态
    data["options"] = _normalize_options(data.get("options") or {})
    data["platform"] = payload.platform.value
    try:
        return await task_scheduler.create_task(data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    except RuntimeError as e:
        raise HTTPException(status_code=503, detail=str(e))


@router.get("/tasks/{task_id}", response_model=ScheduledTaskOut)
async def get_task(task_id: int):
    task = await task_scheduler.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.put("/tasks/{task_id}", response_model=ScheduledTaskOut)
async def update_task(task_id: int, payload: ScheduledTaskUpdate):
    data = {k: v for k, v in payload.model_dump(exclude_unset=True).items()}
    if "options" in data and isinstance(data["options"], dict):
        data["options"] = _normalize_options(data["options"])
    try:
        task = await task_scheduler.update_task(task_id, data)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.delete("/tasks/{task_id}")
async def delete_task(task_id: int):
    ok = await task_scheduler.delete_task(task_id)
    if not ok:
        raise HTTPException(status_code=404, detail="任务不存在")
    return {"status": "ok", "deleted": task_id}


@router.post("/tasks/{task_id}/toggle", response_model=ScheduledTaskOut)
async def toggle_task(task_id: int, payload: Dict[str, Any] = Body(default={})):
    """启用 / 停用任务。body: {"enabled": true|false}"""
    enabled = payload.get("enabled", True)
    if not isinstance(enabled, bool):
        raise HTTPException(status_code=400, detail="enabled 必须是布尔值")
    task = await task_scheduler.set_enabled(task_id, enabled)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    return task


@router.post("/tasks/{task_id}/run")
async def run_task(task_id: int):
    """立即手动执行一次（不影响调度周期）。

    注：原 `force`（忽略风控冷却）参数已随冷却闸口移除（2026-11-02）。
    平台限流改由单轮请求预算护栏在撞 461 之前主动停手，正常调度不再被
    「冷却期内禁止发起」拦截，手动运行即立即开跑。
    """
    task = await task_scheduler.get_task(task_id)
    if task is None:
        raise HTTPException(status_code=404, detail="任务不存在")
    result = await task_scheduler.trigger(task_id)
    return result


@router.post("/stop")
async def stop_current_run():
    """停止当前正在执行的抓取（定时任务页的「停止抓取」按钮）。

    与 `/crawler/stop` 是同一套逻辑：定时任务实际跑在独立 worker 进程里，
    本接口只负责投递停止信号，真正的终止由 worker 侧完成（约 1~2 秒）。
    """
    from ..services.crawl_control import stop_current_crawl

    return await stop_current_crawl(reason="用户在定时任务页手动停止")


@router.get("/tasks/{task_id}/runs", response_model=List[ScheduledTaskRunOut])
async def list_task_runs(task_id: int, limit: int = 50,
                         include_details: bool = False):
    """某个任务的执行记录。"""
    return await task_scheduler.list_runs(task_id=task_id, limit=limit,
                                          include_details=include_details)


@router.get("/runs", response_model=List[ScheduledTaskRunOut])
async def list_all_runs(limit: int = 100, include_details: bool = False):
    """最近的执行记录（跨任务）。

    默认不返回 stats_json / log_tail：列表页用不到，而且是整页里最大的字段。
    要明细就 GET /scheduler/runs/{run_id}（或传 include_details=true）。
    """
    return await task_scheduler.list_runs(limit=limit,
                                          include_details=include_details)


@router.get("/runs/{run_id}", response_model=ScheduledTaskRunOut)
async def get_run(run_id: int):
    """单条执行记录（含 stats_json 明细与 log_tail）。"""
    data = await task_scheduler.get_run(run_id)
    if not data:
        raise HTTPException(status_code=404, detail="运行记录不存在")
    return data
