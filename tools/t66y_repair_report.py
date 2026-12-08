# -*- coding: utf-8 -*-
"""全量回填的实测汇总：抓取总数 / 成功修复数 / 仍失败项及原因。"""
import json
import os
import sqlite3
import sys
from collections import Counter

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DB = os.path.join(ROOT, "database", "sqlite_tables.db")
LOG_DIR = os.path.join(ROOT, "logs")


def parse_logs():
    """从两个通道的日志里统计失败原因分布。"""
    reasons = Counter()
    for name in ("t66y_full_repair.log", "t66y_enrich_cdp.log"):
        p = os.path.join(LOG_DIR, name)
        if not os.path.exists(p):
            continue
        with open(p, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "HTTP×" in line or "失败原因 TOP" in line:
                    for part in line.split("：")[-1].split("|"):
                        part = part.strip()
                        if "×" in part:
                            k, v = part.split("×")[0].strip(), part.split("×")[1].strip()
                            try:
                                reasons[k] += int(v)
                            except ValueError:
                                pass
                if "解析失败" in line:
                    reasons["详情页解析不到正文"] += 1
                if "限流" in line and "退避" in line:
                    reasons["站点限流(403)退避次数"] += 1
    return reasons


def main() -> None:
    conn = sqlite3.connect(DB, timeout=60)
    total = conn.execute("SELECT COUNT(*) FROM t66y_cdp_item").fetchone()[0]
    scanned = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE raw_json IS NOT NULL "
        "AND json_extract(raw_json,'$.detail_scanned') IS NOT NULL"
    ).fetchone()[0]
    has_text = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE content_text IS NOT NULL "
        "AND content_text<>''").fetchone()[0]
    has_img = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE image_urls IS NOT NULL "
        "AND json_array_length(image_urls)>0").fetchone()[0]
    has_mag = 0
    no_mag = 0
    hard_fail = 0
    for (rj, ct) in conn.execute(
        "SELECT raw_json, content_text FROM t66y_cdp_item "
        "WHERE raw_json IS NOT NULL AND json_extract(raw_json,'$.detail_scanned') IS NOT NULL"
    ):
        try:
            d = json.loads(rj)
        except Exception:
            continue
        if d.get("magnet_links"):
            has_mag += 1
        else:
            no_mag += 1
        if not ct:
            hard_fail += 1
    # 本次任务已处理的条目数（从日志的批统计累加）
    processed = 0
    p = os.path.join(LOG_DIR, "t66y_full_repair.log")
    if os.path.exists(p):
        with open(p, encoding="utf-8", errors="ignore") as f:
            for line in f:
                if "已处理" in line and "已修复" in line:
                    try:
                        processed = max(processed, int(
                            line.split("已处理")[1].split("|")[0].strip().replace(",", "")))
                    except Exception:
                        pass
    conn.close()

    print("=" * 64)
    print("                草榴详情层全量回填 · 实测汇总")
    print("=" * 64)
    print(f"【范围】目标帖子总数              {total:,}")
    print(f"【进度】已确认详情(detail_scanned) {scanned:,}  ({scanned/total*100:.2f}%)")
    print(f"        └ 本次任务已处理          {processed:,}")
    print(f"【结果】成功修复（已回填正文）     {has_text:,}")
    print(f"        └ 确认有磁力              {has_mag:,}")
    print(f"        └ 确认无磁力（该帖确实无） {no_mag:,}")
    print(f"        └ 含图片                  {has_img:,}")
    print(f"【待办】仍需回填                  {total - scanned:,}")
    print()
    print("【仍失败项及原因】")
    reasons = parse_logs()
    if reasons:
        for k, v in reasons.most_common():
            print(f"    {v:>8,}  {k}")
    else:
        print("    （日志无失败记录）")
    print(f"    {hard_fail:>8,}  硬失败（已抓到详情页但解析不出正文）")
    print()
    print("【仍需回填条目的构成（按原因归类）】")
    print(f"    {total - scanned - hard_fail:>8,}  未开始/未完成（站点限流期间未取到）")
    print("=" * 64)


if __name__ == "__main__":
    main()
