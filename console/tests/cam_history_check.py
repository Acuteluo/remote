#!/usr/bin/env python3
"""历史图集自检: 定时点、最多 100 张、实时画面复用(不关摄像头)、离线短暂开拍、
列表/图片接口与鉴权、前端入口/页面元素。

用法: python3 tests/cam_history_check.py
"""
import base64
import datetime
import http.client
import json
import os
import shutil
import socket
import subprocess
import sys
import tempfile
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)
sys.path.insert(0, HERE)

import cam_history  # noqa: E402
import media  # noqa: E402
import stream_engine as SE  # noqa: E402
from xenv import FFMPEG  # noqa: E402

OK, BAD = [], []


def chk(name, cond, extra=""):
    (OK if cond else BAD).append(name)
    print(f"  {'✓' if cond else '★'} {name}" + (f"   {extra}" if extra else ""))


def fake_lavfi_attempts(dev, out):
    return [[FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin",
             "-f", "lavfi", "-i", "testsrc=size=320x240:rate=5",
             "-frames:v", "1", "-q:v", "5", "-y", out]]


class FakeProc:
    def __init__(self):
        self.pid = 999999
        self.killed = False
        self.terminated = False

    def poll(self):
        return None

    def kill(self):
        self.killed = True

    def terminate(self):
        self.terminated = True


def test_slots():
    print("【1】本地时钟 00/20/40 分整点")
    n = cam_history._next_slot
    chk("05:00:00 -> 05:20", n(datetime.datetime(2026, 12, 22, 5, 0, 0)) ==
        datetime.datetime(2026, 12, 22, 5, 20, 0))
    chk("05:19:59 -> 05:20", n(datetime.datetime(2026, 12, 22, 5, 19, 59)) ==
        datetime.datetime(2026, 12, 22, 5, 20, 0))
    chk("05:20:00.000001 -> 05:40",
        n(datetime.datetime(2026, 12, 22, 5, 20, 0, 1)) ==
        datetime.datetime(2026, 12, 22, 5, 40, 0))
    chk("05:59:59 -> 06:00", n(datetime.datetime(2026, 12, 22, 5, 59, 59)) ==
        datetime.datetime(2026, 12, 22, 6, 0, 0))


