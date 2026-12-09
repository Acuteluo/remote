#!/usr/bin/env python3
"""MEOW WebRTC 网关模块 (go2rtc / WHEP 信令代理)。

职责单一:
  1. 探测本机 go2rtc 安装与运行状态 (默认仅听 127.0.0.1:1984, 不对外暴露管理口)。
  2. 提供标准 WHEP 信令代理 (POST /api/webrtc/whep):
     浏览器经已鉴权的 8390 端口交换 SDP Offer/Answer, 媒体流直走 UDP(SRTP + GCC + Opus),
     彻底消除 4G/5G 弱网下的 TCP 队头阻塞。
  3. 生成 go2rtc 配置文件 (由 scripts/setup_webrtc.sh 调用或按需使用)。
"""

import http.client
import os
import shutil
import socket
import urllib.parse

REPO_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
GO2RTC_HOST = "127.0.0.1"
GO2RTC_PORT = 1984
DEFAULT_STREAM = "meow_desktop"


def find_go2rtc():
    """查找 go2rtc 二进制路径(优先项目 bin/, 其次常见目录与 PATH)。"""
    candidates = [
        os.path.join(REPO_DIR, "bin", "go2rtc"),
        os.path.expanduser("~/.local/bin/go2rtc"),
        "/usr/local/bin/go2rtc",
        "/usr/bin/go2rtc",
    ]
    for p in candidates:
        if os.path.isfile(p) and os.access(p, os.X_OK):
            return p
    return shutil.which("go2rtc")


def is_running(host=GO2RTC_HOST, port=GO2RTC_PORT):
    """快速探测 go2rtc 本地 API 端口是否在听 (80ms 超时, 绝不阻塞)。"""
    try:
        with socket.create_connection((host, port), timeout=0.08):
            return True
    except OSError:
        return False


def webrtc_status():
    """返回 WebRTC 网关状态, 供 /api/stream/info 与前端自动选路使用。"""
    binary = find_go2rtc()
    running = is_running()
    return {
        "installed": bool(binary),
        "running": running,
        "binary": binary or "",
        "stream": DEFAULT_STREAM,
        "ready": running,
    }


def proxy_whep_offer(sdp_offer, stream=DEFAULT_STREAM,
                     host=GO2RTC_HOST, port=GO2RTC_PORT, timeout=6):
    """把浏览器的 SDP Offer 转发给本机 go2rtc WHEP 接口, 返回 (status_code, content_type, body_bytes)。"""
    if not sdp_offer:
        return 400, "text/plain; charset=utf-8", b"empty SDP offer"
    safe_stream = urllib.parse.quote(str(stream or DEFAULT_STREAM), safe="")
    path = f"/api/webrtc?src={safe_stream}"
    conn = http.client.HTTPConnection(host, port, timeout=timeout)
    try:
        conn.request(
            "POST", path,
            body=sdp_offer if isinstance(sdp_offer, bytes) else sdp_offer.encode("utf-8"),
            headers={"Content-Type": "application/sdp"},
        )
        resp = conn.getresponse()
        body = resp.read()
        ctype = resp.getheader("Content-Type") or "application/sdp"
        return resp.status, ctype, body
    except OSError as e:
        return 503, "text/plain; charset=utf-8", f"WebRTC gateway unavailable: {e}".encode("utf-8")
    finally:
        try:
            conn.close()
        except Exception:
            pass
