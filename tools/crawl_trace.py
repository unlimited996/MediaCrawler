# -*- coding: utf-8 -*-
"""结构化抓取追踪（run 级 + 请求级）。

为什么需要它
------------
排查「抓到一半没了 / 被风控拦了 / 某一篇一直失败」时，原来只有两种材料：
  * `scheduler_live.jsonl`：自由文本 `msg`，只能人眼看；
  * `scheduled_task_run.log_json`：子进程 stdout 的最后 200 行。
两者都回答不了「这轮到底打了哪些接口、每个请求多久、重试了几次、谁返回了 461」。
本模块把每个请求、每次风控命中、每轮起止都写成 **一行一个 JSON**，便于 grep / jq /
导入表格做时序分析。

文件与格式
----------
    logs/trace/crawl-YYYYMMDD.jsonl      （按天切分，单文件超 20MB 后滚动为 .1）

每行公共字段：schema / ts / epoch_ms / kind / run_id / task_id / platform / proc / pid
kind 取值与专属字段：

    session_start  source(manual|scheduled) crawler_type login_type
    run_start      trigger task_name target storage data_dir
    run_end        status duration_ms new updated skipped attempts exit_code error
    http           endpoint method status ok duration_ms bytes retry_seq risk error proxy
    risk           signal(captcha|http_block) status verify_type verify_uuid endpoint
    client_summary requests failed risk_hits bytes_total p50_ms p95_ms max_ms by_status

约定
----
* **绝不因为追踪失败影响抓取**：所有写盘/格式化都吞异常。
* **不落敏感信息**：Cookie / 签名头 / 代理口令 / 手机号一律脱敏（见 `_mask_*`）。
* 只依赖标准库，library 精简镜像 import 它也不会拖进浏览器依赖。
* `CRAWL_TRACE=0` 可整体关闭；`CRAWL_TRACE_DIR` 可改输出目录。
"""
from __future__ import annotations

import atexit
import hashlib
import json
import os
import re
import socket
import threading
import time
from contextlib import asynccontextmanager
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional
from urllib.parse import parse_qsl, urlsplit, urlunsplit

SCHEMA = 1

#: 单文件滚动阈值（20MB）：按天分文件后再兜一层，避免长期运行把盘写满
MAX_FILE_BYTES = 20 * 1024 * 1024
#: 延迟样本上限（算分位数用，避免长跑任务吃内存）
MAX_LATENCY_SAMPLES = 5000
#: URL query 里允许原样保留的键（其余一律丢弃，防止把 cookie/token 带进日志）。
#: 只收「定位抓取对象」的标识符，签名/token/session 类参数一律不保留。
_KEEP_QUERY_KEYS = {
    "page", "page_size", "num", "limit", "cursor", "sort", "type", "source",
    "keyword", "search_id", "q", "kw", "pn", "rn", "offset",
    "id", "note_id", "user_id", "uid", "sec_uid", "mid", "bvid", "aid", "cid",
    "aweme_id", "item_id", "photo_id", "comment_id", "root_comment_id",
}
#: 会出现在报错文本里的敏感键
_SECRET_PATTERNS = [
    re.compile(r"(web_session=)[^;&\s]+", re.I),
    re.compile(r"\b(a1=)[^;&\s]+", re.I),
    re.compile(r"(authorization:\s*)\S+", re.I),
    re.compile(r"(x-s:\s*)\S+", re.I),
    re.compile(r"(x-t:\s*)\S+", re.I),
    re.compile(r"(cookie:\s*).+", re.I),
    re.compile(r"(token=)[^;&\s]+", re.I),
    re.compile(r"\b(1[3-9]\d{9})\b"),
]

_lock = threading.RLock()


def _now() -> datetime:
    return datetime.now().astimezone()


def _enabled() -> bool:
    return str(os.environ.get("CRAWL_TRACE", "1")).strip().lower() not in ("0", "false", "off", "no")


def _project_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _trace_dir() -> Path:
    custom = (os.environ.get("CRAWL_TRACE_DIR") or "").strip()
    base = Path(custom) if custom else _project_root() / "logs" / "trace"
    return base


# ---------------------------------------------------------------------------
# 脱敏
# ---------------------------------------------------------------------------
def mask_secret(value: Optional[str]) -> str:
    """把密钥类字符串变成「不可逆指纹 + 长度」，既能关联又不泄露原值。"""
    if not value:
        return ""
    digest = hashlib.sha256(value.encode("utf-8", "replace")).hexdigest()[:10]
    return f"#{digest}:{len(value)}"


def mask_proxy(proxy: Optional[str]) -> str:
    """http://user:pass@host:port → http://host:port （去掉账号口令）。"""
    if not proxy:
        return ""
    try:
        parts = urlsplit(proxy)
        host = parts.hostname or ""
        port = f":{parts.port}" if parts.port else ""
        return f"{parts.scheme or 'http'}://{host}{port}"
    except Exception:
        return "<proxy>"


