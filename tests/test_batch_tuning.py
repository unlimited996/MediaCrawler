# -*- coding: utf-8 -*-
"""备份吞吐调参、队列顺序、终态隔离与恢复的单测。

对应四项改造：
  1. 批处理参数环境变量化（`MEDIA_BACKUP_BATCH_LIMIT` / `_CONCURRENCY` 等）；
  2. 队列调度「新图优先」；
  3. 失败项终态隔离 + 手动恢复（`restore_videos`）；
  4. 视频批内并发默认 2 → 3。
"""
from __future__ import annotations

import pytest

from tools import media_backup as mb
from tools import video_store as vs


# ---------------------------------------------------------------------------
# 1) 参数环境变量化
# ---------------------------------------------------------------------------

def test_batch_params_defaults(monkeypatch):
    monkeypatch.delenv(mb.BATCH_LIMIT_ENV, raising=False)
    monkeypatch.delenv(mb.BATCH_CONCURRENCY_ENV, raising=False)
    assert mb.batch_params() == (mb._DEFAULT_BATCH_LIMIT, mb._DEFAULT_BATCH_CONCURRENCY)


def test_batch_params_from_env(monkeypatch):
    monkeypatch.setenv(mb.BATCH_LIMIT_ENV, "300")
    monkeypatch.setenv(mb.BATCH_CONCURRENCY_ENV, "24")
    assert mb.batch_params() == (300, 24)


@pytest.mark.parametrize("raw", ["", "abc", "0", "-5", None])
def test_batch_params_reject_bad_values(monkeypatch, raw):
    if raw is None:
        monkeypatch.delenv(mb.BATCH_LIMIT_ENV, raising=False)
    else:
        monkeypatch.setenv(mb.BATCH_LIMIT_ENV, raw)
    limit, _ = mb.batch_params()
    assert limit == mb._DEFAULT_BATCH_LIMIT


# ---------------------------------------------------------------------------
# 2) 新图优先
# ---------------------------------------------------------------------------

def test_batch_order_default_is_newest(monkeypatch):
    monkeypatch.delenv(mb.BATCH_ORDER_ENV, raising=False)
    assert mb.batch_order() == "newest"


def test_batch_order_can_be_oldest(monkeypatch):
    monkeypatch.setenv(mb.BATCH_ORDER_ENV, "oldest")
    assert mb.batch_order() == "oldest"


def test_batch_order_garbage_falls_back_to_newest(monkeypatch):
    monkeypatch.setenv(mb.BATCH_ORDER_ENV, "whatever")
    assert mb.batch_order() == "newest"


def test_order_columns_newest_uses_last_activity(monkeypatch):
    """新图优先要按「最近一次动静」倒序 —— 只看 created_at 会让重试项永远排不上。"""
    monkeypatch.delenv(mb.BATCH_ORDER_ENV, raising=False)
    cols = mb.order_columns()
    assert len(cols) == 1
    sql = str(cols[0])
    assert "coalesce" in sql.lower()
    assert "DESC" in sql.upper()


def test_order_columns_oldest_uses_id_asc(monkeypatch):
    monkeypatch.setenv(mb.BATCH_ORDER_ENV, "oldest")
    cols = mb.order_columns()
    assert "id" in str(cols[0]).lower()
    assert "ASC" in str(cols[0]).upper()


# ---------------------------------------------------------------------------
# 3) 视频终态隔离 + 手动恢复
# ---------------------------------------------------------------------------

def test_restore_videos_is_exported():
    assert callable(vs.restore_videos)


def test_restore_videos_signature_allows_bulk():
    import inspect

    sig = inspect.signature(vs.restore_videos)
    assert "ids" in sig.parameters
    # 默认 None = 恢复全部终态失败
    assert sig.parameters["ids"].default is None


# ---------------------------------------------------------------------------
# 4) 视频并发默认 3
# ---------------------------------------------------------------------------

def test_video_batch_concurrency_default_is_three():
    assert vs._BATCH_CONCURRENCY == 3, "视频批内并发默认应为 3（原 2 太保守）"


def test_video_archive_timeout_default_is_relaxed():
    assert vs._ARCHIVE_TIMEOUT >= 1800, "总超时过紧会让已下载的产物被作废重下"
