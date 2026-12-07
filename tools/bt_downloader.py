# -*- coding: utf-8 -*-
"""把磁力链接交给**系统 BT 下载器**处理。

为什么不用浏览器默认处理
------------------------
前端若用 ``<a href="magnet:?xt=urn:btih:...">``，点击后由**浏览器**接管
magnet 协议 —— 实际唤起的是浏览器自身/浏览器内置的磁力处理（实测会弹出
夸克浏览器），而不是我们想要的 BT 下载器。

正确做法：**后端显式调用**已安装的 BT 下载器命令行，把磁链直接喂给它，
全程不经过浏览器的协议处理。

支持的下载器（按优先级探测）
----------------------------
1. 环境变量 ``T66Y_BT_DOWNLOADER`` 显式指定（路径或命令名）
2. 已注册的 magnet 默认处理器（Windows 注册表 ``HKCU\\Classes\\magnet``）
   —— 本机实测是 BitComet（``BitComet.exe /url "%1"``）
3. 常见安装路径/命令名探测：BitComet / qBittorrent / Transmission /
   Deluge / uTorrent / aria2

配置示例（环境变量，``config/t66y_config.py`` 里已读取）：
    T66Y_BT_DOWNLOADER=C:\\Users\\me\\Desktop\\soft\\BitComet\\BitComet.exe
"""
from __future__ import annotations

import os
import re
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Dict, List, Optional, Tuple

#: 各下载器的「可执行文件 + 传参模板」。
#: 模板里的 ``{magnet}`` 会被替换成磁链（用列表传参，不走 shell，避免注入）。
DOWNLOADERS: List[Dict[str, object]] = [
    {
        "name": "BitComet",
        "cmds": ["BitComet"],
        "paths": [
            r"C:\Program Files\BitComet\BitComet.exe",
            r"C:\Program Files (x86)\BitComet\BitComet.exe",
            r"C:\Users\%USERNAME%\Desktop\soft\BitComet\BitComet.exe",
        ],
        "args": ["/url", "{magnet}"],
    },
    {
        "name": "qBittorrent",
        "cmds": ["qbittorrent", "qbittorrent.exe"],
        "paths": [
            r"C:\Program Files\qBittorrent\qbittorrent.exe",
            r"C:\Program Files (x86)\qBittorrent\qbittorrent.exe",
        ],
        "args": ["--add", "{magnet}"],
    },
    {
        "name": "Transmission",
        "cmds": ["transmission-remote"],
        "paths": [
            r"C:\Program Files\Transmission\transmission-remote.exe",
        ],
        "args": ["--add", "{magnet}"],
    },
    {
        "name": "Deluge",
        "cmds": ["deluge-console"],
        "paths": [],
        "args": ["--add", "{magnet}"],
    },
    {
        "name": "uTorrent",
        "cmds": ["utorrent"],
        "paths": [r"C:\Program Files (x86)\uTorrent\utorrent.exe"],
        "args": ["/add", "{magnet}"],
    },
    {
        "name": "aria2",
        "cmds": ["aria2c"],
        "paths": [],
        "args": ["--enable-dht=true", "{magnet}"],
    },
]

_MAGNET_RE = re.compile(r"^magnet:\?xt=urn:btih:[0-9a-fA-F]{16,64}", re.I)


def is_magnet(url: str) -> bool:
    """校验是不是合法的磁链（只放行 magnet URI，防 SSRF/命令注入）。"""
    return bool(url) and bool(_MAGNET_RE.match(url.strip()))


def _expand(path: str) -> str:
    return os.path.expandvars(os.path.expanduser(path))


