#!/usr/bin/env python3
"""MEOW Stream Engine —— 硬件加速 H.264 低延迟图传 + XTest 直通输入 + 低延迟音频引擎。

模块职责:
  1. 采集与硬编: 优先 Intel VAAPI (h264_vaapi High Profile VBR + scale_vaapi),
     无硬编环境自动回退 libx264 (ultrafast + zerolatency)。
  2. 双封装输出:
     - annexb: 裸 H.264 Annex-B Access Unit 流, 搭配浏览器 WebCodecs VideoDecoder
       (Tailscale HTTPS / localhost 下零容器缓冲, 延迟最低 ~20~35ms)。
     - fmp4  : 每帧独立 fragment (empty_moov+default_base_moof+frag_every_frame),
       搭配浏览器低延迟 MSE, 明文 HTTP 同样 30~60fps 硬解。
  3. 弱网恢复: 桌面客户端按出图状态重连，极弱网按反馈丢弃积压期间的预测帧。
  4. X11 直通操控与光标识别 (X11Injector):
     - libX11 + libXtst 亚毫秒级键鼠注入(归一化坐标精确对齐真实屏幕边缘);
     - libXfixes (XFixesGetCursorImage) 识别远端 I-beam 文本光标, 支撑移动端
       「仅在真实输入框二次轻点唤出软键盘」且不误触普通按钮。
  5. 超低延迟音频 (ws_audio_low_bridge): 24kHz 单声道 20ms s16le PCM (48KB/s),
     绕开浏览器 <audio> ~5s 缓冲, 配合 WebAudio 压到 ~80ms。
"""

import ctypes
import ctypes.util
import json
import os
import queue
import signal
import socket
import struct
import subprocess
import threading
import time

# 帧头: [type:1B][capture_ts_ms:8B big-endian uint64] + payload
#   type = 1: init segment (fMP4 ftyp+moov)
#   type = 2: keyframe (IDR / Annex-B key AU / fMP4 key moof+mdat)
#   type = 3: delta frame
FRAME_INIT = 1
FRAME_KEY = 2
FRAME_DELTA = 3
FRAME_HDR = struct.Struct(">BQ")

# 清晰度/帧率预设(按码率由低到高排列, 用于 4G/5G 弱网自适应升降档)
PRESET_LADDER = ("eco", "cellular", "lite60", "mobile60", "ultra", "native")

PRESETS = {
    "eco": {
        "label": "极弱20",
        "fps": 20,
        "scale": 0.5,
        "max_w": 720,
        "kbps": 250,
        "gop_sec": 1,
        "tight": True,
        "desc": "20fps · 250kbps · 720×480 · 极低画质保操作",
    },
    "cellular": {
        "label": "省流24",
        "fps": 24,
        "scale": 0.5,
        "max_w": 1152,
        "kbps": 900,
        "gop_sec": 1,
        "tight": True,
        "desc": "24fps · 900kbps · 1152×768 · 移动数据流畅",
    },
    "lite60": {
        "label": "省流60", "fps": 60, "scale": 0.75, "max_w": 960,
        "kbps": 2400, "gop_sec": 1, "tight": True,
        "desc": "60fps · 2.4Mbps · 960×640 · 移动省流",
    },
    "mobile60": {
        "label": "移动60",
        "fps": 60,
        "scale": 0.75,
        "max_w": 1600,
        "kbps": 5000,
        "gop_sec": 1,
        "tight": True,
        "desc": "60fps · 5Mbps · 1600×1066 · 移动网络主力",
    },
    "ultra": {
        "label": "极速60",
        "fps": 60,
        "scale": 0.75,
        "max_w": 1920,
        "kbps": 14000,
        "gop_sec": 4,
        "desc": "60fps · 14Mbps · 1920×1280 · 高画质",
    },
    "native": {
        "label": "原画60",
        "fps": 60,
        "scale": 1.0,
        "kbps": 24000,
        "gop_sec": 4,
        "desc": "60fps · 24Mbps · 2880×1920 原始分辨率",
    },
    # ---- 高刷档(这块面板是 2880x1920@120Hz) ----
    # 实测(动态画面): 120fps 稳在 118~121fps, 帧间隔 p95 12.1ms(60fps 档是 20.0ms);
    # 代价是编码 CPU 7.9%→13.2%(1.67x) 和整包功耗 +1.7W(平台 +2.5W); 带宽不变
    # (码率是 bits/s, 帧率只影响每帧分到多少比特)。
    # 不进自动降档阶梯(PRESET_LADDER): 它是帧率档, 不是码率档。
    # 客户端解不了这类配置时, 前端 4 秒没出第一帧会自动退回同族 60fps 档。
    "ultra90": {
        "label": "极速90",
        "fps": 90,
        "scale": 0.75,
        "max_w": 1920,
        "kbps": 16000,
        "gop_sec": 4,
        "desc": "90fps · 16Mbps · 1920×1280 · 高刷",
    },
    "native120": {
        "label": "原画120",
        "fps": 120,
        "scale": 1.0,
        "kbps": 32000,
        "gop_sec": 4,
        "desc": "120fps · 32Mbps · 2880×1920 · 跑满 120Hz 面板",
    },
}

_vaapi_probe_lock = threading.Lock()
_vaapi_probe_cache = None  # None | (bool, str)
# KMS 零拷贝: 必须用一个被 setcap cap_sys_admin+ep 过的独立副本, 不能给全系统的
# ffmpeg 提权(摄像头那些输入都是外部数据, 万一解析器出问题就是拿 root 跑)。
KMS_FFMPEG = os.path.join(
    os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "bin", "ffmpeg-kms")
_kms_probe_lock = threading.Lock()
_kms_probe_cache = None    # None | (bool, str)
_stream_sessions_lock = threading.Lock()
_stream_sessions = []      # 活跃 /ws/stream 的 teardown 列表
MAX_STREAM_SESSIONS = 1    # 单活跃硬编会话: 刷新/重连立刻回收旧 ffmpeg, 绝不残留抢占核显与带宽


def _set_pdeathsig():
    """Linux 内核级防孤儿: 父进程(meow-console)无论以何种方式退出, 内核立刻 SIGKILL 子 ffmpeg。"""
    try:
        libc = ctypes.CDLL(ctypes.util.find_library("c") or "libc.so.6")
        libc.prctl(1, signal.SIGKILL)  # PR_SET_PDEATHSIG = 1
    except Exception:
        pass


def stream_runtime_status():
    """统计当前活跃视频流会话数与本进程下的 x11grab ffmpeg 子进程数(纯读 /proc, <0.5ms)。"""
    with _stream_sessions_lock:
        sessions = len(_stream_sessions)
    my_pid = str(os.getpid())
    ff_procs = 0
    try:
        for name in os.listdir("/proc"):
            if not name.isdigit():
                continue
            try:
                with open(f"/proc/{name}/stat", "r", encoding="utf-8", errors="ignore") as f:
                    st = f.read()
                rp = st.rfind(")")
                if rp == -1:
                    continue
                ppid = st[rp + 2:].split()[1]
                if ppid != my_pid:
                    continue
                with open(f"/proc/{name}/cmdline", "rb") as f:
                    cmd = f.read()
                if b"ffmpeg" in cmd and b"x11grab" in cmd:
                    ff_procs += 1
            except OSError:
                continue
    except OSError:
        pass
    return {"activeSessions": sessions, "ffmpegProcs": ff_procs}


def _even(n, minimum=64):
    n = max(minimum, int(round(n)))
    return n - (n & 1)