def scrub_text(text: Any, limit: int = 300) -> str:
    """清掉报错文本里可能夹带的 Cookie / 签名 / 手机号。"""
    s = str(text or "")
    for pattern in _SECRET_PATTERNS:
        if pattern.groups:
            s = pattern.sub(lambda m: (m.group(1) if m.lastindex else "") + "***", s)
        else:
            s = pattern.sub("1**********", s)
    s = s.replace("\n", " ").replace("\r", " ")
    return s[:limit]


def normalize_endpoint(url: str) -> str:
    """只保留 path + 白名单 query，丢掉 token/签名/未知参数。"""
    try:
        parts = urlsplit(url or "")
        kept = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=False)
                if k in _KEEP_QUERY_KEYS]
        trimmed = [(k, (v[:24] + "…" if len(v) > 24 else v)) for k, v in kept]
        query = "&".join(f"{k}={v}" for k, v in trimmed)
        path = parts.path or "/"
        return urlunsplit(("", "", path, query, ""))
    except Exception:
        return "<url>"


# ---------------------------------------------------------------------------
# 计数器（供 client_summary 用）
# ---------------------------------------------------------------------------
class _Stats:
    def __init__(self) -> None:
        self.requests = 0
        self.failed = 0
        self.risk_hits = 0
        self.bytes_total = 0
        self.latencies: List[float] = []
        self.by_status: Dict[str, int] = {}
        self.by_endpoint: Dict[str, int] = {}

    def reset(self) -> None:
        self.__init__()  # type: ignore[misc]

    def add(self, *, status: Optional[int], ok: bool, duration_ms: float,
            size: Optional[int], endpoint: str) -> None:
        self.requests += 1
        if not ok:
            self.failed += 1
        if size:
            self.bytes_total += int(size)
        self.by_status[str(status if status is not None else "err")] = \
            self.by_status.get(str(status if status is not None else "err"), 0) + 1
        self.by_endpoint[endpoint] = self.by_endpoint.get(endpoint, 0) + 1
        if len(self.latencies) < MAX_LATENCY_SAMPLES:
            self.latencies.append(float(duration_ms))

    def pct(self, p: float) -> Optional[float]:
        if not self.latencies:
            return None
        data = sorted(self.latencies)
        idx = min(len(data) - 1, max(0, int(round((p / 100) * (len(data) - 1)))))
        return round(data[idx], 1)


_stats = _Stats()
_endpoint_seq: Dict[str, int] = {}


# ---------------------------------------------------------------------------
# 上下文
# ---------------------------------------------------------------------------
def _ctx() -> Dict[str, Any]:
    return {
        "run_id": _as_int(os.environ.get("MC_RUN_ID")),
        "task_id": _as_int(os.environ.get("MC_TASK_ID")),
        "platform": (os.environ.get("MC_PLATFORM") or "").strip(),
        "source": (os.environ.get("MC_TRIGGER") or "unknown").strip(),
    }


def _as_int(value: Any) -> Optional[int]:
    try:
        text = str(value or "").strip()
        return int(text) if text else None
    except (TypeError, ValueError):
        return None


def current_context() -> Dict[str, Any]:
    return _ctx()


def set_context(**fields: Any) -> None:
    """进程内补上下文（例如 main.py 里补 platform/source），同时写回环境变量。"""
    mapping = {"platform": "MC_PLATFORM", "source": "MC_TRIGGER",
               "run_id": "MC_RUN_ID", "task_id": "MC_TASK_ID"}
    for key, env_key in mapping.items():
        if key in fields and fields[key] is not None:
            os.environ[env_key] = str(fields[key])


# ---------------------------------------------------------------------------
# 写盘
# ---------------------------------------------------------------------------
def _current_file() -> Path:
    directory = _trace_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / f"crawl-{_now():%Y%m%d}.jsonl"
    try:
        if path.exists() and path.stat().st_size > MAX_FILE_BYTES:
            rotated = path.with_suffix(path.suffix + ".1")
            if rotated.exists():
                rotated.unlink()
            path.rename(rotated)
    except Exception:
        pass
    return path


def trace_file() -> str:
    """当前 trace 文件路径（相对项目根，便于展示）。"""
    try:
        path = _current_file()
        root = _project_root()
        try:
            return str(path.relative_to(root))
        except ValueError:
            return str(path)
    except Exception:
        return ""


def event(kind: str, **fields: Any) -> None:
    """写一条追踪事件；任何异常都吞掉，绝不影响抓取。"""
    if not _enabled():
        return
    try:
        record: Dict[str, Any] = {
            "schema": SCHEMA,
            "ts": _now().isoformat(timespec="milliseconds"),
            "epoch_ms": int(time.time() * 1000),
            "kind": kind,
            "proc": "child" if os.environ.get("MC_TRACE_PROC") == "child" else "worker",
            "pid": os.getpid(),
            "host": socket.gethostname()[:32],
        }
        record.update({k: v for k, v in _ctx().items() if v not in (None, "")})
        for key, value in fields.items():
            if value is None:
                continue
            if isinstance(value, str):
                value = value[:400]
            record[key] = value
        # trigger 比 env 里的 source 更权威（同一 worker 进程可能先后跑多种触发方式）
        if "trigger" in record:
            record["source"] = record["trigger"]
        line = json.dumps(record, ensure_ascii=False, separators=(",", ":"))
        with _lock:
            with open(_current_file(), "a", encoding="utf-8") as fh:
                fh.write(line + "\n")
    except Exception:
        pass


