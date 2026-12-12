# -*- coding: utf-8 -*-
"""浏览器运行环境策略：无头收敛 + 残留浏览器/内核配额自检。

为什么需要（2026-12-12 生产事故复盘）
------------------------------------
容器里没有 X server，一旦 `headless=False`，Chromium 在 ozone/x11 后端初始化
阶段就退出（`Missing X server or $DISPLAY`），Playwright 侧只能看到管道断开，
报 `TargetClosedError`。这个错误的**根因不在浏览器**，而在「配置说要有头、
环境给不了图形」这对矛盾：任何一次误关「无头模式」、任何一条脏数据
（`options_json.headless = null` 经 `bool(None)` 变成 False）、任何一次
CDP 失败回退，都会让所有平台同时失去抓取能力。

设计原则（为什么放在这里，而不是逐个平台改）
--------------------------------------------
1. **单一事实来源**：`resolve_headless()` 是唯一判定点。新增平台只要用
   `config.HEADLESS` / `config.CDP_HEADLESS`，就自动继承这套策略，不需要
   再写一遍「Linux 且无 DISPLAY 就无头」。
2. **两层防护**：
   * 配置层——`config/base_config.py` 与 `cmd_arg/arg.py` 在赋值时收敛；
   * 运行层——`tools/crawler_util.launch_persistent_context_with_recovery`、
     `tools/cdp_browser._launch_browser` 这两个**共享启动点**再兜一次，
     挡住硬编码 `headless=False` 的调用（例如人工验证窗口）。
3. **可逃生**：`BROWSER_ALLOW_HEADED=1` 时不做任何收敛。给将来「容器内装
   xvfb 真要看得见的窗口」留出口，避免策略变成新的死结。

同时提供容器化部署的两个运维能力（同样与平台无关）：
* `cleanup_orphan_browsers()` —— 清理父进程已死的 Chromium（崩溃残留）。
  残留进程既占内存，也会占满 inotify 实例配额，导致后续启动随机失败。
* `runtime_report()` —— 启动前自检：图形环境、浏览器内核、inotify 水位、
  残留进程数，一行日志说清楚「这一轮为什么能/不能起浏览器」。

纯标准库实现，**不 import config / playwright**，因此可以被 config 层安全引用。
"""
from __future__ import annotations

import os
import signal
import sys
import time
from pathlib import Path
from typing import Any, Dict, Iterable, List, Optional

#: 视为真的字符串（与 config._env_bool / tools.utils.str2bool 保持一致）
_TRUE_VALUES = ("1", "true", "yes", "on", "y", "t")

#: 逃生开关：设了就不做无头收敛（容器内自建 xvfb / 真机桌面调试用）
ALLOW_HEADED_ENV = "BROWSER_ALLOW_HEADED"

#: 浏览器 user-data-dir 的默认根（与各平台 launch_browser 的落盘位置一致）
DEFAULT_PROFILE_ROOT = "browser_data"


# ---------------------------------------------------------------------------
# 基础判定
# ---------------------------------------------------------------------------

