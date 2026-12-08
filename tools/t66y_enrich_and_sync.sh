#!/usr/bin/env bash
# =============================================================================
# 详情补采 + 同步生产库 联动运行器
#
# 为什么需要这个：
#   详情层补采要跑几十小时（124,304 条 × ~1.3s ≈ 44 小时），
#   而生产前端读的是 PostgreSQL —— 不做同步，生产页面看不到新补的正文/磁力。
#   所以每补采一批就同步一次，让生产端持续可见。
#
# 用法：
#   bash tools/t66y_enrich_and_sync.sh              # 持续跑（后台）
#   ROUNDS=3 bash tools/t66y_enrich_and_sync.sh     # 只跑 3 轮
#   BATCH=200 CONCURRENCY=4 bash tools/t66y_enrich_and_sync.sh
#
# 凭据：从环境变量读（MC_DB_PASSWORD / POSTGRES_DB_PWD），不写进脚本。
# =============================================================================
set -uo pipefail

ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
cd "$ROOT" || exit 1

PY=".venv/Scripts/python.exe"
[ -x "$PY" ] || PY="python"
LOG_DIR="$ROOT/logs"
LOG="$LOG_DIR/t66y_enrich_sync.log"
mkdir -p "$LOG_DIR"

BATCH="${BATCH:-300}"
CONCURRENCY="${CONCURRENCY:-3}"
PAGE_INTERVAL="${PAGE_INTERVAL:-2}"
ROUNDS="${ROUNDS:-0}"          # 0 = 无限循环
export T66Y_CDP_PORT="${T66Y_CDP_PORT:-9223}"
# 强制隔离：只复用本项目独立 profile 起的调试实例，
# 绝不连用户默认浏览器（那会带来弹窗/登录态/扩展干扰）。
export T66Y_CDP_REQUIRE_ISOLATED_PROFILE="${T66Y_CDP_REQUIRE_ISOLATED_PROFILE:-1}"
export T66Y_CDP_CONNECT_EXISTING="${T66Y_CDP_CONNECT_EXISTING:-1}"

log() { echo "[$(date '+%Y-%m-%d %H:%M:%S')] $*" | tee -a "$LOG"; }

log "=== 详情补采 + 同步生产库 启动 ==="
log "参数：batch=$BATCH concurrency=$CONCURRENCY page_interval=$PAGE_INTERVAL rounds=${ROUNDS:-无限}"
# 限速说明：站点对**详情页**的限流阈值比列表页低得多（实测列表层能连翻
# 366 页，详情页 4 并发 + 1.5s 间隔 9 秒就被 403）。
# 默认取保守值：2 并发 + 4s 间隔（约 0.3 条/s，124,304 条约 4.6 天）。
# 想更快可以调大，但会明显更容易触发 403 —— 触发后会退避 15 分钟重试，
# 反而更慢。
#
# 2026-12-05 02:54 实测：限流是 **IP 级 + 间歇性零星放行**（不是按板块）——
# 连续 7 个不同板块的帖子测下来只有 1 个恰好赶上放行窗口通了，其余全 403。
# 图片下载已拆到独立阶段（走 CDN、不经站点、不受此限流影响），
# 所以这里的 2 并发 + 3s 间隔只针对「详情页导航」，相对宽松。
# 触发 403 会自动退避 15 分钟重试，断点保留。

round=0
while true; do
  round=$((round + 1))
  if [ "$ROUNDS" != "0" ] && [ "$round" -gt "$ROUNDS" ]; then
    log "达到轮次上限 $ROUNDS，退出"
    break
  fi

  log "--- 第 $round 轮：补采 ---"
  # --max-items 必须给上限：不限的话补采器会一直跑，
  # 下面的「同步到生产库」那一步永远执行不到（踩过）。
  "$PY" -u -m tools.t66y_enrich_content \
      --batch "$BATCH" \
      --max-items "$BATCH" \
      --concurrency "$CONCURRENCY" \
      --page-interval "$PAGE_INTERVAL" \
      --log-every 100 \
      --backoff 60 >>"$LOG" 2>&1
  rc=$?
  if [ $rc -ne 0 ]; then
    log "  补采退出码 $rc（退避后重试；断点已保存）"
    sleep 60
  fi

  log "--- 第 $round 轮：同步到生产库 ---"
  "$PY" -u -m tools.t66y_sync_to_pg >>"$LOG" 2>&1
  rc=$?
  if [ $rc -ne 0 ]; then
    log "  同步退出码 $rc（稍后重试）"
    sleep 60
    continue
  fi

  # 同步后打印进度
  "$PY" -m tools.t66y_enrich_content --status 2>&1 | tee -a "$LOG" | head -6

  # 没有待补采的了就退出（补采器自己会退出，这里再确认一次）
  remaining=$("$PY" - <<'PYEOF'
import sqlite3, os
c = sqlite3.connect(os.path.join("database", "sqlite_tables.db"))
print(c.execute("select count(*) from t66y_cdp_item where content_text is null").fetchone()[0])
PYEOF
)
  log "  剩余待补采：$remaining 条"
  if [ "$remaining" = "0" ]; then
    log "全部补采完成，退出"
    break
  fi
  sleep 5
done

log "=== 结束 ==="
