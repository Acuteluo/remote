"""桌面视频和 WebRTC 共用的 X11 输入与光标识别。"""

import ctypes
import ctypes.util
import threading


def dispatch_input(injector, msg):
    """分发键鼠消息。返回是否刚释放鼠标，供视频连接延迟检查文本光标。"""
    t = msg.get("t")
    if t == "m":
        injector.move(msg.get("x", 0.5), msg.get("y", 0.5))
    elif t == "b":
        down = bool(msg.get("down", 1))
        injector.button(msg.get("btn", 1), down, msg.get("x"), msg.get("y"))
        return not down
    elif t == "c":
        btn = msg.get("btn", 1)
        injector.button(btn, True, msg.get("x"), msg.get("y"))
        injector.button(btn, False)
        return True
    elif t == "w":
        injector.wheel(msg.get("dx", 0), msg.get("dy", 0), msg.get("x"), msg.get("y"))
    elif t == "k":
        injector.key(msg.get("ks", 0), bool(msg.get("down", 1)))
    return False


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
