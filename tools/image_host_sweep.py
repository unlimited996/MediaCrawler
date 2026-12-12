# -*- coding: utf-8 -*-
"""图片备份队列的「域名可达性」双向批处理。

两个方向，**分别执行、互不干扰**：

  方向一 `pending2failed`
      待备份里，**本地直连与代理都访问不了**的域名 → 整批移入失败列表。
      判定为「失效」= 连不上（DNS 失败 / 拒绝连接 / 超时 / TLS 失败 / 协议错误）。

  方向二 `failed2pending`
      失败里，**经代理可以访问**的域名 → 整批转回待备份（重试计数清零、立即到期）。
      只要代理通就算可访问，不要求本地也通 —— 这类图当初就是被本地出口卡住的。

判定优先级与顺序（这是本工具的核心约定）
----------------------------------------
对每个**域名**取一条代表 URL，按固定顺序探测：

    1. 本地直连（trust_env=False，不继承系统代理）
       ├─ 通 → 结论：可用（local）。**不再探测代理**（省时间、不占代理带宽）
       └─ 不通 → 进入 2
    2. 代理（FETCH_PROXY / fetch_proxy.proxy_url()）
       ├─ 通 → 结论：可用（proxy）
       └─ 不通 → 结论：失效（dead）

为什么「先本地后代理」而不是反过来：
  * 本地不占代理带宽、延迟低，绝大多数图床本地就能取；
  * 代理是稀缺资源，只用来救本地救不回来的域名；
  * 顺序固定才能保证「同一域名多次判定结果一致」，不会因为探测顺序不同而反复翻转。

「通」的判定口径（重要，避免误判）
  * 拿到**任意 HTTP 响应**（2xx/3xx/4xx/5xx 都算）→ 域名活着；
    403/404 说明 DNS 与 TCP 都正常，只是这张图没了或需要防盗链 Referer，
    不属于「域名失效」，不移动。
  * 请求带与备份链路一致的 `User-Agent` + `Referer`（按 target_type 取 t66y/xhs），
    并用 `Range: bytes=0-0` 只读首块，避免把整张图拉下来。
  * 连不上（含 `RemoteProtocolError` 这类拿不到字节的协议错误）→ 不通。

代理自检（必须先做，否则结论会错）
------------------------------------
「两者都不通 → 判失效」这一步完全依赖代理可用。如果代理本身配错了
（实测：`FETCH_PROXY=http://host:11111`，但该端口实际是 **SOCKS5**，
HTTP CONNECT 会被直接掐断），那么所有域名都会被判成 dead —— 这是最危险的
假阴性。所以运行前先用一个已知可用的地址做**代理自检**：

  * 配置值直接测不通时，自动把同一 host:port 按 `socks5h://` 再试一次
    （协议归一化，和 fetch_proxy 里对 socks 的处理同源）；
  * 仍然不通 → **拒绝执行「待备份 → 失败」**（可用 `--force-no-proxy` 强行越过），
    因为此时没有任何依据说某个域名真的失效。

避免重复处理
  * **域名级去重**：41 万行只对应 95 个域名，每个域名本次运行只探测一次（内存缓存）；
  * **落库缓存** `image_host_probe`：记录判定结论与时间，`--recheck-after`（默认 6h）
    内的域名直接复用结论，不重复探测；
  * **幂等更新**：方向一带 `status='pending'` 条件、方向二带 `status='failed'` 条件，
    重复执行不会二次改动已处理的行；批量更新用单条 SQL（`= ANY(array)`），
    不会与批处理的 `uploading` 抢行。

用法
----
    # 先看结论，不改库
    python -m tools.image_host_sweep --direction both
    # 落库
    python -m tools.image_host_sweep --direction pending2failed --apply
    python -m tools.image_host_sweep --direction failed2pending --apply
    # 只处理前 N 个域名（按行数降序），便于小步验证
    python -m tools.image_host_sweep --direction both --apply --limit-hosts 10
"""
from __future__ import annotations

import argparse
import asyncio
import os
import sys
import time
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Sequence, Tuple

try:
    import asyncpg
    import httpx
except ImportError:  # pragma: no cover
    asyncpg = None  # type: ignore
    httpx = None  # type: ignore

