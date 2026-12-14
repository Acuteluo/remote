"""视频帧解析与发送队列。桌面和摄像头均由一个生产者和一个消费者使用。"""

import queue
import struct

# 帧头: [type:1B][capture_ts_ms:8B big-endian uint64] + payload
#   type = 1: init segment (fMP4 ftyp+moov)
#   type = 2: keyframe (IDR / Annex-B key AU / fMP4 key moof+mdat)
#   type = 3: delta frame
FRAME_INIT = 1
FRAME_KEY = 2
FRAME_DELTA = 3
FRAME_HDR = struct.Struct(">BQ")


def read_chunk(stream, size=65536):
    """用 read1 避免 BufferedReader 攒满 64KB 才返回(消除首帧/逐帧额外延迟)。"""
    r1 = getattr(stream, "read1", None)
    return r1(size) if r1 else stream.read(size)


def _find_start_code(buf, start=0):
    """查找下一个 Annex-B 起始码 (0x000001 或 0x00000001), 返回 (pos, sc_len) 或 (-1, 0)。"""
    i = buf.find(b"\x00\x00\x01", start)
    if i == -1:
        return -1, 0
    if i > start and buf[i - 1] == 0:
        return i - 1, 4
    return i, 3


def iter_annexb_units(stream, codec="h264"):
    """把 ffmpeg 输出的 Annex-B 流切成完整 Access Unit: (frame_type, payload_bytes)。

    - 每个 Access Unit 包含该帧所需的全部 NALU (关键帧会自动把前导参数集/SEI
      和 IDR 打包在一起, 方便浏览器 VideoDecoder 直接解码)。
    - H.264: NAL 类型 = b & 0x1F, 关键帧 5, 参数集 7/8
    - HEVC : NAL 类型 = (b >> 1) & 0x3F, 关键帧 16..23(IRAP), 参数集 32/33/34
    - 在下一个帧的起始 NALU 到来时立刻产出当前帧; read1 保证零多余缓冲。
    """
    hevc = codec == "hevc"
    if hevc:
        def is_vcl(t):
            return t < 32
        prefix = (32, 33, 34, 35, 39)      # VPS/SPS/PPS/AUD/SEI
        param = (32, 33, 34)
        first_param = 32

        def is_key(t):
            return 16 <= t <= 23           # BLA_W_LP .. CRA
    else:
        def is_vcl(t):
            return t in (1, 5)
        prefix = (6, 7, 8, 9)
        param = (7, 8)
        first_param = 7

        def is_key(t):
            return t == 5

    buf = bytearray()
    cur_au = bytearray()
    cur_has_vcl = False
    cur_is_key = False
    last_sps_pps = bytearray()

    def _emit():
        nonlocal cur_has_vcl, cur_is_key
        if not cur_au or not cur_has_vcl:
            return None
        payload = bytes(cur_au)
        ftype = FRAME_KEY if cur_is_key else FRAME_DELTA
        cur_au.clear()
        cur_has_vcl = False
        cur_is_key = False
        return (ftype, payload)

    while True:
        chunk = read_chunk(stream, 65536)
        if not chunk:
            break
        buf.extend(chunk)

        pos, sc_len = _find_start_code(buf, 0)
        if pos == -1:
            if len(buf) > 4:
                del buf[:-4]
            continue
        if pos > 0:
            del buf[:pos]
            pos = 0

        mv = memoryview(buf)
        try:
            while True:
                nxt, nxt_len = _find_start_code(buf, pos + sc_len)
                if nxt == -1:
                    break
                if nxt - pos > sc_len:
                    b = buf[pos + sc_len]
                    nal_type = (b >> 1) & 0x3F if hevc else (b & 0x1F)
                else:
                    nal_type = 0

                # 当前 AU 已有 VCL 切片, 又来了新的 VCL 或参数集/AUD/SEI -> 新帧边界
                if cur_has_vcl and (is_vcl(nal_type) or nal_type in prefix):
                    out = _emit()
                    if out is not None:
                        yield out

                with mv[pos:nxt] as nalu_view:
                    if nal_type in param:
                        if nal_type == first_param:
                            last_sps_pps.clear()
                        last_sps_pps.extend(nalu_view)
                    if is_key(nal_type):
                        # 确保每个关键帧前都有参数集(WebCodecs 切流/恢复必备)
                        if not cur_au and last_sps_pps:
                            cur_au.extend(last_sps_pps)
                        cur_is_key = True
                        cur_has_vcl = True
                    elif is_vcl(nal_type):
                        cur_has_vcl = True

                    cur_au.extend(nalu_view)
                pos = nxt
                sc_len = nxt_len
        finally:
            mv.release()

        if pos > 0:
            del buf[:pos]

    out = _emit()
    if out is not None:
        yield out


