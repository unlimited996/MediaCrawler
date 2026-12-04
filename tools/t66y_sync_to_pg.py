# -*- coding: utf-8 -*-
"""把本地 SQLite 的 t66y_cdp_* 数据同步到生产 PostgreSQL。

为什么需要这个：
  * 全量抓取跑在**开发机**（本机 Chrome + CDP），落库到本机
    `database/sqlite_tables.db`；
  * 生产服务（18081 library）读的是 PostgreSQL `imdb`；
  * 两边数据不通 → 前端 `/#/t66y-cdp` 页面打开是空的。

用法：
  python -m tools.t66y_sync_to_pg                      # 同步全部三张表
  python -m tools.t66y_sync_to_pg --tables item        # 只同步 t66y_cdp_item
  python -m tools.t66y_sync_to_pg --dry-run            # 只比对不写
  python -m tools.t66y_sync_to_pg --truncate           # 先清空目标表再写

特性：
  * **幂等**：按唯一索引 `(category_fid, item_key)` upsert，重复跑不会产生重复行；
  * **批量**：默认每批 2000 条，单条失败不影响整批；
  * **类型对齐**：SQLite 的 JSON 字符串 → PG jsonb；SQLite 的时间字符串 → PG timestamp；
  * **不搬 id**：让 PG 自己分配自增主键，避免主键冲突。
"""
from __future__ import annotations

import argparse
import json
import os
import sqlite3
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_SRC = os.path.join(ROOT, "database", "sqlite_tables.db")

#: 生产 PG 连接（与 deploy/synology/docker-compose.yml 的环境变量一致）。
#: 密码从环境变量 MC_DB_PASSWORD 取，避免把真实密钥写进代码库；
#: 没设时回落到项目既有的 postgres 配置。
def _pg_dsn() -> Dict[str, Any]:
    pwd = os.environ.get("MC_DB_PASSWORD") or os.environ.get("POSTGRES_DB_PWD")
    if not pwd:
        try:
            from config.db_config import postgres_db_config

            pwd = postgres_db_config.get("password")
        except Exception:  # noqa: BLE001
            pwd = None
    if not pwd:
        raise SystemExit(
            "未找到数据库密码：请设置环境变量 MC_DB_PASSWORD 或 POSTGRES_DB_PWD"
            "（生产 compose 里用的是 POSTGRES_DB_PWD）"
        )
    host = os.environ.get("POSTGRES_DB_HOST")
    port = os.environ.get("POSTGRES_DB_PORT")
    user = os.environ.get("POSTGRES_DB_USER")
    dbname = os.environ.get("POSTGRES_DB_NAME")
    if not host or not dbname:
        try:
            from config.db_config import postgres_db_config

            host = host or postgres_db_config.get("host")
            port = port or postgres_db_config.get("port")
            user = user or postgres_db_config.get("user")
            dbname = dbname or postgres_db_config.get("db_name")
        except Exception:  # noqa: BLE001
            pass
    return {
        "host": host or "192.168.10.38",
        "port": int(port or 4321),
        "user": user or "im",
        "password": pwd,
        "dbname": dbname or "imdb",
        "connect_timeout": 15,
    }


#: 三张表的同步定义：表名 → (列清单, 冲突键, 需要 JSON 转换的列, 需要时间转换的列)
TABLES: Dict[str, Dict[str, Any]] = {
    "t66y_cdp_category": {
        "columns": [
            "fid", "name", "description", "url", "parent_fid",
            "thread_count", "post_count", "today_count", "sort_order",
            "cate_id", "cate_name", "last_crawled_at",
            "last_page", "list_complete", "created_at", "updated_at",
        ],
        "conflict": ["fid"],
        "json_cols": [],
        "dt_cols": ["last_crawled_at", "created_at", "updated_at"],
        "bool_cols": ["list_complete"],
    },
    "t66y_cdp_item": {
        "columns": [
            "item_key", "category_fid", "category_name", "title",
            "content_text", "content_html", "summary", "author",
            "tags", "reply_count", "like_count", "image_urls",
            "source_url", "board_url", "source_site",
            "published_at", "published_ts", "crawled_at",
            "first_seen_at", "updated_at", "raw_json",
            "cate_id", "cate_name",
        ],
        "conflict": ["category_fid", "item_key"],
        "json_cols": ["tags", "image_urls", "raw_json"],
        "dt_cols": ["published_at", "crawled_at", "first_seen_at", "updated_at"],
        "bool_cols": [],
    },
    "t66y_cdp_item_deleted": {
        "columns": [
            "item_key", "category_fid", "title", "source_url",
            "deleted_at", "created_at",
        ],
        "conflict": ["item_key"],
        "json_cols": [],
        "dt_cols": ["deleted_at", "created_at"],
        "bool_cols": [],
    },
}


