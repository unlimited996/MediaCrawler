# -*- coding: utf-8 -*-
"""实测 fid=10 第 1 页的真实结构：是真权限墙，还是选择器不匹配？"""
import asyncio
import re
import sys

sys.path.insert(0, ".")

from media_platform.t66y.cdp_crawler import CdpBrowserSession
from media_platform.t66y.parser import (
    _LOGIN_WALL_MARKERS,
    is_login_wall,
    parse_board_threads,
)

URL = "https://can.tcp.pp.ua/thread0806.php?fid=10&search=&page=1"


async def main() -> None:
    s = CdpBrowserSession(connect_existing=False)
    await s.start()
    try:
        h = await s.fetch_html(URL, wait_selector="")
        print(f"  页面长度: {len(h)}")
        tm = re.search(r"<title>(.*?)</title>", h, re.S)
        print(f"  title: {tm.group(1).strip()[:60] if tm else '?'}")
        print(f"  含权限墙文案: {[m for m in _LOGIN_WALL_MARKERS if m in h]}")

        # 找所有 <tr class="..."> 的 class 形态
        classes = re.findall(r'<tr class="([^"]*)"', h)
        from collections import Counter

        cnt = Counter(classes)
        print(f"\n  页面里 <tr class=...> 的 class 分布（前 8）:")
        for c, n in cnt.most_common(8):
            print(f"     {c!r} × {n}")

        # 精确匹配 vs 宽松匹配
        exact = len(re.findall(r'<tr class="tr3 t_one tac">', h))
        loose = len(re.findall(r'<tr[^>]*class="[^"]*\btr3\b[^"]*"[^>]*>', h))
        has_t_one = len(re.findall(r'class="[^"]*\bt_one\b[^"]*"', h))
        print(f"\n  精确 '<tr class=\"tr3 t_one tac\">' 匹配: {exact}")
        print(f"  含 tr3 的 tr 行: {loose}")
        print(f"  含 t_one 的元素: {has_t_one}")

        # 解析结果
        items = parse_board_threads(h, URL, "10")
        print(f"\n  parse_board_threads 解析出: {len(items)} 条")
        print(f"  is_login_wall 判定: {is_login_wall(h)}")

        # 页面可见文本片段
        body = re.sub(r"<script.*?</script>", " ", h, flags=re.S)
        body = re.sub(r"<[^>]+>", " ", body)
        body = re.sub(r"\s+", " ", body).strip()
        print(f"\n  可见文本前 300 字:\n    {body[:300]}")
    finally:
        await s.stop()


if __name__ == "__main__":
    asyncio.run(main())
