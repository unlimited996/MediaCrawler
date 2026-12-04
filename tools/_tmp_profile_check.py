# -*- coding: utf-8 -*-
"""实测 profile 隔离校验（走真实 start() 流程）。"""
import asyncio
import sys

sys.path.insert(0, ".")

from media_platform.t66y.cdp_crawler import CdpBrowserSession


async def probe(port: int, label: str) -> None:
    s = CdpBrowserSession(port=port, connect_existing=True, allow_self_launch=False)
    try:
        await s.start()
        print(f"  端口 {port} ({label}): 连接成功，mode={s.mode}")
    except Exception as e:
        print(f"  端口 {port} ({label}): 拒绝/失败 → {type(e).__name__}: {str(e)[:160]}")
    finally:
        try:
            await s.stop()
        except Exception:
            pass


async def main() -> None:
    print("=== 独立 profile 实例（9223）应通过 ===")
    await probe(9223, "本项目独立 profile")
    print("\n=== 用户默认浏览器（9222）应被拒 ===")
    await probe(9222, "用户默认 profile")


if __name__ == "__main__":
    asyncio.run(main())
