# -*- coding: utf-8 -*-
"""下载地址池：按域名记住「这个站点该怎么下」，运行中自动识别与更新。

要解决的问题
------------
图片备份里 40%+ 的尝试是 `ConnectError` / `ConnectTimeout` —— 这些域名
**本地根本出不去，只能走代理**，但每条记录都还要先直连、等一次 6~10s 超时
才切代理。16 万条图片 = 十几天的时间浪费在必然失败的直连上。视频同理
（一条 45MB 的视频要 8 分钟，其中直连空等 + 代理重下占了大部分）。

做法
----
给每个**域名**维护一条策略：

    direct —— 本地直连可用（不必动代理）
    proxy  —— 只能通过代理（**跳过本地尝试，直接走代理**）
    dead   —— 本地与代理都不通（直接判失败，不再浪费一次下载）

策略来源有两条：
1. **静态播种**：已有的域名巡检结论（`image_host_probe`）一次性导入；
2. **运行时学习**：每次下载的结果回写 —— 直连成功记 direct；直连失败、
   代理成功记 proxy；两者都失败累计计数，连续 `_DEAD_THRESHOLD` 次转 dead，
   之后若某次又成功则立刻回退（避免一次网络抖动把域名永久打死）。

存储
----
PG 表 `download_host_policy(host PK, mode, ok_count, fail_count, last_error,
updated_at)`。进程内再套一层带 TTL 的字典缓存，热路径不查库；写库失败只告警，
**绝不影响下载主流程**（这个表是优化项，不是正确性依赖）。

用法（图片、视频共用）
--------------------
    from tools import host_policy

    for proxy in await host_policy.candidates_for(url):
        try:
            data = await fetch(proxy=proxy)
        except Exception as e:
            continue
        await host_policy.record_success(url, via_proxy=bool(proxy))
        break
    else:
        await host_policy.record_failure(url)
"""
from __future__ import annotations

import asyncio
import os
import time
from datetime import datetime, timezone
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit

MODE_DIRECT = "direct"
MODE_PROXY = "proxy"
MODE_DEAD = "dead"
MODES = (MODE_DIRECT, MODE_PROXY, MODE_DEAD)

#: 结论有效期（秒）：过期后重新按 unknown 处理，让站点恢复后能自动纠回
TTL = float(os.getenv("HOST_POLICY_TTL", "21600"))          # 6h
#: 连续多少次「两者都不通」判 dead
DEAD_THRESHOLD = int(os.getenv("HOST_POLICY_DEAD_THRESHOLD", "3"))
#: 写库超时（秒）：宁可丢一次统计，也不拖慢下载
DB_TIMEOUT = float(os.getenv("HOST_POLICY_DB_TIMEOUT", "3"))
#: 总开关（默认开）。设 0 时完全退化为"先直连、失败再代理"的老行为，
#: 便于排障（怀疑策略判错时一键关掉）与测试隔离。
ENABLED_ENV = "HOST_POLICY_ENABLED"


def enabled() -> bool:
    return str(os.getenv(ENABLED_ENV, "1")).strip().lower() not in (
        "0", "off", "false", "no", "disable", "disabled")

#: host -> (mode, monotonic 时间戳)
_CACHE: Dict[str, Tuple[str, float]] = {}
#: host -> [ok, fail]
_COUNTERS: Dict[str, List[int]] = {}
_LOADED = False
_LOAD_LOCK = asyncio.Lock()
_CONN = None
_WARNED: set = set()


def host_of(url: str) -> str:
    try:
        return (urlsplit(url).hostname or "").lower()
    except ValueError:
        return ""


def _log_warn_once(key: str, msg: str, *args) -> None:
    if key in _WARNED:
        return
    _WARNED.add(key)
    try:
        from tools import utils

        utils.logger.warning(msg, *args)
    except Exception:  # pragma: no cover
        pass


def _conn_kwargs() -> Dict[str, object]:
    def env(name: str, default: str) -> str:
        v = os.environ.get(name)
        return default if v is None or v == "" else v

    return {
        "host": env("POSTGRES_DB_HOST", "localhost"),
        "port": int(env("POSTGRES_DB_PORT", "5432")),
        "user": env("POSTGRES_DB_USER", "postgres"),
        "password": env("POSTGRES_DB_PWD", "123456"),
        "database": env("POSTGRES_DB_NAME", "media_crawler"),
    }


async def _db():
    """懒建立单连接（写库是优化项，失败不抛给调用方）。"""
    global _CONN
    if _CONN is not None and not _CONN.is_closed():
        return _CONN
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        return None
    try:
        _CONN = await asyncio.wait_for(
            asyncpg.connect(timeout=DB_TIMEOUT, **_conn_kwargs()), DB_TIMEOUT)
        await _CONN.execute("""
            CREATE TABLE IF NOT EXISTS download_host_policy (
                host        TEXT PRIMARY KEY,
                mode        TEXT NOT NULL,
                ok_count    INTEGER NOT NULL DEFAULT 0,
                fail_count  INTEGER NOT NULL DEFAULT 0,
                last_error  TEXT,
                updated_at  TIMESTAMPTZ NOT NULL DEFAULT now()
            )
        """)
        return _CONN
    except Exception as e:  # noqa: BLE001
        _log_warn_once("hp-conn", "[host_policy] 连接不可用（策略仅存内存）：%s", e)
        _CONN = None
        return None


