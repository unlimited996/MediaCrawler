# -*- coding: utf-8 -*-
"""定时拉取任务调度器。

设计要点：
- 纯 asyncio 实现，不引入 APScheduler 等新依赖（保持 Docker 构建稳定）；
  调度粒度由 SCHEDULER_TICK_SEC（默认 15s）控制，cron 精确到分钟。
- 两种调度方式：interval（秒）与 cron（5 段标准表达式，东八区）。
- 两类任务粒度：profile（按用户主页全量/增量刷新）、note（按帖子地址更新单帖）。
- 幂等保证：每个任务一把运行锁（重叠触发直接跳过）+ 抓取通道等待
  （手动抓取占用时排队，超时记 skipped，绝不并发抢同一个浏览器配置）。
- 异常隔离：tick / 单次执行 / DB 读写全部 try 包裹，任何异常只记进
  运行记录，不会杀死调度循环，也不影响手动抓取主流程。
- 任务与执行记录持久化在 v2 库（scheduled_task / scheduled_task_run），
  服务重启后自动恢复调度。
"""

import asyncio
import hashlib
import random
import time
import uuid
from contextlib import asynccontextmanager
from datetime import datetime, timedelta, timezone
from typing import Any, Callable, Dict, List, Optional

import config
from config.runtime_config import runtime_config
from sqlalchemy import or_, select, update

from database.models_v2 import ScheduledTask, ScheduledTaskRun
from tools import anti_risk
from tools.cst import cst_now, to_cst, utc_now
from tools.v2_sync import get_content_index  # noqa: F401  （复用同库会话约定）


def _active_window() -> tuple:
    """任务允许执行的本地时间窗口 [START, END)。"""
    start = int(getattr(config, "SCHEDULER_ACTIVE_HOUR_START", 6) or 0)
    end = int(getattr(config, "SCHEDULER_ACTIVE_HOUR_END", 24) or 24)
    if end > 24:
        end = 24
    if end <= start:  # 配置非法时退回全天
        return (0, 24)
    return (start, end)


def _in_active_window(now: Optional[datetime] = None) -> bool:
    """当前本地时间是否落在执行窗口内（默认 6-24 点）。"""
    now = now or cst_now()
    start, end = _active_window()
    if (start, end) == (0, 24):
        return True
    return start <= now.hour < end


def _next_window_open(now: Optional[datetime] = None) -> datetime:
    """下一个开窗时刻（本地时间，aware）。已在窗口内则返回当前时间。"""
    now = now or cst_now()
    start, end = _active_window()
    if (start, end) == (0, 24) or start <= now.hour < end:
        return now
    candidate = now.replace(hour=start, minute=0, second=0, microsecond=0)
    if now.hour >= end:
        candidate = candidate + timedelta(days=1)
    return candidate

# cron 名称映射
_MONTH_NAMES = {
    "jan": 1, "feb": 2, "mar": 3, "apr": 4, "may": 5, "jun": 6,
    "jul": 7, "aug": 8, "sep": 9, "oct": 10, "nov": 11, "dec": 12,
}
_DOW_NAMES = {
    "sun": 0, "mon": 1, "tue": 2, "wed": 3, "thu": 4, "fri": 5, "sat": 6,
}


class CronError(ValueError):
    """cron 表达式非法。"""


class CronSpec:
    """解析后的 5 段 cron。

    段：minute(0-59) hour(0-23) day-of-month(1-31) month(1-12) day-of-week(0-7, 0/7=周日)
    支持：* 、a 、a-b 、*/n 、a-b/n 、逗号列表、月份/星期英文名。
    day-of-month 与 day-of-week 同时受限时按 crontab 标准取「或」。
    """

    __slots__ = ("minutes", "hours", "days", "months", "dows",
                 "dom_restricted", "dow_restricted", "raw")

    def __init__(self, raw: str):
        self.raw = raw
        parts = raw.split()
        if len(parts) != 5:
            raise CronError(f"cron 需要 5 段（分 时 日 月 周），收到 {len(parts)} 段")
        self.minutes = self._parse_field(parts[0], 0, 59, None)
        self.hours = self._parse_field(parts[1], 0, 23, None)
        self.days = self._parse_field(parts[2], 1, 31, None)
        self.months = self._parse_field(parts[3], 1, 12, _MONTH_NAMES)
        dows = self._parse_field(parts[4], 0, 7, _DOW_NAMES)
        # 0 和 7 都表示周日，统一成 0
        if 7 in dows:
            dows = (dows - {7}) | {0}
        self.dows = dows
        self.dom_restricted = parts[2] != "*"
        self.dow_restricted = parts[4] != "*"

    @staticmethod
    def _parse_field(spec: str, lo: int, hi: int,
                     names: Optional[Dict[str, int]]) -> set:
        out: set = set()
        for part in spec.split(","):
            part = part.strip().lower()
            if not part:
                raise CronError(f"cron 段为空: '{spec}'")
            step = 1
            if "/" in part:
                part, step_s = part.split("/", 1)
                try:
                    step = int(step_s)
                except ValueError:
                    raise CronError(f"cron 步长非法: '{part}/{step_s}'")
                if step < 1:
                    raise CronError(f"cron 步长必须 >= 1: '{step_s}'")
            if part in ("*", ""):
                start, end = lo, hi
            elif "-" in part:
                a, b = part.split("-", 1)
                start, end = CronSpec._to_int(a, lo, hi, names), CronSpec._to_int(b, lo, hi, names)
            else:
                v = CronSpec._to_int(part, lo, hi, names)
                start, end = v, (hi if "/" in spec and step > 1 else v)
                # `5/10` 这类写法表示从 5 开始每 10
                if step > 1:
                    end = hi
            if start > end:
                raise CronError(f"cron 区间起点大于终点: '{part}'")
            out.update(range(start, end + 1, step))
        if not out:
            raise CronError(f"cron 段无有效值: '{spec}'")
        return out

    @staticmethod
    def _to_int(token: str, lo: int, hi: int,
                names: Optional[Dict[str, int]]) -> int:
        token = token.strip().lower()
        if names and token in names:
            v = names[token]
        else:
            try:
                v = int(token)
            except ValueError:
                raise CronError(f"cron 值非法: '{token}'")
        if v < lo or v > hi:
            raise CronError(f"cron 值越界 [{lo},{hi}]: '{token}'")
        return v

    def _day_match(self, dt: datetime) -> bool:
        dom_ok = dt.day in self.days
        # python weekday: Monday=0..Sunday=6 → cron: Sunday=0..Saturday=6
        dow = (dt.weekday() + 1) % 7
        dow_ok = dow in self.dows
        if self.dom_restricted and self.dow_restricted:
            return dom_ok or dow_ok
        return dom_ok and dow_ok

    def next_after(self, after: datetime) -> Optional[datetime]:
        """after 之后的下一次触发时间（东八区，分钟精度）。"""
        t = to_cst(after).replace(second=0, microsecond=0) + timedelta(minutes=1)
        for _ in range(200000):  # 约 138 天的分钟数，足够覆盖任何合法表达式
            if t.month not in self.months:
                # 跳到下个月 1 号 00:00
                year, month = (t.year + 1, 1) if t.month == 12 else (t.year, t.month + 1)
                t = t.replace(year=year, month=month, day=1, hour=0, minute=0)
                continue
            if not self._day_match(t):
                t = (t + timedelta(days=1)).replace(hour=0, minute=0)
                continue
            if t.hour not in self.hours:
                t = (t + timedelta(hours=1)).replace(minute=0)
                continue
            if t.minute not in self.minutes:
                t = t + timedelta(minutes=1)
                continue
            return t
        return None