def probe_vaapi(ffmpeg_bin="/usr/bin/ffmpeg", device="/dev/dri/renderD128"):
    """探测 h264_vaapi 硬编是否真正可用(带缓存, 进程生命周期只测一次)。"""
    global _vaapi_probe_cache
    with _vaapi_probe_lock:
        if _vaapi_probe_cache is not None:
            return _vaapi_probe_cache
        if not os.path.exists(device):
            _vaapi_probe_cache = (False, "no render device")
            return _vaapi_probe_cache
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-vaapi_device", device,
            "-f", "lavfi", "-i", "color=c=black:s=128x128:r=30",
            "-frames:v", "2",
            "-vf", "format=nv12,hwupload",
            "-c:v", "h264_vaapi", "-profile:v", "constrained_baseline",
            "-bf", "0", "-f", "h264", "-",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=6,
                               stdin=subprocess.DEVNULL)
            if r.returncode == 0 and len(r.stdout) > 0:
                _vaapi_probe_cache = (True, f"h264_vaapi ({device})")
            else:
                err = (r.stderr or b"").decode(errors="replace").strip().splitlines()
                _vaapi_probe_cache = (False, err[-1] if err else f"rc={r.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            _vaapi_probe_cache = (False, str(e))
        return _vaapi_probe_cache


def _kms_device():
    """找 Intel 核显的 cardN 节点: kmsgrab 只认 card 节点, renderD128 不行。"""
    try:
        for name in sorted(os.listdir("/dev/dri")):
            if not name.startswith("card"):
                continue
            path = os.path.join("/dev/dri", name)
            try:
                with open(f"/sys/class/drm/{name}/device/vendor") as f:
                    if f.read().strip() != "0x8086":
                        continue
            except OSError:
                continue
            return path
    except OSError:
        pass
    return ""


def probe_kmsgrab():
    """探测"带 CAP_SYS_ADMIN 的 ffmpeg-kms 是否真能抓 KMS 画面"(带缓存)。

    bin/ffmpeg-kms 是系统 ffmpeg 的副本 + cap_sys_admin+ep(见
    scripts/enable_kms_capture.sh)。没有它就继续走 x11grab, 什么都不影响。
    """
    global _kms_probe_cache
    with _kms_probe_lock:
        if _kms_probe_cache is not None:
            return _kms_probe_cache
        dev = _kms_device()
        if not dev:
            _kms_probe_cache = (False, "no /dev/dri/cardN")
            return _kms_probe_cache
        if not os.path.exists(KMS_FFMPEG):
            _kms_probe_cache = (False, "no bin/ffmpeg-kms")
            return _kms_probe_cache
        cmd = [
            KMS_FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-vaapi_device", "/dev/dri/renderD128",
            "-f", "kmsgrab", "-device", dev, "-framerate", "30", "-i", "-",
            "-vf", "hwmap=derive_device=vaapi,scale_vaapi=w=320:h=240:format=nv12",
            "-frames:v", "2", "-f", "null", "-",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=8,
                               stdin=subprocess.DEVNULL)
            if r.returncode == 0:
                _kms_probe_cache = (True, f"kmsgrab ({dev})")
            else:
                err = (r.stderr or b"").decode(errors="replace").strip().splitlines()
                _kms_probe_cache = (False, err[-1] if err else f"rc={r.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            _kms_probe_cache = (False, str(e))
        return _kms_probe_cache


_ffq_cache = {}


def _supports_thread_queue(bin_path):
    """`-thread_queue_size` 在 ffmpeg 7 变成了 muxer 选项, 放到输入前会直接报错。

    这里用一条最小命令实测(按二进制缓存): 支持才加, 不支持就靠 ffmpeg 自己的
    线程队列 —— 实测 ffmpeg 7 不带这个参数也能跑满 60fps。
    """
    if bin_path in _ffq_cache:
        return _ffq_cache[bin_path]
    ok = False
    try:
        r = subprocess.run(
            [bin_path, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-thread_queue_size", "1", "-f", "lavfi",
             "-i", "color=c=black:s=64x64:r=1", "-frames:v", "1",
             "-f", "null", "-"],
            capture_output=True, timeout=6, stdin=subprocess.DEVNULL)
        ok = r.returncode == 0
    except (OSError, subprocess.SubprocessError):
        ok = False
    _ffq_cache[bin_path] = ok
    return ok


_hevc_probe_lock = threading.Lock()
_hevc_probe_cache = None


def probe_hevc(ffmpeg_bin="/usr/bin/ffmpeg", device="/dev/dri/renderD128"):
    """HEVC 硬编是否真的能出帧(带缓存)。

    注意: 只看 -encoders 里有没有 hevc_vaapi 不够 —— Ubuntu 22.04 的 ffmpeg 4.4
    配新版 iHD 驱动时, 编码器会以 "Encode failed: -5" 直接失败。所以这里真编两帧。
    """
    global _hevc_probe_cache
    with _hevc_probe_lock:
        if _hevc_probe_cache is not None:
            return _hevc_probe_cache
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-vaapi_device", device,
            "-f", "lavfi", "-i", "color=c=black:s=320x240:r=30",
            "-frames:v", "2",
            "-vf", "format=nv12,hwupload",
            "-c:v", "hevc_vaapi", "-profile:v", "main", "-bf", "0",
            "-f", "hevc", "-",
        ]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            if r.returncode == 0 and len(r.stdout) > 0:
                _hevc_probe_cache = (True, "hevc_vaapi")
            else:
                err = (r.stderr or b"").decode(errors="replace").strip().splitlines()
                _hevc_probe_cache = (False, err[-1] if err else f"rc={r.returncode}")
        except (OSError, subprocess.SubprocessError) as e:
            _hevc_probe_cache = (False, str(e))
        return _hevc_probe_cache


def _probe_local_webrtc(host="127.0.0.1", port=1984):
    """探测本机是否运行了 go2rtc/MediaMTX 等 WebRTC 网关(零阻塞 80ms 超时)。"""
    try:
        with socket.create_connection((host, port), timeout=0.08):
            return True
    except OSError:
        return False


def codec_level_string(out_w, out_h, fps, hevc=False):
    """给出 codec 字符串里的 Level。

    浏览器会拿这个 Level 校验解码配置: 声明低了(2880x1920@120 还写 L5.1)会被
    isConfigSupported 直接拒掉 -> 黑屏。

    注意不能只按像素率分档: 2880x1920@60 的像素率(332M/s)本来就超过 1080p120 的
    249M/s, 只按像素率判会把原画60 也抬到 L6.1。而 <=60fps 这些档位在真机上是好的,
    抬高声明反而可能让本来能解的设备拒掉。所以高刷(fps>60)单独判, 老档位一个不动。
    """
    rate = out_w * out_h * fps
    base = 1920 * 1080
    if fps > 60:
        if rate > base * 120:        # 例: 2880x1920@120 = 663M/s, 必须 L6.1
            return "hvc1.1.6.L183.90" if hevc else "avc1.64003D"
        # 例: 1920x1280@90 = 864k 宏块/秒, 仍在 L5.1(983k) 之内
        return "hvc1.1.6.L153.90" if hevc else "avc1.640033"
    if hevc:
        return "hvc1.1.6.L153.90" if rate > base * 60 else "hvc1.1.6.L123.90"
    if rate > base * 60:
        return "avc1.640033"
    return "avc1.64002A" if rate > base * 30 else "avc1.640028"


def stream_capabilities(ffmpeg_bin="/usr/bin/ffmpeg"):
    """返回服务端视频流能力与预设清单, 供 /api/stream/info 使用。"""
    vaapi_ok, vaapi_msg = probe_vaapi(ffmpeg_bin)
    kms_ok, kms_msg = probe_kmsgrab()
    hevc_ok, hevc_msg = probe_hevc(ffmpeg_bin)
    return {
        "ok": True,
        "encoder": "h264_vaapi" if vaapi_ok else "libx264",
        "kms": {"ok": kms_ok, "detail": kms_msg},
        "hevc": {"ok": hevc_ok, "detail": hevc_msg},
        "hwaccel": vaapi_ok,
        "encoderDetail": vaapi_msg,
        "formats": ["annexb", "fmp4"],
        "lowLatencyAudio": True,
        "webrtcGateway": _probe_local_webrtc(),
        "runtime": stream_runtime_status(),
        "ladder": list(PRESET_LADDER),
        "presets": {k: dict(v) for k, v in PRESETS.items()},
    }


# 帧龄上限: 曾经在这里做过"排队超过 400ms 就丢帧", 但**已撤销** ——
# 丢预测帧必须等下一个关键帧才能恢复, 而 LAN 档的 GOP 是 4 秒: 网络稍微抖一下就会
# 误判成"太旧", 然后卡住 4 秒。队列本身已有 4 帧上限 + 丢到关键帧的安全路径,
# 再由时间戳二次触发只会更糟。要再引入必须先把 GOP 降到 1 秒以内。

def build_ffmpeg_cmd(ffmpeg_bin, display, src_w, src_h, fmt="fmp4",
                     preset="mobile60", vaapi=True, vaapi_dev="/dev/dri/renderD128",
                     fps_override=None, kbps_override=None, scale_override=None,
                     lavfi_source=None, kms=False, kms_bin=None, codec="h264"):
    """构造低延迟 H.264 采集编码命令。

    lavfi_source 仅用于离线自测(如 'testsrc2=size=640x360:rate=30'), 正常传 None 走 x11grab。
    """
    p = PRESETS.get(preset, PRESETS["mobile60"])
    fps = int(fps_override or p["fps"])
    # 上限放到 120: 面板是 2880x1920@120Hz, 高刷档(实验)要真的跑满。
    # 节拍由下面的 -r 显式钉住(实测 90/120 都能稳在 ±0.5fps), 不依赖 kmsgrab 的 -framerate。
    fps = max(10, min(120, fps))
    scale = float(scale_override or p["scale"])
    scale = max(0.25, min(1.0, scale))
    kbps = int(kbps_override or p["kbps"])
    # 极弱网预设低于通用的 400 kbps 下限，按该档标称值限幅。
    kbps = max(min(400, p["kbps"]), min(40000, kbps))

    out_w = _even(src_w * scale)
    out_h = _even(src_h * scale)
    max_w = p.get("max_w")
    if max_w and out_w > max_w:
        ratio = max_w / float(out_w)
        out_w = _even(max_w)
        out_h = _even(out_h * ratio)
    gop = fps * int(p.get("gop_sec", 4))
    # 弱网档收紧峰值与 VBV 防止 I 帧冲爆 4G 基站缓冲;
    # Wi-Fi 高清档(hd/ultra/native)保留 1.5x VBR 余量保证文字持续锐利无呼吸效应。
    if p.get("tight"):
        max_kbps = int(kbps * 1.15)
        buf_kbps = max(250, int(kbps * 0.40))
    else:
        max_kbps = int(kbps * 1.5)
        buf_kbps = max(600, int(kbps * 0.75))

    bin_path = kms_bin or ffmpeg_bin
    cmd = [bin_path, "-hide_banner", "-loglevel", "error", "-nostdin",
           "-fflags", "nobuffer", "-flags", "low_delay"]
    if vaapi:
        cmd += ["-vaapi_device", vaapi_dev]

    # 关掉 ffmpeg 的码流分析(analyze): 它要读满 probesize 才肯产出第一帧, 而
    # kmsgrab 的 DRM_PRIME 包只带引用、不带像素数据, 于是它会把 20 多帧全吞掉
    # 才开始干活 —— 实测首帧要 400ms(24fps 档更是 1s), 每次切档/重连都得付一次。
    # 关掉后首帧降到 ~90ms(原来 9 帧的启动延迟变成不到 2 帧)。
    # 代价: 分析阶段建立的节拍也没了, 所以下面必须用 -r 把输出帧率钉死。
    probe_opts = ["-probesize", "32", "-analyzeduration", "0"]

    q = ["-thread_queue_size", "8"] if _supports_thread_queue(bin_path) else []
    if lavfi_source:
        cmd += ["-f", "lavfi", "-i", lavfi_source]
    elif kms:
        # 零拷贝: 直接抓 KMS 主平面(扫描输出), 帧以 DMA-BUF 形式进 VAAPI,
        # 既不用 X11 全屏拷贝, 也不用 hwupload 再传一遍。代价: 硬件光标不在
        # 主平面里(客户端自己画), 且需要 CAP_SYS_ADMIN。
        cmd += q + probe_opts + [
            "-f", "kmsgrab",
            "-device", _kms_device() or "/dev/dri/card1",
            "-framerate", str(fps),
            "-i", "-",
        ]
    else:
        cmd += q + probe_opts + [
            "-f", "x11grab",
            "-framerate", str(fps),
            "-draw_mouse", "0",
            "-video_size", f"{src_w}x{src_h}",
            "-i", display,
        ]

    if vaapi:
        # x11grab: 原始帧(bgr0)上传显存后由 scale_vaapi 在 GPU 内缩放+转 nv12。
        # kmsgrab: 帧本来就在显存(DMA-BUF), hwmap 直接导入, 连上传都省了。
        vf = (f"hwmap=derive_device=vaapi,scale_vaapi=w={out_w}:h={out_h}:format=nv12"
              if kms else
              f"hwupload,scale_vaapi=w={out_w}:h={out_h}:format=nv12")
        cmd += [
            "-vf", vf,
            "-c:v", "hevc_vaapi" if codec == "hevc" else "h264_vaapi",
            "-profile:v", "main" if codec == "hevc" else "high",
            "-rc_mode", "VBR",
            "-quality", "3",
            "-sei", "0",
            "-bf", "0",
            "-g", str(gop),
            "-b:v", f"{kbps}k",
            "-maxrate", f"{max_kbps}k",
            "-bufsize", f"{buf_kbps}k",
        ]
    else:
        vf_parts = []
        if out_w != src_w or out_h != src_h:
            vf_parts.append(f"scale={out_w}:{out_h}:flags=fast_bilinear")
        vf_parts.append("format=yuv420p")
        cmd += [
            "-vf", ",".join(vf_parts),
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-profile:v", "high",
            "-bf", "0",
            "-g", str(gop),
            "-keyint_min", str(fps),
            "-b:v", f"{kbps}k",
            "-maxrate", f"{max_kbps}k",
            "-bufsize", f"{buf_kbps}k",
        ]

    if not vaapi and fmt == "annexb" and preset in ("mobile60",):
        # 裸流解析器按单切片分帧，禁止软件编码器把一帧拆成多片。
        cmd += ["-threads:v", "1"]
    # 关掉分析后 ffmpeg 不再按采集节拍限速(kmsgrab 会一路空转到 400fps 硬编),
    # 所以显式钉住输出帧率: 实测 60fps 档稳定 60.3fps, CPU 还略降(5.9%->5.1%)。
    cmd += ["-r", str(fps), "-flush_packets", "1"]
    if fmt == "annexb":
        cmd += ["-f", "hevc" if codec == "hevc" else "h264", "-"]
    else:
        if codec == "hevc":
            cmd += ["-tag:v", "hvc1"]
        cmd += [
            "-f", "mp4",
            "-movflags", "empty_moov+default_base_moof+frag_every_frame",
            "-",
        ]
    return cmd, out_w, out_h, fps


# ---------------------------------------------------------------- 流解析器

def _read_chunk(stream, size=65536):
    """用 read1 避免 BufferedReader 攒满 64KB 才返回(消除首帧/逐帧额外延迟)。"""
    r1 = getattr(stream, "read1", None)
    return r1(size) if r1 else stream.read(size)


def _find_start_code(buf, start=0):
    """查找下一个 Annex-B 起始码 (0x000001 或 0x00000001), 返回 (pos, sc_len) 或 (-1, 0)。"""
    i = buf.find(b"\x00\x00\x01", start)
    if i == -1:
        return -1, 0
    if i > start and buf[i - 1] == 0:
        return i - 1, 4
    return i, 3


def iter_annexb_units(stream, codec="h264"):
    """把 ffmpeg 输出的 Annex-B 流切成完整 Access Unit: (frame_type, payload_bytes)。

    - 每个 Access Unit 包含该帧所需的全部 NALU (关键帧会自动把前导参数集/SEI
      和 IDR 打包在一起, 方便浏览器 VideoDecoder 直接解码)。
    - H.264: NAL 类型 = b & 0x1F, 关键帧 5, 参数集 7/8
    - HEVC : NAL 类型 = (b >> 1) & 0x3F, 关键帧 16..23(IRAP), 参数集 32/33/34
    - 在下一个帧的起始 NALU 到来时立刻产出当前帧; read1 保证零多余缓冲。
    """
    hevc = codec == "hevc"
    if hevc:
        def is_vcl(t):
            return t < 32
        prefix = (32, 33, 34, 35, 39)      # VPS/SPS/PPS/AUD/SEI
        param = (32, 33, 34)
        first_param = 32

        def is_key(t):
            return 16 <= t <= 23           # BLA_W_LP .. CRA
    else:
        def is_vcl(t):
            return t in (1, 5)
        prefix = (6, 7, 8, 9)
        param = (7, 8)
        first_param = 7

        def is_key(t):
            return t == 5

    buf = bytearray()
    cur_au = bytearray()
    cur_has_vcl = False
    cur_is_key = False
    last_sps_pps = bytearray()

    def _nal_type(nalu, sc):
        if len(nalu) <= sc:
            return 0
        b = nalu[sc]
        return (b >> 1) & 0x3F if hevc else (b & 0x1F)

    def _emit():
        nonlocal cur_au, cur_has_vcl, cur_is_key
        if not cur_au or not cur_has_vcl:
            return None
        payload = bytes(cur_au)
        ftype = FRAME_KEY if cur_is_key else FRAME_DELTA
        cur_au = bytearray()
        cur_has_vcl = False
        cur_is_key = False
        return (ftype, payload)

    while True:
        chunk = _read_chunk(stream, 65536)
        if not chunk:
            break
        buf.extend(chunk)

        pos, sc_len = _find_start_code(buf, 0)
        if pos == -1:
            if len(buf) > 4:
                del buf[:-4]
            continue
        if pos > 0:
            del buf[:pos]
            pos = 0

        while True:
            nxt, nxt_len = _find_start_code(buf, pos + sc_len)
            if nxt == -1:
                break
            nalu = bytes(buf[pos:nxt])
            nal_type = _nal_type(nalu, sc_len)

            # 当前 AU 已有 VCL 切片, 又来了新的 VCL 或参数集/AUD/SEI -> 新帧边界
            if cur_has_vcl and (is_vcl(nal_type) or nal_type in prefix):
                out = _emit()
                if out is not None:
                    yield out

            if nal_type in param:
                if nal_type == first_param:
                    last_sps_pps = bytearray(nalu)
                else:
                    last_sps_pps.extend(nalu)
            if is_key(nal_type):
                # 确保每个关键帧前都有参数集(WebCodecs 切流/恢复必备)
                if not cur_au and last_sps_pps:
                    cur_au.extend(last_sps_pps)
                cur_is_key = True
                cur_has_vcl = True
            elif is_vcl(nal_type):
                cur_has_vcl = True

            cur_au.extend(nalu)
            pos = nxt
            sc_len = nxt_len

        if pos > 0:
            del buf[:pos]

    out = _emit()
    if out is not None:
        yield out


def _fmp4_moof_is_key(moof_bytes):
    """快速检查 fMP4 moof box 中的首个 sample 是否为关键帧 (trun/tfhd sample_flags)。

    ISO BMFF 规范: sample_depends_on=2 (bit 25..24) 或 sample_is_non_sync_sample=0 (bit 16)。
    同时做保守判定: 解析不到时返回 False (仅第一个 fragment 强制视为关键帧)。
    """
    # 在 moof 内找 trun box
    idx = moof_bytes.find(b"trun")
    if idx < 4 or idx + 12 > len(moof_bytes):
        return False
    # trun header: [size:4][type:4][version:1][flags:3][sample_count:4]
    flags = int.from_bytes(moof_bytes[idx + 5:idx + 8], "big")
    off = idx + 12
    if flags & 0x000001:  # data_offset_present
        off += 4
    if flags & 0x000004:  # first_sample_flags_present
        if off + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[off:off + 4])[0]
            return (sf & 0x00010000) == 0  # sample_is_non_sync_sample == 0
    if flags & 0x000400:  # sample_flags_present (per sample)
        if flags & 0x000100:
            off += 4
        if flags & 0x000200:
            off += 4
        if off + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[off:off + 4])[0]
            return (sf & 0x00010000) == 0
    # 退回查 tfhd default_sample_flags
    tf = moof_bytes.find(b"tfhd")
    if tf >= 4 and tf + 12 <= len(moof_bytes):
        tflags = int.from_bytes(moof_bytes[tf + 5:tf + 8], "big")
        toff = tf + 12
        if tflags & 0x000001:
            toff += 8
        if tflags & 0x000002:
            toff += 4
        if tflags & 0x000008:
            toff += 4
        if tflags & 0x000010:
            toff += 4
        if tflags & 0x000020 and toff + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[toff:toff + 4])[0]
            return (sf & 0x00010000) == 0
    return False


