#!/usr/bin/env python3
"""回归: 编码命令必须"关掉码流分析"且"显式钉住输出帧率"。

背景(实测, 见 README「首帧延迟」):
  ffmpeg 的 analyze 阶段要读满 probesize 才肯产出第一帧, 而 kmsgrab 的
  DRM_PRIME 包只带引用、不带像素数据, 于是它会把 20 多帧全吞掉才开始干活:
  首帧要 400ms(24fps 档 1s), 每次切档/重连都付一次。

  但这两个参数是一对, 必须同时存在:
    - 只加 -probesize 32 -> 首帧 69ms, 但失去分析阶段建立的节拍,
      kmsgrab 会一路空转到 400fps 硬编(实测), 比原来更糟;
    - 只加 -analyzeduration 0 -> 毫无效果(432ms);
    - 两个都加 + -r  -> 首帧 91ms, 稳态 60.3fps, CPU 还略降。

纯命令结构检查: 不占用显卡、不碰桌面、不启服务。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.dirname(HERE))

import stream_engine as SE  # noqa: E402


def _check_capture(kms):
    name = "kmsgrab" if kms else "x11grab"
    cmd, out_w, out_h, fps = SE.build_ffmpeg_cmd(
        "/usr/bin/ffmpeg", ":0.0", 2880, 1920,
        fmt="annexb", preset="mobile60", vaapi=True,
        kms=kms, kms_bin=SE.KMS_FFMPEG, codec="h264",
    )
    i_in = cmd.index("-i")

    # 1) 关掉码流分析 —— 且必须作为输入选项放在 -i 之前
    assert "-probesize" in cmd, f"{name}: 缺少 -probesize(首帧会回到 400ms)"
    assert cmd.index("-probesize") < i_in, f"{name}: -probesize 必须在 -i 之前"
    assert cmd[cmd.index("-probesize") + 1] == "32", f"{name}: -probesize 应为 32"
    assert "-analyzeduration" in cmd, f"{name}: 缺少 -analyzeduration"
    assert cmd[cmd.index("-analyzeduration") + 1] == "0", f"{name}: -analyzeduration 应为 0"
    assert cmd.index("-analyzeduration") < i_in, f"{name}: -analyzeduration 必须在 -i 之前"

    # 2) 钉住输出帧率 —— 否则关掉分析后 kmsgrab 空转到 400fps
    assert "-r" in cmd, f"{name}: 缺少输出 -r(关掉分析后会空转)"
    assert cmd.index("-r") > i_in, f"{name}: -r 必须是输出选项(放在 -i 之后)"
    assert cmd[cmd.index("-r") + 1] == str(fps), \
        f"{name}: -r 应等于目标帧率 {fps}, 实际 {cmd[cmd.index('-r') + 1]}"

    # 3) 帧率也要一致地传给采集端, 否则 -r 会把落下的帧重复补出来
    assert cmd[cmd.index("-framerate") + 1] == str(fps), f"{name}: -framerate 与 -r 不一致"
    print(f"  {name}: -probesize 32 / -analyzeduration 0 (输入侧) + -r {fps} (输出侧) OK")


def main():
    print("采集命令的延迟参数:")
    _check_capture(True)
    _check_capture(False)

    # lavfi 离线自测源不该带探针参数(它没有 DRM_PRIME 包的问题)
    cmd, *_ = SE.build_ffmpeg_cmd(
        "/usr/bin/ffmpeg", ":0", 1280, 720, fmt="annexb", preset="mobile60",
        vaapi=True, lavfi_source="testsrc2=size=1280x720:rate=30",
    )
    assert "-probesize" not in cmd, "lavfi 自测源不该加 -probesize"
    assert "-analyzeduration" not in cmd, "lavfi 自测源不该加 -analyzeduration"
    print("  lavfi 自测源: 未加探针参数 OK")

    print("PASS: stream_cmd_latency_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
