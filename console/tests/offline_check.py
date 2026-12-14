#!/usr/bin/env python3
"""meow-console 离线自检(不需要真实 X 会话 / x11vnc)。

覆盖:
  1. 新接口 /api/screen /api/dock /api/edge 的健壮性(无 X 会话时必须优雅降级)
  2. /vnc 渲染出的 DOM id 是否覆盖 vnc.js 里所有 $('...') 查询
     —— 少一个 id 前端一加载就抛异常, 整个远程桌面页面直接废掉
  3. 静态资源能取到新版本
"""
# 凭据统一从 _auth 取(不写死密码: 开源不能泄露, 新机器密码是随机的)
import os as _os, sys as _sys
_sys.path.insert(0, _os.path.dirname(_os.path.abspath(__file__)))
from _auth import login_body, creds, wait_ready

import importlib.util
import os
import re
import sys
import threading
import http.client
import http.server
import socket
import json
from unittest.mock import patch

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)

spec = importlib.util.spec_from_file_location("meow_console", os.path.join(CONSOLE, "server.py"))
srv_mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(srv_mod)
# 拆分(2436769)之后: 粘贴相关的 _paste_persistent/_paste_combo/_focus_key 的真身在
# xinput.py, server.py 只是 import 了一份。**只 patch server 那份不管用** ——
# _paste_combo 在 xinput 里读的是 xinput 自己的 _focus_key, 不打这个补丁就按不到键。
xin_mod = importlib.import_module("xinput")

fails = []


def check(name, cond, extra=""):
    print(f"[{'PASS' if cond else 'FAIL'}] {name} {extra}")
    if not cond:
        fails.append(name)


# ---- 1) 无 X 会话下的降级行为 -------------------------------------------
print("== 降级行为(模拟无 X 会话，不触碰正在运行的桌面) ==")
try:
    w, h = srv_mod.screen_size()
    check("screen_size() 不抛异常", True, f"-> {w}x{h}")
except Exception as e:
    check("screen_size() 不抛异常", False, repr(e))

try:
    with patch.object(srv_mod, "screen_size", return_value=(0, 0)):
        ok, msg = srv_mod.edge_nudge("bottom", 480, 269, 960, 540)
    check("edge_nudge() 无 X 时返回结构正常", ok is False and isinstance(msg, str),
          f"-> ok={ok} {msg}")
except Exception as e:
    check("edge_nudge() 无 X 时返回结构正常", False, repr(e))

try:
    st = srv_mod.dock_state()
    check("dock_state() 返回结构", isinstance(st, dict) and "ok" in st, f"-> {st}")
except Exception as e:
    check("dock_state() 返回结构", False, repr(e))

# ---- 2) 起真实 HTTP 服务 -------------------------------------------------
sock = socket.socket()
sock.bind(("127.0.0.1", 0))
PORT = sock.getsockname()[1]
sock.close()

httpd = http.server.ThreadingHTTPServer(("127.0.0.1", PORT), srv_mod.Handler)
httpd.daemon_threads = True
threading.Thread(target=httpd.serve_forever, daemon=True).start()


def req(method, path, body=None, headers=None):
    c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
    c.request(method, path, body=body, headers=headers or {})
    r = c.getresponse()
    data = r.read()
    out = (r.status, dict(r.getheaders()), data)
    c.close()
    return out


print("\n== HTTP 接口 ==")
st, _, body = req("GET", "/api/health")
check("GET /api/health", st == 200 and b"meow-console" in body)

st, hdrs, _ = req("GET", "/api/screen")
check("GET /api/screen 需登录", st in (301, 302), f"-> {st}")
st, _, _ = req("GET", "/api/vnc/network?viewer=test")
check("图传诊断需登录", st in (301, 302), f"-> {st}")

# 登录拿 cookie
st, _, body = req("POST", "/login", login_body(),
                  {"Content-Type": "application/x-www-form-urlencoded"})
c = http.client.HTTPConnection("127.0.0.1", PORT, timeout=10)
c.request("POST", "/login", login_body(),
          {"Content-Type": "application/x-www-form-urlencoded"})
r = c.getresponse()
r.read()
cookie = (r.getheader("Set-Cookie") or "").split(";")[0]
c.close()
check("登录成功", cookie.startswith("meow_session="), cookie[:20] + "…")
CK = {"Cookie": cookie}
st, _, body = req("GET", "/api/vnc/network?viewer=missing", headers=CK)
_net = json.loads(body) if st == 200 else {}
# 现在还会带 tailnetPath(链路类型), 所以按字段判, 不再整包比对。
check("失效图传返回明确状态", st == 200 and _net.get("ok") is True
      and _net.get("active") is False, body[:80])
st, _, body = req("POST", "/api/type", "[]", {**CK, "Content-Type": "application/json"})
check("非对象 JSON 明确报错", st == 400 and not json.loads(body)["ok"])
st, _, body = req("POST", "/api/type", headers={**CK, "Content-Length": "-1"})
check("负请求长度被拒绝", st == 400)
st, _, body = req("POST", "/api/type", headers={**CK, "Content-Length": str(2 * 1024 * 1024)})
check("超大请求在读取前被拒绝", st == 413)

st, _, body = req("GET", "/api/dock", headers=CK)
j = json.loads(body)
check("GET /api/dock 结构", st == 200 and "ok" in j and "pressure" in j, body[:100])

