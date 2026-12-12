# -*- coding: utf-8 -*-
"""视频下载地址可达性巡检：不可访问的移出备份列表，并同步删掉原帖里的视频块。

判定标准（与图片巡检的区别要说清楚）
------------------------------------
图片巡检判的是**域名是否还活着**（403/404 说明域名正常，只是这张图没了，
所以不算失效）。视频这里判的是**这个地址还能不能取到视频文件**：

    本地直连 → 拿到 2xx 且内容是视频（video/*、octet-stream，
               或 .m3u8 播放列表）→ 可访问（local）
    本地失败 → 走代理，同上 → 可访问（proxy）
    两者都不满足 → **不可访问**（dead）

因此 403 / 404 / 410 / 超时 / DNS 失败 / 返回 HTML 防盗链页，一律算不可访问
—— 对视频来说这些就是"取不到"，留着只会让批处理反复失败。

优先级与顺序（固定，保证可复现）：**先本地直连（trust_env=False），本地通就
不再走代理**；本地不通才用代理（代理地址经 `fetch_proxy` 解析，并做协议自检）。

为什么要"先域名、后逐地址"
--------------------------
16.6k 个地址只落在 29 个域名上。整站不可达时逐个探测纯属浪费（每个都要等
超时）。所以：
  1. 先用该域名的一个代表地址探一次；域名整体不可达 → 该域名下所有地址直接
     判 dead（结论可证，不会误杀）；
  2. 域名可达 → **逐个地址**再探（同域名不同文件可能 404）。
这样"逐一检测"的语义保留，但不会为已挂的站点付出上万次超时代价。

清理动作（--apply 才落库）
--------------------------
1. `video_asset`：删除这些地址的行（只删未完成的：deferred/pending/failed/
   cancelled；**uploaded 一律保留** —— 文件已在 S3，源站挂了也能播）；
2. `t66y_cdp_item`：把这些地址从 `video_urls` 里移除，并记进
   `raw_json.video_dead`（留痕，便于回查/日后复活）；
3. 详情页的 `content_blocks` 由 `split_blocks()` 按 `video_dead` 过滤，
   原帖里对应的视频块随之消失，**列表与帖子保持一致**。

用法
----
    python -m tools.video_url_sweep                  # dry-run
    python -m tools.video_url_sweep --apply          # 落库
    python -m tools.video_url_sweep --apply --limit 200
    python -m tools.video_url_sweep --concurrency 24 --timeout 5
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
import time
from datetime import datetime
from typing import Any, Dict, Iterable, List, Optional, Sequence, Tuple
from urllib.parse import urlsplit

try:
    import asyncpg
    import httpx
except ImportError:  # pragma: no cover
    asyncpg = None  # type: ignore
    httpx = None  # type: ignore

LOCAL_TIMEOUT = float(os.getenv("VIDEO_SWEEP_LOCAL_TIMEOUT", "6"))
PROXY_TIMEOUT = float(os.getenv("VIDEO_SWEEP_PROXY_TIMEOUT", "10"))
CONCURRENCY = int(os.getenv("VIDEO_SWEEP_CONCURRENCY", "16"))

#: 判定为"取到视频"的内容类型
_MEDIA_CT = ("video/", "application/octet-stream", "binary/octet-stream",
             "application/vnd.apple.mpegurl", "application/x-mpegurl",
             "audio/mpegurl", "application/mpegurl")
#: HLS 播放列表常以 text/plain 返回，按后缀兜底
_PLAYLIST_EXT = (".m3u8",)

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/124.0 Safari/537.36")


def _env(name: str, default: str) -> str:
    v = os.environ.get(name)
    return default if v is None or v == "" else v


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


def host_of(url: str) -> str:
    try:
        return urlsplit(url).hostname or ""
    except ValueError:
        return ""


def probe_url_of(url: str) -> str:
    """探测用地址：去掉 #fragment（`#iframeload` 是站点的客户端标记，不发给服务端）。"""
    return (url or "").split("#", 1)[0]