def _env_flag(name: str, default: bool = False) -> bool:
    raw = os.environ.get(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in _TRUE_VALUES


def has_display() -> bool:
    """当前进程是否有可用的图形显示。

    判据取 X11 / Wayland 两个环境变量：容器里通常两个都为空；
    Windows / macOS 本地跑不需要 DISPLAY，按「有图形」处理（返回 True）。
    """
    if sys.platform in ("win32", "darwin"):
        return True
    return bool(
        (os.environ.get("DISPLAY") or "").strip()
        or (os.environ.get("WAYLAND_DISPLAY") or "").strip()
    )


def is_container() -> bool:
    """是否跑在容器里（仅用于日志与诊断，不参与判定）。"""
    try:
        if Path("/.dockerenv").exists():
            return True
        cgroup = Path("/proc/1/cgroup")
        if cgroup.exists():
            text = cgroup.read_text(encoding="utf-8", errors="replace")
            return any(k in text for k in ("docker", "kubepods", "containerd", "lxc"))
    except OSError:
        pass
    return False


def headless_required() -> bool:
    """当前环境是否**必须**无头。

    只有一种情况必须：类 Unix 且拿不到图形显示（= 典型容器）。
    显式设 `BROWSER_ALLOW_HEADED=1` 时一律返回 False（逃生）。
    """
    if _env_flag(ALLOW_HEADED_ENV, False):
        return False
    return not has_display()


def _log(logger, level: str, message: str) -> None:
    """有 logger 走 logger，没有就 print —— 兼容 config 层（那时还没有 logger）。"""
    if logger is not None:
        try:
            getattr(logger, level)(message)
            return
        except Exception:
            pass
    print(f"[browser-env] {message}", flush=True)


# ---------------------------------------------------------------------------
# 无头收敛
# ---------------------------------------------------------------------------

def resolve_headless(desired: Optional[bool], *, reason: str = "",
                     logger=None, quiet: bool = False) -> bool:
    """把「配置想要的有头/无头」收敛成「环境允许的值」。

    Args:
        desired: 配置声明的期望值（None 视为 True，即默认无头）。
        reason:  来源说明，只用于日志（如 `--headless` / `env HEADLESS`）。
        logger:  可选 logger；为空时 print。
        quiet:   为 True 时不打日志（config 导入期用，避免刷屏）。

    Returns:
        最终应当传给 Playwright 的 headless 值。

    语义：
        * 期望无头 → 无头（无需收敛）；
        * 期望有头 + 环境有图形 → 有头（本地开发，行为不变）；
        * 期望有头 + 环境无图形 → **强制无头**并告警（这是本次事故的修复点）。
    """
    want = True if desired is None else bool(desired)
    if want or not headless_required():
        return want
    if not quiet:
        _log(
            logger, "warning",
            f"当前环境没有图形显示（DISPLAY/WAYLAND_DISPLAY 为空，"
            f"container={is_container()}），但 {reason or '配置'} 要求有头运行 —— "
            f"已强制改为无头，否则 Chromium 会在启动阶段直接退出"
            f"（Missing X server or $DISPLAY）。如需真的弹出窗口，"
            f"请设 {ALLOW_HEADED_ENV}=1 并自备 xvfb。",
        )
    return True


def enforce_kwargs(kwargs: Dict[str, Any], *, reason: str = "",
                   logger=None) -> Dict[str, Any]:
    """收敛 Playwright `launch*/launch_persistent_context` 的 kwargs（就地修改并返回）。

    用法（共享启动点统一调用，新增平台自动受益）::

        kwargs = enforce_kwargs(kwargs, reason="persistent_context", logger=logger)
        await chromium.launch_persistent_context(**kwargs)
    """
    if not isinstance(kwargs, dict):
        return kwargs
    kwargs["headless"] = resolve_headless(
        kwargs.get("headless", True), reason=reason, logger=logger)
    return kwargs


# ---------------------------------------------------------------------------
# 残留浏览器进程（F：容器重建/崩溃后的孤儿进程）
# ---------------------------------------------------------------------------

def _iter_proc_cmdlines() -> Iterable[tuple]:
    """遍历 /proc 里的进程，产出 (pid, ppid, [argv...])。非 Linux 直接空。"""
    if not os.path.isdir("/proc"):
        return
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        pid = int(entry)
        try:
            raw = Path(f"/proc/{pid}/cmdline").read_bytes()
        except OSError:
            continue
        if not raw:
            continue                     # zombie / 内核线程
        argv = [p.decode("utf-8", "replace") for p in raw.split(b"\0") if p]
        if not argv:
            continue
        ppid = 0
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(encoding="utf-8", errors="replace")
            # 格式：pid (comm) state ppid ...；comm 可能含空格/括号，从右括号后切
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, IndexError, ValueError):
            ppid = 0
        yield pid, ppid, argv


