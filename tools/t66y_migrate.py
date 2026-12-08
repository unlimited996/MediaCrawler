# -*- coding: utf-8 -*-
"""t66y_* 表的轻量 schema 迁移。

为什么需要：SQLAlchemy 的 create_tables 只负责"表不存在时创建"，
已经存在的表不会改结构。而 t66y_comment.pid / t66y_image.pid 在开发期
从 BIGINT 改成了 VARCHAR(32)（主楼锚点是 "tpc"，不是数字），
存量表不改的话：
  * SQLite 会把 'tpc' 塞进 INTEGER 列（列类型亲和性）→ 读回来是整数，
    'tpc' 变成 0，楼层标识丢失；
  * PostgreSQL 会直接报 "invalid input syntax for type bigint"。

所以这里做一次幂等的列类型迁移：把 pid 列改成 VARCHAR(32)。
"""
from __future__ import annotations

import asyncio
import sqlite3
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parent.parent
if str(_ROOT) not in sys.path:
    sys.path.insert(0, str(_ROOT))

from sqlalchemy import text  # noqa: E402

from config.db_config import resolve_config_db_type  # noqa: E402
from database.db_session import get_async_engine  # noqa: E402

#: 需要迁移的表与列：(表名, 列名, 新类型)
MIGRATIONS = [
    ("t66y_comment", "pid", "VARCHAR(32)"),
    ("t66y_image", "pid", "VARCHAR(32)"),
]


def _sqlite_db_path() -> str | None:
    """sqlite 数据库文件路径（当实际使用的方言是 sqlite 时）。"""
    db_type = (resolve_config_db_type() or "").lower()
    if db_type not in ("sqlite", "sqlite3"):
        return None
    import config

    raw = getattr(config, "SQLITE_DB_PATH", "") or "database/sqlite_tables.db"
    p = Path(raw)
    if not p.is_absolute():
        p = _ROOT / p
    return str(p) if p.exists() else None


def _column_definition(ddl: str, column: str) -> str:
    """从 CREATE TABLE 语句里取出某一列的类型定义。"""
    import re

    m = re.search(rf"^\s*{re.escape(column)}\s+([A-Za-z]+(?:\(\d+\))?)", ddl, re.M)
    return m.group(1) if m else ""


def _migrate_sqlite_file(db_path: str) -> int:
    """SQLite：读出原表 DDL → 改列类型 → 建新表 → 拷数据 → 换名。"""
    changed = 0
    conn = sqlite3.connect(db_path)
    try:
        for table, column, new_type in MIGRATIONS:
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not row:
                continue
            ddl = row[0]
            # 判断该列是否已经是目标类型（要精确匹配列定义，
            # 不能用 "varchar(32) in ddl" —— 别的列也可能叫 varchar(32)）
            col_def = _column_definition(ddl, column)
            if col_def.upper().startswith(new_type.upper()):
                continue  # 已经是目标类型

            cur = conn.execute(f"SELECT * FROM {table}")
            cols = [d[0] for d in cur.description]
            rows = cur.fetchall()
            cur.close()

            new_ddl = ddl
            for old_type in ("BIGINT", "INTEGER", "INT"):
                new_ddl = new_ddl.replace(
                    f"{column} {old_type} ", f"{column} {new_type} "
                )
            if new_ddl == ddl:
                continue  # 没匹配到需要替换的类型
            conn.execute(f"ALTER TABLE {table} RENAME TO {table}_old_migrate")
            conn.execute(new_ddl)
            placeholders = ", ".join("?" for _ in cols)
            col_list = ", ".join(cols)
            for r in rows:
                vals = list(r)
                vals[cols.index(column)] = (
                    str(vals[cols.index(column)]) if vals[cols.index(column)] is not None else None
                )
                conn.execute(f"INSERT INTO {table} ({col_list}) VALUES ({placeholders})", vals)
            conn.execute(f"DROP TABLE {table}_old_migrate")
            conn.commit()
            print(f"[t66y] {table}.{column} → {new_type}（迁移 {len(rows)} 行）")
            changed += 1
    finally:
        conn.close()
    return changed


async def _migrate_async_dialect() -> int:
    """非 SQLite 方言：直接 ALTER COLUMN。"""
    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return 0
    changed = 0
    try:
        async with engine.begin() as conn:
            for table, column, new_type in MIGRATIONS:
                await conn.execute(text(
                    f"ALTER TABLE {table} ALTER COLUMN {column} TYPE {new_type}"
                ))
                print(f"[t66y] {table}.{column} → {new_type}")
                changed += 1
    finally:
        await engine.dispose()
    return changed


def migrate() -> int:
    db_path = _sqlite_db_path()
    if db_path and Path(db_path).exists():
        return _migrate_sqlite_file(db_path)
    return asyncio.run(_migrate_async_dialect())


if __name__ == "__main__":
    n = migrate()
    print(f"迁移完成，改动 {n} 处")
