# -*- coding: utf-8 -*-
"""生产库查询与数据修正工具（只依赖 asyncpg，镜像内可直接用）。

为什么需要
----------
配置类故障（任务选项、配置页取值）只能靠翻库定位，而项目原有的 PG 工具
（tools/t66y_*）用的是 psycopg —— 镜像里没有这个包，进容器就 ImportError。
这里统一改用 asyncpg（requirements-core 已含），所以**本地与容器内行为一致**。

用法
----
    # 1) 体检：浏览器相关配置 + 最近失败任务，一眼看出「为什么起不来」
    python -m tools.db_admin report

    # 2) 只读查询（默认，安全）
    python -m tools.db_admin query "select id,name from scheduled_task limit 5"

    # 3) 写操作：必须显式 --yes
    python -m tools.db_admin exec "update ..." --yes

    # 4) 修正「无头模式」脏数据（默认 dry-run，加 --apply 才落库）
    python -m tools.db_admin fix-headless
    python -m tools.db_admin fix-headless --apply

连接信息默认取环境变量 POSTGRES_DB_HOST/PORT/USER/PWD/NAME（与应用完全一致），
也可用 --host/--port/--user/--password/--dbname 覆盖。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from typing import Any, Dict, List, Optional, Sequence

try:  # asyncpg 是 requirements-core 的依赖；缺失时给出可执行提示
    import asyncpg
except ImportError:  # pragma: no cover
    asyncpg = None  # type: ignore


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def build_conn_kwargs(args: argparse.Namespace) -> Dict[str, Any]:
    """连接参数：CLI > 环境变量 > 默认值（与应用 config/db_config.py 同源）。"""
    return {
        "host": args.host or _env("POSTGRES_DB_HOST", "localhost"),
        "port": int(args.port or _env("POSTGRES_DB_PORT", "5432")),
        "user": args.user or _env("POSTGRES_DB_USER", "postgres"),
        "password": args.password or _env("POSTGRES_DB_PWD", "123456"),
        "database": args.dbname or _env("POSTGRES_DB_NAME", "media_crawler"),
    }


async def _connect(args: argparse.Namespace):
    if asyncpg is None:
        raise SystemExit(
            "缺少 asyncpg。请用项目环境执行（pip install -r requirements-core.txt），"
            "或在容器内运行：docker exec -it mediacrawler-crawler python -m tools.db_admin ...")
    return await asyncpg.connect(timeout=15, **build_conn_kwargs(args))


def _fmt(value: Any, width: int = 60) -> str:
    if value is None:
        return "NULL"
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False) \
        if isinstance(value, (dict, list)) else str(value)
    text = text.replace("\n", " ")
    return text if len(text) <= width else text[: width - 1] + "…"


def _print_table(rows: Sequence[Any], columns: Sequence[str], width: int = 60) -> None:
    if not rows:
        print("(无数据)")
        return
    print(" | ".join(columns))
    print("-+-".join("-" * min(len(c), width) for c in columns))
    for row in rows:
        print(" | ".join(_fmt(row[c], width) for c in columns))


# ---------------------------------------------------------------------------
# 子命令：report
# ---------------------------------------------------------------------------

async def cmd_report(args: argparse.Namespace) -> int:
    conn = await _connect(args)
    try:
        ver = await conn.fetchrow("select version() as v, current_database() as db")
        print(f"数据库：{ver['db']}  ({str(ver['v']).split(',')[0]})")

        print("\n== 定时任务：无头模式分布 ==")
        rows = await conn.fetch("""
            select id, name, platform, task_type, enabled,
                   coalesce(options_json->>'headless', '<缺失>') as headless,
                   coalesce(jsonb_typeof(options_json->'headless'), '-') as 类型
            from scheduled_task
            order by id
        """)
        _print_table(rows, ["id", "name", "platform", "task_type", "enabled", "headless", "类型"], 28)

        bad = [r for r in rows if r["headless"] not in ("true",)]
        print(f"\n需要修正（headless 非 true）的任务：{len(bad)} 个 -> "
              f"{[r['id'] for r in bad] if bad else '无'}")

        print("\n== 全局配置：浏览器组 ==")
        cfg = await conn.fetch("""
            select i.cfg_key, i.default_value, i.current_value, i.version, i.apply_timing
            from crawl_config_item i
            join crawl_config_group g on g.id = i.group_id
            where g.code = 'browser'
            order by i.sort_weight, i.cfg_key
        """)
        _print_table(cfg, ["cfg_key", "default_value", "current_value", "version", "apply_timing"], 24)

        print("\n== 最近 10 次执行 ==")
        runs = await conn.fetch("""
            select id, task_id, status, trigger_type, started_at,
                   left(coalesce(error_message, ''), 50) as error
            from scheduled_task_run
            order by id desc limit 10
        """)
        _print_table(runs, ["id", "task_id", "status", "trigger_type", "started_at", "error"], 30)
        return 0
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 子命令：query / exec
# ---------------------------------------------------------------------------

async def cmd_query(args: argparse.Namespace) -> int:
    conn = await _connect(args)
    try:
        rows = await conn.fetch(args.sql)
        if not rows:
            print("(无数据)")
            return 0
        columns = list(rows[0].keys())
        _print_table(rows, columns, args.width)
        print(f"\n{len(rows)} 行")
        return 0
    finally:
        await conn.close()


async def cmd_exec(args: argparse.Namespace) -> int:
    if not args.yes:
        print("拒绝执行：写操作必须显式加 --yes（先用 query 确认影响范围）")
        return 2
    conn = await _connect(args)
    try:
        status = await conn.execute(args.sql)
        print(f"OK: {status}")
        return 0
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# 子命令：fix-headless
# ---------------------------------------------------------------------------

async def cmd_fix_headless(args: argparse.Namespace) -> int:
    """把「无头模式」相关的脏数据归一成 true。

    覆盖三类来源（2026-12-12 事故复盘）：
      1. `scheduled_task.options_json.headless = false` —— 任务被误关，子进程
         拿到 `--headless false`，容器内 Chromium 直接退出；
      2. 同上但值为 `null` —— `bool(None)` 在 api/routers/scheduler.py 里
         会变成 False，属于「看起来没配、实际等于关掉」的隐形地雷；
      3. `crawl_config_item.headless = false` —— 配置页「无头模式」开关，
         手动抓取走它，容器里同样起不来。
    """
    conn = await _connect(args)
    changed: List[Dict[str, Any]] = []
    try:
        bad_tasks = await conn.fetch("""
            select id, name, platform,
                   coalesce(options_json->>'headless', '<缺失>') as headless
            from scheduled_task
            where options_json->'headless' is null
               or options_json->'headless' <> 'true'::jsonb
            order by id
        """)
        for row in bad_tasks:
            changed.append({"type": "task", "id": row["id"],
                            "name": row["name"], "from": row["headless"]})
            if args.apply:
                await conn.execute("""
                    update scheduled_task
                       set options_json = jsonb_set(options_json, '{headless}',
                                                    'true'::jsonb, true)
                     where id = $1
                """, row["id"])

        cfg = await conn.fetchrow("""
            select cfg_key, current_value, version
            from crawl_config_item where cfg_key = 'headless'
        """)
        cfg_changed = bool(cfg and (cfg["current_value"] or "") != "true")
        if cfg_changed:
            changed.append({"type": "config", "id": "headless",
                            "name": "配置页·无头模式",
                            "from": cfg["current_value"]})
            if args.apply:
                await conn.execute("""
                    update crawl_config_item
                       set current_value = 'true',
                           version = coalesce(version, 1) + 1,
                           updated_by = 'db_admin',
                           updated_at = now()
                     where cfg_key = 'headless'
                """)
                await conn.execute("""
                    insert into crawl_config_audit
                        (cfg_key, old_value, new_value, operator, reason)
                    values ('headless', $1, 'true', 'db_admin',
                            '容器内无 X server，无头模式归一（2026-12-12 事故修复）')
                """, cfg["current_value"])

        if not changed:
            print("无需修正：所有 headless 都已是 true")
            return 0
        print(("已修正" if args.apply else "待修正（dry-run，加 --apply 落库）")
              + f" {len(changed)} 处：")
        for item in changed:
            print(f"  - [{item['type']}] {item['id']} {item['name']}: "
                  f"{item['from']} -> true")
        return 0
    finally:
        await conn.close()


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="python -m tools.db_admin",
        description="生产库查询与数据修正（asyncpg，容器内可直接运行）")
    for name, kw in (
        ("--host", {"help": "默认 $POSTGRES_DB_HOST"}),
        ("--port", {"help": "默认 $POSTGRES_DB_PORT"}),
        ("--user", {"help": "默认 $POSTGRES_DB_USER"}),
        ("--password", {"help": "默认 $POSTGRES_DB_PWD"}),
        ("--dbname", {"help": "默认 $POSTGRES_DB_NAME"}),
    ):
        parser.add_argument(name, default=None, **kw)
    sub = parser.add_subparsers(dest="cmd", required=True)

    p_report = sub.add_parser("report", help="浏览器相关配置体检 + 最近执行记录")
    p_report.set_defaults(func=cmd_report)

    p_query = sub.add_parser("query", help="只读查询")
    p_query.add_argument("sql")
    p_query.add_argument("--width", type=int, default=60, help="单列最大宽度")
    p_query.set_defaults(func=cmd_query)

    p_exec = sub.add_parser("exec", help="写操作（必须 --yes）")
    p_exec.add_argument("sql")
    p_exec.add_argument("--yes", action="store_true")
    p_exec.set_defaults(func=cmd_exec)

    p_fix = sub.add_parser("fix-headless", help="把 headless 脏数据归一成 true")
    p_fix.add_argument("--apply", action="store_true", help="真正落库（默认 dry-run）")
    p_fix.set_defaults(func=cmd_fix_headless)
    return parser


def main(argv: Optional[Sequence[str]] = None) -> int:
    args = build_parser().parse_args(argv)
    return asyncio.run(args.func(args))


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