def _fmp4_moof_is_key(moof_bytes):
    """快速检查 fMP4 moof box 中的首个 sample 是否为关键帧 (trun/tfhd sample_flags)。

    ISO BMFF 规范: sample_depends_on=2 (bit 25..24) 或 sample_is_non_sync_sample=0 (bit 16)。
    同时做保守判定: 解析不到时返回 False (仅第一个 fragment 强制视为关键帧)。
    """
    # 在 moof 内找 trun box
    idx = moof_bytes.find(b"trun")
    if idx < 4 or idx + 12 > len(moof_bytes):
        return False
    # trun header: [size:4][type:4][version:1][flags:3][sample_count:4]
    flags = int.from_bytes(moof_bytes[idx + 5:idx + 8], "big")
    off = idx + 12
    if flags & 0x000001:  # data_offset_present
        off += 4
    if flags & 0x000004:  # first_sample_flags_present
        if off + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[off:off + 4])[0]
            return (sf & 0x00010000) == 0  # sample_is_non_sync_sample == 0
    if flags & 0x000400:  # sample_flags_present (per sample)
        if flags & 0x000100:
            off += 4
        if flags & 0x000200:
            off += 4
        if off + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[off:off + 4])[0]
            return (sf & 0x00010000) == 0
    # 退回查 tfhd default_sample_flags
    tf = moof_bytes.find(b"tfhd")
    if tf >= 4 and tf + 12 <= len(moof_bytes):
        tflags = int.from_bytes(moof_bytes[tf + 5:tf + 8], "big")
        toff = tf + 12
        if tflags & 0x000001:
            toff += 8
        if tflags & 0x000002:
            toff += 4
        if tflags & 0x000008:
            toff += 4
        if tflags & 0x000010:
            toff += 4
        if tflags & 0x000020 and toff + 4 <= len(moof_bytes):
            sf = struct.unpack(">I", moof_bytes[toff:toff + 4])[0]
            return (sf & 0x00010000) == 0
    return False


def iter_fmp4_chunks(stream):
    """把 ffmpeg 输出的 fragmented MP4 切成 (frame_type, bytes):
      - (FRAME_INIT, ftyp + moov)
      - (FRAME_KEY / FRAME_DELTA, moof + mdat)
    """
    buf = bytearray()
    init_parts = bytearray()
    init_sent = False
    pending_moof = None
    first_frag = True

    while True:
        chunk = read_chunk(stream, 65536)
        if not chunk:
            break
        buf.extend(chunk)

        pos = 0
        blen = len(buf)
        while blen - pos >= 8:
            box_size = struct.unpack_from(">I", buf, pos)[0]
            box_type = bytes(buf[pos + 4:pos + 8])
            if box_size == 1:
                if blen - pos < 16:
                    break
                box_size = struct.unpack_from(">Q", buf, pos + 8)[0]
            if box_size < 8 or blen - pos < box_size:
                break
            box = bytes(buf[pos:pos + box_size])
            pos += box_size

            if not init_sent:
                init_parts.extend(box)
                if box_type == b"moov":
                    yield (FRAME_INIT, bytes(init_parts))
                    init_parts.clear()
                    init_sent = True
            elif box_type == b"moof":
                pending_moof = box
            elif box_type == b"mdat" and pending_moof is not None:
                is_key = first_frag or _fmp4_moof_is_key(pending_moof)
                first_frag = False
                yield (FRAME_KEY if is_key else FRAME_DELTA, pending_moof + box)
                pending_moof = None

        if pos > 0:
            del buf[:pos]


def iter_video_frames(stream, fmt, codec):
    """裸流按当前编码器识别 NAL 类型，fMP4 直接按容器分帧。"""
    return iter_annexb_units(stream, codec) if fmt == "annexb" else iter_fmp4_chunks(stream)


class VideoQueue:
    """丢失预测帧后等待下个关键帧。满队列接收关键帧时保留封装初始化数据。"""

    def __init__(self, capacity, *, reset_on_init):
        self._frames = queue.Queue(maxsize=capacity)
        self._reset_on_init = reset_on_init
        self._wait_key = False

    def get(self, timeout):
        return self._frames.get(timeout=timeout)

    def reset(self):
        self._wait_key = False
        self._drain(keep_init=False)

    def _drain(self, keep_init):
        kept = []
        while not self._frames.empty():
            try:
                item = self._frames.get_nowait()
            except queue.Empty:
                break
            if keep_init and item[0] == FRAME_INIT:
                kept.append(item)
        for item in kept:
            self._frames.put_nowait(item)

    def enqueue(self, ftype, ts_ms, payload):
        """桌面切档时 INIT 清空旧流，摄像头保持原有队列。"""
        if ftype == FRAME_INIT:
            if self._reset_on_init:
                self.reset()
        elif ftype == FRAME_KEY:
            self._wait_key = False
            if self._frames.full():
                self._drain(keep_init=True)
        elif self._wait_key or self._frames.full():
            self._wait_key = True
            return
        try:
            self._frames.put_nowait((ftype, ts_ms, payload))
        except queue.Full:
            if ftype == FRAME_DELTA:
                self._wait_key = True
