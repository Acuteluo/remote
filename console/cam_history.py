"""采集模块历史图集: 定时拍一张, 最多保留 100 张。

用户需求(2026-12-22): 服务端按**本地时钟**每小时 00 / 20 / 40 分各拍一张
(一小时 3 张), 最多保留 100 张。图片存放在 DATA_DIR/cam_history/,
缩略图在其中的 thumbs/ 子目录。

与实时采集(/ws/cam、/ws/cam-stream)的配合(用户明确要求):
  - **摄像头已经开着**(有人在看实时画面): 直接取实时会话持续更新的最新一帧
    JPEG 归档, 不重新开设备、也不去关闭它(它本来就开着);
  - **摄像头没开**: 短暂开启采集一张, 拍完立刻关闭;
  - 两者都通过 media._cam_lock 串行, 不会撞上 Device or resource busy。
"""
import datetime
import os
import re
import shutil
import subprocess
import threading
import time

import media
from conf import DATA_DIR
from conf import audit
from xenv import FFMPEG
from xenv import x_env

HISTORY_DIR = os.path.join(DATA_DIR, "cam_history")

MAX_IMAGES = 100

# 本地时钟每小时的第 0 / 20 / 40 分钟(秒 0)各拍一张
SLOT_STEP_SECONDS = 20 * 60

CAPTURE_SIZE = "1280x720"
CAPTURE_FALLBACK_SIZE = "640x480"
CAPTURE_QUALITY = 4
THUMB_WIDTH = 320

# 打开摄像头后先让自动曝光稳定几秒再取帧: 刚开相机第一帧经常过曝/过暗。
# 可用环境变量压小, 方便测试。
WARMUP_SECONDS = float(os.environ.get("MEOW_CAM_HISTORY_WARMUP") or 5)

# 睡醒/时钟跳变后最多容忍这么久的迟到; 超过说明这个整点已经错过了, 不补拍
LATE_TOLERANCE = 120.0

_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_-]*\.jpg$")

_lock = threading.RLock()          # 保护目录/列表/状态
_thread = None
_stop = threading.Event()
_state = {"last_ok": None, "last_err": "", "last_ts": None, "last_name": ""}


def _thumb_dir():
    return os.path.join(HISTORY_DIR, "thumbs")


def _ensure_dir():
    os.makedirs(HISTORY_DIR, exist_ok=True)


def _image_files():
    """当前目录里的完整图片文件名(只认 YYYYMMDD-HHMMSS[-n].jpg), 按时间升序。"""
    try:
        names = [n for n in os.listdir(HISTORY_DIR) if _NAME_RE.match(n)]
    except OSError:
        return []
    return sorted(names)


def _prune_locked():
    names = _image_files()
    extra = len(names) - MAX_IMAGES
    if extra <= 0:
        return 0
    for name in names[:extra]:
        for path in (os.path.join(HISTORY_DIR, name),
                     os.path.join(_thumb_dir(), name)):
            try:
                os.unlink(path)
            except OSError:
                pass
    return extra


def prune():
    """立刻把图片裁到最多 MAX_IMAGES 张(启动时也调一次)。返回删了几张。"""
    with _lock:
        n = _prune_locked()
        return n


def list_images():
    """最新的在前; ts 是服务器本地时钟的毫秒时间戳。"""
    with _lock:
        _prune_locked()
        out = []
        for name in reversed(_image_files()):
            path = os.path.join(HISTORY_DIR, name)
            try:
                st = os.stat(path)
            except OSError:
                continue
            out.append({
                "name": name,
                "ts": int(st.st_mtime * 1000),
                "size": st.st_size,
                "thumb": os.path.isfile(os.path.join(_thumb_dir(), name)),
            })
        return out


def image_path(name, thumb=False):
    """把前端传来的文件名映射成真实路径; 路径穿越/非法名字一律返回 None。"""
    if not name or not _NAME_RE.match(name):
        return None
    if thumb:
        p = os.path.join(_thumb_dir(), name)
        if os.path.isfile(p):
            return p
    p = os.path.join(HISTORY_DIR, name)
    return p if os.path.isfile(p) else None


