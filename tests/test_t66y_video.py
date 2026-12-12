# -*- coding: utf-8 -*-
"""草榴正文视频解析 / 正文分块单测。

覆盖 2026-12-12 的问题：站点把视频内嵌在正文里
（`<video src='...mp4'>您的浏览器不支持 video 标签。</video>`），
只抽纯文本时视频被剥掉、只剩兜底文案，详情页因此永远显示
「您的浏览器不支持 video 标签」。
"""
from media_platform.t66y.parser import (
    _clean_body_text, extract_videos, reconcile_blocks, split_blocks,
    strip_video_fallback,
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


# ---------------------------------------------------------------------------
# iframe / onclick 里的视频 + 站点「隐藏内容」提示条
# ---------------------------------------------------------------------------

GATE_DIRECT = (
    "<a href='https://2023.redircdn.com/?x' target='_blank'>點擊這里打開新視窗</a> | "
    "<a style=\"cursor:pointer\" "
    "onclick=\"getElementById('iframe1').src='https://files.catbox.moe/3ya7qe.mp4#iframeload'\">"
    "以下內容被隱藏:files.catbox.moe (我已了解這是外部網站,并<font color=red>同意加載</font>)</a>"
    "<br><iframe src='about:blank' id=iframe1 data-src='https://files.catbox.moe/3ya7qe.mp4'></iframe>"
)

GATE_THIRD_PARTY = (
    "<a href='https://2023.redircdn.com/?x' target='_blank'>點擊這里打開新視窗</a> | "
    "<a style=\"cursor:pointer\" "
    "onclick=\"$('#iframe1').attr('src', $('#iframe1').attr('data-src') + '#iframeload')\">"
    "以下內容被隱藏:she1919.com (我已了解這是外部網站,并<font color=red>同意加載</font>)</a>"
    "<br><iframe src='about:blank' id=iframe1 data-src='https://she1919.com/video/abc.html'></iframe>"
)


def test_extract_videos_accepts_mov_and_other_exts():
    """catbox 大量 .mov —— 只认 .mp4 会整帖漏掉。"""
    html = "<iframe data-src='https://files.catbox.moe/x.mov'></iframe>"
    assert extract_videos(html) == ["https://files.catbox.moe/x.mov"]
    for ext in ("m4v", "webm", "m3u8"):
        assert extract_videos(f"<video src='https://a.com/v.{ext}'></video>")


def test_extract_videos_dedupes_iframeload_fragment():
    """同一段视频在 onclick 带 #iframeload、在 data-src 不带，不能算两条。"""
    urls = extract_videos(GATE_DIRECT)
    assert urls == ["https://files.catbox.moe/3ya7qe.mp4#iframeload"]


def test_split_blocks_emits_video_for_direct_iframe_source():
    blocks = split_blocks(GATE_DIRECT)
    assert [b["type"] for b in blocks] == ["video"]
    assert blocks[0]["url"] == "https://files.catbox.moe/3ya7qe.mp4"


def test_split_blocks_emits_external_for_third_party_page():
    """第三方播放页拿不到直链 → 给可点入口，而不是把裸提示文本丢给用户。"""
    blocks = split_blocks(GATE_THIRD_PARTY)
    assert [b["type"] for b in blocks] == ["external"]
    assert blocks[0]["host"] == "she1919.com"
    assert blocks[0]["url"].endswith("/video/abc.html")


def test_site_chrome_text_is_gone():
    """提示条与残留分隔符都不应进入正文（_clean_body_text 是详情页的实际入口）。"""
    raw = strip_video_fallback(GATE_THIRD_PARTY)
    assert "以下內容被隱藏" not in raw
    assert "點擊這里打開新視窗" not in raw
    # 去掉标签后只剩分隔符 → 视为空正文
    assert _clean_body_text(GATE_THIRD_PARTY) == ""


def test_split_blocks_drops_dead_video_blocks():
    """已判定不可访问的视频块不再输出（列表删了、帖子里也不能还留着）。"""
    html = ("说明<video src='https://a.com/dead.mp4'>x</video>"
            "<iframe data-src='https://b.com/alive.mp4'></iframe>")
    blocks = split_blocks(html, drop_videos=["https://a.com/dead.mp4"])
    assert [b["type"] for b in blocks] == ["text", "video"]
    assert blocks[1]["url"] == "https://b.com/alive.mp4"


def test_split_blocks_drop_matches_fragment_stripped_url():
    """video_dead 里存的是去 fragment 的地址，仍要能命中带 #iframeload 的块。"""
    blocks = split_blocks(GATE_DIRECT, drop_videos=["https://files.catbox.moe/3ya7qe.mp4"])
    assert blocks == []


def test_split_blocks_drop_does_not_touch_external():
    blocks = split_blocks(GATE_THIRD_PARTY,
                          drop_videos=["https://she1919.com/video/abc.html"])
    assert [b["type"] for b in blocks] == ["external"]


# ---------------------------------------------------------------------------
# 块与链接的一致性对齐（巡检删链接后，正文不能还留着块）
# ---------------------------------------------------------------------------

def test_reconcile_appends_missing_blocks():
    """直链只写在 onclick、正文没有对应标签时，补一个视频块。"""
    blocks = [{"type": "text", "text": "说明"}]
    out = reconcile_blocks(blocks, ["https://a.com/v.mp4"], dead=["https://a.com/x.mp4"])
    assert [b["type"] for b in out] == ["text", "video"]
    assert out[1]["url"] == "https://a.com/v.mp4"


def test_reconcile_drops_blocks_not_in_video_urls():
    """巡检过的帖子：正文里还留着、但链接已删的块要去掉（反向对齐）。"""
    blocks = [{"type": "video", "url": "https://a.com/dead.mp4"},
              {"type": "video", "url": "https://a.com/alive.mp4"}]
    out = reconcile_blocks(blocks, ["https://a.com/alive.mp4"],
                           dead=["https://a.com/dead.mp4"])
    assert [b["url"] for b in out] == ["https://a.com/alive.mp4"]


def test_reconcile_keeps_external_blocks():
    blocks = [{"type": "external", "url": "https://s/v.html", "host": "s"}]
    out = reconcile_blocks(blocks, [], dead=["https://a.com/x.mp4"])
    assert [b["type"] for b in out] == ["external"]


def test_reconcile_without_dead_does_not_drop():
    """没巡检过的老帖子不做反向裁剪，避免误删（此时 video_urls 可能不全）。"""
    blocks = [{"type": "video", "url": "https://a.com/v.mp4"}]
    out = reconcile_blocks(blocks, [], dead=None)
    assert [b["url"] for b in out] == ["https://a.com/v.mp4"]


def test_reconcile_dedupes_by_fragment():
    blocks = [{"type": "video", "url": "https://a.com/v.mp4"}]
    out = reconcile_blocks(blocks, ["https://a.com/v.mp4#iframeload"],
                           dead=["https://a.com/x.mp4"])
    assert len(out) == 1
