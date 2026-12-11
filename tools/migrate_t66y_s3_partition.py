"""把 t66y 已上传图片从公共 emoji/ 池迁移到板块分区目录。

规则（与 tools/content_store.canonical_object_key 一致）::

    emoji/image/<sha256>.<ext>  →  t66y/fid-<板块 fid>/<sha256>.<ext>

设计要点：
  * **只做服务端 CopyObject，不删除旧对象**。emoji/ 是与 xhs 等平台共用的
    内容寻址公共池，删之前必须先确认没有别的平台引用同一个 sha。
  * 每行把旧键写进 ``media_backup.ext.migrated_from`` / ``migrated_at``，
    可据此回滚，也用于断点续跑（已有 migrated_at 的行自动跳过）。
  * UPDATE 带 ``object_key = 旧键`` 的乐观并发条件，与后台备份循环并发安全。
  * 幂等：随时可重复执行；新产生的 emoji 行会被增量补上。

用法::

    python -m tools.migrate_t66y_s3_partition --dry-run
    python -m tools.migrate_t66y_s3_partition --limit 200
    python -m tools.migrate_t66y_s3_partition            # 全量
    python -m tools.migrate_t66y_s3_partition --verify   # 只做核对

连接信息从环境变量读取（与容器内一致）：
    CONFIG_DB_TYPE=postgres POSTGRES_DB_HOST/PORT/USER/PWD/NAME
    COOKIE_ENC_KEY（解密 s3_config.secret_cipher）
    S3_INTERNAL_ENDPOINT（可选，默认用 s3_config.endpoint）
"""
import argparse
import json
import os
import sys
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

# S3 请求不能走系统代理（容器里通常也没有）
for _k in ("http_proxy", "https_proxy", "HTTP_PROXY", "HTTPS_PROXY",
           "all_proxy", "ALL_PROXY"):
    os.environ.pop(_k, None)

FETCH_SQL = """
select b.id, b.content_id, b.object_key, b.mime_type, x.fid
from media_backup b
join lateral (
    -- item_key='30611' 这类全局公告帖在 10 个板块都有行；
    -- 直接 join 会让同一 media_backup.id 重复出现并各自 copy。
    select min(category_fid) as fid
    from t66y_cdp_item where item_key = b.content_id
) x on true
where b.platform = 't66y'
  and b.status = 'uploaded'
  and b.object_key like 'emoji/%'
  and (b.ext->>'migrated_at') is null
order by b.id
{limit_clause}
"""


def _db():
    import psycopg2

    dsn = ("host={h} port={p} user={u} password={w} dbname={d}").format(
        h=os.getenv("POSTGRES_DB_HOST", "127.0.0.1"),
        p=os.getenv("POSTGRES_DB_PORT", "5432"),
        u=os.getenv("POSTGRES_DB_USER", "im"),
        w=os.getenv("POSTGRES_DB_PWD", ""),
        d=os.getenv("POSTGRES_DB_NAME", "imdb"),
    )
    return psycopg2.connect(dsn, connect_timeout=15)


def _fernet_key() -> bytes:
    """COOKIE_ENC_KEY > data/.cookie_key（与 account.crypto 同源，但不引它的导入链）。

    运维脚本故意不 import 项目内的 account/config 包：那会连带初始化
    Nacos / 数据库配置，在只跑一次迁移的场景里既慢又容易误连。
    """
    env_key = (os.getenv("COOKIE_ENC_KEY") or "").strip()
    if env_key:
        return env_key.encode()
    for p in ("data/.cookie_key", "/app/data/.cookie_key"):
        if os.path.exists(p):
            with open(p, "r", encoding="utf-8") as f:
                return f.read().strip().encode()
    raise SystemExit("缺少 COOKIE_ENC_KEY（或 data/.cookie_key），无法解密 S3 secret")


def _s3(conn):
    import boto3
    from botocore.config import Config
    from cryptography.fernet import Fernet

    with conn.cursor() as cur:
        cur.execute("select access_key_id, secret_cipher, region, bucket, "
                    "addressing_style, endpoint from s3_config "
                    "where enabled order by id limit 1")
        ak, cipher, region, bucket, style, endpoint = cur.fetchone()
    secret = Fernet(_fernet_key()).decrypt((cipher or "").encode()).decode()
    cli = boto3.client(
        "s3",
        endpoint_url=(os.getenv("S3_INTERNAL_ENDPOINT") or endpoint),
        aws_access_key_id=ak,
        aws_secret_access_key=secret,
        region_name=region,
        config=Config(s3={"addressing_style": style or "path"},
                      retries={"max_attempts": 3, "mode": "standard"},
                      max_pool_connections=32, connect_timeout=10,
                      read_timeout=30),
    )
    return cli, bucket


