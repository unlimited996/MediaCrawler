# -*- coding: utf-8 -*-
"""图片下载。

需求里的关键一条：**图片若需代理才能下载，则只保存 URL 并标记为待代理下载**。

判定方式：
  1. 先直连下载（图床大多在境外，直连经常超时/403）；
  2. 直连失败且配置了代理 → 走代理再试一次，成功即落盘（记录用的是代理）；
  3. 直连失败且没有代理 / 代理也失败 → **不丢弃数据**：URL 照常入库，
     状态记为 pending_proxy，等后续有代理时再补。

图床域名与论坛不同，因此图片下载用独立的限速间隔（默认 1s）。
"""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
from typing import Optional, Tuple

from config import t66y_config

from .client import T66yClient
from .store import IMG_FAILED, IMG_OK, IMG_PENDING_PROXY

_EXT_BY_CTYPE = {
    "image/jpeg": ".jpg",
    "image/jpg": ".jpg",
    "image/png": ".png",
    "image/gif": ".gif",
    "image/webp": ".webp",
    "image/bmp": ".bmp",
    "image/x-icon": ".ico",
    "image/svg+xml": ".svg",
}


def _guess_ext(url: str, content_type: str = "") -> str:
    ctype = (content_type or "").split(";")[0].strip().lower()
    if ctype in _EXT_BY_CTYPE:
        return _EXT_BY_CTYPE[ctype]
    path = url.split("?")[0].lower()
    for ext in (".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".ico"):
        if path.endswith(ext):
            return ".jpg" if ext == ".jpeg" else ext
    return ".jpg"


class ImageDownloader:
    """图片下载器（直连优先，代理兜底，都不行就标记待代理下载）。"""

    def __init__(
        self,
        client: T66yClient,
        *,
        root_dir: Optional[Path] = None,
        proxy: str = "",
        enabled: bool = True,
    ) -> None:
        self.client = client
        self.root = Path(root_dir or t66y_config.t66y_image_root())
        self.proxy = proxy if proxy is not None else t66y_config.T66Y_IMAGE_PROXY
        self.enabled = enabled

    async def download(self, url: str, *, sub_dir: str = "") -> Tuple[str, Optional[str], int, Optional[str], str]:
        """下载单张图片。

        返回 (status, local_path, size_bytes, checksum, error)。
        status ∈ {ok, pending_proxy, failed}
        """
        if not self.enabled:
            return IMG_PENDING_PROXY, None, 0, None, "未启用图片下载"

        target_dir = self.root / sub_dir if sub_dir else self.root
        try:
            target_dir.mkdir(parents=True, exist_ok=True)
        except Exception as e:  # 磁盘不可写时也不能丢数据
            return IMG_PENDING_PROXY, None, 0, None, f"创建目录失败：{e}"

        # 1) 直连
        try:
            content, ctype = await self.client.fetch_bytes(url, proxy=None, max_retries=1)
            return self._save(url, content, ctype, target_dir, via_proxy=False)
        except Exception as e:  # noqa: BLE001
            direct_err = str(e)[:300]

        # 2) 代理兜底（协议经 fetch_proxy 归一化，避免 http/socks 写错导致必然失败）
        from tools import fetch_proxy as _fp

        proxy_url = _fp.httpx_proxy(self.proxy) if self.proxy else ""
        if proxy_url:
            try:
                content, ctype = await self.client.fetch_bytes(url, proxy=proxy_url, max_retries=1)
                return self._save(url, content, ctype, target_dir, via_proxy=True)
            except Exception as e:  # noqa: BLE001
                proxy_err = str(e)[:300]
                return IMG_PENDING_PROXY, None, 0, None, f"直连失败({direct_err})；代理也失败({proxy_err})"

        # 3) 没配代理：按需求只保存 URL，标记待代理下载
        return IMG_PENDING_PROXY, None, 0, None, f"直连失败：{direct_err}"

    def _save(
        self,
        url: str,
        content: bytes,
        content_type: str,
        target_dir: Path,
        *,
        via_proxy: bool,
    ) -> Tuple[str, Optional[str], int, Optional[str], str]:
        if not content:
            return IMG_PENDING_PROXY, None, 0, None, "响应为空"
        digest = hashlib.sha256(content).hexdigest()
        ext = _guess_ext(url, content_type)
        name = f"{hashlib.sha1(url.encode('utf-8')).hexdigest()[:16]}_{digest[:12]}{ext}"
        path = target_dir / name
        try:
            with open(path, "wb") as f:
                f.write(content)
        except Exception as e:
            return IMG_PENDING_PROXY, None, len(content), digest, f"写盘失败：{e}"
        note = "proxy" if via_proxy else ""
        return IMG_OK, str(path), len(content), digest, note