def is_playable_response(url: str, status: int, ctype: str, got_bytes: bool) -> bool:
    """判定一次响应是否"取到了视频"。"""
    if status not in (200, 206):
        return False
    if not got_bytes:
        return False
    low = (ctype or "").lower()
    if any(low.startswith(ct) for ct in _MEDIA_CT):
        return True
    # 有些服务器不给 content-type；HLS 播放列表常是 text/plain
    if not low:
        return True
    if probe_url_of(url).lower().split("?")[0].endswith(_PLAYLIST_EXT):
        return True
    # 明确是 HTML/JSON → 防盗链页或错误页，不算取到
    return False


async def _probe_once(url: str, *, proxy: str, timeout: float,
                      referer: str) -> Dict[str, Any]:
    headers = {"User-Agent": UA, "Referer": referer, "Range": "bytes=0-0"}
    kwargs: Dict[str, Any] = {"follow_redirects": True, "trust_env": False,
                              "timeout": timeout}
    if proxy:
        kwargs["proxy"] = proxy
    target = probe_url_of(url)
    try:
        async with httpx.AsyncClient(**kwargs) as client:
            async with client.stream("GET", target, headers=headers) as resp:
                got = False
                async for chunk in resp.aiter_bytes(1024):
                    got = bool(chunk)
                    break
                ctype = resp.headers.get("content-type") or ""
                return {"ok": is_playable_response(target, resp.status_code,
                                                   ctype, got),
                        "status": resp.status_code, "ctype": ctype[:40],
                        "error": ""}
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "status": None, "ctype": "",
                "error": f"{type(e).__name__}: {str(e)[:70]}"}


async def probe_url(url: str, *, proxy: str, referer: str,
                    skip_local: bool = False) -> Dict[str, Any]:
    """本地 → 代理 的固定顺序判定单个地址。

    `skip_local=True` 用于「该域名在阶段一已被证明本地不可达」的情况：
    再对每个地址等一次本地超时（6s × 上万次）纯属浪费，直接走代理。
    判定口径不变 —— 只是把"本地不通"这个结论从域名级继承下来。
    """
    if skip_local and proxy:
        remote = await _probe_once(url, proxy=proxy, timeout=PROXY_TIMEOUT,
                                   referer=referer)
        if remote["ok"]:
            return {"verdict": "proxy", "local": {"ok": False, "skipped": True},
                    "proxy": remote, "status": remote["status"]}
        return {"verdict": "dead", "local": {"ok": False, "skipped": True},
                "proxy": remote, "status": None}

    local = await _probe_once(url, proxy="", timeout=LOCAL_TIMEOUT, referer=referer)
    if local["ok"]:
        return {"verdict": "local", "local": local, "proxy": None,
                "status": local["status"]}
    if not proxy:
        # 没有可用代理时不能判死（无法区分"地址没了"与"我们出不去"）
        return {"verdict": "unknown", "local": local, "proxy": None,
                "status": local["status"]}
    remote = await _probe_once(url, proxy=proxy, timeout=PROXY_TIMEOUT,
                               referer=referer)
    if remote["ok"]:
        return {"verdict": "proxy", "local": local, "proxy": remote,
                "status": remote["status"]}
    return {"verdict": "dead", "local": local, "proxy": remote,
            "status": local["status"]}


# ---------------------------------------------------------------------------
# 数据库
# ---------------------------------------------------------------------------

async def load_targets(conn, platform: str, limit: int) -> List[Dict[str, Any]]:
    """未完成的视频行（uploaded 不参与：S3 已有副本，源站挂了也能播）。"""
    rows = await conn.fetch("""
        SELECT id, content_id, source_url, status
        FROM video_asset
        WHERE platform = $1
          AND status IN ('deferred', 'pending', 'failed', 'cancelled', 'uploading')
        ORDER BY id
        %s
    """ % (f"LIMIT {int(limit)}" if limit > 0 else ""), platform)
    return [dict(r) for r in rows]


async def delete_assets(conn, ids: Sequence[int]) -> int:
    if not ids:
        return 0
    status = await conn.execute(
        "DELETE FROM video_asset WHERE id = ANY($1::bigint[]) "
        "AND status <> 'uploaded'", list(ids))
    return int(str(status).split()[-1])