# ---------------------------------------------------------------------------
# 请求 span
# ---------------------------------------------------------------------------
class RequestSpan:
    """一次 HTTP 调用的计时/结果载体；由 `request_span()` 负责落盘。"""

    __slots__ = ("platform", "method", "url", "endpoint", "extra", "started",
                 "status", "size", "error", "risk")

    def __init__(self, platform: str, method: str, url: str, extra: Dict[str, Any]):
        self.platform = platform
        self.method = (method or "GET").upper()
        self.url = url or ""
        self.endpoint = normalize_endpoint(self.url)
        self.extra = extra
        self.started = time.perf_counter()
        self.status: Optional[int] = None
        self.size: Optional[int] = None
        self.error = ""
        self.risk = ""

    def set(self, *, status: Optional[int] = None, size: Optional[int] = None,
            risk: str = "") -> None:
        """在拿到响应后回填状态（不影响异常路径）。"""
        if status is not None:
            self.status = int(status)
        if size is not None:
            self.size = int(size)
        if risk:
            self.risk = risk

    def _emit(self) -> None:
        duration_ms = round((time.perf_counter() - self.started) * 1000, 1)
        ok = bool(self.status and 200 <= self.status < 400 and not self.error)
        with _lock:
            _endpoint_seq[self.endpoint] = _endpoint_seq.get(self.endpoint, 0) + 1
            retry_seq = _endpoint_seq[self.endpoint]
        _stats.add(status=self.status, ok=ok, duration_ms=duration_ms,
                   size=self.size, endpoint=self.endpoint)
        payload = {
            "endpoint": self.endpoint,
            "method": self.method,
            # 0 = 请求没有拿到任何响应（超时/连接断开/被取消），
            # 不用 null 是为了让 jq 统计时不必处理缺键
            "status": self.status if self.status is not None else 0,
            "ok": ok,
            "duration_ms": duration_ms,
            "bytes": self.size,
            "retry_seq": retry_seq,
            "risk": self.risk or None,
            "error": self.error or None,
        }
        payload.update(self.extra)
        if not self.platform:
            payload.pop("platform", None)
        event("http", platform=self.platform, **payload)


@asynccontextmanager
async def request_span(platform: str, method: str, url: str, **extra: Any):
    """包住一次真实 HTTP 调用：成功/异常/取消都会留下一条 `http` 记录。"""
    span = RequestSpan(platform, method, url, extra)
    try:
        yield span
    except BaseException as exc:  # 含 CancelledError：也要留下"这发没回来"
        span.error = f"{type(exc).__name__}: {scrub_text(exc, 160)}"
        raise
    finally:
        span._emit()


def risk_hit(signal: str, *, endpoint: str = "", status: Optional[int] = None,
             verify_type: str = "", verify_uuid: str = "", **extra: Any) -> None:
    """风控命中（461/471/401/403/429）单独记一条，便于统计 TTFV。"""
    with _lock:
        _stats.risk_hits += 1
    event("risk", signal=signal, endpoint=normalize_endpoint(endpoint) if endpoint else "",
          status=status, verify_type=verify_type, verify_uuid=verify_uuid, **extra)


def session_start(*, platform: str = "", crawler_type: str = "",
                  login_type: str = "", source: str = "") -> None:
    """抓取进程启动时调用一次：声明这一轮要抓什么、用什么登录、数据往哪落。"""
    if platform:
        set_context(platform=platform)
    if source:
        set_context(source=source)
    os.environ["MC_TRACE_PROC"] = "child"
    event("session_start", crawler_type=crawler_type, login_type=login_type,
          source=source or _ctx().get("source"))


def _summary_payload() -> Dict[str, Any]:
    with _lock:
        stats = _Stats()
        stats.requests = _stats.requests
        stats.failed = _stats.failed
        stats.risk_hits = _stats.risk_hits
        stats.bytes_total = _stats.bytes_total
        stats.latencies = list(_stats.latencies)
        stats.by_status = dict(_stats.by_status)
        top = sorted(_stats.by_endpoint.items(), key=lambda kv: kv[1], reverse=True)[:10]
    return {
        "requests": stats.requests,
        "failed": stats.failed,
        "risk_hits": stats.risk_hits,
        "bytes_total": stats.bytes_total,
        "p50_ms": stats.pct(50),
        "p95_ms": stats.pct(95),
        "max_ms": round(max(stats.latencies), 1) if stats.latencies else None,
        "by_status": stats.by_status,
        "top_endpoints": dict(top),
    }


def flush_summary() -> None:
    """写 `client_summary`（进程退出时由 atexit 调用，也可手动调）。"""
    if not _enabled():
        return
    with _lock:
        if _stats.requests == 0:
            return
        payload = _summary_payload()
        _stats.reset()
    event("client_summary", **payload)


atexit.register(flush_summary)
