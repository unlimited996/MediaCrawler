# -*- coding: utf-8 -*-
"""本地端到端检查（服务端改动的标准验证环节）。

httpx.ASGITransport 直调 api.library_app（连本机库），异常直抛完整 traceback。
价值已两次证明：带 DB 的验签/食材链路在远程验收前就能本地暴露潜伏 NameError
（false() / SIGN_WINDOW_SECONDS / UserIngredient —— "从未真实执行过的代码"实例）。

跑法：用 .temp/venv 的 python 执行（CONFIG_DB_TYPE/POSTGRES_* 已设默认指向本机库）。
覆盖：注册（无签名放行）、无签名 GET（灰度放行）、合法签名 GET/POST（验签+body
双读）、食材 GET/POST（UserIngredient 链路）。
"""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import os
import sys
import time
import uuid
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

os.environ.setdefault("CONFIG_DB_TYPE", "postgres")
os.environ.setdefault("POSTGRES_DB_USER", "im")
os.environ.setdefault("POSTGRES_DB_PWD", "Ccs@0625")
os.environ.setdefault("POSTGRES_DB_HOST", "192.168.10.38")
os.environ.setdefault("POSTGRES_DB_PORT", "4321")
os.environ.setdefault("POSTGRES_DB_NAME", "imdb")

import httpx  # noqa: E402


def sign(secret: str, device_id: str, method: str, full_path: str,
         body: bytes = b""):
    ts = str(int(time.time()))
    nonce = uuid.uuid4().hex
    body_hash = hashlib.sha256(body).hexdigest()
    raw = "\n".join([method.upper(), full_path, body_hash, nonce, ts])
    sig = hmac.new(bytes.fromhex(secret), raw.encode(), hashlib.sha256).hexdigest()
    return {"X-Device-Id": device_id, "X-Timestamp": ts,
            "X-Nonce": nonce, "X-Signature": sig}


async def main() -> None:
    from api.library_app import app

    transport = httpx.ASGITransport(app=app)
    dev = "localrepro-" + uuid.uuid4().hex[:10]

    async with httpx.AsyncClient(transport=transport,
                                 base_url="http://testserver") as c:
        r = await c.post("/library/api/auth/devices", params={"deviceId": dev})
        print("注册:", r.status_code, r.text[:60])
        secret = r.json()["deviceSecret"]

        # 无签名 GET（灰度放行路径）
        r = await c.get("/library/api/membership", params={"deviceId": dev})
        print("无签名GET:", r.status_code)

        # 带签名 GET —— 若验签链路有 bug，此处直接抛异常并打印 traceback
        h = sign(secret, dev, "GET", "/library/api/membership")
        r = await c.get("/library/api/membership", params={"deviceId": dev},
                        headers=h)
        print("带签名GET:", r.status_code, r.text[:80])

        # 带签名 POST JSON
        body = json.dumps({"deviceId": dev, "nickname": "x", "avatar": "🙂"},
                          ensure_ascii=False).encode()
        h = sign(secret, dev, "POST", "/library/api/profile", body)
        r = await c.post("/library/api/profile", content=body,
                         headers={**h, "Content-Type": "application/json"})
        print("带签名POST:", r.status_code, r.text[:80])

        # ---- 食材端点 500 复现（生产悬案：无签名 GET/POST 均 500）----
        r = await c.get("/library/api/fridge/ingredients", params={"deviceId": dev})
        print("食材GET:", r.status_code, r.text[:80])
        body = json.dumps({"deviceId": dev, "name": "西红柿", "category": "蔬菜"},
                          ensure_ascii=False).encode()
        r = await c.post("/library/api/fridge/ingredients", content=body,
                         headers={"Content-Type": "application/json"})
        print("食材POST:", r.status_code, r.text[:80])


if __name__ == "__main__":
    asyncio.run(main())