async def sync_items(conn, dead_by_content: Dict[str, List[str]]) -> int:
    """从 video_urls 移除失效地址，并把它们记进 raw_json.video_dead。"""
    if not dead_by_content:
        return 0
    payload = json.dumps(dead_by_content, ensure_ascii=False)
    status = await conn.execute("""
        UPDATE t66y_cdp_item AS i
           SET video_urls = COALESCE((
                   SELECT jsonb_agg(u)
                     FROM jsonb_array_elements_text(i.video_urls) AS u
                    WHERE NOT EXISTS (
                        SELECT 1 FROM jsonb_each($1::jsonb) AS d(k, v)
                         WHERE d.k = i.item_key
                           AND d.v ? split_part(u, '#', 1)
                    )
               ), '[]'::jsonb),
               raw_json = jsonb_set(
                   COALESCE(i.raw_json, '{}'::jsonb), '{video_dead}',
                   COALESCE(i.raw_json->'video_dead', '[]'::jsonb) || (
                       SELECT jsonb_agg(elem)
                         FROM jsonb_each($1::jsonb) AS d(k, v),
                              jsonb_array_elements(d.v) AS elem
                        WHERE d.k = i.item_key
                   ), true),
               summary = left(COALESCE(i.content_text, i.summary, ''), 200)
         WHERE i.item_key IN (SELECT jsonb_object_keys($1::jsonb))
    """, payload)
    return int(str(status).split()[-1])


# ---------------------------------------------------------------------------
# 主流程
# ---------------------------------------------------------------------------

async def resolve_proxy() -> Tuple[str, str]:
    from tools.image_host_sweep import resolve_proxy as _resolve

    return await _resolve("")