def iter_fmp4_chunks(stream):
    """把 ffmpeg 输出的 fragmented MP4 切成 (frame_type, bytes):
      - (FRAME_INIT, ftyp + moov)
      - (FRAME_KEY / FRAME_DELTA, moof + mdat)
    """
    buf = bytearray()
    init_parts = bytearray()
    init_sent = False
    pending_moof = None
    first_frag = True

    while True:
        chunk = _read_chunk(stream, 65536)
        if not chunk:
            break
        buf.extend(chunk)

        while len(buf) >= 8:
            box_size = struct.unpack(">I", buf[:4])[0]
            box_type = bytes(buf[4:8])
            if box_size == 1:
                if len(buf) < 16:
                    break
                box_size = struct.unpack(">Q", buf[8:16])[0]
            if box_size < 8 or len(buf) < box_size:
                break
            box = bytes(buf[:box_size])
            del buf[:box_size]

            if not init_sent:
                init_parts.extend(box)
                if box_type == b"moov":
                    yield (FRAME_INIT, bytes(init_parts))
                    init_parts.clear()
                    init_sent = True
            elif box_type == b"moof":
                pending_moof = box
            elif box_type == b"mdat" and pending_moof is not None:
                is_key = first_frag or _fmp4_moof_is_key(pending_moof)
                first_frag = False
                yield (FRAME_KEY if is_key else FRAME_DELTA, pending_moof + box)
                pending_moof = None


# ---------------------------------------------------------------- X11 / XTest 直通输入

class _XFixesCursorImage(ctypes.Structure):
    _fields_ = [
        ("x", ctypes.c_short), ("y", ctypes.c_short),
        ("width", ctypes.c_ushort), ("height", ctypes.c_ushort),
        ("xhot", ctypes.c_ushort), ("yhot", ctypes.c_ushort),
        ("cursor_serial", ctypes.c_ulong),
        ("pixels", ctypes.POINTER(ctypes.c_ulong)),
        ("atom", ctypes.c_ulong),
        ("name", ctypes.c_char_p),
    ]


_TEXT_CURSOR_NAMES = frozenset(("xterm", "text", "ibeam", "vertical-text", "beam"))


def classify_cursor_is_text(width, height, xhot, yhot, pixels, name=""):
    """判断 X11 光标是否为文本输入 I-beam(竖线)光标。

    实测 Yaru / DMZ-White 主题 (24/32/48px):
      - I-beam (xterm/text): yhot_rel ∈ [0.44, 0.53], 中段宽度/高度 ∈ [0.17, 0.19]
      - 箭头 (left_ptr)    : yhot_rel ∈ [0.05, 0.10], 中段宽度/高度 ∈ [0.45, 0.47]
      - 手型 (pointer/hand): yhot_rel ∈ [0.12, 0.18], 中段宽度/高度 ∈ [0.70, 0.85]
    两者完全无重叠, 准确率极高。
    """
    if name and name.lower() in _TEXT_CURSOR_NAMES:
        return True
    if not width or not height or not pixels:
        return False
    rows = []
    for y in range(height):
        row_off = y * width
        xmin, xmax = width, -1
        for x in range(width):
            if (pixels[row_off + x] >> 24) > 128:
                if x < xmin:
                    xmin = x
                if x > xmax:
                    xmax = x
        if xmax >= xmin:
            rows.append((y, xmax - xmin + 1))
    if not rows:
        return False
    y0, y1 = rows[0][0], rows[-1][0]
    bh = y1 - y0 + 1
    if bh < 10:
        return False
    yhot_rel = (yhot - y0) / float(bh)
    if not (0.30 <= yhot_rel <= 0.70):
        return False
    lo = y0 + bh * 0.25
    hi = y0 + bh * 0.75
    mid = [rw for (y, rw) in rows if lo <= y <= hi]
    if not mid:
        return False
    avg_mid_w = sum(mid) / float(len(mid))
    return (avg_mid_w / float(bh)) <= 0.28


