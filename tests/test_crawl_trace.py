# -*- coding: utf-8 -*-
"""抓取追踪（tools/crawl_trace.py）的回归测试。

覆盖三件事，任何一件退化都会让「事后排查」重新变成翻日志文本：
1. 每行 JSON 的字段完整、可被 jq 检索（run/goal/status/耗时/异常都在）；
2. 敏感信息（Cookie / 签名 / 代理口令 / 手机号）不会落盘；
3. 追踪自身出问题不能影响抓取（写盘失败静默、禁用后不产生文件）。
"""
import asyncio
import json
from pathlib import Path

import pytest

from tools import crawl_trace


@pytest.fixture(autouse=True)
def _isolated(tmp_path, monkeypatch):
    """每个用例独立目录 + 干净上下文，避免测试互相污染。"""
    monkeypatch.setenv("CRAWL_TRACE_DIR", str(tmp_path))
    monkeypatch.setenv("CRAWL_TRACE", "1")
    monkeypatch.setenv("MC_RUN_ID", "143")
    monkeypatch.setenv("MC_TASK_ID", "27")
    monkeypatch.setenv("MC_PLATFORM", "xhs")
    monkeypatch.setenv("MC_TRIGGER", "scheduled")
    monkeypatch.delenv("MC_TRACE_PROC", raising=False)
    crawl_trace._stats.reset()
    crawl_trace._endpoint_seq.clear()
    yield
    crawl_trace._stats.reset()
    crawl_trace._endpoint_seq.clear()


def _read_lines(tmp_path: Path):
    files = sorted(tmp_path.glob("crawl-*.jsonl"))
    assert files, "没有生成 trace 文件"
    return [json.loads(line) for line in files[-1].read_text("utf-8").splitlines() if line.strip()]


def test_event_carries_context_and_fields(tmp_path):
    crawl_trace.event("run_start", trigger="scheduled", target="关键词A",
                      storage="jsonl", data_dir="data")

    rec = _read_lines(tmp_path)[-1]
    assert rec["kind"] == "run_start"
    assert rec["schema"] == crawl_trace.SCHEMA
    assert rec["run_id"] == 143 and rec["task_id"] == 27
    assert rec["platform"] == "xhs"
    assert rec["target"] == "关键词A" and rec["storage"] == "jsonl"
    assert rec["ts"] and rec["epoch_ms"] and rec["pid"]


def test_request_span_records_status_and_retry_seq(tmp_path):
    async def _run():
        async with crawl_trace.request_span("xhs", "post",
                                            "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes",
                                            page=1) as span:
            await asyncio.sleep(0)
            span.set(status=200, size=8021)
        # 同一端点第二次：retry_seq 递增，能看出重试
        async with crawl_trace.request_span("xhs", "POST",
                                            "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes") as span:
            span.set(status=461, size=12)

    asyncio.run(_run())

    http = [r for r in _read_lines(tmp_path) if r["kind"] == "http"]
    assert len(http) == 2
    first, second = http
    assert first["endpoint"] == "/api/sns/web/v1/search/notes"
    assert first["method"] == "POST" and first["status"] == 200 and first["ok"] is True
    assert first["duration_ms"] >= 0 and first["bytes"] == 8021
    assert first["retry_seq"] == 1 and second["retry_seq"] == 2
    assert second["ok"] is False


def test_request_span_records_exception(tmp_path):
    async def _run():
        async with crawl_trace.request_span(
                "xhs", "GET", "https://edith.xiaohongshu.com/api/sns/web/v1/feed"):
            raise TimeoutError("read timeout: web_session=abcdef123456")

    with pytest.raises(TimeoutError):
        asyncio.run(_run())

    rec = [r for r in _read_lines(tmp_path) if r["kind"] == "http"][-1]
    # status=0 表示「没拿到响应」（超时/断连/取消）
    assert rec["status"] == 0 and rec["ok"] is False
    assert "TimeoutError" in rec["error"]
    # 报错信息里的 Cookie 必须被抹掉
    assert "abcdef123456" not in rec["error"]


def test_risk_hit_is_counted_and_labelled(tmp_path):
    crawl_trace.risk_hit("captcha", endpoint="https://edith.xiaohongshu.com/api/sns/web/v1/feed",
                         status=461, verify_type="1", verify_uuid="u-1")

    rec = [r for r in _read_lines(tmp_path) if r["kind"] == "risk"][-1]
    assert rec["signal"] == "captcha" and rec["status"] == 461
    assert rec["endpoint"] == "/api/sns/web/v1/feed"
    assert crawl_trace._stats.risk_hits == 1


def test_summary_aggregates_requests(tmp_path):
    async def _run():
        for status in (200, 200, 500):
            async with crawl_trace.request_span(
                    "xhs", "GET", "https://edith.xiaohongshu.com/api/sns/web/v1/user_posted") as span:
                span.set(status=status, size=10)

    asyncio.run(_run())
    crawl_trace.flush_summary()

    summary = [r for r in _read_lines(tmp_path) if r["kind"] == "client_summary"][-1]
    assert summary["requests"] == 3
    assert summary["failed"] == 1
    assert summary["bytes_total"] == 30
    assert summary["by_status"]["200"] == 2
    assert summary["p50_ms"] is not None


def test_sensitive_values_are_masked():
    assert "abc" not in crawl_trace.mask_secret("abc123")
    assert crawl_trace.mask_secret("abc123").startswith("#")
    assert crawl_trace.mask_proxy("http://user:pw@1.2.3.4:8080") == "http://1.2.3.4:8080"
    assert crawl_trace.mask_proxy(None) == ""

    text = crawl_trace.scrub_text(
        "Cookie: web_session=deadbeef; a1=xyz; Authorization: Bearer t; 13812345678")
    for secret in ("deadbeef", "xyz", "Bearer t", "13812345678"):
        assert secret not in text


def test_endpoint_drops_unknown_query_and_truncates_keyword():
    endpoint = crawl_trace.normalize_endpoint(
        "https://edith.xiaohongshu.com/api/sns/web/v1/search/notes"
        "?keyword=" + "长" * 40 + "&page=2&x-s=SECRETSIGN&token=tok")
    assert endpoint.startswith("/api/sns/web/v1/search/notes?")
    assert "x-s" not in endpoint and "token" not in endpoint and "SECRETSIGN" not in endpoint
    assert "page=2" in endpoint
    assert "长" * 25 not in endpoint  # 关键词被截断到 24 字 + 省略号


def test_disabled_writes_nothing(tmp_path, monkeypatch):
    monkeypatch.setenv("CRAWL_TRACE", "0")
    crawl_trace.event("run_start", target="x")

    assert not list(tmp_path.glob("crawl-*.jsonl"))


def test_write_failure_never_raises(monkeypatch, tmp_path):
    # 指向一个「文件」而不是目录：mkdir 必然失败，但调用方不能感知异常
    blocker = tmp_path / "blocked"
    blocker.write_text("x", encoding="utf-8")
    monkeypatch.setenv("CRAWL_TRACE_DIR", str(blocker / "sub"))

    crawl_trace.event("run_start", target="x")  # 不抛即通过
