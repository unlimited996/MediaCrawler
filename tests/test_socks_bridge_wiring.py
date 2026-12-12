# -*- coding: utf-8 -*-
"""方案 A（SOCKS→HTTP 桥）的接线测试。

两层：
  1. **编排层**：`docker-compose.split.yml` / `deploy/synology/docker-compose.yml`
     必须带 `socks2http` sidecar，且 library 的 `FETCH_PROXY_HTTP` 默认指向它
     —— 防止有人删掉 sidecar 或改回空值，导致 ffmpeg 又退回直连；
  2. **调用层**：`_transcode_hls_url()` 必须把 `-http_proxy` 和 `http_proxy`
     环境变量真的传给 ffmpeg（否则桥建好了也没人用）。
"""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest
import yaml

from tools import fetch_proxy

COMPOSE_FILES = ("docker-compose.split.yml",
                 "deploy/synology/docker-compose.yml")
ROOT = Path(__file__).resolve().parents[1]


# ---------------------------------------------------------------------------
# 编排层
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("rel", COMPOSE_FILES)
def test_compose_has_socks2http_sidecar(rel):
    data = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
    svc = data["services"].get("socks2http")
    assert svc is not None, f"{rel} 缺少 socks2http sidecar"
    cmd = svc["command"]
    assert any("tools.socks2http" in str(x) for x in cmd), cmd
    assert "8118" in " ".join(str(x) for x in cmd), cmd
    # 上游必须与主服务同一个变量，避免两处配置漂移
    assert "FETCH_PROXY" in svc["environment"]


@pytest.mark.parametrize("rel", COMPOSE_FILES)
def test_library_points_ffmpeg_proxy_to_sidecar(rel):
    data = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
    env = data["services"]["library"]["environment"]
    value = env.get("FETCH_PROXY_HTTP")
    assert value is not None, f"{rel} 的 library 没配 FETCH_PROXY_HTTP"
    assert "socks2http" in value and "8118" in value, value


@pytest.mark.parametrize("rel", COMPOSE_FILES)
def test_sidecar_not_exposed_on_host(rel):
    """桥只应监听 compose 内网，不能映射到宿主机端口。"""
    data = yaml.safe_load((ROOT / rel).read_text(encoding="utf-8"))
    assert "ports" not in data["services"]["socks2http"]


# ---------------------------------------------------------------------------
# 调用层：ffmpeg 真的拿到了 HTTP 代理
# ---------------------------------------------------------------------------

def _fake_proc(out_path: Path):
    class _Proc:
        returncode = 0

        async def communicate(self):
            out_path.write_bytes(b"x" * 2048)
            return b"", b""

    return _Proc()


def _patch_exec(monkeypatch, captured: dict, out_path: Path):
    async def fake_exec(*args, **kwargs):
        captured["args"] = [str(a) for a in args]
        captured["env"] = kwargs.get("env")
        return _fake_proc(out_path)

    monkeypatch.setattr(asyncio, "create_subprocess_exec", fake_exec)


def test_hls_transcode_uses_bridge_proxy(monkeypatch, tmp_path):
    import media_downloader.ffmpeg as ffmpeg_mod

    monkeypatch.setattr(ffmpeg_mod, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.setenv("FETCH_PROXY_HTTP", "http://socks2http:8118")

    captured: dict = {}
    out = tmp_path / "out.mp4"
    _patch_exec(monkeypatch, captured, out)

    from tools import video_store

    info = asyncio.run(video_store._transcode_hls_url(
        "https://cdn.example/a.m3u8", out, proxy="socks5://192.168.10.38:11111"))

    assert out.exists() and info["size"] == 2048
    assert "-http_proxy" in captured["args"]
    assert "http://socks2http:8118" in captured["args"]
    env = captured["env"] or {}
    assert env.get("http_proxy") == "http://socks2http:8118"
    assert env.get("https_proxy") == "http://socks2http:8118"


def test_hls_transcode_falls_back_to_direct_without_http_entry(monkeypatch, tmp_path):
    """没配 FETCH_PROXY_HTTP 时不能把 socks 地址硬塞给 ffmpeg（会白等超时）。"""
    import media_downloader.ffmpeg as ffmpeg_mod

    monkeypatch.setattr(ffmpeg_mod, "ffmpeg_path", lambda: "/usr/bin/ffmpeg")
    monkeypatch.delenv("FETCH_PROXY_HTTP", raising=False)

    captured: dict = {}
    out = tmp_path / "out2.mp4"
    _patch_exec(monkeypatch, captured, out)

    from tools import video_store

    asyncio.run(video_store._transcode_hls_url(
        "https://cdn.example/b.m3u8", out, proxy="socks5://192.168.10.38:11111"))

    assert "-http_proxy" not in captured["args"]
    assert captured["env"] is None


def test_ffmpeg_proxy_accepts_compose_default(monkeypatch):
    """compose 注入的默认值能原样传给 ffmpeg。"""
    monkeypatch.setenv("FETCH_PROXY_HTTP", "http://socks2http:8118")
    assert fetch_proxy.ffmpeg_proxy("socks5://192.168.10.38:11111") == \
        "http://socks2http:8118"
