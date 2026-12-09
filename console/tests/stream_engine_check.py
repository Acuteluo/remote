#!/usr/bin/env python3
"""Isolated verification for console/stream_engine.py (VAAPI H.264 + Annex-B + fMP4 + XTest math).

Does NOT touch any running remote desktop service or X11 display.
"""
import os
import subprocess
import sys
import time

HERE = os.path.dirname(os.path.abspath(__file__))
CONSOLE = os.path.dirname(HERE)
sys.path.insert(0, CONSOLE)

import stream_engine as SE  # noqa: E402


def main():
    caps = SE.stream_capabilities("/usr/bin/ffmpeg")
    print(f"Encoder: {caps['encoder']} (hwaccel={caps['hwaccel']}, detail={caps['encoderDetail']})")
    assert caps["ok"] and caps["encoder"] in ("h264_vaapi", "libx264")
    vaapi = caps["hwaccel"]

    # 1. Test real ffmpeg Annex-B pipeline (WebCodecs format)
    t0 = time.perf_counter()
    cmd, ow, oh, fps = SE.build_ffmpeg_cmd(
        "/usr/bin/ffmpeg", ":0", 1280, 720,
        fmt="annexb", preset="hd", vaapi=vaapi,
        lavfi_source="testsrc2=size=1280x720:rate=30:duration=0.6",
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    units = list(SE.iter_annexb_units(proc.stdout))
    proc.wait(timeout=5)
    dt_annexb = (time.perf_counter() - t0) * 1000
    keys = [u for u in units if u[0] == SE.FRAME_KEY]
    deltas = [u for u in units if u[0] == SE.FRAME_DELTA]
    print(f"Annex-B ({ow}x{oh}@{fps}fps): {len(units)} AUs (key={len(keys)}, delta={len(deltas)}) in {dt_annexb:.0f}ms")
    assert proc.returncode == 0, proc.stderr.read().decode(errors="replace")
    assert len(keys) >= 1 and len(units) >= 10, f"too few Annex-B units: {len(units)}"
    # Verify keyframe contains start code
    assert b"\x00\x00\x01" in keys[0][1]

    # 2. Test real ffmpeg fMP4 pipeline (Low-Latency MSE format, works over plain HTTP)
    t0 = time.perf_counter()
    cmd, ow, oh, fps = SE.build_ffmpeg_cmd(
        "/usr/bin/ffmpeg", ":0", 1280, 720,
        fmt="fmp4", preset="ultra", vaapi=vaapi,
        lavfi_source="testsrc2=size=1280x720:rate=60:duration=0.5",
    )
    proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE)
    chunks = list(SE.iter_fmp4_chunks(proc.stdout))
    proc.wait(timeout=5)
    dt_fmp4 = (time.perf_counter() - t0) * 1000
    inits = [c for c in chunks if c[0] == SE.FRAME_INIT]
    fkeys = [c for c in chunks if c[0] == SE.FRAME_KEY]
    fdeltas = [c for c in chunks if c[0] == SE.FRAME_DELTA]
    print(f"fMP4 ({ow}x{oh}@{fps}fps): init={len(inits)}, key={len(fkeys)}, delta={len(fdeltas)} in {dt_fmp4:.0f}ms")
    assert proc.returncode == 0, proc.stderr.read().decode(errors="replace")
    assert len(inits) == 1 and b"ftyp" in inits[0][1] and b"moov" in inits[0][1]
    assert len(fkeys) >= 1 and len(fkeys) + len(fdeltas) >= 15

    # 3. Verify X11Injector normalized coordinate mapping (including exact bottom edge H-1)
    inj = SE.X11Injector(":0")
    inj._screen_w, inj._screen_h = 2880, 1920
    assert inj._to_px(0.0, 0.0) == (0, 0)
    assert inj._to_px(1.0, 1.0) == (2879, 1919)
    assert inj._to_px(0.5, 0.5) == (1440, 960)
    assert inj._to_px(-0.2, 1.5) == (0, 1919)
    print("X11Injector coordinate mapping: PASS")
    print("PASS: stream_engine_check")
    return 0


if __name__ == "__main__":
    sys.exit(main())
