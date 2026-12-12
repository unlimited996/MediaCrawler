# -*- coding: utf-8 -*-
"""草榴社區（PHPWind）页面解析。

站点结构（已用真实页面核对）：
  * 板块列表（index.php）      —— `<tr class="tr3 f_one">`，一行一个板块
  * 帖子列表（thread0806.php?fid=N&page=M）—— `<tr class="tr3 t_one tac">`，一行一个帖子
  * 帖子详情（read.php?tid=N，302 跳静态页 htm_data/YY/DD/N.html）
      —— 楼层锚点 `<a name=#pid>` + `<div class="tpc_content" id="contPID">正文</div>`

列表行的 6 个单元格与字段的对应（真实页面核对过）：
  [0] 赞（点赞数，可能是 3.5K 这样的缩写，也可能被板块标签占用）
  [1] 文章（标题 + 分页标记 + new 标记）
  [2] 作者 + 发帖时间（data-timestamp）
  [3] 回復（回复数）
  [4] 下载（下载数，经常是 --）
  [5] 最後發表（最后回复时间 + 最后回复人）

全部用正则解析：library 服务不装 parsel/bs4，纯正则零依赖更稳。
"""
from __future__ import annotations

import html as html_lib
import re
from typing import Any, Dict, Iterable, List, Optional, Tuple
from urllib.parse import urljoin, urlsplit

from .field import Board, PostItem, ThreadDetail, ThreadItem

# ---------------------------------------------------------------------------
# 通用工具
# ---------------------------------------------------------------------------