class X11Injector:
    """基于 ctypes(libX11 + libXtst + libXfixes) 的亚毫秒级 X11 键鼠注入与光标识别器。

    相比每次起 xdotool 子进程(~15ms) 或走 x11vnc 轮询(~10-25ms),
    直接调 XTestFakeMotionEvent / XTestFakeButtonEvent / XTestFakeKeyEvent
    耗时 < 0.5ms, 且支持归一化坐标精确映射真实屏幕像素。
    """

    def __init__(self, display_name=":0"):
        self.display_name = display_name
        self._lock = threading.Lock()
        self._x11 = None
        self._xtst = None
        self._xfixes = None
        self._dpy = None
        self._screen_w = 0
        self._screen_h = 0
        self._last_cursor_serial = None
        self._last_cursor_text = False

    def _ensure(self):
        if self._dpy:
            return True
        try:
            x11_path = ctypes.util.find_library("X11")
            xtst_path = ctypes.util.find_library("Xtst")
            if not x11_path or not xtst_path:
                return False
            x11 = ctypes.CDLL(x11_path)
            xtst = ctypes.CDLL(xtst_path)

            x11.XOpenDisplay.argtypes = [ctypes.c_char_p]
            x11.XOpenDisplay.restype = ctypes.c_void_p
            x11.XCloseDisplay.argtypes = [ctypes.c_void_p]
            x11.XDefaultScreen.argtypes = [ctypes.c_void_p]
            x11.XDefaultScreen.restype = ctypes.c_int
            x11.XDisplayWidth.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayWidth.restype = ctypes.c_int
            x11.XDisplayHeight.argtypes = [ctypes.c_void_p, ctypes.c_int]
            x11.XDisplayHeight.restype = ctypes.c_int
            x11.XKeysymToKeycode.argtypes = [ctypes.c_void_p, ctypes.c_ulong]
            x11.XKeysymToKeycode.restype = ctypes.c_ubyte
            x11.XFlush.argtypes = [ctypes.c_void_p]
            x11.XFree.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.argtypes = [ctypes.c_void_p]
            x11.XDefaultRootWindow.restype = ctypes.c_ulong
            x11.XQueryPointer.argtypes = [
                ctypes.c_void_p, ctypes.c_ulong,
                ctypes.POINTER(ctypes.c_ulong), ctypes.POINTER(ctypes.c_ulong),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int),
                ctypes.POINTER(ctypes.c_uint),
            ]
            x11.XQueryPointer.restype = ctypes.c_int

            xfixes_path = ctypes.util.find_library("Xfixes")
            xfixes = None
            if xfixes_path:
                try:
                    xfixes = ctypes.CDLL(xfixes_path)
                    xfixes.XFixesGetCursorImage.argtypes = [ctypes.c_void_p]
                    xfixes.XFixesGetCursorImage.restype = ctypes.POINTER(_XFixesCursorImage)
                except OSError:
                    xfixes = None

            xtst.XTestFakeMotionEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_int, ctypes.c_int, ctypes.c_int, ctypes.c_ulong
            ]
            xtst.XTestFakeButtonEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong
            ]
            xtst.XTestFakeKeyEvent.argtypes = [
                ctypes.c_void_p, ctypes.c_uint, ctypes.c_int, ctypes.c_ulong
            ]

            dpy = x11.XOpenDisplay(self.display_name.encode() if self.display_name else None)
            if not dpy:
                return False
            scr = x11.XDefaultScreen(dpy)
            self._x11 = x11
            self._xtst = xtst
            self._xfixes = xfixes
            self._dpy = dpy
            self._screen_w = x11.XDisplayWidth(dpy, scr)
            self._screen_h = x11.XDisplayHeight(dpy, scr)
            return True
        except OSError:
            return False

    def close(self):
        with self._lock:
            if self._dpy and self._x11:
                try:
                    self._x11.XCloseDisplay(self._dpy)
                except Exception:
                    pass
            self._dpy = None

    def _to_px(self, fx, fy):
        w = max(1, self._screen_w)
        h = max(1, self._screen_h)
        x = max(0, min(w - 1, int(round(float(fx) * (w - 1)))))
        y = max(0, min(h - 1, int(round(float(fy) * (h - 1)))))
        return x, y

    def move(self, fx, fy):
        with self._lock:
            if not self._ensure():
                return False
            x, y = self._to_px(fx, fy)
            self._xtst.XTestFakeMotionEvent(self._dpy, -1, x, y, 0)
            self._x11.XFlush(self._dpy)
            return True

    def pointer(self):
        """真实指针的归一化位置 (fx, fy); 拿不到返回 None。

        客户端自己画光标后, 位置必须跟电脑上真正的指针一致 —— 别人动一下鼠标、
        或者归一化坐标有半像素偏差, 都能靠这条 10Hz 的回报纠正回来。
        """
        with self._lock:
            if not self._ensure():
                return None
            try:
                root = ctypes.c_ulong()
                child = ctypes.c_ulong()
                rx, ry = ctypes.c_int(), ctypes.c_int()
                wx, wy = ctypes.c_int(), ctypes.c_int()
                mask = ctypes.c_uint()
                ok = self._x11.XQueryPointer(
                    self._dpy, self._x11.XDefaultRootWindow(self._dpy),
                    ctypes.byref(root), ctypes.byref(child),
                    ctypes.byref(rx), ctypes.byref(ry),
                    ctypes.byref(wx), ctypes.byref(wy), ctypes.byref(mask))
                if not ok:
                    return None
                w = max(2, self._screen_w)
                h = max(2, self._screen_h)
                return (min(1.0, max(0.0, rx.value / (w - 1))),
                        min(1.0, max(0.0, ry.value / (h - 1))))
            except Exception:
                return None

    def button(self, btn, down, fx=None, fy=None):
        with self._lock:
            if not self._ensure():
                return False
            if fx is not None and fy is not None:
                x, y = self._to_px(fx, fy)
                self._xtst.XTestFakeMotionEvent(self._dpy, -1, x, y, 0)
            self._xtst.XTestFakeButtonEvent(self._dpy, int(btn), 1 if down else 0, 0)
            self._x11.XFlush(self._dpy)
            return True

    def wheel(self, dx=0, dy=0, fx=None, fy=None):
        with self._lock:
            if not self._ensure():
                return False
            if fx is not None and fy is not None:
                x, y = self._to_px(fx, fy)
                self._xtst.XTestFakeMotionEvent(self._dpy, -1, x, y, 0)
            # X11 滚轮按键: 4=上, 5=下, 6=左, 7=右
            if dy:
                btn = 5 if dy > 0 else 4
                steps = min(8, abs(int(dy)))
                for _ in range(steps):
                    self._xtst.XTestFakeButtonEvent(self._dpy, btn, 1, 0)
                    self._xtst.XTestFakeButtonEvent(self._dpy, btn, 0, 0)
            if dx:
                btn = 7 if dx > 0 else 6
                steps = min(8, abs(int(dx)))
                for _ in range(steps):
                    self._xtst.XTestFakeButtonEvent(self._dpy, btn, 1, 0)
                    self._xtst.XTestFakeButtonEvent(self._dpy, btn, 0, 0)
            self._x11.XFlush(self._dpy)
            return True

    def key(self, keysym, down):
        with self._lock:
            if not self._ensure():
                return False
            kc = self._x11.XKeysymToKeycode(self._dpy, int(keysym))
            if not kc:
                return False
            self._xtst.XTestFakeKeyEvent(self._dpy, int(kc), 1 if down else 0, 0)
            self._x11.XFlush(self._dpy)
            return True

    def is_text_cursor(self):
        """查询当前远端 X11 光标是否为文本输入 I-beam(带 cursor_serial 缓存, 耗时 <0.2ms)。"""
        with self._lock:
            if not self._ensure() or not self._xfixes:
                return False
            img = self._xfixes.XFixesGetCursorImage(self._dpy)
            if not img:
                return False
            try:
                c = img.contents
                serial = c.cursor_serial
                if serial and serial == self._last_cursor_serial:
                    return self._last_cursor_text
                name = c.name.decode("utf-8", errors="ignore") if c.name else ""
                is_txt = classify_cursor_is_text(
                    c.width, c.height, c.xhot, c.yhot, c.pixels, name
                )
                self._last_cursor_serial = serial
                self._last_cursor_text = is_txt
                return is_txt
            finally:
                self._x11.XFree(img)


# ---------------------------------------------------------------- WebSocket 桥接

def _eco_congested(state, now):
    # 本机反代能很快收下数据，只有手机反馈能看见中继之后的积压。
    # 反馈中断时恢复正常发送，避免旧样本长期锁住低帧率。
    return (state["preset"] == "eco" and state["client_age_ms"] > 1500
            and now - state["client_age_at"] < 4)


