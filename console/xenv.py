"""显示/会话环境(X11、DBus)、屏幕尺寸、gnome 设置、ffmpeg 二进制选择。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import glob
import os
import re
import shutil
import subprocess
import threading
import time
from conf import BASE_DIR

_session_env = None

def session_env():
    """探测图形会话的 DISPLAY/XAUTHORITY 等, 供 wmctrl / xset / 终端使用。"""
    global _session_env
    # 启动时 X11 可能还没就绪。缺少 DISPLAY 的探测结果不能缓存，
    # 否则此后所有 /api/type 都会永久报 "Can't open display:"。
    if _session_env is not None and _session_env.get("DISPLAY"):
        return _session_env
    env = {}
    try:
        out = subprocess.run(["pgrep", "-x", "gnome-shell"], capture_output=True,
                             text=True, timeout=3).stdout.split()
        for pid in out[:1]:
            with open(f"/proc/{pid}/environ", "rb") as f:
                for kv in f.read().split(b"\0"):
                    k, _, v = kv.partition(b"=")
                    k = k.decode()
                    if k in ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS",
                             "XDG_RUNTIME_DIR", "WAYLAND_DISPLAY"):
                        env[k] = v.decode()
    except (OSError, subprocess.SubprocessError):
        pass
    if not env.get("DISPLAY") and os.path.isdir("/tmp/.X11-unix"):
        xs = sorted(glob.glob("/tmp/.X11-unix/X*"))
        if xs:
            env["DISPLAY"] = ":" + os.path.basename(xs[0])[1:]
    if "DBUS_SESSION_BUS_ADDRESS" not in env:
        # fcitx-remote / gsettings 都要走会话总线。gnome-shell 的 environ 里
        # 不一定带, 缺了就按 XDG_RUNTIME_DIR 拼出来 —— 拿不到总线地址的话
        # 输入法门禁会静默失效(探测当成"没在跑"), 输入就又错回去了。
        xrd = env.get("XDG_RUNTIME_DIR") or f"/run/user/{os.getuid()}"
        if os.path.exists(f"{xrd}/bus"):
            env["DBUS_SESSION_BUS_ADDRESS"] = f"unix:path={xrd}/bus"
    if "XAUTHORITY" not in env:
        cand = f"/run/user/{os.getuid()}/gdm/Xauthority"
        if os.path.exists(cand):
            env["XAUTHORITY"] = cand
        elif os.path.exists(os.path.expanduser("~/.Xauthority")):
            env["XAUTHORITY"] = os.path.expanduser("~/.Xauthority")
    if not env:
        return None
    if env.get("DISPLAY"):
        _session_env = env
    return env

def x_env():
    """给 xdotool / xclip / gsettings / wmctrl 用的环境。

    必须保证是 UTF-8 locale: systemd 用户服务不一定继承到 LANG, 而 xdotool 在
    C locale 下遇到 UTF-8 会直接报 "Invalid multi-byte sequence encountered",
    一个字符都打不出去 —— 实测确认。所以只在当前 locale 不是 UTF-8 时强制覆盖,
    不干扰用户自己的设置。
    """
    env = {**os.environ, **(session_env() or {})}
    cur = env.get("LC_ALL") or env.get("LC_CTYPE") or env.get("LANG") or ""
    if "utf" not in cur.lower():
        env["LC_ALL"] = "C.UTF-8"
        env["LANG"] = "C.UTF-8"
    return env

def _ffmpeg_devices(path):
    """这个 ffmpeg 支持的设备名集合(解析 `ffmpeg -devices`)。"""
    try:
        r = subprocess.run([path, "-hide_banner", "-devices"],
                           capture_output=True, text=True, timeout=10)
    except (OSError, subprocess.SubprocessError):
        return set()
    names = set()
    for line in (r.stdout or "").splitlines():
        if not line.startswith(" "):
            continue                       # 设备行都以空格开头, 表头不是
        parts = line.split()
        if len(parts) < 2 or parts[1] == "=":
            continue                       # " D. = Demuxing supported" 这种表头
        for n in parts[1].split(","):
            if n:
                names.add(n.strip())
    return names

def _pick_ffmpeg():
    """第一个**同时支持 pulse 和 v4l2** 的 ffmpeg; 都没有就退回第一个能跑的。

    先看发行版自带的完整构建(/usr/bin), 再看 PATH —— 顺序很重要: PATH 里那个
    可能正是被用户自己装的精简构建盖住的。
    """
    cands = ["/usr/bin/ffmpeg", "/usr/local/bin/ffmpeg",
             shutil.which("ffmpeg") or "ffmpeg"]
    fallback = None
    for p in cands:
        if not p or (p != "ffmpeg" and not os.path.exists(p)):
            continue
        devs = _ffmpeg_devices(p)
        if not devs:
            continue                       # 跑不起来, 跳过
        if fallback is None:
            fallback = p
        if all(n in devs for n in FFMPEG_NEEDS):
            return p
    return fallback or "ffmpeg"

def _pick_video_ffmpeg(system):
    """视频流优先用仓库自带的 bin/ffmpeg(新版)。

    为什么只给视频: 新版才能在现在的 iHD 驱动上走 hevc_vaapi(H.264 也正常);
    音频/摄像头继续用系统 ffmpeg —— 那边没有要新版才能修的问题, 少一个变量。
    新版能力不全(跑不起来/没有 h264_vaapi)就自动退回系统 ffmpeg。
    """
    bundled = os.path.join(os.path.dirname(BASE_DIR), "bin", "ffmpeg")
    if not os.path.exists(bundled):
        return system
    if not _ffmpeg_devices(bundled):
        return system
    try:
        r = subprocess.run([bundled, "-hide_banner", "-encoders"],
                           capture_output=True, text=True, timeout=10)
        if "h264_vaapi" not in (r.stdout or ""):
            return system
    except (OSError, subprocess.SubprocessError):
        return system
    return bundled

_screen_cache = {"t": 0.0, "w": 0, "h": 0}

def screen_size():
    with _screen_lock:
        if _screen_cache["w"] and time.time() - _screen_cache["t"] < 30:
            return _screen_cache["w"], _screen_cache["h"]
    env = x_env()
    w = h = 0
    try:
        r = subprocess.run(["xdotool", "getdisplaygeometry"], env=env,
                           capture_output=True, text=True, timeout=5)
        parts = r.stdout.split()
        if len(parts) == 2:
            w, h = int(parts[0]), int(parts[1])
    except (OSError, subprocess.SubprocessError, ValueError):
        pass
    if not w or not h:
        try:
            r = subprocess.run(["xdpyinfo"], env=env, capture_output=True,
                               text=True, timeout=5)
            m = re.search(r"dimensions:\s+(\d+)x(\d+)", r.stdout)
            if m:
                w, h = int(m.group(1)), int(m.group(2))
        except (OSError, subprocess.SubprocessError):
            pass
    with _screen_lock:
        if w and h:
            _screen_cache.update({"t": time.time(), "w": w, "h": h})
        return _screen_cache["w"], _screen_cache["h"]

def _gs_get(key):
    r = subprocess.run(["gsettings", "get", DOCK_SCHEMA, key], env=x_env(),
                       capture_output=True, text=True, timeout=5)
    return r.stdout.strip()

def _gs_set(key, value):
    r = subprocess.run(["gsettings", "set", DOCK_SCHEMA, key, str(value)],
                       env=x_env(), capture_output=True, text=True, timeout=5)
    return r.returncode == 0

def dock_state():
    """读回真实值: 前端勾选框曾经出现过"点了但没生效"的假象, 必须能自证。"""
    try:
        pressure = _gs_get("require-pressure-to-show")
        out = {"ok": True, "pressure": pressure == "true"}
        for k, cast in (("autohide", lambda v: v == "true"),
                        ("dock-fixed", lambda v: v == "true")):
            try:
                out[k.replace("-", "_")] = cast(_gs_get(k))
            except (OSError, subprocess.SubprocessError):
                pass
        # 驻留(dwelling)模式下, 指针停在边缘多久才弹出 / 移开多久收起。
        # 远程指针是被"锁"在边缘的, 延迟长一点也没关系; 但**真实鼠标**快速划过
        # 底边时不会停那么久, show_delay 大了就"不出现或偶尔才出现"。
        for outk, key in DOCK_DELAY_KEYS:
            try:
                out[outk] = float(_gs_get(key))
            except (OSError, subprocess.SubprocessError, ValueError):
                pass
        try:
            pos = _gs_get("dock-position").strip("'\"").lower()
            if pos in ("bottom", "left", "right", "top"):
                out["position"] = pos
        except (OSError, subprocess.SubprocessError):
            pass
        return out
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "err": str(e)}

FFMPEG_NEEDS = ("pulse", "v4l2")     # 收音要 pulse, 摄像头要 v4l2

_screen_lock = threading.Lock()

DOCK_SCHEMA = "org.gnome.shell.extensions.dash-to-dock"

DOCK_DELAY_KEYS = (("show_delay", "show-delay"), ("hide_delay", "hide-delay"))


# 运行时选定的 ffmpeg 二进制(模块末尾初始化, 依赖上面的 _pick_ffmpeg 及其常量)
FFMPEG = _pick_ffmpeg()
