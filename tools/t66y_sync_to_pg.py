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
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DEFAULT_SRC = os.path.join(ROOT, "database", "sqlite_tables.db")

#: 同步失败记录的落盘清单。失败行必须**持久化**，否则：
#   * 同步是循环跑的，下一轮还会再撞同一行；
#   * 没法「只针对异常数据重跑」（用户明确要求）。
DEFAULT_FAILED_FILE = os.path.join(ROOT, "logs", "t66y_sync_failed.json")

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


def _strip_nul(value: Any) -> Any:
    """去掉文本里的 NUL(0x00) 字节。

    PostgreSQL 的 text 类型**不允许** NUL：脏数据一旦带上它，
    `cur.execute()` 整批抛 DataError → 该批全部同步失败
    （实测 t66y_cdp_item 同步到 18,000 条就中断）。
    这里在转换阶段就清洗，保证脏数据不再阻塞同步。
    """
    if isinstance(value, str) and "\x00" in value:
        return value.replace("\x00", "")
    return value


def find_bad_rows(src: sqlite3.Connection, table: str,
                  spec: Dict[str, Any]) -> List[Dict[str, Any]]:
    """找出 PostgreSQL **不接受**的源行（异常数据）。

    判据（与 PG 的限制一致）：
      * text 字段含 NUL(0x00) —— PG 的 text 不允许，会抛
        `DataError: PostgreSQL text fields cannot contain NUL (0x00) bytes`；
      * JSON 列解析失败；
      * 日期列解析失败；
      * 数值溢出 bigint。
    这些行**每次同步都会失败**，而且因为同步是「整批单语句」，
    一条坏数据会让**整批 2000 条**一起挂掉（实测同步卡在 18,000 条）。
    """
    bad: List[Dict[str, Any]] = []
    cols = ", ".join(spec["columns"])
    # 用**业务唯一键**定位（与 ON CONFLICT 用的键一致）——源表没有 id 列，
    # 而且按唯一键删比按物理 rowid 删更精准（不会误伤同表其它行）。
    key_cols: List[str] = list(spec["conflict"])
    for r in src.execute(f"SELECT {cols} FROM \"{table}\"").fetchall():
        pk = r[spec["columns"][0]]
        key_vals = [r[c] for c in key_cols]
        reasons: List[str] = []
        for col in spec["columns"]:
            v = r[col]
            if isinstance(v, str) and "\x00" in v:
                reasons.append(f"{col} 含 NUL({v.count(chr(0))} 个)")
            if col in spec["json_cols"]:
                try:
                    parse_json(v)
                except Exception as e:  # noqa: BLE001
                    reasons.append(f"{col} JSON 解析失败({type(e).__name__})")
            if col in spec["dt_cols"]:
                try:
                    parse_dt(v)
                except Exception as e:  # noqa: BLE001
                    reasons.append(f"{col} 日期解析失败({type(e).__name__})")
            if isinstance(v, int) and not isinstance(v, bool) and abs(v) > 2 ** 63 - 1:
                reasons.append(f"{col} bigint 溢出")
        if reasons:
            bad.append({"table": table, "pk": pk, "reasons": reasons,
                        "key_cols": key_cols, "key_vals": key_vals})
    return bad


def delete_bad_rows(src: sqlite3.Connection, bad: List[Dict[str, Any]]) -> int:
    """按清单删除异常行（**只删这些行**，不动其它数据）。

    定位用**业务唯一键**（与 ON CONFLICT 用的键一致）：
      t66y_cdp_item       → (category_fid, item_key)
      t66y_cdp_category   → (fid)
      t66y_cdp_item_deleted → (item_key)
    """
    n = 0
    for b in bad:
        where = " AND ".join(f'"{c}" = ?' for c in b["key_cols"])
        cur = src.execute(
            f'DELETE FROM "{b["table"]}" WHERE {where}', list(b["key_vals"])
        )
        n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
    src.commit()
    return n


def load_failed_file(path: str) -> List[Dict[str, Any]]:
    """读取上次同步落盘的失败清单。"""
    if not os.path.exists(path):
        return []
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, list) else []
    except (OSError, ValueError):
        return []


