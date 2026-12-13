"""链路判定(直连 / peer relay / DERP)、访问者标识、tailscale peer 解析。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import json
import subprocess
import threading
import time

def _who(handler):
    """日志里想看到"谁连的": 客户端 IP + 截断的 User-Agent。

    只记 IP 的话, 同一台手机上分不出是哪个浏览器/是不是微信内置; 整串 UA 又太长,
    把日志刷得没法看 —— 所以头 44 个字符 + 省略号。
    """
    try:
        ip = handler.client_address[0]
    except (AttributeError, IndexError):
        ip = "?"
    ua = (handler.headers.get("User-Agent") or "").strip() if hasattr(handler, "headers") else ""
    if len(ua) > 46:
        ua = ua[:44] + "..."
    return "%s%s" % (ip, (" · " + ua) if ua else "")

def _client_ip(handler):
    """tailscale serve 会把请求代理到 127.0.0.1, 真实来源在 X-Forwarded-For。"""
    try:
        xff = (handler.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
    except Exception:
        xff = ""
    if xff:
        return xff
    try:
        return handler.client_address[0]
    except (AttributeError, IndexError):
        return "?"

_PATH_PEERS = {"at": 0.0, "data": None, "self": set()}

def _ts_peers():
    """缓存 5 秒的 tailscale 对端表, 避免每请求都 fork 一次。"""
    now = time.time()
    if _PATH_PEERS["data"] is not None and now - _PATH_PEERS["at"] < 5:
        return _PATH_PEERS["data"]
    peers = {}
    self_ips = set()
    try:
        r = subprocess.run(["tailscale", "status", "--json"], capture_output=True,
                           text=True, timeout=4)
        data = json.loads(r.stdout or "{}")
        for p in (data.get("Peer") or {}).values():
            for a in (p.get("TailscaleIPs") or []):
                peers[a.split("/")[0]] = p
        for a in ((data.get("Self") or {}).get("TailscaleIPs") or []):
            self_ips.add(a.split("/")[0])
    except Exception:
        pass
    _PATH_PEERS.update({"at": now, "data": peers, "self": self_ips})
    return peers

def _peer_path(p):
    if p.get("CurAddr"):
        return "direct"
    if p.get("PeerRelay"):
        return "peer-relay"
    if p.get("Relay"):
        return "derp"
    return "unknown"

def link_path_info(handler):
    """当前连接走直连 / peer relay / DERP —— 前端据此选默认档位和播放缓冲。"""
    host = _client_ip(handler)
    out = {"ok": True, "path": "local", "peer": "", "ip": host}
    if not (host.startswith("100.") or host.startswith("fd7a:")):
        return out
    p = _ts_peers().get(host)
    if not p:
        out["path"] = "local" if host in (_PATH_PEERS.get("self") or set()) else "unknown"
        return out
    out["peer"] = p.get("HostName") or ""
    out["path"] = _peer_path(p)
    if out["path"] == "derp":
        # 空闲一会儿 peer relay 会退回 DERP; 先 ping 一次把它唤起来再判定,
        # 否则每次打开页面都会被误判成 DERP 并用最低档位。
        try:
            subprocess.run(["tailscale", "ping", "--c", "1", host],
                           capture_output=True, timeout=3)
        except Exception:
            pass
        _PATH_PEERS["at"] = 0.0
        out["path"] = _peer_path(_ts_peers().get(host) or p)
    return out

_tailscale_path_cache = {"at": 0.0, "value": None, "refreshing": False}


# ---- tailscale 路径判定(30s 缓存) ----

_TAILSCALE_PATH_TTL = 30.0

_tailscale_path_lock = threading.Lock()

def _tailscale_path_summary():
    """Return cached path immediately and schedule at most one stale refresh."""
    with _tailscale_path_lock:
        now = time.monotonic()
        cached = _tailscale_path_cache["value"]
        fresh = (cached is not None and
                 now - _tailscale_path_cache["at"] < _TAILSCALE_PATH_TTL)
        if not fresh and not _tailscale_path_cache["refreshing"]:
            _tailscale_path_cache["refreshing"] = True
            worker = threading.Thread(target=_refresh_tailscale_path,
                                      name="tailscale-path-refresh", daemon=True)
            try:
                worker.start()
            except RuntimeError:
                _tailscale_path_cache["refreshing"] = False
        if cached is not None:
            return cached
        return {"state": "unknown", "peers": [],
                "scope": "tailnet active peers; not a confirmed route for this viewer"}


def _refresh_tailscale_path():
    """后台读取 tailnet 路径；网络指标请求不等待此子进程。"""
    try:
        result = subprocess.run(["tailscale", "status", "--json"],
                                capture_output=True, text=True, timeout=2)
        try:
            status = json.loads(result.stdout) if result.returncode == 0 else {}
        except (TypeError, ValueError):
            status = {}
        peers = status.get("Peer") if isinstance(status, dict) else None
        if not isinstance(peers, dict):
            summary = {"state": "unknown", "peers": []}
        else:
            active = []
            for peer in peers.values():
                if not isinstance(peer, dict) or not peer.get("Active"):
                    continue
                relay = str(peer.get("Relay") or "").strip()
                cur_addr = str(peer.get("CurAddr") or "").strip()
                # CurAddr means a direct endpoint is currently selected. Relay can
                # still name the peer's preferred DERP region, so check it second.
                route = ("direct" if cur_addr else
                         f"DERP relay ({relay})" if relay else
                         "active; route unavailable")
                active.append({
                    "device": str(peer.get("HostName") or "unknown device"),
                    "os": str(peer.get("OS") or "unknown"),
                    "path": route,
                })
            summary = {"state": "ok" if active else "no_active_peer",
                       "peers": active}
    except (OSError, subprocess.SubprocessError):
        summary = {"state": "unknown", "peers": []}
    summary["scope"] = "tailnet active peers; not a confirmed route for this viewer"
    with _tailscale_path_lock:
        _tailscale_path_cache.update(at=time.monotonic(), value=summary,
                                     refreshing=False)
