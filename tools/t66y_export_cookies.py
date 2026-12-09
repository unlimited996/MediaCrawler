# -*- coding: utf-8 -*-
"""把浏览器登录态导出成 cookie 文件（供 HTTP 直连使用）。

用法：
    python -m tools.t66y_export_cookies            # 导出到 data/t66y/cookies.json
    python -m tools.t66y_export_cookies --show     # 只看当前 cookie，不写文件

为什么需要它
------------
草榴站点对**无 Cloudflare 通行凭证**的请求返回 403（实测：
只带年龄门禁 cookie `ismob=0` 直连首页 → 403「無法找到頁面」/ 拦截页）。
浏览器里访问过一次后会拿到 `cf_clearance` 等 cookie —— 带上它们，
**纯 HTTP 直连**就能正常抓取（实测首页 200，解析出 16 个板块）。

这就是小红书（xhs）的同一套思路：**登录一次 → 导出 cookie → 之后全程直连**，
浏览器只在需要登录时才用，抓取本身不再依赖浏览器。

容器 / 镜像内的用法
------------------
容器里没有浏览器，改为**注入环境变量**即可（与 xhs 的 `COOKIES` 对齐）：

    docker run -e T66Y_COOKIES="cf_clearance=xxx; ismob=0; session=yyy" ...

或者把本机导出的 cookies.json 挂载进容器。
"""
from __future__ import annotations

import argparse
import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any, Dict, Optional, Sequence

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

COOKIE_FILE = ROOT / "data" / "t66y" / "cookies.json"
_COOKIE_DOMAINS = ("tcp.pp.ua",)


async def _collect() -> Dict[str, str]:
    """从本机浏览器（远程调试实例或自启实例）收集站点 cookie。"""
    from config import t66y_config
    from media_platform.t66y.cdp_crawler import CdpBrowserSession

    sess = CdpBrowserSession(
        connect_existing=t66y_config.T66Y_CDP_CONNECT_EXISTING,
        nav_timeout=t66y_config.T66Y_CDP_NAV_TIMEOUT,
    )
    try:
        await sess.start()
        ctx = getattr(sess, "context", None)
        if ctx is None:
            raise RuntimeError("浏览器上下文不可用")
        out: Dict[str, str] = {}
        for c in await ctx.cookies():
            dom = str(c.get("domain") or "")
            if any(d in dom for d in _COOKIE_DOMAINS):
                out[str(c["name"])] = str(c["value"])
        return out
    finally:
        try:
            await sess.stop()
        except Exception:  # noqa: BLE001
            pass


def main(argv: Optional[Sequence[str]] = None) -> int:
    p = argparse.ArgumentParser(description="导出浏览器登录态 cookie 给 HTTP 直连用")
    p.add_argument("--out", default=str(COOKIE_FILE), help="cookie 文件路径")
    p.add_argument("--show", action="store_true", help="只打印，不写文件")
    args = p.parse_args(argv)

    print("正在从浏览器收集 cookie…")
    try:
        cookies = asyncio.run(_collect())
    except Exception as e:  # noqa: BLE001
        print(f"❌ 收集失败：{type(e).__name__}: {e}")
        print("   提示：需要本机 Chrome 开远程调试端口"
              f"（配置 T66Y_CDP_PORT，当前默认 {os.getenv('T66Y_CDP_PORT', '9223')}），"
              "或让工具自启浏览器。")
        return 1

    if not cookies:
        print("❌ 未收集到站点 cookie（先在浏览器里访问一次 https://can.tcp.pp.ua/ ）")
        return 1

    print(f"✅ 收集到 {len(cookies)} 条 cookie：")
    for k, v in cookies.items():
        print(f"    {k} = {v[:28]}{'…' if len(v) > 28 else ''}")

    if args.show:
        return 0

    target = Path(args.out)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(
        json.dumps(cookies, ensure_ascii=False, indent=2), encoding="utf-8"
    )
    print(f"\n已写入 {target}")
    print(f"容器内可用环境变量注入：T66Y_COOKIES=\"{'; '.join(f'{k}={v}' for k, v in cookies.items())}\"")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