def test_capture_and_prune(tmp):
    print("【2】离线拍摄 + 实时拍摄(复用画面不关摄像头)")
    hdir = os.path.join(tmp, "hist")
    cam_history.HISTORY_DIR = hdir
    cam_history._state.update(last_ok=None, last_err="", last_ts=None, last_name="")

    orig_attempts = cam_history._snapshot_attempts
    orig_exposure = media._cam_auto_exposure
    warm_cmd = orig_attempts("/dev/video0", os.path.join(tmp, "probe.jpg"))[0]
    warm_expr = "gte(t,%g)" % cam_history.WARMUP_SECONDS
    chk("离线抓拍会等待自动曝光稳定",
        any(warm_expr in a for a in warm_cmd) and "-frames:v" in warm_cmd,
        f"预热 {cam_history.WARMUP_SECONDS:g}s")
    cam_history._snapshot_attempts = fake_lavfi_attempts
    media._cam_auto_exposure = lambda dev: None
    try:
        # 摄像头没开: 走短暂开拍分支
        ok, info = cam_history.capture_once(dev="/dev/video0", audit_fn=lambda *a: None)
        chk("离线分支拍摄成功", ok and info.endswith(".jpg"), str(info))
        p = cam_history.image_path(info)
        chk("生成原图(jpeg)", bool(p) and cam_history._valid_jpeg(p),
            f"{os.path.getsize(p)}B" if p and os.path.exists(p) else "")
        tp = cam_history.image_path(info, thumb=True)
        chk("生成缩略图", bool(tp) and os.path.isfile(tp) and
            os.path.dirname(tp) == os.path.join(hdir, "thumbs"))
        lst = cam_history.list_images()
        chk("列表含 ts/name/thumb", len(lst) == 1 and all(
            k in lst[0] for k in ("name", "ts", "thumb", "size")) and lst[0]["thumb"])

        # 摄像头已经开着: 直接取实时画面, 不重开设备、不关闭会话
        fake_proc = FakeProc()
        live_jpg = open(p, "rb").read()
        snap = {"jpg": live_jpg, "ts": int(time.time() * 1000)}
        media._cam_session["proc"] = fake_proc
        media._cam_session["stop"] = None
        media._cam_session["snapshot"] = snap
        ok2, info2 = cam_history.capture_once(
            dev="/dev/video0", audit_fn=lambda *a: None)
        chk("实时分支拍摄成功", ok2 and info2.endswith(".jpg"), str(info2))
        chk("实时会话仍开着(proc 未清、未 kill)",
            media._cam_session.get("proc") is fake_proc and not fake_proc.killed
            and not fake_proc.terminated and fake_proc.poll() is None)
        chk("实时快照未被清掉", media._cam_session.get("snapshot") is snap
            and snap.get("jpg") is live_jpg)
    finally:
        media._cam_session.update(proc=None, stop=None, snapshot=None)
        cam_history._snapshot_attempts = orig_attempts
        media._cam_auto_exposure = orig_exposure

    # 实时会话刚开、snapshot 还没来: 应等待它出第一帧
    def later():
        time.sleep(0.25)
        snap = media._cam_session.get("snapshot")
        if isinstance(snap, dict):
            snap["jpg"] = live_jpg
    fake_proc = FakeProc()
    snap = {"jpg": None, "ts": 0}
    media._cam_session.update(proc=fake_proc, stop=None, snapshot=snap)
    import threading
    threading.Thread(target=later, daemon=True).start()
    t0 = time.time()
    live, jpg = cam_history._live_snapshot(wait=2.0)
    chk("实时画面稍后出帧也能等到", live and jpg is live_jpg,
        f"{(time.time() - t0):.2f}s")
    media._cam_session.update(proc=None, stop=None, snapshot=None)

    print("【3】最多保留 100 张 + 路径安全")
    hdir2 = os.path.join(tmp, "hist2")
    cam_history.HISTORY_DIR = hdir2
    os.makedirs(os.path.join(hdir2, "thumbs"), exist_ok=True)
    for i in range(105):
        # 名字按时间递增, 便于断言删掉的是最旧的 5 张
        name = "20261222-050000-%03d.jpg" % i
        open(os.path.join(hdir2, name), "wb").write(b"x" * 200)
        open(os.path.join(hdir2, "thumbs", name), "wb").write(b"t" * 20)
    removed = cam_history.prune()
    names = cam_history._image_files()
    chk("裁剪到 100 张", len(names) == 100 and removed == 5,
        f"removed={removed}, left={len(names)}")
    chk("删的是最旧的 5 张", names[0] == "20261222-050000-005.jpg"
        and names[-1] == "20261222-050000-104.jpg")
    chk("缩略图同步删除", not os.path.exists(
        os.path.join(hdir2, "thumbs", "20261222-050000-000.jpg")))
    chk("路径穿越被拒", cam_history.image_path("../config.json") is None
        and cam_history.image_path("/etc/passwd") is None
        and cam_history.image_path("") is None)
    chk("api_state 结构", all(k in cam_history.api_state() for k in (
        "ok", "images", "max", "next", "last")))


