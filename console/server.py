#!/usr/bin/env python3
# meow-console: 手机远程控制台门户(状态监控 + Web终端 + 远程桌面 + 电源控制)
#
# 架构: 只监听 127.0.0.1, 由 lan_forward.py 把各网卡 IP(含 Tailscale 100.x)
# 的 8390 流量镜像进来(外网只暴露这一个端口)。远程桌面链路:
#   浏览器 noVNC --WebSocket(/ws/vnc)--> 本进程 --原始RFB--> x11vnc(仅回环:5900) --> X11 :0
# 依赖: 仅 Python3 标准库; 前端资源已本地化在 static/vendor/。
#
# 对外接口: 这几个名字会被 server 之外用到(extras_local.py 读 BASE_DIR/DATA_DIR 并调
# x_env()/audit(); 历史脚本可能读 clip_set)。在这里显式声明, 既让 pyflakes 不再报
# "imported but unused"(免得真问题被噪音盖住), 也等于文档化"这些符号别随便改名"。
__all__ = [
    "BASE_DIR", "DATA_DIR", "x_env", "audit", "clip_set",
]

# ---------------------------------------------------------------- 模块划分
# 这个文件原来是 6500 行的单体, 已按"领域库 / 应用核心"拆开。**改代码前先看这里**:
#
#   领域库(无进程级状态, 可以放心复用/单元测试):
#     conf.py       路径、端口默认值、config.json 读写、审计日志
#     netinfo.py    链路判定(直连/中继/DERP)、访问者标识、tailscale peer 解析
#     auth.py       凭据(盐+sha256)、登录限速、会话 token；**SECRET/AUTH 归它所有**
#     xenv.py       X11/DBus 会话环境、屏幕尺寸、gnome 设置、ffmpeg 二进制选择
#     clip.py       系统剪贴板(xclip 子进程 + 临时文件)
#     xinput.py     X11 输入注入(键鼠/滚轮/组合键)、打字、输入法门禁、粘贴投递
#     media.py      相机采集 + 系统音频(源选择、静音空设备、低延迟会话、多路复用 hub)
#     term.py       Web 终端(pty 进程 + WS 桥)
#     wsproto.py    最小 RFC6455 WebSocket 实现(阻塞式, 每连接一线程)
#
#   进程级状态与基础设施:
#     state.py      PORT/VNC_PORT/BIND/LOCAL_EXTRAS 的唯一来源(读写都走 state.X,
#                   不要 `from state import X` 拷副本 —— 拷了命令行改端口就不生效)
#     vncproxy.py   noVNC <-> x11vnc 原始 RFB 转发、桥接登记、客户端统计、遗留连接巡检
#     collector.py  系统状态采样(CPU/内存/磁盘/进程/网络/桌面/告警) + 图标/窗口查找
#
#   应用核心(留在本文件, 因为它是"路由 + 进程生命周期"本身):
#     Collector 实例、COLLECTOR 预热
#     Handler       HTTP 路由(55 条) + 静态资源 + 登录态 + 设置项读写; 它横向依赖
#                   上面所有模块(实测 51 个模块级名字), 单独拆出去会形成一张环形依赖网,
#                   所以它和 main() 一起留在这里 —— 这是"路由层", 不是杂物堆。
#     ws_status_push / ws_cam 之外的推送、main() 启动/信号/自检。
#
# 两条纪律:
#   1. **不要在模块之间复制可变状态**。谁的模块级变量就归谁; 别的模块要用就
#      `import 那个模块` 然后读 `模块.变量`(这样改密码/换端口才不会被旧副本挡住)。
#   2. 纯逻辑往领域库里放; 只有"需要进程级单例(Collector/路由/桥)"才进本文件。
#      本文件应当随重构继续变小, 而不是变大。

import atexit
import base64
import collections
import gzip
import hashlib
import http.server
import json
import os
import queue
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import threading
import time
import urllib.parse
from email.utils import formatdate

# 本文件被拆成多个模块后, 这里必须先把自己的目录放进 sys.path, 再做本地 import ——
# 否则 `import server`(不是 python3 server.py)时, 下面的 from conf import 会找不到模块。
_HERE = os.path.dirname(os.path.abspath(__file__))
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)

from conf import (  # noqa: E402  (拆分自本文件)
    DEFAULT_PORT as DEFAULT_PORT,
    BASE_DIR as BASE_DIR,
    STATIC_DIR as STATIC_DIR,
    TEMPLATE_DIR as TEMPLATE_DIR,
    DATA_DIR as DATA_DIR,
    AUTH_FILE as AUTH_FILE,
    AUDIT_FILE as AUDIT_FILE,
    CONFIG_FILE as CONFIG_FILE,
    DEFAULT_CONFIG as DEFAULT_CONFIG,
    _cfg_lock as _cfg_lock,
    load_config as load_config,
    save_config as save_config,
    _resolve_port as _resolve_port,
    ensure_config as ensure_config,
    audit as audit,
)

import traffic_history
try:
    import stream_engine as STREAM_ENGINE
except Exception:
    STREAM_ENGINE = None
try:
    import webrtc_gateway as WEBRTC_GW
except Exception:
    WEBRTC_GW = None

# ---- 运行时目录(2026-09-16 整理) ----
# **一切运行产生的东西都落在这里**: 凭据/密钥、审计日志、配置、剪贴板临时文件。
# 好处: 备份就是拷一个目录、清空就是删一个目录、.gitignore 只要一条 data/。
# 代码本身(static/templates/server.py)保持只读, 干净可分。
try:
    os.makedirs(DATA_DIR, exist_ok=True)
except OSError:
    pass          # 建不了也别崩, 后面的读写会如实报错

# ---- 端口 / 监听地址: 全部可配, 代码里不写死 ----
# 优先级: 命令行(--port/--bind) > 环境变量(MEOW_PORT/MEOW_BIND) >
#         data/config.json(port/vncPort/bind) > 默认值
# 换端口不用改代码: 写进 data/config.json 重启即可, 或 `--port 9000`。

# ---- 静态资源传输优化（2026-09-16）----
# 背景: noVNC 要加载 50 个 ES 模块、源码共 542 KB。原来每个文件都是
# "Cache-Control: no-cache + 不压缩 + 没有 ETag" —— 浏览器连 304 都做不了,
# **每次进页面都要完整重下这 542 KB**; 在 54ms 往返的链路上光这一项就 >1 秒。
# 现在: vendor 目录长期缓存(第三方库内容永不变) + 全部文本资源 gzip + 其余走 ETag/304。
from conf import VENDOR_DIR as VENDOR_DIR, BUILT_BUNDLE as BUILT_BUNDLE, _GZIP_OK as _GZIP_OK  # noqa: E402  (拆分自本文件, 见 conf.py)
# 我们自己用 esbuild 打出来的 noVNC 包(542KB 源码 → 180KB, 51 个请求 → 1 个)。
# 它**可能会重新生成**, 所以不能跟着 vendor 一起 immutable —— 否则手机上会一直
# 用旧的那份。走 no-cache + ETag: 一个 304 往返, 很便宜且不会出错。
_gzip_cache = {}                    # (path, mtime, size) -> gzip 后的字节
_gzip_lock = threading.Lock()

# ---------------------------------------------------------------- 全局配置
# 存在**电脑**上的 config.json, 和"只跟这台手机有关"的设置(画质/触控板/滚动,
# 那些留在浏览器 localStorage)区分开。
#   - typeMode   输入投递方式(跟电脑上的应用类型有关, 换手机也该一样)
#   - typeBatch  攒批间隔(服务端目前只作记录, 实际由前端执行)
#   - typeDelayMs 逐字键入时每字符间隔, 仅终端路径生效
#   - volume     电脑主音量(0~150, 百分比, 由设置面板滑块控制并持久化)
#   - brightness 电脑屏幕亮度(5~100, 百分比, 同上; xrandr 软件调光)
#   - themeAcc   主题色(#RRGGBB)。所有 var(--acc) 渲染的地方都跟着它走
# 启动时读一次; 之后文件 mtime 变了就重读 —— 手改文件也能即时生效, 不用重启。
# 注意: save_config 只认 DEFAULT_CONFIG 里有的键(防脏数据), 新设置**必须**加进来,
# 否则 POST 会"看着成功"但什么都没存(2026-09-22 加 brightness 时就踩了这个)。








# 命令行参数在 main() 里解析后回填; 端口/绑定地址的唯一来源是 state.py
# (读写一律 state.PORT / state.VNC_PORT / state.BIND, 不要拷成本模块的变量)
import state

from auth import (  # noqa: E402  (拆分自本文件)
    need_setup as need_setup,
    setup_credentials as setup_credentials,
    check_login as check_login,
    change_password as change_password,
    rate_limited as rate_limited,
    record_login as record_login,
    make_token as make_token,
    parse_token as parse_token,
    SESSION_TTL as SESSION_TTL,
)

COOKIE_NAME = "meow_session"
WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"
# 本进程的启动标识, 每次重启都会变。前端"清理并重启"靠它判断"服务真的换了进程",
# 而不是"探到 200 就算好了" —— 服务是延迟 ~1.2s 才重启的, 提前探到的 200 是
# **旧进程**在应答, 那时 reload 会正好撞进重启窗口, 页面直接打不开(用户报的 bug)。
BOOT_ID = secrets.token_hex(4)
_BOOT_AT = time.time()          # 进程起来的大致时刻(自检里报"已跑多久"用)
from collector import Collector as Collector, find_icon as find_icon, _ICON_CACHE_DIR as _ICON_CACHE_DIR, _ICON_ROOTS as _ICON_ROOTS, icon_scaled as icon_scaled  # noqa: E402  (拆分自本文件, 见 collector.py)


# ---------------------------------------------------------------- 基础设施

from netinfo import (  # noqa: E402  (拆分自本文件)
    _who as _who,
    link_path_info as link_path_info,
)





























ensure_config()          # 第一次启动就落一份默认 config.json, 方便查看/手改















# ---------------------------------------------------------------- X11 会话环境

from xenv import (  # noqa: E402
    FFMPEG as FFMPEG,
    FFMPEG_NEEDS as FFMPEG_NEEDS,
    _ffmpeg_devices as _ffmpeg_devices,
    _gs_set as _gs_set,
    _pick_video_ffmpeg as _pick_video_ffmpeg,
    dock_state as dock_state,
    screen_size as screen_size,
    session_env as session_env,
    x_env as x_env,
)







# ---- ffmpeg: 按**能力**挑, 不按 PATH 挑 ----
# 踩过的大坑(2026-10-23): 本机 ~/.local/bin/ffmpeg 是给 Rerun Viewer 用的
# imageio 静态构建(v7.0.2, johnvansickle), 它**没有编 pulse 输入设备**, 也不认
# -fragment_size; 而 systemd 用户环境的 PATH 里 ~/.local/bin 排在 /usr/bin 前面
# (见 systemctl --user show-environment), 于是服务一重启就吃到这个阉割版 ——
# **画面照常**(它有 v4l2), **麦克风整条路全废**: 探测 5 个候选全在 3ms 内失败,
# 页面上点开麦毫无反应, 服务端连一个 /api/audio 都收不到。
# 更阴的是: 开发时在 shell 里手跑 ffmpeg 一切正常(那个 PATH 里没有 ~/.local/bin),
# 只有服务进程才复现 —— 所以必须显式挑, 不能 `shutil.which("ffmpeg")` 了事。











VIDEO_FFMPEG = _pick_video_ffmpeg(FFMPEG)


# ---- 真实屏幕几何(缓存 30s) ----
# 边缘助弹必须用真实像素坐标: 前端看到的帧缓冲被 x11vnc -scale 缩过,
# 反算回物理坐标总会差 1~2px, 而 Dock 的弹出判定是严格等于最后一行。




# ---- 边缘助弹 ----
from xinput import _xin_submit as _xin_submit, _type_raw as _type_raw, _type_mode as _type_mode, _focus_key as _focus_key, _set_clip_persistent as _set_clip_persistent, _paste_persistent as _paste_persistent, _combo_raw as _combo_raw, _paste_raw as _paste_raw, _resolve_mode as _resolve_mode, _paste_combo as _paste_combo, edge_nudge as edge_nudge, dock_peek as dock_peek  # noqa: E402  (拆分自本文件, 见 xinput.py)




# ---- Dash to Dock 设置 ----










# ---- 剪贴板 ----
# 为什么不走 noVNC 的 clipboardPasteFrom: 它的普通路径只支持 ISO 8859-1,
# core/rfb.js 里写死了 `if (code > 0xff) code = 0x3f; // '?'` —— 中文全变问号。
# (x11vnc 0.9.16 不支持扩展剪贴板协议, 所以走的必然是这条有损路径。)
# 这里直接用 xclip 设 X 选区, 与 VNC 协议无关, 任意 Unicode 都正确。
from clip import clip_get as clip_get, clip_set as clip_set  # noqa: E402  (拆分自本文件, 见 clip.py)










# ---------------------------------------------------- X 输入注入串行化(重要)
# xdotool type 遇到键盘上没有直接对应按键的字符(中文/emoji)时, 会**临时改写
# X 键映射**再敲, 打完再改回去。实测两个 xdotool 同时干这件事会互相覆盖:
#   顺序发 120 字  -> X 收到 122 个按键, 按序命中 120/120
#   两路并发 120 字 -> X 收到 93 个按键,  按序命中  58/120
#   三路并发 120 字 -> X 收到 78 个按键
# 这正是"不停顿打字时像是有长度上限、后半句被吞掉"的根因(实测见
# tests/conc_type.py)。
#
# 所以所有往 X 注入输入的动作都必须**串行且保序**。这里用"专职线程 + FIFO
# 队列"而不是"每个请求抢一把锁": 锁只能保证互斥, 挡不住后到的请求插到前面,
# 而打字顺序错了比丢字更难发现。














# ---------------------------------------------------------------- 输入法守卫
# 远端跑着 fcitx(XMODIFIERS=@im=fcitx / GTK_IM_MODULE=fcitx)。xdotool type 走
# XTEST, 和真人敲键盘是同一条路: 中文态下手机发来的英文会先被 fcitx 收进拼音
# 候选框, 一个字符都到不了目标程序; 中文又会被 fcitx 二次转换。这就是
# "电脑端输入法影响手机输入"。所以服务端键入前先把 fcitx 捏成英文态, 打完还原。








TYPE_MAX_LEN = 5000              # 单次投递上限(粘贴/键入都受它管)
# 类名判不出来时的兜底: 看窗口标题
















# 连续输入期间的原剪贴板暂存。
# 注意只记**这一整段输入的开头**那一次: 如果每批都记, 那"原内容"就是上一批刚粘进去
# 的文本, 还原它会把上一批又塞回剪贴板 —— 应用若延迟读选区, 就会再粘出一份,
# 表现正是"英文偶有重复"。




