st, _, body = req("GET", "/api/screen", headers=CK)
check("GET /api/screen(已登录)", st == 200 and "ok" in json.loads(body), body[:80])

with patch.object(srv_mod, "edge_nudge", return_value=(False, "测试环境不移动鼠标")):
    st, _, body = req("POST", "/api/edge",
                      json.dumps({"edge": "bottom", "fx": 480, "fy": 539, "fbw": 960, "fbh": 540}),
                      {**CK, "Content-Type": "application/json"})
check("POST /api/edge 不 500", st == 200, body[:100])

st, _, body = req("POST", "/api/edge", json.dumps({"edge": "nonsense"}),
                  {**CK, "Content-Type": "application/json"})
check("POST /api/edge 参数校验", st == 200 and json.loads(body)["ok"] is False, body[:80])

with patch.object(srv_mod, "_resolve_mode", return_value="term"), \
     patch.object(srv_mod, "_focus_key", return_value="gnome-terminal"), \
     patch.object(xin_mod, "_focus_key", return_value="gnome-terminal"), \
     patch.object(srv_mod, "_paste_persistent",
                  return_value=(True, "已发送 ctrl+shift+v")) as paste_persist:
    st, _, body = req("POST", "/api/paste", json.dumps({"text": "测试"}),
                      {**CK, "Content-Type": "application/json"})
    check("终端面板粘贴使用 Ctrl+Shift+V", st == 200 and json.loads(body)["ok"]
          and paste_persist.call_args.args == ("测试", "ctrl+shift+v"), body[:100])

with patch.object(srv_mod, "_resolve_mode", return_value="term"), \
     patch.object(srv_mod, "_focus_key", return_value="gnome-terminal"), \
     patch.object(xin_mod, "_focus_key", return_value="gnome-terminal"), \
     patch.object(srv_mod, "send_paste_key", return_value=(True, "已发送 ctrl+shift+v")) as paste_key:
    st, _, body = req("POST", "/api/paste", "{}",
                      {**CK, "Content-Type": "application/json"})
    check("空文本粘贴使用终端快捷键", st == 200 and json.loads(body)["ok"]
          and paste_key.call_args.args == ("ctrl+shift+v",), body[:100])

with patch.object(srv_mod, "_resolve_mode", return_value="term"), \
     patch.object(srv_mod, "_focus_key", return_value="xterm"), \
     patch.object(xin_mod, "_focus_key", return_value="xterm"), \
     patch.object(srv_mod, "clip_get", return_value="现有剪贴板"), \
     patch.object(srv_mod, "_paste_persistent",
                  return_value=(True, "已发送 shift+Insert")) as paste_persist:
    st, _, body = req("POST", "/api/paste", "{}",
                      {**CK, "Content-Type": "application/json"})
    check("xterm 空文本粘贴同步现有剪贴板", st == 200 and json.loads(body)["ok"]
          and paste_persist.call_args.args == ("现有剪贴板", "shift+Insert"), body[:100])

# ---- 3) DOM id 一致性 ----------------------------------------------------
print("\n== vnc.js 查询的 DOM id vs 渲染出的 HTML ==")
st, _, html = req("GET", "/vnc", headers=CK)
check("GET /vnc", st == 200 and b"pad-area" in html)
html_s = html.decode()

js = open(os.path.join(CONSOLE, "static", "vnc.js")).read()
ids = set(re.findall(r"\$\('([A-Za-z0-9_-]+)'\)", js))
ids |= set(re.findall(r"getElementById\('([A-Za-z0-9_-]+)'\)", js))
# 这些是 noVNC 运行时动态创建的, 不在模板里
DYNAMIC = {"noVNC_mouse_capture_elem"}
ids -= DYNAMIC
# 这些 id 是**故意从页面上删掉**的(查询处都有 null 保护, 少一个不会抛错):
#   vnc-ping  顶栏「网络」胶囊按用户要求去掉了, vnc.js 里只剩 `if (pingEl)` 的兜底
OPTIONAL = {"vnc-ping"}
ids -= OPTIONAL
missing = sorted(i for i in ids if f'id="{i}"' not in html_s)
check(f"vnc.js 用到的 {len(ids)} 个 id 全部存在", not missing, f"缺失: {missing}")

# 画质档位那组按钮: 现在是「名称 · 码率 · 宽度」+ 稀有度动效, 容器 class 是 seg sp,
# 每颗按钮靠 data-sp 认档位(旧的 .seg.q 结构已经不存在了)。
check("设置面板含画质 seg sp",
      'class="seg sp"' in html_s and 'id="set-stream-preset"' in html_s
      and 'data-sp="native120"' in html_s)
check("设置面板含滚动方向 seg", 'id="set-scrolldir"' in html_s)

# ---- 4) 静态资源是新版本 ------------------------------------------------
st, _, body = req("GET", "/static/vnc.js", headers=CK)
check("vnc.js 为新实现", b"RFB.messages.pointerEvent" in body and b"releaseOverlay" in body)
st, _, body = req("GET", "/static/app.css", headers=CK)
check("app.css 含 touch-action", b"touch-action: none" in body)

httpd.shutdown()
print("\n" + ("全部通过" if not fails else f"失败 {len(fails)} 项: {fails}"))
sys.exit(1 if fails else 0)
