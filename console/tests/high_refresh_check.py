#!/usr/bin/env python3
"""回归: 实验高刷档(90/120fps) —— 帧率上限、码率上限、codec Level、以及前后端档位表一致。

要守的三件事:
  1. 帧率上限必须放到 120, 而且 -r / -framerate 都要跟着目标帧率;
  2. 2880x1920@120 的 codec Level 必须抬到 6.1 —— 还写 5.1 的话浏览器会拒绝
     isConfigSupported, 直接黑屏; 但 <=60fps 的老档位取值一个都不能变;
  3. 前端 S.streamPreset 的白名单必须包含新档位, 否则每次打开页面都会被重置成
     mobile60, 用户选的高刷档根本留不住。

纯静态/纯函数检查, 不起服务、不占显卡。
"""
import os
import re
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)

import stream_engine as SE  # noqa: E402


def build(preset, codec="h264"):
    return SE.build_ffmpeg_cmd(
        "/usr/bin/ffmpeg", ":0.0", 2880, 1920, fmt="annexb", preset=preset,
        vaapi=True, kms=True, kms_bin=SE.KMS_FFMPEG, codec=codec,
    )


def opt(cmd, name):
    assert name in cmd, f"缺少 {name}: {cmd}"
    return cmd[cmd.index(name) + 1]


