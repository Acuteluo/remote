"""X11 输入注入(键鼠/滚轮/组合键)、逐字与批量打字、输入法门禁、粘贴投递。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import queue
import re
import shutil
import subprocess
import threading
import time
from xenv import screen_size
from xenv import x_env
from xenv import dock_state
from conf import load_config
from conf import audit
from clip import clip_set
from clip import clip_get

_edge_last = [0.0]

def edge_nudge(edge, fx, fy, fbw, fbh):
    """把真实指针钉到屏幕最边缘的精确像素行。

    为什么需要: Ubuntu Dock 的自动隐藏有两条路 ——
      a) require-pressure-to-show=true  -> 压力屏障, VNC/XTEST 的绝对跳转不触发;
      b) require-pressure-to-show=false -> docking.js 的驻留机制, 但判定是
         y == monitor.y + monitor.height - 1, 严格相等, 差一像素就不弹。
    而 x11vnc 用了 -scale 1/2, 客户端能寻址的最后一行换算回物理坐标总差 1~2px,
    所以这里按比例算出真实坐标, 用 xdotool 直接钉死。
    """
    w, h = screen_size()
    if not w or not h:
        return False, "无法获取屏幕尺寸(会话环境未探测到?)"
    with _edge_lock:
        now = time.time()
        if now - _edge_last[0] < 0.12:      # 限流, 别把 X 打满
            return True, "throttled"
        _edge_last[0] = now
    x = int(round(fx * (w / fbw))) if fbw else w // 2
    y = int(round(fy * (h / fbh))) if fbh else h // 2
    # 驻留判定要求 x 严格落在 workarea 内部(不含两端), 所以夹在 [1, w-2]
    x = max(1, min(w - 2, x))
    y = max(0, min(h - 1, y))
    if edge == "bottom":
        y = h - 1
    elif edge == "top":
        y = 0
    elif edge == "left":
        x = 0
    elif edge == "right":
        x = w - 1
    else:
        return False, "未知边缘"
    if not shutil.which("xdotool"):
        return False, "xdotool 未安装"
    try:
        subprocess.run(["xdotool", "mousemove", str(x), str(y)], env=x_env(),
                       capture_output=True, timeout=5)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return True, f"{x},{y}"


_dock_peek_lock = threading.Lock()
_dock_peek_state = {"gen": 0, "timer": None, "orig": None, "edge_pt": None}


def _query_mouse_xy():
    out = subprocess.run(
        ["xdotool", "getmouselocation", "--shell"],
        env=x_env(), capture_output=True, text=True, timeout=3,
    )
    if out.returncode != 0:
        return None
    vals = {}
    for line in out.stdout.splitlines():
        if "=" in line:
            k, v = line.split("=", 1)
            vals[k.strip()] = v.strip()
    try:
        return int(vals["X"]), int(vals["Y"])
    except (KeyError, ValueError):
        return None


def _move_mouse_xy(x, y):
    subprocess.run(
        ["xdotool", "mousemove", str(int(x)), str(int(y))],
        env=x_env(), capture_output=True, timeout=3,
    )


def dock_peek(duration=2.5, edge=None, action="peek"):
    """把指针移到系统 Dock 边缘触发弹出，默认停留 duration(2.5s)后自动放回原位。"""
    if not shutil.which("xdotool"):
        return False, "xdotool 未安装"
    w, h = screen_size()
    if not w or not h:
        return False, "无法获取屏幕尺寸"

    with _dock_peek_lock:
        _dock_peek_state["gen"] += 1
        gen = _dock_peek_state["gen"]
        old_timer = _dock_peek_state["timer"]
        if old_timer:
            old_timer.cancel()
            _dock_peek_state["timer"] = None

        if action == "hide":
            orig = _dock_peek_state["orig"]
            edge_pt = _dock_peek_state["edge_pt"]
            _dock_peek_state["orig"] = None
            _dock_peek_state["edge_pt"] = None
            if orig:
                try:
                    cur = _query_mouse_xy()
                    if not edge_pt or not cur or (
                        abs(cur[0] - edge_pt[0]) <= 4 and abs(cur[1] - edge_pt[1]) <= 4
                    ):
                        _move_mouse_xy(orig[0], orig[1])
                except (OSError, subprocess.SubprocessError) as e:
                    return False, str(e)
            return True, "hidden"

        st = dock_state()
        if edge not in ("bottom", "left", "right", "top"):
            edge = st.get("position") if st.get("ok") else None
            if edge not in ("bottom", "left", "right", "top"):
                edge = "bottom"

        if _dock_peek_state["orig"] is None:
            try:
                _dock_peek_state["orig"] = _query_mouse_xy()
            except (OSError, subprocess.SubprocessError):
                _dock_peek_state["orig"] = None

        if edge == "bottom":
            ex, ey = max(1, min(w - 2, w // 2)), h - 1
        elif edge == "top":
            ex, ey = max(1, min(w - 2, w // 2)), 0
        elif edge == "left":
            ex, ey = 0, max(1, min(h - 2, h // 2))
        else:
            ex, ey = w - 1, max(1, min(h - 2, h // 2))

        _dock_peek_state["edge_pt"] = (ex, ey)
        try:
            _move_mouse_xy(ex, ey)
        except (OSError, subprocess.SubprocessError) as e:
            _dock_peek_state["orig"] = None
            _dock_peek_state["edge_pt"] = None
            return False, str(e)

        dur = max(0.2, min(10.0, float(2.5 if duration is None else duration)))

        def _restore():
            with _dock_peek_lock:
                if _dock_peek_state["gen"] != gen:
                    return
                orig = _dock_peek_state["orig"]
                ept = _dock_peek_state["edge_pt"]
                _dock_peek_state["orig"] = None
                _dock_peek_state["edge_pt"] = None
                _dock_peek_state["timer"] = None
            if not orig:
                return
            try:
                cur = _query_mouse_xy()
                if not ept or not cur or (
                    abs(cur[0] - ept[0]) <= 4 and abs(cur[1] - ept[1]) <= 4
                ):
                    _move_mouse_xy(orig[0], orig[1])
            except (OSError, subprocess.SubprocessError):
                pass

        t = threading.Timer(dur, _restore)
        t.daemon = True
        t.start()
        _dock_peek_state["timer"] = t
        return True, f"{edge}:{ex},{ey}"

_XIN_MAX_DEPTH = 20

_XIN_Q = queue.Queue(maxsize=_XIN_MAX_DEPTH)

_XIN_LOCK = threading.Lock()

_XIN_WORKER = None

class InputResult(tuple):
    """保持二元返回值兼容性，同时标明失败后是否能安全改走键入。"""
    def __new__(cls, ok, msg, retry_safe=False):
        result = super().__new__(cls, (ok, msg))
        result.retry_safe = retry_safe
        return result

class _InputJob:
    def __init__(self, fn):
        self.fn = fn
        self.done = threading.Event()
        self.lock = threading.Lock()
        self.started = False
        self.cancelled = False
        self.result = None

def _xin_worker_loop():
    while True:
        job = _XIN_Q.get()
        if job is None:
            return
        with job.lock:
            if job.cancelled:
                job.done.set()
                continue
            job.started = True
        try:
            job.result = job.fn()
        except Exception as e:                      # 绝不能让工作线程死掉
            job.result = InputResult(False, f"输入线程异常: {e}")
        finally:
            job.done.set()

def _xin_ensure_worker():
    global _XIN_WORKER
    with _XIN_LOCK:
        if _XIN_WORKER is None or not _XIN_WORKER.is_alive():
            _XIN_WORKER = threading.Thread(target=_xin_worker_loop,
                                           name="xinject", daemon=True)
            _XIN_WORKER.start()

_XIN_MAX_WAIT = 120.0               # 单个任务的最长等待, 防止 HTTP 线程无限堆积

_last_ime_logged = "init"           # 输入法门禁结果只在变化时记一条

def _xin_submit(fn, budget):
    """把一个输入动作丢进串行队列并等它执行完。budget 是耐心上限(秒)。"""
    _xin_ensure_worker()
    depth = _XIN_Q.qsize()
    if depth >= _XIN_MAX_DEPTH:
        # 宁可明确报错, 也不能让 HTTP 线程无上限地堆下去 —— 那才是真的卡死
        return False, f"输入队列拥塞(积压 {depth} 个), 请稍后再试"
    job = _InputJob(fn)
    try:
        _XIN_Q.put_nowait(job)
    except queue.Full:
        return InputResult(False, "输入队列已满，请稍后再试")
    wait = min(_XIN_MAX_WAIT, max(budget, 10.0 + depth * 2.0))
    if not job.done.wait(timeout=wait):
        with job.lock:
            if not job.started:
                job.cancelled = True
                return InputResult(False, "输入排队超时，已取消未执行的任务")
        return InputResult(False, "输入执行超时，送达状态未知；请检查远端后再重试")
    if job.result is None:
        return False, "输入线程无返回"
    return job.result

def _ime_guard_enter(env):
    """返回 True=我改了状态(打完要还原), False=没动, None=探测不了。

    **刻意不依赖 fcitx-remote 状态码的含义**: 不同版本/不同打包的 fcitx-remote
    返回码定义不一致(本机的 -h 就写着 "0 for close, 1 for inactive, 2 for
    active", 和常见的 "0=英文 1=中文 2=没跑" 正好相反)。所以这里只认一件事:
    `-c` 之后状态**有没有发生变化**。没变就当它没生效, 也不去做还原 ——
    否则会把输入法状态越改越乱。
    """
    cmd = shutil.which("fcitx-remote") or shutil.which("fcitx5-remote")
    if not cmd:
        return None

    def state():
        try:
            return subprocess.run([cmd], env=env, capture_output=True,
                                  timeout=2).returncode
        except (OSError, subprocess.SubprocessError):
            return None

    before = state()
    if before is None:
        return None

    def try_switch(flag):
        try:
            subprocess.run([cmd, flag], env=env, capture_output=True,
                           timeout=2)
        except (OSError, subprocess.SubprocessError):
            return before
        # 轮询等它生效(是 D-Bus 请求, 不是同步的), 最多 ~300ms
        deadline = time.time() + 0.30
        while time.time() < deadline:
            now = state()
            if now is None or now != before:
                return now
            time.sleep(0.03)
        return before

    # 先试标准的 -c(inactivate); 有些版本/输入法对它没反应, 再退一步试 -t(切换)
    after = try_switch("-c")
    if after == before:
        after = try_switch("-t")
    if after == before:
        return False                 # 都没起作用 -> 别乱还原, 也别假装成功
    time.sleep(0.02)
    return True

def _ime_guard_exit(env, changed):
    if not changed:
        return
    cmd = shutil.which("fcitx-remote") or shutil.which("fcitx5-remote")
    if not cmd:
        return
    try:
        subprocess.run([cmd, "-o"], env=env, capture_output=True, timeout=3)
    except (OSError, subprocess.SubprocessError):
        pass

def _type_delay_ms(text):
    """每个字符之间隔多少毫秒。

    **非 ASCII 必须留足时间**, 这是个反直觉但极关键的坑:
    xdotool 打中文/emoji 时, 键盘上根本没有对应的键, 它会临时用
    XChangeKeyboardMapping 把某个 keycode 改成目标字, 敲完再改下一个。
    但接收方应用(GTK/Qt)手里有一份 **keymap 缓存**, 要靠 X 发来的
    MappingNotify 才会更新 —— 间隔太短的话应用还在用上一版的映射,
    于是屏幕上出现同一个字反复刷("检检检检"), 或者整段乱掉。
    实测 6ms 扛不住(手机上连续打不同的汉字必现), 默认给到 20ms。

    值统一取自 data/config.json 的 typeDelayMs(历史上有过散装的
    .type_delay_ms 文件, 2026-09-16 整理时已并入 config, 不再读它)。
    """
    v = load_config().get("typeDelayMs")
    try:
        v = int(v)
        if 0 <= v <= 200:
            return str(v)
    except (TypeError, ValueError):
        pass
    if any(ord(c) > 0x7F for c in text):
        return "20"          # 需要重映射: 留足时间给应用更新 keymap
    return "6" if len(text) <= 60 else "2"

def _send_backspaces(n, env=None):
    """一次 xdotool 调用连续发 n 个退格键(用于和粘贴/键入做原子替换, 如输入法自动配对的 “”)。"""
    if n <= 0:
        return True, "ok"
    try:
        p = subprocess.run(
            ["xdotool", "key", "--clearmodifiers", "--delay", "8", *(["BackSpace"] * n)],
            env=env or x_env(), capture_output=True, timeout=15)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return p.returncode == 0, ("ok" if p.returncode == 0
                               else p.stderr.decode("utf-8", "replace")[:200])

def _type_raw(text, backspaces=0):
    """真正的键入。调用方必须保证同一时刻只有一个在执行。"""
    env = x_env()
    if backspaces > 0:
        ok, msg = _send_backspaces(backspaces, env=env)
        if not ok:
            return False, msg
        if not text:
            return True, "ok"
    ime_changed = _ime_guard_enter(env)
    # 只在结果变化时记一条, 否则每个字都刷一行日志没法看。
    # "未生效"是关键信号: 说明 fcitx 仍是中文态, 键入会被它截胡。
    global _last_ime_logged
    if ime_changed is not _last_ime_logged:
        _last_ime_logged = ime_changed
        audit("ime", "输入法门禁=" + {True: "已切英文", False: "未生效(仍在中文态, 输入会被截胡)",
                                    None: "未探测到 fcitx-remote"}.get(ime_changed, str(ime_changed)))
    # 6ms/字敲 8000 字要 48 秒, 期间整条队列都堵着 —— 按长度自适应降延迟。
    # delay 只是字符间隔, 1ms 已足够 X 端按序收下; 0 = xdotool 能跑多快跑多快。
    n = len(text)
    delay = _type_delay_ms(text)
    try:
        for i in range(0, n, 800):          # 分片, 避免单次命令行过长
            part = text[i:i + 800]
            try:
                p = subprocess.run(["xdotool", "type", "--clearmodifiers",
                                    "--delay", delay, "--", part],
                                   env=env, capture_output=True,
                                   timeout=max(20, len(part) // 8 + 20))
            except (OSError, subprocess.SubprocessError) as e:
                return False, str(e)
            if p.returncode != 0:
                return False, p.stderr.decode("utf-8", "replace")[:200]
        return True, "ok"
    finally:
        _ime_guard_exit(env, ime_changed)   # 无论成败都要把输入法还回去

def _type_mode():
    """投递方式: auto / type / paste / term。

    唯一来源是 data/config.json 的 typeMode(历史上有过散装的 .type_mode 文件,
    2026-09-16 整理时已并入 config, 不再读它)。
    """
    v = load_config().get("typeMode")
    if v in ("auto", "type", "paste", "term"):
        return v
    return "auto"

def _focus_wid():
    try:
        r = subprocess.run(["xdotool", "getactivewindow"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
        return (r.stdout or "").strip()
    except (OSError, subprocess.SubprocessError):
        return ""

def _focus_class():
    """焦点窗口的类名(小写)。

    **不能用 `xdotool getwindowclassname`** —— 本机装的 xdotool 没有这个子命令,
    实测报 "Unknown command: getwindowclassname", 于是永远返回空字符串,
    终端识别因此**一直没生效过**。改用 xprop 读 WM_CLASS 的第二段(真正的 class)。
    """
    wid = _focus_wid()
    if not wid:
        return ""
    try:
        r = subprocess.run(["xprop", "-id", wid, "WM_CLASS"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
        m = re.search(r'=\s*"([^"]*)"(?:\s*,\s*"([^"]*)")?', r.stdout or "")
        if m:
            return (m.group(2) or m.group(1) or "").strip().lower()
    except (OSError, subprocess.SubprocessError):
        pass
    return ""

def _focus_pid():
    try:
        r = subprocess.run(["xdotool", "getactivewindow", "getwindowpid"],
                           env=x_env(), capture_output=True, text=True, timeout=5)
        return int((r.stdout or "").strip())
    except (OSError, subprocess.SubprocessError, ValueError):
        return 0

def _focus_comm():
    """焦点窗口所属进程的进程名。"""
    pid = _focus_pid()
    if not pid:
        return ""
    try:
        with open(f"/proc/{pid}/comm") as f:
            return f.read().strip().lower()
    except OSError:
        return ""

def _focus_info():
    """一次取齐焦点窗口的 (类名, 进程名, 标题), 避免每次打字反复起 5~7 个子进程。"""
    wid = _focus_wid()
    if not wid:
        return "", "", ""
    cls = comm = name = ""
    try:
        r = subprocess.run(
            ["xprop", "-id", wid, "WM_CLASS", "_NET_WM_PID", "_NET_WM_NAME", "WM_NAME"],
            env=x_env(), capture_output=True, text=True, timeout=5)
        out = r.stdout or ""
    except (OSError, subprocess.SubprocessError):
        return "", "", ""
    m_cls = re.search(r'WM_CLASS\([^)]*\)\s*=\s*"([^"]*)"(?:\s*,\s*"([^"]*)")?', out)
    if m_cls:
        cls = (m_cls.group(2) or m_cls.group(1) or "").strip().lower()
    m_pid = re.search(r'_NET_WM_PID\([^)]*\)\s*=\s*(\d+)', out)
    if m_pid:
        try:
            with open(f"/proc/{int(m_pid.group(1))}/comm") as f:
                comm = f.read().strip().lower()
        except (OSError, ValueError):
            pass
    m_net_name = re.search(r'_NET_WM_NAME\([^)]*\)\s*=\s*"(.*)"', out)
    m_name = re.search(r'(?<!_NET_)WM_NAME\([^)]*\)\s*=\s*"(.*)"', out)
    raw_name = (m_net_name.group(1) if m_net_name else "") or (m_name.group(1) if m_name else "")
    if raw_name:
        name = raw_name.strip().lower()
    return cls, comm, name

def _focus_key():
    """焦点窗口的稳定标识: 优先类名, 拿不到就退回进程名。

    **关键**: WorkBuddy / 一部分 Electron 应用压根没设 WM_CLASS,
    `getwindowclassname` 返回空字符串 —— 只用类名的话"按窗口记忆投递方式"
    对它们完全失效。所以必须能退回进程名。
    """
    return _focus_class() or _focus_comm()

def _is_terminal_window(cls, comm, name):
    """按类名、进程名与窗口标题判断焦点窗口是否为终端。"""
    for ident in (cls, comm):
        if ident and any(h in ident for h in TERMINAL_HINTS):
            return True
    return bool(name) and any(h in name for h in TERMINAL_NAME_HINTS)

def _focus_is_terminal():
    """当前焦点窗口是不是终端。终端不响应 Ctrl+V, 得换粘贴键。

    先按标识(类名/进程名)判; 判不出来(有些终端打包后类名很怪)再看窗口标题兜底。
    """
    return _is_terminal_window(*_focus_info())

_clip_restore_timer = None

_clip_original = None

_clip_generation = 0

_clip_session_active = False

def _restore_clip_job(generation=None):
    global _clip_restore_timer, _clip_original, _clip_session_active
    with _clip_rlock:
        if generation is not None and generation != _clip_generation:
            return True, "已跳过过期的剪贴板还原"
        orig, _clip_original, _clip_restore_timer = _clip_original, None, None
        _clip_session_active = False
    if orig is None:
        return True, "无需还原"
    return clip_set(orig)

def _cancel_clip_restore():
    global _clip_restore_timer, _clip_original, _clip_generation, _clip_session_active
    with _clip_rlock:
        _clip_generation += 1
        if _clip_restore_timer is not None:
            _clip_restore_timer.cancel()
        _clip_restore_timer, _clip_original, _clip_session_active = None, None, False

def _set_clip_persistent(text):
    _cancel_clip_restore()
    return clip_set(text)

def _paste_persistent(text, combo):
    _cancel_clip_restore()
    return _paste_job(text, combo)

def _combo_raw(combo):
    """按给定的组合键粘贴。combo 形如 "ctrl+v" / "ctrl+shift+v" / "shift+Insert"。"""
    try:
        p = subprocess.run(["xdotool", "key", "--clearmodifiers", combo],
                           env=x_env(), capture_output=True, timeout=20)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    return p.returncode == 0, (f"已发送 {combo}" if p.returncode == 0
                               else p.stderr.decode("utf-8", "replace")[:200])

# 发出 Ctrl+V 后留一小段窗口给目标 GUI 应用(Chrome/Electron/GTK)读取 X11 选区,
# 避免下一批快速输入的 clip_set 抢先把剪贴板覆盖掉, 导致前一次粘贴变成后一批内容(重复字)。
_PASTE_SETTLE_S = 0.05

def _paste_job(text, combo="ctrl+v", backspaces=0):
    """退格(可选) + 设剪贴板 + 粘贴组合键, 必须作为**一个**队列任务原子执行。

    1) 退格与粘贴放进同一个任务: 手机输入法自动配对 “” / () 或英文自动纠错时,
       需要先删掉右侧配对符号再粘入新内容; 若退格走 WebSocket 而粘贴走 HTTP, 两条通道
       竞态会把符号顺序打乱。合在同一任务里保证严格先退格、再粘贴。
    2) 设剪贴板与粘贴放进同一个任务: 防止"还原剪贴板"定时任务插在两者之间。
    """
    if backspaces > 0:
        ok, msg = _send_backspaces(backspaces)
        if not ok:
            return InputResult(False, f"退格失败: {msg}", retry_safe=False)
        if not text:
            return InputResult(True, "ok")
    ok, msg = clip_set(text)
    if not ok:
        return InputResult(False, f"剪贴板写入失败: {msg}", retry_safe=True)
    if combo != "shift+Insert":
        ok_k, msg_k = _combo_raw(combo)
        if ok_k:
            time.sleep(_PASTE_SETTLE_S)
        return InputResult(ok_k, msg_k)
    # xterm 的 Shift+Insert 读 PRIMARY，不读 CLIPBOARD。保留原 PRIMARY，
    # 临时同步过去完成粘贴后再还原，避免覆盖用户当前选中的文本。
    original = clip_get(selection="primary")
    ok, msg = clip_set(text, selection="primary")
    if not ok:
        return InputResult(False, f"PRIMARY 写入失败: {msg}", retry_safe=True)
    try:
        ok_k, msg_k = _combo_raw(combo)
        if ok_k:
            time.sleep(_PASTE_SETTLE_S)
        return InputResult(ok_k, msg_k)
    finally:
        if original is not None:
            clip_set(original, selection="primary")

def _paste_raw(text, combo="ctrl+v", backspaces=0):
    """剪贴板 + 粘贴键。会把用户原有剪贴板暂存起来, 空闲一会儿再还原。

    这是往 Chromium/Electron/GTK 应用里送文本**最可靠**的方式: 完全不碰键映射,
    也就绕开了"应用 keymap 缓存没更新 -> 同一个字反复出现"那个坑。
    """
    global _clip_original, _clip_restore_timer, _clip_generation, _clip_session_active
    if not text and backspaces > 0:
        return _xin_submit(lambda: _paste_job("", combo, backspaces=backspaces), budget=15.0)
    with _clip_rlock:
        _clip_generation += 1
        generation = _clip_generation
        if not _clip_session_active:      # 一段连续输入的开头才记录原内容
            _clip_session_active = True
            _clip_original = clip_get(timeout=0.5)
        if _clip_restore_timer is not None:
            _clip_restore_timer.cancel()     # 取消上一个待还原, 下面重新排
    res = _xin_submit(lambda: _paste_job(text, combo, backspaces=backspaces), budget=20.0)

    with _clip_rlock:
        if generation != _clip_generation:
            return res
        if _clip_restore_timer is not None:
            _clip_restore_timer.cancel()
        # 空闲 1.5 秒才还原: 连续打字时不断被推迟, 所以绝不会插进两次粘贴之间
        _clip_restore_timer = threading.Timer(
            1.5, lambda: _xin_submit(lambda: _restore_clip_job(generation), budget=10.0))
        _clip_restore_timer.daemon = True
        _clip_restore_timer.start()
    return res

def _is_plain_ascii_type(text):
    """短纯可见 ASCII 文本(无换行/控制符): 直接用 xdotool type 键入。

    1) 纯 ASCII 不触发 XChangeKeyboardMapping, 不会踩 GTK/Qt/Electron 的 keymap 缓存坑;
    2) 绝不会发 Ctrl+V / Ctrl+Shift+V, 彻底避免在 IDE 内置终端(VS Code/Antigravity/Cursor)、
       网页终端(/term)或未识别终端里打出 ^V 导致无法输入;
    3) 不触发终端 bracketed paste, 也不污染用户剪贴板;
    4) _type_raw 已有 fcitx-remote 输入法门禁, 不会在中文态下被截胡。
    """
    if not text or len(text) > 60:
        return False
    return all(0x20 <= ord(c) < 0x7F for c in text)

def _resolve_mode(mode, text=""):
    """把 'auto' 解析成具体方式。

    优先级: 当前窗口手动选过的 > 全局设置 > 短纯 ASCII 直敲 > 终端识别 > 默认粘贴。
    一次 _focus_info() 取齐类名/进程名/标题, 避免单次打字反复起子进程。
    """
    cls, comm, name = _focus_info()
    key = cls or comm
    saved = (load_config().get("modeByClass") or {}).get(key)
    if saved in ("type", "paste", "term"):
        if saved == "term" and _is_plain_ascii_type(text):
            return "type"
        return saved
    if mode in ("type", "paste", "term"):
        if mode == "term" and _is_plain_ascii_type(text):
            return "type"
        return mode
    if _is_plain_ascii_type(text):
        return "type"
    is_term = _is_terminal_window(cls, comm, name)
    return "term" if is_term else "paste"

def _paste_combo(mode):
    """按当前窗口选择粘贴键；老 xterm 使用 Shift+Insert。"""
    if mode != "term":
        return "ctrl+v"
    cls = _focus_key()
    return "shift+Insert" if "xterm" in cls and "gnome" not in cls \
        else "ctrl+shift+v"

_edge_lock = threading.Lock()

TERMINAL_HINTS = ("xterm", "gnome-terminal", "konsole", "kitty", "alacritty",
                  "tilix", "terminator", "xfce4-terminal", "kgx", "ptyxis",
                  "guake", "xtermjs", "foot", "wezterm", "deepin-terminal",
                  "lxterminal", "mate-terminal", "sakura", "qterminal",
                  "yakuake", "tilda", "hyper", "tabby", "contour", "blackbox",
                  "ghostty", "rio", "urxvt", "rxvt", "zutty", "st-256color",
                  "terminology", "roxterm", "mlterm", "waveterm", "warp",
                  "terminal", "console")

TERMINAL_NAME_HINTS = ("terminal", "终端", "bash", "zsh", "fish", "tty", "sh -")

_clip_rlock = threading.Lock()