def _argv_user_data_dir(argv: List[str]) -> str:
    """从命令行取 --user-data-dir（兼容 `--k=v` 与 `--k v` 两种写法）。"""
    for idx, arg in enumerate(argv):
        if arg.startswith("--user-data-dir="):
            return arg.split("=", 1)[1]
        if arg == "--user-data-dir" and idx + 1 < len(argv):
            return argv[idx + 1]
    return ""


def _pid_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
        return True
    except (OSError, ProcessLookupError):
        return False


def browser_processes(profile_root: Optional[str] = None) -> List[Dict[str, Any]]:
    """列出本项目的浏览器进程（按 `--user-data-dir` 是否落在 profile 根下判定）。

    Returns: [{pid, ppid, orphan, user_data_dir}, ...]
    """
    root = Path(profile_root or DEFAULT_PROFILE_ROOT)
    try:
        root_abs = os.path.realpath(root.absolute())
    except OSError:
        root_abs = str(root)
    me = os.getpid()
    found: List[Dict[str, Any]] = []
    for pid, ppid, argv in _iter_proc_cmdlines():
        if pid == me:
            continue
        udd = _argv_user_data_dir(argv)
        if not udd:
            continue
        try:
            udd_abs = os.path.realpath(os.path.abspath(udd))
        except OSError:
            continue
        if not (udd_abs == root_abs or udd_abs.startswith(root_abs + os.sep)):
            continue
        # 孤儿判定：父进程已死或被 init(1) 收养 —— 正常抓取时父进程是 python
        orphan = ppid in (0, 1) or not _pid_alive(ppid)
        found.append({
            "pid": pid, "ppid": ppid, "orphan": orphan,
            "user_data_dir": udd,
        })
    return found


def _terminate(pid: int, *, grace_sec: float = 3.0) -> bool:
    """先 SIGTERM 再 SIGKILL，返回是否已杀掉。"""
    for sig in (signal.SIGTERM, signal.SIGKILL):
        try:
            os.kill(pid, sig)
        except ProcessLookupError:
            return True
        except OSError:
            return False
        deadline = time.time() + (grace_sec if sig == signal.SIGTERM else 1.0)
        while time.time() < deadline:
            if not _pid_alive(pid):
                return True
            time.sleep(0.1)
    return not _pid_alive(pid)


def cleanup_orphan_browsers(profile_root: Optional[str] = None, *,
                            logger=None, dry_run: bool = False,
                            force: bool = False) -> List[int]:
    """清理残留的浏览器进程。

    Args:
        profile_root: user-data-dir 的根，默认 `browser_data`（相对项目根）。
        dry_run:      只报告不杀。
        force:        True = 连「父进程还活着」的也杀（运维手工清理用）。
                      抓取前自检必须用 False，避免误杀正在跑的会话。

    Returns: 被清理（或将被清理）的 pid 列表。
    """
    targets = [p for p in browser_processes(profile_root)
               if force or p["orphan"]]
    killed: List[int] = []
    for proc in targets:
        pid = proc["pid"]
        if dry_run:
            killed.append(pid)
            continue
        if _terminate(pid):
            killed.append(pid)
    if killed:
        _log(logger, "warning",
             f"清理残留浏览器进程 {len(killed)} 个：{killed[:10]}"
             f"{' ...' if len(killed) > 10 else ''}（parent 已退出/被 init 收养）")
    return killed


# ---------------------------------------------------------------------------
# inotify 配额（EMFILE 的直接来源）
# ---------------------------------------------------------------------------

def _read_int(path: str, default: int = 0) -> int:
    try:
        return int(Path(path).read_text(encoding="utf-8", errors="replace").strip())
    except (OSError, ValueError):
        return default


def inotify_limits() -> Dict[str, int]:
    """内核 inotify 配额（只在 Linux 有意义，其它平台返回 0）。"""
    return {
        "max_user_instances": _read_int("/proc/sys/fs/inotify/max_user_instances"),
        "max_user_watches": _read_int("/proc/sys/fs/inotify/max_user_watches"),
    }


