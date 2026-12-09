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
SYNC_LOCK="logs/.t66y_sync.lock"

# 增量同步的水位线文件：记录上次同步到的源库 crawled_at 上限。
# 为什么用增量而不是每轮全量：全量 upsert 12 万行实测 ~13-20 分钟，
# 而日常增量抓取只新增几十条 —— 每 20 分钟全量重跑纯属浪费，
# 还会和抓取任务抢源库的读锁。
# 水位线取「本轮实际同步到的最大 crawled_at」，下一轮从该点继续。
# 留 60s 重叠窗口，避免边界行漏同步（抓取与同步并发时，
# 同一秒内入库的行可能落在水位线两侧）。
SINCE_FILE="${SINCE_FILE:-logs/.t66y_sync_since}"
OVERLAP_SEC="${OVERLAP_SEC:-60}"

mkdir -p logs

read_since() {
    if [ -f "$SINCE_FILE" ]; then
        cat "$SINCE_FILE" 2>/dev/null | tr -d '\r\n'
    fi
}

write_since() {
    # 取源库当前最大 crawled_at 作为下一轮的水位线
    local ts
    ts=$(.venv/Scripts/python.exe -c "
import sqlite3
c=sqlite3.connect('database/sqlite_tables.db',timeout=60)
r=c.execute('SELECT MAX(crawled_at) FROM t66y_cdp_item').fetchone()[0]
print(r or '')
" 2>/dev/null | tr -d '\r\n')
    if [ -n "$ts" ]; then
        printf '%s' "$ts" > "$SINCE_FILE"
        echo "$ts"
    fi
}

# ⚠️ 日志轮转：旧实现每轮都往同一个文件追加，且「跳过本轮」分支
# **没有 sleep** → 锁一旦残留就变成**忙循环**，几小时能写 130MB 垃圾日志
#（2026-12-08 17:18 → 12-09 19:25 就是这样把同步彻底卡死的）。
# 现在：① 跳过时也 sleep；② 日志超过上限就轮转。
MAX_LOG_BYTES="${MAX_LOG_BYTES:-20971520}"   # 20MB

rotate_log() {
    if [ -f "$LOG" ]; then
        sz=$(wc -c < "$LOG" 2>/dev/null || echo 0)
        if [ "$sz" -gt "$MAX_LOG_BYTES" ]; then
            mv -f "$LOG" "${LOG}.1"
        fi
    fi
}

# 锁是否陈旧（写入的 PID 已不存在）。
# 强杀（TaskStop / kill -9）时 finally 不会执行 → 锁文件残留 → 循环永远跳过。
#
# ⚠️ PID 域陷阱：Git Bash 下 `$$` 返回的是 **MSYS 内部 PID**（如 510），
#    与 Windows 原生 PID（如 449）**不是同一个域** —— 拿 `$$` 去 tasklist 查
#    永远查不到 → 陈旧锁判定恒为真 → 真实在跑的同步会被误杀成"陈旧"。
#    解决：锁里写 **Windows 原生 PID**（用 cygpath 的 MSYS 域 → 原生映射，
#    或直接让 python 取 os.getpid()），探测时用 tasklist 比对原生 PID。
lock_is_stale() {
    [ -f "$SYNC_LOCK" ] || return 1
    local pid
    pid=$(cat "$SYNC_LOCK" 2>/dev/null | tr -cd '0-9')
    [ -n "$pid" ] || return 0          # 空/非法内容 → 视为陈旧
    # 用原生 PID 探测（tasklist 只认 Windows PID）
    if tasklist //FI "PID eq $pid" 2>/dev/null | grep -qE "^[A-Za-z].*$pid"; then
        return 1                       # 进程还活着 → 锁有效
    fi
    # tasklist 匹配不上时不能直接判死：可能是 MSYS PID 域不匹配。
    # 用 ps 再兜一次（MSYS 域能查到 MSYS PID），两边都查不到才判陈旧。
    if ps -p "$pid" > /dev/null 2>&1; then
        return 1
    fi
    return 0                           # 两边都查不到 → 陈旧
}

echo "[$(date '+%F %T')] 同步循环启动，每 ${INTERVAL}s 一次" >> "$LOG"

# 先立即跑一轮，再进入间隔 —— 「恢复并启动」应该马上生效，
# 而不是干等一个 INTERVAL 才跑第一次。
while true; do
    rotate_log

    # ⚠️ 这里**不**因回填任务在跑就跳过：
    #   同步对源 SQLite 只**读**（写的是 PG），回填任务写的是源库 ——
    #   读写并发在 WAL 模式下是安全的（之前那次崩溃是两个进程**都写**源库）。
    #   真正要防的是「两个同步循环同时跑」，用**同步自己的锁**。
    if [ -f "$SYNC_LOCK" ]; then
        if lock_is_stale; then
            echo "[$(date '+%F %T')] 发现陈旧同步锁（pid=$(cat "$SYNC_LOCK" 2>/dev/null) 已不存在），清理后继续" >> "$LOG"
            rm -f "$SYNC_LOCK"
        else
            echo "[$(date '+%F %T')] 已有同步进程在跑（$SYNC_LOCK 存在），跳过本轮" >> "$LOG"
            # ⚠️ 必须 sleep：否则就是忙循环，会把日志刷成百 MB 垃圾。
            sleep 30
            continue
        fi
    fi

    echo "[$(date '+%F %T')] 开始同步" >> "$LOG"
    # ⚠️ 锁里必须写 **Windows 原生 PID**，不能写 `$$`：
    #    Git Bash 的 `$$` 是 MSYS 内部 PID，与 tasklist 认的原生 PID 不同域，
    #    会让陈旧锁探测恒为真（详见 lock_is_stale 的说明）。
    #    这里让 python 自己写 os.getpid() —— 它返回的正是原生 PID。
    .venv/Scripts/python.exe -c "import os,sys; open(sys.argv[1],'w').write(str(os.getpid()))" "$SYNC_LOCK"
    # ⚠️ 超时必须**大于**一轮完整同步的耗时：
    #   12 万行全量 upsert 实测需 ~13-20 分钟（回填任务同时在写源库时更慢，
    #   WAL 竞争会拖慢读取）。原来的 900s（15 分钟）不够，
    #   会把进程砍在半路 → 失败清单来不及落盘 → 数据停在半截。
    #   增量模式下只需几秒，超时按增量/全量分别给足余量。
    SINCE_ARG=$(read_since)
    if [ -n "$SINCE_ARG" ]; then
        # 水位线往前挪 OVERLAP_SEC 秒，重叠窗口防漏同步
        SINCE_ISO=$(.venv/Scripts/python.exe -c "
import sys, datetime
ts = sys.argv[1].strip().replace('T', ' ')
try:
    d = datetime.datetime.fromisoformat(ts) - datetime.timedelta(seconds=int(sys.argv[2]))
    print(d.strftime('%Y-%m-%d %H:%M:%S'))
except Exception:
    print('')
" "$SINCE_ARG" "$OVERLAP_SEC" 2>/dev/null | tr -d '\r\n')
        if [ -n "$SINCE_ISO" ]; then
            echo "[$(date '+%F %T')] 增量同步（crawled_at >= ${SINCE_ISO}）" >> "$LOG"
            timeout "${SYNC_TIMEOUT:-3600}" .venv/Scripts/python.exe -m tools.t66y_sync_to_pg \
                --since "$SINCE_ISO" >> "$LOG" 2>&1
        else
            echo "[$(date '+%F %T')] 水位线格式异常，改用全量同步" >> "$LOG"
            timeout "${SYNC_TIMEOUT:-3600}" .venv/Scripts/python.exe -m tools.t66y_sync_to_pg >> "$LOG" 2>&1
        fi
    else
        echo "[$(date '+%F %T')] 首次同步（水位线未建立），执行全量" >> "$LOG"
        timeout "${SYNC_TIMEOUT:-3600}" .venv/Scripts/python.exe -m tools.t66y_sync_to_pg >> "$LOG" 2>&1
    fi
    rc=$?
    rm -f "$SYNC_LOCK"
    # 同步成功后推进水位线（失败则保持不变，下轮重试）
    if [ "$rc" -eq 0 ]; then
        new_ts=$(write_since)
        [ -n "$new_ts" ] && echo "[$(date '+%F %T')] 水位线已推进到 ${new_ts}" >> "$LOG"
    fi
    scanned=$(.venv/Scripts/python.exe -m tools.t66y_full_repair --status 2>/dev/null \
        | grep '已确认详情' | grep -oE '[0-9,]+' | head -1)
    echo "[$(date '+%F %T')] 同步结束 rc=$rc（已确认详情 ${scanned:-?}）" >> "$LOG"
    sleep "$INTERVAL"
done