def ws_stream_bridge(ws, ffmpeg_bin, x_env_fn, screen_size_fn, audit_fn=None,
                     fmt="fmp4", preset="mobile60", codec="h264"):
    """单个 /ws/stream 连接的完整生命周期:
      - 服务端 -> 客户端: 硬件编码 H.264 二进制帧 ([type:1B][ts_ms:8B][payload]) + JSON 元数据
      - 客户端 -> 服务端: JSON 键鼠输入(直通 XTest)与动态清晰度切换
    """
    fmt = "annexb" if fmt == "annexb" else "fmp4"
    cur_preset = preset if preset in PRESETS else "mobile60"
    env = x_env_fn()
    display = env.get("DISPLAY") or ":0"
    src_w, src_h = screen_size_fn()
    if src_w <= 0 or src_h <= 0:
        try:
            ws.send_text(json.dumps({"t": "err", "d": "无法获取 X11 屏幕分辨率"}))
        except OSError:
            pass
        ws.close()
        return

    vaapi_ok, vaapi_detail = probe_vaapi(ffmpeg_bin)
    kms_ok, _ = probe_kmsgrab()
    use_kms = bool(kms_ok and vaapi_ok)
    hevc_ok, _ = probe_hevc(ffmpeg_bin)
    use_hevc = bool(codec == "hevc" and hevc_ok and vaapi_ok)
    injector = X11Injector(display)
    stop = threading.Event()
    restart_ev = threading.Event()
    cfg_lock = threading.Lock()
    state = {
        "target_preset": cur_preset,  # 用户选择的上限档位
        "preset": cur_preset,         # 当前实际编码档位(弱网时自动逐级下探)
        "proc": None,
        "sent_win": 0,
        "drop_win": 0,
        "client_age_ms": 0.0,         # 手机端实测的真实端到端画面延迟(穿透 tailscale serve 反代)
        "client_age_at": 0.0,
        "last_switch_at": time.monotonic(),
        # 当前编码帧率: 指针采样率跟着它走(高刷档 120Hz, 其余 60Hz)
        "fps": int(PRESETS.get(cur_preset, PRESETS["mobile60"])["fps"]),
    }

    # 队列上限 4 帧 + 内核 TCP_NOTSENT_LOWAT=32KB: 吸收轻微抖动同时消除内核兆级缓冲堆积
    frame_q = queue.Queue(maxsize=4)
    drop_until_key = False

    try:
        ws.sock.settimeout(20)
        # 在途预算固定 32KB(按一帧算的实验已撤销: 低码率档压到 8KB 后发送更频繁地
        # 阻塞, 反而更容易抖; 这条要改必须先在真实弱网上量过)
        if hasattr(socket, "TCP_NOTSENT_LOWAT"):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 32768)
        ws.sock.setsockopt(socket.SOL_SOCKET, socket.SO_SNDBUF, 131072)
    except OSError:
        pass

    # 本会话**自己拉起过**的 ffmpeg(切档会换新的)。
    # 为什么不能只杀 state["proc"]: 淘汰旧会话的 _teardown 是异步线程, 可能在新会话已经
    # 登记自己的 proc **之后**才跑, 于是把新会话的 ffmpeg 杀掉 -> 新流秒断 -> 客户端再连
    # 一次(表现为刷新页面后 2 秒内连两次, 每次都重启编码器)。这里改成"只杀自己拉起的"。
    owned = []

    def _kill_proc():
        with cfg_lock:
            procs = list(owned)
            owned.clear()
            if state.get("proc") in procs:
                state["proc"] = None
        for proc in procs:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass

    def _teardown():
        stop.set()
        _kill_proc()
        try:
            ws.alive = False
            ws.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # 关键: 绝不在持锁期间调 old_td()! 先在锁内摘出待淘汰会话, 释放锁后再异步清理,
    # 彻底杜绝 _stream_sessions_lock 死锁导致后续 /ws/stream 全部卡死。
    evict = []
    with _stream_sessions_lock:
        _stream_sessions.append(_teardown)
        while len(_stream_sessions) > MAX_STREAM_SESSIONS:
            evict.append(_stream_sessions.pop(0))
    for old_td in evict:
        threading.Thread(target=old_td, name="stream-evict", daemon=True).start()

    def _drain_queue():
        while not frame_q.empty():
            try:
                frame_q.get_nowait()
            except queue.Empty:
                break

    def _enqueue(ftype, ts_ms, payload):
        nonlocal drop_until_key
        item = (ftype, ts_ms, payload)
        if ftype == FRAME_INIT:
            drop_until_key = False
            _drain_queue()
            try:
                frame_q.put_nowait(item)
            except queue.Full:
                pass
            return
        if ftype == FRAME_KEY:
            drop_until_key = False
        elif drop_until_key:
            # H.264 铁律: 同一个 GOP 里一旦丢过 P 帧, 后续 P 帧缺少参考帧只会卡死手机硬解,
            # 必须整段丢弃直到下一个 IDR 关键帧到来!
            with cfg_lock:
                state["drop_win"] += 1
            return

        if frame_q.full():
            if ftype == FRAME_DELTA:
                # 队列已满且来的是 P 帧 -> 丢弃并标记 drop_until_key, 等下一个关键帧干净恢复
                drop_until_key = True
                with cfg_lock:
                    state["drop_win"] += 1
                return
            # 来的是关键帧: 清掉旧 GOP 的残留帧(保留 INIT), 立刻放入新关键帧
            kept = []
            dropped = 0
            while not frame_q.empty():
                try:
                    old = frame_q.get_nowait()
                except queue.Empty:
                    break
                if old[0] == FRAME_INIT:
                    kept.append(old)
                else:
                    dropped += 1
            for k in kept:
                try:
                    frame_q.put_nowait(k)
                except queue.Full:
                    break
            if dropped:
                with cfg_lock:
                    state["drop_win"] += dropped
        try:
            frame_q.put_nowait(item)
        except queue.Full:
            if ftype == FRAME_DELTA:
                drop_until_key = True
            with cfg_lock:
                state["drop_win"] += 1

    def _capture_loop():
        nonlocal src_w, src_h, drop_until_key, use_kms
        fast_fails = 0
        while not stop.is_set():
            restart_ev.clear()
            drop_until_key = False
            _drain_queue()
            started_at = time.monotonic()
            with cfg_lock:
                pr = state["preset"]
                target_pr = state["target_preset"]
            cmd, out_w, out_h, fps = build_ffmpeg_cmd(
                ffmpeg_bin, display, src_w, src_h,
                fmt=fmt, preset=pr, vaapi=vaapi_ok,
                kms=use_kms, kms_bin=KMS_FFMPEG,
                codec="hevc" if use_hevc else "h264",
            )
            try:
                # stderr 必须丢弃(DEVNULL): 以前用 PIPE 但从未读取, 日志一满 64KB 管道就会把 ffmpeg 卡死
                # preexec_fn=_set_pdeathsig: 父进程意外崩溃时内核自动清理子 ffmpeg, 绝不留孤儿进程
                proc = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                    env=env, bufsize=65536, preexec_fn=_set_pdeathsig,
                )
            except OSError as e:
                try:
                    ws.send_text(json.dumps({"t": "err", "d": f"启动编码器失败: {e}"}))
                except OSError:
                    pass
                stop.set()
                return

            # 原子登记: 若 Popen 期间已收到切档或关闭信号, 立刻杀掉刚拉起的 proc 绝不残留双 ffmpeg
            abort_spawn = False
            with cfg_lock:
                if stop.is_set() or restart_ev.is_set():
                    abort_spawn = True
                else:
                    prev_proc = state["proc"]
                    state["proc"] = proc
                    owned.append(proc)          # 只认本会话拉起的进程
                    state["fps"] = fps
                    # 切档时杀掉本会话的上一个 ffmpeg; 别的会话的进程绝不碰
                    if prev_proc is not None and prev_proc is not proc and prev_proc in owned:
                        try:
                            prev_proc.kill()
                        except Exception:
                            pass
            if abort_spawn:
                try:
                    proc.kill()
                    proc.wait(timeout=1.0)
                except Exception:
                    pass
                continue

            if audit_fn:
                audit_fn("stream", f"启动 {fmt} {pr} {out_w}x{out_h}@{fps}fps "
                                   f"({'hevc_vaapi' if use_hevc else 'h264_vaapi' if vaapi_ok else 'libx264'}, "
                                   f"{'kmsgrab' if use_kms else 'x11grab'})")
            try:
                ws.send_text(json.dumps({
                    "t": "meta",
                    "fmt": fmt,
                    "preset": pr,
                    "targetPreset": target_pr,
                    "autoScaled": pr != target_pr,
                    "w": out_w,
                    "h": out_h,
                    "srcW": src_w,
                    "srcH": src_h,
                    "fps": fps,
                    "encoder": ("hevc_vaapi" if use_hevc
                                else "h264_vaapi" if vaapi_ok else "libx264"),
                    "codec": codec_level_string(out_w, out_h, fps, hevc=use_hevc),
                    "source": "kms" if use_kms else "x11",
                }))
            except OSError:
                stop.set()
                _kill_proc()
                return

            if fmt == "annexb":
                parser = ((lambda f: iter_annexb_units(f, "hevc")) if use_hevc
                          else iter_annexb_units)
            else:
                parser = iter_fmp4_chunks
            try:
                for ftype, payload in parser(proc.stdout):
                    if stop.is_set() or restart_ev.is_set():
                        break
                    _enqueue(ftype, int(time.time() * 1000), payload)
            except Exception:
                pass
            finally:
                _kill_proc()

            if stop.is_set():
                break
            if not restart_ev.is_set():
                # 防止异常退出时一秒内空转重启十次打满核显
                lived = time.monotonic() - started_at
                fast_fails = (fast_fails + 1) if lived < 1.0 else 0
                if fast_fails >= 3:
                    try:
                        ws.send_text(json.dumps({"t": "err", "d": "编码器连续异常退出，请切回 VNC 或重试"}))
                    except OSError:
                        pass
                    stop.set()
                    break
                if use_kms and fast_fails >= 2:
                    # KMS 这条路挂了(权限被收走/分辨率切换/MST 之类), 悄悄退回 x11grab,
                    # 不让用户看到一个连不上的桌面。
                    use_kms = False
                    if audit_fn:
                        audit_fn("stream", "kmsgrab 采集失败, 回退 x11grab")
                time.sleep(0.6)
                nw, nh = screen_size_fn()
                if nw > 0 and nh > 0:
                    src_w, src_h = nw, nh
            else:
                fast_fails = 0

    def _send_loop():
        wait_key = False
        try:
            while not stop.is_set():
                try:
                    ftype, ts_ms, payload = frame_q.get(timeout=0.5)
                except queue.Empty:
                    continue
                # 已到最低档仍积压时，只发每秒的关键帧让链·排空。
                # 丢过预测帧后，即使反馈好转也必须等下一关键帧再恢复。
                if ftype == FRAME_KEY:
                    wait_key = False
                elif ftype == FRAME_DELTA:
                    with cfg_lock:
                        wait_key = wait_key or _eco_congested(state, time.monotonic())
                    if wait_key:
                        continue
                ws.send_started = time.monotonic()
                try:
                    ws.send_binary(FRAME_HDR.pack(ftype, ts_ms) + payload)
                    ws.last_send_ms = (time.monotonic() - ws.send_started) * 1000
                    ws.last_send_at = time.monotonic()
                    last_activity[0] = time.time()   # 发出去就说明连接活着
                    with cfg_lock:
                        state["sent_win"] += 1
                finally:
                    ws.send_started = None
        except Exception:
            stop.set()

    def _recv_loop():
        last_cur_text = None

        def _push_cursor_state():
            nonlocal last_cur_text
            # 直接以 XFixesGetCursorImage 识别真实光标是否为 I-beam 文本竖线:
            # Electron/Antigravity 在部分会话下不绑定 fcitx, 不能用 fcitx-remote==0 一刀切挡掉。
            cur = injector.is_text_cursor()
            if cur != last_cur_text:
                last_cur_text = cur
                try:
                    ws.send_text(json.dumps({"t": "cur", "text": 1 if cur else 0}))
                except OSError:
                    pass

        try:
            while not stop.is_set():
                op, payload = ws.recv_message()
                last_activity[0] = time.time()       # 收到任何帧(含 pong)都算活着
                if op != 0x1 or not payload:
                    continue
                try:
                    msg = json.loads(payload.decode("utf-8"))
                except (UnicodeDecodeError, ValueError):
                    continue
                t = msg.get("t")
                if t == "m":
                    # 移动鼠标绝不推送 text=1, 避免 touchstart 悬停只读文字/按钮抢先置 true
                    injector.move(msg.get("x", 0.5), msg.get("y", 0.5))
                elif t == "b":
                    injector.button(
                        msg.get("btn", 1), bool(msg.get("down", 1)),
                        msg.get("x"), msg.get("y"),
                    )
                    if not msg.get("down", 1):
                        time.sleep(0.05)
                        _push_cursor_state()
                elif t == "c":
                    # 原子点击后等 50ms 让应用切换焦点/光标, 再做 I-beam + fcitx 双重判定
                    btn = msg.get("btn", 1)
                    injector.button(btn, True, msg.get("x"), msg.get("y"))
                    injector.button(btn, False)
                    time.sleep(0.05)
                    _push_cursor_state()
                elif t == "w":
                    injector.wheel(
                        msg.get("dx", 0), msg.get("dy", 0),
                        msg.get("x"), msg.get("y"),
                    )
                elif t == "k":
                    injector.key(msg.get("ks", 0), bool(msg.get("down", 1)))
                elif t == "age":
                    # 手机端每秒回报估算帧龄, 解决 tailscale serve 反代隐藏本机 send_ms 的盲区
                    try:
                        age = float(msg.get("ms", 0))
                    except (TypeError, ValueError):
                        age = 0.0
                    with cfg_lock:
                        state["client_age_ms"] = max(0.0, age)
                        state["client_age_at"] = time.monotonic()
                elif t in ("cfg", "idr"):
                    # 锁内只更新状态并取出当前进程。_kill_proc 会再次拿锁，
                    # 在这里调用会让请求关键帧、切档和后续清理一起卡住。
                    now = time.monotonic()
                    with cfg_lock:
                        if t == "cfg":
                            np = msg.get("preset")
                            if np not in PRESETS or np == state["preset"]:
                                continue
                            state["target_preset"] = state["preset"] = np
                        elif now - state["last_switch_at"] < 6.0:
                            continue
                        state["last_switch_at"] = now
                        restart_ev.set()
                        proc = state["proc"]
                    # 等待与回收由采集线程的 finally 负责，不能误杀新进程。
                    if proc is not None:
                        try:
                            proc.kill()
                        except ProcessLookupError:
                            pass
        except Exception:
            stop.set()

    # 存活判据: **任何往来**都算活着 —— 收到任何帧(pong/输入/心跳)或本端发送成功。
    # 教训: 原来只看 WS pong(40s 无 pong 就断)。浏览器对服务端 ping 的 pong 回执并不可靠,
    # 服务端于是每 40 秒主动断一次流, 客户端重连 -> ffmpeg 重启 -> 画面"一时糊一时清晰"。
    last_activity = [time.time()]

    def _hb_loop():
        # 纯心跳保活: 每 5 秒发一次 WS ping(只是为了穿过中间设备的空闲超时, 不做判据)。
        # 60 秒完全没有任何往来(既没收到东西, 也没发出去东西)才认为连接死了。
        while not stop.is_set():
            if stop.wait(5):
                return
            if not ws.alive:
                stop.set()
                return
            idle = time.time() - last_activity[0]
            if idle > 60:
                if audit_fn:
                    with cfg_lock:
                        _p = state.get("proc")
                    audit_fn("stream", f"{idle:.0f}s 无任何往来, 断开视频流(pid={getattr(_p, 'pid', '-')})")
                stop.set()
                return
            ws.ping()

    def _pointer_loop():
        # 采样真实指针, 给客户端画光标用(光标不再烤进画面)。
        # 采样率跟随当前视频帧率: 120fps 画面配 60Hz 光标会明显发跳(光标看起来像
        # 半步一顿), 所以高刷档提到 120Hz。成本: XQueryPointer 实测 75µs/次, 120Hz
        # 约 0.9% 单核; 消息本身 ~40 字节 = 4.8KB/s, 相对几十 Mbps 的码率可忽略。
        # 指针没动就不发, 静止时仍是 0 条/秒。
        nxt = time.monotonic()
        last = None
        interval = 1.0 / 60.0
        while not stop.is_set():
            with cfg_lock:
                fps = int(state.get("fps") or 60)
            interval = 1.0 / (120.0 if fps > 60 else 60.0)
            p = injector.pointer()
            if p and p != last:            # 指针没动就不发: 静止时 0 条/秒
                last = p
                try:
                    ws.send_text(json.dumps({"t": "ptr", "s": int(time.time() * 1000),
                                             "x": round(p[0], 4), "y": round(p[1], 4)}))
                except OSError:
                    return
            nxt += interval
            delay = nxt - time.monotonic()
            if delay > 0:
                if stop.wait(delay):
                    return
            else:
                nxt = time.monotonic()

    threads = [
        threading.Thread(target=_pointer_loop, name="stream-ptr", daemon=True),
        threading.Thread(target=_capture_loop, name="stream-cap", daemon=True),
        threading.Thread(target=_send_loop, name="stream-tx", daemon=True),
        threading.Thread(target=_recv_loop, name="stream-rx", daemon=True),
        threading.Thread(target=_hb_loop, name="stream-hb", daemon=True),
    ]
    for th in threads:
        th.start()

    stop.wait()
    with _stream_sessions_lock:
        if _teardown in _stream_sessions:
            _stream_sessions.remove(_teardown)
    _teardown()
    for th in threads:
        th.join(timeout=2)
    injector.close()
    ws.close()