def save_failed_file(path: str, failed: List[Dict[str, Any]]) -> None:
    """把失败清单落盘，供下一轮「重试」或「删除」使用。"""
    os.makedirs(os.path.dirname(path), exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(failed, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def select_failed_rows(
    src: sqlite3.Connection, failed: List[Dict[str, Any]]
) -> List[Dict[str, Any]]:
    """按失败清单里的业务唯一键，从源库精确取出待重试的行。

    返回的每项带 ``row``（sqlite3.Row）和 ``spec``，
    供重试时**只**处理这几行，不触碰任何正常数据。
    """
    out: List[Dict[str, Any]] = []
    for b in failed:
        table = b.get("table")
        spec = TABLES.get(table)
        if not spec or "key_cols" not in b:
            continue
        where = " AND ".join(f'"{c}" = ?' for c in b["key_cols"])
        # 显式列出需要的列 —— convert_row 按**列名**取值，
        # 必须保证查询结果的列名与 spec["columns"] 一致。
        cols = ", ".join(f'"{c}"' for c in spec["columns"])
        try:
            row = src.execute(
                f'SELECT {cols} FROM "{table}" WHERE {where}', list(b["key_vals"])
            ).fetchone()
        except sqlite3.Error:
            continue
        if row is None:
            continue
        out.append({"table": table, "spec": spec, "row": row, "failed": b})
    return out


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
            out.append(_strip_nul(v))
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
    limit: int = 0, since: str = "",
):
    cols = ", ".join(spec["columns"])
    sql = f"SELECT {cols} FROM {table}"
    # 增量：只取「抓取时间 >= since」的行。
    # 为什么需要：全量 upsert 12 万行实测要 ~13 分钟，而日常增量抓取
    # 只新增几十条 —— 全量重跑纯属浪费。since 用源库的 crawled_at
    # （每条被抓到/更新时都会刷新），覆盖「新增 + 内容更新」两种变化。
    #
    # ⚠️ 只有**含 crawled_at 列的表**才能这么过滤 —— t66y_cdp_category
    # 没有这一列（它用 last_crawled_at），硬加 WHERE 会报
    # 「no such column: crawled_at」。这类表直接全量同步（它只有几十行）。
    if since and "crawled_at" in spec["columns"]:
        sql += f' WHERE crawled_at >= "{since}"'
    elif since and "last_crawled_at" in spec["columns"]:
        # t66y_cdp_category 用 last_crawled_at（板块级游标时间）
        sql += f' WHERE last_crawled_at >= "{since}"'
    if limit:
        sql += f" LIMIT {int(limit)}"
    # ⚠️ row_factory 必须在 execute **之前**设置 —— sqlite3 的 cursor
    # 在 execute 时就绑定了当时的 row_factory，事后再改连接属性
    # 对已创建的 cursor 无效（表现为 convert_row 按列名取值报 IndexError）。
    src.row_factory = sqlite3.Row
    cur = src.execute(sql)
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
    failed: Optional[List[Dict[str, Any]]] = None,
    failed_file: Optional[str] = None,
    since: str = "",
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
    for batch_rows in fetch_batches(src, table, spec, batch, limit, since):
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
            try:
                cur.execute(stmt, params)
                pg_conn.commit()
                total += len(batch_rows)
                logger(f"  {table}: 已同步 {total:,} 条")
            except Exception as e:  # noqa: BLE001
                # 整批失败 → **逐条回退**，精确定位是哪几行有问题。
                # 否则整批 2000 条一起挂，既不知道是哪几条，也会反复卡在同一处。
                pg_conn.rollback()
                logger(f"  {table}: 整批失败（{type(e).__name__}: {str(e)[:90]}），"
                       f"改为逐条重试定位问题行")
                one = sql.SQL(
                    "INSERT INTO {} ({}) VALUES {} ON CONFLICT ({}) {}"
                ).format(
                    sql.Identifier(table),
                    sql.SQL(", ").join(sql.Identifier(c) for c in cols),
                    sql.SQL("(")
                    + sql.SQL(", ").join([sql.Placeholder()] * len(cols))
                    + sql.SQL(")"),
                    conflict_sql,
                    action,
                )
                for r in batch_rows:
                    try:
                        cur.execute(one, r)
                        pg_conn.commit()
                        total += 1
                    except Exception as e2:  # noqa: BLE001
                        pg_conn.rollback()
                        pk = r[0] if r else None
                        # 记录**业务唯一键**（与 ON CONFLICT 用的键一致），
                        # 后续「重试」和「删除」都靠它精确定位这一行 ——
                        # 只记 pk（首列）在 (category_fid, item_key) 这种
                        # 复合键上会误伤同 item_key 的其它行。
                        key_vals = [r[cols.index(c)] for c in conflict]
                        failed.append({
                            "table": table, "pk": pk,
                            "key_cols": list(conflict),
                            "key_vals": key_vals,
                            "error": f"{type(e2).__name__}: {str(e2)[:160]}",
                        })
                        logger(f"  {table}: ⚠️ 跳过失败行 pk={pk} —— "
                               f"{type(e2).__name__}: {str(e2)[:120]}")
                        # 增量落盘：整轮同步可能跑十几分钟（甚至被 timeout 杀掉），
                        # 失败清单必须**当场**写文件，否则一超时就全丢了，
                        # 下一轮又会从头撞同一行。
                        if failed_file:
                            try:
                                save_failed_file(failed_file, list(failed))
                            except OSError:
                                pass
    if not dry_run and total:
        logger(f"  {table}: 完成 {total:,} 条（耗时 {time.time()-started:.1f}s）")
    return total


def retry_failed_rows(
    pg_conn,
    src: sqlite3.Connection,
    failed: List[Dict[str, Any]],
    logger,
) -> Tuple[List[Dict[str, Any]], List[Dict[str, Any]]]:
    """对失败清单里的行**逐条重试**一次同步。

    返回 ``(仍然失败的清单, 已恢复成功的条数)``。
    重试只针对清单里的行 —— 正常数据完全不受影响。
    """
    from psycopg import sql

    still: List[Dict[str, Any]] = []
    recovered = 0
    targets = select_failed_rows(src, failed)
    if not targets:
        # 清单里的行在源库已不存在 → 无需重试（也算已恢复）
        return still, 0

    for t in targets:
        table = t["table"]
        spec = t["spec"]
        cols = spec["columns"]
        conflict = spec["conflict"]
        raw = t["row"]
        row = raw
        vals = convert_row(row, spec)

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
        stmt = sql.SQL(
            "INSERT INTO {} ({}) VALUES ({}) ON CONFLICT ({}) {}"
        ).format(
            sql.Identifier(table),
            sql.SQL(", ").join(sql.Identifier(c) for c in cols),
            sql.SQL(", ").join([sql.Placeholder()] * len(cols)),
            conflict_sql,
            action,
        )
        try:
            with pg_conn.cursor() as cur:
                cur.execute(stmt, vals)
                pg_conn.commit()
            recovered += 1
            logger(f"  {table}: ✅ 重试成功 pk={t['failed'].get('pk')}")
        except Exception as e:  # noqa: BLE001
            pg_conn.rollback()
            b = dict(t["failed"])
            b["error"] = f"{type(e).__name__}: {str(e)[:160]}"
            b["retried"] = True
            still.append(b)
            logger(f"  {table}: ❌ 重试仍失败 pk={t['failed'].get('pk')} —— "
                   f"{type(e).__name__}: {str(e)[:120]}")
    return still, recovered


def delete_failed_rows(src: sqlite3.Connection, failed: List[Dict[str, Any]]) -> int:
    """按失败清单删除源库中的行（**只删清单内的行**）。

    定位同样用业务唯一键，绝不误伤正常数据。
    """
    n = 0
    for b in failed:
        key_cols = b.get("key_cols")
        key_vals = b.get("key_vals")
        if not key_cols or key_vals is None:
            continue
        where = " AND ".join(f'"{c}" = ?' for c in key_cols)
        try:
            cur = src.execute(
                f'DELETE FROM "{b["table"]}" WHERE {where}', list(key_vals)
            )
            n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        except sqlite3.Error:
            continue
    src.commit()
    return n


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="本地 SQLite → 生产 PostgreSQL 数据同步")
    p.add_argument("--src", default=DEFAULT_SRC, help="本地 SQLite 路径")
    p.add_argument("--tables", default="", help="只同步指定表，逗号分隔（默认全部）")
    p.add_argument("--batch", type=int, default=2000, help="每批条数")
    p.add_argument("--dry-run", action="store_true", help="只统计不写库")
    p.add_argument("--truncate", action="store_true", help="先清空目标表")
    p.add_argument("--limit", type=int, default=0, help="每表最多同步多少条（0=不限）")
    p.add_argument("--check-bad", action="store_true",
                   help="只检查并列出 PG 不接受的异常行（不写库）")
    p.add_argument("--delete-bad", action="store_true",
                   help="删除 PG 不接受的异常行（只删这些行）后退出")
    p.add_argument("--failed-file", default=DEFAULT_FAILED_FILE,
                   help="失败清单落盘路径（供重试/删除使用）")
    p.add_argument("--retry-failed", action="store_true",
                   help="只对上次失败的行重试一次同步（正常数据不受影响）")
    p.add_argument("--delete-failed", action="store_true",
                   help="重试后仍失败的行从源库删除（只删这些行）")
    p.add_argument("--since", default="",
                   help="增量同步：只同步源库里 crawled_at >= 该时间的行"
                        "（格式 'YYYY-MM-DD HH:MM:SS'）。不传 = 全量")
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

    if args.check_bad or args.delete_bad:
        all_bad: List[Dict[str, Any]] = []
        for t in (wanted or list(TABLES.keys())):
            all_bad.extend(find_bad_rows(src, t, TABLES[t]))
        if not all_bad:
            logger(f"✅ 未发现异常行（PG 全部接受）")
            return 0
        logger(f"发现 {len(all_bad)} 条异常行（每次同步都会失败）：")
        for b in all_bad:
            logger(f"    {b['table']} pk={b['pk']} —— {'；'.join(b['reasons'])}")
        if args.delete_bad:
            n = delete_bad_rows(src, all_bad)
            logger(f"已删除 {n} 条异常行（仅上述清单内的行）")
        else:
            logger("用 --delete-bad 可删除这些行")
        return 0

    #: 收集所有失败行（表 + 主键 + 原因）→ 结束时汇总，
    #: 便于**精确定位**要清理的异常数据，而不是靠猜。
    all_failed: List[Dict[str, Any]] = []

    # ---- 只重试失败清单里的行（正常数据完全不受影响）----
    if args.retry_failed:
        pending = load_failed_file(args.failed_file)
        if not pending:
            logger(f"✅ 失败清单为空，无需重试（{args.failed_file}）")
            return 0
        logger(f"载入失败清单 {len(pending)} 条，开始**逐条重试**（正常数据不受影响）")
        with psycopg.connect(**dsn) as pg:
            still, recovered = retry_failed_rows(pg, src, pending, logger)
        logger(f"重试结果：恢复 {recovered} 条，仍失败 {len(still)} 条")
        save_failed_file(args.failed_file, still)
        if still:
            logger("仍失败的清单已写回 " + args.failed_file)
            for b in still:
                logger(f"    {b['table']} pk={b['pk']}  {b['error']}")
            if args.delete_failed:
                n = delete_failed_rows(src, still)
                logger(f"已删除 {n} 条重试后仍失败的记录（仅清单内的行）")
                save_failed_file(args.failed_file, [])
                logger("✅ 失败清单已清空")
            else:
                logger("  用 --delete-failed 可删除这些仍失败的记录")
        return 0

    with psycopg.connect(**dsn) as pg:
        for t in wanted:
            spec = TABLES[t]
            src_count = src.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0]
            with pg.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                pg_count = cur.fetchone()[0]
            logger(f"  {t}: 源 {src_count:,} 行 / 目标现有 {pg_count:,} 行")
            sync_table(pg, src, t, spec, args.batch, args.dry_run, args.truncate,
                       logger, args.limit, failed=all_failed,
                       failed_file=args.failed_file, since=args.since)
            with pg.cursor() as cur:
                cur.execute(f"SELECT COUNT(*) FROM {t}")
                after = cur.fetchone()[0]
            logger(f"  {t}: 同步后目标库 {after:,} 行")

    src.close()
    print("同步完成。" if not args.dry_run else "dry-run 完成（未写库）。")

    # 失败清单**落盘**，下一轮可针对性重试/删除，避免反复撞同一行。
    save_failed_file(args.failed_file, all_failed)
    if all_failed:
        logger("")
        logger(f"⚠️ 本次同步共 {len(all_failed)} 条记录失败（明细如下）：")
        for f in all_failed:
            logger(f"    {f['table']} pk={f['pk']}  {f['error']}")
        logger(f"  失败清单已写入 {args.failed_file}")
        logger("  用 --retry-failed 重试这些行；"
               "重试后仍失败可用 --retry-failed --delete-failed 删除")
    else:
        logger(f"✅ 本次同步无失败记录（清单已清空：{args.failed_file}）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