#: 探测超时（秒）：本地 6s 足够判断「连不上」，代理链路长给 10s
LOCAL_TIMEOUT = float(os.getenv("IMAGE_SWEEP_LOCAL_TIMEOUT", "6"))
PROXY_TIMEOUT = float(os.getenv("IMAGE_SWEEP_PROXY_TIMEOUT", "10"))

#: 结论缓存有效期（秒）
DEFAULT_RECHECK_AFTER = int(os.getenv("IMAGE_SWEEP_RECHECK_AFTER", str(6 * 3600)))

#: 并发探测的域名数
PROBE_CONCURRENCY = int(os.getenv("IMAGE_SWEEP_CONCURRENCY", "8"))

#: 写进 last_error 的说明（便于在界面上区分「探测判定」与「真实下载失败」）
ERR_DEAD = "源站域名不可达（本地直连与代理均失败，由域名探测判定）"
NOTE_REVIVED = "经代理可达，已由域名探测重新入队"


def _env(name: str, default: str) -> str:
    value = os.environ.get(name)
    return default if value is None or value == "" else value


def build_conn_kwargs() -> Dict[str, Any]:
    return {
        "host": _env("POSTGRES_DB_HOST", "localhost"),
        "port": int(_env("POSTGRES_DB_PORT", "5432")),
        "user": _env("POSTGRES_DB_USER", "postgres"),
        "password": _env("POSTGRES_DB_PWD", "123456"),
        "database": _env("POSTGRES_DB_NAME", "media_crawler"),
    }


def _log(msg: str) -> None:
    print(f"[{datetime.now().strftime('%H:%M:%S')}] {msg}", flush=True)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def _referer_for(target_type: str) -> str:
    """按媒体归属平台给 Referer（与备份链路同一口径，否则 403 会误判）。"""
    from tools import fetch_proxy

    platform = {"t66y": "t66y", "xhs": "xhs", "dy": "dy", "ks": "ks",
                "bili": "bili", "wb": "wb", "tieba": "tieba", "zhihu": "zhihu"}.get(
        (target_type or "").lower(), "")
    return fetch_proxy.referer_for(platform)


async def _probe_once(url: str, *, proxy: str, timeout: float,
                      referer: str) -> Dict[str, Any]:
    """探测一次：拿到任意 HTTP 响应即视为「通」。"""
    headers = {
        "User-Agent": "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
                      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36",
        "Referer": referer,
        # 只要首字节：既判断可达性，又避免把整张图拉下来
        "Range": "bytes=0-0",
    }
    kwargs: Dict[str, Any] = {
        "follow_redirects": True,
        "trust_env": False,      # 不继承系统代理：本地探测就是本地
        "timeout": timeout,
    }
    if proxy:
        kwargs["proxy"] = proxy
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", url, headers=headers) as resp:
                async for _chunk in resp.aiter_bytes(1024):
                    break
                return {"ok": True, "status": resp.status_code,
                        "ctype": (resp.headers.get("content-type") or "")[:40]}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "error": f"{type(e).__name__}: {str(e)[:80]}"}


async def probe_host(host: str, url: str, referer: str,
                     proxy: str = "") -> Dict[str, Any]:
    """按「本地 → 代理」的固定顺序判定一个域名。

    `proxy` 必须由调用方经 `resolve_proxy()` 自检后传入 —— 不在这里现取，
    避免每个域名都拿到一个"配置了但连不通"的代理而误判 dead。

    返回 {verdict: local|proxy|dead, local, proxy, via_proxy, status}
    """
    local = await _probe_once(url, proxy="", timeout=LOCAL_TIMEOUT, referer=referer)
    if local["ok"]:
        # 本地就通：不再探代理（省代理带宽，也保证判定稳定）
        return {"verdict": "local", "local": local, "proxy": None,
                "via_proxy": False, "status": local.get("status")}

    if not proxy:
        # 没有可用代理时不能判 dead（无法区分"域名死了"和"我们出不去"）
        return {"verdict": "unknown", "local": local, "proxy": None,
                "via_proxy": False, "status": local.get("status")}

    remote = await _probe_once(url, proxy=proxy, timeout=PROXY_TIMEOUT,
                               referer=referer)
    if remote["ok"]:
        return {"verdict": "proxy", "local": local, "proxy": remote,
                "via_proxy": True, "status": remote.get("status")}
    return {"verdict": "dead", "local": local, "proxy": remote,
            "via_proxy": False, "status": local.get("status")}