# ---------------------------------------------------------------- 超低延迟 WebAudio PCM 音频流

AUDIO_SAMPLE_RATE = 24000
AUDIO_CHANNELS = 1
# 20ms 一包: 24000 * 0.02 * 2 bytes = 960 bytes (仅 48KB/s, 4G/5G 极省流量)
AUDIO_CHUNK_BYTES = int(AUDIO_SAMPLE_RATE * 0.02) * AUDIO_CHANNELS * 2


_audio_sessions_lock = threading.Lock()
_audio_sessions = []


# ---- Opus 音频(可选通道) ----
# 为什么值得: 现在 PCM 是 24kHz 单声道 16bit = 384kbps, 而语音用 Opus 64k 就够,
# 弱网下这是 6 倍的差别。代价是客户端要用 WebCodecs AudioDecoder 解码, 所以它只是
# **可选通道**: 客户端声明支持且服务端有 libopus 才走, 任何一侧不满足就退回 PCM。
AUDIO_OPUS_RATE = 48000
AUDIO_OPUS_BITRATE = "64k"
AUDIO_OPUS_FRAME_MS = 20

_opus_probe_lock = threading.Lock()
_opus_probe_cache = None


def probe_libopus(ffmpeg_bin="/usr/bin/ffmpeg"):
    """这个 ffmpeg 有没有 libopus 编码器(带缓存)。真的编一帧, 不只看 -encoders。"""
    global _opus_probe_cache
    with _opus_probe_lock:
        if _opus_probe_cache is not None:
            return _opus_probe_cache
        cmd = [ffmpeg_bin, "-hide_banner", "-loglevel", "error", "-nostdin",
               "-f", "lavfi", "-i", "anullsrc=r=48000:cl=mono",
               "-t", "0.1", "-c:a", "libopus", "-b:a", AUDIO_OPUS_BITRATE,
               "-f", "rtp", "-payload_type", "111", "rtp://127.0.0.1:9"]
        try:
            r = subprocess.run(cmd, capture_output=True, timeout=10,
                               stdin=subprocess.DEVNULL)
            # 端口 9 发不出去会让 ffmpeg 报网络错, 这里只看"编码器能不能初始化":
            err = (r.stderr or b"").decode(errors="replace")
            ok = "libopus" not in err and "Unknown encoder" not in err
            _opus_probe_cache = (ok, "libopus" if ok else (err.strip().splitlines() or ["无 libopus"])[-1])
        except (OSError, subprocess.SubprocessError) as e:
            _opus_probe_cache = (False, str(e))
        return _opus_probe_cache


def strip_rtp(pkt):
    """从 RTP 包里取出 Opus 载荷(失败返回 None)。

    只需要处理 RFC3550 固定头: 12 字节 + CSRC(每个 4 字节) + 可选扩展 + 可选 padding。
    Opus 在 RTP 里没有分片(20ms 一包), 所以一个 RTP 包 = 一个完整 Opus 帧。
    """
    if not pkt or len(pkt) < 13:
        return None
    b0 = pkt[0]
    if (b0 >> 6) != 2:                       # version 必须是 2
        return None
    cc = b0 & 0x0F
    off = 12 + cc * 4
    if b0 & 0x10:                            # 头部扩展
        if len(pkt) < off + 4:
            return None
        ext_words = int.from_bytes(pkt[off + 2:off + 4], "big")
        off += 4 + ext_words * 4
    end = len(pkt)
    if b0 & 0x20:                            # padding
        pad = pkt[-1]
        end = len(pkt) - pad
    if off >= end:
        return None
    return pkt[off:end]