def main():
    # ---- 1. 帧率与码率 ----
    for preset, fps, kbps in (("ultra90", 90, "16000k"), ("native120", 120, "32000k")):
        cmd, w, h, got_fps = build(preset)
        assert got_fps == fps, f"{preset}: fps 应为 {fps}, 实际 {got_fps}"
        assert opt(cmd, "-framerate") == str(fps), f"{preset}: -framerate 未跟上"
        assert opt(cmd, "-r") == str(fps), f"{preset}: -r 未跟上(节拍会失控)"
        assert opt(cmd, "-b:v") == kbps, \
            f"{preset}: 码率应为 {kbps}, 实际 {opt(cmd, '-b:v')}(上限是否还被卡在 20M?)"
        print(f"  {preset}: {w}x{h}@{got_fps} -r {opt(cmd, '-r')} -b:v {opt(cmd, '-b:v')} OK")

    # 高刷档不能混进自动降档阶梯(否则"降档"会把 120fps 当成比 60fps 更低的一档)
    for preset in ("ultra90", "native120"):
        assert preset not in SE.PRESET_LADDER, f"{preset} 不该出现在自动降档阶梯里"
    # 已转正: 不再是"实验"档, 不该再带 exp 标记, 文案里也不该留"实验"字样
    for preset in ("ultra90", "native120"):
        assert not SE.PRESETS[preset].get("exp"), f"{preset} 已转正, 不该还有 exp 标记"
        assert "实验" not in SE.PRESETS[preset]["desc"], f"{preset} 文案还留着\"实验\""
    print("  高刷档未进入 PRESET_LADDER, 已转正(无 exp 标记) OK")

    # ---- 2. codec Level ----
    lv = SE.codec_level_string
    # 老档位必须逐档保持原样(真机上验过, 不能"顺便改精确")
    assert lv(2880, 1920, 60) == "avc1.640033", lv(2880, 1920, 60)
    assert lv(2880, 1920, 60, hevc=True) == "hvc1.1.6.L153.90"
    assert lv(1920, 1080, 60) == "avc1.64002A", lv(1920, 1080, 60)
    assert lv(1280, 720, 30) == "avc1.640028", lv(1280, 720, 30)
    assert lv(1920, 1080, 30, hevc=True) == "hvc1.1.6.L123.90"
    # 高刷档: 像素率 > 1080p120 必须报 Level 6.1
    assert lv(2880, 1920, 120) == "avc1.64003D", lv(2880, 1920, 120)
    assert lv(2880, 1920, 120, hevc=True) == "hvc1.1.6.L183.90"
    # 1920x1280@90 = 864k 宏块/秒, 仍在 L5.1(983k) 之内, 不必抬级
    assert lv(1920, 1280, 90) == "avc1.640033", lv(1920, 1280, 90)
    print("  codec Level: 老档位不变, 2880x1920@120 -> L6.1 OK")

    # ---- 3. 前后端档位表一致 ----
    vnc_js = open(os.path.join(CONSOLE, "static", "vnc.js"), encoding="utf-8").read()
    m = re.search(r"if \(!\[([^\]]*)\]\.includes\(S\.streamPreset\)\)", vnc_js)
    assert m, "找不到前端档位白名单"
    allowed = set(re.findall(r"'([a-z0-9]+)'", m.group(1)))
    for preset in ("ultra90", "native120"):
        assert preset in allowed, f"前端白名单缺 {preset}(会被重置成 mobile60)"
    assert set(SE.PRESETS) == allowed, \
        f"前后端档位不一致: 服务端多 {set(SE.PRESETS) - allowed}, 前端多 {allowed - set(SE.PRESETS)}"

    html = open(os.path.join(CONSOLE, "templates", "vnc.html"), encoding="utf-8").read()
    for preset in ("ultra90", "native120"):
        assert f'data-sp="{preset}"' in html, f"设置面板缺少 {preset} 按钮"
    # 高刷按钮默认隐藏(只有 WebCodecs 客户端才显示), 且文案里不能留"实验"
    assert html.count("data-hi") >= 2, "高刷档按钮缺少 data-hi 标记"
    hi_buttons = re.findall(r'<button[^>]*data-hi[^>]*>', html)
    assert len(hi_buttons) >= 2 and all("hidden" in b for b in hi_buttons), \
        "高刷档按钮默认应隐藏(由 syncHiPresets 按解码能力放出)"
    for b in hi_buttons:
        assert "实验" not in b, f"按钮文案还留着\"实验\": {b}"
    assert "syncHiPresets" in vnc_js and "HI_FALLBACK" in vnc_js, "缺少高刷档的显示/回落逻辑"

    # 按钮上写的码率/帧率必须和 PRESETS 一致 —— 否则界面上写 16M、服务端实际给 10M,
    # 这种"文案漂移"比功能 bug 更坑, 用户没法从界面判断到底跑的是什么。
    def fmt_kbps(k):
        return f"{k // 1000}M" if k % 1000 == 0 and k >= 1000 else (
            f"{k / 1000:g}M" if k > 1000 else f"{k}k")

    # 顺序: 按码率从高到低
    btns = re.findall(r'<button data-sp="([a-z0-9]+)"', html)
    kbps_in_html = [SE.PRESETS[b]["kbps"] for b in btns]
    assert kbps_in_html == sorted(kbps_in_html, reverse=True), \
        f"档位没有按码率从高到低排: {list(zip(btns, kbps_in_html))}"
    assert set(btns) == set(SE.PRESETS), \
        f"按钮与实际档位不一致: 缺 {set(SE.PRESETS) - set(btns)} 多 {set(btns) - set(SE.PRESETS)}"

    # 文案: 必须是「名称 · 码率 · 宽度」三段, 且码率/分辨率与服务端逐一对得上
    for preset in btns:
        p = SE.PRESETS[preset]
        m = re.search(r'<button data-sp="%s"[^>]*><span class="sp-label">([^<]*)</span></button>' % preset, html)
        assert m, f"{preset} 缺少 sp-label 档位文案"
        label, attrs = m.group(1).strip(), m.group(0)
        parts = [x.strip() for x in label.split("·")]
        assert len(parts) == 3, f"{preset} 按钮文案应是「名称 · 码率 · 宽度」三段: {label}"
        want_bps = fmt_kbps(p["kbps"])
        assert parts[1] == want_bps, f"{preset} 码率位写的是 {parts[1]}, 应为 {want_bps}"
        # 分辨率也用服务端实际算出来的(scale + max_w + _even)
        _, ow, oh, _fps = SE.build_ffmpeg_cmd(
            "/usr/bin/ffmpeg", ":0.0", 2880, 1920, fmt="annexb", preset=preset,
            vaapi=True, kms=True, kms_bin=SE.KMS_FFMPEG, codec="h264")
        assert parts[2] == f"{ow}×{oh}", f"{preset} 分辨率写的是 {parts[2]}, 实际 {ow}×{oh}"
        assert f'{p["fps"]}fps' in attrs, f"{preset} 按钮 title 里的帧率与 PRESETS 不一致"
    print("  界面按钮的码率/帧率与 PRESETS 完全一致 OK")

    print("PASS: high_refresh_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