def test_live_pipeline_hooks():
    print("【4】实时链路: MJPEG 抽帧回调 + H264 第二路 JPEG 输出")
    orig_attempts = media._cam_attempts
    media._cam_attempts = lambda dev, size, fps: [[
        FFMPEG, "-hide_banner", "-loglevel", "error", "-nostdin", "-re",
        "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
        "-c:v", "mjpeg", "-q:v", "5", "-f", "mjpeg", "-"]]
    snap = {"jpg": None, "ts": 0}
    proc = None
    try:
        proc, q, err = media._cam_start(
            "/dev/video0", "320x240", 10,
            on_frame=lambda ts, f: snap.update(jpg=f, ts=ts))
        end = time.time() + 3
        while time.time() < end and not snap["jpg"]:
            time.sleep(0.05)
        chk("MJPEG 实时会话留下最新一帧供图集复用",
            proc is not None and bool(snap["jpg"]) and
            snap["jpg"][:2] == b"\xff\xd8" and snap["jpg"][-2:] == b"\xff\xd9")
    finally:
        if proc is not None:
            media._cam_stop(proc)
        media._cam_attempts = orig_attempts

    # H264/HEVC 命令里追加第二路 1fps MJPEG 输出(验证真的能出 JPEG)
    cmd = SE.build_cam_h264_attempts(
        FFMPEG, "/dev/video0", size="640x480", fps=15, fmt="annexb",
        vaapi=False, snapshot_fd=9)[0]
    chk("H264 命令带 snapshot 第二输出",
        "pipe:9" in cmd and cmd[cmd.index("-map") + 1] == "0:v")
    chk("H264 命令主输出不变", "-f" in cmd and "h264" in cmd)
    r, w = os.pipe()
    test_cmd = [FFMPEG, "-hide_banner", "-loglevel", "error",
                "-f", "lavfi", "-i", "testsrc=size=320x240:rate=10",
                "-c:v", "libx264", "-preset", "ultrafast", "-tune", "zerolatency",
                "-f", "h264", "-", *SE._cam_snapshot_args(w)]
    p = subprocess.Popen(test_cmd, stdout=subprocess.PIPE,
                         stderr=subprocess.PIPE, pass_fds=(w,))
    os.close(w)
    s = os.fdopen(r, "rb")
    try:
        gen = media._jpeg_frames(s)
        jpg = next(gen)
        chk("H264 第二输出确实产出完整 JPEG",
            jpg[:2] == b"\xff\xd8" and jpg[-2:] == b"\xff\xd9", f"{len(jpg)}B")
    except Exception as e:
        chk("H264 第二输出确实产出完整 JPEG", False, str(e))
    finally:
        try:
            p.kill()
            p.wait(timeout=2)
        except Exception:
            pass
        s.close()


def test_pages():
    print("【5】页面入口与静态资源")
    cam = open(os.path.join(CONSOLE, "templates", "cam.html"), encoding="utf-8").read()
    gal = open(os.path.join(CONSOLE, "templates", "gallery.html"), encoding="utf-8").read()
    js = open(os.path.join(CONSOLE, "static", "gallery.js"), encoding="utf-8").read()
    chk("采集页底部有历史图集按钮且指向 /cam/gallery",
        'id="cam-gallery-btn"' in cam and 'href="/cam/gallery"' in cam
        and "历史图集" in cam)
    chk("图集页有缩略图墙/大图查看/刷新", all(x in gal for x in (
        'id="gal-groups"', 'id="gal-viewer"', 'id="gal-refresh"',
        'id="gal-full"', 'id="gal-zoom"', 'src="/static/gallery.js"')))
    chk("gallery.js 接上列表/缩略图/大图接口",
        "/api/cam/history" in js and "thumb=1" in js and "gal-full" in js
        and "encodeURIComponent" in js)
    chk("大图支持双指/双击/滚轮缩放与拖动", all(x in js for x in (
        "touchstart", "touchmove", "touchend", "dblclick", "wheel",
        "toggleZoomAt", "zoomAt", "clampPan", "ZMAX = 8")))
    chk("采集页说明已写明自动拍摄与实时采集的关系",
        "00 / 20 / 40" in cam and "历史图集" in cam)


