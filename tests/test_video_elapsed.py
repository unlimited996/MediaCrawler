# -*- coding: utf-8 -*-
"""视频列表「耗时」计算单测（tools/video_store.elapsed_seconds）。

背景：旧实现用 `created_at → now` 算耗时，导致**待备份/排队**的条目每刷新
一次数字就涨一次，看起来像"卡住了"。现在只有真正开始处理过的才有耗时。
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from tools.video_store import elapsed_seconds

NOW = datetime.now(timezone.utc)


def _row(**kw):
    base = dict(status="uploaded", created_at=NOW - timedelta(hours=5),
                uploaded_at=None, last_attempt_at=None, ext=None)
    base.update(kw)
    return SimpleNamespace(**base)


def test_deferred_has_no_elapsed():
    """待备份还没开始 → None（界面上是 "-"，不会随刷新增长）。"""
    assert elapsed_seconds(_row(status="deferred", created_at=NOW - timedelta(hours=9))) is None


def test_pending_has_no_elapsed():
    assert elapsed_seconds(_row(status="pending", created_at=NOW - timedelta(minutes=30))) is None


def test_uploaded_uses_started_at_not_created_at():
    """有 started_at 时按它算：排队 4 小时 + 处理 2 分钟 → 120s，而不是 4 小时。"""
    row = _row(status="uploaded",
               created_at=NOW - timedelta(hours=4),
               uploaded_at=NOW,
               ext={"started_at": (NOW - timedelta(seconds=120)).isoformat()})
    assert elapsed_seconds(row) == 120.0


def test_uploaded_falls_back_to_created_at_for_legacy_rows():
    row = _row(status="uploaded", created_at=NOW - timedelta(seconds=60),
               uploaded_at=NOW, ext=None)
    assert elapsed_seconds(row) == 60.0


def test_failed_uses_last_attempt_at():
    row = _row(status="failed", created_at=NOW - timedelta(hours=3),
               last_attempt_at=NOW - timedelta(seconds=30),
               ext={"started_at": (NOW - timedelta(seconds=90)).isoformat()})
    assert elapsed_seconds(row) == 60.0


def test_uploading_counts_up_from_started_at():
    row = _row(status="uploading", created_at=NOW - timedelta(hours=2),
               ext={"started_at": (NOW - timedelta(seconds=45)).isoformat()})
    value = elapsed_seconds(row)
    assert value is not None and 44 <= value <= 70


def test_naive_datetimes_are_treated_as_utc():
    """老数据的时间戳可能没有时区（PG 里 timestamptz 正常，SQLite 会丢）。"""
    row = _row(status="uploaded",
               created_at=datetime.utcnow() - timedelta(seconds=30),
               uploaded_at=datetime.utcnow(), ext=None)
    value = elapsed_seconds(row)
    assert value is not None and 29 <= value <= 45


def test_bad_started_at_falls_back_instead_of_raising():
    row = _row(status="uploaded", created_at=NOW - timedelta(seconds=10),
               uploaded_at=NOW, ext={"started_at": "not-a-date"})
    assert elapsed_seconds(row) == 10.0
