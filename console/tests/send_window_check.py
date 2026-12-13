#!/usr/bin/env python3
"""回归: ① 内核"在途字节预算"(TCP_NOTSENT_LOWAT)按**一帧**算; ② 服务端帧龄上限。

原来是固定 32KB, 两头都不对:
  - 移动60(3.5M/60fps) 一帧才 7KB -> 允许 4 帧堆在内核里, 白白多压几十毫秒延迟;
  - 原画120(32M/120fps) 一帧 33KB -> 比一帧还小, 高码率档一发就阻塞。
按一帧算, 内核排队上限被钉在 ~1 帧; 切档时 _capture_loop 会按新码率重算。

纯函数检查, 不建连接、不改系统参数。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import stream_engine as SE  # noqa: E402


def main():
    f = SE.send_window_bytes

    # 1) 典型档位: 预算 ≈ 一帧
    for name, kbps, fps in (("原画60", 24000, 60), ("原画120", 32000, 120),
                            ("极速60", 14000, 60), ("极速90", 16000, 90)):
        want = kbps * 1000 / 8.0 / fps
        got = f(kbps, fps)
        assert abs(got - want) <= 1, f"{name}: 应约等于一帧 {want:.0f}B, 实际 {got}B"
        print(f"  {name:<8} {kbps:>6}kbps@{fps:>3}fps -> {got:>6}B (约一帧)")

    # 2) 低码率档会被下限接住(避免小包过碎), 高码率档有上限
    assert f(250, 20) == 8192, f"极弱20 应被 8KB 下限接住, 实际 {f(250, 20)}"
    assert f(200000, 60) == 131072, f"超高码率应被 128KB 上限接住, 实际 {f(200000, 60)}"

    # 3) 脏参数不能崩(拿不到码率时退回旧值 32KB)
    assert f(None, 60) == 32768
    assert f("abc", 60) == 32768
    assert f(3500, 0) <= 131072 and f(3500, 0) > 0     # fps 为 0 时不能除零

    # 4) 档位表里的每一档都要能算出合法值
    for preset, p in SE.PRESETS.items():
        v = f(p["kbps"], p["fps"])
        assert 8192 <= v <= 131072, f"{preset} 算出的在途预算越界: {v}"
    print(f"  {len(SE.PRESETS)} 个档位全部落在 [8KB, 128KB] 内")


    # ---- 帧龄上限: 排队太久就别再发了(否则延迟只增不减) ----
    f_old = SE.frame_too_old
    assert f_old(1000, 1000) is False, "刚入队不该丢"
    assert f_old(1000, 1000 + SE.MAX_FRAME_AGE_MS - 10) is False, "没到上限不该丢"
    assert f_old(1000, 1000 + SE.MAX_FRAME_AGE_MS + 1) is True, "超过上限必须丢"
    # 脏参数(缺时间戳)不能崩, 也不能误丢
    assert f_old(None, 1401) is False
    assert f_old("x", 1401) is False
    # 上限本身要在一个合理区间: 太小会频繁等关键帧, 太大等于没有
    assert 150 <= SE.MAX_FRAME_AGE_MS <= 1000, f"帧龄上限取值异常: {SE.MAX_FRAME_AGE_MS}"
    print(f"  帧龄上限: {SE.MAX_FRAME_AGE_MS}ms, 超时丢弃 + 等关键帧(与队列满时同一套恢复)")

    print("PASS: send_window_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