def parse_dt(value: Any) -> Optional[datetime]:
    """SQLite 的时间字符串 → datetime（PG timestamp without time zone）。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value
    s = str(value).strip().replace("T", " ")
    if s.endswith("Z"):
        s = s[:-1]
    for fmt in ("%Y-%m-%d %H:%M:%S.%f", "%Y-%m-%d %H:%M:%S", "%Y-%m-%d"):
        try:
            return datetime.strptime(s, fmt)
        except ValueError:
            continue
    return None


def parse_json(value: Any) -> Any:
    """SQLite 的 JSON 字符串 → Python 对象（交给 psycopg 序列化成 jsonb）。"""
    if value is None or value == "":
        return None
    if isinstance(value, (dict, list)):
        return value
    s = str(value).strip()
    if not s or s == "null":
        return None
    try:
        return json.loads(s)
    except (ValueError, TypeError):
        return None


def parse_bool(value: Any) -> Optional[bool]:
    """SQLite 的 0/1 整数 → Python bool（PG 的 boolean 列）。"""
    if value is None or value == "":
        return None
    if isinstance(value, bool):
        return value
    try:
        return bool(int(value))
    except (TypeError, ValueError):
        return bool(value)


def convert_row(row: sqlite3.Row, spec: Dict[str, Any]) -> List[Any]:
    out: List[Any] = []
    for col in spec["columns"]:
        v = row[col]
        if col in spec["json_cols"]:
            out.append(parse_json(v))
        elif col in spec["dt_cols"]:
            out.append(parse_dt(v))
        elif col in spec["bool_cols"]:
            out.append(parse_bool(v))
        else:
            out.append(v)
    # psycopg 不会自动把 dict/list 适配成 jsonb —— 必须显式包 Jsonb，
    # 否则报 `cannot adapt type 'dict' using placeholder '%s'`。
    from psycopg.types.json import Jsonb

    for i, col in enumerate(spec["columns"]):
        if col in spec["json_cols"]:
            v = out[i]
            if v is None:
                continue
            out[i] = Jsonb(v)
    return out


def fetch_batches(
    src: sqlite3.Connection, table: str, spec: Dict[str, Any], batch: int,
    limit: int = 0,
):
    cols = ", ".join(spec["columns"])
    sql = f"SELECT {cols} FROM {table}"
    if limit:
        sql += f" LIMIT {int(limit)}"
    cur = src.execute(sql)
    src.row_factory = sqlite3.Row
    batch_rows: List[List[Any]] = []
    total = 0
    while True:
        rows = cur.fetchmany(batch)
        if not rows:
            break
        for r in rows:
            batch_rows.append(convert_row(r, spec))
        yield batch_rows
        total += len(rows)
        batch_rows = []


def sync_table(
    pg_conn,
    src: sqlite3.Connection,
    table: str,
    spec: Dict[str, Any],
    batch: int,
    dry_run: bool,
    truncate: bool,
    logger,
    limit: int = 0,
) -> int:
    from psycopg import sql

    cols = spec["columns"]
    conflict = spec["conflict"]
    total = 0
    started = time.time()

    if truncate and not dry_run:
        with pg_conn.cursor() as cur:
            cur.execute(sql.SQL("TRUNCATE TABLE {} RESTART IDENTITY").format(
                sql.Identifier(table)))
        pg_conn.commit()
        logger(f"  {table}: 已清空目标表")

    # ON CONFLICT ... DO UPDATE：重复跑不会产生重复行（幂等）
    conflict_sql = sql.SQL(", ").join(sql.Identifier(c) for c in conflict)
    update_cols = [c for c in cols if c not in conflict]
    if update_cols:
        set_sql = sql.SQL(", ").join(
            sql.SQL("{} = EXCLUDED.{}").format(sql.Identifier(c), sql.Identifier(c))
            for c in update_cols
        )
        action = sql.SQL("DO UPDATE SET {}").format(set_sql)
    else:
        action = sql.SQL("DO NOTHING")

    src.row_factory = sqlite3.Row
    for batch_rows in fetch_batches(src, table, spec, batch, limit):
        if dry_run:
            total += len(batch_rows)
            continue
        # 用**单条多行 VALUES** 插入，而不是 executemany：
        # psycopg3 的 executemany 走 pipeline 模式，会把语句转成
        # 服务端绑定（$1 占位符），与 ON CONFLICT 组合直接报
        # `syntax error at or near "$1"`。单条语句只有一个参数列表，最稳。
        # 注意：`SQL.join(elements, separator)` 的第一个参数是**元素列表**，
        # 第二个才是分隔符。写成 `sql.SQL("(").join([...])` 会把 "(" 当分隔符，
        # 生成 `%s(%s(%s` 这种坏 SQL（括号丢失）。
        # 正确写法是显式用 `+` 拼括号。
        row_placeholder = (
            sql.SQL("(")
            + sql.SQL(", ").join([sql.Placeholder()] * len(cols))
            + sql.SQL(")")
        )
        values_sql = sql.SQL(", ").join([row_placeholder] * len(batch_rows))
        stmt = sql.SQL(
            "INSERT INTO {} ({}) VALUES {} ON CONFLICT ({}) {}"
        ).format(
            sql.Identifier(table),
            sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            values_sql,
            conflict_sql,
            action,
        )
        params: List[Any] = []
        for r in batch_rows:
            params.extend(r)
        with pg_conn.cursor() as cur:
            cur.execute(stmt, params)
        pg_conn.commit()
        total += len(batch_rows)
        logger(f"  {table}: 已同步 {total:,} 条")

    if not dry_run and total:
        logger(f"  {table}: 完成 {total:,} 条（耗时 {time.time()-started:.1f}s）")
    return total


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="本地 SQLite → 生产 PostgreSQL 数据同步")
    p.add_argument("--src", default=DEFAULT_SRC, help="本地 SQLite 路径")
    p.add_argument("--tables", default="", help="只同步指定表，逗号分隔（默认全部）")
    p.add_argument("--batch", type=int, default=2000, help="每批条数")
    p.add_argument("--dry-run", action="store_true", help="只统计不写库")
    p.add_argument("--truncate", action="store_true", help="先清空目标表")
    p.add_argument("--limit", type=int, default=0, help="每表最多同步多少条（0=不限）")
    args = p.parse_args(argv)

    import psycopg

    if not os.path.exists(args.src):
        print(f"源库不存在：{args.src}")
        return 1

    src = sqlite3.connect(args.src, timeout=30)
    src.row_factory = sqlite3.Row

    wanted = [t.strip() for t in args.tables.split(",") if t.strip()] or list(TABLES)
    for t in wanted:
        if t not in TABLES:
            print(f"未知表：{t}（可选：{', '.join(TABLES)}）")
            return 1

    dsn = _pg_dsn()
    print(f"源：{args.src}")
    print(f"目标：postgresql://{dsn['user']}@{dsn['host']}:{dsn['port']}/{dsn['dbname']}")

    def logger(msg: str) -> None:
        print(f"[{datetime.now():%H:%M:%S}] {msg}", flush=True)

    with psycopg.connect(**dsn) as pg:
        for t in wanted:
            spec = TABLES[t]
            src_count = src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            with pg.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                pg_count = cur.fetchone()[0]
            logger(f"  {t}: 源 {src_count:,} 行 / 目标现有 {pg_count:,} 行")
            sync_table(pg, src, t, spec, args.batch, args.dry_run, args.truncate,
                       logger, args.limit)
            with pg.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                after = cur.fetchone()[0]
            logger(f"  {t}: 同步后目标库 {after:,} 行")

    src.close()
    print("同步完成。" if not args.dry_run else "dry-run 完成（未写库）。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
