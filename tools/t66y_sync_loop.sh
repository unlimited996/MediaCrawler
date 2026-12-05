#!/usr/bin/env bash
# 详情回填期间周期性把 t66y_cdp_item 同步到生产 PG。
# 回填是长任务（受站点限流制约），不能等它全跑完才同步一次；
# 每 20 分钟同步一次，保证生产库的数据持续更新。
set -uo pipefail
cd "$(dirname "$0")/.."

export POSTGRES_DB_PWD="${POSTGRES_DB_PWD:-Ccs@0625}"
export POSTGRES_DB_HOST="${POSTGRES_DB_HOST:-192.168.10.38}"
export POSTGRES_DB_PORT="${POSTGRES_DB_PORT:-4321}"
export POSTGRES_DB_USER="${POSTGRES_DB_USER:-im}"
export POSTGRES_DB_NAME="${POSTGRES_DB_NAME:-imdb}"

INTERVAL="${INTERVAL:-1200}"
LOG="logs/t66y_sync_loop.log"

mkdir -p logs
echo "[$(date '+%F %T')] 同步循环启动，每 ${INTERVAL}s 一次" >> "$LOG"

while true; do
    sleep "$INTERVAL"
    # 抓取进程在跑时**跳过本轮**同步：两者同时操作同一份 WAL 模式的 SQLite
    # 会互相踩（实测两个进程相隔 19s 相继抛
    # "attempt to write a readonly database" 崩溃）。
    LOCK="logs/.t66y_repair.lock"
    if [ -f "$LOCK" ]; then
        echo "[$(date '+%F %T')] 检测到回填进程在跑（$LOCK 存在），跳过本轮同步" >> "$LOG"
        continue
    fi
    echo "[$(date '+%F %T')] 开始同步" >> "$LOG"
    timeout 900 .venv/Scripts/python.exe -m tools.t66y_sync_to_pg >> "$LOG" 2>&1
    rc=$?
    scanned=$(.venv/Scripts/python.exe -m tools.t66y_full_repair --status 2>/dev/null \
        | grep '已确认详情' | grep -oE '[0-9,]+' | head -1)
    echo "[$(date '+%F %T')] 同步结束 rc=$rc（已确认详情 ${scanned:-?}）" >> "$LOG"
done