#: 代理自检用的探针地址（任一可访问站点都能验证隧道是否可用）
PROXY_CHECK_URL = os.getenv("IMAGE_SWEEP_PROXY_CHECK", "https://23img.com/")


async def _proxy_works(proxy: str) -> bool:
    res = await _probe_once(PROXY_CHECK_URL, proxy=proxy,
                            timeout=PROXY_TIMEOUT, referer="")
    return bool(res.get("ok"))


async def resolve_proxy(explicit: str = "") -> Tuple[str, str]:
    """确定一个**真正可用**的代理，返回 (proxy, 说明)。

    顺序：
      1. 显式 `--proxy`；
      2. `fetch_proxy.proxy_url()`（FETCH_PROXY / T66Y_IMAGE_FETCH_PROXY）；
      3. 若配置是 http(s):// 且不通，按同一 host:port 换 `socks5h://` 再试
         —— 实测 11111 端口就是 SOCKS5，配置写成 http:// 会让 CONNECT 直接失败。
    都不通返回 ("", 原因)。
    """
    from tools import fetch_proxy

    candidates: List[Tuple[str, str]] = []
    if explicit:
        candidates.append((fetch_proxy.normalize_proxy(explicit), "--proxy 指定"))
    configured = fetch_proxy.proxy_url()
    if configured and configured not in [c[0] for c in candidates]:
        candidates.append((configured, "配置值"))
        low = configured.lower()
        if low.startswith(("http://", "https://")):
            hostport = configured.split("://", 1)[1]
            candidates.append((f"socks5h://{hostport}", "配置为 http 但同端口按 SOCKS5 探测"))

    for proxy, why in candidates:
        if await _proxy_works(proxy):
            return proxy, why
    return "", "候选代理全部不通：" + ", ".join(c[0] for c in candidates)


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------

_HOST_EXPR = "split_part(split_part(b.source_url,'://',2),'/',1)"