def _remember_mode_for_class(mode):
    """把用户这次的选择记到当前窗口类名上, 下次自动用。"""
    key = _focus_key()
    if not key:
        return
    with _cfg_lock:
        cfg = load_config()
        mbc = dict(cfg.get("modeByClass") or {})
        if mode == "auto":
            mbc.pop(key, None)
        else:
            mbc[key] = mode
        save_config({"modeByClass": mbc})


def deliver_text(text, req_mode=None, backspaces=0):
    """按目标窗口选择投递方式, 返回 (ok, msg, 方式)。

    backspaces > 0 时表示需要原子地先发 N 个退格再写入 text(用于手机输入法
    自动配对 “” / () 或英文自动纠错, 避免退格和粘贴走不同通道发生乱序)。
    """
    mode = _resolve_mode(
        req_mode if req_mode in ("type", "paste", "term") else _type_mode(),
        text=text)
    bs_kw = {"backspaces": backspaces} if backspaces > 0 else {}
    if mode == "type":
        ok, msg = type_text(text, **bs_kw)
        return ok, msg, "键入"

    # 终端**不认 Ctrl+V**。VTE(gnome-terminal/kgx/tilix/terminator/xfce4-terminal)、
    # kitty、alacritty、konsole、foot 用 Ctrl+Shift+V; 老 xterm 只能 Shift+Insert。
    if mode == "term":
        combo = _paste_combo(mode)
        result = _paste_raw(text, combo, **bs_kw)
        ok, msg = result
        if ok:
            return True, msg, f"粘贴({combo})"
        if not getattr(result, "retry_safe", False):
            return False, msg, f"粘贴({combo})"
        ok2, msg2 = type_text(text, **bs_kw)
        return ok2, (msg2 if ok2 else f"{msg} / {msg2}"), "键入(终端粘贴失败)"

    result = _paste_raw(text, "ctrl+v", **bs_kw)
    ok, msg = result
    if ok:
        return True, msg, "粘贴(Ctrl+V)"
    if not getattr(result, "retry_safe", False):
        return False, msg, "粘贴(Ctrl+V)"
    # 剪贴板这条路走不通(没装 xclip / 选区被占)就退回逐字键入
    ok2, msg2 = type_text(text, **bs_kw)
    return ok2, (msg2 if ok2 else f"{msg} / {msg2}"), "键入(剪贴板不可用)"


def text_shape(s):
    """只统计字符类别, **不记录明文**(用户可能正在输密码)。

    用途是判断"字到服务端时就已经错了"还是"落地时被改坏了":
    手机上打了中文但这里是 ASCII:N -> 前端/手机输入法那头就错了;
    这里 CJK:N 但屏幕上显示不对 -> 是远端输入法/xdotool 的问题。
    """
    asc = cjk = other = 0
    for ch in s:
        cp = ord(ch)
        if cp < 0x80:
            asc += 1
        elif (0x4E00 <= cp <= 0x9FFF or 0x3400 <= cp <= 0x4DBF
              or 0x3000 <= cp <= 0x303F or 0xFF00 <= cp <= 0xFFEF):
            cjk += 1
        else:
            other += 1
    return f"ASCII:{asc} CJK:{cjk} 其它:{other}"


def type_text(text, backspaces=0):
    """用 xdotool 直接键入 —— 终端类程序(xterm)不响应 Ctrl+V, 只能这样输。

    走串行队列, 并发调用也不会丢字/乱序。
    """
    if not shutil.which("xdotool"):
        return False, "xdotool 未安装"
    if not text and backspaces <= 0:
        return True, "ok"
    # 上限保护(稳定优先): 键入是按 delay 逐字敲的, 5000 字约 10 秒。再长不仅
    # 自己慢, 密集按键还会让 x11vnc 疯狂推送整屏更新 —— 实测把桌面拖到卡死、
    # 手机端每秒重连就是这么来的。真有这个量请走剪贴板粘贴。
    if len(text) > TYPE_MAX_LEN:
        return False, f"单次键入上限 {TYPE_MAX_LEN} 字(收到 {len(text)}), 请改用剪贴板粘贴"
    return _xin_submit(lambda: _type_raw(text, backspaces=backspaces),
                       budget=20.0 + len(text) * 0.02)


def send_paste_key(combo):
    """只发粘贴键；与文本投递共用队列，避免按键交错。"""
    if not shutil.which("xdotool"):
        return False, "xdotool 未安装"
    return _xin_submit(lambda: _combo_raw(combo), budget=15.0)


# ---------------------------------------------------------------- WebSocket

from wsproto import WSClosed as WSClosed  # noqa: E402  (拆分自本文件, 见 wsproto.py)




from wsproto import WSConn as WSConn  # noqa: E402  (拆分自本文件, 见 wsproto.py)


# ---------------------------------------------------------------- 状态采集

# ---- 把窗口的 WM_CLASS 映射成"应用名 + 图标" -------------------------------
# WM_CLASS 长这样: "Navigator.firefox_firefox" / "code.code" / "chatgpt"。
# 拿它去 .desktop 里找 Name= / Icon=, 面板上就能显示"Firefox Web Browser"+图标,
# 而不是一串 0x02200017(用户反馈那样看不出是啥)。














# ---- 空闲时长: 最后一次键盘/鼠标输入到现在 ----------------------------------
# 用 X 的 **XScreenSaver 扩展**(`xprintidle` 用的就是它), 纯 ctypes, 不引第三方依赖。
#
# 为什么不用 GNOME 的 IdleMonitor: **这台机器上它是坏的** —— 实测连续 12 秒恒为
# 64ms 不动, 而同一时间 `xinput test-xi2 --root` 一个输入事件都没有(桌面完全静止)。
# XScreenSaver 那个才是准的: 实测每秒稳定 +1000ms。
#
# 它数的是**真实输入事件**(键盘/鼠标移动/按键/滚轮), 所以后台跑 AI 任务、放视频、
# 程序自己弹窗换前台都**不会**重置它 —— 正是用户要的口径。







COLLECTOR = Collector()
COLLECTOR.cpu()          # 预热采样, 让首屏就有 CPU 数据
COLLECTOR.procs()

# ---------------------------------------------------------------- 终端(pty)

from term import ws_term_bridge as ws_term_bridge  # noqa: E402  (拆分自本文件, 见 term.py)








# ---------------------------------------------------------------- VNC 桥接

# x11vnc 是 -shared 的: 每个桥接都是一个客户端, 客户端越多, 共享更新循环越慢,
# 最后所有人都卡。僵尸客户端(手机锁屏/切网留下的)尤其致命。
# 这里登记所有活着的桥接, 超过上限就把最早的踢掉 —— 保证最多只有这么多个。
from vncproxy import _vnc_lock as _vnc_lock, _vnc_bridges as _vnc_bridges, _vnc_network as _vnc_network, ws_vnc_time as ws_vnc_time, vnc_network_stats as vnc_network_stats, ws_vnc_bridge as ws_vnc_bridge, vnc_client_count as vnc_client_count, _vnc_janitor as _vnc_janitor, vnc_module_preloads as vnc_module_preloads  # noqa: E402  (拆分自本文件, 见 vncproxy.py)
# viewer id -> [WSConn]：**只报画面时间戳**的旁路通道(见 ws_vnc_time)。
# 为什么不复用 /ws/vnc: 那条是**纯 RFB 字节流** ——
#   · 往里插文本帧会把 noVNC 的协议顶乱, 只能靠"监听器注册顺序"去拦, 很脆;
#   · 裸 RFB 的测试客户端(见 tests/vnc_stability_check.py)一看到 {"t":"f"}
#     就直接报"不是 RFB 版本"(实测把 path_check 打挂了)。
# 单独一条通道就谁也不影响。


















# ---------------------------------------------------------------- 连接维护









def _restart_soon(delay=1.2):
    """"一键清理并重启"的后半段: 稍后重启本服务。

    重启会把所有 VNC 桥接关掉, x11vnc 上的遗留客户端随之释放; 前端等
    /api/health 恢复后自动重连, 最终就只剩它自己一个。

    先 delay 一下是为了让 HTTP 响应能发回去, 否则前端只会看到连接被重置。
    """
    def run():
        time.sleep(delay)
        # 优先走 systemctl: 干净的 restart, 且不依赖单元的 Restart 策略。
        try:
            r = subprocess.run(["systemctl", "--user", "restart", "meow-console"],
                               env=x_env(), capture_output=True, timeout=25)
            if r.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            pass
        # systemctl 不可用(没有 DBus 等)时的兜底: 带非零码退出,
        # 靠单元的 Restart=on-failure 拉起来。atexit 在 os._exit 下不跑,
        # 所以手动把 ffmpeg 子进程带走, 别留孤儿占着摄像头。
        _kill_children()
        os._exit(1)

    threading.Thread(target=run, daemon=True).start()


# ---------------------------------------------------------------- 审计日志

# 类别 -> 中文名。/log 页面按这个分组筛选。
AUDIT_CATS = {
    "login": "登录", "vnc": "远程桌面", "term": "终端", "cam": "摄像头",
    "audio": "声音", "clip": "剪贴板", "power": "电源", "cfg": "配置",
    "dock": "Dock", "kill": "进程", "dsh": "DSH", "boot": "启动",
    "init": "初始化", "ime": "输入法",
}


def read_audit(n=400):
    """读审计日志尾部 n 行, 返回**倒序**(最新在前)。

    用 deque(maxlen=n) 而不是 readlines()[-n:]: 后者会把整个文件读进内存,
    而审计日志是只追加的, 迟早会长到很大。
    """
    try:
        with open(AUDIT_FILE, "r", errors="replace") as f:
            lines = list(collections.deque(f, maxlen=n))
    except OSError:
        return []
    out = []
    for ln in lines:
        ln = ln.rstrip("\n")
        if not ln:
            continue
        # 格式: "2026-09-15 19:02:11 vnc 远程桌面连接"
        p = ln.split(" ", 3)
        if len(p) < 3:
            continue
        # 详细一丢丢: 只给**非今天**的行带上日期(月-日), 今天的仍只显示时分秒 ——
        # 翻旧记录时不用猜是哪天的, 又不至于每行都堆一串日期显得吵。
        t = p[1] if p[0] == time.strftime("%Y-%m-%d") else p[0][5:] + " " + p[1]
        out.append({"d": p[0], "t": t, "c": p[2],
                    "m": p[3] if len(p) > 3 else ""})
    out.reverse()
    return out


# ---------------------------------------------------------------- 状态推送

def ws_status_push(ws):
    stop = threading.Event()

    def reader():
        try:
            while not stop.is_set():
                ws.recv_message()
        except (WSClosed, OSError):
            stop.set()
            try:
                ws.alive = False
                ws.sock.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass

    threading.Thread(target=reader, daemon=True).start()
    try:
        if hasattr(socket, "TCP_NOTSENT_LOWAT"):
            ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 32768)
    except OSError:
        pass
    try:
        while ws.alive and not stop.is_set():
            ws.send_text(COLLECTOR.snapshot_json())
            stop.wait(1.0)
    except (WSClosed, OSError):
        pass
    finally:
        stop.set()
        ws.close()


# ---------------------------------------------------------------- 摄像头

# 设计要点(都是为了满足"电脑后台跑、不弹窗口、手机看"):
#   - 用 ffmpeg 直接读 v4l2 设备节点, **不经过任何 GUI**, 桌面上不会出现预览窗口。
#   - 只在有人连 /ws/cam 时才采集; 连接一断立刻 kill ffmpeg —— 既是隐私
#     (没人看就不该开着摄像头), 也省电省 CPU。
#   - 推的是 JPEG 一帧一帧(binary WS), 前端直接当图片显示, 不做任何录像/落盘。

from media import CAM_DEFAULT_DEV as CAM_DEFAULT_DEV, CAM_DEFAULT_SIZE as CAM_DEFAULT_SIZE, CAM_DEFAULT_FPS as CAM_DEFAULT_FPS, CAM_MAX_FPS as CAM_MAX_FPS, CAM_PING_EVERY as CAM_PING_EVERY, CAM_VIEWER_TIMEOUT as CAM_VIEWER_TIMEOUT, CAM_IO_TIMEOUT as CAM_IO_TIMEOUT  # noqa: E402  (拆分自本文件, 见 media.py)
# 摄像头驱动的**实际**输出速率(它会忽略 -framerate, 实测 27~28fps)。
# 写进 ffmpeg 是为了让 -r 的丢帧换算有个对的基准。
# MJPEG 质量(ffmpeg 的 -q:v, 越小越好)。5 相对摄像头原生图 PSNR 44.9dB,
# 肉眼分辨不出, 体积只有它的 1/3.6。
from media import _CAM_SIZES as _CAM_SIZES, _page_seen as _page_seen  # noqa: E402  (拆分自本文件, 见 media.py)
# 「还有人在看吗」的**唯一判据是前端 JS 主动发来的心跳**, 不是 WebSocket 的 pong:
# 浏览器/系统的网络栈会自动回 pong, 哪怕页面早就切到后台、JS 已经被挂起。
# 所以 JS 心跳一停(切后台/锁屏/离开), 就当没人看, 关掉摄像头。
# 下面两个允许用环境变量压小 —— 好让 console/tests/cam_check.py 几秒内就能
# 把"心跳停了会不会自己停采"验完(生产环境保持默认)。





from media import _cam_auto_exposure as _cam_auto_exposure, cam_devices as cam_devices, cam_label as cam_label, _cam_release_current as _cam_release_current, ws_cam_bridge as ws_cam_bridge, _cam_send_err as _cam_send_err, audio_sources as audio_sources, audio_unmute as audio_unmute, _default_sink_name as _default_sink_name, audio_pick_source_cached as audio_pick_source_cached, audio_pick_source as audio_pick_source, audio_list_mics_cached as audio_list_mics_cached, audio_list_mics as audio_list_mics, audio_out_mode as audio_out_mode, _restore_pre_silent_volume as _restore_pre_silent_volume, silent_sink_ensure as silent_sink_ensure, silent_sink_release as silent_sink_release, audio_hub_lag as audio_hub_lag, audio_chunk_capture_ms as audio_chunk_capture_ms, audio_since_set as audio_since_set, audio_since_get as audio_since_get, _hub_detach as _hub_detach, _hub_ensure as _hub_ensure, _audio_hint as _audio_hint, _audio_release_current as _audio_release_current, _cam_lock as _cam_lock, _cam_session as _cam_session, _audio_session as _audio_session, _mics_cache as _mics_cache  # noqa: E402  (拆分自本文件, 见 media.py)
import cam_history  # noqa: E402  (定时历史图集, 见 cam_history.py)
















