# -*- coding: utf-8 -*-
"""t66y 图片 S3 分区布局：t66y/fid-N/<sha256><ext>，与其它平台同级。

2026-12-10 现象：图片本身能加载，但接口 image_s3_urls 恒为空。
根因不是读取逻辑，而是 media_backup 里的 t66y 备份行大量 failed（远端取图
ConnectError）/ pending，只有 status=uploaded 才会被 _s3_object_map 映射。
本测试钉住：对象键按分区生成、读取端能把它拼成可访问 URL。
"""
from types import SimpleNamespace

from media_platform.t66y.store_cdp import T66yCdpStore
from tools.content_store import (
    EMOJI_PREFIX, T66Y_PREFIX, canonical_object_key, is_canonical_key,
)

SHA = "a" * 64


def test_t66y_key_is_partitioned():
    key = canonical_object_key(SHA, "image", "image/jpeg",
                               platform="t66y", partition="fid-4")
    assert key == f"{T66Y_PREFIX}/fid-4/{SHA}.jpg"
    assert is_canonical_key(key), "t66y 规范键也必须参与内容去重"


def test_other_platform_key_unchanged():
    key = canonical_object_key(SHA, "image", "image/jpeg", platform="xhs")
    assert key == f"{EMOJI_PREFIX}/image/{SHA}.jpg"


def test_partition_component_is_sanitized():
    key = canonical_object_key(SHA, "image", "image/png",
                               platform="t66y", partition="../bad name")
    parts = key.split("/")
    assert parts[0] == "t66y" and len(parts) == 3
    assert ".." not in parts[1] and " " not in parts[1]


def test_item_dict_exposes_partitioned_s3_url():
    row = SimpleNamespace(
        id=1, item_key="123", category_fid=4, category_name="歐美原創區",
        cate_id=1, cate_name="BT電影下載", title="t", summary="", content_text="",
        author="", tags=[], reply_count=0, like_count=0,
        image_urls=["https://img.example/a.jpg"], raw_json=None,
        source_url="", board_url="", source_site="", published_at=None,
        published_ts=0, crawled_at=None, first_seen_at=None, updated_at=None,
    )
    key = f"t66y/fid-4/{SHA}.jpg"
    data = T66yCdpStore._item_dict(row, {"https://img.example/a.jpg": key})

    assert data["image_s3_urls"] == [f"/library/api/s3-backup/object/{key}"]
    assert data["image_urls"] == data["image_s3_urls"]
    assert data["image_urls_origin"] == ["https://img.example/a.jpg"]


def test_item_dict_keeps_origin_when_no_backup():
    row = SimpleNamespace(
        id=1, item_key="123", category_fid=4, category_name="", cate_id=0,
        cate_name="", title="", summary="", content_text="", author="",
        tags=[], reply_count=0, like_count=0,
        image_urls=["https://img.example/a.jpg"], raw_json=None,
        source_url="", board_url="", source_site="", published_at=None,
        published_ts=0, crawled_at=None, first_seen_at=None, updated_at=None,
    )
    data = T66yCdpStore._item_dict(row, {})
    assert data["image_s3_urls"] == []
    assert data["image_urls"] == ["https://img.example/a.jpg"]
