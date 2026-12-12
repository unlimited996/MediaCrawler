# -*- coding: utf-8 -*-
"""t66y_cdp_* 表的轻量 schema 迁移（加列 / 建表）。

`create_tables` 只负责「表不存在时创建」，已存在的表不会改结构。
本项目开发期多次给 t66y_cdp_item / t66y_cdp_category 加字段，
这里做一次幂等的列补齐（SQLite 重建表 / 其它方言 ALTER TABLE ADD COLUMN）。

新增列：
  t66y_cdp_category : cate_id INTEGER, cate_name TEXT
  t66y_cdp_item     : cate_id INTEGER, cate_name TEXT, tags JSON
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

#: 表 → [(列名, 目标类型, 完整列定义)]
MIGRATIONS = {
    "t66y_cdp_category": [
        ("cate_id", "INTEGER", "cate_id INTEGER DEFAULT 0"),
        ("cate_name", "TEXT", "cate_name TEXT"),
        ("last_page", "INTEGER", "last_page INTEGER DEFAULT 0"),
        ("list_complete", "BOOLEAN", "list_complete BOOLEAN DEFAULT 0"),
    ],
    "t66y_cdp_item": [
        ("cate_id", "INTEGER", "cate_id INTEGER DEFAULT 0"),
        ("cate_name", "TEXT", "cate_name TEXT"),
        ("tags", "JSON", "tags JSON"),
        # 2026-12-12：正文视频直链。站点把视频内嵌在正文里
        # （`<video src='...mp4'>`），不单独存的话详情页只剩兜底文案
        # 「您的浏览器不支持 video 标签」，也无法登记 S3 转储。
        ("video_urls", "JSON", "video_urls JSON"),
    ],
}


def _sqlite_path() -> str | None:
    db_type = (resolve_config_db_type() or "").lower()
    if db_type not in ("sqlite", "sqlite3"):
        return None
    import config

    raw = getattr(config, "SQLITE_DB_PATH", "") or "database/sqlite_tables.db"
    p = Path(raw)
    if not p.is_absolute():
        p = _ROOT / p
    return str(p) if p.exists() else None


def _existing_columns(conn: sqlite3.Connection, table: str) -> set:
    try:
        return {r[1] for r in conn.execute(f"PRAGMA table_info({table})")}
    except sqlite3.Error:
        return set()


def _migrate_sqlite(db_path: str) -> int:
    """SQLite：缺列就重建表（ALTER TABLE ADD COLUMN 在 SQLite 也支持，优先用它）。"""
    changed = 0
    conn = sqlite3.connect(db_path)
    try:
        for table, cols in MIGRATIONS.items():
            row = conn.execute(
                "SELECT sql FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone()
            if not row:
                continue
            have = _existing_columns(conn, table)
            for name, _typ, ddl in cols:
                if name in have:
                    continue
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {ddl}")
                print(f"[t66y] {table}.{name} 已添加")
                changed += 1
        conn.commit()
    finally:
        conn.close()
    return changed


async def _migrate_async() -> int:
    """非 SQLite：ALTER TABLE ADD COLUMN。"""
    engine = get_async_engine(resolve_config_db_type())
    if engine is None:
        return 0
    changed = 0
    try:
        async with engine.begin() as conn:
            for table, cols in MIGRATIONS.items():
                for name, _typ, ddl in cols:
                    await conn.execute(text(f"ALTER TABLE {table} ADD COLUMN IF NOT EXISTS {ddl}"))
                    print(f"[t66y] {table}.{name} 已确保存在")
                    changed += 1
    finally:
        await engine.dispose()
    return changed


def migrate() -> int:
    db_path = _sqlite_path()
    if db_path:
        return _migrate_sqlite(db_path)
    return asyncio.run(_migrate_async())


if __name__ == "__main__":
    n = migrate()
    print(f"迁移完成，改动 {n} 处")
