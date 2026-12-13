#!/usr/bin/env bash
# 装一份新版 ffmpeg 到 bin/ffmpeg(仓库里不进 git: bin/ 已忽略)。
#
# 为什么需要: Ubuntu 22.04 的 ffmpeg 4.4 配新版 iHD 驱动时 hevc_vaapi 编不了
# (VA error 24), 而 H.264 正常。实测 ffmpeg 7 在同一台机器上 HEVC 硬编 60fps 正常。
# 这份只给控制台用(视频/音频/摄像头都会挑它, 能力不够时自动退回系统 ffmpeg),
# 不动 /usr/bin/ffmpeg, 也不影响别的程序。
#
# 用法: ./scripts/install_ffmpeg7.sh [--force]
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST="$REPO/bin/ffmpeg"
URL="${MEOW_FFMPEG_URL:-https://github.com/BtbN/FFmpeg-Builds/releases/latest/download/ffmpeg-master-latest-linux64-gpl.tar.xz}"

if [ -x "$DST" ] && [ "${1:-}" != "--force" ]; then
  echo "==> 已存在 $DST ($(du -h "$DST" | cut -f1))"
  "$DST" -hide_banner -version 2>/dev/null | head -1
  exit 0
fi

mkdir -p "$REPO/bin"
TMP="$(mktemp -d)"
trap 'rm -rf "$TMP"' EXIT
echo "==> 下载 ffmpeg (约 62MB): $URL"
curl -fL --retry 2 -o "$TMP/ffmpeg.tar.xz" "$URL"
echo "==> 解包"
tar -xJf "$TMP/ffmpeg.tar.xz" -C "$TMP"
NEW="$(find "$TMP" -type f -name ffmpeg -path '*/bin/*' | head -1)"
[ -n "$NEW" ] || { echo "解包里没找到 ffmpeg" >&2; exit 1; }

echo "==> 检查能力(pulse / v4l2 / vaapi / hevc)"
devs="$("$NEW" -hide_banner -devices 2>/dev/null || true)"
encs="$("$NEW" -hide_banner -encoders 2>/dev/null || true)"
for need in pulse video4linux2; do
  grep -q "$need" <<<"$devs" || { echo "缺少 $need, 不安装" >&2; exit 1; }
done
grep -q h264_vaapi <<<"$encs" || { echo "缺少 h264_vaapi, 不安装" >&2; exit 1; }
grep -q hevc_vaapi <<<"$encs" || echo "warn: 这份没有 hevc_vaapi(HEVC 会继续不可用)"

install -m 755 "$NEW" "$DST"
echo "==> 已安装: $DST ($(du -h "$DST" | cut -f1))"
"$DST" -hide_banner -version 2>/dev/null | head -1
echo
echo "重启控制台生效: systemctl --user restart meow-console"
echo "kmsgrab 也要重跑一次(它用的是这份的副本): ./scripts/enable_kms_capture.sh"