_SCRIPT_RE = re.compile(r"<script.*?</script>", re.S | re.I)
_STYLE_RE = re.compile(r"<style.*?</style>", re.S | re.I)
_BR_RE = re.compile(r"<\s*br\s*/?\s*>", re.I)
_P_RE = re.compile(r"</\s*p\s*>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_WS_RE = re.compile(r"[ \t\u3000]+")
_NL_RE = re.compile(r"\n{3,}")


def extract_tags(text: str, limit: int = 20) -> List[str]:
    """从正文提取标签（#话题 / [标签] 两种写法），去重保序。

    论坛常见写法：
        #标签名            → 中文标签
        [标签名]           → 方括号标签
    过滤规则（实测踩过的噪音）：
        * 纯数字（[2024] 这种更像年份而不是标签）；
        * 含 tid= / pid= / url= 等键值残片（论坛正文里常混进 "tid=123"）；
        * 含 / 或 : 的路径/协议残片（"/tid"、"http://…"）。
    """
    if not text:
        return []

    def _usable(tag: str) -> bool:
        if not tag or tag.isdigit():
            return False
        low = tag.lower()
        # 键值残片：tid=123 / pid=456 / url=...
        if re.match(r"^[a-z]{1,6}\s*=", low):
            return False
        # 路径 / 协议残片
        if "/" in tag or ":" in tag or "=" in tag:
            return False
        return True

    found: List[str] = []
    for m in re.finditer(r"#([^\s#，。！？、,.!?]{1,20})", text):
        tag = m.group(1).strip()
        if _usable(tag) and tag not in found:
            found.append(tag)
    for m in re.finditer(r"\[([^\[\]]{1,20})\]", text):
        tag = m.group(1).strip()
        if _usable(tag) and tag not in found:
            found.append(tag)
    return found[:limit]


def strip_tags(fragment: str) -> str:
    """HTML → 纯文本（<br> 变换行，实体解码）。"""
    if not fragment:
        return ""
    text = _SCRIPT_RE.sub(" ", fragment)
    text = _STYLE_RE.sub(" ", text)
    text = _BR_RE.sub("\n", text)
    text = _P_RE.sub("\n", text)
    text = _TAG_RE.sub("", text)
    text = html_lib.unescape(text)
    text = text.replace("\xa0", " ")
    text = _WS_RE.sub(" ", text)
    text = "\n".join(line.strip() for line in text.split("\n"))
    return _NL_RE.sub("\n\n", text).strip()


def normalize_url(url: str, base_url: str) -> str:
    """补全相对 URL；协议相对（//host/path）统一成 https。"""
    if not url:
        return ""
    url = url.strip()
    if url.startswith("//"):
        return "https:" + url
    if url.startswith(("http://", "https://")):
        return url
    return urljoin(base_url, url)


def parse_int(text: str, default: int = 0) -> int:
    """把 '3.5K' / '8,932' / '--' / '' 解析成整数。"""
    if not text:
        return default
    raw = strip_tags(text).strip()
    if not raw or raw in {"--", "-", "—"}:
        return default
    raw = raw.replace(",", "").replace(" ", "")
    mult = 1
    if raw and raw[-1] in {"K", "k"}:
        mult, raw = 1_000, raw[:-1]
    elif raw and raw[-1] in {"M", "m"}:
        mult, raw = 1_000_000, raw[:-1]
    elif raw and raw[-1] in {"W", "w"}:
        mult, raw = 10_000, raw[:-1]
    try:
        return int(float(raw) * mult)
    except (TypeError, ValueError):
        return default


def split_cells(row_html: str) -> List[str]:
    """把一行 `<tr>` 拆成各 `<td>` / `<th>` 的内部 HTML（按 td 深度配对，能扛嵌套表格）。"""
    cells: List[str] = []
    pos = 0
    pattern = re.compile(r"<(td|th)(\s[^>]*)?>", re.I)
    while True:
        m = pattern.search(row_html, pos)
        if not m:
            break
        tag = m.group(1).lower()
        depth = 1
        scan = m.end()
        open_re = re.compile(rf"<{tag}(\s[^>]*)?>", re.I)
        close_re = re.compile(rf"</{tag}\s*>", re.I)
        while depth > 0:
            nxt_open = open_re.search(row_html, scan)
            nxt_close = close_re.search(row_html, scan)
            if not nxt_close:
                scan = len(row_html)
                break
            if nxt_open and nxt_open.start() < nxt_close.start():
                depth += 1
                scan = nxt_open.end()
            else:
                depth -= 1
                scan = nxt_close.end()
                if depth == 0:
                    cells.append(row_html[m.end():nxt_close.start()])
                    pos = nxt_close.end()
                    break
        else:
            pos = scan
    return cells


def _match_div(html: str, start: int) -> Tuple[str, int]:
    """从 `<div ...>` 的起始位置取出配对的内部 HTML 与结束位置（支持嵌套 div）。"""
    open_re = re.compile(r"<div(\s[^>]*)?>", re.I)
    close_re = re.compile(r"</div\s*>", re.I)
    depth = 1
    pos = start
    while True:
        nxt_open = open_re.search(html, pos)
        nxt_close = close_re.search(html, pos)
        if not nxt_close:
            return html[start:], len(html)
        if nxt_open and nxt_open.start() < nxt_close.start():
            depth += 1
            pos = nxt_open.end()
        else:
            depth -= 1
            pos = nxt_close.end()
            if depth == 0:
                return html[start:nxt_close.start()], pos


# ---------------------------------------------------------------------------
# 图片 / 磁力
# ---------------------------------------------------------------------------

_IMG_RE = re.compile(r"<img\b[^>]*>", re.I)
#: `<video ...>fallback</video>` 整段（站点写法：`<video src='x.mp4' controls='controls'>`）
_VIDEO_TAG_RE = re.compile(r"<video\b[^>]*>", re.I)
#: 藏在 iframe / onclick 里的视频直链，形如
#:   <iframe data-src="https://imgly.net/i/2026/10/27/9d08d0f2.mp4">
#:   <a onclick="getElementById('iframe1').src='https://pomf2.lain.la/f/xxx.mp4#iframeload'">
#: 站点用「点击后把 iframe 的 src 换上去」的懒加载写法，正文里没有 <video>，
#: 只按 <video> 标签找会整帖漏掉（实测 86 帖）。
#: 只认 src / data-src —— 不认 href，避免把「下载整部片子」的超大链接收进队列。
#: 可播视频后缀。站点/图床不只用 .mp4 —— catbox 有大量 .mov，
#: 只认 .mp4 会整帖漏掉（实测 3 帖，且这些帖子正文里再没有别的视频源）。
_VIDEO_EXT = r"(?:mp4|m4v|mov|webm|m3u8|ts)"
_VIDEO_ATTR_RE = re.compile(
    r"""(?:src|data-src)\s*=\s*["']([^"']+\.%s(?:\s*[?#][^"']*)?)["']""" % _VIDEO_EXT,
    re.I)
_ATTR_RE = re.compile(r"([a-zA-Z_][\w-]*)\s*=\s*(?:\"([^\"]*)\"|'([^']*)'|([^\s>]+))")
#: 站点自己的表情/图标/占位图，不是帖子图片
_CHROME_URL_MARKERS = (
    "redircdn.com",
    "/post/smile/",
    "adblo_ck",
    "logo.gif",
    "static.t66y",
)
_MAGNET_RE = re.compile(r"magnet:\?xt=urn:btih:([0-9a-fA-F]{16,64})([^\s\"'<>]*)", re.I)
#: rmdown 跳转链接里的 hash。
#: ⚠️ 它**不是** 40 位 btih —— 实测是 43 位，形如
#:   ``26356a7150c09dbab2880c28aed7b3dc43aa3393f83``
#: 其中**后 40 位才是 btih**（前缀 3 位是站点/rmdown 自带的编码）。
#: 实证：拿它请求 rmdown 的
#:   ``download.php?action=magnet&ref=<43位>&reff=<reff>``
#: 返回的 magnet 里 ``btih:`` 后的值与 ref 的**后 40 位完全一致**
#: （公共后缀长度实测 = 40）。
#: 所以这里直接取后 40 位当 btih 用 —— **零额外请求**，不必再打扰 rmdown。
_RMDOWN_HASH_RE = re.compile(
    r"link\.php\?hash=([0-9a-fA-F]{40,64})\b", re.I
)


def _img_attrs(tag: str) -> Dict[str, str]:
    attrs: Dict[str, str] = {}
    for m in _ATTR_RE.finditer(tag):
        key = m.group(1).lower()
        val = m.group(2) or m.group(3) or m.group(4) or ""
        attrs[key] = val
    return attrs


def extract_images(fragment: str, base_url: str = "") -> List[str]:
    """从正文 HTML 提取图片 URL。

    站点正文图片写法是 `<img iyl-data='占位图' ess-data='真实地址'>`：
    真实地址在 ess-data，浏览器加载时才替换占位图。优先取 ess-data，
    取不到再退回 src；同时过滤站点自身的表情图与占位图。
    """
    urls: List[str] = []
    for tag in _IMG_RE.findall(fragment or ""):
        attrs = _img_attrs(tag)
        raw = attrs.get("ess-data") or attrs.get("src") or attrs.get("data-src") or ""
        raw = raw.strip()
        if not raw:
            continue
        low = raw.lower()
        if any(marker in low for marker in _CHROME_URL_MARKERS):
            continue
        url = normalize_url(raw, base_url) if base_url else raw
        if url and url not in urls:
            urls.append(url)
    return urls


def extract_videos(fragment: str, base_url: str = "") -> List[str]:
    """从正文 HTML 提取视频直链（按出现顺序去重）。

    覆盖两种写法：

    1. **标准内嵌**（单双引号都认）：

        <video src='https://imgly.net/i/2026/05/02/b2f6b1d4.mp4'
               controls='controls'>您的浏览器不支持 video 标签。</video>

    2. **懒加载 iframe / onclick**（正文里没有 `<video>`，只按标签找会整帖漏掉）：

        <iframe data-src="https://imgly.net/i/2026/10/27/9d08d0f2.mp4">
        <a onclick="getElementById('iframe1').src='https://pomf2.lain.la/f/x.mp4#iframeload'">

    取址顺序：`src` → `data-src` → `data-original`；相对地址按 base_url 补全。
    """
    fragment = fragment or ""
    hits: List[tuple] = []          # (位置, 原始地址)，最后按位置排序还原正文顺序
    for m in _VIDEO_TAG_RE.finditer(fragment):
        attrs = _img_attrs(m.group(0))
        raw = (attrs.get("src") or attrs.get("data-src")
               or attrs.get("data-original") or "").strip()
        if raw:
            hits.append((m.start(), raw))
    for m in _VIDEO_ATTR_RE.finditer(fragment):
        hits.append((m.start(), m.group(1).strip()))

    urls: List[str] = []
    seen = set()
    for _, raw in sorted(hits):
        if not raw:
            continue
        url = normalize_url(raw, base_url) if base_url else raw
        if not url:
            continue
        # 同一段视频常同时出现在 onclick（带 #iframeload）与 iframe data-src
        # （不带）里，按去掉 fragment 的地址归一，避免重复入队/重复转储。
        key = url.split("#", 1)[0]
        if key in seen:
            continue
        seen.add(key)
        urls.append(url)
    return urls


def extract_magnets(fragment: str) -> List[str]:
    """提取磁力链接（按 btih 哈希去重）。
    站点的磁力有**两种形态**，都要认：

    1. 正文里直接写 ``magnet:?xt=urn:btih:<hash>``；
    2. **rmdown 链接**：``<a id="rmlink" href="https://www.rmdown.com/link.php?hash=<43位hex>">``。
       这种帖子正文里**没有** magnet URI，只有这个跳转链接 ——
       实测 fid=5「動漫原創區」2026-12-02 的帖子
       （tid=7536055，正文 454 字 + 12 张图）就是这种：
       ``magnet:`` 在整页出现 0 次，只有 rmdown 链接。

    rmdown 的 hash **不是** 40 位 btih，而是 **43 位 = 3 位前缀 + 40 位 btih**
    （实测见 _RMDOWN_HASH_RE 注释；也可用 media_platform/t66y/rmdown.py
    的 RmdownParser 走完整链路验证 —— 它解析出的 magnet 里 btih 与
    这里取的后 40 位完全一致）。
    所以这里直接拼 magnet 即可，**不必再请求 rmdown** ——
    省两次外部请求，也避开 rmdown 自身的风控。
    （需要 ``dn=`` 文件名与 tracker 列表时才值得走 rmdown 完整解析。）

    另：站点的磁力同时出现在 a[href]（站点跳转地址，末尾常带残缺参数 `&z`）
    和 a 的文字里（干净版）。这里只保留 `key=value` 形式的参数，
    丢掉 `&z` 这类残缺参数，两种写法就会收敛成同一条链接。
    """
    links: List[str] = []
    seen = set()
    for m in _MAGNET_RE.finditer(fragment or ""):
        digest = m.group(1).upper()
        tail = (m.group(2) or "").strip()
        params: List[str] = []
        for part in tail.lstrip("?&").split("&"):
            if "=" not in part:
                continue
            key, value = part.split("=", 1)
            key = key.strip()
            value = value.strip()
            if not key or not value:
                continue
            if not re.fullmatch(r"[A-Za-z0-9_.:~+%\-]+", key):
                continue
            params.append(f"{key}={value}")
        link = f"magnet:?xt=urn:btih:{digest}"
        if params:
            link = f"{link}&{'&'.join(params)}"
        if digest in seen:
            continue
        seen.add(digest)
        links.append(link)

    # rmdown 链接里的 hash → 取**后 40 位**当 btih
    # （实测 ref 是 43 位 = 3 位前缀 + 40 位 btih，见 _RMDOWN_HASH_RE 注释）
    for m in _RMDOWN_HASH_RE.finditer(fragment or ""):
        raw = m.group(1)
        digest = raw[-40:].upper()
        if len(digest) < 40 or digest in seen:
            continue
        seen.add(digest)
        links.append(f"magnet:?xt=urn:btih:{digest}")
    return links


# ---------------------------------------------------------------------------
# 首页 → 板块列表
# ---------------------------------------------------------------------------

_BOARD_ROW_RE = re.compile(r'<tr class="tr3 f_one">(.*?)</tr>', re.S)


def parse_homepage_groups(html: str, base_url: str) -> List[Dict[str, Any]]:
    """解析首页的**栏目分组**结构（PHPWind 的 cateid）。

    站点首页把板块按栏目分组展示，实测结构：
        <div class="t"><table>...
          <tr><th class="h"><h2><a href="index.php?cateid=1" class="cfont">BT電影下載</a></h2></th></tr>
          <tbody id="cate_1">
            <tr class="tr3 f_one"> ... <a href="thread0806.php?fid=2&...">亞洲無碼原創區</a> ...
    返回 [{cate_id, name, boards: [{fid, name}]}]，供前端按原版分组折叠展示。
    """
    groups: List[Dict[str, Any]] = []
    # 1) 先找所有分组标题：<a href="index.php?cateid=N" class="cfont">名字</a>
    cate_titles: Dict[int, str] = {}
    for m in re.finditer(
        r'<a[^>]*href="[^"]*index\.php\?cateid=(\d+)[^"]*"[^>]*>(.*?)</a>', html or "", re.S
    ):
        cid = int(m.group(1))
        name = strip_tags(m.group(2)).strip()
        if name and cid not in cate_titles:
            cate_titles[cid] = name
    # 2) 再按 <tbody id="cate_N"> 找每个分组下的板块
    for tb in re.finditer(
        r'<tbody id="cate_(\d+)"[^>]*>(.*?)</tbody>', html or "", re.S
    ):
        cid = int(tb.group(1))
        body = tb.group(2)
        boards: List[Dict[str, Any]] = []
        seen: set = set()
        for row in re.findall(r'<tr class="tr3 f_one".*?</tr>', body, re.S):
            fid_m = re.search(r"thread0806\.php\?fid=(\d+)", row)
            if not fid_m:
                continue
            fid = int(fid_m.group(1))
            if fid in seen:
                continue
            # 板块名：行内非纯数字、且不是 search=today 的链接文本
            name = ""
            for a_m in re.finditer(r"<a[^>]*>(.*?)</a>", row, re.S):
                t = strip_tags(a_m.group(1)).strip()
                if t and not t.isdigit():
                    name = t
                    break
            seen.add(fid)
            boards.append({"fid": fid, "name": name})
        groups.append({
            "cate_id": cid,
            "name": cate_titles.get(cid, f"分组 {cid}"),
            "boards": boards,
        })
    return groups


def parse_boards(html: str, base_url: str) -> List[Board]:
    """解析首页的板块列表。"""
    boards: List[Board] = []
    for row in _BOARD_ROW_RE.findall(html or ""):
        cells = split_cells(row)
        if len(cells) < 4:
            continue
        fid_m = re.search(r"thread0806\.php\?fid=(\d+)", row)
        if not fid_m:
            continue
        fid = int(fid_m.group(1))
        name_m = re.search(r"<h2><a[^>]*>(.*?)</a></h2>", row, re.S)
        name = strip_tags(name_m.group(1)) if name_m else ""
        desc_m = re.search(r'<span class="smalltxt[^"]*">(.*?)</span>', row, re.S)
        desc = strip_tags(desc_m.group(1)) if desc_m else ""
        today_m = re.search(r"今日：(\d+)", row)
        counts = re.findall(r'<td class="tac"><span class="f12">(\d+)</span>', row)
        last_ts = re.search(r'data-timestamp="(\d+)"', row)
        last_title_m = re.search(r'<a href="(htm_data/[^"]+)"[^>]*>(.*?)</a>', row, re.S)
        last_author = ""
        if last_title_m:
            # 作者昵称在"最后发表"链接之后（前面还有主题数/文章数的 f12）
            tail = row[last_title_m.end():]
            author_m = re.search(r'<span class="f12">(.*?)</span>', tail, re.S)
            if author_m:
                last_author = strip_tags(author_m.group(1))
        boards.append(
            Board(
                fid=fid,
                name=name,
                description=desc,
                url=normalize_url(f"thread0806.php?fid={fid}", base_url),
                thread_count=int(counts[0]) if len(counts) > 0 else 0,
                post_count=int(counts[1]) if len(counts) > 1 else 0,
                today_count=int(today_m.group(1)) if today_m else 0,
                last_post_ts=int(last_ts.group(1)) if last_ts else 0,
                last_post_title=strip_tags(last_title_m.group(2)) if last_title_m else "",
                last_post_author=last_author,
            )
        )
    return boards


# ---------------------------------------------------------------------------
# 板块列表页 → 帖子列表
# ---------------------------------------------------------------------------

_THREAD_ROW_RE = re.compile(r'<tr class="tr3 t_one tac">(.*?)</tr>', re.S)


def parse_board_threads(
    html: str,
    base_url: str,
    board: Optional[Board] = None,
) -> List[ThreadItem]:
    """解析板块页里的帖子列表。"""
    items: List[ThreadItem] = []
    for row in _THREAD_ROW_RE.findall(html or ""):
        title_m = re.search(r'<h3><a href="([^"]+)"[^>]*>(.*?)</a></h3>', row, re.S)
        if not title_m:
            continue
        href, raw_title = title_m.group(1), title_m.group(2)
        tid_m = re.search(r'id="?t?(\d+)"?', title_m.group(0))
        if not tid_m:
            # 退而求其次：从 /htm_data/YY/DD/TID.html 里取 tid
            tid_m = re.search(r"/(\d+)\.html", href)
        if not tid_m:
            continue
        tid = int(tid_m.group(1))

        cells = split_cells(row)
        author = ""
        publish_ts = 0
        publish_text = ""
        like_count = 0
        reply_count = 0
        download_count = 0
        last_post_ts = 0

        # 列数随板块而变（有的板块没有「下载」列）：按内容定位，不写死下标。
        #   [0] 赞 | 文章(含 h3) | 作者(含 class="bl") | 回复 | [下载] | 最後發表(最后一格)
        idx_title = next((i for i, c in enumerate(cells) if "<h3" in c), -1)
        idx_author = next((i for i, c in enumerate(cells) if 'class="bl"' in c), -1)
        idx_last = len(cells) - 1
        if idx_title >= 0:
            like_count = parse_int(cells[0])
        if idx_author >= 0:
            author_m = re.search(r'class="bl">(.*?)</a>', cells[idx_author], re.S)
            author = strip_tags(author_m.group(1)) if author_m else ""
            pub_m = re.search(r'data-timestamp="(\d+)', cells[idx_author])
            if pub_m:
                publish_ts = int(pub_m.group(1))
            pub_txt_m = re.search(r'data-timestamp="\d+"[^>]*>(.*?)</span>', cells[idx_author], re.S)
            if pub_txt_m:
                publish_text = strip_tags(pub_txt_m.group(1))
            # 作者格之后的第一格是「回复」，再往后（若存在）是「下载」
            after_author = idx_author + 1
            if after_author < len(cells):
                reply_count = parse_int(cells[after_author])
                if after_author + 1 < len(cells):
                    download_count = parse_int(cells[after_author + 1])
        if idx_last >= 0:
            last_m = re.search(r'data-timestamp="(\d+)', cells[idx_last])
            if last_m:
                last_post_ts = int(last_m.group(1))

        items.append(
            ThreadItem(
                tid=tid,
                title=strip_tags(raw_title),
                url=normalize_url(href, base_url),
                board_fid=board.fid if board else 0,
                board_name=board.name if board else "",
                author=author,
                publish_ts=publish_ts,
                publish_time_text=publish_text,
                last_post_ts=last_post_ts,
                like_count=like_count,
                recommend_count=0,
                reply_count=reply_count,
                download_count=download_count,
                is_digest=bool(re.search(r"digest|精華|精华", row)),
            )
        )
    return items


def parse_board_page_number(html: str, current_page: int) -> int:
    """从板块页的分页链接里推断总页数。"""
    pages = [int(p) for p in re.findall(r"thread0806\.php\?fid=\d+&(?:amp;)?search=&(?:amp;)?page=(\d+)", html or "")]
    return max(pages) if pages else current_page


# ---------------------------------------------------------------------------
# 帖子详情页 → 帖子 + 楼层
# ---------------------------------------------------------------------------

#: 楼层锚点。两种写法都要认：
#:   原始 HTTP 响应：<a name=#tpc> / <a name=#114979498>
#:   浏览器渲染后：  <a name="#tpc"> / <a name="#114979498">
#:     （浏览器会把属性值规范化成带引号的形式，`#` 留在引号里）
_ANCHOR_RE = re.compile(
    r'<a\s+name\s*=\s*(?:"#([\w]+)"|\'#([\w]+)\'|#([\w]+))\s*>', re.I
)
_CONTENT_RE = re.compile(r'<div class="tpc_content[^"]*" id="cont([\w]+)">', re.I)
_LIKE_RE = re.compile(r"赞\s*\(\s*(\d+)\s*\)")
_RECOMMEND_PATTERNS = (
    re.compile(r"推薦\s*[（(]\s*(\d+)\s*[)）]"),
    re.compile(r"推荐\s*[（(]\s*(\d+)\s*[)）]"),
    re.compile(r"recommend[^\d]{0,10}(\d+)", re.I),
)


def parse_recommend_count(fragment: str) -> int:
    """推荐数：站点只在「推薦」动作上体现，模板未公开计数器时返回 0。

    列表页第一列是「赞」，不是推荐数；详情页只有 sendemail.php?action=tofriend
    的推荐链接，没有计数。这里仍然按多种可能的写法尝试解析，解析不到就是 0，
    由调用方写日志说明，避免把「没解析到」伪装成「确实是 0」。
    """
    for pattern in _RECOMMEND_PATTERNS:
        m = pattern.search(fragment or "")
        if m:
            try:
                return int(m.group(1))
            except (TypeError, ValueError):
                continue
    return 0


def _clean_body_text(content_html: str) -> str:
    """正文 HTML → 纯文本；只有分隔符（提示条删完剩的 "|"）时返回空串。"""
    text = strip_gate_text(strip_tags(strip_video_fallback(content_html)))
    if not text.strip("|·-—,，、;；:： \t\n"):
        return ""
    return text


def _parse_post_block(pid: str, block: str, base_url: str) -> Optional[PostItem]:
    """解析单个楼层块。"""
    content_m = _CONTENT_RE.search(block)
    if not content_m:
        return None
    content_html, _ = _match_div(block, content_m.end())

    # 楼层锚点 pid：原始响应里带 `#` 前缀，浏览器渲染后不带。
    # 判定主楼前统一剥掉前缀，否则 is_topic 永远为 False（主楼会被当成评论）。
    pid_key = pid.lstrip("#")
    is_topic = pid_key.lower() == "tpc"
    floor = 0
    floor_m = re.search(r"#(\d+)\s*[樓楼]", block)
    if floor_m:
        floor = int(floor_m.group(1))

    author = ""
    author_m = re.search(r"<th[^>]*>\s*<b>(.*?)</b>", block, re.S)
    if author_m:
        author = strip_tags(author_m.group(1))

    like_m = _LIKE_RE.search(block)
    like_count = int(like_m.group(1)) if like_m else 0

    ts_m = re.search(r'data-timestamp="(\d+)"', block)
    publish_ts = int(ts_m.group(1)) if ts_m else 0
    text_m = re.search(r'data-timestamp="\d+"[^>]*>(.*?)</span>', block, re.S)
    publish_text = strip_tags(text_m.group(1)) if text_m else ""

    return PostItem(
        pid=pid_key,
        floor=floor,
        author=author,
        # 纯文本里去掉 <video> 整段：站点在标签内写的兜底文案
        # 「您的浏览器不支持 video 标签」不是正文，留着会出现在详情页。
        content_text=_clean_body_text(content_html),
        content_html=content_html.strip(),
        like_count=like_count,
        publish_ts=publish_ts,
        publish_time_text=publish_text,
        is_topic=is_topic,
        image_urls=extract_images(content_html, base_url),
        video_urls=extract_videos(content_html, base_url),
        magnet_links=extract_magnets(content_html),
    )


def parse_thread_page(html: str, base_url: str, tid: int = 0) -> ThreadDetail:
    """解析帖子详情页，返回帖子 + 全部楼层。"""
    detail = ThreadDetail(tid=tid, source_url=base_url)

    title_m = re.search(r"<h4 class=\"f16\">(.*?)</h4>", html or "", re.S)
    if title_m:
        detail.title = strip_tags(title_m.group(1))
    if not detail.title:
        topic_m = re.search(r"<b>本頁主題:</b>(.*?)</td>", html or "", re.S)
        if topic_m:
            detail.title = strip_tags(topic_m.group(1))
    if not detail.title:
        page_m = re.search(r"<title>(.*?)</title>", html or "", re.S)
        if page_m:
            detail.title = strip_tags(page_m.group(1)).split(" - ")[0].strip()

    board_m = re.search(r"thread0806\.php\?fid=(\d+)", html or "")
    if board_m:
        detail.board_fid = int(board_m.group(1))
    # 详情页板块名在面包屑里：`<a href="../../../thread0806.php?fid=16">達蓋爾的旗幟</a>`
    # （真实页面没有 class="cfont"，所以这里按 fid 链接的锚文本取）
    board_name_m = re.search(
        r'thread0806\.php\?fid=\d+"[^>]*>(.*?)</a>', html or "", re.S
    )
    if board_name_m:
        detail.board_name = strip_tags(board_name_m.group(1))
    if not detail.board_name:
        board_name_m = re.search(r'class="cfont">(.*?)</a>', html or "", re.S)
        if board_name_m:
            detail.board_name = strip_tags(board_name_m.group(1))

    # 按楼层锚点切块：<a name=#pid> 后面就是该楼层的表格。
    # 用 finditer 而不是 split：锚点正则有三个捕获组（对应三种写法），
    # split 会把捕获组也塞进结果里，位置不好算。
    matches = list(_ANCHOR_RE.finditer(html or ""))
    for idx, m in enumerate(matches):
        pid = m.group(1) or m.group(2) or m.group(3) or ""
        if not pid:
            continue
        end = matches[idx + 1].start() if idx + 1 < len(matches) else len(html or "")
        block = html[m.end():end]
        post = _parse_post_block(pid, block, base_url)
        if not post:
            continue
        detail.posts.append(post)
        if post.is_topic:
            detail.author = post.author
            detail.publish_ts = post.publish_ts
            detail.publish_time_text = post.publish_time_text
            detail.like_count = post.like_count
        detail.recommend_count = max(detail.recommend_count, parse_recommend_count(block))

    # 静态页里没有「N 楼」字样（楼层号是图片/JS 渲染的），楼层号按出现顺序推导：
    # 主楼为 0，第 N 个回复为 N。翻页时用已抓楼层数继续往后排。
    reply_no = 0
    for post in detail.posts:
        if post.is_topic:
            post.floor = 0
        else:
            reply_no += 1
            post.floor = reply_no

    if not detail.publish_ts:
        ts_m = re.search(r'data-timestamp="(\d+)"', html or "")
        if ts_m:
            detail.publish_ts = int(ts_m.group(1))
    return detail


def parse_thread_page_count(html: str, base_url: str, tid: int) -> int:
    """从详情页的分页链接里推断该帖共有多少页评论。"""
    pages = [int(p) for p in re.findall(rf"read\.php\?tid={tid}&(?:amp;)?page=(\d+)", html or "")]
    if not pages:
        pages = [int(p) for p in re.findall(rf"read\.php\?tid={tid}[^\"'>]*&(?:amp;)?page=(\d+)", html or "")]
    return max(pages) if pages else 1


def is_age_gate(html: str) -> bool:
    """判断拿到的页面是不是年龄门禁页（源站返回 nginx 欢迎页 + main.js）。"""
    if not html:
        return True
    if "Welcome to nginx!" in html or "/main.js" in html and "Welcome to nginx" in html:
        return True
    if "<title>Welcome to nginx!</title>" in html:
        return True
    return False


def is_login_page(html: str) -> bool:
    """判断是不是登录页（需要登录的板块抓详情会跳这里）。"""
    if not html:
        return False
    return bool(re.search(r'login\.php', html)) and bool(re.search(r'name="pwuser"|name="pwpwd"', html))


#: 游客翻页触顶时站点返回的提示（PHPWind 的「論壇提示」页）。
#: 实测文案：「您沒有登錄或者您沒有權限訪問此頁面…您還沒有登錄或註冊，
#! 暫時不能使用此功能!! 您還不是論壇會員,請先登錄論壇」
_LOGIN_WALL_MARKERS = (
    "您沒有登錄或者您沒有權限訪問此頁面",
    "您還沒有登錄或註冊",
    "您還不是論壇會員",
    "論壇提示",
)


def is_login_wall(html: str) -> bool:
    """判断是不是「游客权限不足」的提示页。

    **与真正的末页必须区分开**：
      * 真末页：列表解析出 0 条 —— 该板块确实翻到底了；
      * 权限墙：游客只能翻前 100 页，第 101 页起返回「您沒有登錄…請先登錄論壇」，
        页面里一条帖子都没有，但站点后面还有几十上百页。

    两者 HTML 都不含帖子行（解析结果都是 0），如果不区分，
    就会把「游客只能看 100 页」误报成「该板块已抓完」——
    2026-12-02 实测踩过：fid=2 有 189,675 个主题，101 页返回权限墙，
    却被记成 list_complete（看起来抓完了，实际只拿到 5.3%）。
    """
    if not html:
        return False
    if not any(m in html for m in _LOGIN_WALL_MARKERS):
        return False
    # 确认页面里确实没有帖子行（是提示页而不是正常列表页）
    return not re.search(r'class="tr3 t_one tac"', html)


#: 站点风控/限流时的拦截页特征。
#: 2026-12-02 实测：连续翻页太快后，站点对所有板块页一律返回
#: `<title>403 Forbidden</title>`（含 fid=22/21/10 等，与是否游客无关）。
#: 半小时左右自动恢复 —— 说明是**临时限流**，不是永久封禁。
FORBIDDEN_MARKERS = (
    "<title>403 Forbidden</title>",
    "403 Forbidden",
    "<title>404 Not Found</title>",
)


def is_forbidden(html: str) -> bool:
    """判断是不是被站点限流/拦截（403/404 拦截页）。

    **必须与「末页」「权限墙」区分开**：这三种情况解析结果都是 0 条帖子，
    但处置完全不同：
      * 末页   → 标记完成，结束该板块；
      * 权限墙 → 标记完成（游客能看的部分已到底）；
      * 403    → **不能标记完成**！站点只是暂时限流，等会儿重试还能拿到。
    把 403 当成末页 → 该板块被永久跳过 → 数据静默缺失
    （2026-12-02 实测：fid=22 只抓到 199 条就"翻完"了，
      fid=21 停在 70 页，后面 5 个板块 0 条目，全是这个原因）。
    """
    if not html:
        return False
    head = html[:3000]
    return any(m in head for m in FORBIDDEN_MARKERS)


# ---------------------------------------------------------------------------
# 正文分块：文本 / 图片 / 视频按**原顺序**切分
# ---------------------------------------------------------------------------

#: 正文里需要单独成块的媒体标签（视频在前，避免 <video> 被 <img> 规则漏掉）
_MEDIA_TOKEN_RE = re.compile(r"<video\b[^>]*>|<iframe\b[^>]*>|<img\b[^>]*>", re.I)
#: iframe 的 src 常是 about:blank（懒加载占位），真实地址在 data-src
_VIDEO_URL_RE = re.compile(r"\.%s(?:\s*[?#]|$)" % _VIDEO_EXT, re.I)
#: `<video ...>兜底文案</video>` 整段（抽纯文本时要整段丢掉）
_VIDEO_BLOCK_RE = re.compile(r"<video\b[^>]*>.*?</video\s*>", re.I | re.S)

#: 站点自带的「外部内容需同意加载」提示条（锚点内含关键字即整段丢弃）。
#: 它只是"点一下把 iframe 的 src 换上去"的交互壳，既不是正文，也不该出现在
#: 详情页；真正的媒体由 iframe / onclick 里的直链单独解析成块。
_SITE_CHROME_ANCHOR_RE = re.compile(
    r"<a\b[^>]*>(?:(?!</a>)[\s\S])*?(?:以下內容被隱藏|點擊這里打開新視窗)"
    r"(?:(?!</a>)[\s\S])*?</a>", re.I)


#: 站点偶尔吐出**残缺的**锚点（onclick 引号没闭合，`>` 在属性中间就结束了），
#: 上面的整段锚点正则匹配不到，只能再按纯文本兜一刀。范围卡死到 120 字并要求
#: 结尾的「同意加載)」，避免误伤正文。
_GATE_TEXT_RE = re.compile(
    r"(?:以下內容被隱藏|點擊這里打開新視窗)\s*[:：]?\s*"
    r"\(?[^()（）]{0,120}?同意加載[^()（）]{0,20}?[)）]", re.I)


def strip_site_chrome(fragment: str) -> str:
    """去掉「以下內容被隱藏 / 點擊這里打開新視窗」这类站点提示条。"""
    return _SITE_CHROME_ANCHOR_RE.sub("", fragment or "")


def strip_gate_text(text: str) -> str:
    """纯文本层面的兜底：清掉残缺锚点残留的提示语。"""
    return _GATE_TEXT_RE.sub("", text or "")


def strip_video_fallback(fragment: str, placeholder: str = "") -> str:
    """把 `<video>` 整段替换成占位符（默认直接去掉）。

    只在**抽纯文本**时用：正文 HTML 要保留视频标签给前端渲染播放器，
    但纯文本里那句兜底文案不是帖子内容，留着就会在详情页正文里出现
    「您的浏览器不支持 video 标签」——正是用户反馈的那个现象。

    `placeholder` 非空时用它顶替视频位置（如 `[视频]`），
    让纯文本视图仍能看出「这里原本有一段视频」。
    """
    return _VIDEO_BLOCK_RE.sub(placeholder or "\n", strip_site_chrome(fragment))


def video_key(url: str) -> str:
    """视频地址归一键：去掉 `#fragment`（`#iframeload` 是站点客户端标记）。"""
    return (url or "").split("#", 1)[0]


def split_blocks(fragment: str, base_url: str = "",
                 drop_videos: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """把正文 HTML 切成有序块：`text` / `images` / `video` / `external`。

    为什么在后端切：详情页要「视频在原位置显示」，而前端直接渲染站点
    HTML 既有 XSS 风险、又会把整段样式带进来。后端切块后前端只渲染
    受控的三种块，顺序与原文一致。

    * 连续多张图片合并成一个 `images` 块（前端按网格渲染，与小红书一致）；
    * `images` 块里的 `indexes` 是该图在**全文图片顺序**里的下标，
      前端用它打开大图弹窗时能定位到正确的那一张（与 image_urls 对齐）；
    * `external` 块：iframe 指向**第三方播放页**（拿不到直链）时给出可点链接，
      替代站点那句「以下內容被隱藏:xxx（同意加載）」的裸文本。

    `drop_videos`：已判定不可访问的视频地址集合（`raw_json.video_dead`）。
    命中的视频块直接不输出 —— 这样"备份列表里删掉"和"帖子里还显示"不会打架。
    """
    drop = {video_key(u) for u in (drop_videos or []) if u}
    blocks: List[Dict[str, Any]] = []
    seen_images: Dict[str, int] = {}
    image_seq = 0
    cursor = 0
    # 先去掉「以下內容被隱藏 / 點擊這里打開新視窗」提示条：它们是交互壳，
    # 真正的媒体由后面的 iframe / onclick 解析成块。
    fragment = strip_site_chrome(fragment or "")

    def _flush_text(raw: str) -> None:
        text = strip_gate_text(strip_tags(strip_video_fallback(raw))).strip()
        if not text:
            return
        # 提示条被删掉后会剩下 "|" / "·" 这类分隔符，单独成段没有意义
        if not text.strip("|·-—,，、;；:： \t\n"):
            return
        if blocks and blocks[-1]["type"] == "text":
            blocks[-1]["text"] += "\n" + text
        else:
            blocks.append({"type": "text", "text": text})

    for m in _MEDIA_TOKEN_RE.finditer(fragment):
        _flush_text(fragment[cursor:m.start()])
        cursor = m.end()
        tag = m.group(0)
        attrs = _img_attrs(tag)
        if tag[:6].lower() == "<video":
            raw = (attrs.get("src") or attrs.get("data-src")
                   or attrs.get("data-original") or "").strip()
            if raw:
                url = normalize_url(raw, base_url) if base_url else raw
                if video_key(url) not in drop:
                    blocks.append({"type": "video", "url": url})
            # 跳过整个 <video>…</video>：标签内的「您的浏览器不支持 video 标签」
            # 是兜底文案，若只跳过开标签，它会作为后续文本被 flush 出来。
            close = fragment.lower().find("</video", m.end())
            if close != -1:
                end = fragment.find(">", close)
                cursor = end + 1 if end != -1 else close + 7
            continue
        if tag[:7].lower() == "<iframe":
            # 懒加载写法：src 是 about:blank，真实地址在 data-src
            raw = (attrs.get("data-src") or attrs.get("src") or "").strip()
            if not raw or raw.lower().startswith("about:"):
                continue
            url = normalize_url(raw, base_url) if base_url else raw
            if not url:
                continue
            if _VIDEO_URL_RE.search(url):
                if video_key(url) not in drop:
                    blocks.append({"type": "video", "url": url})
            else:
                # 第三方播放页：拿不到直链，给个可点入口，别把裸文本丢给用户
                host = urlsplit(url).hostname or url
                blocks.append({"type": "external", "url": url, "host": host})
            continue

        raw = (attrs.get("ess-data") or attrs.get("src")
               or attrs.get("data-src") or "").strip()
        if not raw or any(k in raw.lower() for k in _CHROME_URL_MARKERS):
            continue
        url = normalize_url(raw, base_url) if base_url else raw
        if not url:
            continue
        if url in seen_images:
            continue
        idx = image_seq
        seen_images[url] = idx
        image_seq += 1
        if blocks and blocks[-1]["type"] == "images":
            blocks[-1]["urls"].append(url)
            blocks[-1]["indexes"].append(idx)
        else:
            blocks.append({"type": "images", "urls": [url], "indexes": [idx]})

    _flush_text(fragment[cursor:])
    return blocks


def reconcile_blocks(blocks: List[Dict[str, Any]], video_urls: Iterable[str],
                     dead: Optional[Iterable[str]] = None) -> List[Dict[str, Any]]:
    """让正文的视频块与 `video_urls` **严格对齐**。

    两个方向都要管：
      * 链接有、正文没标签（直链只写在 onclick 里）→ 补一个块；
      * 正文还留着、但链接已被巡检删掉（`dead` 非空即"巡检过"）→ 去掉该块。
    这样「视频备份列表」和「帖子正文」不会一边有一边没有。
    """
    out = list(blocks or [])
    dead_keys = {video_key(u) for u in (dead or []) if u}
    keep = {video_key(u) for u in (video_urls or []) if u}
    if dead_keys:
        out = [b for b in out
               if b.get("type") != "video" or video_key(b["url"]) in keep]
    shown = {video_key(b["url"]) for b in out if b.get("type") == "video"}
    for url in (video_urls or []):
        if url and video_key(url) not in shown:
            out.append({"type": "video", "url": url})
            shown.add(video_key(url))
    return out
