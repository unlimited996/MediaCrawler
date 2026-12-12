# -*- coding: utf-8 -*-
"""草榴社區（PHPWind 论坛）抓取配置。

站点：https://can.tcp.pp.ua/index.php
  * 站点在 Cloudflare 后面，源站对未声明年龄的访问返回 nginx 欢迎页 +
    /main.js 年龄门禁脚本；带 `ismob=0` cookie 才会返回真实论坛内容。
  * robots.txt 声明 `Request-rate: 1/10`，即每秒最多 1 次请求。
    下面 REQUEST_INTERVAL 默认 10 秒，别调小。
  * 站点无需登录即可访问的板块即"可访问范围"；需要登录的板块抓详情时
    会返回登录页，解析不到正文 —— 记日志并跳过，不中断整轮抓取。

所有配置项都支持环境变量覆盖（容器部署时改不了代码文件）。
"""
from __future__ import annotations

import os
from pathlib import Path


def _env_str(name: str, default: str) -> str:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip()


def _env_int(name: str, default: int) -> int:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return int(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _env_float(name: str, default: float) -> float:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    try:
        return float(str(raw).strip())
    except (TypeError, ValueError):
        return default


def _env_bool(name: str, default: bool) -> bool:
    raw = os.getenv(name)
    if raw is None or str(raw).strip() == "":
        return default
    return str(raw).strip().lower() in ("1", "true", "yes", "on")


# ---------------------------------------------------------------------------
# 站点
# ---------------------------------------------------------------------------
T66Y_BASE_URL = _env_str("T66Y_BASE_URL", "https://can.tcp.pp.ua")
#: 抓取起点：站点首页 → 板块列表 → 帖子列表 → 帖子详情
T66Y_START_URL = _env_str("T66Y_START_URL", f"{T66Y_BASE_URL}/index.php")
#: 年龄门禁 cookie：值为 0 表示"已确认年满 18 岁"
T66Y_AGE_GATE_COOKIE = _env_str("T66Y_AGE_GATE_COOKIE", "ismob=0")
T66Y_USER_AGENT = _env_str(
    "T66Y_USER_AGENT",
    "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
    "(KHTML, like Gecko) Chrome/122.0.0.0 Safari/537.36",
)

# ---------------------------------------------------------------------------
# 抓取行为
# ---------------------------------------------------------------------------
#: robots.txt: Request-rate: 1/10 —— 两个请求之间的最小间隔（秒）
T66Y_REQUEST_INTERVAL = _env_float("T66Y_REQUEST_INTERVAL", 10.0)
#: 单个请求失败后的重试次数（不含首次）
T66Y_MAX_RETRIES = _env_int("T66Y_MAX_RETRIES", 3)
#: 图片下载的请求间隔（秒）。图片在不同的图床域名上，不受论坛 robots.txt
#: 的 1/10 限制约束，但仍保持低频，避免把图床打挂。
T66Y_IMAGE_REQUEST_INTERVAL = _env_float("T66Y_IMAGE_REQUEST_INTERVAL", 1.0)
#: 重试退避基数（秒）：第 n 次重试等待 BASE * 2^(n-1) + 抖动
T66Y_RETRY_BACKOFF = _env_float("T66Y_RETRY_BACKOFF", 5.0)
T66Y_TIMEOUT = _env_float("T66Y_TIMEOUT", 30.0)
#: 单个板块最多翻多少页列表（增量模式下通常 1~2 页就够）
T66Y_MAX_BOARD_PAGES = _env_int("T66Y_MAX_BOARD_PAGES", 2)
#: 单个帖子最多翻多少页评论
T66Y_MAX_THREAD_PAGES = _env_int("T66Y_MAX_THREAD_PAGES", 3)
#: 是否抓评论（评论列表）
T66Y_ENABLE_COMMENTS = _env_bool("T66Y_ENABLE_COMMENTS", True)
#: 是否解析磁力链接
T66Y_ENABLE_MAGNETS = _env_bool("T66Y_ENABLE_MAGNETS", True)
#: 是否解析图片 URL
T66Y_ENABLE_IMAGES = _env_bool("T66Y_ENABLE_IMAGES", True)
#: 正文视频是否自动转储到 S3 `videos` 桶（与小红书同一条链路）。
#: 打开后抓取时只**登记**一条 video_asset（不发视频请求、不阻塞抓取），
#: 真正的下载/转码/上传由 library 的视频批处理异步完成。
T66Y_VIDEO_BACKUP = _env_bool("T66Y_VIDEO_BACKUP", True)
#: 是否尝试把图片下载到本地（关闭则只存 URL，状态记为 pending）
T66Y_DOWNLOAD_IMAGES = _env_bool("T66Y_DOWNLOAD_IMAGES", True)
#: 单个帖子最多尝试下载多少张图片（超出的只保存 URL，状态记为 skipped）。
#: 资源帖动辄两三百张图，全量直连既慢又没必要。
T66Y_MAX_IMAGES_PER_THREAD = _env_int("T66Y_MAX_IMAGES_PER_THREAD", 60)
#: 图片直连失败时使用的代理（http://user:pass@host:port）。留空则仅标记
#: "待代理下载"，不重复请求。
T66Y_IMAGE_PROXY = _env_str("T66Y_IMAGE_PROXY", "")
#: 页面请求代理（可选）
T66Y_PROXY = _env_str("T66Y_PROXY", "")
#: 图片本地保存目录（相对项目根目录）
T66Y_IMAGE_DIR = _env_str("T66Y_IMAGE_DIR", "data/t66y/images")
#: 抓取日志文件（相对项目根目录），同时会写进 t66y_crawl_log 表
T66Y_LOG_FILE = _env_str("T66Y_LOG_FILE", "logs/t66y_crawl.log")

#: 只抓这些板块（逗号分隔的 fid）。留空 = 从首页发现的所有板块。
T66Y_BOARD_FIDS = _env_str("T66Y_BOARD_FIDS", "")
#: 板块名称包含这些关键字时跳过（逗号分隔）。默认跳过博彩区。
T66Y_SKIP_BOARD_KEYWORDS = _env_str("T66Y_SKIP_BOARD_KEYWORDS", "博彩")

# ---------------------------------------------------------------------------
# CDP 浏览器抓取（走本机已开远程调试的浏览器）
# ---------------------------------------------------------------------------
#: 本机浏览器 CDP 主机（容器部署时指向宿主机）
T66Y_CDP_HOST = _env_str("T66Y_CDP_HOST", "127.0.0.1")
#: 本机浏览器 CDP 端口（chrome://inspect/#remote-debugging 页面显示的端口）
#: CDP 调试端口。**刻意不用默认的 9222** ——
#: 9222 是 Chrome/Edge 开启远程调试时的常用端口，很容易撞上用户**自己的**
#: 默认 profile 浏览器实例。连到那个实例上会连带继承它的登录态、扩展、
#: 以及各种弹窗（使用须知/年龄门禁/环境检测），自动化时干扰极大。
#: 9223 起是本项目专用端口，只服务于用独立 profile 起的实例。
T66Y_CDP_PORT = _env_int("T66Y_CDP_PORT", 9223)
#: 是否连接用户已开的浏览器（True）。False = 自己拉起一个浏览器实例。
T66Y_CDP_CONNECT_EXISTING = _env_bool("T66Y_CDP_CONNECT_EXISTING", True)
#: 自己拉起浏览器时是否无头
T66Y_CDP_HEADLESS = _env_bool("T66Y_CDP_HEADLESS", False)
#: 页面导航超时（秒）
T66Y_CDP_NAV_TIMEOUT = _env_float("T66Y_CDP_NAV_TIMEOUT", 45.0)
#: CDP 一轮最多抓多少个分类（0 = 不限）
T66Y_CDP_MAX_CATEGORIES = _env_int("T66Y_CDP_MAX_CATEGORIES", 0)
#: CDP 每个分类本轮最多抓多少条（0 = 不限）
T66Y_CDP_MAX_ITEMS = _env_int("T66Y_CDP_MAX_ITEMS", 0)
#: CDP 每个分类最多翻几页列表
#:
#: 为什么默认 100 而不是 1：
#:   增量模式要**自动翻页**才能抓到「新帖可能不在第 1 页」的情况，
#:   并且靠**页级判重**（本页出现已抓过的数据 → 该板块抓完）来终止，
#:   而不是靠翻页数。所以翻页上限只需覆盖站点允许的最大深度 ——
#:   实测游客权限墙在**第 101 页**（第 101 页返回 login_wall），
#:   100 页正好覆盖全部公开可访问范围，多翻也是空转。
#:   （之前默认 1 = 只看首页，列表层漏掉大量条目。）
T66Y_CDP_MAX_BOARD_PAGES = _env_int("T66Y_CDP_MAX_BOARD_PAGES", 100)
#: CDP 列表页之间的间隔（秒）—— **防限流的关键**。
#: 2026-12-02 实测：连续翻页（~1.5s/页）跑满几个板块后，站点开始对
#: 所有板块页返回 `403 Forbidden`（与是否游客无关），约半小时后恢复。
#: 站点 robots.txt 声明 `Request-rate: 1/10`；CDP 走浏览器、行为更像真人，
#: 但页面量一大照样触发风控，所以这里给一个保守间隔。
#: 设为 0 = 不限速（不建议）。
T66Y_CDP_PAGE_INTERVAL = _env_float("T66Y_CDP_PAGE_INTERVAL", 3.0)
#: CDP 是否抓帖子正文（False = 只抓列表层）
T66Y_CDP_INCLUDE_CONTENT = _env_bool("T66Y_CDP_INCLUDE_CONTENT", True)
#: CDP 自启浏览器使用的独立 profile 目录（避免与其它平台的浏览器数据抢锁）
T66Y_CDP_USER_DATA_DIR = _env_str(
    "T66Y_CDP_USER_DATA_DIR", "browser_data/t66y_cdp_profile"
)
#: 复用现有调试实例时，是否**要求它是用本项目独立 profile 起的**。
#: True（默认）= 只复用「profile 路径 == T66Y_CDP_USER_DATA_DIR」的实例，
#: 彻底避免连到用户自己的默认浏览器（那会带来弹窗/登录态/扩展的干扰）。
#: 校验方式：连接后打开 chrome://version 读「配置文件路径」比对。
#: 置 0 可放宽（会重新引入弹窗干扰）。
T66Y_CDP_REQUIRE_ISOLATED_PROFILE = _env_bool(
    "T66Y_CDP_REQUIRE_ISOLATED_PROFILE", True
)


def t66y_image_root() -> Path:
    """图片保存根目录（绝对路径）。"""
    root = Path(T66Y_IMAGE_DIR)
    if not root.is_absolute():
        root = Path(__file__).resolve().parent.parent / root
    return root


def t66y_log_path() -> Path:
    """抓取日志文件绝对路径。"""
    p = Path(T66Y_LOG_FILE)
    if not p.is_absolute():
        p = Path(__file__).resolve().parent.parent / p
    return p