# "摄像头页还开着"的最近时刻。**两条心跳都写它**: 摄像头 WS 的 {"t":"hb"}
# 和麦克风的 /api/audio/hb。
#
# 为什么非要这么一个时间戳: 页面走了之后, 那条 HTTP 音频流本身收不到任何信号 ——
# 半个死的连接连 _peer_gone 都探不出来(写还写得进去, 对端早不处理了),
# 收音会一直开着。
#
# 2026-10-23: 摄像头和麦克风拆成两个独立开关之后, 收音不能再只绑摄像头 WS 的
# 心跳 —— "只开麦克风不开摄像头"、"开着收音把摄像头关掉"这两种用法都会被
# 误判成"人走了"而把收音掐掉。所以麦克风自己发一条心跳(见 /api/audio/hb)。












# ---------------------------------------------------------------- 声音

# 和摄像头同样的思路: ffmpeg 无头采集, 电脑端不弹任何东西。
# 但声音比画面更敏感, 所以:
#   - **默认绝不采集**: 只有用户点了「开启声音」才会请求 /api/audio
#   - 断开(关页面/停止)立刻杀 ffmpeg
#   - 走 HTTP 流式 MP3: 浏览器原生解码, 手机上省电, 也不用引入 JS 解码器
#     (代价是有 1~2 秒缓冲延迟; 监控场景完全够用)

















