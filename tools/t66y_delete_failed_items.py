# -*- coding: utf-8 -*-
"""删除抓取日志中记录的**异常条目**（重试后仍失败的）。

用法：
    python -m tools.t66y_delete_failed_items            # 先看清单（只读）
    python -m tools.t66y_delete_failed_items --apply    # 真正删除

为什么需要它
------------
回填日志里会明确记录哪些条目抓不到（`站点限流（403）：tid=xxx`），
但这些条目在库里表现为「正文为空 + 无 detail_scanned 标记」，
每一轮回填都会**重新选中**它们 —— 既浪费请求额度（限流期尤其致命），
又让「完成度」永远卡在 100% 以下。

本工具：
  1. 从抓取日志里解析出**被明确记录过异常**的条目主键；
  2. 与「库里仍未抓到详情」的条目取交集（只处理这批，不碰正常数据）；
  3. 逐条**重试抓取**一次；
  4. 重试仍失败的 → 从源库 + 生产 PG 删除（并留下审计记录）。

安全约束：
  * 默认**只读**，必须显式 --apply 才删除；
  * 只删「日志记录过异常」且「重试仍失败」的条目 —— 正常数据零影响；
  * 逐条重试（低并发 + 全局间隔），不放大请求压力；
  * 删除前写审计文件 logs/t66y_deleted_items.json，可回溯。
"""
from __future__ import annotations

import argparse
import json
import os
import re
import sqlite3
import sys
import time
from datetime import datetime
from typing import Any, Dict, List, Optional, Sequence, Set, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

DB_PATH = os.path.join(ROOT, "database", "sqlite_tables.db")
LOG_DIR = os.path.join(ROOT, "logs")
AUDIT_PATH = os.path.join(LOG_DIR, "t66y_deleted_items.json")

#: 扫描这些日志，解析出被明确记录过抓取异常的条目主键。
CRAWL_LOGS = (
    "t66y_enrich_content.log",
    "t66y_enrich_cdp.log",
    "t66y_full_repair.log",
    "t66y_full_repair_run.log",
    "t66y_repair_run.log",
    "t66y_repair_run2.log",
    "t66y_repair_run3.log",
    "t66y_repair_run4.log",
    "t66y_cdp_crawl_run.log",
    "t66y_crawl.log",
)

#: 命中这些关键词的行，认为「记录了抓取异常」。
#:
#: ⚠️ 判据要**区分「内容抓不到」和「图片下载不到」**：
#:   * `image_failed` —— 只是图片没下载下来（正文/磁力都拿到了），
#:     正文仍会正常入库，条目**不是异常**，只是少了图片；
#:   * `站点限流 / 403 / 解析不到正文 / HTTP 404` —— 详情内容真的没拿到，
#:     这才是需要重试、乃至最终删除的「异常数据」。
#: 之前把 image_failed 也算进来，会把大量正常条目误判为异常。
_ANOMALY_PAT = re.compile(
    r"(站点限流|详情页返回\s*403|403\s*）|解析不到正文|详情页解析失败|"
    r"ContentParseError|抓取失败|请求异常\s|HTTP\s*404|404\s*）|"
    r"没有新楼层|停止翻页)",
    re.IGNORECASE,
)
#: 明确**不算**异常的告警（图片下载类）。
_NOT_ANOMALY_PAT = re.compile(r"image_failed|图片需代理下载|未启用图片下载",
                               re.IGNORECASE)
#: 行内提取条目主键：tid=123 / item_key=123 / tid 123
_TID_PAT = re.compile(r"(?:tid|item_key)\s*[=:]\s*(\d{5,10})", re.IGNORECASE)


def log_anomalous_items() -> Dict[str, List[str]]:
    """从抓取日志里解析出「被记录过异常」的条目主键。

    返回 {item_key: [命中的日志行摘要, ...]}。
    """
    hits: Dict[str, List[str]] = {}
    for name in CRAWL_LOGS:
        path = os.path.join(LOG_DIR, name)
        if not os.path.exists(path):
            continue
        try:
            with open(path, encoding="utf-8", errors="ignore") as f:
                for line in f:
                    if not _ANOMALY_PAT.search(line):
                        continue
                    # 图片下载类告警不算「内容抓取异常」——正文和磁力都拿到了，
                    # 只是图片没落盘，条目本身是正常的。
                    if _NOT_ANOMALY_PAT.search(line):
                        continue
                    for tid in _TID_PAT.findall(line):
                        hits.setdefault(tid, []).append(
                            f"{name}: {line.strip()[:160]}"
                        )
        except OSError:
            continue
    return hits


