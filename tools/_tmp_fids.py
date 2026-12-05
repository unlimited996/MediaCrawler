# -*- coding: utf-8 -*-
"""实测那些「几秒就结束」的板块：第 1 页到底解析出了什么。"""
import asyncio
import re
import sys

sys.path.insert(0, ".")

from media_platform.t66y.cdp_crawler import CdpBrowserSession
from media_platform.t66y.parser import is_login_wall, parse_board_threads

# 日志里 4~6 秒就结束（没有「已达本轮上限」日志）的板块
FIDS = [2, 15, 28, 27, 4, 5]


async def main() -> None:
    s = CdpBrowserSession(connect_existing=False)
    await s.start()
    try:
        for fid in FIDS:
            url = f"https://can.tcp.pp.ua/thread0806.php?fid={fid}&search=&page=1"
            try:
                h = await s.fetch_html(url, wait_selector="")
            except Exception as e:  # noqa: BLE001
                print(f"  fid={fid}: 请求失败 {type(e).__name__}: {str(e)[:70]}")
                continue
            exact = len(re.findall(r'<tr class="tr3 t_one tac">', h))
            loose = len(re.findall(r'<tr[^>]*\bt_one\b', h))
            try:
                items = parse_board_threads(h, url, str(fid))
            except Exception as e:  # noqa: BLE001
                items = []
                print(f"    解析异常 {type(e).__name__}: {str(e)[:60]}")
            tm = re.search(r"<title>(.*?)</title>", h, re.S)
            print(f"  fid={fid:<3} len={len(h):>6} 精确行={exact:<3} 含t_one={loose:<3} "
                  f"解析={len(items):<4} 权限墙={is_login_wall(h)!s:<6} "
                  f"title={(tm.group(1).strip()[:24] if tm else '?')!r}")
    finally:
        await s.stop()


if __name__ == "__main__":
    asyncio.run(main())
