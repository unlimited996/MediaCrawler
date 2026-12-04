# -*- coding: utf-8 -*-
"""把 t66y_cdp_item 的正文图片下载并备份到 S3。

为什么要单独一个工具（而不是塞进详情抓取里）：
  * 详情抓取受站点限流约束（很慢），图片走的是 **CDN 域名**
    （image.acg.lol 等，实测无防盗链、直连 200、**不受站点限流影响**），
    两者速率差一个数量级，混在一起会让受限流的部分更慢；
  * S3 凭据是加密存库（Fernet），解密密钥 `data/.cookie_key` **只在服务器上有**。
    本机抓取时没有密钥 → 没法直接传 S3。
    所以拆成两段：
      1) 详情抓取时把**原站 CDN URL** 写进 image_urls（前端立刻能显示）；
      2) 本工具（或服务器端）下载图片 → 传 S3 → 回写
         raw_json.s3_images = {原URL: S3相对路径}，
         后端 `_item_dict` 会自动把 image_urls 里的对应项换成 S3 路径，
         前端于是「读取 S3 的图片数据」，不用改前端。

凭据来源（按优先级）：
  1. 环境变量 S3_ENDPOINT / S3_ACCESS_KEY_ID / S3_SECRET_ACCESS_KEY /
     S3_BUCKET / S3_REGION（服务器上跑时最省事）；
  2. 数据库 s3_config 表（需要本地有 data/.cookie_key 才能解密）。

用法：
  python -m tools.t66y_images_to_s3 --status
  python -m tools.t66y_images_to_s3 --limit 200 --concurrency 8
  python -m tools.t66y_images_to_s3 --from-env --limit 500
"""
from __future__ import annotations

import argparse
import asyncio
import os
import httpx
import sqlite3
import sys
from typing import Any, Dict, List, Optional, Sequence, Tuple

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)

#: S3 对象在库里的相对路径前缀（与 media_backup 的布局一致）
S3_PREFIX = "t66y/image"

#: 后端对外暴露 S3 对象的路径前缀（前端用它拼 <img src>）
S3_PUBLIC_PREFIX = "/library/api/s3-backup/object"


def _pg_dsn() -> Dict[str, Any]:
    """生产 PG 连接（同 tools/t66y_sync_to_pg.py）。"""
    pwd = os.environ.get("MC_DB_PASSWORD") or os.environ.get("POSTGRES_DB_PWD")
    if not pwd:
        try:
            from config.db_config import postgres_db_config

            pwd = postgres_db_config.get("password")
        except Exception:  # noqa: BLE001
            pwd = None
    if not pwd:
        raise SystemExit("缺少数据库密码：设置 MC_DB_PASSWORD 或 POSTGRES_DB_PWD")
    host = os.environ.get("POSTGRES_DB_HOST") or "192.168.10.38"
    port = os.environ.get("POSTGRES_DB_PORT") or "4321"
    user = os.environ.get("POSTGRES_DB_USER") or "im"
    dbname = os.environ.get("POSTGRES_DB_NAME") or "imdb"
    return {"host": host, "port": int(port), "user": user,
            "password": pwd, "dbname": dbname, "connect_timeout": 15}


# ---------------------------------------------------------------------------
# 凭据
# ---------------------------------------------------------------------------
async def settings_from_env():
    """从环境变量构造 S3Settings。"""
    from tools.s3_client import S3Settings

    endpoint = os.environ.get("S3_ENDPOINT", "").strip()
    ak = os.environ.get("S3_ACCESS_KEY_ID", "").strip()
    sk = os.environ.get("S3_SECRET_ACCESS_KEY", "").strip()
    if not (endpoint and ak and sk):
        return None
    return S3Settings(
        endpoint=endpoint,
        access_key_id=ak,
        secret_access_key=sk,
        region=os.environ.get("S3_REGION", "garage"),
        bucket=os.environ.get("S3_BUCKET", "photos"),
        addressing_style=os.environ.get("S3_ADDRESSING_STYLE", "path"),
    )