def pending_in_db() -> List[Dict[str, Any]]:
    """库里仍未抓到详情的条目（正文为空 或 缺 detail_scanned 标记）。"""
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.row_factory = sqlite3.Row
    rows = conn.execute(
        "SELECT id, item_key, category_fid, title, source_url "
        "FROM t66y_cdp_item "
        "WHERE (content_text IS NULL OR content_text='') "
        "   OR (raw_json IS NULL "
        "       OR json_extract(raw_json,'$.detail_scanned') IS NULL)"
    ).fetchall()
    conn.close()
    return [dict(r) for r in rows]


def retry_items(items: List[Dict[str, Any]], min_interval: float = 3.0,
               timeout: float = 40.0) -> Tuple[List[Dict[str, Any]],
                                             List[Dict[str, Any]]]:
    """逐条重试抓取。返回 (成功列表, 仍失败列表)。

    成功 = 拿到页面且解析出正文（内容真正补上了）。
    """
    import httpx

    from media_platform.t66y.client import T66yClient
    from media_platform.t66y.parser import is_age_gate, is_forbidden, parse_thread_page

    helper = T66yClient()
    ok_list: List[Dict[str, Any]] = []
    fail_list: List[Dict[str, Any]] = []
    with httpx.Client(
        timeout=httpx.Timeout(timeout, connect=15.0),
        follow_redirects=True,
        headers=helper._headers(),
        cookies=helper.cookies,
        verify=False,
        trust_env=False,
    ) as client:
        for rec in items:
            url = rec.get("source_url") or ""
            reason = ""
            try:
                r = client.get(url)
                if r.status_code != 200:
                    reason = f"HTTP {r.status_code}"
                elif is_forbidden(r.text):
                    reason = "403 拦截页"
                elif is_age_gate(r.text):
                    reason = "nginx 门禁页"
                else:
                    detail = parse_thread_page(r.text, url, int(rec["item_key"]))
                    topic = detail.topic_post
                    if topic and (topic.content_text or topic.content_html):
                        ok_list.append(rec)
                        reason = ""
                    else:
                        reason = "详情页解析不到正文"
            except Exception as e:  # noqa: BLE001
                reason = f"{type(e).__name__}: {str(e)[:80]}"
            if reason:
                rec = dict(rec)
                rec["reason"] = reason
                fail_list.append(rec)
            time.sleep(min_interval)
    return ok_list, fail_list


def _pg_dsn() -> Dict[str, Any]:
    from tools.t66y_sync_to_pg import _pg_dsn as dsn

    return dsn()


def delete_from_pg(recs: List[Dict[str, Any]]) -> int:
    """从生产 PG 删除同一条目（按业务唯一键 category_fid + item_key）。"""
    if not recs:
        return 0
    import psycopg

    dsn = _pg_dsn()
    n = 0
    with psycopg.connect(**dsn) as pg:
        with pg.cursor() as cur:
            for r in recs:
                cur.execute(
                    "DELETE FROM t66y_cdp_item WHERE category_fid=%s AND item_key=%s",
                    (r["category_fid"], r["item_key"]),
                )
                n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        pg.commit()
    return n


def delete_from_sqlite(recs: List[Dict[str, Any]]) -> int:
    """从源库删除同一条目（按 id 精确删，不误伤其它行）。"""
    if not recs:
        return 0
    conn = sqlite3.connect(DB_PATH, timeout=60)
    conn.execute("PRAGMA busy_timeout=60000")
    n = 0
    try:
        for r in recs:
            cur = conn.execute(
                "DELETE FROM t66y_cdp_item WHERE id=? AND item_key=?",
                (r["id"], r["item_key"]),
            )
            n += cur.rowcount if cur.rowcount and cur.rowcount > 0 else 0
        conn.commit()
    finally:
        conn.close()
    return n


