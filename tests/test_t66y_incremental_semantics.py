# -*- coding: utf-8 -*-
"""增量/全量抓取语义的守卫测试。

2026-12-06 现象：定时任务 20 秒「正常」结束，11 个板块全部日志
「列表已翻完（断点标记），跳过」，items_found=0 —— 数据一条没入库。
根因是增量模式沿用了全量续抓的 last_page/list_complete 语义。
"""
from media_platform.t66y.cdp_crawler import CdpCrawlStats, start_page_for
from tools.t66y_cdp_cli import parse_args


def test_incremental_always_starts_from_page_one():
    # 断点停在第 37 页也不能从 38 开始：新帖只在第 1 页
    assert start_page_for(True, {"last_page": 37}) == 1
    assert start_page_for(True, {"last_page": 0}) == 1


def test_full_mode_resumes_from_cursor():
    assert start_page_for(False, {"last_page": 37}) == 38
    assert start_page_for(False, {}) == 1


def test_stats_expose_new_counters():
    data = CdpCrawlStats().to_dict()
    assert "items_skipped_known" in data
    assert "items_enriched" in data


def test_cli_incremental_flag_and_enrich_default():
    args = parse_args(["--boards", "2,15", "--incremental"])
    assert args.incremental is True
    assert args.enrich_limit == 20, "默认每轮补采 20 条空正文/缺磁力"


def test_cli_enrich_limit_override():
    args = parse_args(["--enrich-limit", "7"])
    assert args.enrich_limit == 7


def test_cli_resume_and_incremental_are_separate_flags():
    args = parse_args(["--resume"])
    assert args.resume is True and args.incremental is False
