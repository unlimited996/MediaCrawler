# -*- coding: utf-8 -*-
"""草榴正文视频解析 / 正文分块单测。

覆盖 2026-12-12 的问题：站点把视频内嵌在正文里
（`<video src='...mp4'>您的浏览器不支持 video 标签。</video>`），
只抽纯文本时视频被剥掉、只剩兜底文案，详情页因此永远显示
「您的浏览器不支持 video 标签」。
"""
from media_platform.t66y.parser import (
    extract_videos, split_blocks, strip_video_fallback,
)

SAMPLE = (
    "第一段文字<br />"
    "<img ess-data='https://66img.cc/a.webp'>"
    "<img ess-data='https://66img.cc/b.webp'>"
    "<br />中间说明"
    "<video src='https://imgly.net/i/2026/05/02/b2f6b1d4.mp4' "
    "controls='controls' loop='true'>您的浏览器不支持 video 标签。</video>"
    "结尾文字"
    "<img src='https://66img.cc/a.webp'>重复图"
)


def test_extract_videos_single_and_double_quotes():
    html = ("<video src='https://a.com/1.mp4'>x</video>"
            '<video src="https://a.com/2.mp4">y</video>')
    assert extract_videos(html) == ["https://a.com/1.mp4", "https://a.com/2.mp4"]


def test_extract_videos_relative_and_lazy_attrs():
    html = "<video data-src='/i/3.mp4'>x</video>"
    assert extract_videos(html, "https://can.tcp.pp.ua/read.php?tid=1") == [
        "https://can.tcp.pp.ua/i/3.mp4"]


def test_extract_videos_dedupes():
    html = "<video src='https://a.com/1.mp4'>x</video>" * 2
    assert extract_videos(html) == ["https://a.com/1.mp4"]


def test_strip_video_fallback_removes_whole_tag():
    text = strip_video_fallback(SAMPLE)
    assert "您的浏览器不支持 video 标签" not in text
    assert "第一段文字" in text and "结尾文字" in text


def test_split_blocks_keeps_order_and_groups_images():
    blocks = split_blocks(SAMPLE, "https://can.tcp.pp.ua/read.php?tid=1")
    kinds = [b["type"] for b in blocks]
    # 文本 → 图片组 → 文本 → 视频 → 文本
    assert kinds == ["text", "images", "text", "video", "text"]
    assert blocks[1]["urls"] == ["https://66img.cc/a.webp", "https://66img.cc/b.webp"]
    assert blocks[1]["indexes"] == [0, 1]
    assert blocks[3]["url"] == "https://imgly.net/i/2026/05/02/b2f6b1d4.mp4"
    # 兜底文案不能作为正文出现
    assert all("不支持 video 标签" not in (b.get("text") or "") for b in blocks)


def test_split_blocks_dedupes_images_but_keeps_index_order():
    blocks = split_blocks(SAMPLE)
    images = [u for b in blocks if b["type"] == "images" for u in b["urls"]]
    assert images == ["https://66img.cc/a.webp", "https://66img.cc/b.webp"]


def test_split_blocks_handles_plain_text():
    blocks = split_blocks("只有文字，没有媒体")
    assert blocks == [{"type": "text", "text": "只有文字，没有媒体"}]