async def ensure_probe_table(conn) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS image_host_probe (
            host        TEXT PRIMARY KEY,
            verdict     TEXT NOT NULL,
            http_status INTEGER,
            via_proxy   BOOLEAN NOT NULL DEFAULT FALSE,
            note        TEXT,
            checked_at  TIMESTAMPTZ NOT NULL DEFAULT now()
        )
    """)


async def load_hosts(conn, status: str, limit_hosts: int) -> List[Dict[str, Any]]:
    """按域名聚合：行数、代表 URL、主流 target_type（决定 Referer）。"""
    rows = await conn.fetch(f"""
        SELECT {_HOST_EXPR} AS host,
               count(*) AS n,
               min(b.source_url) AS url,
               mode() WITHIN GROUP (ORDER BY coalesce(a.target_type,'')) AS ttype
        FROM media_backup b
        LEFT JOIN media_attachment a ON a.id = b.media_id
        WHERE b.status = $1
        GROUP BY 1
        ORDER BY n DESC
        {f'LIMIT {int(limit_hosts)}' if limit_hosts > 0 else ''}
    """, status)
    return [dict(r) for r in rows]


async def cached_verdicts(conn, hosts: Sequence[str], recheck_after: int) -> Dict[str, str]:
    if not hosts or recheck_after <= 0:
        return {}
    rows = await conn.fetch("""
        SELECT host, verdict FROM image_host_probe
        WHERE host = ANY($1::text[])
          AND checked_at > now() - make_interval(secs => $2)
    """, list(hosts), float(recheck_after))
    return {r["host"]: r["verdict"] for r in rows}


async def save_verdicts(conn, items: Sequence[Dict[str, Any]]) -> None:
    if not items:
        return
    await conn.executemany("""
        INSERT INTO image_host_probe (host, verdict, http_status, via_proxy, note, checked_at)
        VALUES ($1, $2, $3, $4, $5, now())
        ON CONFLICT (host) DO UPDATE
           SET verdict = EXCLUDED.verdict,
               http_status = EXCLUDED.http_status,
               via_proxy = EXCLUDED.via_proxy,
               note = EXCLUDED.note,
               checked_at = now()
    """, [(i["host"], i["verdict"], i.get("status"), i.get("via_proxy"),
           i.get("note", "")) for i in items])


def _affected(status: str) -> int:
    """asyncpg 的 execute() 返回 'UPDATE 123' 这样的状态串，取出受影响行数。"""
    try:
        return int(str(status).split()[-1])
    except (ValueError, IndexError):
        return 0


async def move_pending_to_failed(conn, hosts: Sequence[str], *, apply: bool) -> int:
    """方向一：这些域名的 pending 行整批移入 failed。

    `WHERE status='pending'` 保证幂等，也不会碰批处理正在跑的 uploading 行。
    """
    if not hosts:
        return 0
    if not apply:
        return int(await conn.fetchval(f"""
            SELECT count(*) FROM media_backup b
            WHERE b.status='pending' AND {_HOST_EXPR} = ANY($1::text[])
        """, list(hosts)) or 0)
    status = await conn.execute(f"""
        UPDATE media_backup b
           SET status='failed',
               last_error=$2,
               last_attempt_at=now(),
               next_retry_at=NULL
         WHERE b.status='pending' AND {_HOST_EXPR} = ANY($1::text[])
    """, list(hosts), ERR_DEAD)
    return _affected(status)


async def move_failed_to_pending(conn, hosts: Sequence[str], *, apply: bool) -> int:
    """方向二：这些域名的 failed 行整批转回 pending（重试清零、立即到期）。"""
    if not hosts:
        return 0
    if not apply:
        return int(await conn.fetchval(f"""
            SELECT count(*) FROM media_backup b
            WHERE b.status='failed' AND {_HOST_EXPR} = ANY($1::text[])
        """, list(hosts)) or 0)
    status = await conn.execute(f"""
        UPDATE media_backup b
           SET status='pending',
               retry_count=0,
               next_retry_at=NULL,
               last_error=$2,
               last_attempt_at=NULL
         WHERE b.status='failed' AND {_HOST_EXPR} = ANY($1::text[])
    """, list(hosts), NOTE_REVIVED)
    return _affected(status)


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

async def run(direction: str, *, apply: bool, limit_hosts: int,
              recheck_after: int, concurrency: int,
              force_proxy: str = "", force_no_proxy: bool = False) -> Dict[str, Any]:
    conn = await asyncpg.connect(timeout=15, **build_conn_kwargs())
    stats: Dict[str, Any] = {"pending2failed": {}, "failed2pending": {}}
    started = time.monotonic()
    try:
        await ensure_probe_table(conn)
        from tools import fetch_proxy

        proxy, why = await resolve_proxy(force_proxy)
        if proxy:
            _log(f"代理自检通过：{fetch_proxy.mask_proxy(proxy)}（{why}）")
        else:
            _log(f"⚠ 代理不可用：{why}")
            if direction in ("pending2failed", "both") and not force_no_proxy:
                raise SystemExit(
                    "拒绝执行「待备份 → 失败」：没有可用代理时无法区分\n"
                    "  「域名真的失效」与「我们这边出不去」，此时批量移入失败会造成\n"
                    "  大规模误判。请先修好 FETCH_PROXY（11111 端口实测是 SOCKS5，\n"
                    "  应写成 socks5://192.168.10.38:11111），或加 --force-no-proxy 强行执行。")

        async def _judge(rows: List[Dict[str, Any]], label: str) -> Dict[str, List[str]]:
            hosts = [r["host"] for r in rows if r["host"]]
            cached = await cached_verdicts(conn, hosts, recheck_after)
            todo = [r for r in rows if r["host"] and r["host"] not in cached]
            _log(f"{label}：{len(rows)} 个域名，缓存命中 {len(cached)}，"
                 f"待探测 {len(todo)}")

            sem = asyncio.Semaphore(max(1, concurrency))
            results: List[Dict[str, Any]] = []

            async def _one(r: Dict[str, Any]) -> None:
                async with sem:
                    res = await probe_host(r["host"], r["url"],
                                           _referer_for(r.get("ttype") or ""),
                                           proxy)
                    res["host"] = r["host"]
                    res["n"] = r["n"]
                    results.append(res)

            if todo:
                await asyncio.gather(*[_one(r) for r in todo])
            await save_verdicts(conn, results)

            verdicts: Dict[str, str] = dict(cached)
            for res in results:
                verdicts[res["host"]] = res["verdict"]
                _log(f"  {res['host']:<28} {res['verdict']:<6} "
                     f"status={res.get('status')} n={res['n']}")
            buckets: Dict[str, List[str]] = {"local": [], "proxy": [],
                                             "dead": [], "unknown": []}
            for host, v in verdicts.items():
                buckets.setdefault(v, []).append(host)
            return buckets

        if direction in ("pending2failed", "both"):
            rows = await load_hosts(conn, "pending", limit_hosts)
            buckets = await _judge(rows, "待备份")
            dead = buckets.get("dead", [])
            if buckets.get("unknown"):
                _log(f"  ! {len(buckets['unknown'])} 个域名无法判定（无可用代理），保持原状")
            n = await move_pending_to_failed(conn, dead, apply=apply)
            stats["pending2failed"] = {
                "hosts": len(rows), "dead_hosts": len(dead),
                "local_hosts": len(buckets.get("local", [])),
                "proxy_hosts": len(buckets.get("proxy", [])),
                "unknown_hosts": len(buckets.get("unknown", [])),
                "rows": n, "dead": dead[:20],
            }

        if direction in ("failed2pending", "both"):
            rows = await load_hosts(conn, "failed", limit_hosts)
            buckets = await _judge(rows, "失败")
            # 方向二只看「代理可访问」：本地通也算可用（转回后批处理会直连成功）
            revive = buckets.get("proxy", []) + buckets.get("local", [])
            n = await move_failed_to_pending(conn, revive, apply=apply)
            stats["failed2pending"] = {
                "hosts": len(rows), "revive_hosts": len(revive),
                "proxy_hosts": len(buckets.get("proxy", [])),
                "local_hosts": len(buckets.get("local", [])),
                "rows": n, "revive": revive[:20],
            }

        stats["elapsed_sec"] = round(time.monotonic() - started, 1)
        return stats
    finally:
        await conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.image_host_sweep",
        description="图片备份队列的域名可达性双向批处理（待备份↔失败）")
    parser.add_argument("--direction", choices=["pending2failed", "failed2pending", "both"],
                        default="both")
    parser.add_argument("--apply", action="store_true", help="真正写库（默认只统计）")
    parser.add_argument("--limit-hosts", type=int, default=0,
                        help="只处理行数最多的前 N 个域名（0=全部）")
    parser.add_argument("--recheck-after", type=int, default=DEFAULT_RECHECK_AFTER,
                        help="结论缓存有效期秒（默认 6h；0=每次都重测）")
    parser.add_argument("--concurrency", type=int, default=PROBE_CONCURRENCY)
    parser.add_argument("--proxy", default="",
                        help="显式指定代理（如 socks5://192.168.10.38:11111）")
    parser.add_argument("--force-no-proxy", action="store_true",
                        help="代理不可用时仍执行「待备份 → 失败」（有误判风险）")
    args = parser.parse_args(argv)

    _log(f"== 域名可达性扫描（{args.direction}，"
         f"{'写库' if args.apply else 'dry-run'}）==")
    stats = asyncio.run(run(args.direction, apply=args.apply,
                            limit_hosts=args.limit_hosts,
                            recheck_after=args.recheck_after,
                            concurrency=args.concurrency,
                            force_proxy=args.proxy,
                            force_no_proxy=args.force_no_proxy))

    print("\n===== 结果概览 =====", flush=True)
    p2f = stats.get("pending2failed") or {}
    if p2f:
        print(f"[待备份 → 失败] 域名 {p2f['hosts']} 个（本地通 {p2f['local_hosts']}，"
              f"仅代理通 {p2f['proxy_hosts']}，两者都不通 {p2f['dead_hosts']}，"
              f"无法判定 {p2f.get('unknown_hosts', 0)}）")
        print(f"               {'将' if not args.apply else '已'}移入失败 "
              f"{p2f['rows']} 行")
        if p2f["dead"]:
            print(f"              失效域名示例：{', '.join(p2f['dead'][:8])}")
    f2p = stats.get("failed2pending") or {}
    if f2p:
        print(f"[失败 → 待备份] 域名 {f2p['hosts']} 个（仅代理通 {f2p['proxy_hosts']}，"
              f"本地通 {f2p['local_hosts']}）")
        print(f"               {'将' if not args.apply else '已'}转回待备份 "
              f"{f2p['rows']} 行")
        if f2p["revive"]:
            print(f"              恢复域名示例：{', '.join(f2p['revive'][:8])}")
    print(f"耗时 {stats.get('elapsed_sec', 0)}s")
    if not args.apply:
        print("（dry-run：加 --apply 才会写库）")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
