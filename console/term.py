"""Web 终端: 后端 pty 进程 + WebSocket 桥(单用户单会话计数)。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import fcntl
import socket
import sys
import json
import os
import signal
import struct
import subprocess
import threading
import time

from wsproto import WSClosed
from xenv import session_env
from conf import audit
from conf import BASE_DIR

_term_lock = threading.Lock()

_term_count = 0

def _term_env():
    """终端子进程的环境 —— **全部按当前机器推导, 不写死**。

    之前把 HOME/USER/PATH 硬编码成具体路径, 换台机器(或换个用户名)终端就会
    跑在错误的家目录和身份下。这里用 pwd 模块 + os 实际取值拼出来。
    """
    import pwd
    # $HOME 优先 —— 服务运行环境自己声明的家目录才是它该用的。
    # 但要校验属主: sudo/容器里 uid 和 $HOME 可能是两拨人的, 直接信 $HOME
    # 会让终端跑在别人的目录下。属主对不上就退回按 uid 查 passwd。
    home = user = None
    env_home = os.environ.get("HOME")
    if env_home and os.path.isdir(env_home):
        try:
            if os.stat(env_home).st_uid == os.getuid():
                home = env_home
        except OSError:
            pass
    try:
        pw = pwd.getpwuid(os.getuid())
        user = pw.pw_name
        if home is None:
            home = pw.pw_dir or os.path.expanduser("~")
    except (KeyError, ImportError):
        user = user or (os.environ.get("USER") or "user")
        if home is None:
            home = os.path.expanduser("~")
    home_bin = os.path.join(home, ".local/bin")
    local_bin = os.path.join(home, "bin")
    path = os.pathsep.join([home_bin, local_bin, "/snap/bin",
                            "/usr/local/sbin", "/usr/local/bin",
                            "/usr/sbin", "/usr/bin", "/sbin", "/bin"])
    # 语言: 系统设了就跟着系统, 没设才退回 zh_CN.UTF-8(中文环境优先)
    lang = (os.environ.get("LANG") or os.environ.get("LC_ALL") or "zh_CN.UTF-8")
    return {
        "PATH": path, "HOME": home, "USER": user, "LOGNAME": user,
        "SHELL": os.environ.get("SHELL") or "/bin/bash",
        "TERM": "xterm-256color", "COLORTERM": "truecolor", "LANG": lang,
        "XDG_RUNTIME_DIR": f"/run/user/{os.getuid()}",
    }

def ws_term_bridge(ws):
    global _term_count
    with _term_lock:
        if _term_count >= MAX_TERMINALS:
            ws.send_text(json.dumps({"t": "err", "d": "终端数量已达上限"}))
            ws.close()
            return
        _term_count += 1
    pid = fd = None
    master = slave = None
    p = pty_thread = None
    stop_hb = threading.Event()  # 终端断开时立刻唤醒心跳线程退出, 不必傻等 25 秒 sleep
    try:
        env = _term_env()
        senv = session_env()
        if senv:
            env.update({k: v for k, v in senv.items()
                        if k in ("DISPLAY", "XAUTHORITY", "DBUS_SESSION_BUS_ADDRESS")})

        # 控制终端初始化放到独立解释器中，多线程服务不使用 preexec_fn。
        try:
            master, slave = os.openpty()
        except OSError as e:
            # 别静默吞掉: 容器/受限环境里没有 /dev/pts 会失败, 以前用户只会看到
            # 一片空白的终端, 没有任何提示, 还以为是自己网络的问题。
            audit("term", f"终端启动失败(无法分配 pty): {e}")
            try:
                ws.send_text(json.dumps(
                    {"t": "err", "d": f"无法创建终端(pty): {e}"}))
            except OSError:
                pass
            ws.close()
            return

        try:
            p = subprocess.Popen(
                [sys.executable, os.path.join(BASE_DIR, "pty_shell.py")], stdin=slave, stdout=slave,
                stderr=slave, cwd=env["HOME"], env=env,
                start_new_session=True, close_fds=True)
        except OSError as e:
            audit("term", f"终端启动失败(Popen): {e}")
            try:
                ws.send_text(json.dumps(
                    {"t": "err", "d": f"无法启动终端: {e}"}))
            except OSError:
                pass
            ws.close()
            return
        pid, fd = p.pid, master
        master = None
        os.close(slave)
        slave = None

        def pty_reader():
            import select
            try:
                while ws.alive:
                    ready, _, _ = select.select([fd], [], [], 1)
                    if not ready:
                        continue
                    data = os.read(fd, 65536)
                    if not data:
                        break
                    # 突发大输出合并(最多等 4ms 或凑满 64KB):
                    # 单键回显无后续数据 -> 4ms 内无阻塞或立刻发; 刷屏日志减少 5~10x WS 帧开销
                    if len(data) < 65536:
                        chunks = [data]
                        total = len(data)
                        deadline = time.monotonic() + 0.004
                        while total < 65536:
                            rem = deadline - time.monotonic()
                            if rem <= 0:
                                break
                            r2, _, _ = select.select([fd], [], [], rem)
                            if not r2:
                                break
                            more = os.read(fd, 65536 - total)
                            if not more:
                                break
                            chunks.append(more)
                            total += len(more)
                        if len(chunks) > 1:
                            data = b"".join(chunks)
                    ws.send_binary(data)
            except OSError:
                pass
            finally:
                ws.alive = False
                stop_hb.set()
                try:
                    ws.sock.shutdown(socket.SHUT_RDWR)
                except OSError:
                    pass

        try:
            if hasattr(socket, "TCP_NOTSENT_LOWAT"):
                ws.sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NOTSENT_LOWAT, 32768)
        except OSError:
            pass

        pty_thread = threading.Thread(target=pty_reader, daemon=True)
        pty_thread.start()
        threading.Thread(target=lambda: _hb(ws, stop_hb), daemon=True).start()

        while ws.alive:
            op, payload = ws.recv_message()
            if op != 0x1:
                continue
            try:
                msg = json.loads(payload.decode())
            except (ValueError, UnicodeDecodeError):
                continue
            if not isinstance(msg, dict):
                continue
            t = msg.get("t")
            if t == "i" and isinstance(msg.get("d"), str):
                try:
                    os.write(fd, msg["d"].encode())
                except OSError:
                    break
            elif t == "r":
                try:
                    cols = max(2, min(int(msg.get("c", 80)), 500))
                    rows = max(2, min(int(msg.get("r", 24)), 200))
                    fcntl.ioctl(fd, 0x5414, struct.pack("HHHH", rows, cols, 0, 0))  # TIOCSWINSZ
                    os.kill(pid, signal.SIGWINCH)
                except (OSError, TypeError, ValueError, OverflowError):
                    pass
    except (WSClosed, OSError):
        pass
    finally:
        for pty_fd in (master, slave):
            if pty_fd is not None:
                try:
                    os.close(pty_fd)
                except OSError:
                    pass
        ws.alive = False
        stop_hb.set()
        try:
            ws.sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass
        if pid is not None:
            try:
                os.kill(pid, signal.SIGHUP)
            except (ProcessLookupError, OSError):
                pass
        if pty_thread is not None:
            pty_thread.join(timeout=2)
        if fd is not None:
            try:
                os.close(fd)
            except OSError:
                pass
        if p is not None:
            try:
                p.wait(timeout=2)
            except (OSError, subprocess.TimeoutExpired):
                pass
        ws.close()
        with _term_lock:
            _term_count -= 1

MAX_TERMINALS = 4

def _hb(ws, stop_hb):
    """Web 终端定时 ping 保活; 收到 stop_hb 后立刻结束线程, 避免残留 25s 僵尸线程。"""
    while ws.alive and not stop_hb.wait(25):
        if not ws.alive:
            break
        ws.ping()