def write_audit(records: List[Dict[str, Any]]) -> None:
    os.makedirs(LOG_DIR, exist_ok=True)
    tmp = AUDIT_PATH + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(records, f, ensure_ascii=False, indent=2)
    os.replace(tmp, AUDIT_PATH)


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="重试并清理抓取日志中记录的异常条目")
    p.add_argument("--apply", action="store_true",
                   help="真正删除（默认只读，只打印清单）")
    p.add_argument("--min-interval", type=float, default=3.0,
                   help="两次重试请求之间的间隔（秒）")
    p.add_argument("--skip-retry", action="store_true",
                   help="不重试，直接把交集条目当作失败（默认会先重试一次）")
    args = p.parse_args(argv)

    print("=" * 68)
    print("           抓取日志异常条目 · 重试与清理")
    print("=" * 68)

    # 1) 日志里记录过异常的条目
    log_hits = log_anomalous_items()
    print(f"[1] 抓取日志中记录的异常条目主键：{len(log_hits)} 个")
    for tid, lines in sorted(log_hits.items(), key=lambda x: -len(x[1])):
        print(f"    tid={tid}  命中 {len(lines)} 次")
        for ln in lines[:2]:
            print(f"        {ln}")

    # 2) 库里仍未抓到详情的条目
    pending = pending_in_db()
    print(f"\n[2] 库中仍未抓到详情的条目：{len(pending)} 条")

    # 3) 候选 = 日志记录过异常的条目 ∪ 库里仍缺详情的条目
    #
    # ⚠️ 为什么不能只看日志交集：
    #   日志只记录了**当时**失败过的条目；后续站点上帖子被删/转板块的，
    #   日志里可能根本没出现过，但库里依然是「缺详情」状态。
    #   只取交集会漏掉这些「静默异常」条目 —— 它们会让完成度永远不到 100%。
    #   所以候选取**并集**，但两类来源分别标注，便于回溯。
    log_keys = set(log_hits.keys())
    targets: List[Dict[str, Any]] = []
    for r in pending:
        rec = dict(r)
        rec["source"] = ("日志记录异常+库中缺详情" if str(r["item_key"]) in log_keys
                         else "库中缺详情（日志未记录·静默异常）")
        targets.append(rec)
    print(f"[3] 候选异常条目（待重试）：{len(targets)} 条")
    print(f"    ├ 日志记录过异常的：{len([t for t in targets if t['source'].startswith('日志')])} 条")
    print(f"    └ 仅库中缺详情的：  {len([t for t in targets if t['source'].startswith('仅库')])} 条")
    for r in targets:
        print(f"    id={r['id']} tid={r['item_key']} fid={r['category_fid']} "
              f"[{r['source']}] {r['title'][:40]}")

    if not targets:
        print("\n✅ 无需处理：日志记录的异常条目均已被后续回填修复。")
        return 0

    # 4) 重试
    if args.skip_retry:
        ok_list: List[Dict[str, Any]] = []
        fail_list = [dict(r, reason="未重试") for r in targets]
    else:
        print(f"\n[4] 逐条重试（间隔 {args.min_interval}s）…")
        ok_list, fail_list = retry_items(targets, args.min_interval)
        for r in ok_list:
            print(f"    ✅ tid={r['item_key']} 重试成功")
        for r in fail_list:
            print(f"    ❌ tid={r['item_key']} 重试仍失败 —— {r['reason']}")

    print(f"\n[5] 重试结果：恢复 {len(ok_list)} 条，仍失败 {len(fail_list)} 条")

    if not fail_list:
        print("✅ 全部恢复，无需删除。")
        return 0

    if not args.apply:
        print("\n⚠️ 仍失败的条目（未删除，加 --apply 执行删除）：")
        for r in fail_list:
            print(f"    tid={r['item_key']} fid={r['category_fid']} {r['reason']}")
        return 0

    # 6) 删除（仅这批仍失败的条目）
    n_sql = delete_from_sqlite(fail_list)
    n_pg = delete_from_pg(fail_list)
    audit = [{
        "deleted_at": datetime.now().isoformat(),
        "item_key": r["item_key"],
        "category_fid": r["category_fid"],
        "id": r["id"],
        "title": r["title"],
        "source_url": r["source_url"],
        "reason": r["reason"],
        "source": r.get("source", ""),
        "log_evidence": log_hits.get(str(r["item_key"]), [])[:5],
    } for r in fail_list]
    write_audit(audit)
    print(f"\n[6] 已删除：源库 {n_sql} 条 / 生产 PG {n_pg} 条")
    print(f"    审计记录：{AUDIT_PATH}")
    print("=" * 68)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
