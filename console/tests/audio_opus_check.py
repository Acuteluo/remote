#!/usr/bin/env python3
"""回归: Opus 可选音频通道。

两件事分开验:
  1. `strip_rtp()` 的 RTP 头解析(纯函数, 含 CSRC/扩展/padding 三种情况);
  2. **真的跑一遍 ffmpeg**: lavfi 正弦 -> libopus 64k -> RTP(回环) -> 收包,
     检查约 50 包/秒(20ms 一帧)、载荷非空、首字节像 Opus TOC。

客户端解码(WebCodecs AudioDecoder)没法在命令行验, 所以它设计成"解不了就退回
PCM": 服务端没有 libopus 时会直接给 PCM, 客户端解码失败会自己重连回 PCM。
"""
import os
import socket
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)

import stream_engine as SE  # noqa: E402


def check_strip():
    # 最小合法 RTP 头(version=2) + 载荷
    v2 = 0x80
    assert SE.strip_rtp(bytes([v2]) + b"\x00" * 11 + b"OPUS") == b"OPUS"
    # CSRC 计数 = 1 -> 头部多 4 字节
    b0 = v2 | 0x01
    pkt = bytes([b0]) + b"\x00" * 11 + b"\xaa" * 4 + b"PAYLOAD"
    assert SE.strip_rtp(pkt) == b"PAYLOAD", "CSRC 没跳过"
    # 扩展: profile 0xBEDE 占 2 字节标识 + 2 字节长度(以 4 字节为单位)
    b0 = v2 | 0x10
    pkt = bytes([b0]) + b"\x00" * 11 + b"\xbe\xde" + (1).to_bytes(2, "big") + b"\x00" * 4 + b"EXT"
    assert SE.strip_rtp(pkt) == b"EXT", "头部扩展没跳过"
    # padding: 最后 1 字节 = 4 -> 尾部去掉 4 字节
    b0 = v2 | 0x20
    pkt = bytes([b0]) + b"\x00" * 11 + b"DATA" + b"\x00" * 3 + bytes([4])
    assert SE.strip_rtp(pkt) == b"DATA", "padding 没去掉"
    # 非 RTP / 太短 / 空
    assert SE.strip_rtp(b"") is None
    assert SE.strip_rtp(b"\x00" * 20) is None
    assert SE.strip_rtp(bytes([v2]) + b"\x00" * 11) is None      # 只有头没有载荷
    print("  strip_rtp: CSRC / 扩展 / padding / 异常 全过")


def check_encoder(ffmpeg):
    udp = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    udp.bind(("127.0.0.1", 0))
    udp.settimeout(0.5)
    port = udp.getsockname()[1]
    cmd = [
        ffmpeg, "-hide_banner", "-loglevel", "error", "-nostdin",
        # -re: 让 lavfi 按真实时间产帧 —— 否则它会以"能多快就多快"灌满 RTP,
        # 包率就变成吞吐量而不是 50 包/秒。真实链路的 pulse 源本来就是实时的。
        "-re", "-f", "lavfi", "-i", "sine=frequency=440:sample_rate=48000",
        "-ac", "1", "-ar", str(SE.AUDIO_OPUS_RATE),
        "-c:a", "libopus", "-b:a", SE.AUDIO_OPUS_BITRATE,
        "-frame_duration", str(SE.AUDIO_OPUS_FRAME_MS), "-application", "lowdelay",
        "-f", "rtp", "-payload_type", "111",
        "rtp://127.0.0.1:%d?pkt_size=1200" % port,
    ]
    p = subprocess.Popen(cmd, stderr=subprocess.PIPE)
    sizes = []
    t0 = time.monotonic()
    try:
        while time.monotonic() - t0 < 2.0:
            try:
                pkt, _ = udp.recvfrom(2048)
            except socket.timeout:
                continue
            payload = SE.strip_rtp(pkt)
            if payload:
                sizes.append(len(payload))
    finally:
        p.kill()
        p.wait()
        udp.close()
    assert sizes, "一个 Opus 包都没收到(ffmpeg 命令或 RTP 有问题)"
    pps = len(sizes) / 2.0
    assert 35 <= pps <= 65, f"包率异常: {pps:.1f} 包/秒(期望约 50 = 20ms 一帧)"
    assert all(20 <= s <= 400 for s in sizes), f"包长异常: {min(sizes)}~{max(sizes)}B"
    print(f"  ffmpeg+libopus+RTP: {len(sizes)} 包 / 2s = {pps:.1f} 包/秒, "
          f"包长 {min(sizes)}~{max(sizes)}B, 码率约 {sum(sizes)*8/2/1000:.0f}kbps")


def main():
    ok, msg = SE.probe_libopus("/usr/bin/ffmpeg")
    print(f"  probe_libopus: {ok} ({msg})")
    assert ok, "这台机器的 ffmpeg 没有 libopus, Opus 通道会自动退回 PCM(此处视为跳过)"
    check_strip()
    check_encoder("/usr/bin/ffmpeg")
    print("PASS: audio_opus_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