def _windows_default_magnet_handler() -> Optional[Dict[str, object]]:
    """读注册表里 magnet 的默认处理器（Windows）。"""
    if os.name != "nt":
        return None
    try:
        import winreg
    except Exception:  # noqa: BLE001
        return None
    for root, view in ((winreg.HKEY_CURRENT_USER, 0), (winreg.HKEY_LOCAL_MACHINE, 0)):
        try:
            with winreg.OpenKey(root, r"Software\Classes\magnet\shell\open\command",
                                0, winreg.KEY_READ) as k:
                cmd, _ = winreg.QueryValueEx(k, None)
        except OSError:
            continue
        cmd = str(cmd)
        # "C:\path\BitComet.exe" /url "%1"  → 拆出 exe 与参数模板
        m = re.match(r'^\s*"([^"]+)"\s*(.*)$', cmd)
        if not m:
            continue
        exe, rest = m.group(1), m.group(2).strip()
        args = [a for a in rest.split() if a] if rest else []
        args = ["{magnet}" if a in ("%1", '"%1"') else a for a in args]
        if not args:
            args = ["{magnet}"]
        return {"name": Path(exe).stem or "系统默认处理器", "exe": exe, "args": args}
    return None


def find_downloader() -> Optional[Dict[str, object]]:
    """探测可用的 BT 下载器。

    优先级：环境变量 T66Y_BT_DOWNLOADER > 注册表默认处理器 > 常见安装路径/命令。
    """
    # 1) 显式配置
    explicit = os.environ.get("T66Y_BT_DOWNLOADER", "").strip()
    if explicit:
        exe = _expand(explicit)
        if os.path.isfile(exe):
            return {"name": Path(exe).stem, "exe": exe, "args": ["{magnet}"]}
        found = shutil.which(explicit)
        if found:
            return {"name": Path(found).stem, "exe": found, "args": ["{magnet}"]}

    # 2) 注册表默认处理器（磁链协议本来就是给它用的）
    handler = _windows_default_magnet_handler()
    if handler:
        return handler

    # 3) 常见路径 / 命令名
    for spec in DOWNLOADERS:
        for p in spec["paths"]:  # type: ignore[union-attr]
            cand = _expand(str(p))
            if os.path.isfile(cand):
                return {"name": spec["name"], "exe": cand,
                        "args": list(spec["args"])}  # type: ignore[arg-type]
        for c in spec["cmds"]:  # type: ignore[union-attr]
            found = shutil.which(str(c))
            if found:
                return {"name": spec["name"], "exe": found,
                        "args": list(spec["args"])}  # type: ignore[arg-type]
    return None


def open_magnet(magnet: str) -> Dict[str, object]:
    """把磁链交给 BT 下载器。

    返回 {"ok": bool, "downloader": str, "detail": str}。
    """
    magnet = (magnet or "").strip()
    if not is_magnet(magnet):
        return {"ok": False, "downloader": "", "detail": "不是合法的 magnet 链接"}
    dl = find_downloader()
    if not dl:
        return {"ok": False, "downloader": "",
                "detail": "未找到 BT 下载器：请安装 qBittorrent/BitComet 等，"
                          "或设置环境变量 T66Y_BT_DOWNLOADER 指向下载器可执行文件"}
    exe = str(dl["exe"])
    args: List[str] = []
    for a in dl["args"]:  # type: ignore[union-attr]
        args.append(magnet if a == "{magnet}" else str(a))
    try:
        # 不经 shell：避免磁链里的特殊字符被解释
        subprocess.Popen([exe] + args, close_fds=True)
    except Exception as e:  # noqa: BLE001
        return {"ok": False, "downloader": str(dl["name"]),
                "detail": f"启动下载器失败：{type(e).__name__}: {str(e)[:120]}"}
    return {"ok": True, "downloader": str(dl["name"]),
            "detail": f"已交给 {dl['name']} 处理"}


def list_downloaders() -> List[Dict[str, object]]:
    """列出探测到的下载器（前端展示用）。"""
    out: List[Dict[str, object]] = []
    dl = find_downloader()
    if dl:
        out.append({"name": dl["name"], "exe": dl["exe"], "available": True})
    return out


if __name__ == "__main__":
    found = find_downloader()
    if found:
        print(f"找到下载器: {found['name']} -> {found['exe']}  参数模板 {found['args']}")
    else:
        print("未找到 BT 下载器")
        sys.exit(1)