def parse_cron(expr: str) -> CronSpec:
    return CronSpec((expr or "").strip())


# ---------------------------------------------------------------------------
# 目标失效检测
#
# 关注类任务（关注此贴 / 关注此人）盯的是「同一个对象」，一旦对象本身没了
# （帖子被删、作者注销、内容转私密无权限），每天再拉也只是重复失败。
# 命中这些特征就自动停用任务，并把原因写进 options，前端据此关掉开关并提示。
# ---------------------------------------------------------------------------

#: (匹配串, 给用户的停任务原因)
FATAL_TARGET_PATTERNS = (
    ("帖子不存在", "帖子不存在"),
    ("笔记不存在", "笔记不存在"),
    ("作品不存在", "作品不存在"),
    ("内容不存在", "内容不存在"),
    ("文章不存在", "文章不存在"),
    ("视频不存在", "视频不存在"),
    ("动态不存在", "动态不存在"),
    ("用户不存在", "用户不存在"),
    ("主页不存在", "主页不存在"),
    ("页面不存在", "页面不存在"),
    ("已被删除", "内容已被删除"),
    ("已被作者删除", "内容已被作者删除"),
    ("内容已失效", "内容已失效"),
    ("笔记已失效", "笔记已失效"),
    ("链接已失效", "链接已失效"),
    ("无权限访问", "无权限访问"),
    ("没有权限", "没有权限访问"),
    ("权限不足", "权限不足"),
    ("无权查看", "无权查看"),
    ("私密", "内容已设为私密"),
    ("仅粉丝可见", "内容仅粉丝可见"),
    ("note not found", "帖子不存在"),
    ("content not found", "内容不存在"),
    ("user not found", "用户不存在"),
)


def detect_fatal_target_error(*texts: Any) -> Optional[str]:
    """从错误信息 / 日志尾部判断是否「目标没了」。命中返回原因，否则 None。

    只看 Chinese/英文的确定性表述，避免把网络抖动、超时、登录失效误判成
    目标消失（后者重试还有救，前者重试纯属浪费）。
    """
    blob = " \n ".join(str(t or "") for t in texts)
    if not blob.strip():
        return None
    low = blob.lower()
    for pattern, reason in FATAL_TARGET_PATTERNS:
        if pattern.lower() in low:
            return reason
    return None


# ---------------------------------------------------------------------------
# 任务维度
#
# 定时任务按「关注对象」分三个维度，前端按维度筛选、分维度创建：
#   author  —— 关注的用户（盯作者主页，task_type=profile）
#   note    —— 关注的帖子（盯单帖更新，task_type=note）
#   account —— 扫码登录用户（盯其点赞/收藏的图文帖，task_type=account）
# 同一对象反复关注只复用同一条任务（task_code 锚点），不会堆积。
# ---------------------------------------------------------------------------

DIMENSION_BY_TASK_TYPE = {
    "profile": "author",
    "note": "note",
    "account": "account",
    # 草榴社區：按板块抓取（target 是逗号分隔的板块 fid 列表）
    "board": "board",
}


@asynccontextmanager
async def _session():
    """调度器专用的 v2 库会话（与 tools/v2_sync 同一套 engine 缓存）。"""
    from config.db_config import resolve_config_db_type
    from database.db_session import get_async_engine
    from sqlalchemy.ext.asyncio import AsyncSession

    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        yield None
        return
    session = AsyncSession(engine, expire_on_commit=False)
    try:
        yield session
    except Exception:
        await session.rollback()
        raise
    finally:
        await session.close()


class _TaskState:
    """任务的内存态（运行锁 + 上次调度记录）。"""

    __slots__ = ("lock", "running")

    def __init__(self):
        self.lock = asyncio.Lock()
        self.running = False