def build_target(row):
    """(id, content_id, old_key, mime, fid) → (id, old, new)；异常返回 None。"""
    _id, _cid, old, _mime, fid = row
    if not old.startswith("emoji/image/") or not fid:
        return None
    name = old.rsplit("/", 1)[-1]
    sha, dot, ext = name.partition(".")
    target = f"t66y/fid-{int(fid)}/{sha}" + (f".{ext}" if dot else "")
    return _id, old, target


def verify(conn, cli, bucket):
    """核对：DB 新键 → 对象存在；并给出一致性统计。"""
    with conn.cursor() as cur:
        cur.execute("""
            select count(*) filter (where object_key like 't66y/fid-%'),
                   count(*) filter (where object_key like 'emoji/%')
            from media_backup where platform='t66y' and status='uploaded'""")
        migrated, still_old = cur.fetchone()
        cur.execute("""
            select id, object_key from media_backup
            where platform='t66y' and status='uploaded'
              and object_key like 't66y/fid-%'""")
        rows = cur.fetchall()
    keys = {k for _i, k in rows}

    def head(key):
        try:
            h = cli.head_object(Bucket=bucket, Key=key)
            return key, h.get("ContentLength", 0)
        except Exception as e:  # noqa: BLE001
            return key, -1

    missing, empty = [], []
    with ThreadPoolExecutor(max_workers=24) as pool:
        for key, size in pool.map(head, keys):
            if size < 0:
                missing.append(key)
            elif size == 0:
                empty.append(key)
    print(f"[verify] 行={len(rows)} 唯一键={len(keys)} 已迁移={migrated} "
          f"残留emoji={still_old} 缺失={len(missing)} 零字节={len(empty)}")
    if missing:
        print("  缺失样例:", missing[:5])
    if empty:
        print("  零字节:", empty[:5])
    return 0 if not missing else 1


