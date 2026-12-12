# -*- coding: utf-8 -*-
"""视频封面（抽帧生成）相关单测。

封面是转储时顺带做的：ffmpeg 抽第 1 秒一帧 → 上传成 `xxx-cover.jpg`。
这里覆盖三件事：
  1. 封面对象键的命名规则；
  2. ffmpeg 不可用时**安静失败**（绝不能因此让转储失败）；
  3. 字段序列化会带上 cover_key（前端据此拼 cover_url）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

from tools import video_store as vs


def test_cover_key_naming():
    assert vs.cover_key_for("videos/t66y/123/abc.mp4") == "videos/t66y/123/abc-cover.jpg"
    # 大写后缀也要认
    assert vs.cover_key_for("a/B.MP4") == "a/B-cover.jpg"
    # 非 mp4（HLS 转出来的也可能叫别的）直接追加
    assert vs.cover_key_for("a/b.bin") == "a/b.bin-cover.jpg"
    assert vs.cover_key_for("") == "-cover.jpg"


def test_extract_cover_returns_false_without_ffmpeg(monkeypatch, tmp_path):
    """ffmpeg 不可用时只返回 False，不抛异常（转储不能因为封面失败）。"""
    import media_downloader.ffmpeg as ffmpeg_mod

    monkeypatch.setattr(ffmpeg_mod, "ffmpeg_path", lambda: None)
    ok = asyncio.run(vs._extract_cover(tmp_path / "in.mp4", tmp_path / "c.jpg"))
    assert ok is False


def test_extract_cover_rejects_missing_source(monkeypatch, tmp_path):
    """源文件不存在时同样安静失败。"""
    import media_downloader.ffmpeg as ffmpeg_mod

    monkeypatch.setattr(ffmpeg_mod, "ffmpeg_path", lambda: "ffmpeg")
    ok = asyncio.run(vs._extract_cover(tmp_path / "nope.mp4", tmp_path / "c.jpg"))
    assert ok is False


def test_video_fields_exposes_cover_key():
    row = SimpleNamespace(
        id=1, story_id=None, content_id="123", platform="t66y",
        source_url="https://a/v.mp4", object_key="t66y/123/a.mp4",
        bucket="videos", status="uploaded", mime_type="video/mp4",
        original_size_bytes=1, stored_size_bytes=1, codec_v="h264",
        codec_a="aac", duration_sec=1.0, checksum="x", retry_count=0,
        max_retries=3, last_error=None, last_attempt_at=None,
        uploaded_at=None, created_at=None,
        ext={"cover_key": "t66y/123/a-cover.jpg"},
    )
    data = vs.video_fields(row)
    assert data["cover_key"] == "t66y/123/a-cover.jpg"


def test_video_fields_without_cover_is_none():
    row = SimpleNamespace(
        id=2, story_id=None, content_id="1", platform="t66y",
        source_url="https://a/v.mp4", object_key=None, bucket="videos",
        status="deferred", mime_type="", original_size_bytes=None,
        stored_size_bytes=None, codec_v=None, codec_a=None, duration_sec=None,
        checksum=None, retry_count=0, max_retries=3, last_error=None,
        last_attempt_at=None, uploaded_at=None, created_at=None, ext=None,
    )
    assert vs.video_fields(row)["cover_key"] is None