def ws_audio_low_bridge(ws, ffmpeg_bin, audio_pick_fn, audit_fn=None, mode="sys",
                        x_env_fn=None, page_seen=None, codec="pcm"):
    """超低延迟音频流 (/ws/audio-low, 支持 sys 扬声器回环 & mic 麦克风):
    绕开浏览器 <audio> ~5 秒直播缓冲, 直接经 WebSocket 推送 20ms s16le PCM 包,
    前端用 WebAudio AudioBufferSourceNode 维护 60~120ms 抖动缓冲, 延迟从 5s 降到 ~80ms。
    """
    kind, src, err_hint = audio_pick_fn(mode)
    if not src:
        default_err = "没有可用的麦克风(设备可能被占用/未初始化), 无法收音" if mode == "mic" else "找不到可用的系统音频回环源"
        msg = err_hint if isinstance(err_hint, str) and err_hint else default_err
        try:
            ws.send_text(json.dumps({"t": "err", "d": msg}))
        except OSError:
            pass
        ws.close()
        return

    # Opus 只在两端都满足时启用; 任何一侧不满足就安静地退回 PCM(行为不变)。
    use_opus = bool(codec == "opus" and probe_libopus(ffmpeg_bin)[0])
    udp = None
    if use_opus:
        # 用 RTP 只是为了"拿到 Opus 包边界": ffmpeg 没有裸 Opus 输出, Ogg 又要攒页。
        # 收端是回环 UDP, 一个 RTP 包正好是一个 20ms 帧。
        udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        udp.bind(("127.0.0.1", 0))
        udp.settimeout(0.5)
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-f", kind, "-fragment_size", str(AUDIO_CHUNK_BYTES),
            "-i", src,
            "-ac", "1", "-ar", str(AUDIO_OPUS_RATE),
            "-c:a", "libopus", "-b:a", AUDIO_OPUS_BITRATE,
            "-frame_duration", str(AUDIO_OPUS_FRAME_MS), "-application", "lowdelay",
            "-f", "rtp", "-payload_type", "111",
            "rtp://127.0.0.1:%d?pkt_size=1200" % udp.getsockname()[1],
        ]
    else:
        cmd = [
            ffmpeg_bin, "-hide_banner", "-loglevel", "error",
            "-fflags", "nobuffer", "-flags", "low_delay",
            "-f", kind, "-fragment_size", str(AUDIO_CHUNK_BYTES),
            "-i", src,
            "-ac", str(AUDIO_CHANNELS),
            "-ar", str(AUDIO_SAMPLE_RATE),
            "-f", "s16le", "-",
        ]
    env = x_env_fn() if x_env_fn else None
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                env=env, bufsize=AUDIO_CHUNK_BYTES * 2,
                                preexec_fn=_set_pdeathsig)
    except OSError as e:
        try:
            ws.send_text(json.dumps({"t": "err", "d": f"启动低延迟音频失败: {e}"}))
        except OSError:
            pass
        ws.close()
        return

    if audit_fn:
        audit_fn("audio", f"低延迟音频流启动({mode}) {kind}:{src} " +
                 (f"Opus {AUDIO_OPUS_BITRATE}/{AUDIO_OPUS_RATE}Hz" if use_opus
                  else f"{AUDIO_SAMPLE_RATE}Hz PCM"))

    stop = threading.Event()
    aq = queue.Queue(maxsize=6)  # 最多缓存 120ms, 拥堵直接丢旧包保同步

    def _teardown():
        stop.set()
        try:
            proc.kill()
            proc.wait(timeout=1.0)
        except Exception:
            pass
        if udp is not None:
            try:
                udp.close()
            except OSError:
                pass
        try:
            ws.alive = False
            ws.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    # 单活跃低延迟音频会话: 刷新/开关时异步清掉旧音频 ffmpeg(锁外执行绝不死锁)
    evict = []
    with _audio_sessions_lock:
        _audio_sessions.append(_teardown)
        while len(_audio_sessions) > 1:
            evict.append(_audio_sessions.pop(0))
    for old_td in evict:
        threading.Thread(target=old_td, name="audio-evict", daemon=True).start()

    try:
        ws.sock.settimeout(30)
        if hasattr(socket, "TCP_NOTSENT_LOWAT"):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 16384)
        ws.send_text(json.dumps({
            "t": "meta",
            "codec": "opus" if use_opus else "pcm",
            "sampleRate": AUDIO_OPUS_RATE if use_opus else AUDIO_SAMPLE_RATE,
            "channels": 1 if use_opus else AUDIO_CHANNELS,
            "fmt": "opus" if use_opus else "s16le",
            "frameMs": AUDIO_OPUS_FRAME_MS if use_opus else 20,
        }))
    except OSError:
        stop.set()

    def _cap():
        if use_opus:
            # 一个 RTP 包 = 一个完整 Opus 帧; 收不到就让 ffmpeg 继续, 不重传(音频丢一帧无所谓)。
            try:
                while not stop.is_set():
                    try:
                        pkt, _addr = udp.recvfrom(2048)
                    except socket.timeout:
                        continue
                    payload = strip_rtp(pkt)
                    if not payload:
                        continue
                    if aq.full():
                        try:
                            aq.get_nowait()      # 丢最旧的, 保证不累积延迟
                        except queue.Empty:
                            pass
                    try:
                        aq.put_nowait(payload)
                    except queue.Full:
                        pass
            except Exception:
                pass
            finally:
                stop.set()
            return
        # s16le 每采样 2 字节: read1 偶发返回奇数字节时必须保留 1 字节尾数到下一包,
        # 否则后续全部采样字节错位会变成刺耳白噪音!
        carry = b""
        try:
            while not stop.is_set():
                raw = _read_chunk(proc.stdout, AUDIO_CHUNK_BYTES * 2)
                if not raw:
                    break
                data = carry + raw if carry else raw
                if len(data) & 1:
                    carry = data[-1:]
                    data = data[:-1]
                else:
                    carry = b""
                if not data:
                    continue
                if aq.full():
                    try:
                        aq.get_nowait()
                    except queue.Empty:
                        pass
                try:
                    aq.put_nowait(data)
                except queue.Full:
                    pass
        except Exception:
            pass
        finally:
            stop.set()

    def _tx():
        try:
            while not stop.is_set():
                try:
                    chunk = aq.get(timeout=0.5)
                except queue.Empty:
                    continue
                ws.send_binary(chunk)
        except Exception:
            stop.set()

    def _rx():
        try:
            while not stop.is_set():
                op, data = ws.recv_message()
                if op == 0x1 and page_seen is not None and data:
                    try:
                        if json.loads(data.decode("utf-8", "replace")).get("t") == "hb":
                            page_seen["t"] = time.time()
                    except (ValueError, AttributeError, TypeError):
                        pass
        except Exception:
            stop.set()

    threads = [
        threading.Thread(target=_cap, name="audio-low-cap", daemon=True),
        threading.Thread(target=_tx, name="audio-low-tx", daemon=True),
        threading.Thread(target=_rx, name="audio-low-rx", daemon=True),
    ]
    for th in threads:
        th.start()

    stop.wait()
    with _audio_sessions_lock:
        if _teardown in _audio_sessions:
            _audio_sessions.remove(_teardown)
    _teardown()
    for th in threads:
        th.join(timeout=2)
    ws.close()


# ---------------------------------------------------------------- 独立 XTest 输入通道 (供 WebRTC 模式复用)

def ws_input_bridge(ws, x_env_fn, audit_fn=None):
    """纯键鼠输入 WebSocket (/ws/input):
    WebRTC 模式视频/音频走 UDP(SRTP), 键鼠控制走这条低延迟 TCP_NODELAY 通道,
    与 /ws/stream 共用完全一致的 JSON 协议与 X11Injector。
    """
    env = x_env_fn()
    display = env.get("DISPLAY") or ":0"
    injector = X11Injector(display)
    try:
        ws.sock.settimeout(15)
    except OSError:
        pass
    if audit_fn:
        audit_fn("input", "独立 XTest 输入通道连接")
    try:
        while ws.alive:
            try:
                op, payload = ws.recv_message()
            except socket.timeout:
                if time.time() - ws.last_pong > 45:
                    break
                ws.ping()
                continue
            if op != 0x1 or not payload:
                continue
            try:
                msg = json.loads(payload.decode("utf-8"))
            except (UnicodeDecodeError, ValueError):
                continue
            t = msg.get("t")
            if t == "m":
                injector.move(msg.get("x", 0.5), msg.get("y", 0.5))
            elif t == "b":
                injector.button(msg.get("btn", 1), bool(msg.get("down", 1)),
                                msg.get("x"), msg.get("y"))
            elif t == "c":
                btn = msg.get("btn", 1)
                injector.button(btn, True, msg.get("x"), msg.get("y"))
                injector.button(btn, False)
            elif t == "w":
                injector.wheel(msg.get("dx", 0), msg.get("dy", 0),
                               msg.get("x"), msg.get("y"))
            elif t == "k":
                injector.key(msg.get("ks", 0), bool(msg.get("down", 1)))
    except Exception:
        pass
    finally:
        injector.close()
        ws.close()


# ---------------------------------------------------------------- 摄像头 H.264 VAAPI 硬件加速流

_CAM_H264_BASE_KBPS = {
    "320x240": 280,
    "640x480": 750,
    "1280x720": 1800,
    "1920x1080": 3400,
}

_cam_max_fps_cache = {}


def probe_cam_max_fps(dev, size="1280x720"):
    """探测摄像头在指定分辨率下的真实硬件最高帧率(优先 MJPG), 缓存结果。

    避免在 30fps 硬件摄像头上用 `-r 60` 强行把每帧复制成 2 帧编码——
    重复插帧既不会变流畅, 反而白白吃掉一半码率预算导致画面变糊。
    外接真 60fps USB 摄像头会自动探测到 60 并满帧跑。
    """
    key = (dev, size)
    hit = _cam_max_fps_cache.get(key)
    if hit is not None:
        return hit
    max_fps = 30
    try:
        out = subprocess.check_output(
            ["v4l2-ctl", f"--device={dev}", "--list-formats-ext"],
            stderr=subprocess.DEVNULL, text=True, timeout=2.0,
        )
        in_mjpg = False
        in_size = False
        found_mjpg = 0
        found_any = 0
        for line in out.splitlines():
            s = line.strip()
            if s.startswith("[") and "]:" in s:
                in_mjpg = ("'MJPG'" in s or "Motion-JPEG" in s)
                in_size = False
            elif s.startswith("Size:"):
                in_size = (f" {size}" in s or s.endswith(size))
            elif in_size and "fps)" in s:
                idx = s.rfind("(")
                if idx >= 0:
                    try:
                        val = int(round(float(s[idx + 1:].split()[0])))
                        if val > found_any:
                            found_any = val
                        if in_mjpg and val > found_mjpg:
                            found_mjpg = val
                    except (ValueError, IndexError):
                        pass
        best = found_mjpg or found_any
        if 5 <= best <= 120:
            max_fps = best
    except Exception:
        pass
    _cam_max_fps_cache[key] = max_fps
    return max_fps


def build_cam_h264_attempts(ffmpeg_bin, dev, size="640x480", fps=15,
                            fmt="annexb", vaapi=True, input_fps=30,
                            vaapi_dev="/dev/dri/renderD128", codec="h264"):
    """构建摄像头 H.264 硬件编码命令候选列表(优先 USB MJPEG 输入省带宽, 兜底原生格式)。

    复用远程桌面的 Intel VAAPI High Profile VBR / libx264 zerolatency 管线,
    使用 -quality 1 最高编码画质与充裕 bufsize, 实测 1080p@30fps PSNR 可达 48.4dB。
    """
    fps = max(5, min(60, int(fps or 15)))
    in_fps = max(int(input_fps or 30), fps)
    base_kbps = _CAM_H264_BASE_KBPS.get(size, 900)
    # 帧率系数: 15fps 为基准, 5fps 省流 0.6x, 30fps 1.45x, 60fps 2.0x
    scale = max(0.6, min(2.0, 0.55 + 0.45 * (fps / 15.0)))
    br = int(base_kbps * scale)
    max_br = int(br * 1.5)
    buf_br = max(200, br)
    gop = max(fps, min(120, fps * 2))

    # HEVC 只在 VAAPI 分支里做: 软件 libx265 在 1080p/30fps 上追不上实时, 加进来只会
    # 让每轮尝试多等 4 秒超时才回退 —— 宁可软件兜底直接给 h264。
    hevc = bool(codec == "hevc" and vaapi)
    if fmt == "fmp4":
        mux = ["-f", "mp4",
               "-movflags", "empty_moov+default_base_moof+frag_every_frame",
               "-flush_packets", "1"]
        if hevc:
            mux += ["-tag:v", "hvc1"]     # HEVC 在 MP4 里必须是 hvc1, 否则浏览器不认
        mux += ["-"]
    else:
        mux = ["-f", "hevc" if hevc else "h264", "-flush_packets", "1", "-"]

    if vaapi:
        enc = [
            "-vaapi_device", vaapi_dev,
            "-vf", "format=nv12,hwupload",
            "-c:v", "hevc_vaapi" if hevc else "h264_vaapi",
            "-profile:v", "main" if hevc else "high",
            "-rc_mode", "VBR",
            "-quality", "1",
            "-sei", "0",
            "-b:v", f"{br}k",
            "-maxrate", f"{max_br}k",
            "-bufsize", f"{buf_br}k",
            "-g", str(gop),
            "-bf", "0",
            "-r", str(fps),
        ]
    else:
        enc = [
            "-vf", "format=yuv420p",
            "-c:v", "libx264",
            "-preset", "ultrafast",
            "-tune", "zerolatency",
            "-profile:v", "high",
            "-b:v", f"{br}k",
            "-maxrate", f"{max_br}k",
            "-bufsize", f"{buf_br}k",
            "-g", str(gop),
            "-bf", "0",
            "-r", str(fps),
        ]

    base_in = [ffmpeg_bin, "-hide_banner", "-loglevel", "error",
               "-fflags", "nobuffer", "-flags", "low_delay",
               "-f", "v4l2"]
    tail = ["-video_size", size, "-framerate", str(in_fps), "-i", dev,
            *enc, *mux]
    return [
        [*base_in, "-input_format", "mjpeg", *tail],
        [*base_in, *tail],
    ]