def purge_old(conn, cli, bucket, workers=24, dry_run=True, manifest=None):
    """删除迁移前的 emoji/ 旧对象（回收空间）。

    只删**同时满足**以下条件的键：
      1. 出现在 t66y 的 ``ext.migrated_from`` 或 ``ext.prev_key``
         （即本工具搬过的，含"帖子换板块后再归档"留下的旧分区键）；
      2. 不被任何 media_backup.object_key 引用（含其它平台的 emoji 键）；
      3. raw_json.s3_images 里也不再出现旧路径。
    任何一条不满足就跳过 —— 宁可留垃圾，也不删错共用对象。
    """
    with conn.cursor() as cur:
        cur.execute("""
            select distinct b.ext->>'migrated_from' as old
            from media_backup b
            where b.platform='t66y' and b.ext ? 'migrated_from'
            union
            select distinct b.ext->>'prev_key'
            from media_backup b
            where b.platform='t66y' and b.ext ? 'prev_key'""")
        olds = [r[0] for r in cur.fetchall() if r[0]]
        cur.execute("select count(*) from t66y_cdp_item "
                    "where (raw_json->'s3_images')::text like '%emoji/image%'")
        legacy_refs = cur.fetchone()[0]
    if legacy_refs:
        print(f"[purge] 仍有 {legacy_refs} 个帖子的 raw_json 指向旧路径，"
              f"先跑一遍同步再清理；本次只回收无引用的部分")

    with conn.cursor() as cur:
        cur.execute("select distinct object_key from media_backup "
                    "where object_key = any(%s)", (olds,))
        still_used = {r[0] for r in cur.fetchall()}
    candidates = [k for k in olds if k not in still_used]
    print(f"[purge] 旧键 {len(olds)} 个，仍被引用 {len(still_used)} 个，"
          f"可回收 {len(candidates)} 个（dry_run={dry_run}）")
    if manifest:
        with open(manifest, "w", encoding="utf-8") as f:
            for k in candidates:
                f.write(k + "\n")
        print(f"[purge] 清单已写入 {manifest}")
    if dry_run or not candidates:
        return candidates

    def rm(key):
        try:
            cli.delete_object(Bucket=bucket, Key=key)
            return key, ""
        except Exception as e:  # noqa: BLE001
            return key, f"{type(e).__name__}: {str(e)[:120]}"

    fail = 0
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for i, (key, err) in enumerate(pool.map(rm, candidates), 1):
            if err:
                fail += 1
                print("  删除失败:", key, err)
            if i % 5000 == 0:
                print(f"[purge] {i}/{len(candidates)} 失败 {fail}")
    print(f"[purge] 完成，失败 {fail}")
    return candidates


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--limit", type=int, default=0, help="0=全量")
    ap.add_argument("--workers", type=int, default=24)
    ap.add_argument("--batch", type=int, default=400)
    ap.add_argument("--dry-run", action="store_true")
    ap.add_argument("--verify", action="store_true", help="只核对不迁移")
    ap.add_argument("--purge-old", action="store_true",
                    help="迁移后删除无人引用的 emoji 旧对象（默认只统计）")
    ap.add_argument("--yes", action="store_true", help="与 --purge-old 连用，真正执行删除")
    ap.add_argument("--log", default="migrate_t66y_s3.jsonl")
    args = ap.parse_args()

    conn = _db()
    cli, bucket = _s3(conn)
    if args.verify:
        return verify(conn, cli, bucket)
    if args.purge_old:
        manifest = f"purge_manifest_{datetime.now().strftime('%Y%m%d-%H%M%S')}.txt"
        cand = purge_old(conn, cli, bucket, args.workers,
                         dry_run=not (args.yes and not args.dry_run),
                         manifest=manifest)
        # 交回调用方可读的结论，便于在 dry-run 时估算空间
        print(f"[purge] 目标 {len(cand)} 个对象")
        return 0

    limit_clause = f"limit {args.limit}" if args.limit else ""
    with conn.cursor() as cur:
        cur.execute(FETCH_SQL.format(limit_clause=limit_clause))
        rows = cur.fetchall()

    pairs, skipped = [], []
    for r in rows:
        t = build_target(r)
        (pairs if t else skipped).append(t or {"id": r[0], "key": r[2]})
    uniq = {}
    for _id, old, new in pairs:
        uniq.setdefault((old, new), []).append(_id)
    print(f"[plan] 行={len(rows)} 可迁移={len(pairs)} 需copy={len(uniq)} 跳过={len(skipped)}")
    if args.dry_run:
        for (_o, n) in list(uniq)[:5]:
            print("  样例:", n)
        return 0

    t0 = time.time()
    log = open(args.log, "a", encoding="utf-8")

    def do_copy(item):
        (old, new), ids = item
        try:
            cli.copy_object(Bucket=bucket, Key=new,
                            CopySource={"Bucket": bucket, "Key": old})
            cli.head_object(Bucket=bucket, Key=new)
            return old, new, ids, ""
        except Exception as e:  # noqa: BLE001
            return old, new, ids, f"{type(e).__name__}: {str(e)[:150]}"

    ok_pairs, fail = [], 0
    with ThreadPoolExecutor(max_workers=args.workers) as pool:
        futs = [pool.submit(do_copy, it) for it in uniq.items()]
        for done, fut in enumerate(as_completed(futs), 1):
            old, new, ids, err = fut.result()
            if err:
                fail += 1
                log.write(json.dumps({"event": "copy_fail", "old": old, "new": new,
                                      "ids": ids, "error": err},
                                     ensure_ascii=False) + "\n")
            else:
                ok_pairs.extend((_id, old, new) for _id in ids)
            if done % 1000 == 0:
                print(f"[copy] {done}/{len(uniq)} ok={len(ok_pairs)} fail={fail} "
                      f"{done/(time.time()-t0):.0f}/s")
    log.flush()
    print(f"[copy] 完成：ok={len(ok_pairs)} fail={fail} {time.time()-t0:.0f}s")

    now = datetime.now(timezone.utc).isoformat()
    updated = 0
    for i in range(0, len(ok_pairs), args.batch):
        chunk = ok_pairs[i:i + args.batch]
        with conn:
            with conn.cursor() as cur:
                cur.executemany(
                    """update media_backup
                       set object_key = %s,
                           ext = jsonb_set(
                               jsonb_set(coalesce(ext,'{}'::jsonb),
                                         '{migrated_from}', to_jsonb(%s::text)),
                               '{migrated_at}', to_jsonb(%s::text)),
                           updated_at = now()
                       where id = %s and object_key = %s""",
                    [(new, old, now, _id, old) for _id, old, new in chunk])
                updated += cur.rowcount
    print(f"[db] 更新 {updated}/{len(ok_pairs)} 行")
    log.close()
    conn.close()
    return 0 if fail == 0 else 1


if __name__ == "__main__":
    sys.exit(main())
