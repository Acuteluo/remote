"""相机采集与系统音频: 设备枚举、音频源选择(含静音空设备)、音频低延迟会话与多路复用 hub。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import concurrent.futures
import fcntl
import glob
import json
import os
import queue
import re
import shutil
import struct
import socket
import subprocess
import threading
import time

try:
    import stream_engine as STREAM_ENGINE
except Exception:  # 摄像头模块缺失时, 只是没有 H.264 那一路
    STREAM_ENGINE = None

from wsproto import WSClosed
from xenv import FFMPEG
from xenv import x_env
from conf import audit
from conf import load_config
from conf import save_config

def _cam_auto_exposure(dev):
    """开采集前把曝光模式拨回自动。

    2026-11-08 实机踩坑: 摄像头被别的程序切成 Manual Mode(1) 后, 曝光时间会
    停在一个小值(实测 exposure_time_absolute=100, 即 10ms) —— 画面平均亮度只有
    5/255, 几乎全黑, 和环境光没关系。UVC 控制量是**设备状态**, 不随进程退出
    复位, 本服务会原样继承上一个使用者留下的烂设置。
    ffmpeg 的 v4l2 输入没有曝光选项, 只能开设备用 VIDIOC_S_CTRL 设置。
    没有该控件的设备(采集卡/虚拟设备)会 EINVAL, 忽略即可。
    """
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return
    try:
        ctrl = bytearray(struct.pack("<Ii", V4L2_CID_EXPOSURE_AUTO,
                                     V4L2_EXPOSURE_APERTURE_PRIORITY))
        fcntl.ioctl(fd, _VIDIOC_S_CTRL, ctrl, True)
    except OSError:
        pass
    finally:
        try:
            os.close(fd)
        except OSError:
            pass

def cam_devices(capture_only=True):
    """列出本机视频设备节点。看不到不代表没有 —— 可能只是权限或命名空间。"""
    try:
        files = [p for p in glob.glob("/dev/video*") if re.search(r"\d+$", p)]
    except OSError:
        return []
    def key(p):
        m = re.search(r"(\d+)$", p)
        return int(m.group(1)) if m else 0
    files = sorted(files, key=key)
    if not capture_only or not files:
        return files
    cams = [p for p in files if _v4l2_is_capture(p)]
    # 一个都没判出来(老内核/没权限/容器)就别把能用的也弄没了 —— 宁可多列一个
    return cams or files

def cam_label(dev):
    """给设备一个人类可读的名字, 比如 'FHD Camera · /dev/video0'。

    从 sysfs 读, **不打开设备** —— 打开会让摄像头指示灯闪一下。
    """
    base = os.path.basename(dev)
    name = ""
    try:
        with open(f"/sys/class/video4linux/{base}/name", errors="replace") as f:
            name = f.read().strip()
    except OSError:
        pass
    # 内核给的常是 "厂商: 产品"(如 "FHD Camera: FHD Camera"), 冒号前那段没信息量
    if ": " in name:
        name = name.split(": ")[-1].strip() or name
    return f"{name} · {base}" if name else dev

def _cam_attempts(dev, size, fps):
    """采集参数: **解码 + 按用户选的 fps 重新编码**, 不再直出 copy。

    2026-10-23 实测这台机器(华为 MateBook + SenseTek FHD Camera)之后改的:

      - 这颗摄像头**根本不认 -framerate**: 要 5fps 照样吐 28fps; 而直出那条路
        又用不了 -r(裸 mjpeg 封装里 ffmpeg 丢不掉包)。结果就是用户选
        "320×240 省流量" 也照样烧 10Mbps —— 帧率选项等于形同虚设。
      - 直出 MJPEG 每帧 44KB(640x480); 软编 -q:v 5 只要 12KB, 相对原图
        PSNR 44.9dB(40dB 以上肉眼分辨不出), 流量是 **1/9**。
      - CPU 代价可以忽略: 27.7% -> 32.2%(单核百分比)。直出那条路本来也要把
        10Mbps 从 USB 搬进管道, 并不省。

    第一组让摄像头直出 MJPEG 给 ffmpeg 解码(USB 上只走压缩流, 省 USB 带宽),
    第二组兜底: 摄像头不支持 MJPEG 输出(只给 YUYV 之类)时让 ffmpeg 自己挑输入格式。
    -framerate 给固定值是因为驱动会忽略它 —— 写实际速率(30)才和 -r 的换算对得上。
    """
    common = [FFMPEG, "-hide_banner", "-loglevel", "error", "-f", "v4l2"]
    tail = ["-video_size", size, "-framerate", str(CAM_INPUT_FPS), "-i", dev,
            "-c:v", "mjpeg", "-q:v", str(CAM_QUALITY),
            "-r", str(fps), "-f", "mjpeg", "-"]
    return [
        [*common, "-input_format", "mjpeg", *tail],
        [*common, *tail],
    ]

def _cam_start(dev, size, fps, first_timeout=4.0, on_frame=None):
    """起一个 ffmpeg 并等到拿到第一帧。返回 (proc, queue, err)。"""
    q = queue.Queue(maxsize=64)          # 有上限: 客户端卡住时别让帧堆爆内存
    last_err = ""
    pdeath = getattr(STREAM_ENGINE, "_set_pdeathsig", None) if STREAM_ENGINE else None
    for args in _cam_attempts(dev, size, fps):
        try:
            p = subprocess.Popen(args, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=x_env(),
                                 preexec_fn=pdeath)
        except OSError as e:
            last_err = f"{e.__class__.__name__}: {e}"
            continue

        def reader(p=p, q=q):
            try:
                for f in _jpeg_frames(p.stdout):
                    # ★ 时间戳打在**这里** —— 帧一从采集管道读出来就记。
                    # 以前是等发送那一刻才 `time.time()`, 两者差的是"出帧到真正
                    # 发出去"这段时间(排队 + WS 写阻塞), 机器一忙能有几十毫秒。
                    # 那不是网络延时, 不该算进用户看到的"画面多久以前"。
                    # 口径: 从这里开始计时, 即**采集侧**时刻(比传感器真正曝光晚
                    # 一个"驱动+编码"的量, 实测 ~7ms)。
                    ts = int(time.time() * 1000)
                    if on_frame is not None:
                        try:
                            on_frame(ts, f)
                        except Exception:
                            pass
                    q.put((ts, f))
            except (OSError, ValueError):
                pass
            finally:
                try:
                    q.put(None)
                except Exception:
                    pass

        threading.Thread(target=reader, daemon=True).start()
        try:
            first = q.get(timeout=first_timeout)
        except queue.Empty:
            first = None
        if first is not None:
            # 后台持续排空 stderr, 避免长时采集写满 64KB 管道导致 ffmpeg 卡死
            def _drain_stderr(pipe=p.stderr):
                try:
                    while pipe.read(4096):
                        pass
                except (OSError, ValueError):
                    pass
            threading.Thread(target=_drain_stderr, daemon=True).start()
            q.put(first)                  # 放回去, 让推送循环统一发
            return p, q, ""
        # 这组参数没出帧 —— 收一下 ffmpeg 的报错再试下一组
        try:
            p.kill()
        except OSError:
            pass
        try:
            err = p.stderr.read()
        except (OSError, ValueError):
            err = b""
        msg = err.decode("utf-8", "replace").strip().splitlines()
        if msg:
            # 累积而不是覆盖: busy 这类关键信息常常只出现在第一组尝试里
            last_err = (last_err + " | " if last_err else "") + msg[-1][:200]
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    return None, None, last_err or "摄像头没有输出画面"

_cam_lock = threading.Lock()

# snapshot: 正在采集时由会话持续更新的最新一帧 JPEG ({"jpg": bytes, "ts": ms}),
# 供历史图集在摄像头已被打开时直接取当前画面(不重新开设备、也不打断/关闭采集)。
_cam_session = {"proc": None, "stop": None, "snapshot": None}

def _cam_release_current(timeout=3.0):
    """让上一个会话收工, 并等它**真的**把设备放开。

    摄像头是独占设备: 上一个 ffmpeg 还没退出就开新的, 必然 "Device or resource
    busy"。刷新页面/重连/从后台切回来都会触发, 这是 busy 最常见的原因。
    """
    stop = _cam_session.get("stop")
    proc = _cam_session.get("proc")
    if stop is not None:
        stop.set()
    if proc is not None and proc.poll() is None:
        try:
            proc.terminate()
        except OSError:
            pass
        end = time.time() + timeout
        while time.time() < end and proc.poll() is None:
            time.sleep(0.05)
        if proc.poll() is None:                  # 还不退就下狠手
            try:
                proc.kill()
                proc.wait(timeout=1)
            except (OSError, subprocess.SubprocessError):
                pass
        # 记一笔: 否则"开始采集"次数会多于"停止采集", 看着像泄漏
        audit("cam", f"踢掉上一个采集会话 (pid={proc.pid})")
    _cam_session["proc"] = None
    _cam_session["stop"] = None
    _cam_session["snapshot"] = None

def _cam_hint(err):
    """把 ffmpeg 的英文报错翻成人能看懂的原因。"""
    e = (err or "").lower()
    if "busy" in e or "temporarily unavailable" in e:
        return ("摄像头被占用 —— 可能是别的程序在用(视频会议/浏览器/拍照软件), "
                "或上一次采集还没释放。关掉占用程序、稍等两秒再试")
    if "permission denied" in e:
        return "没有权限访问摄像头(执行 sudo usermod -aG video $USER 后重新登录)"
    if "no such device" in e or "no such file" in e:
        return "摄像头设备不存在(可能没接好或被拔掉了)"
    if "not a video capture device" in e or "inappropriate ioctl" in e:
        return "这个节点不是采集设备(内置摄像头常有个只给算法用的兄弟节点)"
    return err or "未知错误"

def _cam_stop(proc):
    """确保 ffmpeg 真的死掉 —— 漏一个就会在后台一直占着摄像头。"""
    if proc is None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=2)
    except (OSError, subprocess.SubprocessError):
        pass
    if proc.poll() is None:
        try:
            proc.kill()
            proc.wait(timeout=2)
        except (OSError, subprocess.SubprocessError):
            pass

def ws_cam_bridge(ws, dev=None, size=None, fps=None):
    """摄像头 -> 浏览器。单向推 MJPEG 帧。"""
    t0 = time.time()          # 记时长, 停止时写进日志
    dev = dev or CAM_DEFAULT_DEV
    size = size if size in _CAM_SIZES else CAM_DEFAULT_SIZE
    try:
        fps = max(1, min(int(fps or CAM_DEFAULT_FPS), CAM_MAX_FPS))
    except (TypeError, ValueError):
        fps = CAM_DEFAULT_FPS

    if not shutil.which(FFMPEG):
        _cam_send_err(ws, "未安装 ffmpeg, 无法采集摄像头")
        return

    if not os.path.exists(dev):
        devs = cam_devices()
        if not devs:
            _cam_send_err(ws, "没有找到可用的摄像头设备")
            return
        dev = devs[0]                     # 指定的不存在就用第一个能采集的

    stop = threading.Event()
    snap = {"jpg": None, "ts": 0}
    def _on_frame(ts, f):
        snap["jpg"] = f
        snap["ts"] = ts
    with _cam_lock:
        # 摄像头是独占的: 先让上一个会话彻底放开设备再开新的, 否则必然 busy。
        # 刷新页面 / 自动重连 / 从后台切回来都会走到这里。
        _cam_release_current()
        # 曝光模式是设备状态, 会被上一个用摄像头的程序留下来 —— 手动 + 短曝光
        # 就是一片黑。每次开采集都拨回自动。
        _cam_auto_exposure(dev)
        proc, frames, err = _cam_start(dev, size, fps, on_frame=_on_frame)
        if proc is None:
            _cam_send_err(ws, "打开摄像头失败: " + _cam_hint(err))
            return
        _cam_session["proc"] = proc
        _cam_session["stop"] = stop
        _cam_session["snapshot"] = snap

    audit("cam", f"摄像头开始采集 {dev} {size}@{fps}fps (pid={proc.pid})")
    try:
        ws.send_text(json.dumps({"t": "start", "dev": dev,
                                 "size": size, "fps": fps}))
    except OSError:
        pass

    def pump():
        """把帧推给前端。

        **宁可掉帧, 不可积压**: 每次发送前把队列里积压的旧帧全丢掉, 只发最新那一帧。
        手机网络一慢, 旧帧会在队列和内核发送缓冲区里排长队 —— 画面越看越滞后,
        而且**永远追不回来**(生产者一直比消费者快)。监控场景下"跳掉几帧"远比
        "延迟一直涨"可接受。

        帧率这里**不再自己掐**: 摄像头那侧已经用 `-r` 限过了(见 _cam_attempts)。
        早先试过在这儿再按 1/fps 兜一道, 结果是**误杀** —— ffmpeg 丢帧后的输出
        间隔是 72/108ms 跳着来的(输入 28fps 的 2 帧或 3 帧), 一刀切在 70.8ms
        上就把 72ms 那些也扔了, 12fps 实测掉到 8.2fps。
        """
        try:
            while not stop.is_set():
                try:
                    f = frames.get(timeout=1.0)
                except queue.Empty:
                    continue
                if f is None:
                    break
                # 丢积压: 一路取到队列空, 手上只留最后一帧
                while True:
                    try:
                        nxt = frames.get_nowait()
                    except queue.Empty:
                        break
                    if nxt is None:
                        f = None
                        break
                    f = nxt
                if f is None:
                    break
                # 每帧先发一条极小的文本消息: "这一帧是什么时候**采出来**的"。
                # 前端拿它算"屏幕上这张画面是多少秒以前的"(配合 /api/time 的
                # 时钟对齐, 见 cam.js)。时间戳来自读管道那一刻, 不是这一刻 ——
                # 排队/发送阻塞不该算成画面延时。
                # 用独立的文本消息而不是往 JPEG 里塞头: 二进制格式一个字节都不用动,
                # 不认识 {"t":"f"} 的老前端会直接忽略它, 行为完全不变。
                ts, blob = f
                ws.send_text(json.dumps({"t": "f", "s": ts}))
                ws.send_binary(blob)
        except (OSError, WSClosed, ValueError):
            pass
        finally:
            stop.set()

    # 前端最后一次心跳的时间 —— 判"还有没有人在看"就看它
    last_viewer = time.time()
    _page_seen["t"] = last_viewer         # 供 /api/audio 复用(见 _serve_audio)

    def reader():
        """按 WS 协议读客户端消息, 只关心一件事: 前端 JS 还在不在发心跳。

        2026-09-22 修: 原来这里是 `ws.sock.recv()` 直接读原始字节, 后果有三 ——
          (a) 浏览器回的 pong 被当成普通数据, WSConn.last_pong 永远停在连上那一刻,
              于是"看 pong 判活"这套机制对摄像头完全失效;
          (b) 浏览器发来的 close 帧同样被当成"有数据", 服务端既不回应也不停采集;
          (c) 于是"按返回/切后台"之后, 只要 TCP 没有立刻 FIN(webview 在等服务端的
              close 回应、手机锁屏/切网造成的半死连接, 这些都很常见), 采集就永远
              不停, 摄像头指示灯一直亮 —— 和页面上"没人观看立即停止"的承诺不符。

        现在按协议读: close 帧会抛 WSClosed -> 立刻停; 同时只把前端 JS 的
        {"t":"hb"} 当作"有人在看"。切到后台时 JS 定时器被节流到几乎不跑, 心跳一停
        就停采集 —— 哪怕浏览器还在自动回 pong。
        """
        nonlocal last_viewer
        try:
            while not stop.is_set():
                op, data = ws.recv_message()
                if op == 0x1:                       # 前端心跳 {"t":"hb"}
                    try:
                        if json.loads(data.decode("utf-8", "replace")).get("t") == "hb":
                            last_viewer = time.time()
                            _page_seen["t"] = last_viewer   # 给 /api/audio 复用
                    except (ValueError, AttributeError, TypeError):
                        pass
        except socket.timeout:
            pass
        except (OSError, WSClosed):
            pass
        finally:
            stop.set()

    def watch():
        """看门狗: 定期 ping(NAT 保活), 并盯着"前端多久没来心跳了"。"""
        while not stop.is_set():
            if stop.wait(CAM_PING_EVERY):
                return
            if not ws.alive:
                break
            idle = time.time() - last_viewer
            if idle > CAM_VIEWER_TIMEOUT:
                audit("cam", "%.0fs 没收到前端心跳, 判定没人看, 停采集" % idle)
                break
        stop.set()

    try:
        # 10s 这个值两头都要顾: 客户端不再收数据时 sendall 要尽快超时(别白开着
        # 摄像头), 同时又不会把浏览器的控制帧读成半截(心跳/close 都是几字节, 一次到)。
        ws.sock.settimeout(CAM_IO_TIMEOUT)
        # 限制内核发送缓冲, 防止 4G/5G 弱网下积压十几帧旧 JPEG 造成延迟飙升
        if hasattr(socket, "TCP_NOTSENT_LOWAT"):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 32768)
    except OSError:
        pass

    t = threading.Thread(target=pump, daemon=True)
    t.start()
    t2 = threading.Thread(target=reader, daemon=True)
    t2.start()
    t3 = threading.Thread(target=watch, daemon=True)
    t3.start()
    try:
        stop.wait()                       # pump 或 watch 谁先发现问题都一样
    finally:
        stop.set()
        _cam_stop(proc)
        t.join(timeout=3)
        with _cam_lock:
            # 只清自己: 可能已经有新会话顶上来了, 别把它的记录抹掉
            if _cam_session.get("proc") is proc:
                _cam_session["proc"] = None
                _cam_session["stop"] = None
                _cam_session["snapshot"] = None
        try:
            ws.close()
        except OSError:
            pass
    audit("cam", "摄像头停止 %s (pid=%d, 共 %.0fs)" % (dev, proc.pid, time.time() - t0))

def _cam_send_err(ws, msg):
    audit("cam", "失败: " + msg)
    try:
        ws.send_text(json.dumps({"t": "err", "d": msg}))
    except OSError:
        pass
    try:
        ws.close()
    except OSError:
        pass

_audio_lock = threading.Lock()

_audio_session = {"proc": None, "stop": None}

def audio_sources():
    """列出 PulseAudio 的输入源。返回 [(源名, 是不是 monitor 回环)]。

    `.monitor` 结尾的是"扬声器回环"(能听到电脑播的声音, 但没播就是纯静音),
    不是麦克风。笔记本上两者常常都在, 选错就会出现"明明在采集却一点声都没有"。
    """
    try:
        r = subprocess.run(["pactl", "list", "sources", "short"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    out = []
    for line in (r.stdout or "").strip().splitlines():
        parts = line.split("\t")
        if len(parts) >= 2 and parts[1]:
            out.append((parts[1], parts[1].endswith(".monitor")))
    return out

def audio_default_mic():
    """挑一个真正的麦克风(排除 .monitor 回环)。找不到就退回 default。"""
    for name, is_mon in audio_sources():
        if not is_mon:
            return name
    return "default"

def audio_unmute(src):
    """取消静音并把采集音量拉满。

    笔记本内置麦克风在 PulseAudio 里常常默认是 muted, 表现同样是"一点声都没有"。
    用户已经明确点了"开启声音", 帮他解除是合理的。
    """
    if not src or src == "default":
        return False
    ok = False
    for args in (["pactl", "set-source-mute", src, "0"],
                 ["pactl", "set-source-volume", src, "100%"]):
        try:
            subprocess.run(args, env=x_env(), capture_output=True, timeout=3)
            ok = True
        except (OSError, subprocess.SubprocessError):
            pass
    return ok

def audio_level(kind="pulse", src="default", seconds=1.5, wait=2.5):
    """采一小段看看电平 —— 用来判断"到底有没有采到声音"。

    安静环境下也应该有 -60 ~ -40 dB 的底噪; 如果是 -91 dB(数字静音),
    说明选错了源(扬声器回环)或麦克风被静音。

    wait: 在 seconds 之外额外容忍多少秒。**会挂起的设备**(这台机器的内置
    DMIC 就是: 能打开但一个字节都不出)只能靠超时跳过 —— 给太大就会白等。
    多个候选请用 audio_probe_all() 并行探, 别串行调这个。
    """
    # -fragment_size **必须加**: 不加的话 PipeWire 每 ~2 秒才肯给一大块,
    # 而 -t 只要采 0.7 秒 —— ffmpeg 照样得等那一大块到手才算完, 单次探测就吃掉
    # 4.2 秒(实测 4172ms -> 833ms, 2026-10-23)。摄像头页一进去就要把所有候选
    # 探一遍, 这个差别直接决定"点开麦克风等 5 秒"还是"等 1 秒"。
    frag = ["-fragment_size", "2048"] if kind == "pulse" else []
    cmd = [FFMPEG, "-hide_banner", "-f", kind, *frag, "-i", src,
           "-t", str(seconds), "-af", "volumedetect", "-f", "null", "-"]
    try:
        p = subprocess.run(cmd, env=x_env(), capture_output=True,
                           text=True, timeout=seconds + wait + 6)   # 放宽: 这台机器光打开 pulse 源就要 2s+
    except (OSError, subprocess.SubprocessError) as e:
        return {"ok": False, "err": str(e), "kind": kind, "src": src}
    err = p.stderr or ""
    def num(pat):
        m = re.search(pat, err)
        return float(m.group(1)) if m else None
    mx = num(r"max_volume:\s*([-\d.]+)\s*dB")
    # 把 ffmpeg 的最后一行 stderr 也带上: 探测"没结果"时, /api/audio/check 里能直接
    # 看到**为什么**(设备忙? 权限? 源没了?)。以前这里吞掉 stderr, 出问题只能干瞪眼。
    tail = (err.strip().splitlines() or [""])[-1][:200]
    return {
        "ok": p.returncode == 0 and mx is not None,
        "kind": kind, "src": src, "rc": p.returncode, "stderr": tail,
        "mean_volume": num(r"mean_volume:\s*([-\d.]+)\s*dB"),
        "max_volume": mx,
        "silent": (mx if mx is not None else -91.0) <= -90.0,
    }

def audio_probe_all(cands, seconds=1.2, wait=2.5, workers=8):
    """**并行**探测所有候选, 返回与 cands 同序的电平结果列表。

    为什么要并行: 串行探测的耗时是"所有候选之和", 而只要有**一个会挂起的
    设备**(这台机器的内置 DMIC 就是), 它就要吃掉一整个超时。实测这台机器
    mic 模式 5 个候选串行要 12 秒, 前端进摄像头页就一直转圈。
    并行之后总耗时 = 最慢的那一个(约 seconds+wait)。
    """
    if not cands:
        return []
    out = [None] * len(cands)

    def one(i):
        kind, src = cands[i]
        try:
            out[i] = audio_level(kind, src, seconds, wait)
        except Exception as e:                     # 兜底: 单个失败不影响整体
            out[i] = {"ok": False, "err": str(e), "kind": kind, "src": src}

    with concurrent.futures.ThreadPoolExecutor(
            max_workers=min(workers, len(cands))) as ex:
        list(ex.map(one, range(len(cands))))
    return out

def audio_probe_candidates(cands, seconds=0.7, wait=2.0):
    """探测全部候选, 返回与 cands **同序**的结果列表。

    分两路**同时**跑, 总耗时 = 两路里较慢的那一路, 而不是相加:

    - pulse 一路: 源是共享的(多个客户端可同时录音) → 候选之间并行
    - 非 pulse(alsa) 一路: 设备独占(`plughw:0,0` 和 `default` 可能指向
      同一块硬件, 并发打开会 EBUSY) → 候选之间串行

    这台机器 mic 模式有 5 个候选、其中内置 DMIC 会挂起吃满超时:
    串行 12 秒 → 现在约 3 秒。
    """
    out = [None] * len(cands)
    pulse = [(i, c) for i, c in enumerate(cands) if c[0] == "pulse"]
    other = [(i, c) for i, c in enumerate(cands) if c[0] != "pulse"]

    def do_pulse():
        if not pulse:
            return
        for (i, _), lv in zip(pulse,
                              audio_probe_all([c for _, c in pulse], seconds, wait)):
            out[i] = lv

    def do_other():
        for i, (kind, src) in other:          # 独占设备, 串行
            try:
                out[i] = audio_level(kind, src, seconds, wait)
            except Exception as e:
                out[i] = {"ok": False, "err": str(e), "kind": kind, "src": src}

    ths = [threading.Thread(target=f, daemon=True) for f in (do_pulse, do_other)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    return [lv if lv is not None
            else {"ok": False, "err": "skipped", "kind": c[0], "src": c[1]}
            for lv, c in zip(out, cands)]

def _default_sink_name():
    try:
        r = subprocess.run(["pactl", "get-default-sink"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""

def audio_default_monitor():
    """默认输出设备对应的 monitor —— 采它就能拿到"电脑正在放的声音"。

    实测: 播放测试音时 monitor 能采到 -18 dB, 完全可用。
    """
    mons = [n for n, mon in audio_sources() if mon]
    try:
        r = subprocess.run(["pactl", "get-default-sink"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
        sink = (r.stdout or "").strip()
        cand = sink + ".monitor"
        if sink and cand in mons:          # 必须真的存在于源列表里才认
            return cand
    except (OSError, subprocess.SubprocessError):
        pass
    return mons[0] if mons else None       # 退而求其次: 第一个回环

def audio_candidates(mode="auto"):
    """按优先级列出候选。mode: 'mic'=麦克风 / 'sys'=电脑声音 / 'auto'=自动"""
    srcs = audio_sources()
    mics = [n for n, mon in srcs if not mon]
    mons = [n for n, mon in srcs if mon]
    cands = []
    if mode == "sys":
        d = audio_default_monitor()
        if d:
            cands.append(("pulse", d))
        cands += [("pulse", m) for m in mons]
    elif mode == "mic":
        cands += [("pulse", m) for m in mics]
    else:
        cands += [("pulse", m) for m in mics]
        d = audio_default_monitor()
        if d:
            cands.append(("pulse", d))
        cands += [("pulse", m) for m in mons]
    # pactl 不可用(或只有回环)时, 直接走 ALSA 硬件
    cands.append(("alsa", "plughw:0,0"))
    cands.append(("alsa", "default"))
    cands.append(("pulse", "default"))    # 最后才用 default(很可能是空回环)
    return cands

_audio_pick_cache = {}

_audio_pick_lock = threading.Lock()

def audio_pick_source_cached(mode="auto", ttl=120):
    """audio_pick_source 的缓存版(给正常播放路径用)。

    诊断接口 /api/audio/check 一律走**不缓存**的原函数 —— 排查时就是要看实时的。
    """
    now = time.time()
    with _audio_pick_lock:
        hit = _audio_pick_cache.get(mode)
        if hit and hit[0] > now:
            return hit[1]
    val = audio_pick_source(mode)
    with _audio_pick_lock:
        _audio_pick_cache[mode] = (now + ttl, val)
    return val

def audio_pick_source(mode="auto", seconds=0.9):
    """挑一个真的有信号的源, 返回 (kind, src, 尝试记录)。

    **mode='sys' 时不做静音检测**: 电脑没在放声音时 monitor 本来就是静音,
    检测会把它误判成"不可用"而跳过 —— 那正好是要采的那个。

    pulse 候选并行探(快); 命中就立刻返回, 不浪费时间去试 alsa。
    只有 pulse 全都不行时才串行试 alsa(独占设备, 不能并发)。
    """
    cands = audio_candidates(mode)
    if mode == "sys" and cands:
        kind, src = cands[0]
        return kind, src, [{"kind": kind, "src": src,
                            "ok": True, "silent": None}]
    tried = []
    pulse = [c for c in cands if c[0] == "pulse"]
    other = [c for c in cands if c[0] != "pulse"]
    if pulse:
        for (kind, src), info in zip(pulse,
                                     audio_probe_all(pulse, seconds, wait=2.0)):
            tried.append(info)
            if info.get("ok") and not info.get("silent"):
                return kind, src, tried
    for kind, src in other:
        info = audio_level(kind, src, seconds, wait=2.0)
        tried.append(info)
        if info.get("ok") and not info.get("silent"):
            return kind, src, tried
    return cands[0][0], cands[0][1], tried

def _audio_label(src):
    """给音频设备一个短一点的、能区分内置/外接/DMIC的显示名。"""
    if not src:
        return ""
    low = src.lower()
    if "usb-" in low:
        where = "外接USB"
    elif "bluez" in low:
        where = "蓝牙麦"
    elif "pci-" in low or "platform-" in low:
        where = "内置"
    else:
        where = ""
    if "capture.6.0" in low or "dmic" in low:
        return f"{where} 数字麦克风(DMIC)".strip()
    if "capture.0.0" in low:
        return f"{where} 模拟/耳机麦".strip()
    tail = ".".join(src.split(".")[-3:])
    return f"{where} {tail}".strip()

_mics_cache = {"t": 0.0, "val": None, "busy": False}

def _mics_refresh(ttl):
    """后台重新探测一遍并写入缓存(供 audio_list_mics_cached 用)。"""
    val = audio_list_mics()
    with _mics_lock:
        _mics_cache["t"] = time.time() + ttl
        _mics_cache["val"] = val
        _mics_cache["busy"] = False
    return val

def audio_list_mics_cached(ttl=90):
    """带缓存的麦克风探测。

    探测要**试采**(设备存在 ≠ 能用: 内置 DMIC 能打开但一个字节都不出,
    只能等超时)。已经改成并行探测(约 3 秒), 但前端每次进摄像头页都会调它,
    所以再加一层缓存:

    - 缓存新鲜: 立即返回
    - 缓存过期: **先把旧结果返回**(页面完全不卡), 同时后台刷新
    - 从没探过: 同步探一次(必须拿到正确结果, 否则会误报"没有麦克风")
    """
    now = time.time()
    with _mics_lock:
        val = _mics_cache["val"]
        if val is None:                       # 第一次: 同步探
            val = audio_list_mics()
            _mics_cache["t"] = time.time() + ttl
            _mics_cache["val"] = val
            return val
        if _mics_cache["t"] <= now and not _mics_cache["busy"]:
            _mics_cache["busy"] = True
            threading.Thread(target=_mics_refresh, args=(ttl,),
                             daemon=True).start()
        return val

def audio_list_mics(seconds=0.7):
    """列出麦克风, 并**实测**哪些真的能采到声音。

    设备存在 ≠ 能用: 这台机器的内置 DMIC 就是"设备在、采集一打开就挂起"。
    所以必须试采一下才算数 —— 插上耳机麦/U盘麦后, 它会自动变成可用。

    pulse 源并行探(共享设备, 并发安全); alsa 独占, 串行探。
    否则一个挂起的设备会把总耗时从 3 秒拖到十几秒。
    """
    cands, seen = [], set()
    for kind, src in audio_candidates("mic"):
        if kind == "pulse" and src.endswith(".monitor"):
            continue                       # 回环是"听电脑", 不是麦克风
        if src in seen:
            continue
        seen.add(src)
        # 内置 DMIC 在 PipeWire 下常默认 Mute: yes, 必须先取消静音再试采,
        # 否则会被误判为 -91dB 不可用!
        if kind == "pulse" and src != "default":
            audio_unmute(src)
        cands.append((kind, src))
    levels = audio_probe_candidates(cands, seconds)
    return [{
        "kind": k, "src": s, "label": _audio_label(s),
        "usable": bool(lv.get("ok") and not lv.get("silent")),
        "max_volume": lv.get("max_volume"),
    } for (k, s), lv in zip(cands, levels)]

def audio_first_usable_mic():
    """返回第一个真的能用的麦克风; 没有就返回 None。走缓存, 不重复探测。"""
    for m in audio_list_mics_cached():
        if m["usable"]:
            return m
    return None

def _sink_idx(name):
    ok, out = _pactl("list", "short", "sinks")
    for ln in out.splitlines():
        f = ln.split()
        if len(f) >= 2 and f[1] == name:
            return f[0]
    return None

def _null_sink_module():
    ok, out = _pactl("list", "short", "modules")
    for ln in out.splitlines():
        if NULL_SINK in ln:
            return ln.split()[0]
    return None

def audio_out_mode():
    """声音去向: pc(电脑也响) / silent(只发手机, 电脑静音)。"""
    v = (load_config() or {}).get("audioOut")
    return "silent" if v == "silent" else "pc"

def _restore_pre_silent_volume():
    cfg = load_config() or {}
    v = cfg.get("preSilentVol")
    if not isinstance(v, int) or not (2 <= v <= 150):
        # 没有记录(旧版本留下的 1%)也要救回来, 否则切回电脑输出还是没声音。
        cur = get_pc_volume()
        v = 50 if (cur and (cur.get("vol") or 0) <= SILENT_VOL) else None
    if v:
        set_pc_volume(v)
    save_config({"preSilentVol": None})

def silent_sink_ensure():
    """确保虚拟输出存在, 并把正在播放的流都搬过去。返回 (ok, 说明)。"""
    if _sink_idx(NULL_SINK) is None:
        ok, out = _pactl("load-module", "module-null-sink",
                         "sink_name=" + NULL_SINK,
                         "sink_properties=device.description=MEOW-Silent")
        if not ok:
            return False, "建虚拟输出失败: " + out
    # 把**默认输出**也切到虚拟输出: 否则只对当时正在播的那几路生效, 之后新开的
    # 声音还是从扬声器出来(而且手机听不到) —— 用户要的是"电脑彻底不出声"。
    # 虚拟输出固定 100% 且不静音: 这样"转发给手机的是 100% 信号", 手机自己调音量。
    # 用户的要求: 电脑侧不要再参与音量调节, 只负责把满幅声音送出去。
    _pactl("set-sink-mute", NULL_SINK, "0")
    _pactl("set-sink-volume", NULL_SINK, "100%")
    if not _NULL_PREV_DEFAULT["sink"]:
        ok, cur = _pactl("get-default-sink")
        _NULL_PREV_DEFAULT["sink"] = (cur or "").strip() or "@DEFAULT_SINK@"
        _pactl("set-default-sink", NULL_SINK)
    idx = _sink_idx(NULL_SINK)
    n = 0
    ok, out = _pactl("list", "short", "sink-inputs")
    for ln in out.splitlines():
        f = ln.split()
        if len(f) > 1 and f[1] != idx and _pactl("move-sink-input", f[0], NULL_SINK)[0]:
            n += 1
    return True, "搬到虚拟输出 %d 路声音(本机不再出声)" % n

def silent_sink_release():
    """把流搬回默认输出并卸掉虚拟输出 —— 不做的话电脑会一直没声音。"""
    idx = _sink_idx(NULL_SINK)
    if idx is None:
        return
    n = 0
    ok, out = _pactl("list", "short", "sink-inputs")
    for ln in out.splitlines():
        f = ln.split()
        if len(f) > 1 and f[1] == idx and _pactl("move-sink-input", f[0], "@DEFAULT_SINK@")[0]:
            n += 1
    if _NULL_PREV_DEFAULT["sink"]:
        _pactl("set-default-sink", _NULL_PREV_DEFAULT["sink"])
        _NULL_PREV_DEFAULT["sink"] = ""
    mid = _null_sink_module()
    if mid:
        _pactl("unload-module", mid)
    audit("audio", "虚拟输出收工: 搬回 %d 路声音, 本机声音已恢复" % n)

def _audio_cmd(kind, src):
    """按 kind 组出 ffmpeg 采集命令(固定编码成 MP3 单声道)。"""
    # -fragment_size: pulse 采集每次读取的粒度。默认交给服务端决定, 在 PipeWire 上
    # 实测是"每 ~2 秒给一大块(12KB)"—— 音频就一段一段地到手机, 听着一直卡。
    # 压到 2048 字节(48k 单声道约 21ms)才能连续地取、连续地发。
    frag = ["-fragment_size", "2048"] if kind == "pulse" else []
    return [FFMPEG, "-hide_banner", "-loglevel", "error",
            "-f", kind, *frag, "-i", src,
            # 第二路: 无限静音, 只为保证"永远有输出"(见 AUDIO_FILTER 注释)
            "-f", "lavfi", "-i", SILENT_SRC,
            "-ac", "1", "-ar", str(AUDIO_RATE),
            # 兜底, 不是主力:
            #  aresample=async=1  补偿采集时钟与网络时钟的漂移(不补的话客户端缓冲
            #    会被慢慢抽干)。
            #  apad               源端一旦不出数据就补静音, 让流**永不结束**,
            #    客户端不会看到 EOF 而重连。
            # (2026-09-22 更正: "隔一阵卡一下"的真凶不是采集断流, 而是每来一个新
            #  请求就掐掉上一路采集 —— 见下面 _hub_* 共享采集那一段。)
            "-filter_complex", AUDIO_FILTER, "-map", "[aout]",
            "-c:a", "libmp3lame", "-b:a", AUDIO_BITRATE,
            "-flush_packets", "1",   # 每编完一包立刻吐出来(否则 ffmpeg 攒 ~2s/12KB 才发一次, 手机听感就是一段一段)
        "-f", "mp3", "-"]

_hub = {"key": None, "proc": None, "chunks": None, "stop": None,
        "subs": [], "first": b"", "bytes": 0, "gen": 0, "idle_epoch": 0,
        "t0": 0.0}      # 第一块音频到手(≈开始采到声音)的墙上时间, 算管道滞后用

def audio_hub_lag():
    """服务端这条采集管道**自身**滞后了多少秒(0 = 实时)。

    = 已经过去的墙上时间 - 已经吐出来的音频时长。
    ffmpeg 正常时它是 0 附近(实测稳态 ±30ms); 一旦机器被别的活儿压住、
    编码跟不上实时, 它会一直涨 —— 那时候手机上听到的就是"越拖越旧"的声音。
    """
    with _hub_lock:
        t0, n, proc = _hub["t0"], _hub["bytes"], _hub["proc"]
    if not t0 or proc is None or proc.poll() is not None:
        return None
    produced = n * 8.0 / (int(AUDIO_BITRATE.rstrip("k")) * 1000)
    return max(0.0, (time.time() - t0) - produced)

_audio_since = {}

def audio_chunk_capture_ms(nbytes):
    """这一块音频的**第一个采样**是什么时候采到的(服务端 epoch ms)。

    hub 是实时跑的: 位置 q 秒处的音频大约在 hub_t0 + q 被采到。
    这块是刚读出来的最后一块, 所以它的起始位置 = (已发出字节 - 本块字节) 换算成秒。
    """
    with _hub_lock:
        t0, total = _hub["t0"], _hub["bytes"]
    if not t0:
        return None
    pos = max(0.0, (total - nbytes) * 8.0 / (int(AUDIO_BITRATE.rstrip("k")) * 1000))
    return int((t0 + pos) * 1000)

def audio_since_set(sid, ms):
    if not sid or ms is None:
        return
    with _audio_since_lock:
        _audio_since[sid] = ms
        while len(_audio_since) > _AUDIO_SINCE_MAX:
            _audio_since.pop(next(iter(_audio_since)))

def audio_since_get(sid):
    if not sid:
        return None
    with _audio_since_lock:
        return _audio_since.get(sid)

def _hub_fan(proc, chunks, stop):
    """把采集队列的数据分发给所有订阅者(慢的客户端丢包但不踢)。"""
    try:
        while not stop.is_set():
            try:
                d = chunks.get(timeout=1.0)
            except queue.Empty:
                continue
            if d is None:
                break
            with _hub_lock:
                if _hub["proc"] is not proc:
                    return
                _hub["first"] = d
                _hub["bytes"] += len(d)     # 已发出的音频秒数(给"实际延时"用)
                for q in _hub["subs"]:
                    try:
                        q.put_nowait(d)
                    except queue.Full:
                        pass
    except Exception:
        pass
    finally:
        with _hub_lock:
            if _hub["proc"] is proc:
                _hub.update(key=None, proc=None, chunks=None, first=b"")
                for q in _hub["subs"]:
                    try:
                        q.put_nowait(None)
                    except queue.Full:
                        pass
                _hub["subs"] = []
        stop.set()

def _hub_stop_locked():
    """(调用方需持 _hub_lock) 收掉当前那路采集。"""
    p, st, subs = _hub["proc"], _hub["stop"], list(_hub["subs"])
    _hub.update(key=None, proc=None, chunks=None, first=b"", subs=[])
    if st is not None:
        st.set()
    if p is not None and p.poll() is None:
        _cam_stop(p)
    for q in subs:
        try:
            q.put_nowait(None)
        except queue.Full:
            pass

def _hub_stop_if_idle(epoch):
    with _hub_lock:
        if epoch == _hub["idle_epoch"] and not _hub["subs"]:
            _hub_stop_locked()

def _hub_detach(q):
    with _hub_lock:
        if q in _hub["subs"]:
            _hub["subs"].remove(q)
        idle = not _hub["subs"]
        _hub["idle_epoch"] += 1
        epoch = _hub["idle_epoch"]
    if idle:
        timer = threading.Timer(AUDIO_LINGER, _hub_stop_if_idle, args=(epoch,))
        timer.daemon = True
        timer.start()

def _hub_ensure(src, kind, subscriber):
    """在同一临界区内确保采集并订阅，返回 (proc, stop, err)。"""
    key = (src, kind)

    def usable():
        p = _hub["proc"]
        return _hub["key"] == key and p is not None and p.poll() is None

    def attach():
        _hub["idle_epoch"] += 1
        if _hub["first"]:
            subscriber.put_nowait(_hub["first"])
        _hub["subs"].append(subscriber)
        return _hub["proc"], _hub["stop"], ""

    with _hub_lock:
        if usable():
            return attach()
    with _audio_lock:
        with _hub_lock:
            if usable():
                return attach()
            _hub_stop_locked()
            proc, chunks, first, err = _audio_start(src, kind=kind)
            if proc is None:
                return None, None, err
            stop = threading.Event()
            _hub.update(key=key, proc=proc, chunks=chunks, stop=stop,
                        first=first, subs=[], bytes=0, t0=time.time(),
                        gen=_hub["gen"] + 1)     # 换了一路采集 -> 世代号 +1
            result = attach()
        threading.Thread(target=_hub_fan, args=(proc, chunks, stop),
                         daemon=True).start()
        return result

def _audio_start(src, first_timeout=4.0, kind="pulse"):
    # 读 ffmpeg 的 stdout 一律用 read1() 而不是 read():
    # read(n) 会**阻塞到攒满 n 字节**才返回 —— 48kbps 下 8192 字节约 1.4 秒,
    # 于是音频变成"每 1~2 秒一整段"地推给手机, 听感就是一段一段的卡顿
    # (实测: 回环 3.5s 才一次性给 8390 字节, 转发器那边每 2 秒一批)。
    # read1(n) 是"有多少给多少", 立刻返回, 流才是连续的。
    """起 ffmpeg 采声音, 等到流出第一块数据。返回 (proc, queue, first, err)。"""
    last_err = ""
    for args in (_audio_cmd(kind, src),):
        try:
            p = subprocess.Popen(args, stdout=subprocess.PIPE,
                                 stderr=subprocess.PIPE, env=x_env())
        except OSError as e:
            last_err = f"{e.__class__.__name__}: {e}"
            continue
        q = queue.Queue(maxsize=64)

        def reader(p=p, q=q):
            try:
                while True:
                    d = p.stdout.read1(4096)
                    if not d:
                        break
                    q.put(d)
            except (OSError, ValueError):
                pass
            finally:
                try:
                    q.put(None)
                except Exception:
                    pass

        threading.Thread(target=reader, daemon=True).start()
        try:
            first = q.get(timeout=first_timeout)
        except queue.Empty:
            first = None
        if first is not None:
            return p, q, first, ""
        try:
            p.kill()
        except OSError:
            pass
        try:
            err = p.stderr.read()
        except (OSError, ValueError):
            err = b""
        msg = err.decode("utf-8", "replace").strip().splitlines()
        if msg:
            last_err = (last_err + " | " if last_err else "") + msg[-1][:200]
        try:
            p.wait(timeout=2)
        except subprocess.TimeoutExpired:
            pass
    return None, None, None, last_err or "没有采集到声音"

def _audio_hint(err):
    e = (err or "").lower()
    if "busy" in e or "temporarily unavailable" in e:
        return "录音设备被占用(别的程序在用麦克风), 关掉后重试"
    if "no such device" in e or "cannot find" in e or "unknown input" in e:
        return "找不到录音设备(没接麦克风, 或音频服务没起来)"
    if "permission denied" in e:
        return "没有录音权限"
    return err or "未知错误"

def _audio_release_current(timeout=3.0):
    """收掉当前那路共享采集(退出/换源时用)。"""
    with _hub_lock:
        _hub_stop_locked()

AUDIO_BITRATE = "48k"

AUDIO_LINGER = 2.5

_hub_lock = threading.Lock()

_audio_since_lock = threading.Lock()

_AUDIO_SINCE_MAX = 32          # 只留最近这些条, 免得长跑攒一堆

_VIDIOC_S_CTRL = 0xC008561C            # _IOWR('V', 28, struct v4l2_control)

V4L2_CID_EXPOSURE_AUTO = 0x009A0901

V4L2_EXPOSURE_APERTURE_PRIORITY = 3    # uvcvideo 的"自动曝光"档(驱动默认值)

CAM_DEFAULT_DEV = "/dev/video0"

CAM_DEFAULT_SIZE = "640x480"

CAM_DEFAULT_FPS = 12

CAM_MAX_FPS = 60

CAM_INPUT_FPS = 30

CAM_QUALITY = 5

CAM_PING_EVERY = float(os.environ.get("MEOW_CAM_PING_EVERY") or 5)

CAM_VIEWER_TIMEOUT = float(os.environ.get("MEOW_CAM_VIEWER_TIMEOUT") or 20)

CAM_IO_TIMEOUT = max(10, CAM_VIEWER_TIMEOUT)  # IO 超时不早于观看心跳宽限

def _v4l2_is_capture(dev):
    """这个 /dev/videoN 真的能采集画面吗?

    笔记本内置摄像头常常注册**两个**节点: video0 是真采集, video1 往往只是
    metadata(给 ISP/人脸算法用), 拿它去采会直接失败。问一句 QUERYCAP 就知道。
    """
    try:
        fd = os.open(dev, os.O_RDWR | os.O_NONBLOCK)
    except OSError:
        return False
    try:
        buf = bytearray(104)
        fcntl.ioctl(fd, _VIDIOC_QUERYCAP, buf, True)
    except OSError:
        return False
    finally:
        try:
            os.close(fd)
        except OSError:
            pass
    return _caps_is_capture(buf)

AUDIO_RATE = 24000          # 语音够用, 省流量

_CAM_SIZES = ("320x240", "640x480", "1280x720", "1920x1080")

def _jpeg_frames(stream):
    """从连续的 MJPEG 字节流里切出一张张完整 JPEG(FFD8…FFD9)。

    ffmpeg -f mjpeg 输出的就是首尾相接的 JPEG, 没有长度前缀, 必须自己按标记分帧。
    帧数据里不会出现裸的 FFD9(字节填充会插 00), 所以找第一个 FFD9 是安全的。

    **必须用 read1() 而不是 read()** —— 和音频那条路同一个坑(见 _audio_start):
    `read(n)` 会一直阻塞到**攒满 n 字节**才返回。这里要 64KB, 而软编出来的帧
    只有 12KB(640x480), 等于硬等 5 帧凑齐才肯处理 —— 凭空给画面加了
    5/12fps ≈ **400ms** 的延时, 而且帧率被压成"一批一批"地跳。
    read1(n) 是"有多少给多少", 来一帧就切一帧。
    """
    buf = b""
    while True:
        chunk = stream.read1(65536)
        if not chunk:
            break
        buf += chunk
        while True:
            i = buf.find(b"\xff\xd8")
            if i < 0:
                buf = b""
                break
            if i:
                buf = buf[i:]
            j = buf.find(b"\xff\xd9", 2)
            if j < 0:
                break
            frame = buf[:j + 2]
            buf = buf[j + 2:]
            yield frame

_page_seen = {"t": 0.0}

_mics_lock = threading.Lock()

NULL_SINK = "meow_silent"

def _pactl(*args, timeout=6):
    """跑一条 pactl, 返回 (ok, 输出)。"""
    try:
        r = subprocess.run(["pactl", *args], env=x_env(),
                           capture_output=True, text=True, timeout=timeout)
        return r.returncode == 0, (r.stdout or r.stderr or "").strip()
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)

def get_pc_volume():
    """读默认输出设备的当前主音量。

    返回 {"vol": 0~150 整数(取声道最大值), "muted": bool, "sink": 名}；
    pactl 不可用 / 找不到默认设备时返回 None。
    """
    sink = _volume_target()
    if not sink:
        return None
    try:
        r = subprocess.run(["pactl", "get-sink-volume", sink],
                           env=x_env(), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    if r.returncode != 0:
        return None
    pcts = [int(x) for x in re.findall(r"(\d+)%", r.stdout or "")]
    if not pcts:
        return None
    vol = max(pcts)
    muted = False
    try:
        rm = subprocess.run(["pactl", "get-sink-mute", sink],
                            env=x_env(), capture_output=True, text=True, timeout=5)
        if rm.returncode == 0:
            muted = bool(re.search(r"mute:\s*yes", (rm.stdout or ""), re.I))
    except (OSError, subprocess.SubprocessError):
        pass
    return {"vol": vol, "muted": muted, "sink": sink}

def set_pc_volume(pct):
    """设默认输出设备主音量为 pct(0~150 整数)。返回 (ok, msg)。"""
    sink = _volume_target()
    if not sink:
        return False, "找不到默认输出设备(pactl get-default-sink 无输出)"
    try:
        pct = max(0, min(150, int(pct)))
    except (TypeError, ValueError):
        return False, "音量必须是 0~150 的整数"
    try:
        r = subprocess.run(["pactl", "set-sink-volume", sink, f"{pct}%"],
                           env=x_env(), capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        return False, f"调用 pactl 失败: {e}"
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "pactl 返回非零").strip()
    return True, "ok"

SILENT_VOL = 1        # "模拟输出"钉住的电脑音量(%): 1% 听不见, 但 monitor 仍有满幅信号

_NULL_PREV_DEFAULT = {"sink": ""}

_VIDIOC_QUERYCAP = 0x80685600          # _IOR('V', 0, struct v4l2_capability)

def _caps_is_capture(buf):
    """从 VIDIOC_QUERYCAP 的返回里判断能不能采画面(独立出来方便单测)。

    v4l2_capability: driver[16] card[32] bus_info[32] version[4] caps[4] device_caps[4]
                     -> caps 在 84, device_caps 在 88
    驱动若声明了 V4L2_CAP_DEVICE_CAPS, 要看 device_caps(整体 caps 是"整套设备"的)。
    """
    caps, dcaps = struct.unpack_from("<II", bytes(buf), 84)
    used = dcaps if caps & V4L2_CAP_DEVICE_CAPS else caps
    return bool(used & V4L2_CAP_VIDEO_CAPTURE)

def _volume_target():
    """音量滑块该调哪个 sink。

    这是**故意的**二级控制(用户明确要的语义):
      - 电脑输出: 调硬件默认输出 —— 就是电脑扬声器的音量
      - 模拟输出: 调**虚拟输出** —— 声音已经在那儿了, 于是滑块成了"发给手机的音量",
        手机上还能用自己的音量键再调一次, 两级互不冲突
    (原来靠"默认输出恰好被切成虚拟输出"间接实现, 太脆; 现在写死。)
    """
    if audio_out_mode() == "silent" and _sink_idx(NULL_SINK):
        return NULL_SINK
    return _default_sink_name()

SILENT_SRC = "anullsrc=channel_layout=mono:sample_rate=%d" % AUDIO_RATE

def _amix_opts():
    """amix 默认会把每路音量除以路数, 混静音会让真实音量掉一半, 必须关掉归一化。"""
    try:
        h = subprocess.run([FFMPEG, "-hide_banner", "-h", "filter=amix"],
                           capture_output=True, text=True, timeout=8).stdout
    except Exception:
        h = ""
    return ":normalize=0" if "normalize" in h else ",volume=2"   # 兼容老 ffmpeg
AUDIO_FILTER = ("[0:a]aresample=async=1:first_pts=0,apad[p];"
                "[p][1:a]amix=inputs=2:duration=longest" + _amix_opts() + "[aout]")

V4L2_CAP_VIDEO_CAPTURE = 0x00000001

V4L2_CAP_DEVICE_CAPS = 0x80000000