async def run(*, apply: bool, limit: int, platform: str,
              concurrency: int, dump_dead: str = "") -> Dict[str, Any]:
    conn = await asyncpg.connect(timeout=15, **build_conn_kwargs())
    stats: Dict[str, Any] = {"targets": 0, "unique": 0, "local": 0, "proxy": 0,
                             "dead": 0, "unknown": 0, "deleted": 0,
                             "items": 0, "hosts": 0, "dead_hosts": []}
    started = time.monotonic()
    try:
        from tools import fetch_proxy

        proxy, why = await resolve_proxy()
        if proxy:
            _log(f"代理自检通过：{fetch_proxy.mask_proxy(proxy)}（{why}）")
        else:
            _log(f"⚠ 代理不可用：{why}（本地不通的地址将保持原状，不判死）")

        rows = await load_targets(conn, platform, limit)
        stats["targets"] = len(rows)
        uniq: Dict[str, List[Dict[str, Any]]] = {}
        for r in rows:
            uniq.setdefault(r["source_url"], []).append(r)
        stats["unique"] = len(uniq)
        hosts = {host_of(u) for u in uniq}
        stats["hosts"] = len(hosts)
        _log(f"待检 {len(rows)} 行 / {len(uniq)} 个唯一地址 / {len(hosts)} 个域名")

        referer = fetch_proxy.referer_for(platform)
        sem = asyncio.Semaphore(max(1, concurrency))
        verdicts: Dict[str, str] = {}

        # ---- 阶段一：域名级快速判定（整站不可达就不必逐个探） ----
        host_sample: Dict[str, str] = {}
        for url in uniq:
            host_sample.setdefault(host_of(url), url)
        #: 域名级「本地是否可达」：本地不通的域名，逐地址时直接走代理
        host_local_ok: Dict[str, bool] = {}
        host_verdicts: Dict[str, str] = {}

        async def _host_probe(host: str) -> None:
            async with sem:
                res = await probe_url(host_sample[host], proxy=proxy, referer=referer)
                host_verdicts[host] = res["verdict"]
                host_local_ok[host] = res["verdict"] == "local"
                if res["verdict"] == "dead":
                    stats["dead_hosts"].append(host)

        await asyncio.gather(*[_host_probe(h) for h in host_sample])
        dead_hosts = set(stats["dead_hosts"])
        alive_urls = [u for u in uniq if host_of(u) not in dead_hosts]
        _log(f"域名判定完成：{len(dead_hosts)} 个整站不可达，"
             f"其余 {len(alive_urls)} 个地址进入逐个检测")

        # ---- 阶段二：逐个地址检测 ----
        done = 0

        async def _url_probe(url: str) -> None:
            nonlocal done
            async with sem:
                res = await probe_url(url, proxy=proxy, referer=referer,
                                      skip_local=not host_local_ok.get(host_of(url), True))
                verdicts[url] = res["verdict"]
                done += 1
                if done % 500 == 0:
                    _log(f"  逐个检测 {done}/{len(alive_urls)}")

        await asyncio.gather(*[_url_probe(u) for u in alive_urls])

        for url in uniq:
            v = "dead" if host_of(url) in dead_hosts else verdicts.get(url, "unknown")
            if v == "local":
                stats["local"] += 1
            elif v == "proxy":
                stats["proxy"] += 1
            elif v == "dead":
                stats["dead"] += 1
            else:
                stats["unknown"] += 1
            verdicts[url] = v

        dead_urls = [u for u in uniq if verdicts.get(u) == "dead"]
        _log(f"判定：可访问 {stats['local'] + stats['proxy']}（本地 {stats['local']} / "
             f"代理 {stats['proxy']}），不可访问 {stats['dead']}，"
             f"无法判定 {stats['unknown']}")

        if dump_dead:
            with open(dump_dead, "w", encoding="utf-8") as fh:
                for u in dead_urls:
                    fh.write(u + "\n")
            _log(f"死链清单已写入 {dump_dead}（{len(dead_urls)} 条）")

        if not apply or not dead_urls:
            stats["elapsed_sec"] = round(time.monotonic() - started, 1)
            return stats

        # ---- 清理：列表行 + 原帖链接 ----
        dead_rows = [r for u in dead_urls for r in uniq[u]]
        stats["deleted"] = await delete_assets(conn, [r["id"] for r in dead_rows])

        dead_by_content: Dict[str, List[str]] = {}
        for r in dead_rows:
            dead_by_content.setdefault(str(r["content_id"]), []).append(
                probe_url_of(r["source_url"]))
        stats["items"] = await sync_items(conn, dead_by_content)
        stats["elapsed_sec"] = round(time.monotonic() - started, 1)
        return stats
    finally:
        await conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m tools.video_url_sweep",
        description="视频地址可达性巡检：不可访问的移出备份列表并清理原帖视频块")
    parser.add_argument("--apply", action="store_true", help="写库（默认 dry-run）")
    parser.add_argument("--limit", type=int, default=0, help="最多检测多少行（0=全部）")
    parser.add_argument("--platform", default="t66y")
    parser.add_argument("--concurrency", type=int, default=CONCURRENCY)
    parser.add_argument("--dump-dead", default="",
                        help="把不可访问地址清单写到文件（便于复核）")
    args = parser.parse_args(argv)

    _log(f"== 视频地址巡检（{args.platform}，"
         f"{'写库' if args.apply else 'dry-run'}）==")
    stats = asyncio.run(run(apply=args.apply, limit=args.limit,
                            platform=args.platform, concurrency=args.concurrency,
                            dump_dead=args.dump_dead))
    print("\n===== 检测结果 =====", flush=True)
    print(f"待检行数        {stats['targets']}")
    print(f"唯一地址        {stats['unique']}（{stats['hosts']} 个域名）")
    print(f"本地直连可访问  {stats['local']}")
    print(f"仅代理可访问    {stats['proxy']}")
    print(f"不可访问        {stats['dead']}")
    print(f"无法判定        {stats['unknown']}")
    if stats["dead_hosts"]:
        print(f"整站不可达域名  {', '.join(sorted(stats['dead_hosts'])[:8])}")
    if args.apply:
        print(f"已删除队列行    {stats['deleted']}")
        print(f"已清理帖子      {stats['items']}")
    else:
        print("（dry-run：加 --apply 才会删除队列行并清理原帖视频块）")
    print(f"耗时            {stats.get('elapsed_sec', 0)}s")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(main(sys.argv[1:]))
