"""noVNC <-> x11vnc 的原始 RFB 转发、桥接生命周期登记、客户端统计、遗留连接巡检。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import json
import os
import re
import socket
import subprocess
import threading
import time

import state
from netinfo import _tailscale_path_summary
from wsproto import WSClosed
from conf import audit
from xenv import x_env
from conf import BUILT_BUNDLE
from conf import STATIC_DIR

VNC_PING_EVERY = 5

_vnc_lock = threading.Lock()

_vnc_bridges = []            # [[创建时间, teardown, 本地端口], ...] 按时间升序

_vnc_network = {}            # viewer id -> WSConn；桥接退出时移除

_vnc_time = {}

_vnc_time_lock = threading.Lock()

def vnc_time_publish(viewer, ms):
    """把"这块画面是什么时候收到的"异步通知给该 viewer 的旁路订阅者。

    只更新最新时间戳并唤醒旁路发送线程, 绝不在 VNC 图传热路径上做网络 I/O ——
    避免旁路拥堵反过来拖慢主画面帧发送。
    """
    if not viewer:
        return
    with _vnc_time_lock:
        subs = _vnc_time.get(viewer)
        if not subs:
            return
        for sub in subs:
            sub["ms"] = ms
            sub["seq"] += 1
            sub["ev"].set()

def ws_vnc_time(ws, viewer):
    """远程桌面的画面时间戳旁路: 异步合并推送最新帧时刻, 绝不阻塞图传主通道。"""
    sub = {"ws": ws, "ms": 0, "seq": 0, "ev": threading.Event(), "closed": False}
    try:
        ws.sock.settimeout(15)
    except OSError:
        pass
    with _vnc_time_lock:
        _vnc_time.setdefault(viewer, []).append(sub)

    def _sender():
        sent_seq = 0
        last_sent_at = 0.0
        while not sub["closed"]:
            sub["ev"].wait(timeout=1.0)
            if sub["closed"]:
                break
            sub["ev"].clear()
            # 最高 20Hz(50ms 间隔)合并推送最新时间戳, 减少弱网小包风暴
            gap = 0.05 - (time.monotonic() - last_sent_at)
            if gap > 0:
                if sub["closed"]:
                    break
                time.sleep(gap)
            with _vnc_time_lock:
                seq = sub["seq"]
                ms = sub["ms"]
            if seq == sent_seq or not ms:
                continue
            try:
                ws.send_text(f'{{"t":"f","s":{ms}}}')
                sent_seq = seq
                last_sent_at = time.monotonic()
            except Exception:
                sub["closed"] = True
                try:
                    ws.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass
                break

    sender = threading.Thread(target=_sender, name="vnc-time-send", daemon=True)
    sender.start()
    try:
        while not sub["closed"]:
            try:
                ws.recv_message()          # 客户端不发东西; 靠它发现断开 + 回 pong
            except socket.timeout:
                continue                   # 只是暂时没数据, 不是断开
            except Exception:
                break
    finally:
        sub["closed"] = True
        sub["ev"].set()
        with _vnc_time_lock:
            subs = _vnc_time.get(viewer)
            if subs and sub in subs:
                subs.remove(sub)
            if subs is not None and not subs:
                _vnc_time.pop(viewer, None)
        sender.join(timeout=2)

def vnc_network_stats(viewer):
    path_summary = _tailscale_path_summary()
    with _vnc_lock:
        ws = _vnc_network.get(viewer)
        if ws is None:
            return {"active": False, "tailnetPath": path_summary}
        now = time.monotonic()
        started = ws.send_started
        pending_ms = (now - started) * 1000 if started is not None else 0
        recent_ms = ws.last_send_ms if now - ws.last_send_at < 10 else 0
        return {"active": ws.alive, "rttMs": ws.ping_rtt_ms,
                "sendMs": max(pending_ms, recent_ms),
                "pongAgeMs": (time.time() - ws.last_pong) * 1000,
                "tailnetPath": path_summary}

def _vnc_register(teardown, port=None):
    """登记一个新桥接; 超了就把最早的踢掉, 返回被踢掉的数量。

    port = 我们连 x11vnc 时用的**本地端口**。记着它, 巡检时才能区分
    "这个连接是我们自己的桥接" 和 "这个连接是别人/历史遗留的"。
    """
    kicked = 0
    with _vnc_lock:
        _vnc_bridges.append([time.time(), teardown, port])
        while len(_vnc_bridges) > MAX_VNC_BRIDGES:
            old = _vnc_bridges.pop(0)
            try:
                old[1]()
                kicked += 1
            except (OSError, ValueError):
                pass
    if kicked:
        audit("vnc", f"桥接数超上限({MAX_VNC_BRIDGES}), 已踢掉 {kicked} 个最旧的")
    return kicked

def _vnc_unregister(teardown):
    with _vnc_lock:
        for i, item in enumerate(_vnc_bridges):
            if item[1] is teardown:
                _vnc_bridges.pop(i)
                break

def ws_vnc_bridge(ws, viewer=""):
    """浏览器 noVNC <-> 127.0.0.1:VNC_PORT x11vnc 双向搬运。

    2026-09-14 加固(针对"用一会儿就卡/要刷新"):
      - 去掉 vnc.settimeout(600): 画面静止时 x11vnc 可以几分钟不发一个字节,
        原来的 600s 读超时会把正常连接判死。
      - 浏览器侧加 90s 读写超时 + 每 20s 一个 WebSocket ping: 手机锁屏/切网后
        常常留下半死连接, 而 x11vnc 在 -shared 下这种僵尸客户端会拖慢所有客户端
        的共享更新循环。超时或心跳失败立刻拆链, 交给前端自动重连。
      - ping 同时保住 Tailscale/WireGuard 的 NAT 映射, 减少"过一会儿就连不上"。
    """
    try:
        vnc = socket.create_connection(("127.0.0.1", state.VNC_PORT), timeout=5)
    except OSError as e:
        audit("vnc", f"x11vnc 连接失败: {e}")
        try:
            ws.send_text(json.dumps({"t": "err", "d": f"无法连接远程桌面服务: {e}"}))
        except OSError:
            pass
        ws.close()
        return
    # 超时 10s(**不是 None**): 见 v2w 和收尾处的注释 —— 线程还堵在 vnc 的
    # recv/sendall 里时去 close(fd), 内核会替那个正在进行的系统调用继续持有
    # socket: fd 没了、TCP 还是 ESTAB, x11vnc 那边就永远多一个客户端。
    # 给个上限, 线程就一定退得出来, 关 fd 才是安全的。
    vnc.settimeout(10)
    try:
        vnc_port = vnc.getsockname()[1]   # 我们这条连接的本地端口, 巡检时要认领
    except OSError:
        vnc_port = None
    try:
        vnc.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
    except OSError:
        pass
    try:
        # 读超时从 90s 收到 45s: 半死连接(手机锁屏/切网)越快清掉越好 ——
        # 它们挂在 x11vnc 上会拖慢**所有**客户端的共享更新循环。
        # 正常连接不会触发它: 心跳每 20s 一个 ping, 浏览器会自动回 pong。
        ws.sock.settimeout(45)
    except OSError:
        pass
    stop = threading.Event()

    def teardown():
        stop.set()
        try:
            ws.alive = False
            ws.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        try:
            vnc.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    _vnc_register(teardown, vnc_port)
    if viewer:
        with _vnc_lock:
            _vnc_network[viewer] = ws

    def v2w():
        import select as _select
        try:
            while not stop.is_set():
                # 先 select 等数据(1s 超时)再 recv, 别直接 recv 永久阻塞:
                # 这样 stop 一置位本线程最多 1 秒就退出, 收尾处才敢等它 join 完
                # 再关 fd。直接 recv 的话, 关 fd 时它可能还堵在系统调用里。
                try:
                    rd, _, _ = _select.select([vnc], [], [], 1.0)
                except (OSError, ValueError):
                    break
                if not rd:
                    continue
                try:
                    data = vnc.recv(65536)
                except socket.timeout:
                    continue          # select 说可读但抢输了, 下一轮再来
                if not data:
                    break
                # 这块画面的"采集时刻" = x11vnc 刚把字节交给我们的这一刻。
                # 下面那圈合并和 send_binary 都算发送侧的开销, 不该算进画面延时。
                recv_at = int(time.time() * 1000)
                # 把**已经到达**的数据一起收走, 合成一个 WebSocket 帧再发。
                # x11vnc 一次更新常拆成好几个 8KB 小包, 不合的话手机每秒要处理
                # 几百个 WS 消息 —— 纯属白烧手机 CPU, 还更容易被浏览器的调度抖动
                # 拖慢。这里只收"已就绪"的数据(select 超时 0, 不等待),
                # 所以**不增加延迟**, 只是把零碎的小帧并成大帧。
                total = len(data)
                if total < 262144:
                    chunks = [data]
                    while total < 262144:
                        try:
                            rd, _, _ = _select.select([vnc], [], [], 0)
                        except (OSError, ValueError):
                            break
                        if not rd:
                            break
                        try:
                            more = vnc.recv(65536)
                        except OSError:
                            break
                        if not more:
                            break
                        chunks.append(more)
                        total += len(more)
                    if len(chunks) > 1:
                        data = b"".join(chunks)
                ws.send_started = time.monotonic()
                try:
                    # 先发主画面帧, 再异步通知旁路时间戳(见 ws_vnc_time),
                    # 确保遥测绝不会阻塞或延迟视频帧发送。
                    ws.send_binary(data)
                    ws.last_send_ms = (time.monotonic() - ws.send_started) * 1000
                    ws.last_send_at = time.monotonic()
                    vnc_time_publish(viewer, recv_at)
                finally:
                    ws.send_started = None
        except (OSError, WSClosed):
            pass
        finally:
            teardown()

    def w2v():
        try:
            while not stop.is_set():
                op, payload = ws.recv_message()
                if payload:
                    vnc.sendall(payload)
        except (OSError, WSClosed):
            pass
        finally:
            teardown()

    def heartbeat():
        # 每 5 秒检查一次, 但只在需要时才发 ping:
        #  - 长时间没发过 ping → 发一个(顺便保住 Tailscale/WireGuard 的 NAT 映射)
        #  - **超过 25 秒没收到 pong → 判定对端已死, 立刻拆链**
        # 为什么要看 pong: 手机锁屏/切网后连接会变成半死状态 —— 数据还发得出去
        # (只是堆在 TCP 缓冲里), 但对端早就不处理了。原来只发 ping 不看 pong,
        # 这种连接要等 90 秒读超时才消失; 而 x11vnc 是 -shared, 僵尸客户端会拖慢
        # **所有**客户端的共享更新循环。现在 25 秒就清掉。
        last_ping = time.time()
        while not stop.is_set():
            if stop.wait(5):
                return
            if not ws.alive:
                break
            if time.time() - ws.last_pong > 40:
                break
            if time.time() - last_ping >= VNC_PING_EVERY:
                ws.ping()
                last_ping = time.time()
                if not ws.alive:
                    break
        teardown()

    threads = []
    for fn in (v2w, w2v, heartbeat):
        t = threading.Thread(target=fn, daemon=True)
        t.start()
        threads.append(t)
    stop.wait()
    # ★ 关 fd 之前**必须等搬运线程真的退出**(2026-09-16 修):
    # 线程还堵在 vnc.recv()/sendall() 里时调 vnc.close(), 内核会替那个正在
    # 进行的系统调用继续持有 socket —— fd 没了, TCP 却还是 ESTAB。表现就是
    # x11vnc 上挂着一个"没人认领"的客户端(`ss -tnp` 看不到属主 fd, 但
    # `ss -e` 的 cgroup 是我们的), 而我们的登记表是空的。
    # `-shared` 模式下客户端越多共享更新循环越慢 → **所有人一起卡**, 就是
    # "越用越卡"的根源。实测每 2~3 次连接就漏一个, 一晚上能攒到 7 个。
    for t in threads:
        t.join(timeout=3)
    stuck = [t.name for t in threads if t.is_alive()]
    if stuck:
        audit("vnc", f"桥接线程未及时退出: {','.join(stuck)} (可能有连接残留)")
    _vnc_unregister(teardown)           # 主动退出也要撤下登记, 别占着名额
    if viewer:
        with _vnc_lock:
            if _vnc_network.get(viewer) is ws:
                del _vnc_network[viewer]
    try:
        vnc.close()
    except OSError:
        pass
    ws.close()

def vnc_client_sockets():
    """x11vnc 上当前挂着的客户端连接: [{"port": 本地端口, "owner": 属主}]。

    数的是 **peer 为 :5900 的那一端**(= 连向 x11vnc 的客户端 socket, 也就是我们
    的桥接)。顺带把属主(`ss -tnp` 的 `users:(("python3",pid=…))`)一起带回来,
    是为了**能自证**: 多出来的连接究竟是谁的 —— 我们自己的旧进程? 测试脚本?
    还是别的什么东西。查不到属主就是空串(通常是别的用户的进程)。

    x11vnc 是 `-shared`: **客户端越多, 共享更新循环越慢**, 所有客户端的画面
    一起被拖慢 —— 表现就是"延迟正常但画面一直重连"。正常应该只有你自己 1 个。
    """
    try:
        out = subprocess.run(["ss", "-tnp"], capture_output=True, text=True,
                             timeout=5).stdout
    except (OSError, subprocess.SubprocessError):
        return None
    if not out.strip():
        return None
    seen, found = set(), []
    for ln in out.splitlines():
        f = ln.split()
        # State Recv-Q Send-Q Local Peer [users:(...)]
        if len(f) < 5 or f[0] != "ESTAB":
            continue
        if not f[4].endswith(f":{state.VNC_PORT}"):      # 只认"客户端 -> x11vnc"方向
            continue
        port = f[3].rsplit(":", 1)[-1]
        if port == str(state.VNC_PORT) or port in seen:  # 回环自连 / 重复行
            continue
        seen.add(port)
        owner = ""
        for tok in f[5:]:
            if tok.startswith("users:"):
                owner = tok
                break
        found.append({"port": port, "owner": owner})
    return found

def vnc_foreign_sockets(socks):
    """从 vnc_client_sockets() 的结果里挑出**不属于任何已登记桥接**的连接。

    这就是"遗留连接"的判据: 端口对不上, 说明它不是我们当前这个进程开的 ——
    可能是我们上一代进程/别的实例/测试脚本留下的。单独抽成函数是为了能被
    测试直接调用(巡检那是个 while True 的循环, 没法从外面验)。
    """
    if not socks:
        return []
    with _vnc_lock:
        ports = [it[2] for it in _vnc_bridges]
    # 只要有一条桥接没记下端口(getsockname 失败), 就认不出哪些是自己的 ——
    # 这时**宁可不下结论**: 巡检动手的代价是重启 x11vnc, 会掐掉你自己的会话,
    # 误判比漏判贵得多。
    if any(p is None for p in ports):
        return []
    ours = set(ports)
    return [s for s in socks if s["port"] not in ours]

def vnc_client_count():
    """x11vnc 上当前挂着几个客户端（None = 查不到）。"""
    s = vnc_client_sockets()
    return None if s is None else len(s)

def _vnc_janitor():
    """巡检 x11vnc 上的**遗留客户端**, 攒到一定量就重启 x11vnc 清掉。

    为什么必须有它: 手机锁屏 / 切网络 / 浏览器被系统杀掉时, 连接往往**不会正常
    关闭** —— 这些半死连接会一直挂在 x11vnc 上(实测见过一次 8 个, 属主进程早就
    没了但 socket 还在 ESTAB)。而 x11vnc 是 `-shared`: **客户端越多, 共享更新
    循环越慢, 所有客户端的画面一起被拖慢**, 表现就是"延迟正常但画面很卡"。

    判据: 正常情况下"我们登记的桥接数" ≥ "x11vnc 上的客户端数", 多出来的就是遗留。
    **连续 3 次(约 60 秒)都对不上才动手** —— 页面刷新时新旧连接会短暂重叠,
    一次性判断容易误伤。
    """
    stale = 0
    last_fix = 0.0
    while True:
        time.sleep(20)
        try:
            socks = vnc_client_sockets()
            if socks is None:
                continue
            with _vnc_lock:
                b = len(_vnc_bridges)
            n = len(socks)
            # 端口不在我们登记里的 = 遗留连接。带上属主信息是为了能自证:
            # 真出问题时日志里直接写着是谁(进程名+pid), 不用再猜。
            foreign = vnc_foreign_sockets(socks)
            over = n - max(1, b)          # 多出来的(不在我们登记里的)客户端数
            if over > 0:
                stale += 1
            else:
                stale = 0
            # 多 1 个: 连续 3 次(60s)才动手; 多 2 个以上: 2 次(40s)就动手
            need = 2 if over >= 2 else 3
            if stale >= need and time.time() - last_fix > 600:
                stale = 0
                last_fix = time.time()
                who = ", ".join(s["owner"] or ("本地端口 " + s["port"])
                                for s in foreign)[:220]
                audit("vnc", f"巡检: x11vnc 上有 {n} 个客户端但只登记了 {b} 个桥接"
                             f"(多 {over} 个), 判定为遗留连接 -> 重启 x11vnc 清理"
                             f"; 遗留属主: {who or '未知(可能属别的用户)'}")
                subprocess.run(["systemctl", "--user", "restart", "meow-vnc"],
                               env=x_env(), capture_output=True, timeout=25)
        except Exception:
            pass          # 巡检本身绝不能把服务搞挂

_vnc_preload = {"t": 0.0, "html": ""}

def vnc_module_preloads():
    """提前把 noVNC 那个包拉起来, 别等 vnc.js 解析到 import 才开始。

    原来是 50 个 ES 模块(依赖深 4 层), 浏览器只能一层层发现依赖 ——
    在 54ms 往返的链路上光"发现"就要 ~270ms。现在 esbuild 打成了一个文件,
    这里只需要预载那一个。
    """
    if os.path.isfile(BUILT_BUNDLE):
        return ('<link rel="modulepreload" '
                'href="/static/vendor/novnc-bundle.js">')
    # 没打包时退回逐个模块预载(保证功能不受影响)
    now = time.time()
    if _vnc_preload["html"] and _vnc_preload["t"] > now:
        return _vnc_preload["html"]
    root = os.path.join(STATIC_DIR, "vendor", "novnc")
    seen, stack = set(), [os.path.join(root, "core", "rfb.js"),
                          os.path.join(root, "core", "util", "events.js")]
    while stack:
        p = os.path.realpath(stack.pop())
        if p in seen or not os.path.isfile(p):
            continue
        seen.add(p)
        try:
            with open(p, encoding="utf-8", errors="replace") as f:
                src = f.read()
        except OSError:
            continue
        for m in re.finditer(r"""from\s+['"]([^'"]+)['"]""", src):
            dep = m.group(1)
            if dep.startswith("."):
                stack.append(os.path.join(os.path.dirname(p), dep))
    urls = sorted("/static/vendor/novnc/" +
                  os.path.relpath(p, root).replace(os.sep, "/") for p in seen)
    _vnc_preload["html"] = "".join(
        f'<link rel="modulepreload" href="{u}">' for u in urls)
    _vnc_preload["t"] = now + 600
    return _vnc_preload["html"]

MAX_VNC_BRIDGES = 2