async def ensure_loaded() -> None:
    """首次使用时把策略读进内存；表为空时从域名巡检结论播种。"""
    global _LOADED
    if _LOADED:
        return
    async with _LOAD_LOCK:
        if _LOADED:
            return
        _LOADED = True
        conn = await _db()
        if conn is None:
            return
        try:
            rows = await conn.fetch("SELECT host, mode FROM download_host_policy")
            now = time.monotonic()
            for r in rows:
                _CACHE[r["host"]] = (r["mode"], now)
            if not rows:
                # 播种：把已有的域名巡检结论（图片巡检写的那张表）导进来
                seeded = await conn.fetch("""
                    SELECT host, verdict FROM image_host_probe
                    WHERE verdict IN ('local', 'proxy', 'dead')
                """)
                mapping = {"local": MODE_DIRECT, "proxy": MODE_PROXY,
                           "dead": MODE_DEAD}
                for r in seeded:
                    _CACHE[r["host"]] = (mapping[r["verdict"]], now)
                if seeded:
                    await _persist_many([(r["host"], mapping[r["verdict"]], 0, 0, "")
                                         for r in seeded])
                    _log_warn_once("hp-seed", "[host_policy] 已从域名巡检播种 %d 条策略",
                                   len(seeded))
        except Exception as e:  # noqa: BLE001
            _log_warn_once("hp-load", "[host_policy] 读取策略失败：%s", e)


async def _persist_many(items) -> None:
    conn = await _db()
    if conn is None:
        return
    try:
        await asyncio.wait_for(conn.executemany("""
            INSERT INTO download_host_policy
                (host, mode, ok_count, fail_count, last_error, updated_at)
            VALUES ($1, $2, $3, $4, $5, now())
            ON CONFLICT (host) DO UPDATE
               SET mode = EXCLUDED.mode,
                   ok_count = EXCLUDED.ok_count,
                   fail_count = EXCLUDED.fail_count,
                   last_error = EXCLUDED.last_error,
                   updated_at = now()
        """, list(items)), DB_TIMEOUT)
    except Exception as e:  # noqa: BLE001
        _log_warn_once("hp-write", "[host_policy] 写库失败（忽略）：%s", e)


async def _persist(host: str, mode: str, ok: int, fail: int, err: str) -> None:
    await _persist_many([(host, mode, ok, fail, err)])


def mode_of(url: str) -> Optional[str]:
    """内存里的当前策略（不触发 IO）；过期或未知返回 None。"""
    host = host_of(url)
    hit = _CACHE.get(host)
    if not hit:
        return None
    mode, ts = hit
    if TTL > 0 and (time.monotonic() - ts) > TTL:
        _CACHE.pop(host, None)
        return None
    return mode


async def candidates_for(url: str, *, proxy: str = "") -> List[str]:
    """返回该地址的**尝试序列**。

    * 策略 `proxy` → `[proxy]`（跳过本地，这是本次优化的核心收益）；
    * 策略 `direct` / 未知 → `["", proxy]`（保持原有的"先直连"语义）；
    * 策略 `dead` → `[]`（调用方直接判失败，不再浪费一次下载）。

    `proxy` 为空（未配置代理）时永远只返回 `[""]`。
    """
    if not enabled():
        return ["", proxy] if proxy else [""]
    await ensure_loaded()
    if not proxy:
        return [""]
    mode = mode_of(url)
    if mode == MODE_DEAD:
        return []
    if mode == MODE_PROXY:
        return [proxy]
    return ["", proxy]


async def record_success(url: str, *, via_proxy: bool) -> None:
    """下载成功 → 记下这个域名该怎么走。"""
    if not enabled():
        return
    host = host_of(url)
    if not host:
        return
    mode = MODE_PROXY if via_proxy else MODE_DIRECT
    prev = _CACHE.get(host, (None, 0))[0]
    _CACHE[host] = (mode, time.monotonic())
    _COUNTERS[host] = [1, 0]
    # 只在策略发生变化时落库，避免每张图都写一次
    if prev != mode:
        await _persist(host, mode, 1, 0, "")
        try:
            from tools import utils

            utils.logger.info("[host_policy] %s → %s（%s）", host, mode,
                              "仅代理可达" if via_proxy else "直连可用")
        except Exception:  # pragma: no cover
            pass


async def record_failure(url: str, *, error: str = "") -> None:
    """两种方式都不通 → 累计；连续到阈值判 dead。"""
    if not enabled():
        return
    host = host_of(url)
    if not host:
        return
    cnt = _COUNTERS.setdefault(host, [0, 0])
    cnt[1] += 1
    if cnt[1] >= DEAD_THRESHOLD:
        _CACHE[host] = (MODE_DEAD, time.monotonic())
        await _persist(host, MODE_DEAD, cnt[0], cnt[1], (error or "")[:300])
        _log_warn_once(f"hp-dead-{host}",
                       "[host_policy] %s 连续 %d 次不可达，判为 dead（后续直接跳过）",
                       host, cnt[1])


def snapshot() -> Dict[str, str]:
    """当前内存策略快照（排障/自检用）。"""
    return {h: m for h, (m, _ts) in _CACHE.items()}


def reset_cache() -> None:
    """清空进程内缓存（测试用）。"""
    global _LOADED, _CONN
    _CACHE.clear()
    _COUNTERS.clear()
    _WARNED.clear()
    _LOADED = False
    _CONN = None


def describe() -> str:
    modes = snapshot()
    by = {m: sum(1 for v in modes.values() if v == m) for m in MODES}
    return (f"host_policy: direct={by[MODE_DIRECT]} proxy={by[MODE_PROXY]} "
            f"dead={by[MODE_DEAD]}（共 {len(modes)} 个域名）")