class TaskScheduler:
    """定时拉取任务调度器（单例）。

    运行位置有两种（2026-11-04 拆分后）：
      * **worker 进程**（默认）：`runs_in_worker=True`，真正跑 tick + 抓取；
      * **API 进程**（兼容旧部署，`SCHEDULER_IN_API=1`）：原地跑。

    两种模式下 `trigger()` 行为不同：
      * 本进程在跑调度（started）→ 直接在进程内 create_task 执行；
      * 本进程只是 API（未 started）→ 往库里写一条 `queued` 运行记录，
        由 worker 的 tick 拾取执行。**API 重启不会打断抓取**，因为它根本
        没持有抓取。
    """

    def __init__(self):
        self._states: Dict[int, _TaskState] = {}
        self._sem: Optional[asyncio.Semaphore] = None
        #: 后台执行任务的强引用集合，防止 create_task 的结果被 GC 掉
        self._bg_tasks: set = set()
        self._loop_task: Optional[asyncio.Task] = None
        self._stopping = False
        self.started = False
        #: 本实例是否运行在独立执行器（worker）进程里
        self.runs_in_worker = False
        #: 实时日志落点：worker 里指向 logs/scheduler_live.jsonl，
        #: 兼容模式（API 内跑）下为 None → 推 crawler_manager 内存控制台
        self.log_sink: Optional[Callable[[str, str], None]] = None
        self.last_tick_at: Optional[datetime] = None
        self.last_error = ""

    # ---------- 日志 ----------

    def _emit_log(self, message: str, level: str = "info") -> None:
        """把执行日志同时送到「文件桥」和（若在同进程）控制台缓冲。"""
        if self.log_sink is not None:
            try:
                self.log_sink(message, level)
            except Exception:
                pass
        try:
            from .crawler_manager import crawler_manager

            crawler_manager.push_external_log_sync(message, level)
        except Exception:
            pass


    # ---------- 生命周期 ----------

    async def start(self) -> bool:
        """启动调度器：建表 → 清理残留 → 加载任务 → 起循环。"""
        if self.started:
            return True
        if not await self._ensure_tables():
            self.last_error = "调度器元数据表不可用（数据库未配置）"
            return False
        self._sem = asyncio.Semaphore(max(1, int(config.SCHEDULER_MAX_CONCURRENCY)))
        await self._recover_stale_runs()
        await self.reload()
        self._stopping = False
        self._loop_task = asyncio.create_task(self._loop())
        self.started = True
        return True

    async def stop(self) -> None:
        self._stopping = True
        self.started = False
        if self._loop_task:
            self._loop_task.cancel()
            try:
                await self._loop_task
            except (asyncio.CancelledError, Exception):
                pass
            self._loop_task = None

    async def _ensure_tables(self) -> bool:
        try:
            from config.db_config import resolve_config_db_type
            from database.db_session import get_async_engine

            engine = get_async_engine(resolve_config_db_type())
            if engine is None:
                return False
            async with engine.begin() as conn:
                await conn.run_sync(ScheduledTask.__table__.create, checkfirst=True)
                await conn.run_sync(ScheduledTaskRun.__table__.create, checkfirst=True)
            return True
        except Exception as e:
            self.last_error = f"建表失败: {e}"
            return False

    async def _recover_stale_runs(self) -> None:
        """把上次进程残留的 running 记录标记为失败（服务重启过）。"""
        try:
            async with _session() as session:
                if session is None:
                    return
                await session.execute(
                    update(ScheduledTaskRun)
                    .where(ScheduledTaskRun.status == "running")
                    .values(status="failed",
                            error_message="服务重启，执行中断",
                            finished_at=utc_now())
                )
                await session.execute(
                    update(ScheduledTask).where(ScheduledTask.status == "running")
                    .values(status="idle")
                )
                await session.commit()
        except Exception as e:
            self.last_error = f"清理残留运行记录失败: {e}"

    async def reload(self) -> None:
        """从数据库重载任务（新建/改配置后调用）。"""
        try:
            async with _session() as session:
                if session is None:
                    return
                rows = (await session.execute(select(ScheduledTask))).scalars().all()
                for row in rows:
                    if row.id not in self._states:
                        self._states[row.id] = _TaskState()
                    # 到点时间兜底：没有 next_run_at 的立即补算，避免永不触发
                    if row.enabled and row.next_run_at is None:
                        row.next_run_at = self._compute_next(row)
                await session.commit()
        except Exception as e:
            self.last_error = f"加载任务失败: {e}"

    async def _pickup_queued(self, limit: int = 10) -> int:
        """拾取并执行 status='queued' 的运行记录（API 手动触发写入）。

        为什么用库而不是进程内队列：API 与执行器是两个进程，进程内队列在
        任一方重启后都会丢；落库则天然具备「重启后继续」的语义。
        """
        # WebUI「原版登录页」会话进行中时暂停拾取：登录会话和抓取任务共用
        # 同一个 browser_data/<platform>_user_data_dir，两个 Chromium 同时打开
        # 会锁死甚至损坏 profile。记录保持 queued，会话结束下一轮 tick 自动执行。
        # 静默返回（每 15s 一次 tick，写日志会刷屏）。
        try:
            from pathlib import Path
            import time as _time

            flag = (Path(__file__).resolve().parents[2]
                    / "logs" / ".login_session_active")
            if flag.exists():
                if _time.time() - flag.stat().st_mtime > 20 * 60:
                    flag.unlink(missing_ok=True)   # 异常退出留下的陈旧标记
                else:
                    return 0
        except Exception:
            pass

        picked: List[tuple] = []
        try:
            async with _session() as session:
                if session is None:
                    return 0
                rows = (await session.execute(
                    select(ScheduledTaskRun)
                    .where(ScheduledTaskRun.status == "queued")
                    .order_by(ScheduledTaskRun.id)
                    .limit(max(1, int(limit)))
                )).scalars().all()
                for r in rows:
                    state = self._states.get(r.task_id)
                    if state is None:
                        state = _TaskState()
                        self._states[r.task_id] = state
                    # 同一任务上一次还没跑完 → 本轮先不动它（这条继续留在 queued）
                    if state.running or state.lock.locked():
                        continue
                    picked.append((r.id, r.task_id, r.trigger_type or "manual"))
        except Exception as e:
            self.last_error = f"查询排队任务失败: {e}"
            return 0

        for run_id, task_id, trigger in picked:
            self._emit_log(
                f"[定时任务#{task_id}] 拾取到排队中的手动触发（run#{run_id}），开始执行")
            task = asyncio.create_task(
                self._execute(task_id, trigger=trigger, run_id=run_id))
            self._bg_tasks.add(task)
            task.add_done_callback(self._bg_tasks.discard)
        return len(picked)

    async def _loop(self) -> None:
        tick = max(1, int(config.SCHEDULER_TICK_SEC))
        last_cfg_sync = 0.0
        while not self._stopping:
            # 每 60 秒把库里的配置同步一次：worker 是长驻进程，改配置页
            # （调度节奏/并发/活跃时段/风控冷却…）不重启容器也能生效。
            # runtime_config.load 会把值回写到 config 模块属性，
            # 所以下面重新读 SCHEDULER_TICK_SEC 就能拿到新节奏。
            now_mono = time.monotonic()
            if now_mono - last_cfg_sync >= 60:
                last_cfg_sync = now_mono
                try:
                    await runtime_config.refresh()
                    tick = max(1, int(config.SCHEDULER_TICK_SEC))
                except Exception as e:
                    # 刷新失败就沿用旧值，绝不让调度循环挂掉
                    self.last_error = f"配置刷新失败（沿用旧值）: {e}"
            try:
                await self._tick()
            except asyncio.CancelledError:
                raise
            except Exception as e:
                # 调度循环本身绝不允许死
                self.last_error = f"tick 异常: {e}"
            await asyncio.sleep(tick)

    async def _tick(self) -> None:
        self.last_tick_at = cst_now()
        # 手动触发排队（API 进程写进来的 queued 记录）优先拾取：
        # 这是「接口与抓取分离」后的主通道 —— API 重启不影响这里，
        # 因为排队信息在库里，执行器一重启就能接着捞。
        try:
            await self._pickup_queued()
        except Exception as e:
            self.last_error = f"拾取排队任务失败: {e}"
        try:
            async with _session() as session:
                if session is None:
                    return
                rows = (await session.execute(
                    select(ScheduledTask).where(ScheduledTask.enabled.is_(True))
                )).scalars().all()
                due = [r for r in rows
                       if r.next_run_at is not None
                       and to_cst(r.next_run_at) <= self.last_tick_at]

                # 反风控：只允许在窗口内执行（默认 6-24 点）。
                # 窗口外到点的任务推迟到下次开窗（并叠加随机分散，避免齐步走），
                # 到点时刻本身不丢失，开窗后照常触发。
                if not _in_active_window(self.last_tick_at) and due:
                    spread = int(getattr(config, "SCHEDULER_WINDOW_SPREAD_SEC", 300) or 0)
                    open_at = _next_window_open(self.last_tick_at)
                    for r in due:
                        r.next_run_at = (open_at + timedelta(
                            seconds=random.randint(0, max(0, spread))
                        )).astimezone(timezone.utc)
                    await session.commit()
                    self.last_error = None
                    from tools import utils as _utils

                    _utils.logger.info(
                        f"[scheduler] 非执行窗口（{_active_window()[0]}-"
                        f"{_active_window()[1]} 点），{len(due)} 个到点任务"
                        f"已推迟到 {open_at:%H:%M} 之后")
                    return
        except Exception as e:
            self.last_error = f"tick 查询失败: {e}"
            return

        for row in due:
            state = self._states.get(row.id)
            if state is None or state.running or state.lock.locked():
                continue  # 上次还没跑完 → 跳过本轮（幂等，不重叠）
            asyncio.create_task(self._execute(row.id, trigger="schedule"))

    # ---------- 调度计算 ----------

    @staticmethod
    def _compute_next(task: ScheduledTask) -> Optional[datetime]:
        """算下一次触发时间（UTC aware，写库用）。"""
        now = cst_now()
        if (task.schedule_type or "interval") == "cron":
            try:
                spec = parse_cron(task.cron_expr or "")
            except CronError:
                return None
            nxt = spec.next_after(now)
            return nxt.astimezone(timezone.utc) if nxt else None
        interval = int(task.interval_sec or 0)
        if interval <= 0:
            return None
        base = to_cst(task.last_run_at) if task.last_run_at else now
        if base < now:
            base = now
        return (base + timedelta(seconds=interval)).astimezone(timezone.utc)

    # ---------- 任务 CRUD ----------

    async def create_task(self, data: Dict[str, Any]) -> Dict[str, Any]:
        """创建定时任务。data 已通过 schema 校验。

        task_code 可外部指定：关注类任务用它做业务锚点（`watch-note-12`），
        保证同一个对象的关注任务幂等，不会重复建。
        """
        task_code = (data.get("task_code") or "").strip() or f"sched-{uuid.uuid4().hex[:12]}"
        async with _session() as session:
            if session is None:
                raise RuntimeError("数据库不可用，无法创建定时任务")
            row = ScheduledTask(
                task_code=task_code,
                name=data["name"],
                platform=data["platform"],
                task_type=data["task_type"],
                target=data["target"],
                mode=data.get("mode", "incremental"),
                schedule_type=data.get("schedule_type", "interval"),
                interval_sec=data.get("interval_sec"),
                cron_expr=(data.get("cron_expr") or "").strip() or None,
                max_concurrency=int(data.get("max_concurrency", 1)),
                timeout_sec=int(data.get("timeout_sec", 1800)),
                retry_count=int(data.get("retry_count", 1)),
                retry_delay_sec=int(data.get("retry_delay_sec", 60)),
                rate_interval_sec=int(data.get("rate_interval_sec", 3)),
                options_json=data.get("options") or {},
                enabled=bool(data.get("enabled", True)),
            )
            session.add(row)
            await session.flush()
            row.next_run_at = self._compute_next(row)
            await session.commit()
            out = self._task_dict(row)
        self._states.setdefault(out["id"], _TaskState())
        return out

    async def update_task(self, task_id: int,
                          data: Dict[str, Any]) -> Optional[Dict[str, Any]]:
        async with _session() as session:
            if session is None:
                raise RuntimeError("数据库不可用")
            row = await session.get(ScheduledTask, task_id)
            if row is None:
                return None
            for key in ("name", "platform", "task_type", "target", "mode",
                        "schedule_type", "interval_sec", "cron_expr",
                        "max_concurrency", "timeout_sec", "retry_count",
                        "retry_delay_sec", "rate_interval_sec", "enabled"):
                if key in data and data[key] is not None:
                    setattr(row, key, data[key])
            if "cron_expr" in data:
                row.cron_expr = (data.get("cron_expr") or "").strip() or None
            if "options" in data:
                row.options_json = data.get("options") or {}
            # 调度配置变了就重算下次触发，避免沿用旧周期
            # enabled 也算：重新启用时要立刻排下一次，停用则由 tick 跳过
            sched_keys = {"schedule_type", "interval_sec", "cron_expr", "enabled"}
            if sched_keys & set(data.keys()):
                row.next_run_at = self._compute_next(row)
            await session.commit()
            out = self._task_dict(row)
        self._states.setdefault(task_id, _TaskState())
        return out

    async def delete_task(self, task_id: int) -> bool:
        async with _session() as session:
            if session is None:
                raise RuntimeError("数据库不可用")
            row = await session.get(ScheduledTask, task_id)
            if row is None:
                return False
            await session.delete(row)
            await session.commit()
        self._states.pop(task_id, None)
        return True

    async def set_enabled(self, task_id: int,
                          enabled: bool) -> Optional[Dict[str, Any]]:
        async with _session() as session:
            if session is None:
                raise RuntimeError("数据库不可用")
            row = await session.get(ScheduledTask, task_id)
            if row is None:
                return None
            row.enabled = enabled
            row.next_run_at = self._compute_next(row)
            await session.commit()
            out = self._task_dict(row)
        return out

    async def list_tasks(self) -> List[Dict[str, Any]]:
        async with _session() as session:
            if session is None:
                return []
            rows = (await session.execute(
                select(ScheduledTask).order_by(ScheduledTask.id.desc())
            )).scalars().all()
            return [self._task_dict(r) for r in rows]

    async def get_task(self, task_id: int) -> Optional[Dict[str, Any]]:
        async with _session() as session:
            if session is None:
                return None
            row = await session.get(ScheduledTask, task_id)
            return self._task_dict(row) if row else None

    async def get_task_by_code(self, task_code: str) -> Optional[Dict[str, Any]]:
        """按业务编码查任务（关注类任务用固定 code 做幂等锚点）。"""
        async with _session() as session:
            if session is None:
                return None
            row = (await session.execute(
                select(ScheduledTask).where(ScheduledTask.task_code == task_code)
            )).scalar_one_or_none()
            return self._task_dict(row) if row else None

    async def list_runs(self, task_id: Optional[int] = None,
                        limit: int = 50,
                        include_details: bool = False) -> List[Dict[str, Any]]:
        """执行记录列表。

        默认**不带** stats_json / log_json（明细按 id 单独拉），
        这样 50 条记录的响应通常只有几十 KB，轮询不卡。
        """
        limit = max(1, min(int(limit or 50), 500))
        async with _session() as session:
            if session is None:
                return []
            stmt = select(ScheduledTaskRun)
            if task_id:
                stmt = stmt.where(ScheduledTaskRun.task_id == task_id)
            rows = (await session.execute(
                stmt.order_by(ScheduledTaskRun.id.desc()).limit(limit)
            )).scalars().all()
            return [self._run_dict(r, with_details=include_details) for r in rows]

    # ---------- 执行 ----------

    async def trigger(self, task_id: int) -> Dict[str, Any]:
        """手动触发一次（API 用）。**立即返回，不等执行结束**。

        一次抓取动辄几十分钟，若在这里同步 await 整轮执行，HTTP 请求会一直
        挂到前端 axios 超时（30s）断开 —— 于是弹「触发失败」，但任务其实
        还在后台跑得好好的，用户白白以为失败了（2026-10-29 修）。

        **2026-11-04 拆分后**：
          * 本进程没在跑调度（默认架构：API 只提供接口）→ 往库里写一条
            `status='queued'` 的运行记录，由 worker 的 tick 拾取执行。
            这样触发动作只是一次 DB 写入，API 重启完全不影响排队与执行。
          * 本进程在跑调度（兼容模式 `SCHEDULER_IN_API=1`）→ 进程内后台执行。
        """
        if not self.started:
            return await self.enqueue_run(task_id, trigger="manual")

        state = self._states.get(task_id)
        if state is None:
            state = _TaskState()
            self._states[task_id] = state
        if state.lock.locked():
            return {"status": "skipped", "reason": "already_running",
                    "message": "该任务正在执行中，已跳过本次触发（幂等保护）"}
        task = asyncio.create_task(
            self._execute(task_id, trigger="manual"))
        # 保留强引用：asyncio 不会自动持有，裸 create_task 可能被 GC
        self._bg_tasks.add(task)
        task.add_done_callback(self._bg_tasks.discard)
        return {"status": "started",
                "message": "已在后台开始执行，可在下方执行记录查看进度与结果"}

    async def enqueue_run(self, task_id: int,
                          trigger: str = "manual") -> Dict[str, Any]:
        """把一次执行请求写入库里排队，等 worker 拾取。

        跨进程语义：API 只负责写 `queued` 记录，抓取由独立执行器负责，
        所以重启 API 不会打断/丢失触发。
        """
        try:
            async with _session() as session:
                if session is None:
                    return {"status": "failed", "message": "数据库不可用"}
                row = await session.get(ScheduledTask, task_id)
                if row is None:
                    return {"status": "failed", "message": "任务不存在"}
                # 幂等：已有排队中/执行中的记录就忽略本次，避免狂点堆积
                existing = (await session.execute(
                    select(ScheduledTaskRun)
                    .where(ScheduledTaskRun.task_id == task_id,
                           ScheduledTaskRun.status.in_(("queued", "running")))
                    .order_by(ScheduledTaskRun.id.desc()).limit(1)
                )).scalars().first()
                if existing is not None:
                    return {
                        "status": "skipped", "reason": "already_queued",
                        "run_id": existing.id,
                        "message": "该任务已有排队中/执行中的记录，本次触发已忽略",
                    }
                run = ScheduledTaskRun(task_id=task_id, trigger_type=trigger,
                                       status="queued", attempt_count=0)
                session.add(run)
                await session.commit()
                rid = run.id
        except Exception as e:
            return {"status": "failed", "message": f"排队失败: {e}"}

        # 执行器若没在跑，这里顺手拉起来（不影响已有的抓取）
        try:
            from .worker_control import ensure_worker, worker_alive

            if not worker_alive():
                ensure_worker(auto_spawn=True)
        except Exception:
            pass

        return {
            "status": "queued",
            "run_id": rid,
            "message": "已提交给抓取执行器，稍后开始（进度见下方执行记录）",
        }

    async def _execute(self, task_id: int, trigger: str = "manual",
                       run_id: Optional[int] = None) -> Dict[str, Any]:
        """执行一次任务。

        run_id 不为空时表示「复用一条已存在的运行记录」（API 侧写入的
        `queued` 记录），执行器只把它置为 running 并往下跑，不再新建记录。
        """
        from .profile_crawler import execute_task

        state = self._states.get(task_id)
        if state is None:
            state = _TaskState()
            self._states[task_id] = state
        if state.lock.locked():
            # 幂等保护：同任务已在跑，把这条排队记录结掉，避免永远卡 queued
            if run_id is not None:
                await self._finish_run(
                    task_id, run_id,
                    {"status": "skipped", "new_count": 0, "updated_count": 0,
                     "skipped_count": 0, "attempts": 0,
                     "error": "该任务正在执行中，本次触发行已跳过"},
                    [], mark_task_error=False)
            return {"status": "skipped", "reason": "already_running",
                    "message": "该任务正在执行中，已跳过本次触发（幂等保护）"}

        async with state.lock:
            state.running = True
            run_id = run_id
            try:
                async with _session() as session:
                    if session is None:
                        return {"status": "failed", "message": "数据库不可用"}
                    row = await session.get(ScheduledTask, task_id)
                    if row is None:
                        return {"status": "failed", "message": "任务不存在"}
                    run = None
                    if run_id is not None:
                        run = await session.get(ScheduledTaskRun, run_id)
                    if run is None:
                        run = ScheduledTaskRun(
                            task_id=task_id,
                            trigger_type=trigger,
                            status="running",
                            attempt_count=1,
                        )
                        session.add(run)
                    else:
                        # 复用 API 写下的排队记录：现在真正开始跑
                        run.status = "running"
                        run.started_at = utc_now()
                        run.finished_at = None
                        run.error_message = None
                        run.attempt_count = max(1, int(run.attempt_count or 0))
                    row.status = "running"
                    await session.commit()
                    run_id = run.id
                    task_dict = self._task_dict(row)

                # 并发闸口：多个任务同时到点时按 SCHEDULER_MAX_CONCURRENCY 放行
                assert self._sem is not None
                async with self._sem:
                    # 登录态兜底：任务没存 cookie 就从账号池取。
                    # 账号维度（account）必须按 target（账号池 ID）精确取——
                    # 用户可能同时扫码登录多个账号，随便取一个会抓错人的
                    # 点赞/收藏列表。
                    opts = dict(task_dict.get("options") or {})
                    if not (opts.get("cookies") or "").strip():
                        if task_dict.get("task_type") == "account":
                            try:
                                from account import AccountPool

                                account_id = int(str(task_dict.get("target") or "").strip())
                                account = await AccountPool().get_account(account_id)
                                if account and account.get("cookie"):
                                    opts["cookies"] = account["cookie"]
                                    opts["login_type"] = "cookie"
                                    if account.get("account_name"):
                                        opts["account_name"] = account["account_name"]
                            except Exception:
                                pass
                    if not (opts.get("cookies") or "").strip():
                        try:
                            from .crawler_manager import crawler_manager
                            pool_cookie = await crawler_manager._get_pool_cookie(
                                task_dict["platform"])
                            if pool_cookie:
                                opts["cookies"] = pool_cookie
                                opts["login_type"] = "cookie"
                        except Exception:
                            pass
                    task_dict["options"] = opts

                    # 存储前置检查（与手动抓取一致）：数据库不可达直接失败，
                    # 不起子进程，避免刷一屏 traceback
                    storage_error = await self._check_storage(task_dict)
                    if storage_error:
                        raise RuntimeError(storage_error)

                    log_lines: List[str] = []

                    def _on_log(msg: str, level: str = "info") -> None:
                        log_lines.append(f"[{level}] {msg}")
                        if len(log_lines) > 200:
                            del log_lines[: len(log_lines) - 200]
                        # 执行日志同时进「文件桥」（worker 进程）与内存控制台
                        # （兼容模式），保证 WebUI 控制台手动抓取/定时任务同视图
                        self._emit_log(f"[定时任务#{task_id}] {msg}", level)

                    # 本轮开始标记：API 进程的日志桥据此把实时抓取/入库计数归零
                    # 并绑定 run_id（见 api/services/live_stats.py）。
                    _on_log(f"[MC_RUN_BEGIN] run_id={run_id} task_id={task_id}", "info")

                    # 结构化 run_start：把「抓什么/从哪来/落到哪」在本轮开始时就记全。
                    # 任务后续被改名或改目标，也能从 trace 还原当时的输入。
                    task_dict["run_id"] = run_id
                    task_dict["task_id"] = task_id
                    task_dict["trigger_type"] = trigger
                    try:
                        from tools import crawl_trace

                        opts = dict(task_dict.get("options") or {})
                        crawl_trace.event(
                            "run_start",
                            platform=str(task_dict.get("platform") or ""),
                            trigger=trigger,
                            task_name=str(task_dict.get("name") or "")[:64],
                            target=str(task_dict.get("target") or "")[:200],
                            task_type=str(task_dict.get("task_type") or ""),
                            crawler_type=str(task_dict.get("crawler_type")
                                             or task_dict.get("mode") or ""),
                            storage=str(opts.get("save_option") or ""),
                            login_type=str(opts.get("login_type") or ""),
                            data_dir=str(getattr(config, "SAVE_DATA_PATH", "") or "data"),
                            trace_file=crawl_trace.trace_file(),
                        )
                    except Exception:
                        pass

                    # 同平台 + 同登录态串行：前面还有任务没跑完就排队等。
                    # 明确不做的事：不 kill、不 cancel、不停掉正在运行的任务 ——
                    # 那个任务跑完释放执行权后，排队的才会开跑（2026-10-29）。
                    queue_key = self._queue_key(task_dict)

                    # 注：原「风控冷却闸口」已于 2026-11-02 移除；单轮请求数量
                    # 上限（详情/评论预算）也于 2026-11-03 移除。平台限流现由
                    # 「慢速随机间隔 + 撞 461 退避并断点续抓」承担，不再用硬冷却
                    # 或硬砍数量来拦截正常调度。
                    if await self._acquire_slot(queue_key, on_log=_on_log):
                        try:
                            # 反风控：任务真正发起前随机抖动 1-5s。
                            # 多个任务同时到点时错开起跑，固定节奏是风控识别特征
                            await anti_risk.jitter_sleep(
                                lo=float(getattr(config, "SCHEDULER_JITTER_MIN_SEC", 1) or 1),
                                hi=float(getattr(config, "SCHEDULER_JITTER_MAX_SEC", 5) or 5),
                                reason=f"任务「{task_dict.get('name') or task_id}」触发抖动")

                            result = await execute_task(
                                task_dict,
                                busy_wait_sec=int(config.SCHEDULER_BUSY_WAIT_SEC),
                                is_busy=self._channel_busy,
                                on_log=_on_log,
                            )
                        finally:
                            # 无论成功/失败/超时都要还执行权，否则排队的永远卡住
                            self._queue_lock(queue_key).release()
                    else:
                        # 排队超时：只放弃自己这一次，跑着的任务继续跑完
                        from .profile_crawler import CrawlExecutionResult

                        result = CrawlExecutionResult()
                        result.status = "skipped"
                        result.started_at = datetime.now()
                        result.finished_at = datetime.now()
                        result.error = "同账号任务排队超时，本次跳过（正在运行的任务未受影响）"
                        _on_log(result.error, "warning")

                summary = {
                    "status": result.status,
                    "new_count": result.new_count,
                    "updated_count": result.updated_count,
                    "skipped_count": result.skipped_count,
                    "attempts": result.attempts,
                    "error": result.error,
                    "run_id": run_id,
                    "duration_ms": result.duration_ms,
                    # 细粒度统计（新增/更新帖子 + 完整率前后），落进 run.stats_json
                    "stats": result.stats,
                }
                await self._finish_run(task_id, run_id, summary, result.log_tail or log_lines)
                return summary
            except Exception as e:
                # 执行器之外的异常（DB / 前置检查）也统一落成失败记录
                await self._finish_run(
                    task_id, run_id,
                    {"status": "failed", "new_count": 0, "updated_count": 0,
                     "skipped_count": 0, "attempts": 1, "error": str(e)[:500]},
                    [], mark_task_error=True)
                return {"status": "failed", "error": str(e)[:500], "run_id": run_id}
            finally:
                state.running = False

    async def _finish_run(self, task_id: int, run_id: Optional[int],
                          summary: Dict[str, Any], log_tail: List[str],
                          mark_task_error: bool = False) -> None:
        """收尾：写运行记录 + 任务状态 + 下次触发时间 + 历史裁剪。"""
        # 结构化 run_end：与子进程写的 http / client_summary 用 run_id 对齐，
        # 一句 jq 就能把「这轮发生了什么」拼出来（见 tools/crawl_trace.py）。
        try:
            from tools import crawl_trace

            crawl_trace.event(
                "run_end",
                run_id=run_id,
                task_id=task_id,
                status=summary.get("status", "failed"),
                duration_ms=summary.get("duration_ms"),
                new=summary.get("new_count"),
                updated=summary.get("updated_count"),
                skipped=summary.get("skipped_count"),
                attempts=summary.get("attempts"),
                error=crawl_trace.scrub_text(summary.get("error") or "", 300),
                trace_file=crawl_trace.trace_file(),
            )
        except Exception:
            pass
        try:
            async with _session() as session:
                if session is None:
                    return
                task = await session.get(ScheduledTask, task_id)
                if run_id is not None:
                    run = await session.get(ScheduledTaskRun, run_id)
                    if run is not None:
                        run.status = summary.get("status", "failed")
                        run.finished_at = utc_now()
                        run.duration_ms = summary.get("duration_ms")
                        run.new_count = int(summary.get("new_count") or 0)
                        run.updated_count = int(summary.get("updated_count") or 0)
                        run.skipped_count = int(summary.get("skipped_count") or 0)
                        run.attempt_count = int(summary.get("attempts") or 1)
                        run.error_message = (summary.get("error") or "")[:500] or None
                        run.log_json = (log_tail or [])[-200:]
                        # 本轮明细：新增/更新了哪些帖子、评论完整率前后对比。
                        # 老运行记录没有这一列，前端对空值做了兜底。
                        stats = summary.get("stats")
                        if stats:
                            run.stats_json = stats
                if task is not None:
                    task.last_run_at = utc_now()
                    task.last_status = summary.get("status", "failed")
                    task.last_error = (summary.get("error") or "")[:500] or None
                    task.run_count = int(task.run_count or 0) + 1
                    task.status = "error" if (mark_task_error or
                                              summary.get("status") == "failed") else "idle"

                    # 目标失效自动停用：仅对「单目标关注」类任务（关注此贴 note /
                    # 关注此人 profile）生效——它们盯的是同一个对象，对象没了再拉是
                    # 纯浪费。account 一次爬很多条目，单条被删/私密是常态，绝不可
                    # 因此停用整个备份任务（否则一次误判就把整任务关掉，且会把真实
                    # 错误覆盖成「私密」，与日志对不上）。
                    if summary.get("status") == "failed" and task.task_type in ("note", "profile"):
                        reason = detect_fatal_target_error(
                            summary.get("error") or "",
                            "\n".join(str(x) for x in (log_tail or [])))
                        if reason:
                            task.enabled = False
                            opts = dict(task.options_json or {})
                            opts["auto_stopped"] = True
                            opts["auto_stop_reason"] = reason
                            opts["auto_stopped_at"] = cst_now().isoformat()
                            task.options_json = opts
                            task.last_error = f"{reason}（已自动停止该定时任务）"
                            if run_id is not None and run is not None:
                                run.error_message = task.last_error

                    task.next_run_at = self._compute_next(task)
                await session.commit()
                await self._trim_runs(session, task_id)
                self._notify_library_service(task_id, run_id, summary)
        except Exception as e:
            self.last_error = f"写运行记录失败: {e}"

    @staticmethod
    def _notify_library_service(task_id: int, run_id: Optional[int],
                             summary: Dict[str, Any]) -> None:
        """把「一轮跑完」的事件推给内容库服务（跨服务调用，走 Nacos 发现）。

        设计成**旁路**：内容库没起、Nacos 没配，都只打一行日志，
        绝不影响抓取本身；放到线程里跑，避免阻塞事件循环。
        """
        async def _bg() -> None:
            try:
                from . import discovery

                await asyncio.to_thread(
                    discovery.notify_library_service, "run_finished", {
                        "task_id": task_id,
                        "run_id": run_id,
                        "status": summary.get("status"),
                        "new_count": int(summary.get("new_count") or 0),
                        "updated_count": int(summary.get("updated_count") or 0),
                        "error": (summary.get("error") or "")[:200],
                    })
            except Exception:
                pass

        try:
            asyncio.create_task(_bg())
        except Exception:
            pass

    async def _trim_runs(self, session, task_id: int) -> None:
        """每个任务只保留最近 SCHEDULER_RUN_HISTORY 条运行记录。"""
        try:
            keep = max(10, int(config.SCHEDULER_RUN_HISTORY))
            rows = (await session.execute(
                select(ScheduledTaskRun.id)
                .where(ScheduledTaskRun.task_id == task_id)
                .order_by(ScheduledTaskRun.id.desc())
                .offset(keep)
            )).scalars().all()
            for rid in rows:
                run = await session.get(ScheduledTaskRun, rid)
                if run is not None:
                    await session.delete(run)
            await session.commit()
        except Exception:
            pass

    @staticmethod
    def _channel_busy() -> bool:
        """抓取通道是否被别人占着（手抓 or 另一个进程的抓取）。

        拆分后执行器与 API 是两个进程，进程内的 `crawler_manager.is_running()`
        已经看不全了，所以再加一层跨进程标记（`logs/.crawl_channel.json`）：
        谁在真正抓取，谁就登记 pid；这里的 pid 是自己就忽略（自己不算占）。
        """
        try:
            from .crawler_manager import crawler_manager

            if crawler_manager.is_running():
                return True
        except Exception:
            pass
        try:
            from tools.proc_lock import read_channel

            info = read_channel()
            if info and int(info.get("pid") or 0) != os.getpid():
                return True
        except Exception:
            pass
        return False

    @staticmethod
    async def _check_storage(task: Dict[str, Any]) -> Optional[str]:
        try:
            from .crawler_manager import crawler_manager
            return await crawler_manager._check_storage_available(
                (task.get("options") or {}).get("save_option", "postgres"))
        except Exception:
            return None

    # ---------- 状态 ----------

    async def get_status(self) -> Dict[str, Any]:
        from .live_stats import snapshot as live_stats_snapshot

        # 本进程内存里的运行数只在 inline 兼容模式有效。拆分部署后调度跑在独立
        # worker 进程里，API 进程的 _states 恒为空 → running_tasks 永远返回 0，
        # 前端「执行中」徽章和「停止抓取」按钮就会拿不到真实状态。所以内存计数
        # 为 0 时再从 DB 读一次 running 记录（worker 每次开跑都会写库）。
        running = sum(1 for s in self._states.values() if s.running)
        queued = 0
        try:
            async with _session() as session:
                if session is None:
                    total = enabled = 0
                else:
                    from sqlalchemy import func
                    total = (await session.execute(
                        select(func.count()).select_from(ScheduledTask))).scalar() or 0
                    enabled = (await session.execute(
                        select(func.count()).select_from(ScheduledTask)
                        .where(ScheduledTask.enabled.is_(True)))).scalar() or 0
                    queued = (await session.execute(
                        select(func.count()).select_from(ScheduledTaskRun)
                        .where(ScheduledTaskRun.status == "queued"))).scalar() or 0
                    if not running:
                        running = int((await session.execute(
                            select(func.count()).select_from(ScheduledTaskRun)
                            .where(ScheduledTaskRun.status == "running"))).scalar() or 0)
        except Exception:
            total = enabled = 0

        # 执行器（worker）状态：本进程在跑调度时就是自己
        worker: Dict[str, Any] = {"alive": bool(self.started), "pid": None,
                                  "started_at": None}
        if not self.started:
            try:
                from .worker_control import worker_info

                worker = worker_info()
            except Exception:
                pass

        if self.runs_in_worker:
            mode = "worker"
        elif self.started:
            mode = "inline"          # 兼容模式：调度跑在 API 进程内
        elif worker.get("alive"):
            mode = "worker"          # 接口进程，抓取由独立执行器负责
        else:
            mode = "offline"         # 执行器没在跑：触发会排队但不会被执行

        return {
            "started": self.started,
            "mode": mode,
            "worker": worker,
            "worker_alive": bool(worker.get("alive")),
            "enabled": bool(config.SCHEDULER_ENABLED),
            "max_concurrency": int(config.SCHEDULER_MAX_CONCURRENCY),
            "tick_sec": int(config.SCHEDULER_TICK_SEC),
            "total_tasks": int(total),
            "enabled_tasks": int(enabled),
            "running_tasks": running,
            "queued_runs": int(queued),
            # 本轮实时抓取/入库计数（前端执行记录页随 status 5s 轮询拿到）
            "live_stats": live_stats_snapshot(),
            "last_tick_at": self.last_tick_at.isoformat() if self.last_tick_at else None,
            "last_error": self.last_error,
        }

    # ---------- 同账号串行 / 排队 ----------

    #: 排队键 -> 互斥锁。同一个 key 的任务串行执行（先到的先拿到锁）。
    #  2026-10-29：多个定时任务共用同平台 + 同登录态时，并发请求等于用同一个
    #  账号同时打接口，是平台风控的典型特征。这里改成「排队」，明确**不**
    #  kill / cancel / 停止正在运行的那个任务 —— 它跑完才会把锁让出来。
    _QUEUE_KEYS: Dict[str, asyncio.Lock] = {}

    @staticmethod
    def _queue_key(task: Dict[str, Any]) -> str:
        """按「平台 + 登录身份」算排队键。

        账号维度直接看账号池 ID（target），同一账号就是同一个 token；
        其余维度退化为 cookie 指纹；都没有则归到 anon。
        """
        platform = str(task.get("platform") or "unknown")
        opts = task.get("options") or {}
        identity = ""
        if str(task.get("task_type") or "") == "account":
            identity = f"acct:{str(task.get('target') or '').strip()}"
        if not identity:
            cookie = (opts.get("cookies") or "").strip()
            if cookie:
                identity = "ck:" + hashlib.md5(
                    cookie.encode("utf-8")).hexdigest()[:12]
        if not identity and opts.get("account_id"):
            identity = f"acct:{opts['account_id']}"
        return f"{platform}#{identity or 'anon'}"

    def _queue_lock(self, key: str) -> asyncio.Lock:
        lock = self._QUEUE_KEYS.get(key)
        if lock is None:
            lock = asyncio.Lock()
            self._QUEUE_KEYS[key] = lock
        return lock

    async def _acquire_slot(self, key: str, on_log=None) -> bool:
        """同 key 串行取执行权：前面还有任务在跑就**排队等待**。

        返回 False 只表示「等太久这次不跑了」，正在运行的任务完全不受影响。
        全程没有任何 stop / kill 动作。
        """
        lock = self._queue_lock(key)
        if not lock.locked():
            await lock.acquire()
            return True

        max_wait = int(getattr(config, "SCHEDULER_QUEUE_WAIT_SEC", 21600) or 21600)
        started = time.monotonic()
        last_note = 0.0
        if on_log:
            on_log(
                f"同账号（{key}）已有任务在执行，进入排队等待"
                f"（最长 {max_wait}s，不打断正在运行的任务）", "info")
        while lock.locked():
            waited = time.monotonic() - started
            if waited >= max_wait:
                if on_log:
                    on_log(
                        f"排队超过 {max_wait}s，本次触发放弃"
                        f"（正在运行的任务继续跑完，不受影响）", "warning")
                return False
            if waited - last_note >= 60:
                last_note = waited
                if on_log:
                    on_log(f"排队中…已等待 {int(waited)}s", "info")
            await asyncio.sleep(1.0)
        await lock.acquire()
        waited = time.monotonic() - started
        if on_log and waited >= 1:
            on_log(f"排队结束，获得执行权（等待 {int(waited)}s），开始抓取", "info")
        return True

    # ---------- 序列化 ----------

    @staticmethod
    def _task_dict(row: ScheduledTask) -> Dict[str, Any]:
        from tools.cst import cst_iso
        return {
            "id": row.id,
            "task_code": row.task_code,
            "name": row.name,
            "platform": row.platform,
            "task_type": row.task_type,
            "dimension": DIMENSION_BY_TASK_TYPE.get(row.task_type, row.task_type),
            "target": row.target,
            "mode": row.mode,
            "schedule_type": row.schedule_type,
            "interval_sec": row.interval_sec,
            "cron_expr": row.cron_expr,
            "max_concurrency": row.max_concurrency,
            "timeout_sec": row.timeout_sec,
            "retry_count": row.retry_count,
            "retry_delay_sec": row.retry_delay_sec,
            "rate_interval_sec": row.rate_interval_sec,
            "options": row.options_json or {},
            "enabled": bool(row.enabled),
            "status": row.status,
            "last_run_at": cst_iso(row.last_run_at),
            "last_status": row.last_status,
            "last_error": row.last_error,
            "next_run_at": cst_iso(row.next_run_at),
            "run_count": int(row.run_count or 0),
            "created_at": cst_iso(row.created_at),
        }

    @staticmethod
    def _run_dict(row: ScheduledTaskRun,
                  with_details: bool = True) -> Dict[str, Any]:
        """把运行记录转成 dict。

        `with_details=False` 时**不返回** stats_json / log_json：
        一页 50 条记录里这两个字段通常是几十~几百 KB 的明细，
        列表页根本用不到（只有展开某一条才看），带上它们会让
        每 5 秒一次的轮询白白传输、序列化，执行记录列表明显变慢。
        展开时前端再按 id 拉 `/scheduler/runs/{id}`。
        """
        from tools.cst import cst_iso
        data: Dict[str, Any] = {
            "id": row.id,
            "task_id": row.task_id,
            "trigger_type": row.trigger_type,
            "status": row.status,
            "started_at": cst_iso(row.started_at),
            "finished_at": cst_iso(row.finished_at),
            "duration_ms": row.duration_ms,
            "new_count": int(row.new_count or 0),
            "updated_count": int(row.updated_count or 0),
            "skipped_count": int(row.skipped_count or 0),
            "attempt_count": int(row.attempt_count or 1),
            "error_message": row.error_message,
            "has_details": bool(row.stats_json or row.log_json),
            "log_tail": [],
            "stats_json": None,
        }
        if with_details:
            data["log_tail"] = row.log_json or []
            data["stats_json"] = row.stats_json
        return data

    async def get_run(self, run_id: int) -> Optional[Dict[str, Any]]:
        """单条运行记录（含 stats_json / log_tail 明细）。"""
        async with _session() as session:
            if session is None:
                return None
            row = (await session.execute(
                select(ScheduledTaskRun).where(ScheduledTaskRun.id == int(run_id))
            )).scalar_one_or_none()
            return self._run_dict(row, with_details=True) if row else None


# 全局单例
task_scheduler = TaskScheduler()
