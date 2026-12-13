#!/usr/bin/env python3
"""回归: 视频流的"存活判据"不能用 WS pong 单点判断。

踩过的坑: 服务端每 5s 发 WS ping, 判据是"40s 没收到 pong 就断流"。但浏览器对服务端 ping
的 pong 回执并不可靠(实测 40s 收不到一次), 于是服务端每 40 秒主动断一次流 -> 客户端重连
-> ffmpeg 重启 -> 码控缓冲重新充能 -> 用户看到"一时糊一时清晰"(周期正好 40~45s)。

现在的判据: **任何往来**都算活着 —— 收到任何帧(含 pong/输入)或本端发送成功;
只有 60 秒完全没有任何往来才判死。同时客户端每 5 秒补一条自己的 hb(不依赖浏览器行为)。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)


def main():
    eng = open(os.path.join(CONSOLE, "stream_engine.py"), encoding="utf-8").read()
    js = open(os.path.join(CONSOLE, "static", "vnc.js"), encoding="utf-8").read()

    # 1) 不许再用 "last_pong > 40" 这种单点判据
    assert "ws.last_pong > 40" not in eng, "还在用 pong 单点判死(会每 40s 断一次流)"
    assert "time.time() - ws.last_pong > 40" not in eng

    # 2) 必须有一个"最近活动"时间戳, 并且在收发两处都更新
    assert re.search(r"last_activity = \[time\.time\(\)\]", eng), "缺 last_activity"
    assert eng.count("last_activity[0] = time.time()") >= 2, \
        "发送成功和收到帧都要更新 last_activity(现在只更新了一处)"
    assert re.search(r"idle = time\.time\(\) - last_activity\[0\]", eng), "心跳循环没看 last_activity"
    assert re.search(r"if idle > 60:", eng), "判死阈值应放宽到 60s"

    # 3) 判死时必须留证据(否则下次又只能猜)
    assert re.search(r'audit_fn\("stream", f"\{idle:\.0f\}s 无任何往来', eng), \
        "判死时没有审计日志, 下次无法定位"

    # 4) 客户端桌面页必须自己发 hb(原来只有 /cam 页面发, 桌面页从来没发过)
    assert "sendHeartbeat()" in js, "桌面页应调用 StreamClient.sendHeartbeat()"
    assert re.search(r"if \(now - lastHbAt >= 5000\)", js), "hb 应每 5 秒发一次"

    # 5) 保留 ping(用于穿过中间设备空闲超时), 但不能当判据
    assert "ws.ping()" in eng, "仍应定期发 ping"

    print("PASS: stream_liveness_check (任何往来都算活着 / 60s 才判死 / 客户端每 5s 发 hb)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
