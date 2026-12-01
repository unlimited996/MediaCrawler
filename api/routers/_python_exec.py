# -*- coding: utf-8 -*-
"""子进程用的 Python 解释器解析。

问题：API 服务可能被**不是项目 venv** 的解释器拉起（比如 IDE / 工具链自带的
Python）。此时 `sys.executable` 指向那个解释器，它没装项目的依赖
（httpx / sqlalchemy / playwright …），用它起抓取子进程会**秒退**，
日志里还什么都看不到（因为 import 就失败了）。

所以这里显式解析「能跑项目代码的解释器」：
  1. 当前解释器本身能 import 项目关键依赖 → 直接用；
  2. 否则找项目 venv（.venv / venv）里的 python → 用它；
  3. 都没有就退回 sys.executable（让报错信息自己暴露）。
"""
from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import List

#: 判定"解释器可用"所需的最小依赖
_PROBE_IMPORTS = ("httpx", "sqlalchemy")

#: 探测过的结果（进程内缓存，避免每次请求都起子进程）
_RESOLVED: str | None = None


def _interpreter_ok(exe: str) -> bool:
    """这个解释器能不能 import 项目依赖。"""
    code = (
        "import importlib,sys;"
        f"mods={list(_PROBE_IMPORTS)};"
        "sys.exit(0 if all(importlib.util.find_spec(m) for m in mods) else 1)"
    )
    try:
        r = subprocess.run(
            [exe, "-c", code],
            capture_output=True,
            timeout=30,
            check=False,
        )
        return r.returncode == 0
    except Exception:  # noqa: BLE001
        return False


def project_root() -> Path:
    """项目根目录（本文件在 api/routers/ 下，往上两级）。"""
    return Path(__file__).resolve().parent.parent.parent


def child_env() -> dict:
    """子进程环境变量。

    要点：把 `PYTHONPATH` 里**不属于本项目**的路径剔掉。有些运行环境
    （IDE / 工具链 / 沙箱 shim）会往 PYTHONPATH 里塞自己的目录，
    子进程继承后 import 会被劫持 —— 表现是子进程秒退且日志为空
    （连自己的 traceback 都来不及打印）。
    """
    env = dict(os.environ)
    raw = env.get("PYTHONPATH", "")
    root = str(project_root())
    keep = [p for p in raw.split(os.pathsep) if p and root in os.path.abspath(p)]
    if raw and not keep:
        env.pop("PYTHONPATH", None)
    elif keep:
        env["PYTHONPATH"] = os.pathsep.join(keep)
    return env


def pid_alive(pid: int) -> bool:
    """进程是否还活着。

    注意：**不能用 `os.kill(pid, 0)`** —— Windows 上它对"仍存活"的进程
    也可能抛 OSError（POSIX 的 0 信号语义在 Windows 没实现），
    会把运行中的抓取误判成"已结束"（表现为界面上一秒就变"抓取完成"）。
    这里用 Windows 的 OpenProcess 拿退出码：
      * 进程已退出 → GetExitCodeProcess 返回 STILL_ACTIVE(259) 以外的值；
      * 进程还活着 → 返回 259。
    非 Windows 平台退回 os.kill(pid, 0)。
    """
    if os.name == "nt":
        try:
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            STILL_ACTIVE = 259
            kernel32 = ctypes.windll.kernel32
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid)
            )
            if not handle:
                # 打不开：进程大概率已退出
                return False
            try:
                code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(handle, ctypes.byref(code)):
                    return True
                return code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        except Exception:  # noqa: BLE001
            return True
    try:
        os.kill(int(pid), 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def python_exe() -> str:
    """返回可用于起项目子进程的 python 解释器路径。"""
    global _RESOLVED
    if _RESOLVED:
        return _RESOLVED

    candidates: List[str] = []
    # 1) 当前解释器
    candidates.append(sys.executable)
    # 2) 项目 venv
    root = project_root()
    for venv_dir in (root / ".venv", root / "venv"):
        if venv_dir.is_dir():
            if sys.platform == "win32":
                exe = venv_dir / "Scripts" / "python.exe"
            else:
                exe = venv_dir / "bin" / "python"
            if exe.exists():
                candidates.append(str(exe))

    for exe in candidates:
        if exe and Path(exe).exists() and _interpreter_ok(exe):
            if exe != sys.executable:
                print(f"[t66y] 子进程解释器改用：{exe}", flush=True)
            _RESOLVED = exe
            return exe

    _RESOLVED = sys.executable
    return _RESOLVED
