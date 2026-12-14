"""系统状态采样(CPU/内存/磁盘/温度/进程/网络/桌面/告警), 带短 TTL 缓存; 外加图标与窗口查找。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import ctypes
import glob
import json
import os
import re
import shutil
import socket
import subprocess
import threading
import time

import state
from vncproxy import vnc_client_count
from conf import DATA_DIR
from xenv import FFMPEG
from xenv import session_env
from xenv import screen_size
from xenv import x_env

CLK_TCK = os.sysconf("SC_CLK_TCK") or 100

PAGE_SIZE = os.sysconf("SC_PAGE_SIZE")

_ICON_ROOTS = ("/usr/share/icons", "/usr/local/share/icons",
               os.path.expanduser("~/.local/share/icons"),
               "/var/lib/snapd/desktop/icons", "/usr/share/pixmaps")

def match_app(cls):
    """WM_CLASS -> .desktop 条目; 找不到返回 None(前端退回首字母角标)。"""
    if not cls:
        return None
    idx = app_index()
    if cls.lower() in idx:
        return idx[cls.lower()]
    parts = [x for x in re.split(r"[.\-_]", cls) if len(x) >= 3]
    for x in sorted(set(parts), key=len, reverse=True):
        if x.lower() in idx:
            return idx[x.lower()]
    # 模糊匹配**只允许后缀**(flclash 撞 clash)。以前也允许前缀, 结果 "system"
    # 撞上了 system-config-printer, 把 Android 模拟器认成了"打印机"。
    for x in sorted(set(parts), key=len, reverse=True):
        xl = x.lower()
        for k, e in idx.items():
            if 4 <= len(k) <= 24 and k != xl and k.endswith(xl):
                return e
    return None

_ICON_CACHE_DIR = os.path.join(DATA_DIR, "iconcache")

def icon_scaled(path, px=64):
    """图标太大就先缩到 px 见方再发。

    /usr/share/pixmaps 里有些是 512x512 的原图(chatgpt.png 实测 **499KB**,
    vscode.png 216KB), 而列表里只显示 ~20px —— 原样发出去手机上白等好几秒。
    缩完一般几 KB。用**现成的 ffmpeg**(和采集那条路同一个二进制), 结果缓存在
    data/iconcache; 小图和矢量图直接原样返回。
    """
    try:
        if os.path.getsize(path) <= 24 * 1024:
            return path
    except OSError:
        return path
    if os.path.splitext(path)[1].lower() == ".svg":
        return path
    try:
        key = "%s-%d-%d.png" % (os.path.basename(path), px, int(os.path.getmtime(path)))
    except OSError:
        return path
    out = os.path.join(_ICON_CACHE_DIR, key)
    if os.path.exists(out):
        return out
    try:
        os.makedirs(_ICON_CACHE_DIR, exist_ok=True)
        # 临时文件**必须带 .png**: ffmpeg 靠扩展名猜输出格式, 叫 .tmp 它会
        # 直接报"Unable to find a suitable output format"然后失败(踩过)。
        tmp = out + ".part.png"
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-y", "-i", path,
             "-vf", "scale=%d:%d:force_original_aspect_ratio=decrease" % (px, px),
             "-frames:v", "1", tmp],
            capture_output=True, timeout=15)
        if r.returncode == 0 and os.path.exists(tmp) and os.path.getsize(tmp) > 0:
            os.replace(tmp, out)
            return out
    except (OSError, subprocess.SubprocessError):
        pass
    return path

def x_idle_ms():
    """返回 X 的空闲毫秒数; 拿不到返回 None。"""
    disp = (session_env() or {}).get("DISPLAY") or os.environ.get("DISPLAY") or ":0"
    with _xss_lock:
        try:
            if _xss["lib"] is None:
                x11 = ctypes.CDLL("libX11.so.6")
                x11.XOpenDisplay.restype = ctypes.c_void_p
                x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
                x11.XDefaultRootWindow.restype = ctypes.c_ulong
                x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
                xss = ctypes.CDLL("libXss.so.1")

                class _Info(ctypes.Structure):
                    _fields_ = [("window", ctypes.c_ulong), ("state", ctypes.c_int),
                                ("kind", ctypes.c_int), ("since", ctypes.c_ulong),
                                ("idle", ctypes.c_ulong), ("event_mask", ctypes.c_ulong)]
                xss.XScreenSaverAllocInfo.restype = ctypes.POINTER(_Info)
                xss.XScreenSaverQueryInfo.restype = ctypes.c_int
                xss.XScreenSaverQueryInfo.argtypes = [
                    ctypes.c_void_p, ctypes.c_ulong, ctypes.POINTER(_Info)]
                x11.XCloseDisplay.restype = ctypes.c_int
                x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
                x11.XFree.restype = ctypes.c_int
                x11.XFree.argtypes = [ctypes.c_void_p]
                _xss["lib"] = (x11, xss, _Info)
            x11, xss, _Info = _xss["lib"]
            if _xss["dpy"] is None or _xss["disp"] != disp:
                # DISPLAY 变化时先释放旧连接与结构, 防止长期运行泄露 X11 句柄
                if _xss.get("info"):
                    try:
                        x11.XFree(_xss["info"])
                    except Exception:
                        pass
                    _xss["info"] = None
                if _xss.get("dpy"):
                    try:
                        x11.XCloseDisplay(ctypes.c_void_p(_xss["dpy"]))
                    except Exception:
                        pass
                    _xss["dpy"] = None
                d = x11.XOpenDisplay(disp.encode())
                if not d:
                    return None
                _xss["dpy"] = d
                _xss["disp"] = disp
                _xss["root"] = x11.XDefaultRootWindow(ctypes.c_void_p(d))
                _xss["info"] = xss.XScreenSaverAllocInfo()
            rc = xss.XScreenSaverQueryInfo(ctypes.c_void_p(_xss["dpy"]),
                                           ctypes.c_ulong(_xss["root"]), _xss["info"])
            if rc != 1:
                return None
            return int(_xss["info"].contents.idle)
        except (OSError, AttributeError, ValueError):
            return None

_app_cache = {"t": 0.0, "idx": {}}

_icon_cache = {}

def find_icon(name):
    """把 .desktop 的 Icon= 解析成真实文件路径; 找不到返回 None。"""
    if not name:
        return None
    if name in _icon_cache:
        return _icon_cache[name]
    path = None
    if name.startswith("/"):
        path = name if os.path.exists(name) else None
    else:
        for root in _ICON_ROOTS:
            if not os.path.isdir(root):
                continue
            if root.endswith("pixmaps"):
                for ext in (".png", ".svg", ".xpm"):
                    f = os.path.join(root, name + ext)
                    if os.path.exists(f):
                        path = f
                        break
                continue
            for theme in ("hicolor", "Yaru", "Adwaita", "Yaru-dark", ""):
                for size in ("128x128", "96x96", "64x64", "48x48", "scalable",
                             "256x256"):
                    for ext in (".png", ".svg"):
                        f = (os.path.join(root, theme, size, "apps", name + ext)
                             if theme else os.path.join(root, size, "apps", name + ext))
                        if os.path.exists(f):
                            path = f
                            break
                    if path:
                        break
                if path:
                    break
            if path:
                break
    _icon_cache[name] = path
    return path

class Collector:
    # tailscale 健康检查里的话(`tailscale status` 末尾那段 # 开头的)。
    # 给个默认空列表, 免得第一次快照时属性还不存在。
    _ts_health = []

    def __init__(self):
        self._cpu_prev = None          # (ts, {core: ticks})
        self._cpu_last = {"total": 0.0, "cores": []}
        self._net_prev = {}            # if -> (ts, rx, tx)
        self._proc_prev = None         # (ts, {pid: ticks})
        self._proc_last = ([], [])
        self._proc_lock = threading.Lock()
        self._cpu_hot = 0              # CPU 连续超标次数(告警要"持续"才算, 见 alerts)
        self.hostname = socket.gethostname()
        # 慢字段(wmctrl / tailscale 都要起子进程)做 TTL 缓存: 状态面板每 1s 推一次,
        # 不加缓存就等于每 2s 起两个进程, 和远程桌面的更新循环抢 CPU。
        self._cache = {}
        self._cache_lock = threading.Lock()

    def _cached(self, key, ttl, fn):
        now = time.time()
        with self._cache_lock:
            hit = self._cache.get(key)
            if hit and hit[0] > now:
                return hit[1]
        val = fn()
        with self._cache_lock:
            self._cache[key] = (now + ttl, val)
        return val

    # -- CPU: /proc/stat 的 cpu/cpu0..cpuN 严格排在文件最前面,
    # 遇到第一条非 cpu 行(如很长的 intr 行)即可立刻停读, 省掉无用解析。
    def _cpu_sample(self):
        s = {}
        try:
            with open("/proc/stat") as f:
                for ln in f:
                    if not ln.startswith("cpu"):
                        if s:
                            break
                        continue
                    parts = ln.split()
                    vals = [int(x) for x in parts[1:9]]
                    # (总 tick, 空闲 tick=idle+iowait); 空闲也计入总增量,
                    # 占用率必须按 1 - Δidle/Δtotal 计算
                    s[parts[0]] = (sum(vals), vals[3] + (vals[4] if len(vals) > 4 else 0))
        except (OSError, ValueError, IndexError):
            pass
        return time.time(), s

    def cpu(self):
        now, cur = self._cpu_sample()
        if self._cpu_prev is None:
            self._cpu_prev = (now, cur)
            return self._cpu_last
        pts, prev = self._cpu_prev
        dt = now - pts
        if dt < 0.5:                    # 采样间隔太短(如预热后首帧)会虚高, 用上次结果
            return self._cpu_last
        self._cpu_prev = (now, cur)

        def busy(name):
            if name not in cur or name not in prev:
                return None
            dtotal = cur[name][0] - prev[name][0]
            didle = cur[name][1] - prev[name][1]
            if dtotal <= 0:
                return 0.0
            return min(100.0, max(0.0, 100.0 * (1.0 - didle / dtotal)))

        cores = []
        i = 0
        while f"cpu{i}" in cur:
            v = busy(f"cpu{i}")
            if v is not None:
                cores.append(round(v, 1))
            i += 1
        total = busy("cpu")
        self._cpu_last = {"total": round(total, 1) if total is not None else 0.0,
                          "cores": cores}
        return self._cpu_last

    # -- 内存: 只取首页用到的 4 个字段, 找齐就提前结束读取
    def mem(self):
        need = ("MemTotal", "MemAvailable", "SwapTotal", "SwapFree")
        info = {}
        try:
            with open("/proc/meminfo") as f:
                for ln in f:
                    k, _, v = ln.partition(":")
                    if k in need:
                        info[k] = int(v.split()[0]) * 1024
                        if len(info) == 4:
                            break
        except (OSError, ValueError, IndexError):
            return {}
        return {
            "total": info.get("MemTotal", 0),
            "avail": info.get("MemAvailable", 0),
            "swap_total": info.get("SwapTotal", 0),
            "swap_free": info.get("SwapFree", 0),
        }

    def load_uptime(self):
        try:
            with open("/proc/loadavg") as f:
                load = f.read().split()[:3]
            with open("/proc/uptime") as f:
                up = float(f.read().split()[0])
            return {"load": [float(x) for x in load], "uptime": up}
        except (OSError, ValueError, IndexError):
            return {"load": [], "uptime": 0}

    # -- 网络
    def net(self):
        cur = {}
        try:
            with open("/proc/net/dev") as f:
                for ln in f.readlines()[2:]:
                    if ":" not in ln:
                        continue
                    ifname, data = ln.split(":", 1)
                    ifname = ifname.strip()
                    fld = data.split()
                    cur[ifname] = (int(fld[0]), int(fld[8]))
        except (OSError, ValueError, IndexError):
            return []
        now = time.time()
        out = []
        for ifname, (rx, tx) in cur.items():
            if ifname == "lo":
                continue
            prev = self._net_prev.get(ifname)
            self._net_prev[ifname] = (now, rx, tx)
            rxr = txr = 0
            if prev and now > prev[0]:
                dt = now - prev[0]
                rxr = max(rx - prev[1], 0) / dt
                txr = max(tx - prev[2], 0) / dt
            out.append({"if": ifname, "rx": round(rxr), "tx": round(txr),
                        "rx_total": rx, "tx_total": tx})
        # 清理已消失的网卡
        for gone in [k for k in self._net_prev if k not in cur]:
            del self._net_prev[gone]
        out.sort(key=lambda x: x["rx"] + x["tx"], reverse=True)
        return out

    # -- 温度
    def temps(self):
        out = []
        for hm in sorted(glob.glob("/sys/class/hwmon/hwmon*")):
            try:
                with open(os.path.join(hm, "name")) as f:
                    name = f.read().strip()
            except OSError:
                continue
            for tin in sorted(glob.glob(os.path.join(hm, "temp*_input"))):
                idx = re.search(r"temp(\d+)_input", tin).group(1)
                try:
                    with open(tin) as f:
                        val = int(f.read().strip()) / 1000.0
                except (OSError, ValueError):
                    continue
                label = f"temp{idx}"
                lab_file = os.path.join(hm, f"temp{idx}_label")
                if os.path.exists(lab_file):
                    try:
                        with open(lab_file) as f:
                            label = f.read().strip()
                    except OSError:
                        pass
                out.append([f"{name}/{label}", round(val, 1)])
        return out

    # -- 电池
    def battery(self):
        out = None
        # 顺便把"电源插没插"读出来。**必须一起看** —— 内核只报电池自己的状态,
        # 而笔记本在满电附近充电电路会来回切(充满→停充→微放→再充), status 就在
        # Full / Not charging / Discharging 之间跳; 光看它会出现"插着电却显示
        # Discharging"这种吓人的画面(用户反馈"来回切")。
        ac = None
        for ps in glob.glob("/sys/class/power_supply/*"):
            try:
                if open(os.path.join(ps, "type")).read().strip() == "Mains":
                    ac = open(os.path.join(ps, "online")).read().strip() == "1"
                    break
            except (OSError, ValueError):
                continue
        for ps in glob.glob("/sys/class/power_supply/*"):
            try:
                with open(os.path.join(ps, "type")) as f:
                    t = f.read().strip()
                if t == "Battery":
                    cap = int(open(os.path.join(ps, "capacity")).read().strip())
                    st = open(os.path.join(ps, "status")).read().strip()
                    watts = None
                    pn = os.path.join(ps, "power_now")
                    if os.path.exists(pn):
                        watts = int(open(pn).read().strip()) / 1e6
                    else:
                        cn, vn = os.path.join(ps, "current_now"), os.path.join(ps, "voltage_now")
                        if os.path.exists(cn) and os.path.exists(vn):
                            watts = (int(open(cn).read().strip()) *
                                     int(open(vn).read().strip())) / 1e12
                    out = {"cap": cap, "status": st, "watts": watts, "ac": ac}
            except (OSError, ValueError):
                continue
        return out

    # -- 磁盘
    def disks(self):
        out, seen_dev, seen_mp = [], set(), set()
        try:
            with open("/proc/self/mounts") as f:
                for ln in f:
                    dev, mp, fstype = ln.split()[:3]
                    if not dev.startswith("/dev/") or fstype == "swap":
                        continue
                    if fstype not in ("ext2", "ext3", "ext4", "btrfs", "xfs",
                                      "f2fs", "vfat", "exfat", "ntfs", "fuseblk"):
                        continue
                    # 按**设备**去重, 不能只按挂载点: 同一个分区经常被 bind mount
                    # 到多个路径(同一块磁盘可能挂到 /、/usr、/etc、/home/<用户>/... 多个挂载点
                    # /dev/nvme0n1p9), 不去重磁盘卡片会被同一块盘刷屏,
                    # 告警也会把同一条重复报十几遍。
                    if dev in seen_dev or mp in seen_mp:
                        continue
                    seen_dev.add(dev)
                    seen_mp.add(mp)
                    try:
                        st = os.statvfs(mp)
                        out.append({"mp": mp, "total": st.f_frsize * st.f_blocks,
                                    "free": st.f_frsize * st.f_bavail})
                    except OSError:
                        continue
        except OSError:
            pass
        out.sort(key=lambda d: 0 if d["mp"] == "/" else 1)
        return out

    # -- GPU(i915 核显频率)
    def gpu(self):
        for card in sorted(glob.glob("/sys/class/drm/card[0-9]")):
            try:
                with open(os.path.join(card, "device", "vendor")) as f:
                    if f.read().strip() != "0x8086":
                        continue
                cur = mx = None
                f1 = os.path.join(card, "gt_cur_freq_mhz")
                f2 = os.path.join(card, "gt_max_freq_mhz")
                if os.path.exists(f1):
                    cur = int(open(f1).read().strip())
                if os.path.exists(f2):
                    mx = int(open(f2).read().strip())
                if cur is not None:
                    return {"cur": cur, "max": mx}
            except (OSError, ValueError):
                continue
        return None

    # -- 进程
    def _sample_procs(self):
        now = time.time()
        out = {}
        for pid in os.listdir("/proc"):
            if not pid.isdigit():
                continue
            try:
                with open(f"/proc/{pid}/stat", "rb") as f:
                    raw = f.read()
            except OSError:
                continue
            rp = raw.rfind(b")")
            comm = raw[raw.find(b"(") + 1:rp].decode("utf-8", "replace")
            fld = raw[rp + 2:].split()
            try:
                state = fld[0].decode()
                ppid = int(fld[1])
                ticks = int(fld[11]) + int(fld[12])
                threads = int(fld[17])
            except (IndexError, ValueError):
                continue
            rss = 0
            try:
                with open(f"/proc/{pid}/statm") as f:
                    rss = int(f.read().split()[1]) * PAGE_SIZE
            except (OSError, ValueError, IndexError):
                pass
            out[int(pid)] = (comm, state, ppid, ticks, rss, threads)
        return now, out

    def procs(self):
        with self._proc_lock:
            now, cur = self._sample_procs()
            if self._proc_prev is None:
                self._proc_prev = (now, cur)
                return [], []
            pts, prev = self._proc_prev
            dt = now - pts
            if dt < 0.5:               # 预热后立即采样会虚高, 沿用上次
                return self._proc_last
            self._proc_prev = (now, cur)
            rows = []
            for pid, (comm, pstate, ppid, ticks, rss, threads) in cur.items():
                p = prev.get(pid)
                cpu = (ticks - p[3]) / dt / CLK_TCK * 100 if p else 0.0
                if p and ticks < p[3]:
                    cpu = 0.0
                rows.append({"pid": pid, "name": comm, "cpu": round(cpu, 1),
                             "mem": rss, "state": pstate, "ppid": ppid,
                             "threads": threads})
            top_cpu = sorted(rows, key=lambda r: r["cpu"], reverse=True)[:12]
            top_mem = sorted(rows, key=lambda r: r["mem"], reverse=True)[:12]
            self._proc_last = (top_cpu, top_mem)
            return top_cpu, top_mem

    # -- 窗口(慢: 起 wmctrl 子进程, 缓存 6s)
    def windows(self):
        return self._cached("windows", 6.0, self._windows_now)

    def _windows_now(self):
        env = session_env()
        if not env or not shutil.which("wmctrl"):
            return []
        try:
            # 用 -lx 带上 WM_CLASS: 光靠标题分不出"GNOME Shell 自己的隐形窗口"。
            r = subprocess.run(["wmctrl", "-lx"], env={**os.environ, **env},
                               capture_output=True, text=True, timeout=4)
            out = []
            for ln in r.stdout.splitlines():
                parts = ln.split(None, 4)          # ID 桌面 WM_CLASS 主机 标题
                if len(parts) < 5:
                    continue
                wid, desk, cls, _host, title = parts
                # 滤掉 GNOME Shell / 扩展的内部窗口: WM_CLASS 是 gjs.Gjs,
                # 或者标题是 GTK 的占位串(@!<x>,<y>;<随机>) —— 它们不可见,
                # 列在面板里就是纯噪音(用户反馈过 "0x04200003 @!0,0;BDHF 是什么")。
                if cls == "gjs.Gjs" or re.match(r"^@!\d+,\d+;", title):
                    continue
                e = match_app(cls)
                out.append({"id": wid, "title": title, "cls": cls,
                            # 应用名(找不到就给个干净的兜底: 取 WM_CLASS 后半段)
                            "app": (e["name"] if e and e["name"]
                                    else cls.split(".")[-1] or cls),
                            "icon": (e["icon"] if e else "")})
            return out
        except (OSError, subprocess.SubprocessError):
            return []

    # -- CPU 型号 / 大小核拓扑 / 频率
    def _cpu_info_static(self):
        """CPU 的"身份": 型号、线程数、P/E 核划分。这些不变, 缓存 1 小时。"""
        model = ""
        try:
            with open("/proc/cpuinfo") as f:
                for ln in f:
                    if ln.startswith("model name"):
                        model = ln.split(":", 1)[1].strip()
                        break
        except OSError:
            pass

        def count(path):
            # /sys/devices/cpu_core|cpu_atom 是内核给混合架构(Intel 12 代以后)
            # 暴露的分组, 形如 "0-7" / "8-17"。比去猜频率上限靠谱。
            try:
                with open(path) as f:
                    txt = f.read().strip()
            except OSError:
                return 0
            n = 0
            for part in txt.split(","):
                part = part.strip()
                if not part:
                    continue
                if "-" in part:
                    a, _, b = part.partition("-")
                    try:
                        n += int(b) - int(a) + 1
                    except ValueError:
                        pass
                else:
                    n += 1
            return n

        threads = 0
        try:
            threads = sum(1 for ln in open("/proc/cpuinfo") if ln.startswith("processor"))
        except OSError:
            pass
        mhz_max = 0
        for c in ("/sys/devices/system/cpu/cpu0/cpufreq/cpuinfo_max_freq",
                  "/sys/devices/system/cpu/cpu0/cpufreq/scaling_max_freq"):
            try:
                mhz_max = max(mhz_max, int(open(c).read().strip()) // 1000)
            except (OSError, ValueError):
                pass
        return {"model": model, "threads": threads,
                "p": count("/sys/devices/cpu_core/cpus"),
                "e": count("/sys/devices/cpu_atom/cpus"),
                "mhz_max": mhz_max}

    def cpu_info(self):
        """型号/拓扑(缓存) + **当前频率**(每核瞬时值, 不缓存)。"""
        info = dict(self._cached("cpuinfo", 3600.0, self._cpu_info_static))
        try:
            with open("/proc/cpuinfo") as f:
                vals = [float(x) for x in re.findall(r"cpu MHz\s*:\s*([0-9.]+)", f.read())]
        except (OSError, ValueError):
            vals = []
        if vals:
            info["mhz"] = int(sum(vals) / len(vals))
            info["mhz_lo"] = int(min(vals))
            info["mhz_hi"] = int(max(vals))
        return info

    # -- 前台窗口 / 空闲时长 / 鼠标位置(面板 1s 推一次, 全缓存 2s)
    def _activity_now(self):
        """"现在在用哪个应用" + "上次有人操作是什么时候"。

        - **前台窗口**: xdotool getactivewindow + wmctrl -lx 拿标题/类, 再映射成
          应用名 + 图标(和窗口列表同一套)。
        - **空闲时长**: 用 **GNOME 的 IdleMonitor**, 它数的是"最后一次键鼠输入到现在"。
          所以后台挂着跑代码、放视频都不会被误判成"有人在动"(用户特别提到这点)——
          那些不会产生输入事件。拿不到就退回 None(前端显示 --)。
        - **鼠标位置**: xdotool getmouselocation。除了原始屏幕坐标, 还多给一份
          0~1 的比例 —— 远程桌面那边靠它把指针定位到真实位置(帧缓冲是缩放过的,
          客户端只要 frac * 帧缓冲宽 就能换算, 不用知道 x11vnc 用的什么缩放)。
        """
        env = session_env()
        if not env:
            return {}
        full = {**os.environ, **env}
        out = {}

        def run(cmd, t=4):
            try:
                return subprocess.run(cmd, env=full, capture_output=True,
                                      text=True, timeout=t).stdout
            except (OSError, subprocess.SubprocessError):
                return ""

        # 空闲时长(= 最后一次键鼠输入到现在)
        idle = x_idle_ms()
        if idle is None:
            # 退路: GNOME 的 IdleMonitor。**这台机器上它是坏的**(恒为 64ms,
            # 而 xinput 显示根本没有输入事件), 所以只当兜底。
            txt = run(["gdbus", "call", "--session", "--dest", "org.gnome.Mutter.IdleMonitor",
                       "--object-path", "/org/gnome/Mutter/IdleMonitor/Core",
                       "--method", "org.gnome.Mutter.IdleMonitor.GetIdletime"])
            mm = re.search(r"(\d+)", txt)
            if mm:
                idle = int(mm.group(1))
        if idle is not None:
            out["idle_ms"] = idle

        # 鼠标位置
        txt = run(["xdotool", "getmouselocation"])
        mm = re.search(r"x:(\d+)\s+y:(\d+)", txt)
        if mm:
            mx, my = int(mm.group(1)), int(mm.group(2))
            out["mouse"] = {"x": mx, "y": my}
            try:
                w, h = screen_size()
                if w and h:
                    out["mouse"]["fx"] = round(mx / float(w), 5)
                    out["mouse"]["fy"] = round(my / float(h), 5)
            except Exception:
                pass

        # 前台窗口
        wid = run(["xdotool", "getactivewindow"]).strip()
        if wid:
            try:
                wid = "0x%08x" % int(wid)
            except ValueError:
                wid = ""
        for w in (self.windows() or []):
            if wid and w.get("id", "").lower() == wid.lower():
                out["active"] = {"id": w["id"], "title": w.get("title", ""),
                                 "cls": w.get("cls", ""), "app": w.get("app", ""),
                                 "icon": w.get("icon", "")}
                break
        else:
            # wmctrl 列表里没有(比如刚切过去) -> 至少把 id 报出来
            if wid:
                out["active"] = {"id": wid, "title": "", "cls": "", "app": "", "icon": ""}
        return out

    def activity(self):
        return self._cached("activity", 2.0, self._activity_now)

    # -- Tailscale 设备(慢: 起 tailscale 子进程, 缓存 15s)
    def tailscale(self):
        return self._cached("peers", 15.0, self._tailscale_now)

    def _tailscale_now(self):
        if not shutil.which("tailscale"):
            return []
        try:
            r = subprocess.run(["tailscale", "status"], capture_output=True,
                               text=True, timeout=5)
            out = []
            health = []
            for ln in r.stdout.splitlines():
                # `tailscale status` 的末尾会附一段健康检查:
                #     # Health check:
                #     #     - Tailscale SSH enabled, but access controls don't ...
                # 以前没管它 —— 那行按空白切完是 ['#','-','Tailscale','SSH',...],
                # 于是被当成一台设备显示了出来: 主机名 "-"、系统 "SSH"、IP "#"。
                # 用户看到的就是列表最下面那个莫名其妙的「- … # · SSH」。
                s = ln.strip()
                if s.startswith("#"):
                    t = s.lstrip("#").strip()
                    t = re.sub(r"^[-*\u2022]\s+", "", t)   # 去掉前面的列表符号
                    if t and not t.lower().startswith("health check"):
                        health.append(t)      # 这段其实有用, 别丢(自检里会报)
                    continue
                fld = ln.split()
                if len(fld) < 5:
                    continue
                ip, host, osname = fld[0], fld[1], fld[3]   # fld[2] 是 user, 用不到
                # 第一列必须是 IP —— 多一道保险, 免得将来 tailscale 再往 stdout
                # 里塞别的段落, 又被当成设备。
                if not _IPV4_RE.match(ip) and ":" not in ip:
                    continue
                status = " ".join(fld[4:])
                offline = "offline" in status or "logged out" in status
                out.append({"ip": ip, "host": host, "os": osname,
                            "online": not offline, "self": "self" in status})
            self._ts_health = health
            return out
        except (OSError, subprocess.SubprocessError):
            return []

    # ---- 异常告警 ----
    # 阈值判断集中在服务端, 前端只负责显示 —— 免得两边各写一套、改一处忘一处。
    # 关键在"持续": CPU 瞬时冲到 90% 很正常(编译/转码/解压), 连续几次超标才算
    # 真有事; 内存/磁盘/温度变化慢, 可以直接判。
    ALERT_SUSTAIN = 3                  # 连续 3 次快照(2s 一次 => 约 6 秒)

    def _port_alive(self, port):
        def probe():
            s = socket.socket()
            s.settimeout(0.6)
            try:
                s.connect(("127.0.0.1", port))
                return True
            except OSError:
                return False
            finally:
                s.close()
        # 10s 缓存: 状态面板 1s 推一次, 不加缓存等于每 2s 连一次端口
        return self._cached(f"port{port}", 10, probe)

    def alerts(self, snap):
        out = []

        def add(level, key, msg):
            out.append({"level": level, "key": key, "msg": msg})

        cpu = (snap.get("cpu") or {}).get("total") or 0
        mem = snap.get("mem") or {}
        disks = snap.get("disks") or []
        temps = [t for t in (snap.get("temps") or []) if t[1] and 0 < t[1] < 150]
        cores = len((snap.get("cpu") or {}).get("cores") or []) or 1

        # CPU: 必须持续超标
        self._cpu_hot = self._cpu_hot + 1 if cpu > 85 else 0
        if self._cpu_hot >= self.ALERT_SUSTAIN:
            add("crit" if cpu > 95 else "warn", "cpu",
                f"CPU 持续 {cpu:.0f}%（已约 {self._cpu_hot * 2} 秒）")

        # 内存 / 交换
        if mem.get("total"):
            p = 100.0 * (mem["total"] - mem["avail"]) / mem["total"]
            if p > 93:
                add("crit", "mem", f"内存 {p:.0f}%（快耗尽，可能开始杀进程）")
            elif p > 85:
                add("warn", "mem", f"内存 {p:.0f}%（偏高）")
            sw = mem.get("swap_total") or 0
            if sw and mem.get("swap_free") is not None:
                sp = 100.0 * (sw - mem["swap_free"]) / sw
                if sp > 60:
                    add("warn", "swap", f"交换分区已用 {sp:.0f}%（内存不够用了）")

        # 温度: 只看最高的那个有效读数
        if temps:
            name, val = max(temps, key=lambda t: t[1])
            if val > 92:
                add("crit", "temp", f"{name} {val:.0f}°C（过热，会被降频）")
            elif val > 80:
                add("warn", "temp", f"{name} {val:.0f}°C（偏高）")

        # 磁盘
        for d in disks:
            if not d.get("total"):
                continue
            p = 100.0 * (d["total"] - d["free"]) / d["total"]
            if p > 93:
                add("crit", "disk", f"磁盘 {d['mp']} 已用 {p:.0f}%（快满）")
            elif p > 85:
                add("warn", "disk", f"磁盘 {d['mp']} 已用 {p:.0f}%")

        # 电池(只在放电时才有意义)
        bat = snap.get("battery")
        if bat and bat.get("status") == "Discharging":
            cap = bat.get("cap") or 100
            if cap < 10:
                add("crit", "bat", f"电池仅 {cap}%（马上关机，远程会断）")
            elif cap < 20:
                add("warn", "bat", f"电池 {cap}%（记得接电源）")

        # 负载: 要跟核数比, 绝对值没意义
        try:
            l1 = float((snap.get("load") or ["0"])[0])
        except (TypeError, ValueError):
            l1 = 0.0
        if l1 > cores * 3:
            add("crit", "load", f"系统负载 {l1:.1f}（{cores} 核，严重过载）")
        elif l1 > cores * 1.5:
            add("warn", "load", f"系统负载 {l1:.1f}（{cores} 核，偏高）")

        # 远程桌面连接数: x11vnc 是 -shared, 客户端越多共享更新循环越慢
        n = snap.get("vnc_clients")
        if isinstance(n, int):
            if n > 4:
                add("crit", "vnc", f"远程桌面有 {n} 个连接（遗留客户端在拖慢画面）")
            elif n > 2:
                add("warn", "vnc", f"远程桌面有 {n} 个连接（正常 1 个）")

        # 外部服务: x11vnc 挂了就没有画面了, 必须报; 别的看本地扩展里配了什么
        for name, port in [("x11vnc", state.VNC_PORT)] + (
                list(state.LOCAL_EXTRAS.extra_ports()) if state.LOCAL_EXTRAS else []):
            if not self._port_alive(port):
                add("crit", "svc", f"{name} 未响应（{port} 端口不通）")

        # 严重的排前面
        out.sort(key=lambda a: 0 if a["level"] == "crit" else 1)
        return out

    def wifi(self):
        """当前连着的 Wi-Fi: SSID + 信号强度(不是无线连接就返回 None)。

        信号从 /proc/net/wireless 读 —— 纯标准库, 不需要装 iw/nmcli;
        SSID 内核不给, 只能问外面: 依次试 iwgetid / nmcli, 都没有就退化成
        "接口名 + 信号"(至少还剩信号强弱这一半信息)。
        """
        iface, link, level = None, None, None
        try:
            with open("/proc/net/wireless") as f:
                for ln in f.readlines()[2:]:              # 前两行是表头
                    if ":" not in ln:
                        continue
                    name, rest = ln.split(":", 1)
                    fld = rest.split()
                    if len(fld) >= 3:
                        iface = name.strip()
                        link = float(fld[1].rstrip("."))  # 习惯刻度 0~70
                        level = float(fld[2].rstrip("."))  # dBm
                        break
        except (OSError, ValueError, IndexError):
            pass
        if not iface:
            return None

        ssid = ""
        for cmd in (["iwgetid", "-r", iface],
                    ["nmcli", "-t", "-f", "GENERAL.CONNECTION", "dev", "show", iface]):
            try:
                r = subprocess.run(cmd, env=x_env(), capture_output=True,
                                   text=True, timeout=4)
                out = (r.stdout or "").strip().splitlines()
                if out:
                    v = out[0].split(":", 1)[-1].strip()
                    if v and v != "--":                   # nmcli 未连接时给 "--"
                        ssid = v
                        break
            except (OSError, subprocess.SubprocessError):
                continue

        # 百分比: 优先按 dBm 换算(和系统托盘/手机那套一致), 没有 dBm 就用 link/70
        pct = None
        if isinstance(level, float) and -120 < level <= 0:
            pct = int(max(0, min(100, 2 * (level + 100))))
        elif isinstance(link, float):
            pct = int(max(0, min(100, link / 70.0 * 100)))
        return {"iface": iface, "ssid": ssid, "pct": pct,
                "link": link, "level": level}

    def snapshot(self):
        top_cpu, top_mem = self.procs()
        lu = self.load_uptime()
        snap = {
            "time": time.strftime("%H:%M:%S"),
            "host": self.hostname,
            "uptime": lu["uptime"],
            "load": lu["load"],
            "cpu": self.cpu(),
            "mem": self.mem(),
            "temps": self.temps(),
            "battery": self.battery(),
            "net": self.net(),
            # SSID 要起子进程问 iwgetid/nmcli, 慢字段 —— 5s 一次就够(面板 1s 推一次)
            "wifi": self._cached("wifi", 5, self.wifi),
            "disks": self.disks(),
            "gpu": self.gpu(),
            "top_cpu": top_cpu,
            "top_mem": top_mem,
            "windows": self.windows(),
            "peers": self.tailscale(),
            "cpu_info": self.cpu_info(),
            "activity": self.activity(),
        }
        # 桌面连接数: 每 5s 才数一次(面板 1s 推一次, 没必要那么勤)
        snap["vnc_clients"] = self._cached("vncc", 5, vnc_client_count)
        snap["ts_health"] = list(self._ts_health or [])
        snap["alerts"] = self.alerts(snap)
        return snap

    def snapshot_json(self, ttl=0.8):
        """带短 TTL 共享缓存的 JSON 快照: 多端同时开首页时只采一次、序列化一次。"""
        lock = getattr(self, "_snap_lock", None)
        if lock is None:
            lock = threading.Lock()
            self._snap_lock = lock
            self._snap_at = 0.0
            self._snap_json = ""
        now = time.monotonic()
        with lock:
            if self._snap_json and (now - self._snap_at) < ttl:
                return self._snap_json
            payload = json.dumps(self.snapshot(), ensure_ascii=False)
            self._snap_at = time.monotonic()
            self._snap_json = payload
            return payload

_IPV4_RE = re.compile(r'^\d{1,3}(\.\d{1,3}){3}$')

_xss = {"lib": None, "dpy": None, "disp": None, "root": 0, "info": None}

def app_index():
    """{小写键: .desktop 信息}。**分两遍**建: 先 StartupWMClass/文件名(准),
    再 Exec 名(次准) —— 否则 code-url-handler.desktop(Exec 也叫 code)会把
    正牌的 code.desktop 挤掉(实测踩到)。"""
    now = time.time()
    if _app_cache["idx"] and now - _app_cache["t"] < 600:
        return _app_cache["idx"]
    idx, ents = {}, list(_desktop_entries())
    for pri in (0, 1):
        for e in ents:
            keys = (e["swc"], e["file"]) if pri == 0 else (e["exec"],)
            for k in keys:
                if k:
                    idx.setdefault(k.lower(), e)
    _app_cache.update(t=now, idx=idx)
    return idx

_xss_lock = threading.Lock()

def _desktop_entries():
    for d in _APP_DIRS:
        try:
            names = sorted(os.listdir(d))
        except OSError:
            continue
        for fn in names:
            if not fn.endswith(".desktop"):
                continue
            try:
                with open(os.path.join(d, fn), encoding="utf-8",
                          errors="replace") as f:
                    txt = f.read()
            except OSError:
                continue
            if "[Desktop Entry]" not in txt:
                continue

            def get(k, txt=txt):
                mm = re.search(r"^%s=(.*)$" % k, txt, re.M)
                return mm.group(1).strip() if mm else ""

            ex = (get("Exec").split() or [""])[0]
            yield {"file": fn[:-8], "name": get("Name"), "icon": get("Icon"),
                   "swc": get("StartupWMClass"), "exec": os.path.basename(ex)}

_APP_DIRS = ("/usr/share/applications", "/usr/local/share/applications",
             "/var/lib/snapd/desktop/applications",
             os.path.expanduser("~/.local/share/applications"))