def _next_slot(now=None):
    """now 之后**严格下一个** 00/20/40 分整点的本地时间。"""
    if now is None:
        now = datetime.datetime.now()
    sec = now.minute * 60 + now.second + now.microsecond / 1e6
    nxt = (int(sec // SLOT_STEP_SECONDS) + 1) * SLOT_STEP_SECONDS
    return (now.replace(minute=0, second=0, microsecond=0)
            + datetime.timedelta(seconds=nxt))


def _valid_jpeg(path):
    try:
        size = os.path.getsize(path)
        if size < 100:
            return False
        with open(path, "rb") as f:
            head = f.read(2)
            f.seek(-2, os.SEEK_END)
            tail = f.read(2)
        return head == b"\xff\xd8" and tail == b"\xff\xd9"
    except OSError:
        return False


def _snapshot_attempts(dev, out):
    """单帧抓拍命令: 优先 USB MJPEG 输入, 兜底设备原生格式; 720p 失败退 480p。

    用 ffmpeg 的 select 滤镜先空跑 WARMUP_SECONDS 秒(自动曝光/白平衡稳定),
    只输出时间 >= 预热时长的那一帧, 然后 ffmpeg 退出、摄像头随手关闭。
    """
    base = [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
            "-f", "v4l2"]
    wait = ["-vf", "select='gte(t,%g)'" % WARMUP_SECONDS] if WARMUP_SECONDS > 0 else []
    attempts = []
    for size in (CAPTURE_SIZE, CAPTURE_FALLBACK_SIZE):
        tail = ["-video_size", size, "-framerate", str(media.CAM_INPUT_FPS),
                "-i", dev, *wait, "-frames:v", "1", "-q:v", str(CAPTURE_QUALITY),
                "-y", out]
        attempts.append([*base, "-input_format", "mjpeg", *tail])
        attempts.append([*base, *tail])
    return attempts


def _run_snapshot(dev, out, timeout=None):
    """短暂打开摄像头拍一张到 out; 成功返回 (True, "")。"""
    if timeout is None:
        timeout = max(8.0, WARMUP_SECONDS + 5.0)
    pdeath = (getattr(media.STREAM_ENGINE, "_set_pdeathsig", None)
              if getattr(media, "STREAM_ENGINE", None) else None)
    last_err = ""
    for args in _snapshot_attempts(dev, out):
        try:
            r = subprocess.run(args, capture_output=True, timeout=timeout,
                               env=x_env(), preexec_fn=pdeath)
        except (OSError, subprocess.SubprocessError) as e:
            last_err = f"{e.__class__.__name__}: {e}"
            continue
        if r.returncode == 0 and _valid_jpeg(out):
            return True, ""
        msg = (r.stderr or b"").decode("utf-8", "replace").strip().splitlines()
        if msg:
            last_err = msg[-1][:200]
        try:
            os.unlink(out)
        except OSError:
            pass
    return False, last_err or "摄像头没有输出画面"


def _make_thumb(src, name):
    """给刚存的图生成一张 320 宽缩略图; 失败就当没有(前端退回原图)。"""
    tdir = _thumb_dir()
    try:
        os.makedirs(tdir, exist_ok=True)
        tmp = os.path.join(tdir, ".thumb-%d-%d.jpg" % (os.getpid(), time.time_ns()))
        r = subprocess.run(
            [FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-y",
             "-i", src, "-vf", "scale=%d:-2" % THUMB_WIDTH,
             "-frames:v", "1", "-q:v", "6", tmp],
            capture_output=True, timeout=8, env=x_env())
        if r.returncode == 0 and _valid_jpeg(tmp):
            os.replace(tmp, os.path.join(tdir, name))
        else:
            try:
                os.unlink(tmp)
            except OSError:
                pass
    except (OSError, subprocess.SubprocessError):
        pass


def _set_state(ok, info, name=""):
    with _lock:
        _state.update(last_ok=bool(ok), last_err="" if ok else str(info)[:300],
                      last_ts=int(time.time() * 1000),
                      last_name=name if ok else "")


def _log(audit_fn, msg):
    try:
        (audit_fn or audit)("cam", msg)
    except Exception:
        pass


def _fail(audit_fn, err):
    hint = media._cam_hint(err)
    _set_state(False, hint)
    _log(audit_fn, "历史图集: 自动拍摄失败: " + hint)
    return False, hint


def _live_snapshot(wait=3.0):
    """摄像头是否已被实时画面打开? 打开就返回它最新的一帧 JPEG。

    返回 (live, jpg): live=True 表示实时会话正在用摄像头, jpg 是它的最新画面
    (刚启动还没出帧时最多等 wait 秒)。整个过程**只读**会话里的快照, 不碰设备、
    不打断也不关闭实时采集。
    """
    end = time.time() + wait
    while True:
        proc = media._cam_session.get("proc")
        if proc is None or proc.poll() is not None:
            return False, None
        snap = media._cam_session.get("snapshot")
        jpg = snap.get("jpg") if isinstance(snap, dict) else None
        if jpg:
            return True, jpg
        if time.time() >= end:
            return True, None
        time.sleep(0.05)


def _archive_live_jpeg(jpg, audit_fn=None):
    tmp = os.path.join(
        HISTORY_DIR, ".capture-%d-%d.jpg" % (os.getpid(), time.time_ns()))
    try:
        _ensure_dir()
        with open(tmp, "wb") as f:
            f.write(jpg)
            f.flush()
            os.fsync(f.fileno())
    except OSError as e:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return _fail(audit_fn, "保存历史图片失败: %s" % e)
    if not _valid_jpeg(tmp):
        try:
            os.unlink(tmp)
        except OSError:
            pass
        return _fail(audit_fn, "实时画面数据无效, 本次跳过")
    return _publish_file(tmp, audit_fn, source="复用实时画面")


def _publish_file(tmp_path, audit_fn=None, source="自动拍摄"):
    stamp = datetime.datetime.now()
    base = stamp.strftime("%Y%m%d-%H%M%S")
    with _lock:
        _ensure_dir()
        name = base + ".jpg"
        n = 2
        while os.path.exists(os.path.join(HISTORY_DIR, name)):
            name = "%s-%d.jpg" % (base, n)
            n += 1
        final_path = os.path.join(HISTORY_DIR, name)
        try:
            os.replace(tmp_path, final_path)
        except OSError as e:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass
            return _fail(audit_fn, "保存历史图片失败: %s" % e)
    _make_thumb(final_path, name)
    with _lock:
        _prune_locked()
    _set_state(True, "", name=name)
    _log(audit_fn, "历史图集: 自动拍摄 %s (%s)" % (name, source))
    return True, name


def capture_once(dev=None, audit_fn=None):
    """拍一张并归档。返回 (ok, name 或错误说明)。

    摄像头已开(有人在看实时画面)时直接复用当前画面, 不关闭它;
    没开时短暂打开设备拍一张、拍完关闭。

    dev 显式传入时不再检查设备节点是否存在(测试用虚拟设备); 正常调度不传,
    从 cam_devices() 里取第一个能采集的节点。
    """
    if not shutil.which(FFMPEG):
        return _fail(audit_fn, "未安装 ffmpeg, 无法拍摄历史图片")

    for _ in range(3):
        live, jpg = _live_snapshot()
        if live:
            if not jpg:
                return _fail(audit_fn, "摄像头正在实时画面中使用, 但暂时没拿到画面, 本次跳过")
            return _archive_live_jpeg(jpg, audit_fn)

        with media._cam_lock:
            proc = media._cam_session.get("proc")
            if proc is not None and proc.poll() is None:
                # 拿锁前刚好有实时会话开起来了: 放锁, 回到上面复用它的画面
                continue
            if dev is None:
                devs = media.cam_devices()
                target = devs[0] if devs else None
                if not target or not os.path.exists(target):
                    return _fail(audit_fn, "没有找到摄像头设备 (/dev/video*)")
            else:
                target = dev
            media._cam_auto_exposure(target)
            _ensure_dir()
            tmp = os.path.join(
                HISTORY_DIR, ".capture-%d-%d.jpg" % (os.getpid(), time.time_ns()))
            ok, err = _run_snapshot(target, tmp)
            if not ok:
                try:
                    os.unlink(tmp)
                except OSError:
                    pass
                return _fail(audit_fn, err)
        # 已退出 media 锁: 摄像头进程已退出并释放设备; 归档/缩略图在外面做
        src = "短暂开启摄像头"
        if WARMUP_SECONDS > 0:
            src += "(等待 %g 秒自动曝光)" % WARMUP_SECONDS
        return _publish_file(tmp, audit_fn, source=src)
    return _fail(audit_fn, "摄像头状态反复变化, 本次跳过")

def api_state():
    images = list_images()
    with _lock:
        last = dict(_state)
    nxt = _next_slot()
    return {
        "ok": True,
        "images": images,
        "max": MAX_IMAGES,
        "next": int(nxt.timestamp() * 1000),
        "last": last,
    }


def _schedule_loop(audit_fn=None):
    target = _next_slot()
    while not _stop.is_set():
        now = datetime.datetime.now()
        if now >= target:
            late = (now - target).total_seconds()
            if late <= LATE_TOLERANCE:
                try:
                    capture_once(audit_fn=audit_fn)
                except Exception as e:      # 调度线程不能因一次异常就死掉
                    _set_state(False, "内部错误: %s" % e)
                    _log(audit_fn, "历史图集: 内部错误: %s" % e)
            else:
                _log(audit_fn, "历史图集: 错过 %s 的拍摄(迟到 %.0fs), 等下一个整点"
                     % (target.strftime("%H:%M"), late))
            target = _next_slot(datetime.datetime.now())
            continue
        wait = (target - now).total_seconds()
        # 分段睡: 系统休眠/改时间后能按墙钟重新对齐, 不会在错误的时刻拍
        _stop.wait(min(max(wait, 0.05), 5.0))


def start(audit_fn=None):
    """启动后台定时拍摄(幂等)。只在正式服务器进程里调用。"""
    global _thread
    with _lock:
        _ensure_dir()
        _prune_locked()
        if _thread is not None and _thread.is_alive():
            return
        _stop.clear()
        _thread = threading.Thread(target=_schedule_loop, args=(audit_fn,),
                                   name="cam-history", daemon=True)
        _thread.start()