async def settings_from_db(db):
    """从 s3_config 表读（需要本地有 data/.cookie_key 才能解密 secret）。"""
    from sqlalchemy import select

    from database.models import S3Config
    from account.crypto import decrypt_text
    from tools.s3_client import S3Settings

    row = (await db.execute(
        select(S3Config).where(S3Config.enabled.is_(True)).limit(1)
    )).scalar_one_or_none()
    if row is None:
        return None
    secret = decrypt_text(row.secret_cipher or "")
    if not secret:
        return None
    return S3Settings(
        endpoint=row.endpoint or "",
        access_key_id=row.access_key_id or "",
        secret_access_key=secret,
        region=row.region or "garage",
        bucket=row.bucket or "photos",
        addressing_style=row.addressing_style or "path",
    )


# ---------------------------------------------------------------------------
# 数据访问（SQLite / PG 都支持）
# ---------------------------------------------------------------------------
class Repo:
    """把「取待备份的图片」和「回写 s3 映射」抽象掉，两种库都能用。"""

    def __init__(self, use_pg: bool) -> None:
        self.use_pg = use_pg
        self.conn = None
        self._pg_conn = None

    async def __aenter__(self):
        if self.use_pg:
            import psycopg

            # ⚠️ 必须用**同步** psycopg：psycopg 的 async 模式依赖
            # SelectorEventLoop，而 Windows 默认是 ProactorEventLoop，
            # 会直接报
            #   "Psycopg cannot use the 'ProactorEventLoop' to run in async mode"
            # 同步调用放进 asyncio.to_thread 里执行，event loop 不会被阻塞。
            self._pg_conn = await asyncio.to_thread(
                psycopg.connect, **_pg_dsn()
            )
            self._pg_conn.autocommit = True
        else:
            self.conn = sqlite3.connect(
                os.path.join(ROOT, "database", "sqlite_tables.db"), timeout=30
            )
        return self

    async def __aexit__(self, *a):
        if self._pg_conn is not None:
            await asyncio.to_thread(self._pg_conn.close)
        if self.conn is not None:
            self.conn.close()

    async def db_session(self):
        """给 settings_from_db 用的 SQLAlchemy session（PG 时）。"""
        if not self.use_pg:
            return None
        from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

        dsn = _pg_dsn()
        url = (f"postgresql+asyncpg://{dsn['user']}:{dsn['password']}"
               f"@{dsn['host']}:{dsn['port']}/{dsn['dbname']}")
        engine = create_async_engine(url, pool_pre_ping=True)
        maker = async_sessionmaker(engine, expire_on_commit=False)
        return maker, engine

    async def fetch_pending(self, limit: int) -> List[Tuple[int, str, List[str], Dict[str, Any]]]:
        """取还没备份过图片的条目。

        返回 [(id, item_key, image_urls, raw_json)]。
        判据：image_urls 非空，且 raw_json.s3_images 里没有覆盖全部 URL。
        """
        if self.use_pg:
            import psycopg

            def _q():
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        SELECT id, item_key, image_urls, raw_json
                        FROM t66y_cdp_item
                        WHERE image_urls IS NOT NULL
                          AND jsonb_array_length(image_urls) > 0
                          AND (raw_json IS NULL
                               OR NOT (raw_json->'s3_images') ? (image_urls->>0))
                        ORDER BY id
                        LIMIT %s
                        """,
                        (limit,),
                    )
                    return cur.fetchall()

            rows = await asyncio.to_thread(_q)
        else:
            rows = self.conn.execute(
                "SELECT id, item_key, image_urls, raw_json FROM t66y_cdp_item "
                "WHERE image_urls IS NOT NULL AND image_urls != '[]' "
                "AND (raw_json IS NULL OR raw_json NOT LIKE '%s3_images%') "
                "ORDER BY id LIMIT ?",
                (limit,),
            ).fetchall()
        out = []
        for r in rows:
            urls = r[2]
            if isinstance(urls, str):
                import json

                try:
                    urls = json.loads(urls)
                except Exception:  # noqa: BLE001
                    urls = []
            raw = r[3]
            if isinstance(raw, str):
                import json

                try:
                    raw = json.loads(raw) if raw not in ("null", "") else {}
                except Exception:  # noqa: BLE001
                    raw = {}
            if not isinstance(raw, dict):
                raw = {}
            out.append((r[0], str(r[1]), list(urls or []), raw))
        return out

    async def save_s3_map(self, item_id: int, s3_map: Dict[str, str]) -> None:
        """把 {原URL: S3相对路径} 合并进 raw_json.s3_images。"""
        if self.use_pg:
            import json as _json

            def _u():
                with self._pg_conn.cursor() as cur:
                    cur.execute(
                        """
                        UPDATE t66y_cdp_item
                        SET raw_json = jsonb_set(
                            COALESCE(raw_json, '{}'::jsonb),
                            '{s3_images}',
                            COALESCE(raw_json->'s3_images', '{}'::jsonb) || %s::jsonb,
                            true
                        )
                        WHERE id = %s
                        """,
                        (_json.dumps(s3_map), item_id),
                    )

            await asyncio.to_thread(_u)
        else:
            import json

            row = self.conn.execute(
                "SELECT raw_json FROM t66y_cdp_item WHERE id=?", (item_id,)
            ).fetchone()
            raw = {}
            if row and row[0]:
                try:
                    raw = json.loads(row[0]) if row[0] != "null" else {}
                except Exception:  # noqa: BLE001
                    raw = {}
            if not isinstance(raw, dict):
                raw = {}
            merged = dict(raw.get("s3_images") or {})
            merged.update(s3_map)
            raw["s3_images"] = merged
            self.conn.execute(
                "UPDATE t66y_cdp_item SET raw_json=? WHERE id=?",
                (json.dumps(raw, ensure_ascii=False), item_id),
            )
            self.conn.commit()


# ---------------------------------------------------------------------------
# 图片下载 + 上传
# ---------------------------------------------------------------------------
def _ext_of(url: str, content_type: str = "") -> str:
    low = (url or "").split("?")[0].lower()
    for m, e in ((".gif", ".gif"), (".jpg", ".jpg"), (".jpeg", ".jpeg"),
                 (".png", ".png"), (".webp", ".webp"), (".bmp", ".bmp")):
        if low.endswith(m):
            return e
    if "gif" in (content_type or ""):
        return ".gif"
    if "png" in (content_type or ""):
        return ".png"
    if "webp" in (content_type or ""):
        return ".webp"
    return ".jpg"


async def download(url: str, client: httpx.AsyncClient) -> Tuple[Optional[bytes], str]:
    """下载一张图（CDN 直连，带站点 Referer —— 站点侧图片无防盗链，
    但带上 Referer 更稳）。返回 (data, content_type)。"""
    try:
        r = await client.get(url, headers={"Referer": "https://can.tcp.pp.ua/"})
        if r.status_code != 200 or not r.content:
            return None, ""
        return r.content, r.headers.get("content-type", "")
    except Exception:  # noqa: BLE001
        return None, ""


async def backup_one(
    repo: Repo, settings, item_id: int, item_key: str,
    urls: List[str], raw: Dict[str, Any], client: httpx.AsyncClient,
    sem: asyncio.Semaphore,
) -> Tuple[int, int]:
    """备份一个条目的全部图片。返回 (成功数, 失败数)。"""
    have = dict(raw.get("s3_images") or {})
    todo = [u for u in urls if u and u not in have and not u.startswith("/")]
    if not todo:
        return 0, 0
    ok = 0
    fail = 0
    new_map: Dict[str, str] = {}
    for url in todo:
        async with sem:
            data, ctype = await download(url, client)
        if not data:
            fail += 1
            continue
        import hashlib

        sha = hashlib.sha256(data).hexdigest()
        ext = _ext_of(url, ctype)
        key = f"{S3_PREFIX}/{item_key}/{sha}{ext}"
        try:
            from tools.s3_client import upload_bytes

            await upload_bytes(settings, data, key, content_type=ctype or None)
        except Exception as e:  # noqa: BLE001
            print(f"      上传失败 {key}: {type(e).__name__}: {str(e)[:80]}")
            fail += 1
            continue
        new_map[url] = f"{S3_PUBLIC_PREFIX}/{key}"
        ok += 1
    if new_map:
        await repo.save_s3_map(item_id, new_map)
    return ok, fail


async def run(args) -> int:
    import httpx

    from tools.s3_client import upload_bytes  # noqa: F401  (提前校验导入)

    settings = None
    if args.from_env:
        settings = await settings_from_env()
        if settings is None:
            print("环境变量不完整：需要 S3_ENDPOINT / S3_ACCESS_KEY_ID / "
                  "S3_SECRET_ACCESS_KEY（可选 S3_BUCKET / S3_REGION）")
            return 1
        print(f"  凭据来源：环境变量（endpoint={settings.endpoint} "
              f"bucket={settings.bucket}）")
    else:
        async with Repo(args.pg) as repo:
            maker, engine = await repo.db_session()
            if maker is None:
                print("本地 SQLite 没有 s3_config 表；请用 --from-env 或 --pg")
                return 1
            async with maker() as db:
                settings = await settings_from_db(db)
            await engine.dispose()
            if settings is None:
                print("从数据库读 S3 配置失败（本地缺 data/.cookie_key 无法解密？）"
                      "；请用 --from-env 或在有密钥的服务器上跑")
                return 1
            print(f"  凭据来源：数据库 s3_config（endpoint={settings.endpoint} "
                  f"bucket={settings.bucket}）")

    total_ok = total_fail = 0
    async with Repo(args.pg) as repo:
        sem = asyncio.Semaphore(max(1, args.concurrency))
        limits = httpx.Limits(max_connections=max(4, args.concurrency * 2))
        async with httpx.AsyncClient(
            timeout=httpx.Timeout(30.0, connect=10.0),
            limits=limits, follow_redirects=True,
        ) as client:
            while True:
                rows = await repo.fetch_pending(args.batch)
                if not rows:
                    break
                for item_id, item_key, urls, raw in rows:
                    ok, fail = await backup_one(
                        repo, settings, item_id, item_key, urls, raw, client, sem
                    )
                    total_ok += ok
                    total_fail += fail
                    print(f"  {item_key}: 备份 {ok} 张，失败 {fail} 张")
                if args.limit and total_ok + total_fail >= args.limit:
                    break
                if not args.limit:
                    break
    print(f"\n完成：成功 {total_ok} 张，失败 {total_fail} 张")
    return 0


def status() -> None:
    conn = sqlite3.connect(os.path.join(ROOT, "database", "sqlite_tables.db"))
    tot = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE image_urls IS NOT NULL "
        "AND image_urls != '[]'"
    ).fetchone()[0]
    done = conn.execute(
        "SELECT COUNT(*) FROM t66y_cdp_item WHERE raw_json LIKE '%s3_images%'"
    ).fetchone()[0]
    print(f"--- 图片 S3 备份进度 ---")
    print(f"  有图片的条目: {tot:,}")
    print(f"  已备份(S3):   {done:,}")
    print(f"  待备份:       {tot - done:,}")
    conn.close()


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="t66y 正文图片 → S3 备份")
    p.add_argument("--status", action="store_true", help="只看进度")
    p.add_argument("--limit", type=int, default=0, help="本次最多处理多少张图")
    p.add_argument("--batch", type=int, default=200, help="每次取多少个条目")
    p.add_argument("--concurrency", type=int, default=8, help="并发下载数")
    p.add_argument("--from-env", action="store_true", help="凭据从环境变量读")
    p.add_argument("--pg", action="store_true", help="操作生产 PG（默认本地 SQLite）")
    args = p.parse_args(argv)
    if args.status:
        status()
        return 0
    return asyncio.run(run(args))


if __name__ == "__main__":
    raise SystemExit(main())