def wait_port(port, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        s = socket.socket()
        s.settimeout(1)
        try:
            s.connect(("127.0.0.1", port))
            return True
        except OSError:
            time.sleep(0.3)
        finally:
            s.close()
    return False


def test_http(tmp):
    print("【6】HTTP 路由/鉴权(隔离实例)")
    port = 18931
    hdir = os.path.join(tmp, "http-hist")
    os.makedirs(os.path.join(hdir, "thumbs"), exist_ok=True)
    helper = os.path.join(tmp, "helper")
    with open(helper, "wb") as f:
        f.write(b"\xff\xd8" + b"p" * 300 + b"\xff\xd9")
    name = "20261222-052000.jpg"
    shutil.copyfile(helper, os.path.join(hdir, name))
    audit_tmp = os.path.join(tmp, "audit.log")
    wrapper = (
        "import importlib.util\n"
        "spec = importlib.util.spec_from_file_location('srv', %r)\n"
        "m = importlib.util.module_from_spec(spec); spec.loader.exec_module(m)\n"
        "m.AUDIT_FILE = %r\n"
        "m.cam_history.HISTORY_DIR = %r\n"
        "m.cam_history.start = lambda *a, **k: None\n"
        "m.cam_devices = lambda *a, **k: ['/dev/video0']\n"
        "m.cam_label = lambda d: 'Fake Camera'\n"
        "m.state.PORT = %d\n"
        "m.main()\n"
    ) % (os.path.join(CONSOLE, "server.py"), audit_tmp, hdir, port)
    proc = subprocess.Popen([sys.executable, "-c", wrapper], cwd=CONSOLE,
                            stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    try:
        if not wait_port(port):
            err = proc.stderr.read().decode("utf-8", "replace")[:400]
            chk("隔离实例启动", False, err)
            return
        from _auth import login_body
        c = http.client.HTTPConnection("127.0.0.1", port, timeout=8)
        c.request("POST", "/login", login_body(),
                  {"Content-Type": "application/x-www-form-urlencoded"})
        r = c.getresponse(); r.read()
        ck = (r.getheader("Set-Cookie") or "").split(";")[0]
        chk("隔离实例登录", bool(ck))

        def req(path, cookie=True, timeout=8):
            cc = http.client.HTTPConnection("127.0.0.1", port, timeout=timeout)
            hdr = {"Cookie": ck} if (cookie and ck) else {}
            cc.request("GET", path, None, hdr)
            rr = cc.getresponse()
            return rr.status, rr.read(), dict(rr.getheaders())

        st, body, _ = req("/cam")
        chk("GET /cam 含历史图集入口", st == 200 and b"cam-gallery-btn" in body)
        st, body, _ = req("/cam/gallery")
        chk("GET /cam/gallery 页面可访问", st == 200 and b"gal-groups" in body)
        st, body, _ = req("/api/cam/history")
        try:
            j = json.loads(body)
        except Exception:
            j = {}
        chk("GET /api/cam/history 列表", st == 200 and j.get("ok") is True
            and len(j.get("images") or []) == 1 and j.get("max") == 100)
        st, body, hdr = req("/api/cam/history/img?name=" + name)
        chk("GET 原图 200 image/jpeg", st == 200 and
            "image/jpeg" in (hdr.get("Content-Type") or "") and body[:2] == b"\xff\xd8")
        st, body, hdr = req("/api/cam/history/img?name=" + name + "&thumb=1")
        chk("缺缩略图时自动退回原图", st == 200 and body[:2] == b"\xff\xd8")
        st, _, _ = req("/api/cam/history/img?name=../config.json")
        chk("图片接口拒绝路径穿越", st == 404)
        st, _, _ = req("/api/cam/history", cookie=False)
        chk("未登录列表接口被拦(302)", st == 302, f"HTTP {st}")
        st, _, _ = req("/cam/gallery", cookie=False)
        chk("未登录图集页被拦(302)", st == 302, f"HTTP {st}")
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=3)
        except subprocess.TimeoutExpired:
            proc.kill()


def main():
    tmp = tempfile.mkdtemp(prefix="cam-history-check-")
    try:
        test_slots()
        test_capture_and_prune(tmp)
        test_live_pipeline_hooks()
        test_pages()
        test_http(tmp)
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    print()
    print("=" * 46)
    print(f"通过 {len(OK)} 项, 失败 {len(BAD)} 项")
    for n in BAD:
        print("  失败:", n)
    return 1 if BAD else 0


if __name__ == "__main__":
    sys.exit(main())