def ws_cam_h264_bridge(ws, ffmpeg_bin, dev, size, fps, fmt,
                       cam_lock, cam_session, cam_release_fn,
                       cam_auto_exposure_fn, x_env_fn, page_seen,
                       viewer_timeout=20.0, ping_every=8.0,
                       io_timeout=10.0, audit_fn=None, codec="h264"):
    """摄像头 H.264 极速流 (/ws/cam-stream):
    与 /ws/cam (MJPEG) 共享同一把独占摄像头锁(cam_lock/cam_session),
    保证切模式、切分辨率、切摄像头、刷新页面绝不出现 Device or resource busy;
    复用 WebCodecs (Annex-B) / MSE (fMP4) 双栈协议与 GOP 安全丢帧。
    """
    fmt = "fmp4" if fmt == "fmp4" else "annexb"
    vaapi_ok = probe_vaapi(ffmpeg_bin)
    hw_max_fps = probe_cam_max_fps(dev, size)
    fps = max(5, min(int(fps or 15), hw_max_fps))
    try:
        w_s, h_s = (int(x) for x in size.split("x", 1))
    except (ValueError, AttributeError):
        w_s, h_s = 640, 480

    t0 = time.time()
    stop = threading.Event()
    frame_q = queue.Queue(maxsize=12)
    proc = None
    parser = iter_annexb_units if fmt == "annexb" else iter_fmp4_chunks

    with cam_lock:
        cam_release_fn()
        if cam_auto_exposure_fn:
            cam_auto_exposure_fn(dev)
        last_err = ""
        # 回退链: HEVC(VAAPI) -> H.264(VAAPI) -> libx264。
        # 摄像头是小画面, HEVC 同码率下细节更好, 而且这里不涉及帧率/延迟取舍
        # (摄像头最高 30~60fps), 属于"能上就上"。
        # 注意顺序: **只有客户端明确要 HEVC 才去 probe**。probe_hevc 会 spawn 一个
        # ffmpeg(约 0.3~1s), 无条件调用等于给每一路摄像头首帧凭空加几百毫秒 —— 之前
        # 就是这么变慢的。
        want_hevc = bool(codec == "hevc" and vaapi_ok)
        if want_hevc:
            want_hevc = bool(probe_hevc(ffmpeg_bin)[0])
        plan = []                                  # [(cmd, codec_name, vaapi)]
        if want_hevc:
            plan += [(c, "hevc", True) for c in build_cam_h264_attempts(
                ffmpeg_bin, dev, size=size, fps=fps, fmt=fmt, vaapi=True, codec="hevc")]
        if vaapi_ok:
            plan += [(c, "h264", True) for c in build_cam_h264_attempts(
                ffmpeg_bin, dev, size=size, fps=fps, fmt=fmt, vaapi=True)]
        plan += [(c, "h264", False) for c in build_cam_h264_attempts(
            ffmpeg_bin, dev, size=size, fps=fps, fmt=fmt, vaapi=False)]
        attempts = [c for c, _n, _v in plan]

        used_vaapi = vaapi_ok
        used_codec = "h264"
        first_item = None
        for idx, cmd in enumerate(attempts):
            try:
                p = subprocess.Popen(
                    cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                    env=x_env_fn(), bufsize=65536, preexec_fn=_set_pdeathsig,
                )
            except OSError as e:
                last_err = f"{e.__class__.__name__}: {e}"
                continue

            # 尝试读取首个单元(INIT 或 KEY), 验证设备与编码器都正常出流
            probe_q = queue.Queue(maxsize=4)
            gen = parser(p.stdout)

            def _probe_first(g=gen, pq=probe_q):
                try:
                    item = next(g, None)
                    pq.put(item)
                except Exception:
                    pq.put(None)

            threading.Thread(target=_probe_first, daemon=True).start()
            try:
                first_item = probe_q.get(timeout=4.0)
            except queue.Empty:
                first_item = None

            if first_item is not None:
                proc = p
                _c, used_codec, used_vaapi = plan[idx]
                # 后台持续排空 stderr, 防止长时间采集写满 64KB 管道导致 ffmpeg 阻塞
                def _drain_err(pipe=p.stderr):
                    try:
                        while pipe.read(4096):
                            pass
                    except Exception:
                        pass
                threading.Thread(target=_drain_err, daemon=True).start()
                break

            try:
                p.kill()
            except OSError:
                pass
            try:
                err_b = p.stderr.read()
                lines = err_b.decode("utf-8", "replace").strip().splitlines()
                if lines:
                    last_err = (last_err + " | " if last_err else "") + lines[-1][:200]
            except Exception:
                pass
            try:
                p.wait(timeout=2)
            except subprocess.TimeoutExpired:
                pass

        if proc is None:
            try:
                ws.send_text(json.dumps({"t": "err", "d": "打开摄像头 H.264 失败: " + (last_err or "无输出")}))
            except OSError:
                pass
            ws.close()
            return

        cam_session["proc"] = proc
        cam_session["stop"] = stop

    if audit_fn:
        _enc_name = ("hevc_vaapi" if used_codec == "hevc"
                     else "h264_vaapi" if used_vaapi else "libx264")
        audit_fn("cam", f"摄像头 {used_codec.upper()} 开始采集 {dev} {size}@{fps}fps "
                        f"({fmt}, {_enc_name}, pid={proc.pid})")

    try:
        ws.sock.settimeout(io_timeout)
        if hasattr(socket, "TCP_NOTSENT_LOWAT"):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 32768)
        ws.send_text(json.dumps({
            "t": "meta",
            "fmt": fmt,
            "dev": dev,
            "w": w_s,
            "h": h_s,
            "srcW": w_s,
            "srcH": h_s,
            "fps": fps,
            "encoder": ("hevc_vaapi" if used_codec == "hevc"
                        else "h264_vaapi" if used_vaapi else "libx264"),
            # Level 按实际分辨率/帧率给(和桌面同一条规则), 摄像头 1080p30 会是 4.2 档
            "codec": codec_level_string(w_s, h_s, fps, hevc=(used_codec == "hevc")),
        }))
    except OSError:
        stop.set()

    drop_until_key = False

    def _enqueue(ftype, ts_ms, payload):
        nonlocal drop_until_key
        item = (ftype, ts_ms, payload)
        if ftype == FRAME_INIT:
            try:
                frame_q.put_nowait(item)
            except queue.Full:
                pass
            return
        if ftype == FRAME_KEY:
            drop_until_key = False
        elif drop_until_key:
            return

        if frame_q.full():
            if ftype == FRAME_DELTA:
                drop_until_key = True
                return
            kept = []
            while not frame_q.empty():
                try:
                    old = frame_q.get_nowait()
                except queue.Empty:
                    break
                if old[0] == FRAME_INIT:
                    kept.append(old)
            for k in kept:
                try:
                    frame_q.put_nowait(k)
                except queue.Full:
                    break
        try:
            frame_q.put_nowait(item)
        except queue.Full:
            if ftype == FRAME_DELTA:
                drop_until_key = True

    def _cap():
        try:
            if first_item is not None:
                _enqueue(first_item[0], int(time.time() * 1000), first_item[1])
            for ftype, payload in gen:
                if stop.is_set():
                    break
                _enqueue(ftype, int(time.time() * 1000), payload)
        except Exception:
            pass
        finally:
            stop.set()

    def _tx():
        try:
            while not stop.is_set():
                try:
                    ftype, ts_ms, payload = frame_q.get(timeout=0.5)
                except queue.Empty:
                    continue
                ws.send_binary(FRAME_HDR.pack(ftype, ts_ms) + payload)
        except Exception:
            pass
        finally:
            stop.set()

    last_viewer = time.time()
    if page_seen is not None:
        page_seen["t"] = last_viewer

    def _rx():
        nonlocal last_viewer
        try:
            while not stop.is_set():
                op, data = ws.recv_message()
                if op == 0x1 and data:
                    try:
                        msg = json.loads(data.decode("utf-8", "replace"))
                        if msg.get("t") == "hb":
                            last_viewer = time.time()
                            if page_seen is not None:
                                page_seen["t"] = last_viewer
                    except (ValueError, AttributeError, TypeError):
                        pass
        except Exception:
            pass
        finally:
            stop.set()

    def _watch():
        while not stop.is_set():
            if stop.wait(ping_every):
                return
            if not ws.alive:
                break
            idle = time.time() - last_viewer
            if idle > viewer_timeout:
                if audit_fn:
                    audit_fn("cam", f"{idle:.0f}s 没收到前端心跳, 停采集(pid={proc.pid})")
                break
        stop.set()

    threads = [
        threading.Thread(target=_cap, name="cam-h264-cap", daemon=True),
        threading.Thread(target=_tx, name="cam-h264-tx", daemon=True),
        threading.Thread(target=_rx, name="cam-h264-rx", daemon=True),
        threading.Thread(target=_watch, name="cam-h264-watch", daemon=True),
    ]
    for th in threads:
        th.start()

    try:
        stop.wait()
    finally:
        stop.set()
        try:
            proc.terminate()
            proc.wait(timeout=1.5)
        except Exception:
            try:
                proc.kill()
                proc.wait(timeout=1.0)
            except Exception:
                pass
        for th in threads:
            th.join(timeout=2)
        with cam_lock:
            if cam_session.get("proc") is proc:
                cam_session["proc"] = None
                cam_session["stop"] = None
        try:
            ws.close()
        except OSError:
            pass
    if audit_fn:
        audit_fn("cam", f"摄像头停止 {dev} (pid={proc.pid}, 共 {time.time() - t0:.0f}s)")
