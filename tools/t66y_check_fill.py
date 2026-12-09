# -*- coding: utf-8 -*-
"""校验补齐抓取的数据质量。

用法：
    python -m tools.t66y_check_fill            # 校验最近一轮补齐
    python -m tools.t66y_check_fill --since "2026-12-10 00:44:00"
"""
from __future__ import annotations

import argparse
import os
import sqlite3
import sys

DEFAULT_SRC = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))),
    "database", "sqlite_tables.db",
)


def main(argv=None) -> int:
    p = argparse.ArgumentParser(description="校验补齐抓取的数据质量")
    p.add_argument("--src", default=DEFAULT_SRC, help="本地 SQLite 路径")
    p.add_argument("--since", default="2026-12-10 00:44:00",
                   help="校验起点时间（crawled_at >=）")
    args = p.parse_args(argv)

    conn = sqlite3.connect(args.src, timeout=60)
    conn.row_factory = sqlite3.Row
    since = args.since

    total = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE crawled_at >= ?", (since,)
    ).fetchone()[0]
    if not total:
        print(f"⚠ {since} 之后没有数据")
        return 0

    print(f"=== 补齐数据质量（crawled_at >= {since}）===")
    print(f"  总数: {total:,}")

    checks = [
        ("正文为空", "content_text IS NULL OR content_text = ''"),
        ("详情未标记 detail_scanned",
         "raw_json IS NULL OR json_extract(raw_json,'$.detail_scanned') IS NULL"),
        ("published_ts 无效", "published_ts IS NULL OR published_ts = 0"),
        ("source_url 为空", "source_url IS NULL OR source_url = ''"),
        ("title 为空", "title IS NULL OR title = ''"),
    ]
    bad = 0
    for label, cond in checks:
        n = conn.execute(
            f"SELECT COUNT(*) FROM t66y_cdp_item "
            f"WHERE crawled_at >= ? AND ({cond})", (since,)
        ).fetchone()[0]
        bad += n
        print(f"  {label}: {n}")

    dup = conn.execute(
        "SELECT category_fid, item_key, COUNT(*) c FROM t66y_cdp_item "
        "WHERE crawled_at >= ? GROUP BY category_fid, item_key HAVING c > 1",
        (since,),
    ).fetchall()
    print(f"  重复条目: {len(dup)}")
    for d in dup[:5]:
        print(f"      fid={d['category_fid']} item_key={d['item_key']} × {d['c']}")

    print("\n=== 正文长度分布 ===")
    rows = conn.execute(
        "SELECT CASE WHEN length(content_text) < 100 THEN '短 (<100)' "
        "            WHEN length(content_text) < 500 THEN '中 (100-500)' "
        "            ELSE '长 (>=500)' END AS bucket, COUNT(*) AS c "
        "FROM t66y_cdp_item WHERE crawled_at >= ? AND length(coalesce(content_text,'')) > 0 "
        "GROUP BY bucket ORDER BY bucket", (since,)
    ).fetchall()
    for r in rows:
        print(f"    {r['bucket']}: {r['c']} 条")

    magnet = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE crawled_at >= ? "
        "AND json_extract(raw_json,'$.magnet_links') IS NOT NULL", (since,)
    ).fetchone()[0]
    print(f"\n  含磁力链接的条目: {magnet}")

    print("\n=== 按板块分布 ===")
    for r in conn.execute(
        "SELECT category_fid, COUNT(*) c FROM t66y_cdp_item "
        "WHERE crawled_at >= ? GROUP BY category_fid ORDER BY c DESC", (since,)
    ):
        print(f"    fid={r['category_fid']}: {r['c']} 条")

    print("\n=== 发帖时间范围（确认补的是历史帖）===")
    r = conn.execute(
        "SELECT MIN(published_at), MAX(published_at) FROM t66y_cdp_item "
        "WHERE crawled_at >= ? AND published_at IS NOT NULL", (since,)
    ).fetchone()
    print(f"    最早 {r[0]}  /  最晚 {r[1]}")

    ok = bad == 0 and not dup
    print("\n" + ("✅ 全部质量检查通过" if ok else f"❌ 发现 {bad} 条异常"))
    conn.close()
    return 0 if ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