def screen_modes():
    """当前输出支持的分辨率列表(给设置面板用)。"""
    outs = _xrandr_outputs()
    if not outs:
        return None
    out = outs[0]
    try:
        r = subprocess.run(["xrandr", "--query"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return None
    modes, cur, in_out = [], "", False
    for ln in (r.stdout or "").splitlines():
        if not ln.startswith((" ", "\t")):
            in_out = ln.startswith(out + " ")
            continue
        if not in_out:
            continue
        m = re.match(r"\s+(\d+x\d+)\s+([\d.]+)(\*?)", ln)
        if not m:
            continue
        name, hz, star = m.group(1), m.group(2), m.group(3)
        if star:
            cur = name
        if not any(x["name"] == name for x in modes):
            modes.append({"name": name, "hz": hz, "current": bool(star)})
    return {"output": out, "current": cur, "modes": modes}


def set_screen_mode(name):
    """切分辨率。只认列表里的值 —— 手滑传个不存在的模式会把屏搞黑。"""
    info = screen_modes()
    if not info:
        return False, "拿不到显示器信息(xrandr 不可用)"
    if not any(m["name"] == name for m in info["modes"]):
        return False, "不支持的模式: %s" % name
    try:
        r = subprocess.run(["xrandr", "--output", info["output"], "--mode", name],
                           env=x_env(), capture_output=True, text=True, timeout=8)
    except (OSError, subprocess.SubprocessError) as e:
        return False, str(e)
    if r.returncode != 0:
        return False, (r.stderr or r.stdout or "xrandr 返回非零").strip()
    return True, "ok"




from media import get_pc_volume as get_pc_volume, set_pc_volume as set_pc_volume, SILENT_VOL as SILENT_VOL  # noqa: E402  (拆分自本文件, 见 media.py)




# ---------------------------------------------------------------- 屏幕亮度
# 走 xrandr 的软件调光(--brightness): 不需要任何权限, 外接屏也管用。
# 这台机器的 /sys/class/backlight/... 对普通用户不可写(实测), 所以不指望它。
def _xrandr_outputs():
    """已连接的显示输出名, 标了 primary 的排最前。"""
    try:
        r = subprocess.run(["xrandr", "--query"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
    except (OSError, subprocess.SubprocessError):
        return []
    if r.returncode != 0:
        return []
    primary, others = [], []
    for ln in (r.stdout or "").splitlines():
        m = re.match(r"^(\S+)\s+connected\b(.*)$", ln)
        if not m:
            continue
        (primary if "primary" in m.group(2) else others).append(m.group(1))
    return primary + others


def get_pc_brightness():
    """当前屏幕亮度(5~100 的整数)。

    xrandr 的 --brightness 是"设了就完事", 回读不回来 —— 所以以 config.json 里
    存的那份为准(滑块写进去的), 没存过就当 100。
    """
    try:
        pct = int((load_config() or {}).get("brightness", 100))
    except (TypeError, ValueError):
        return 100
    return max(5, min(100, pct))


def set_pc_brightness(pct):
    """设屏幕亮度(5~100), 返回 (ok, msg)。改完写进 config.json 持久化。"""
    try:
        pct = max(5, min(100, int(pct)))
    except (TypeError, ValueError):
        return False, "亮度必须是 5~100 的整数"
    outs = _xrandr_outputs()
    if not outs:
        return False, "找不到可用的显示输出(xrandr 不可用, 或没接显示器)"
    val = "%.2f" % (pct / 100.0)
    for name in outs:
        try:
            r = subprocess.run(["xrandr", "--output", name, "--brightness", val],
                               env=x_env(), capture_output=True, text=True, timeout=5)
        except (OSError, subprocess.SubprocessError) as e:
            return False, f"调用 xrandr 失败: {e}"
        if r.returncode != 0:
            return False, (r.stderr or r.stdout or "xrandr 返回非零").strip()
    save_config({"brightness": pct})
    return True, "ok"


# ---------------------------------------------------------------- 主题色
# 影响所有用 var(--acc) 渲染的地方(文字/按钮底/选中态/边框...)。
# 页面侧不用改模板: 所有页面都过 render(), 在那里统一注入一个 :root{--acc:...},
# 排在 app.css 之后所以能盖住默认蓝。
THEME_DEFAULT = "#4da3ff"          # 就是原来那抹蓝
# 太暗的不给用: 控制台是暗底, 主题色还要当**文字颜色**用, 深色在上面看不清。
# 前端那个圆盘本身只画浅色范围, 这里再兜一道(接口也能被直接调用)。
THEME_MIN_LUM = 0.30


def _hex_rgb(s):
    m = re.fullmatch(r"#?([0-9a-fA-F]{6})", (s or "").strip())
    if not m:
        return None
    v = m.group(1)
    return tuple(int(v[i:i + 2], 16) for i in (0, 2, 4))


def theme_luminance(rgb):
    """WCAG 相对亮度(0~1)。"""
    def f(c):
        c /= 255.0
        return c / 12.92 if c <= 0.03928 else ((c + 0.055) / 1.055) ** 2.4
    r, g, b = (f(c) for c in rgb)
    return 0.2126 * r + 0.7152 * g + 0.0722 * b


def get_theme_acc():
    v = (load_config() or {}).get("themeAcc") or THEME_DEFAULT
    return v if _hex_rgb(v) else THEME_DEFAULT


def set_theme_acc(hexv):
    """设主题色, 返回 (ok, msg)。太暗的直接拒绝。"""
    rgb = _hex_rgb(hexv)
    if rgb is None:
        return False, "颜色要写成 #RRGGBB"
    if theme_luminance(rgb) < THEME_MIN_LUM:
        return False, "这个颜色太暗了, 暗底上看不清 —— 挑个亮一点的"
    save_config({"themeAcc": "#%02x%02x%02x" % rgb})
    return True, "ok"


# ---------------------------------------------------------------- 自定义背景
# 图片存 data/bg.img(运行时目录, 不进仓库), 参数存 config.json。
# CSS 全在 render() 里注入 —— app.css 一行都不用改。
BG_FILE = os.path.join(DATA_DIR, "bg.img")
BG_MAX = 8 * 1024 * 1024            # 8 MB


def bg_state():
    """返回 (有图吗, 版本号, 透明, 暗化, 模糊)。版本号用 mtime, 兼做 cache buster。"""
    try:
        has = os.path.getsize(BG_FILE) > 0
        ver = int(os.path.getmtime(BG_FILE)) if has else 0
    except OSError:
        has, ver = False, 0
    c = load_config() or {}

    def gi(k, d, lo, hi):
        try:
            return max(lo, min(hi, int(c.get(k, d))))
        except (TypeError, ValueError):
            return d

    return (has, ver, gi("bgTrans", 35, 0, 90), gi("bgDim", 45, 0, 80),
            gi("bgBlur", 0, 0, 20))


def bg_css():
    """注入到 </head> 前的全局样式(主题色 + 背景)。"""
    has, ver, trans, dim, blur = bg_state()
    alpha = "%.2f" % (1 - trans / 100.0)
    out = [
        ":root{--acc:%s;--panel-a:%s}" % (get_theme_acc(), alpha),
        # 面板底色拆成"RGB + 单独的不透明度": 半透明就是手机 QQ 空间动态页那种
        # 卡片浮在图上; 透明度调到 0 时卡片完全不透明, 图片只从卡片缝隙里露出来,
        # 滑动页面看到的就是图片的不同部分。app.css 里 12 处 var(--card) 一起生效。
        ":root{--card:rgb(19 26 35 / var(--panel-a));"
        "--card2:rgb(15 21 29 / var(--panel-a))}",
        ".topbar{background:rgb(11 15 20 / calc(var(--panel-a) * .97))}",
    ]
    if has:
        # 底图层的高度用 100lvh(large viewport height)而不是 inset:0:
        # 手机上地址栏收起/展开会改变 100vh/100dvh, cover 跟着重算, 背景就会
        # 跟着"放大/缩小"(实测反馈)。lvh 是恒定值, 图片就不会再被缩放。
        # 另外: 用两个 position:fixed 的层(图 + 暗化)放在最底下, 而不是
        # background-attachment:fixed —— 后者在 iOS Safari 上很不可靠。
        out += [
            "html{background:#0b0f14}body{background:transparent}"
            # 远程桌面页 body 是 body.vnc-page{background:#000}(见 app.css),
            # 类选择器比光秃秃的 body 优先级高, 会把底图整个盖住 —— 显式盖回去。
            "body.vnc-page{background:transparent}",
            "body::before{content:'';position:fixed;left:0;right:0;top:0;height:100lvh;z-index:-1;"
            "background:#0b0f14 url('/bg/img?v=%d') center/cover no-repeat;"
            "pointer-events:none%s}"
            % (ver, (";filter:blur(%dpx)" % blur) if blur else ""),
            "body::after{content:'';position:fixed;left:0;right:0;top:0;height:100lvh;z-index:-1;"
            "background:rgba(11,15,20,%.2f);pointer-events:none}" % (dim / 100.0),
        ]
    return "<style>%s</style>\n" % "".join(out)






# 选源探测很慢(要真去开设备试采), 而这台机器光开一个 pulse 源就要 2s+ ——
# 每次点 🔊 都等 2~3 秒才出声不值得, 而结果短时间内是稳定的。缓存它。








from media import _mics_lock as _mics_lock, NULL_SINK as NULL_SINK  # noqa: E402  (拆分自本文件, 见 media.py)










# ---- "本机不出声, 声音只发手机" 用的虚拟输出 ----
# 直接采硬件 sink 的 monitor 时, **本机一静音 monitor 就没声了**(用户实测确认),
# 所以想"电脑静音但手机能听"必须换条路: 建一个 null sink(数据没人播 -> 一点声音
# 都不出), 把正在播放的流挪过去, 再采它的 monitor。
                      # (实测这块 HDA 上 1% 读回就是 1%; 只有 0%/静音会让 monitor 一起静音)
# 进"只发手机"前用户原本的默认输出, 收工时还回去










def _remember_pre_silent_volume():
    """进"模拟输出"前把电脑音量记下来, 切回来时恢复。

    坑: 以前只把音量钉到 1%, 切回"电脑输出"时没人把它调回去 —— 电脑就一直
    1% 静音, 用户会以为"音频坏了"。
    """
    cur = get_pc_volume()
    if not cur:
        return
    vol = cur.get("vol") or 0
    if vol > SILENT_VOL:
        save_config({"preSilentVol": vol})




def set_audio_out_mode(mode):
    """执行并确认声音去向变更；真实状态确认通过前不持久化模式。"""
    if mode == "silent":
        _remember_pre_silent_volume()
        ok, msg = set_pc_volume(SILENT_VOL)
        if not ok:
            return False, msg
        actual = get_pc_volume()
        if actual is None:
            return False, "音量命令已执行，但读回失败，未切换声音去向"
        if actual.get("vol") != SILENT_VOL:
            return False, f"音量读回为 {actual.get('vol')}%，未达到 {SILENT_VOL}%，未切换声音去向"
    elif mode == "pc":
        silent_sink_release()
        sink = _default_sink_name()
        if not sink or sink == NULL_SINK:
            return False, "恢复电脑输出失败：默认输出设备未恢复"
        _restore_pre_silent_volume()
    else:
        return False, "mode 只能是 pc 或 silent"

    ok, msg, _cfg = save_config({"audioOut": mode})
    if not ok:
        return False, f"声音去向已调整，但配置保存失败：{msg}"
    audit("audio", "声音去向 -> " + ("模拟输出(电脑音量一键设为 %d%%)" % SILENT_VOL
                                    if mode == "silent" else "电脑输出"))
    return True, mode






# ---- 音频"永不断流"的关键：给 ffmpeg 喂第二路无限静音 --------------------
# 空闲时 PipeWire 会挂起 sink, monitor 就不再吐数据, ffmpeg 会干等到没输出,
# 客户端等不到字节就判定"断了"并重连 —— 这就是"隔一阵卡一下"的来源。
# 混一路无限静音后, 输出由静音源驱动, 无论电脑有没有声音都持续有数据。

# 启动清理: 以前版本可能留下 meow_silent(静音虚拟输出), 别再影响系统。
# 注意: 这行必须在函数定义**之后** —— 以前它写在定义之前, 启动时必然 NameError
# 被 except 吞掉, 等于这段清理从来没跑过。
try:
    silent_sink_release()
except Exception:
    pass







# ---- 采集共享(hub) ---------------------------------------------------------
# 手机上 <audio> 的播放器会时不时**重新请求同一个 URL**(浏览器出错后自己重试),
# 而旧逻辑是"每来一个请求就掐掉上一路采集再重起" —— 每次重试都要重新选源 +
# 启动 ffmpeg, 那 0.3~1 秒的空档就是听感上的"隔一阵卡一下"。
# 现在: 同一个 (src, kind) 只保留一路采集, 后来的人**挂到同一路**上, 谁也不打断
# 谁; 最后一个人走了还留 AUDIO_LINGER 秒宽限, 期间重连等于**零空档**。




# 每条音频流"第 0 个采样是什么时候采到的"(服务端 epoch ms), 按前端给的 sid 存。
#
# 为什么要有它: 前端要显示"你**正在听**的这段声音是多久以前的"。一开始前端是用
# 浏览器的 `buffered.end - currentTime` 去估"还有多少没播", 但 `buffered` 是
# **粗粒度更新的**(隔一段才刷一次), 拿它算出来是锯齿状乱跳的(实测 0.1~3.6s),
# 根本不能当读数。改成服务端直接给锚点, 前端只用 (时钟对齐 + currentTime) 就能
# 精确反推 —— 而且网络延时天然包含在内, 不用再单独估。




















def _peer_gone(sock):
    """对端是不是已经关了? 用 select + MSG_PEEK, 不消耗数据也不阻塞。

    服务端是只写的(推流), 不读就不会发现对方已经走了 —— 内核缓冲区没满时
    write 一直成功, 于是麦克风/摄像头被白占。这里每轮瞄一眼。
    """
    try:
        import select
        rd, _, _ = select.select([sock], [], [], 0)
        if not rd:
            return False
        return sock.recv(1, socket.MSG_PEEK) == b""
    except BlockingIOError:
        return False                 # 有数据但还没到 / 非阻塞, 算活着
    except OSError:
        return True




def _kill_children():
    """进程退出时把正在跑的 ffmpeg 一起带走。

    否则 `systemctl --user restart meow-console` 之后, 那些 ffmpeg 会变成
    **孤儿进程**继续占着摄像头/麦克风 —— 表现就是"明明退出了, 摄像头灯还亮着",
    而且下次再开还会因为设备被占而报 busy。
    """
    _audio_release_current()          # 收掉共享采集, 别把 ffmpeg 留成孤儿
    for sess in (_cam_session, _audio_session):
        p = sess.get("proc")
        if p is not None and p.poll() is None:
            try:
                p.kill()
            except (OSError, subprocess.SubprocessError):
                pass


atexit.register(_kill_children)




# ---------------------------------------------------------------- 电源控制

def _run_detached(cmd, env=None):
    subprocess.Popen(cmd, env=env, stdout=subprocess.DEVNULL,
                     stderr=subprocess.DEVNULL, start_new_session=True)


def power_action(action):
    env = {**os.environ, **(session_env() or {})}
    if action == "lock":
        _run_detached(["loginctl", "lock-session"])
        return True, "已发送锁屏"
    if action == "screen-off":
        _run_detached(["xset", "dpms", "force", "off"], env=env)
        return True, "已熄屏(动动鼠标/键盘即可唤醒)"
    if action == "screen-on":
        _run_detached(["xset", "dpms", "force", "on"], env=env)
        return True, "已亮屏"
    if action == "suspend":
        threading.Timer(0.8, _run_detached, args=(["sudo", "-n", "systemctl", "suspend"],)).start()
        return True, "即将睡眠(网络会断开, 唤醒需物理操作或WoL)"
    if action == "reboot":
        threading.Timer(0.8, _run_detached, args=(["sudo", "-n", "systemctl", "reboot"],)).start()
        return True, "即将重启"
    if action == "poweroff":
        threading.Timer(0.8, _run_detached, args=(["sudo", "-n", "systemctl", "poweroff"],)).start()
        return True, "即将关机"
    return False, "未知操作"


# ---------------------------------------------------------------- HTTP 服务

MIME = {
    ".html": "text/html; charset=utf-8", ".js": "text/javascript; charset=utf-8",
    ".mjs": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8",
    ".json": "application/json", ".svg": "image/svg+xml", ".png": "image/png",
    ".jpg": "image/jpeg", ".ico": "image/x-icon", ".woff": "font/woff",
    ".woff2": "font/woff2", ".map": "application/json", ".txt": "text/plain",
}


# ---------------------------------------------------------------- 本地可选扩展
# 这个仓库只发布「远程桌面控制台」本身。像文件管理(8330)、DSH 助手(3080) 这类
# **本机私有的东西一律不进仓库** —— 想要就在 console/ 下放一个 extras_local.py
# (.gitignore 已排除), 提供 quick_links() / extra_ports() / handle_route()。
# 没有这个文件就是纯远程桌面, 行为与现在完全一致。
def _load_local_extras():
    try:
        import extras_local
        return extras_local
    except ImportError:
        return None


state.LOCAL_EXTRAS = _load_local_extras()





# 只用来判断某行第一列像不像 IP(tailscale 解析的兜底), 不追求严格。
_ASSET_V_RE = re.compile(r'''(/static/(?!vendor/)[^"\'\s?]+\.(?:js|css))(?:\?v=\d+)?''')


_asset_ver_cache = {"t": 0.0, "v": ""}


def asset_version():
    """自家 js/css 里最新的那个修改时间 —— 当成"这一版"的版本号。

    页面是**常驻**的(挂着 WS), 不会自己刷新, 所以服务端更新完, 手机上看到的
    还是旧界面(用户踩过: "我的折叠呢?")。前端拿它跟自己 script 标签上的 ?v=
    比, 不一样就提示刷新。
    """
    now = time.time()
    if _asset_ver_cache["v"] and now - _asset_ver_cache["t"] < 1.0:
        return _asset_ver_cache["v"]
    newest = 0
    try:
        for fn in os.listdir(STATIC_DIR):
            if fn.endswith((".js", ".css")):
                newest = max(newest, os.stat(os.path.join(STATIC_DIR, fn)).st_mtime_ns)
    except OSError:
        pass
    _asset_ver_cache.update(t=now, v=str(newest))
    return str(newest)


def _asset_v(m):
    """给自家的 js/css 挂上"文件修改时间"当版本号。

    为什么要: 手机上那个网络里有一台锐捷设备会拦 TLS(还能缓存静态文件), 页面刷新
    之后有时仍旧拿到**旧的 JS** —— 之前出现过"改了却不生效"就是这个。带上
    ?v=mtime 以后文件一变 URL 就变, 任何中间缓存都绕过去了。vendor 下的第三方库
    内容永不变, 保持长期缓存不动。
    """
    rel = m.group(1)
    try:
        return "%s?v=%d" % (rel, os.stat(
            os.path.join(STATIC_DIR, rel[len("/static/"):])).st_mtime_ns)
    except OSError:
        return rel


def render(name, **kw):
    with open(os.path.join(TEMPLATE_DIR, name)) as f:
        html = f.read()
    for k, v in kw.items():
        html = html.replace("{{" + k + "}}", str(v))
    # 主题色 + 自定义背景: 统一在这里注入。所有页面都过 render(), 所以一处管全部 ——
    # 不用挨个改模板, 将来新增模板也自动带上。
    # 放在 </head> 前 = 排在 app.css 之后; 同优先级后者生效, 正好盖住默认值。
    if "</head>" in html:
        # 加载进度提示(loadtip.js)由这里**统一注入**: 每个页面都自带, 以后新加的
        # 页面不用手动引。放在 </head> 前 = 早于 body 里的页面脚本执行。
        # 注意: _ASSET_V_RE 在下面才跑, 所以这里的 src 也会被挂上 ?v=修改时间。
        html = html.replace("</head>",
                            # 把"这一版的版本号"直接注入页面 —— 前端拿它跟 /api/version
                            # 比。不能拿 loadtip.js 自己的 ?v= 当基准: 那是**单个文件**
                            # 的修改时间, 而 /api/version 给的是**所有资源里最新的**,
                            # 两者只有在 loadtip.js 恰好最新时才相等 —— 否则提示永远
                            # 消不掉(用户就遇到了"刷新好几次还一直提示")。
                            bg_css()
                            + '<script>window.__MEOW_V="%s";</script>' % asset_version()
                            + '<script src="/static/loadtip.js"></script>'
                            + "</head>", 1)
    html = _ASSET_V_RE.sub(_asset_v, html)      # 静态文件防中间缓存(见 _asset_v)
    return html


# ---- 一键自检 ---------------------------------------------------------------
# 用户要求: 主页最下面一个按钮, 点一下把"这台机器现在到底还能不能用"逐项查一遍,
# 最后弹窗看结果, 而且**尽量静默、别产生明显影响**。所以:
#   - 不改任何配置、不碰扬声器、不写设备;
#   - **摄像头不在这里开**(会亮指示灯, 而且是独占设备) —— 出帧和画面延时
#     交给前端那两条测量去验(它们本来就要采一小段);
#   - 麦克风**只做一次试采**(约 0.9 秒): "设备在"不等于"采得到声音",
#     这台机器的 DMIC 就出过事, 不真采一下这项检查没有意义。
# level 语义: ok=正常 / warn=能用但要注意 / bad=坏了需要处理。
def run_selfcheck():
    groups = []

    def g(name):
        grp = {"name": name, "items": []}
        groups.append(grp)
        return grp

    def add(grp, name, level, detail=""):
        grp["items"].append({"name": name, "level": level, "detail": str(detail)[:300]})

    t0 = time.time()

    # ---- 运行环境 ----
    env = g("运行环境")
    up = time.time() - _BOOT_AT
    add(env, "服务进程", "ok", "pid=%d · 已跑 %s" % (os.getpid(), _dur(up)))
    devs = _ffmpeg_devices(FFMPEG)
    miss = [n for n in FFMPEG_NEEDS if n not in devs]
    add(env, "ffmpeg", "bad" if miss else "ok",
        ("%s（**缺 %s**）" % (FFMPEG, ",".join(miss))) if miss
        else "%s（pulse,v4l2 都在）" % FFMPEG)
    try:
        probe = os.path.join(DATA_DIR, ".selfcheck.tmp")
        with open(probe, "w") as f:
            f.write("x")
        os.remove(probe)
        add(env, "运行时目录可写", "ok", DATA_DIR)
    except OSError as e:
        add(env, "运行时目录可写", "bad", e)
    for f, what in ((AUTH_FILE, "凭据"), (CONFIG_FILE, "配置")):
        add(env, f"{what}文件", "ok" if os.path.exists(f) else "warn",
            os.path.basename(f) if os.path.exists(f) else "不存在(会用默认值)")

    # ---- 摄像头(只查, 不开) ----
    cam = g("摄像头")
    add(cam, "ffmpeg v4l2", "ok" if "v4l2" in devs else "bad",
        "支持" if "v4l2" in devs else "这个 ffmpeg 没有 v4l2 输入")
    cdevs = cam_devices()
    if not cdevs:
        add(cam, "采集设备", "bad", "没找到可采集的 /dev/video*")
    else:
        for d in cdevs:
            ok = os.path.exists(d) and os.access(d, os.R_OK)
            add(cam, "设备 " + d, "ok" if ok else "bad",
                "可读" if ok else "打不开(权限或被占用?)")
    with _cam_lock:
        p = _cam_session.get("proc")
        busy = p is not None and p.poll() is None
    add(cam, "当前采集状态", "warn" if busy else "ok",
        "正在采集(可能有别的页面在看)" if busy else "空闲")

    # ---- 声音 ----
    au = g("声音")
    srcs = audio_sources()
    add(au, "PulseAudio 输入源", "ok" if srcs else "bad",
        ("%d 个" % len(srcs)) if srcs else "pactl 一个都列不出来(服务没跑?)")
    mics = audio_list_mics()               # ← 唯一的"动设备": 试采 0.9 秒
    good = [m for m in mics if m["usable"]]
    if good:
        add(au, "麦克风实测", "ok",
            "；".join("%s %s dB" % (m["label"], m["max_volume"]) for m in good))
    elif mics:
        add(au, "麦克风实测", "bad",
            "检测到 %d 个设备但都采不到声音" % len(mics))
    else:
        add(au, "麦克风实测", "bad", "没有检测到麦克风设备")
    try:
        r = subprocess.run(["pactl", "get-default-sink"], env=x_env(),
                           capture_output=True, text=True, timeout=5)
        sink = (r.stdout or "").strip()
        add(au, "默认输出", "ok" if sink else "warn", sink or "拿不到")
    except (OSError, subprocess.SubprocessError) as e:
        add(au, "默认输出", "warn", e)
    # 有没有漏掉的采集进程(老版本出过"没人听还在采"的事)
    try:
        out = subprocess.run(["pgrep", "-af", "ffmpeg"], capture_output=True,
                             text=True, timeout=5).stdout
        n = len([l for l in out.splitlines() if "ffmpeg" in l and "pgrep" not in l])
        # 阈值给宽一点: 自检自己就会起一两个(音频探针 + 前端的画面延时测量),
        # 真正要抓的是"没人看还在采"那种泄漏(会攒到十几个)。
        add(au, "在跑的 ffmpeg", "ok" if n <= 4 else "warn",
            "%d 个进程" % n if n <= 4 else "%d 个（偏多，可能有没退干净的采集）" % n)
    except (OSError, subprocess.SubprocessError):
        pass

    # ---- 远程桌面 ----
    vnc = g("远程桌面")
    try:
        s = socket.create_connection(("127.0.0.1", state.VNC_PORT), timeout=3)
        s.close()
        add(vnc, "x11vnc 端口 %d" % state.VNC_PORT, "ok", "可连")
    except OSError as e:
        add(vnc, "x11vnc 端口 %d" % state.VNC_PORT, "bad", e)
    try:
        w, h = screen_size()
        add(vnc, "X 显示", "ok" if w else "warn", "%dx%d" % (w, h) if w else "拿不到尺寸")
    except Exception as e:
        add(vnc, "X 显示", "warn", e)
    try:
        add(vnc, "当前桌面连接数", "ok", vnc_client_count())
    except Exception:
        pass

    # ---- 系统 ----
    sy = g("系统")
    try:
        snap = COLLECTOR.snapshot()
        cpu = (snap.get("cpu") or {}).get("total")
        add(sy, "CPU", "ok", "%.0f%% · 负载 %s" % (cpu or 0, snap.get("load")))
        mem = snap.get("mem") or {}
        if mem.get("total"):
            used = 100.0 * (mem["total"] - mem["avail"]) / mem["total"]
            add(sy, "内存", "warn" if used > 88 else "ok",
                "%.0f%% (%s / %s)" % (used, _mb(mem["total"] - mem["avail"]),
                                      _mb(mem["total"])))
        temps = [t for t in (snap.get("temps") or []) if t[1] and 0 < t[1] < 150]
        if temps:
            nm, val = max(temps, key=lambda t: t[1])
            add(sy, "温度", "warn" if val > 80 else "ok", "%s %.0f°C" % (nm, val))
        for d in (snap.get("disks") or []):
            if not isinstance(d, dict):
                continue
            pct = d.get("percent")
            if pct is None:
                continue
            add(sy, "磁盘 " + str(d.get("mount") or d.get("dev") or "?"),
                "warn" if pct > 88 else "ok", "%.0f%% 已用" % pct)
        peers = snap.get("peers")
        if isinstance(peers, list):
            on = [p for p in peers if isinstance(p, dict) and p.get("online")]
            add(sy, "Tailscale 设备", "ok", "%d 台在线 / 共 %d" % (len(on), len(peers)))
        for h in (snap.get("ts_health") or []):
            add(sy, "Tailscale 提示", "warn", h)
        al = snap.get("alerts") or []
        for a in al:
            add(sy, "告警: " + str(a.get("key")),
                "bad" if a.get("level") == "crit" else "warn", a.get("msg"))
        if not al:
            add(sy, "系统告警", "ok", "无")
    except Exception as e:
        add(sy, "系统状态", "warn", "采集失败: %s" % e)

    # ---- 汇总 ----
    items = [it for grp in groups for it in grp["items"]]
    summary = {"ok": 0, "warn": 0, "bad": 0}
    for it in items:
        summary[it["level"]] = summary.get(it["level"], 0) + 1
    return {
        "ok": summary["bad"] == 0,
        "at": int(time.time() * 1000),
        "ms": int((time.time() - t0) * 1000),
        "summary": summary,
        "groups": groups,
    }


def _dur(sec):
    sec = int(sec)
    if sec < 3600:
        return "%d 分 %d 秒" % (sec // 60, sec % 60)
    return "%d 时 %d 分" % (sec // 3600, (sec % 3600) // 60)


def _mb(nbytes):
    """Collector 里的内存/磁盘都是**字节**(见 Collector.mem / disks)。"""
    n = float(nbytes or 0)
    return "%.1f GB" % (n / 1073741824.0) if n >= 1073741824 else "%.0f MB" % (n / 1048576.0)


class Handler(http.server.BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "meow-console"
    timeout = 120

    def access_host(self):
        """浏览器实际访问本控制台用的主机名/IP。

        不能直接用 socket.gethostname(): 本机短名**可能只解析到 IPv6**(实测过)
        (fd7a:... Tailscale / fe80:... 链路本地), 而 lan_forward 只转发 IPv4,
        于是面板里拼出的 http://<短名>:3080/... 在手机上连不通。
        用请求里的 Host 头 —— 手机是怎么连到控制台的, 就让它怎么去连别的端口。
        """
        h = (self.headers.get("Host") or "").strip()
        if not h:
            return COLLECTOR.hostname
        if h.startswith("["):                      # [IPv6]:port
            i = h.find("]")
            return h[:i + 1] if i > 0 else h
        return h.rsplit(":", 1)[0] if ":" in h else h

    def setup(self):
        # 交互式小包(点击/按键/状态帧)禁用 Nagle, 避免 40ms+ 延迟
        try:
            self.request.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
        except OSError:
            pass
        super().setup()

    # 这些路径不打访问日志。前端每次加载页面要几十个静态资源请求, 远程桌面
    # 还每隔几秒用 /api/health 探一次延迟 —— 全打出来会把 syslog 刷爆
    # (实测远程桌面开着时 /api/health 一天几千行, 是 syslog 里 python 那部分的全部来源)。
    _QUIET_PATHS = ("/static/", "/favicon", "/api/health")

    def log_message(self, fmt, *args):
        try:
            path = str(args[0]).split(" ")[1]
        except (IndexError, AttributeError):
            path = ""
        # 出错还是要记 —— 别把问题一起静音了
        code = str(args[1]) if len(args) > 1 else ""
        if path.startswith(self._QUIET_PATHS) and not code.startswith(("4", "5")):
            return
        print(f"[http] {self.address_string()} {fmt % args}", flush=True)

    # ---- 工具
    def _user(self):
        c = self.headers.get("Cookie", "")
        m = re.search(COOKIE_NAME + r"=([0-9a-f.]+)", c)
        return parse_token(m.group(1)) if m else None

    def _login_page(self, err=""):
        """登录页。还没设凭据时显示的是**首次设置**表单。"""
        host = COLLECTOR.hostname
        if need_setup():
            form = (
                '<form method="post" action="/setup">'
                '<input type="text" name="user" placeholder="用户名(自己起一个)"'
                ' autocomplete="username" required>'
                '<input type="password" id="pw1" name="pass"'
                ' placeholder="密码(至少 6 位)" autocomplete="new-password"'
                ' required minlength="6">'
                '<input type="password" id="pw2" name="pw2" placeholder="再输一次密码"'
                ' autocomplete="new-password" required minlength="6">'
                '<button type="submit">设置并进入</button>'
                f'<p class="login-err">{err}</p>'
                "</form>"
            )
            self._html(200, render("login.html", title="首次设置", heading="MEOW控制台",
                                   sub=host, logo="⌘", form=form,
                                   tip="第一次使用: 设一个你自己的账号密码, 只存在这台电脑上"))
        else:
            form = (
                '<form method="post" action="/login">'
                '<input type="text" name="user" placeholder="用户名"'
                ' autocomplete="username" required>'
                '<input type="password" name="pass" placeholder="密码"'
                ' autocomplete="current-password" required>'
                '<button type="submit">进入控制台</button>'
                f'<p class="login-err">{err}</p>'
                "</form>"
            )
            self._html(200, render("login.html", title="登录", heading="MEOW控制台",
                                   sub=host, logo="⌘", form=form,
                                   tip="仅限 Tailscale / 局域网内访问"))

    def _reply(self, code, body=b"", ctype="text/html; charset=utf-8", extra=None,
               cache="no-cache"):
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        extra = dict(extra or {})
        # extra 里的同名头要**覆盖**默认值, 不能追加 —— 否则 Cache-Control 会发两条
        # (no-cache + no-store), 语义就没准了。
        lower = {k.lower(): k for k in extra}
        if "cache-control" in lower:
            cache = extra.pop(lower["cache-control"])
        self.send_header("Cache-Control", cache)
        for k, v in extra.items():
            self.send_header(k, v)
        self.end_headers()
        if body:
            self.wfile.write(body)

    def _write_chunk(self, data):
        """写一个 HTTP chunk。返回 False 表示客户端已经走了(该收工了)。"""
        try:
            self.wfile.write(b"%x\r\n" % len(data) + data + b"\r\n")
            self.wfile.flush()
            return True
        except (OSError, ValueError):
            return False

    def _serve_audio(self, src="default", sid="", dev="", dev_kind=""):
        """把麦克风的声音编码成 MP3, 边采边以 chunked 方式推给浏览器。"""
        if not shutil.which(FFMPEG):
            self._json({"ok": False, "err": "未安装 ffmpeg, 无法采集声音"})
            return
        # 关键: 不能"能打开就用" —— PulseAudio 的 default 常是扬声器回环,
        # 没播声音时是纯静音(实测 max_volume = -91dB)。必须逐个试过去,
        # 挑第一个真的有信号的源。
        # 只用手机听: 走虚拟输出, 本机一点声音都不出
        # 走虚拟输出的两种情况: 显式请求(src=silent) 或 设置里选了"只发手机"
        # 2026-09-22: 虚拟输出那套**弃用**了。改成"模拟输出 = 电脑音量钉在 1%",
        # 简单得多也没有搬流的副作用。这里固定 False, 并顺手清理历史残留。
        use_null = False
        silent_sink_release()
        _null_forced = False
        if use_null:
            ok, msg = silent_sink_ensure()
            if not ok:
                self._json({"ok": False, "err": msg})
                return
            audit("audio", "只用手机听: " + msg)
            _null_forced = True

        mode = "auto"
        if src in ("sys", "system", "monitor", "sound"):
            mode = "sys"          # 电脑正在放的声音(扬声器回环)
        elif src in ("mic", "microphone"):
            mode = "mic"          # 麦克风(环境音)
        kind = "pulse"
        if mode == "mic":
            mics = audio_list_mics_cached()
            if dev:
                matched = next((m for m in mics if m["src"] == dev), None)
                if matched:
                    kind, src = matched["kind"], matched["src"]
                else:
                    kind = dev_kind if dev_kind in ("pulse", "alsa") else "pulse"
                    src = dev
                audit("audio", f"指定麦克风(mic): {kind}:{src}")
            else:
                mic = next((m for m in mics if m["usable"]), None)
                if mic is None:
                    audit("audio", f"麦克风不可用(检测到 {len(mics)} 个设备, 都采不到声音)")
                    self._json({"ok": False, "err":
                                "没有可用的麦克风(设备可能被占用/未初始化), 无法收音"})
                    return
                kind, src = mic["kind"], mic["src"]
                audit("audio", f"选源(mic): {kind}:{src}")
        elif mode != "auto" or src in (None, "", "default"):
            if _null_forced:
                kind, src = "pulse", NULL_SINK + ".monitor"
            else:
                kind, src, _tried = audio_pick_source_cached(mode)
            audit("audio", f"选源({mode}): {kind}:{src} "
                           f"(试过 {len(_tried)} 个候选)")
        if kind == "pulse" and src != "default":
            audio_unmute(src)          # 内置麦克风常被默认静音
        q = queue.Queue(maxsize=64)
        proc, stop, err = _hub_ensure(src, kind, q)
        if proc is None:
            self._json({"ok": False,
                        "err": "采集声音失败: " + _audio_hint(err)})
            return
        audit("audio", f"开始采集声音 {src} (pid={proc.pid})")
        try:
            self.send_response(200)
            self.send_header("Content-Type", "audio/mpeg")
            self.send_header("Cache-Control", "no-cache, no-store")
            self.send_header("Transfer-Encoding", "chunked")
            self.end_headers()
            # 写超时兜底: 客户端不读了(比如切后台)缓冲会满, 别让线程永久卡住
            try:
                self.connection.settimeout(15)
            except OSError:
                pass
            buf = None
            # 收音跟着"这个页面还开着吗"走 —— 但只在**这条流是从活着的页面开起来的**
            # 时候才绑。否则像自检脚本、或者直接用 curl 拉流的场景,
            # 会被一个陈旧的全局时间戳误杀(踩过: cam_check 的音频用例就是这么挂的)。
            pt0 = _page_seen["t"]
            tied = bool(pt0) and (time.time() - pt0) <= CAM_VIEWER_TIMEOUT
            while not stop.is_set():
                # 主动探一下客户端还在不在。光靠"写失败"发现断开太慢 ——
                # 内核缓冲区没满时 write 照样成功, 麦克风会被白占好几秒。
                if _peer_gone(self.connection):
                    break
                # 页面心跳比"开流那一刻"更新 -> 确认有人在看, 从此把这条流绑到它。
                # 前端开麦时会立刻发一次 /api/audio/hb, 所以这个窗口只有几十毫秒。
                # 写成循环里判断而不是只看开流那一刻, 是为了**不用 await 去保证
                # 心跳先于开流到达** —— 那会把用户手势链拉长, play() 可能被浏览器
                # 的自动播放策略拦掉。
                if not tied and _page_seen["t"] > pt0:
                    tied = True
                # 半死连接上面那行探不出来: 手机锁屏/切网/webview 被挂起时写还写得
                # 进去, 对端早就不处理了。所以再挂一道"页面还在不在"的判据 ——
                # 那页的 JS 心跳停了就说明人走了。
                # (_page_seen 从没被写过 = 压根没人开过这个页面, 不做这个判断)
                if tied and time.time() - _page_seen["t"] > CAM_VIEWER_TIMEOUT:
                    audit("audio", "页面心跳停了 %.0fs, 判定没人听, 停止收音"
                                   % (time.time() - _page_seen["t"]))
                    break
                if buf:
                    # 记下"这条流第 0 个采样是什么时候采到的", 前端要用它算
                    # "正在听的声音是多久以前的"(见 audio_chunk_capture_ms)。
                    # **只在第一块上记**: 每块都覆盖就变成"最新一块的时刻"了,
                    # 前端拿它 + currentTime 会算出负数。
                    if sid and audio_since_get(sid) is None:
                        audio_since_set(sid, audio_chunk_capture_ms(len(buf)))
                    if not self._write_chunk(buf):
                        break
                    buf = None
                    continue
                try:
                    buf = q.get(timeout=1.0)
                except queue.Empty:
                    continue
                if buf is None:
                    break
        except (OSError, BrokenPipeError, ConnectionResetError):
            pass
        finally:
            q_ = locals().get("q")
            if q_ is not None:
                _hub_detach(q_)            # 退订; 最后一个人走了才延迟收工
            if use_null:
                silent_sink_release()      # 必须收工: 否则电脑一直没声音
            self.close_connection = True
        audit("audio", f"停止采集声音 {src} (pid={proc.pid})")

    def _html(self, code, html, extra=None):
        self._reply(code, html.encode(), "text/html; charset=utf-8", extra)

    def _json(self, obj, code=200, extra=None):
        self._reply(code, json.dumps(obj, ensure_ascii=False).encode(),
                    "application/json", extra)

    def _redirect(self, loc, extra=None):
        extra = dict(extra or {})
        self._reply(302, b"", extra={**extra, "Location": loc})

    def _static(self, relpath):
        path = os.path.realpath(os.path.join(STATIC_DIR, relpath))
        root = os.path.realpath(STATIC_DIR)
        if not path.startswith(root + os.sep) or not os.path.isfile(path):
            self._html(404, "<h1>404</h1>")
            return
        ext = os.path.splitext(path)[1]
        ctype = MIME.get(ext, "application/octet-stream")
        try:
            st = os.stat(path)
        except OSError:
            self._html(404, "<h1>404</h1>")
            return

        # ETag 用 修改时间+大小 拼, 不用读文件内容 —— 够用且零成本
        etag = f'"{st.st_mtime_ns}-{st.st_size}"'
        # 第三方库(vendor)内容永不变 → 长期缓存, 重复进入**零请求**
        # 我们自己的文件必须能立刻生效 → no-cache + ETag(走 304, 只花一个往返)
        cache = ("public, max-age=31536000, immutable"
                 if (path.startswith(VENDOR_DIR) and path != BUILT_BUNDLE)
                 else "no-cache")

        if self.headers.get("If-None-Match") == etag:
            self.send_response(304)
            self.send_header("ETag", etag)
            self.send_header("Cache-Control", cache)
            self.end_headers()
            return

        with open(path, "rb") as f:
            body = f.read()
        extra = {"ETag": etag,
                 "Last-Modified": formatdate(st.st_mtime, usegmt=True)}

        compressible = ctype.startswith(_GZIP_OK)
        if compressible:
            # 告诉缓存/代理: 内容随 Accept-Encoding 变
            extra["Vary"] = "Accept-Encoding"
        if (compressible and len(body) > 512
                and "gzip" in self.headers.get("Accept-Encoding", "")):
            key = (path, st.st_mtime_ns, st.st_size)
            with _gzip_lock:
                gz = _gzip_cache.get(key)
            if gz is None:
                # 注意: 必须用 **gzip 格式**(zlib.compress 是 zlib 格式, 头字节
                # 是 0x78; 而 Content-Encoding: gzip 要求 0x1f 0x8b)。
                # 用错了浏览器解压失败, 脚本直接加载不出来(踩过一次)。
                gz = gzip.compress(body, 6)     # 6 是速度/压缩比的平衡点
                with _gzip_lock:
                    if len(_gzip_cache) > 600:  # 简单上限, 别无限涨
                        _gzip_cache.clear()
                    _gzip_cache[key] = gz
            if len(gz) < len(body):
                body = gz
                extra["Content-Encoding"] = "gzip"
        self._reply(200, body, ctype, extra, cache=cache)

    def _ws(self, protocols=None):
        key = self.headers.get("Sec-WebSocket-Key", "")
        if not key or "websocket" not in self.headers.get("Upgrade", "").lower():
            self._html(400, "need websocket upgrade")
            return None
        # CSWSH 防护(2026-09-16): 网页跨站发起的 WS 握手, 浏览器会强制带 Origin
        # (= 发起页的源)。它若和 Host 不同源, 就是恶意网页想借浏览器自动携带的
        # 登录 cookie 连我们的桥(/ws/vnc = 远程控制权, /ws/term = shell)—— 直接拒。
        # 非浏览器客户端(脚本/测试)不带 Origin, 放行: 它们不受网页 CSRF 影响。
        # (lan_forward 只改 Host 转发, 浏览器的 Origin 始终等于自己地址栏的源,
        #  经 Tailscale IP 访问时 Origin 与 Host 仍同源, 不受影响。)
        origin = self.headers.get("Origin", "")
        if origin:
            if urllib.parse.urlparse(origin).netloc != self.headers.get("Host", ""):
                audit("ws", f"拒绝跨源 WS 握手 Origin={origin!r} "
                            f"Host={self.headers.get('Host')!r} 路径={self.path}")
                self._html(403, "cross-origin websocket rejected")
                return None
        accept = base64.b64encode(
            hashlib.sha1((key + WS_GUID).encode()).digest()).decode()
        lines = ["HTTP/1.1 101 Switching Protocols",
                 "Upgrade: websocket", "Connection: Upgrade",
                 f"Sec-WebSocket-Accept: {accept}"]
        req = [p.strip() for p in
               self.headers.get("Sec-WebSocket-Protocol", "").split(",") if p.strip()]
        for p in (protocols or []):
            if p in req:
                lines.append(f"Sec-WebSocket-Protocol: {p}")
                break
        try:
            self.connection.sendall(("\r\n".join(lines) + "\r\n\r\n").encode())
        except OSError:
            return None
        self.close_connection = True
        ws = WSConn(self.connection)
        try:
            self.connection.setsockopt(socket.SOL_SOCKET, socket.SO_KEEPALIVE, 1)
            if hasattr(socket, "TCP_KEEPIDLE"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPIDLE, 15)
            if hasattr(socket, "TCP_KEEPINTVL"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPINTVL, 5)
            if hasattr(socket, "TCP_KEEPCNT"):
                self.connection.setsockopt(socket.IPPROTO_TCP, socket.TCP_KEEPCNT, 3)
        except OSError:
            pass
        return ws

    # ---- GET
    def do_GET(self):
        path = urllib.parse.urlparse(self.path).path
        if path == "/api/path":
            # 这条连接是直连 / peer relay / DERP —— 前端用它选默认档位与缓冲
            self._json(link_path_info(self))
            return
        if path == "/api/health":
            # boot: 本进程的启动标识, 前端靠它判断"服务是否真的换了进程"
            self._json({"ok": True, "app": "meow-console", "boot": BOOT_ID,
                        "inputVersion": 2})
            return
        if path.startswith("/static/"):
            # 静态资源不含敏感信息, 放在鉴权前 —— 否则登录页 CSS 会被重定向
            self._static(path[len("/static/"):])
            return
        user = self._user()
        # 还没设过凭据 -> 一律先去"首次设置"页(连 /home 也进不去)
        if need_setup():
            if path not in ("/", "/login", "/setup", "/logout"):
                self._redirect("/login")
                return
        if path in ("/", "/login"):
            if user:
                self._redirect("/home")
            else:
                err = "用户名或密码错误" if "err=1" in self.path else ""
                self._login_page(err)
            return
        if path == "/logout":
            self._redirect("/login", extra={
                "Set-Cookie": f"{COOKIE_NAME}=; Path=/; Max-Age=0; HttpOnly"})
            return
        if not user:
            self._redirect("/login")
            return
        if path in ("/api/traffic", "/api/traffic/history"):
            params = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query) if path.endswith("/history") else None
            self._json(traffic_history.response(params), extra={"Cache-Control": "no-store"})
            return
        # 本地扩展的私有路由(比如 /dsh)先接; 没扩展时这里等于不存在。
        if state.LOCAL_EXTRAS and state.LOCAL_EXTRAS.handle_route(path, self):
            return
        if path == "/home":
            net = self.access_host()
            self._html(200, render("home.html", user=user, host=net,
                                   extras=(state.LOCAL_EXTRAS.quick_links(net)
                                           if state.LOCAL_EXTRAS else "")))
        elif path == "/term":
            self._html(200, render("term.html", user=user, host=COLLECTOR.hostname))
        elif path == "/vnc":
            self._html(200, render("vnc.html", user=user, host=COLLECTOR.hostname,
                                   preloads=vnc_module_preloads()))
        elif path == "/cam":
            # 模板引擎只做占位符替换(不支持 mustache 的 section), 数据自己拼好。
            # 只列**能采集**的节点: 内置摄像头常带一个纯 metadata 的兄弟节点, 选它必失败。
            devs = cam_devices() or [CAM_DEFAULT_DEV]
            # 默认用编号最小的那个 —— 笔记本自带摄像头通常就是它
            pairs = [[d, cam_label(d)] for d in devs]
            self._html(200, render(
                "cam.html", user=user, host=COLLECTOR.hostname,
                devs_json=json.dumps(pairs),
                # 只有一个摄像头就别显示切换按钮了, 没什么可切的
                sw_hidden="display:none" if len(devs) <= 1 else ""))
        elif path == "/cam/gallery":
            # 采集模块 -> 历史图集(缩略图墙 + 点开大图); 图片本体/列表走 /api/cam/history*
            self._html(200, render("gallery.html", user=user,
                                   host=COLLECTOR.hostname))
        elif path == "/theme":
            # 主题色: 圆盘取色页。颜色本身走 /api/theme, 这里只给页面和默认值。
            self._html(200, render("theme.html", user=user,
                                   host=COLLECTOR.hostname, default=THEME_DEFAULT))
        elif path == "/bg":
            # 自定义背景页(图片本体走 /bg/img)
            self._html(200, render("bg.html", user=user, host=COLLECTOR.hostname))
        elif path == "/log":
            self._html(200, render("log.html", user=user,
                                   host=COLLECTOR.hostname))
        elif path == "/api/dock":
            self._json(dock_state())
        elif path == "/api/config":
            self._json({"ok": True, "config": load_config()})
        elif path == "/api/volume":
            v = get_pc_volume()
            if v is None:
                self._json({"ok": False, "vol": None,
                            "err": "读不到电脑音量(没有 pulseaudio 或 pactl)"})
            else:
                self._json({"ok": True, **v})
        elif path == "/api/brightness":
            # 屏幕亮度: 值是滑块写的、存在 config.json(和音量一套做法)
            self._json({"ok": True, "pct": get_pc_brightness()})
        elif path == "/api/theme":
            self._json({"ok": True, "acc": get_theme_acc(),
                        "default": THEME_DEFAULT})
        elif path == "/api/screen/modes":
            info = screen_modes()
            if not info:
                self._json({"ok": False, "err": "拿不到显示器信息"})
            else:
                self._json({"ok": True, **info})
        elif path == "/api/audio/out":
            self._json({"ok": True, "mode": audio_out_mode()})
        elif path == "/api/bg":
            has, ver, trans, dim, blur = bg_state()
            try:
                n = os.path.getsize(BG_FILE) if has else 0
            except OSError:
                n = 0
            self._json({"ok": True, "has": has, "ver": ver, "bytes": n,
                        "trans": trans, "dim": dim, "blur": blur})
        elif path == "/bg/img":
            # 背景图本体(要登录才取得到; 没图就 404)
            try:
                with open(BG_FILE, "rb") as fh:
                    blob = fh.read()
            except OSError:
                self._html(404, "<h1>没有背景图</h1>")
            else:
                ct = ("image/png" if blob[:8] == b"\x89PNG\r\n\x1a\n"
                      else "image/webp" if blob[8:12] == b"WEBP"
                      else "image/gif" if blob[:3] == b"GIF" else "image/jpeg")
                self._reply(200, blob, ct, {"Cache-Control": "no-cache"})
        elif path == "/api/screen":
            w, h = screen_size()
            self._json({"ok": bool(w), "w": w, "h": h})
        elif path == "/api/clipboard":
            t = clip_get()
            self._json({"ok": t is not None, "text": t or "",
                        "err": "" if t is not None else "读取失败(没有 xclip 或选区无主)"})
        elif path == "/ws/status":
            ws = self._ws()
            if ws:
                ws_status_push(ws)
        elif path == "/ws/term":
            ws = self._ws()
            if ws:
                audit("term", "终端会话打开 from " + _who(self))
                ws_term_bridge(ws)
        elif path == "/ws/vnc-time":
            # 画面时间戳旁路(见 ws_vnc_time)。只读, 不接受任何输入。
            ws = self._ws(protocols=["binary"])
            if ws:
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                ws_vnc_time(ws, q.get("viewer", [""])[0][:80])
        elif path == "/ws/vnc":
            ws = self._ws(protocols=["binary"])
            if ws:
                audit("vnc", "远程桌面连接 from " + _who(self))
                q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                viewer = q.get("viewer", [""])[0][:80]
                ws_vnc_bridge(ws, viewer)
        elif path == "/ws/stream":
            ws = self._ws()
            if ws:
                if not STREAM_ENGINE:
                    try:
                        ws.send_text(json.dumps({"t": "err", "d": "视频流引擎未加载"}))
                    except OSError:
                        pass
                    ws.close()
                else:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    viewer = q.get("viewer", [""])[0][:80]
                    fmt = q.get("fmt", ["fmp4"])[0]
                    preset = q.get("preset", ["mobile60"])[0]
                    codec = q.get("codec", ["h264"])[0]
                    audit("stream", f"极速视频流连接({fmt}/{preset}) from " + _who(self))
                    if viewer:
                        with _vnc_lock:
                            _vnc_network[viewer] = ws
                    try:
                        STREAM_ENGINE.ws_stream_bridge(
                            ws, VIDEO_FFMPEG, x_env, screen_size, audit_fn=audit,
                            fmt=fmt, preset=preset, codec=codec,
                        )
                    finally:
                        if viewer:
                            with _vnc_lock:
                                if _vnc_network.get(viewer) is ws:
                                    del _vnc_network[viewer]
        elif path == "/api/stream/info":
            if STREAM_ENGINE:
                info = STREAM_ENGINE.stream_capabilities(VIDEO_FFMPEG)
                if WEBRTC_GW:
                    info["webrtc"] = WEBRTC_GW.webrtc_status()
                    info["webrtcGateway"] = info["webrtc"]["ready"]
                self._json(info)
            else:
                self._json({"ok": False, "err": "视频流引擎未加载"})
        elif path == "/ws/input":
            ws = self._ws()
            if ws:
                if not STREAM_ENGINE:
                    ws.close()
                else:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    viewer = q.get("viewer", [""])[0][:80]
                    if viewer:
                        with _vnc_lock:
                            _vnc_network[viewer] = ws
                    try:
                        STREAM_ENGINE.ws_input_bridge(ws, x_env, audit_fn=audit)
                    finally:
                        if viewer:
                            with _vnc_lock:
                                if _vnc_network.get(viewer) is ws:
                                    del _vnc_network[viewer]
        elif path == "/ws/audio-low":
            ws = self._ws()
            if ws:
                if not STREAM_ENGINE:
                    ws.close()
                else:
                    q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
                    mode = q.get("src", ["sys"])[0]
                    req_dev = (q.get("dev") or [""])[0]
                    req_kind = (q.get("kind") or [""])[0]
                    if mode in ("mic", "microphone"):
                        def _pick_mic(_m):
                            mics = audio_list_mics_cached()
                            if req_dev:
                                matched = next((m for m in mics if m["src"] == req_dev), None)
                                k = matched["kind"] if matched else (req_kind if req_kind in ("pulse", "alsa") else "pulse")
                                s = matched["src"] if matched else req_dev
                                if k == "pulse" and s != "default":
                                    audio_unmute(s)
                                return (k, s, "")
                            mic = next((m for m in mics if m["usable"]), None)
                            if mic is None:
                                return (None, None,
                                        "没有可用的麦克风(设备可能被占用/未初始化), 无法收音")
                            if mic["kind"] == "pulse" and mic["src"] != "default":
                                audio_unmute(mic["src"])
                            return (mic["kind"], mic["src"], "")
                        picker = _pick_mic
                        norm_mode = "mic"
                    else:
                        def _pick_sys(m):
                            kind, src, tried = audio_pick_source_cached(m)
                            if kind == "pulse" and src and src != "default":
                                audio_unmute(src)
                            return (kind, src, tried)
                        picker = _pick_sys
                        norm_mode = "sys"
                    # codec=opus 是**可选通道**: 客户端明确声明自己能解 Opus 才传,
                    # 服务端没有 libopus 时桥内会自动退回 PCM(见 ws_audio_low_bridge)。
                    req_codec = (q.get("codec") or [""])[0]
                    STREAM_ENGINE.ws_audio_low_bridge(
                        ws, FFMPEG, picker, audit_fn=audit, mode=norm_mode,
                        x_env_fn=x_env, page_seen=_page_seen,
                        codec="opus" if req_codec == "opus" else "pcm",
                    )
        elif path == "/api/vnc/network":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._json({"ok": True, **vnc_network_stats(q.get("viewer", [""])[0])})
        elif path == "/api/vnc/clients":
            # 诊断用: x11vnc 上当前几个客户端(正常 1)。数字偏大 = 有遗留连接。
            self._json({"ok": True, "clients": vnc_client_count(),
                        "bridges": len(_vnc_bridges)})
        elif path == "/api/log":
            # 审计日志尾部。默认 400 行, 最多 2000 —— 手机上一屏也就几十行。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            try:
                n = min(2000, max(50, int((q.get("n") or ["400"])[0])))
            except ValueError:
                n = 400
            rows = read_audit(n)
            counts = collections.Counter(r["c"] for r in rows)
            self._json({"ok": True, "rows": rows,
                        "counts": dict(counts.most_common()),
                        "cats": AUDIT_CATS})
        elif path == "/api/icon":
            # 窗口列表里的应用图标。名字来自 .desktop 的 Icon=, 也可能是绝对路径。
            # 只允许 _ICON_ROOTS 里的文件 —— 别给路径穿越留口子。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            f = find_icon((q.get("n") or [""])[0])
            f = icon_scaled(f) if f else None
            real = os.path.realpath(f) if f else ""
            roots = tuple(_ICON_ROOTS) + (_ICON_CACHE_DIR,)
            if not real or not os.path.isfile(real) or not any(
                    real.startswith(os.path.realpath(r) + os.sep) for r in roots):
                self._html(404, "<h1>404</h1>")
                return
            try:
                st = os.stat(real)
                with open(real, "rb") as fh:
                    data = fh.read()
            except OSError:
                self._html(404, "<h1>404</h1>")
                return
            etag = f'"{st.st_mtime_ns}-{st.st_size}"'
            if self.headers.get("If-None-Match") == etag:
                self.send_response(304)
                self.send_header("ETag", etag)
                self.end_headers()
                return
            ext = os.path.splitext(real)[1].lower()
            ctype = {"png": "image/png", "svg": "image/svg+xml",
                     "xpm": "image/x-xpixmap"}.get(ext.lstrip("."), "application/octet-stream")
            self.send_response(200)
            self.send_header("Content-Type", ctype)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("ETag", etag)
            # 图标基本不变 -> 让浏览器长期缓存, 别每秒都来要一遍
            self.send_header("Cache-Control", "public, max-age=86400")
            self.end_headers()
            try:
                self.wfile.write(data)
            except OSError:
                pass
        elif path == "/api/version":
            # 给前端判断"服务端是不是更新过了"(见 loadtip.js)。
            # 必须 no-store —— 用户那台网络里有设备会缓存响应, 不然这个也会被缓存住。
            self._json({"ok": True, "v": asset_version()},
                       extra={"Cache-Control": "no-store"})
        elif path == "/api/activity":
            # 给远程桌面用: 进去时把虚拟光标定位到**电脑上鼠标的真实位置**,
            # 而不是画布正中(用户要求)。顺带把前台窗口/空闲时长也给了。
            self._json(COLLECTOR.activity())
        elif path == "/api/time":
            # 给前端做**时钟对齐**用: 手机的 Date.now() 和电脑的差多少。
            # 前端连打几次取 RTT 最小的那次, 就能把服务端发来的时间戳换算到
            # 本地时钟上 —— 摄像头页那个"画面是多少毫秒以前的"就是这么算的
            # (见 cam.js 的 syncClock / frameAge)。
            self._json({"ok": True, "s": int(time.time() * 1000)})
        elif path == "/api/cam/history":
            # 历史图集列表 + 下次自动拍摄时间 + 上次结果
            self._json(cam_history.api_state(),
                       extra={"Cache-Control": "no-store"})
        elif path == "/api/cam/history/img":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            name = (q.get("name") or [""])[0]
            thumb = (q.get("thumb") or ["0"])[0] not in ("", "0")
            p = cam_history.image_path(name, thumb=thumb)
            if not p:
                self._json({"ok": False, "err": "图片不存在"}, code=404)
            else:
                try:
                    with open(p, "rb") as f:
                        body = f.read()
                except OSError:
                    self._json({"ok": False, "err": "图片不存在"}, code=404)
                else:
                    self._reply(200, body, "image/jpeg",
                                extra={"Cache-Control": "private, max-age=3600"})
        elif path == "/api/selfcheck":
            # 一键自检(主页最下面那个按钮)。服务端这半边查的是"机器本身"。
            # 会**短暂试采一次麦克风**(约 0.9 秒) —— "设备在"不等于"采得到声音"。
            # 摄像头不在这里开(亮灯 + 独占设备), 交给前端那两条延时测量去验。
            r = run_selfcheck()
            s = r["summary"]
            audit("selfcheck", "自检: %d 项正常, %d 项注意, %d 项异常 (%dms)"
                               % (s["ok"], s["warn"], s["bad"], r["ms"]))
            self._json(r)
        elif path == "/api/audio/hb":
            # 麦克风的"页面还开着"心跳。摄像头和麦克风现在是两个独立开关,
            # 收音不能再靠摄像头 WS 的心跳续命(只开麦/关了摄像头都会被误杀),
            # 所以麦自己刷一次这个时间戳(见 _page_seen 的注释)。
            # 顺手把服务端管道滞后捎回去 —— 前端要拿它算"声音是多少秒以前的",
            # 省掉一次单独的轮询。
            _page_seen["t"] = time.time()
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            sid = (q.get("sid") or [""])[0]
            self._json({"ok": True, "lag": audio_hub_lag(),
                        "since": audio_since_get(sid)})
        elif path == "/api/audio/mics":
            # 给前端用: 有哪些麦克风、哪些真的能用(实测)。
            # 默认走缓存版 —— 前端一进摄像头页就会调它, 每次真探要 1 秒上下。
            # ?fresh=1 强制**当场重探**: 用户要开麦了, 不能拿几十秒前的旧结论
            # 去糊弄他(设备可能刚插上/刚拔掉)。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            if (q.get("fresh") or ["0"])[0] not in ("", "0"):
                mics = audio_list_mics()
                with _mics_lock:
                    _mics_cache["t"] = time.time() + 90
                    _mics_cache["val"] = mics
            else:
                mics = audio_list_mics_cached()
            usable = next((m for m in mics if m["usable"]), None)
            self._json({"ok": True, "mics": mics, "usable": usable})
        elif path == "/api/audio/check":
            # 诊断用: 逐个候选试采, 返回每个的电平, 一眼看出哪个源真有声音
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            mode = (q.get("mode") or ["auto"])[0]
            kind, src, tried = audio_pick_source(mode)
            self._json({"ok": True, "mode": mode,
                        "picked": {"kind": kind, "src": src},
                        "default_sink": _default_sink_name(),
                        "sources": audio_sources(), "tried": tried})
        elif path == "/api/audio":
            # 声音**默认不采**: 只有用户主动点了「开启声音」才会来请求这里。
            # 断开(关页面/点停止)时 ffmpeg 立刻收工。
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            self._serve_audio(src=(q.get("src") or ["default"])[0],
                              sid=(q.get("sid") or [""])[0],
                              dev=(q.get("dev") or [""])[0],
                              dev_kind=(q.get("kind") or [""])[0])
        elif path == "/ws/cam":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            g = lambda k: (q.get(k) or [None])[0]
            ws = self._ws(protocols=["binary"])
            if ws:
                ws_cam_bridge(ws, dev=g("dev"), size=g("size"), fps=g("fps"))
        elif path == "/ws/cam-stream":
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            g = lambda k: (q.get(k) or [None])[0]
            ws = self._ws()
            if ws:
                if not STREAM_ENGINE:
                    ws.close()
                else:
                    devs = cam_devices()
                    dev = g("dev")
                    size = g("size") or CAM_DEFAULT_SIZE
                    try:
                        fps = int(g("fps") or CAM_DEFAULT_FPS)
                    except (TypeError, ValueError):
                        fps = CAM_DEFAULT_FPS
                    fps = max(5, min(CAM_MAX_FPS, fps))
                    if size not in _CAM_SIZES:
                        size = CAM_DEFAULT_SIZE
                    if not devs:
                        _cam_send_err(ws, "没有找到摄像头设备 (/dev/video*)")
                    else:
                        if not dev or dev not in devs:
                            dev = devs[0]
                        STREAM_ENGINE.ws_cam_h264_bridge(
                            ws, FFMPEG, dev=dev, size=size, fps=fps,
                            fmt=g("fmt") or "annexb",
                            cam_lock=_cam_lock, cam_session=_cam_session,
                            cam_release_fn=_cam_release_current,
                            cam_auto_exposure_fn=_cam_auto_exposure,
                            x_env_fn=x_env, page_seen=_page_seen,
                            viewer_timeout=CAM_VIEWER_TIMEOUT,
                            ping_every=CAM_PING_EVERY,
                            io_timeout=CAM_IO_TIMEOUT,
                            audit_fn=audit,
                            # 客户端声明能解 HEVC 才请求("能265就265"); 服务端没硬编或
                            # 启动失败会自己退回 h264 -> libx264, 不会黑屏。
                            codec=(g("codec") or "h264"),
                        )
        else:
            self._html(404, "<h1>404</h1>")

    # ---- POST
    def _post_body(self, limit):
        """拒绝负长度、过大或不完整的请求体，避免阻塞及后续请求错位。"""
        try:
            n = int(self.headers.get("Content-Length", 0))
            if n < 0:
                raise ValueError("请求体长度不能为负数")
            if n > limit:
                self.close_connection = True
                self._json({"ok": False, "err": "请求内容过大"}, code=413)
                return None
            body = self.rfile.read(n)
            if len(body) != n:
                raise ValueError("请求内容不完整")
            return body.decode("utf-8")
        except (OSError, ValueError, UnicodeDecodeError) as e:
            self.close_connection = True
            self._json({"ok": False, "err": f"无法读取请求内容: {e}"}, code=400)
            return None

    def do_POST(self):
        path = urllib.parse.urlparse(self.path).path
        # 表单类接口(/login /setup)共用一个 body 读取, 别在各分支里各读一遍
        body = ""
        if path in ("/login", "/setup"):
            body = self._post_body(16 * 1024)
            if body is None:
                return
        if path == "/login":
            ip = self.client_address[0]
            form = urllib.parse.parse_qs(body)
            user = form.get("user", [""])[0]
            pw = form.get("pass", [""])[0]
            if need_setup():
                # 还没设凭据时不接受登录(也不该有人在登录), 直接回设置页
                self._login_page("请先设置账号和密码")
                return
            if rate_limited(ip):
                self._login_page("尝试过多, 请 5 分钟后再试")
                return
            ok = check_login(user, pw)
            record_login(ip, ok)
            if ok:
                audit("login", "登录成功 from " + _who(self))
                self._redirect("/home", extra={
                    "Set-Cookie": (f"{COOKIE_NAME}={make_token()}; Path=/; "
                                   f"HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")})
            else:
                audit("login", "登录失败 user=%r from %s" % (user, ip))
                time.sleep(0.6)
                self._login_page("用户名或密码错误")
            return
        if path == "/setup":
            # 首次设置: 只有**还没有凭据**时才允许, 设完这个入口立即失效 ——
            # 否则任何人都能重设密码, 等于没有鉴权。
            if not need_setup():
                self._html(403, "已经设置过账号了, 不能重设")
                return
            form = urllib.parse.parse_qs(body)
            user2 = (form.get("user") or [""])[0].strip()
            pw = (form.get("pass") or [""])[0]
            pw2 = (form.get("pw2") or [""])[0]
            if len(user2) < 1:
                self._login_page("用户名不能为空")
                return
            if len(pw) < 6:
                self._login_page("密码至少 6 位")
                return
            if pw != pw2:
                self._login_page("两次输入的密码不一致")
                return
            if not setup_credentials(user2, pw):
                self._html(403, "已经设置过账号了, 不能重设")
                return
            audit("init", f"首次设置完成 user={user2}")
            self._redirect("/home", extra={
                "Set-Cookie": (f"{COOKIE_NAME}={make_token()}; Path=/; "
                               f"HttpOnly; SameSite=Lax; Max-Age={SESSION_TTL}")})
            return
        if not self._user():
            self._json({"ok": False, "err": "未登录"}, code=401)
            return
        if path == "/api/webrtc/whep":
            # WebRTC WHEP 信令代理: 请求体是纯文本 SDP Offer (非 JSON), 单独处理
            sdp = self._post_body(256 * 1024)
            if sdp is None:
                return
            if not WEBRTC_GW:
                self._reply(503, b"WebRTC gateway module not loaded",
                            ctype="text/plain; charset=utf-8")
                return
            q = urllib.parse.parse_qs(urllib.parse.urlparse(self.path).query)
            stream_name = (q.get("src") or [WEBRTC_GW.DEFAULT_STREAM])[0][:64]
            code, ctype, resp_body = WEBRTC_GW.proxy_whep_offer(sdp, stream=stream_name)
            self._reply(code, resp_body, ctype=ctype, cache="no-store")
            return
        body = self._post_body(12 * 1024 * 1024 if path == "/api/bg" else 1024 * 1024)
        if body is None:
            return
        try:
            data = json.loads(body or "{}")
            if not isinstance(data, dict):
                raise ValueError("请求内容必须是 JSON 对象")
        except ValueError as e:
            self._json({"ok": False, "err": f"参数错误: {e}"}, code=400)
            return
        if path == "/api/power":
            action = data.get("action", "")
            if not data.get("confirm") and action in ("suspend", "reboot", "poweroff"):
                self._json({"ok": False, "err": "缺少确认"})
                return
            ok, msg = power_action(action)
            audit("power", f"{action} {'OK' if ok else 'FAIL'}")
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/dock":
            # pressure 变可选: 只想调延迟时不用连带改它
            changed, want_pressure = [], data.get("pressure")
            if want_pressure is not None:
                if not isinstance(want_pressure, bool):
                    self._json({"ok": False, "err": "参数错误"})
                    return
                if not _gs_set("require-pressure-to-show",
                               "true" if want_pressure else "false"):
                    self._json({"ok": False, "err": "gsettings 写入失败"})
                    return
                changed.append(f"pressure={want_pressure}")
            for in_k, key in (("showDelay", "show-delay"), ("hideDelay", "hide-delay")):
                v = data.get(in_k)
                if v is None:
                    continue
                try:
                    f = float(v)
                except (TypeError, ValueError):
                    self._json({"ok": False, "err": f"{in_k} 必须是数字"})
                    return
                if not 0.0 <= f <= 2.0:
                    self._json({"ok": False, "err": f"{in_k} 应在 0~2 秒"})
                    return
                if not _gs_set(key, repr(f)):
                    self._json({"ok": False, "err": "gsettings 写入失败"})
                    return
                changed.append(f"{key}={f}")
            if not changed:
                self._json({"ok": False, "err": "没有要改的项"})
                return
            # 写完立刻读回: gnome-shell 只认 dconf 的通知, 未生效要能暴露
            st = dock_state()
            audit("dock", "设置 " + " ".join(changed) + f" -> 读回 {st}")
            ok = bool(st.get("ok"))
            if isinstance(want_pressure, bool):
                ok = ok and st.get("pressure") == want_pressure
            if data.get("showDelay") is not None and st.get("show_delay") is not None:
                ok = ok and abs(st["show_delay"] - float(data["showDelay"])) < 0.011
            self._json({"ok": ok, "state": st})
        elif path == "/api/dock/peek":
            edge = data.get("edge")
            if edge is not None and edge not in ("top", "bottom", "left", "right"):
                self._json({"ok": False, "err": "参数错误"})
                return
            action = data.get("action") or "peek"
            if action not in ("peek", "hide"):
                self._json({"ok": False, "err": "参数错误"})
                return
            try:
                dur = float(data["duration"]) if data.get("duration") is not None else 2.5
            except (TypeError, ValueError):
                dur = 2.5
            ok, msg = dock_peek(duration=dur, edge=edge, action=action)
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/edge":
            edge = data.get("edge")
            if edge not in ("top", "bottom", "left", "right"):
                self._json({"ok": False, "err": "参数错误"})
                return
            try:
                fbw = int(data.get("fbw") or 0)
                fbh = int(data.get("fbh") or 0)
                fx = int(data.get("fx") or 0)
                fy = int(data.get("fy") or 0)
            except (TypeError, ValueError):
                self._json({"ok": False, "err": "参数错误"})
                return
            ok, msg = edge_nudge(edge, fx, fy, fbw, fbh)
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/config":
            # 'term' 只对终端有意义, 不该当全局设置:
            # 设成全局后浏览器/编辑器也会被拿去按 Ctrl+Shift+V, 而这些应用不认这个键。
            # 所以选「终端」时只记到当前窗口上, 全局退回 auto。
            tm = data.get("typeMode")
            if isinstance(tm, str) and tm == "term" and "typeMode" in data:
                data = dict(data, typeMode="auto")
            ok, msg, cfg = save_config(data)
            if ok and isinstance(tm, str):
                # 用户是在"当前聚焦的窗口"下做的选择, 记到这个窗口类名上,
                # 以后切回同类窗口自动沿用(VSCode 这类尤其需要)
                _remember_mode_for_class(tm)
            audit("cfg", ("保存配置 " if ok else "保存失败 ") +
                  json.dumps({k: data.get(k) for k in DEFAULT_CONFIG if k in data},
                             ensure_ascii=False) + (" " + msg if not ok else ""))
            self._json({"ok": ok, "msg": msg, "config": cfg})
        elif path == "/api/volume":
            # 电脑主音量: 滑块设的, 同时写进 config.json 持久化(像别的设置一样)。
            raw = data.get("vol")
            try:
                pct = int(raw)
            except (TypeError, ValueError):
                self._json({"ok": False, "err": "vol 必须是 0~150 的整数"})
                return
            old = (get_pc_volume() or {}).get("vol")
            ok, msg = set_pc_volume(pct)
            if ok:
                save_config({"volume": pct})
                v = get_pc_volume() or {"vol": pct, "muted": False, "sink": ""}
                audit("vol", "电脑音量 %s%% → %d%% (输出 %s)"
                      % (old if old is not None else "?", pct, v.get("sink") or "?"))
                self._json({"ok": True, **v})
            else:
                self._json({"ok": False, "err": msg})
        elif path == "/api/brightness":
            # 屏幕亮度: 和音量同一套 —— 滑块设, 写进 config.json 持久化。
            # 用的是 xrandr 软件调光, 不需要 sudo/udev 规则。
            raw = data.get("pct")
            try:
                pct = int(raw)
            except (TypeError, ValueError):
                self._json({"ok": False, "err": "pct 必须是 5~100 的整数"})
                return
            old = get_pc_brightness()
            ok, msg = set_pc_brightness(pct)
            if ok:
                audit("bri", "屏幕亮度 %d%% → %d%% (输出 %s)"
                      % (old, pct, ",".join(_xrandr_outputs()) or "?"))
                self._json({"ok": True, "pct": get_pc_brightness()})
            else:
                self._json({"ok": False, "err": msg})
        elif path == "/api/theme":
            # 主题色: 太暗的会被 set_theme_acc 拒掉(暗底上没法当文字色用)
            old = get_theme_acc()
            ok, msg = set_theme_acc(data.get("acc"))
            if ok:
                audit("theme", "主题色 %s → %s" % (old, get_theme_acc()))
                self._json({"ok": True, "acc": get_theme_acc()})
            else:
                self._json({"ok": False, "err": msg})
        elif path == "/api/screen/mode":
            ok, msg = set_screen_mode((data.get("mode") or "").strip())
            if ok:
                audit("screen", "分辨率 -> " + (data.get("mode") or ""))
                self._json({"ok": True})
            else:
                self._json({"ok": False, "err": msg})
        elif path == "/api/audio/out":
            mode = (data.get("mode") or "").strip()
            if mode not in ("pc", "silent"):
                self._json({"ok": False, "err": "mode 只能是 pc 或 silent"})
                return
            ok, msg = set_audio_out_mode(mode)
            self._json({"ok": ok, "mode": mode if ok else audio_out_mode(),
                        "err": "" if ok else msg})
        elif path == "/api/bg":
            # 两种 body: 图片二进制(Content-Type: image/*) / JSON(参数或清除)
            # 两种 body, 都是 JSON: 图片(base64, 键 img) / 参数或清除。
            # 不用二进制 body: do_POST 前面已经按 JSON 解过一遍 body 了, 分支里再
            # read(Content-Length) 会一直等下去(实测卡死过一次)。
            b64 = data.get("img")
            if b64:
                import base64 as _b64
                try:
                    blob = _b64.b64decode(b64, validate=False)
                except Exception:
                    self._json({"ok": False, "err": "图片解码失败"})
                    return
                if not blob or len(blob) > BG_MAX:
                    self._json({"ok": False, "err": "图片大小不对(最多 8 MB)"})
                    return
                try:
                    with open(BG_FILE, "wb") as fh:
                        fh.write(blob)
                except OSError as e:
                    self._json({"ok": False, "err": "存不下: %s" % e})
                    return
                audit("bg", "背景图已更新(%d KB)" % (len(blob) // 1024))
                self._json({"ok": True, "ver": bg_state()[1]})
                return
            if data.get("clear"):
                try:
                    os.remove(BG_FILE)
                except OSError:
                    pass
                if data.get("reset"):
                    save_config({"bgTrans": 35, "bgDim": 45, "bgBlur": 0})
                audit("bg", "背景图已清除" + ("并恢复默认参数" if data.get("reset") else ""))
                self._json({"ok": True})
                return
            params = data.get("params") or {}
            patch = {}
            # 前端发的是短键(trans/dim/blur), 存的是长键(bgTrans/...), 两个都认
            for sk, k, lo, hi in (("trans", "bgTrans", 0, 90),
                                  ("dim", "bgDim", 0, 80),
                                  ("blur", "bgBlur", 0, 20)):
                v = params.get(k, params.get(sk))
                if v is not None:
                    try:
                        patch[k] = max(lo, min(hi, int(v)))
                    except (TypeError, ValueError):
                        pass
            if patch:
                save_config(patch)
            audit("bg", "背景参数 " + (", ".join("%s=%s" % kv for kv in patch.items())
                                      or "无变化"))
            self._json({"ok": True})
        elif path == "/api/password":
            # 设置面板改密码: 必须输对原密码。用户名不可改(单机单用户)。
            old = data.get("old")
            new = data.get("new")
            if not isinstance(old, str) or not isinstance(new, str):
                self._json({"ok": False, "err": "参数错误"})
                return
            ok, msg = change_password(old, new)
            audit("pw", "修改密码 " + ("OK" if ok else f"拒绝({msg})"))
            self._json({"ok": ok, "msg": msg if ok else "", "err": "" if ok else msg})
        elif path == "/api/clipboard":
            text = data.get("text")
            if not isinstance(text, str):
                self._json({"ok": False, "err": "参数错误"})
                return
            ok, msg = _xin_submit(lambda: _set_clip_persistent(text), budget=20.0)
            audit("clip", f"写入远程剪贴板 {len(text)} 字 {'OK' if ok else 'FAIL'}")
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/type":
            text = data.get("text")
            if text is None:
                text = ""
            try:
                backspaces = max(0, min(64, int(data.get("backspaces") or 0)))
            except (TypeError, ValueError):
                self._json({"ok": False, "err": "参数错误"})
                return
            if not isinstance(text, str) or (not text and backspaces == 0):
                self._json({"ok": False, "err": "参数错误"})
                return
            # 上限必须在**选投递方式之前**拦。type_text 里那道闸门只能管到逐字键入,
            # 而 deliver_text 会先试粘贴 —— 粘贴没有那道闸, 超长文本会整段糊进焦点
            # 窗口(而且会顶掉用户的剪贴板)。
            if len(text) > TYPE_MAX_LEN:
                audit("clip", f"拒绝超长键入 {len(text)} 字(上限 {TYPE_MAX_LEN})")
                self._json({"ok": False,
                            "err": f"单次上限 {TYPE_MAX_LEN} 字(收到 {len(text)}), "
                                   f"请改用剪贴板粘贴"})
                return
            mode = data.get("mode")
            if "requestId" in data:
                # 已打开的旧页面可能仍按回执协议重试，不能当普通输入执行。
                self._json({"ok": False, "err": "输入确认功能已回退，请刷新页面"}, code=409)
                return
            ok, msg, how = deliver_text(
                text, mode if isinstance(mode, str) else None, backspaces=backspaces)
            # 只记首字的码点, 不记整句(可能在输密码)。用来判断"到服务端时字对不对":
            # 手机上打的是"你好", 首字应是 U+4F60; 若对不上就是前端/手机输入法那头错了。
            head = f" 首字U+{ord(text[0]):04X}" if text else ""
            bs_tag = f" 退格{backspaces}" if backspaces else ""
            audit("clip", f"{how}{bs_tag} {len(text)} 字 [{text_shape(text)}]{head} "
                          f"{'OK' if ok else 'FAIL: ' + str(msg)[:60]}")
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/paste":
            # 按当前焦点窗口选粘贴键；设剪贴板与按键必须在同一个串行任务里。
            combo = _paste_combo(_resolve_mode(_type_mode()))
            text = data.get("text")
            if isinstance(text, str) and text:
                # 面板的“粘贴”原本会保留写入的远端剪贴板；只把设值与按键
                # 合成一个队列任务，不改变这个语义。
                result = _xin_submit(lambda: _paste_persistent(text, combo), budget=20.0)
                ok, msg = result
                if not ok:
                    if not getattr(result, "retry_safe", False):
                        self._json({"ok": False, "msg": msg})
                        return
                    # 选区或粘贴键失败时退化成逐字键入。
                    # 但键入是每字 ~4ms, 8000 字要敲 40 秒 —— 期间界面一直停在
                    # "粘贴中…", 看着就跟卡死一样(实测到的"粘贴卡死"就是这个)。
                    # 长文本直接报错, 把选择权还给用户。
                    if len(text) > 300:
                        audit("clip", f"粘贴失败(剪贴板不可用且过长) {len(text)} 字")
                        self._json({"ok": False,
                                    "msg": f"剪贴板不可用({msg}); 内容 {len(text)} 字太长, "
                                           f"请改用『直接键入』或先写入剪贴板"})
                        return
                    ok2, msg2 = type_text(text)
                    audit("clip", f"粘贴退化直接键入 {len(text)} 字 {'OK' if ok2 else 'FAIL'}")
                    self._json({"ok": ok2, "msg": "剪贴板不可用, 已直接键入" if ok2
                                else f"失败: {msg} / {msg2}"})
                    return
            else:
                if combo == "shift+Insert":
                    current = clip_get()
                    if current is None:
                        ok, msg = False, "无法读取远端剪贴板"
                    elif not current:
                        ok, msg = False, "远端剪贴板为空"
                    else:
                        ok, msg = _xin_submit(lambda: _paste_persistent(current, combo),
                                             budget=20.0)
                else:
                    ok, msg = send_paste_key(combo)
            audit("clip", f"粘贴({combo}) {len(text) if isinstance(text, str) else 0} 字")
            self._json({"ok": ok, "msg": msg})
        elif path == "/api/vnc/reset":
            # 一键清理并重启: 先回响应, 再重启服务(见 _restart_soon)。
            # 响应里带上**当前**的 boot 标识 —— 前端拿它跟 /api/health 比对,
            # 变了才说明真的换进程了, 这时才刷新页面。
            n = vnc_client_count()
            audit("vnc", f"一键清理并重启(重启前 {n} 个客户端)")
            self._json({"ok": True, "clients": n, "boot": BOOT_ID,
                        "msg": "正在重启控制台, 稍候自动恢复…"})
            _restart_soon()
        elif path == "/api/kill":
            pid = data.get("pid")
            try:
                pid = int(pid)
                if pid in (1, os.getpid()):
                    raise ValueError
                os.kill(pid, signal.SIGTERM)
                audit("kill", f"SIGTERM -> {pid}")
                self._json({"ok": True, "msg": f"已向 {pid} 发送 SIGTERM"})
            except (ValueError, ProcessLookupError, PermissionError, OSError) as e:
                self._json({"ok": False, "err": str(e)})
        else:
            self._json({"ok": False, "err": "未知接口"}, code=404)


def _apply_cli():
    """命令行覆盖: --port N / --vnc-port N / --bind 地址(优先级最高)。"""
    args = sys.argv[1:]
    i = 0
    while i < len(args):
        a = args[i]
        if "=" in a:
            key, val = a.split("=", 1)
        else:
            key, val = a, None
        if key in ("--port", "--vnc-port", "--bind"):
            if val is None:
                i += 1
                val = args[i] if i < len(args) else ""
            if key == "--port":
                state.PORT = _resolve_port(val, "", "port", state.PORT)
            elif key == "--vnc-port":
                state.VNC_PORT = _resolve_port(val, "", "vncPort", state.VNC_PORT)
            elif val.strip():
                state.BIND = val.strip()
        i += 1


def main():
    _apply_cli()
    srv = http.server.ThreadingHTTPServer((state.BIND, state.PORT), Handler)
    srv.daemon_threads = True
    # 启动标记: 审计日志里能看到"服务启动 vN", 用来确认改完的代码到底加载了没有
    # —— 改了 server.py 但没重启服务是排查时最常踩的坑。
    audit("boot", f"服务启动 pid={os.getpid()} 输入串行化=on 输入法门禁="
                  f"{'on' if shutil.which('fcitx-remote') else 'off(未装 fcitx-remote)'}")
    # ffmpeg 是**显式挑**出来的(见 _pick_ffmpeg 的注释): 本机 PATH 里那个
    # ~/.local/bin/ffmpeg 是没编 pulse 的精简构建, 吃掉它麦克风就全废。
    # 写进日志, 下次一眼就能看出是不是又挑错了。
    audit("boot", f"ffmpeg -> {FFMPEG} (支持: "
                  f"{','.join(sorted(_ffmpeg_devices(FFMPEG) & set(FFMPEG_NEEDS))) or '无'})")
    print(f"[meow-console] listening on {state.BIND}:{state.PORT}  (经 lan_forward 对外暴露)", flush=True)
    # 后台预热麦克风探测: 第一次探要真开设备试采(约 3 秒), 不等用户进摄像头页才做。
    # 失败无所谓(没麦克风本来就会返回空列表), 所以吞掉异常。
    def _warm():
        try:
            audio_list_mics_cached()
        except Exception:
            pass
    threading.Thread(target=_warm, daemon=True).start()
    traffic_history.start(audit)
    # 后台巡检 x11vnc 的遗留客户端(手机锁屏/切网留下的半死连接会拖慢所有人)。
    # **只在正式实例里跑**: 巡检读的是全局的 `ss -tn`(看到的是真实 x11vnc 的客户端),
    # 而隔离测试实例只登记自己的桥接 —— 两边一对比必然"多出来", 会误判成遗留连接
    # 并把真实的 x11vnc 重启掉。测试实例都改过 state.PORT, 用它区分最省事。
    if state.PORT == DEFAULT_PORT:
        threading.Thread(target=_vnc_janitor, daemon=True).start()
        # 历史图集定时拍摄(每小时的 00/20/40 分): 同样只在正式实例里跑,
        # 隔离测试实例不该去开真摄像头、也不该往线上图集目录里写图。
        cam_history.start(audit)
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
