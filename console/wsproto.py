"""最小 RFC6455 WebSocket 服务端实现(阻塞式, 每连接一个线程)。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import struct
import threading
import time

class WSConn:
    """最小 RFC6455 服务端实现(阻塞式, 每连接独立线程使用)。"""

    def __init__(self, sock):
        self.sock = sock
        self._wlock = threading.Lock()
        self._rbuf = bytearray()
        self._rpos = 0
        self.alive = True
        # 最后一次收到 pong 的时间。用来判断"对端是不是真的还活着" ——
        # 只发 ping 不看 pong 是没用的: 手机锁屏/切网后连接会变成半死状态,
        # 数据发得出去(TCP 缓冲收着), 但对端早就不处理了。
        self.last_pong = time.time()
        self.ping_rtt_ms = None
        self._pending_pings = {}
        self._ping_lock = threading.Lock()
        self.send_started = None
        self.last_send_ms = 0.0
        self.last_send_at = 0.0

    # ---- 发送
    def send_frame_parts(self, opcode, parts):
        """零拷贝分散写多段负载(如 9B 帧头 + 大视频帧), 避免拼接拷贝整帧。"""
        non_empty = [p for p in parts if p]
        n = sum(len(p) for p in non_empty)
        header = bytearray([0x80 | opcode])
        if n < 126:
            header.append(n)
        elif n < 65536:
            header.append(126)
            header += struct.pack(">H", n)
        else:
            header.append(127)
            header += struct.pack(">Q", n)
        with self._wlock:
            if n >= 1024 and hasattr(self.sock, "sendmsg"):
                bufs = [memoryview(header)]
                bufs.extend(memoryview(p) for p in non_empty)
                while bufs:
                    sent = self.sock.sendmsg(bufs)
                    if sent <= 0:
                        raise WSClosed()
                    while bufs and sent >= len(bufs[0]):
                        sent -= len(bufs[0])
                        bufs.pop(0)
                    if bufs and sent:
                        bufs[0] = bufs[0][sent:]
            else:
                self.sock.sendall(bytes(header) + b"".join(non_empty))

    def send_frame(self, opcode, payload=b""):
        self.send_frame_parts(opcode, (payload,))

    def send_text(self, s):
        self.send_frame(0x1, s.encode())

    def send_binary(self, b):
        self.send_frame(0x2, b)

    def send_binary_parts(self, *parts):
        self.send_frame_parts(0x2, parts)

    def ping(self):
        try:
            # 包括等待发送锁的耗时，反映画面通道实际拥堵。
            started = time.monotonic()
            payload = b"hb" + struct.pack(">d", started)
            with self._ping_lock:
                self._pending_pings[payload] = started
                if len(self._pending_pings) > 8:
                    del self._pending_pings[next(iter(self._pending_pings))]
            self.send_frame(0x9, payload)
        except OSError:
            self.alive = False

    # ---- 接收(带读缓冲: 小控制帧 1 次 recv 读完头+掩码+负载, 减少系统调用)
    def _read_exact(self, n):
        if n <= 0:
            return b""
        avail = len(self._rbuf) - self._rpos
        if avail < n:
            if self._rpos:
                del self._rbuf[:self._rpos]
                self._rpos = 0
            while len(self._rbuf) < n:
                need = n - len(self._rbuf)
                chunk = self.sock.recv(65536 if need < 65536 else need)
                if not chunk:
                    raise WSClosed()
                self._rbuf.extend(chunk)
        end = self._rpos + n
        out = bytes(self._rbuf[self._rpos:end])
        if end == len(self._rbuf):
            self._rbuf.clear()
            self._rpos = 0
        else:
            self._rpos = end
            if self._rpos >= 65536:
                del self._rbuf[:self._rpos]
                self._rpos = 0
        return out

    def recv_frame(self):
        hdr = self._read_exact(2)
        fin = hdr[0] & 0x80
        opcode = hdr[0] & 0x0F
        masked = hdr[1] & 0x80
        n = hdr[1] & 0x7F
        if n == 126:
            n = struct.unpack(">H", self._read_exact(2))[0]
        elif n == 127:
            n = struct.unpack(">Q", self._read_exact(8))[0]
        if n > 32 * 1024 * 1024:
            raise WSClosed()
        mask = self._read_exact(4) if masked else None
        data = self._read_exact(n) if n else b""
        if mask:
            data = _ws_unmask(data, mask)
        return opcode, data, bool(fin)

    def recv_message(self):
        """返回 (opcode, payload); 自动处理 ping/pong/close 与分片。"""
        buf = b""
        msg_op = None
        while True:
            opcode, data, fin = self.recv_frame()
            if opcode == 0x8:
                raise WSClosed()
            if opcode == 0x9:
                self.send_frame(0xA, data)
                continue
            if opcode == 0xA:
                self.last_pong = time.time()
                with self._ping_lock:
                    started = self._pending_pings.pop(data, None)
                if started is not None:
                    self.ping_rtt_ms = (time.monotonic() - started) * 1000
                continue
            if opcode in (0x1, 0x2):
                if msg_op is not None:
                    raise WSClosed()      # 分片中突然出现新数据帧
                msg_op, buf = opcode, data
            elif opcode == 0x0:
                if msg_op is None:
                    raise WSClosed()
                buf += data
            else:
                raise WSClosed()
            if fin and msg_op is not None:
                return msg_op, buf

    def close(self):
        self.alive = False
        try:
            self.send_frame(0x8, b"")
        except OSError:
            pass
        try:
            self.sock.close()
        except OSError:
            pass

class WSClosed(Exception):
    pass

def _ws_unmask(data, mask):
    """RFC6455 掩码解码: 短包直接解, 长包走 C 层大整数 XOR (零第三方依赖, 快 30~100 倍)。"""
    n = len(data)
    if not n:
        return b""
    if n <= 32:
        return bytes(b ^ mask[i & 3] for i, b in enumerate(data))
    rep = (mask * ((n + 3) // 4))[:n]
    return (int.from_bytes(data, "big") ^ int.from_bytes(rep, "big")).to_bytes(n, "big")
