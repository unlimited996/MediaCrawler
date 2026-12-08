# -*- coding: utf-8 -*-
"""勾选条目的表格导出（CSV / JSON）。

为什么需要它：PDF 依赖浏览器内核，精简版 library 镜像不一定能渲染；此时
用户至少还能把勾选的数据导出成 CSV / JSON，而不是被一个 503 挡住。
两者共用 exporters/story_records.py 的同一份查询结果，不存在数据口径差异。
"""
from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from typing import Any, Dict, List, Optional

#: CSV 列（表头即中文，方便直接用 Excel 打开）
CSV_COLUMNS = [
    ("标题", "title"),
    ("平台", "platform"),
    ("作者", "author"),
    ("发布时间", "time"),
    ("点赞", "liked"),
    ("评论数", "comment"),
    ("收藏", "collected"),
    ("分享", "shared"),
    ("标签", "tags"),
    ("链接", "url"),
    ("正文", "body"),
    ("评论内容", "comments_text"),
]

#: 允许的导出格式
SUPPORTED_FORMATS = ("csv", "json")


def _comments_by_story(records: List[Dict[str, Any]]) -> Dict[Any, List[Dict[str, Any]]]:
    grouped: Dict[Any, List[Dict[str, Any]]] = {}
    for r in records:
        if r.get("kind") == "comment":
            grouped.setdefault(r.get("story_id"), []).append(r)
    return grouped


def _comment_line(c: Dict[str, Any]) -> str:
    """一条评论压成一行：作者：内容（赞 N）"""
    text = " ".join(str(c.get("text") or "").split())
    like = str(c.get("like") or "")
    suffix = f"（赞 {like}）" if like not in ("", "0") else ""
    return f"{c.get('author') or '匿名'}：{text}{suffix}"


async def export_stories_table(story_ids: List[int], out_path: Path,
                               fmt: str = "csv") -> Dict[str, Any]:
    """把勾选的 story 导出为 CSV / JSON，返回与 PDF 导出对齐的结果结构。"""
    from .story_records import collect_story_records

    fmt = (fmt or "csv").lower()
    if fmt not in SUPPORTED_FORMATS:
        raise ValueError(f"不支持的导出格式：{fmt}（仅支持 csv / json）")

    records, _titles = await collect_story_records(story_ids)
    stories = [r for r in records if r.get("kind") == "content"]
    if not stories:
        raise ValueError("勾选的数据不存在或已删除")

    grouped = _comments_by_story(records)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    if fmt == "json":
        payload = {
            "exported_at": datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
            "story_count": len(stories),
            "comment_count": sum(len(v) for v in grouped.values()),
            "stories": [
                {
                    "title": s.get("title"),
                    "platform": s.get("platform"),
                    "author": s.get("author"),
                    "publish_time": s.get("time"),
                    "like_count": s.get("liked"),
                    "comment_count": s.get("comment"),
                    "collect_count": s.get("collected"),
                    "share_count": s.get("shared"),
                    "tags": s.get("tags") or [],
                    "url": s.get("url"),
                    "content": s.get("body"),
                    "media_urls": s.get("images") or [],
                    "comments": [
                        {
                            "author": c.get("author"),
                            "content": c.get("text"),
                            "publish_time": c.get("time"),
                            "like_count": c.get("like"),
                            "is_reply": bool(c.get("is_sub")),
                        }
                        for c in grouped.get(s.get("story_id"), [])
                    ],
                }
                for s in stories
            ],
        }
        out_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2),
                            encoding="utf-8")
    else:
        # utf-8-sig：带 BOM，Excel 双击打开中文不乱码（用 pandas/utf-8 读会看到 \ufeff，
        # 但这是 CSV 导出的通行做法，且 utf-8-sig 解码器能正确吃掉 BOM）。
        with open(out_path, "w", encoding="utf-8-sig", newline="") as f:
            writer = csv.writer(f)
            writer.writerow([label for label, _ in CSV_COLUMNS])
            for s in stories:
                comments = grouped.get(s.get("story_id"), [])
                row = dict(s)
                row["tags"] = " / ".join(str(t) for t in (s.get("tags") or []))
                row["comments_text"] = "\n".join(_comment_line(c) for c in comments)
                writer.writerow([
                    "" if row.get(key) is None else row.get(key)
                    for _, key in CSV_COLUMNS
                ])

    size = out_path.stat().st_size if out_path.exists() else 0
    return {
        "file": str(out_path),
        "name": out_path.name,
        "format": fmt,
        "record_count": len(stories),
        "comment_count": sum(len(v) for v in grouped.values()),
        "size": size,
    }


def media_type_for(name: str) -> Optional[str]:
    """导出文件下载用的 MIME（导出下载接口只放行这几种）。"""
    return {
        ".pdf": "application/pdf",
        ".csv": "text/csv; charset=utf-8",
        ".json": "application/json; charset=utf-8",
    }.get(Path(name).suffix.lower())