def inotify_used() -> int:
    """已占用的 inotify 实例数（扫 /proc/*/fd 的 anon_inode:inotify）。

    Chromium 每个实例会占 1~2 个；残留进程越多，越容易在启动阶段
    报 `inotify_init() failed: Too many open files`。
    """
    if not os.path.isdir("/proc"):
        return 0
    used = 0
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        fd_dir = f"/proc/{entry}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                if "inotify" in os.readlink(f"{fd_dir}/{fd}"):
                    used += 1
            except OSError:
                continue
    return used


# ---------------------------------------------------------------------------
# 启动前自检
# ---------------------------------------------------------------------------

def runtime_report(profile_root: Optional[str] = None,
                   *, logger=None, clean_orphans: bool = True) -> Dict[str, Any]:
    """抓取前的一次环境自检：可读日志 + 结构化结果。

    做的事：
      1. 记录图形环境与最终 headless 判定；
      2. 清理孤儿浏览器进程（`clean_orphans=True`）；
      3. 记录 inotify 水位，超过 80% 给告警（下一次启动大概率 EMFILE）。

    调用点：`api/services/profile_crawler.py::_run_once`（所有平台共用）。
    """
    report: Dict[str, Any] = {
        "has_display": has_display(),
        "container": is_container(),
        "headless_required": headless_required(),
        "allow_headed": _env_flag(ALLOW_HEADED_ENV, False),
        "killed_orphans": [],
        "browser_processes": 0,
        "inotify": inotify_limits(),
        "inotify_used": 0,
        "warnings": [],
    }
    procs = browser_processes(profile_root)
    report["browser_processes"] = len(procs)
    if clean_orphans:
        report["killed_orphans"] = cleanup_orphan_browsers(
            profile_root, logger=logger, force=False)
    limits = report["inotify"]
    if limits.get("max_user_instances"):
        used = inotify_used()
        report["inotify_used"] = used
        ratio = used / float(limits["max_user_instances"])
        if ratio >= 0.8:
            msg = (f"inotify 实例已用 {used}/{limits['max_user_instances']}"
                   f"（{ratio:.0%}），浏览器启动可能报 EMFILE；"
                   f"建议清理残留进程或调大 fs.inotify.max_user_instances")
            report["warnings"].append(msg)
            _log(logger, "warning", msg)
    if report["headless_required"]:
        _log(logger, "info",
             f"浏览器环境：无图形显示（container={report['container']}）→ "
             f"本轮强制无头；残留浏览器进程 {report['browser_processes']} 个")
    return report


def describe() -> str:
    """一行摘要，供运维命令与排障日志使用。"""
    limits = inotify_limits()
    return (
        f"platform={sys.platform} display={has_display()} "
        f"container={is_container()} headless_required={headless_required()} "
        f"allow_headed={_env_flag(ALLOW_HEADED_ENV, False)} "
        f"browsers={len(browser_processes())} "
        f"inotify={inotify_used()}/{limits.get('max_user_instances') or '-'}"
    )


# ---------------------------------------------------------------------------
# 运维入口：python -m tools.browser_env [--check|--clean [--force]]
# ---------------------------------------------------------------------------

def _main(argv: List[str]) -> int:
    action = "check"
    force = False
    for arg in argv:
        if arg in ("--clean", "clean"):
            action = "clean"
        elif arg == "--force":
            force = True
    if action == "clean":
        killed = cleanup_orphan_browsers(force=force)
        print(f"已清理 {len(killed)} 个浏览器进程：{killed}")
    print(describe())
    report = runtime_report(clean_orphans=(action == "clean"))
    if report["warnings"]:
        for w in report["warnings"]:
            print(f"[warn] {w}")
    return 0


if __name__ == "__main__":  # pragma: no cover
    raise SystemExit(_main(sys.argv[1:]))
