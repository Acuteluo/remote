#!/usr/bin/env python3
"""回归: 摄像头采集也能"能 HEVC 就 HEVC"。

远程桌面那套经验搬到 /cam:
  - HEVC 走 VAAPI(同码率细节更好), 但**只在前端确认能解时才请求**;
  - 回退链 HEVC(vaapi) -> H.264(vaapi) -> libx264, 任何一环失败都不该黑屏;
  - 软件兜底**不碰 HEVC**: libx265 在 1080p/30fps 上追不上实时, 加了只会让每轮尝试
    多等 4 秒超时。
  - 音频走 Opus(64k vs PCM 384k), 解不了/没 libopus 自动退回 PCM。

这里只验命令构造 + 前端协商是否接上; 真正的 HEVC 出流另有一条端到端验证
(用 /dev/video0 编 2 秒, 实测有帧)。
"""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)

import stream_engine as SE  # noqa: E402

FF = "/usr/bin/ffmpeg"


def cmd(codec, fmt, vaapi=True):
    return SE.build_cam_h264_attempts(
        FF, "/dev/video0", size="1280x720", fps=30, fmt=fmt, vaapi=vaapi, codec=codec)[0]


def pair(c, a, b):
    """命令里是否存在**相邻的** a b 参数对(注意 -f 在输入/输出都出现过)。"""
    return any(c[i] == a and c[i + 1] == b for i in range(len(c) - 1))


def main():
    # 1) H.264(现状) 不能被改坏
    c = cmd("h264", "annexb")
    assert "h264_vaapi" in c and pair(c, "-f", "h264"), c
    assert "hvc1" not in c
    c = cmd("h264", "fmp4")
    assert pair(c, "-f", "mp4") and "hvc1" not in c
    print("  h264: annexb/fmp4 封装不变 OK")

    # 2) HEVC: 用 hevc_vaapi + main profile, 封装/标签跟着变
    c = cmd("hevc", "annexb")
    assert "hevc_vaapi" in c, "HEVC 必须走 hevc_vaapi"
    assert c[c.index("-profile:v") + 1] == "main", "HEVC 应为 main profile"
    assert pair(c, "-f", "hevc"), "annexb 下应是 -f hevc"
    assert "h264_vaapi" not in c
    c = cmd("hevc", "fmp4")
    assert pair(c, "-tag:v", "hvc1"), \
        "fMP4 里 HEVC 必须打 hvc1 标签, 否则浏览器不认"
    print("  hevc: hevc_vaapi + main + (-f hevc | -tag:v hvc1) OK")

    # 3) 软件兜底永远是 h264(不碰 libx265)
    for fmt in ("annexb", "fmp4"):
        c = cmd("hevc", fmt, vaapi=False)
        assert "libx264" in c, "软件兜底应仍是 libx264"
        assert "hevc" not in " ".join(c).lower().replace("-movflags", ""), \
            "软件兜底不该出现 hevc(会白等超时)"
    print("  软件兜底: 即使请求 hevc 也走 libx264 OK")

    # 4) 两个封装下的输入尝试都在(USB MJPEG 优先 + 原生兜底)
    for fmt in ("annexb", "fmp4"):
        cmds = SE.build_cam_h264_attempts(FF, "/dev/video0", size="1280x720", fps=30,
                                          fmt=fmt, vaapi=True, codec="hevc")
        assert len(cmds) == 2, f"{fmt}: 应有 2 个输入尝试, 实际 {len(cmds)}"
        assert "-input_format" in cmds[0] and "mjpeg" in cmds[0], "首选应是 USB MJPEG 输入"
        assert "-input_format" not in cmds[1], "次选应是设备原生格式"
    print("  MJPEG 优先 / 原生兜底 两个尝试都在 OK")

    # 5) 前端协商真的接上了(只在能解时才要 hevc/opus)
    js = open(os.path.join(CONSOLE, "static", "cam.js"), encoding="utf-8").read()
    assert "isConfigSupported" in js and "camCaps.hevc" in js, "cam.js 缺 HEVC 能力探测"
    assert "p.set('codec', 'hevc')" in js, "cam.js 没有把 hevc 作为查询参数传给服务端"
    # 默认必须**不请求**(实测 Android Chrome 上探测可能通过但解不出来, 反而更慢)
    assert "const CAM_TRY_HEVC = false" in js, \
        "摄像头 HEVC 默认应关闭: 探测通过也可能解不出来, 会拖慢首帧"
    assert "if (CAM_TRY_HEVC && cap.mode === 'webcodecs'" in js, \
        "HEVC 请求必须受 CAM_TRY_HEVC 开关控制"
    # 界面要显示真实编码, 不能写死 H.264
    assert "hevc_vaapi" in js and "HEVC 核显" in js, "界面标签没跟上真实编码"
    assert "camCaps.opus" in js and "codec = 'opus'" in js, "cam.js 缺 Opus 协商"
    print("  cam.js: HEVC/Opus 都是探测通过才请求 OK")

    print("PASS: cam_codec_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
