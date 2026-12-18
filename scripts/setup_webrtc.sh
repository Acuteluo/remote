#!/usr/bin/env bash
# MEOW WebRTC (go2rtc) + Tailscale HTTPS 一键安装脚本(幂等, 不影响现有 VNC/H.264 服务)
#
# 作用:
#   1. 下载官方单文件 go2rtc 到 ~/remote/bin/go2rtc (仅监听 127.0.0.1:1984)
#   2. 生成 console/data/go2rtc.yaml: 使用本机 Intel VAAPI H.264 High Profile + Opus 音频
#   3. 注册并启动用户级 systemd 服务 meow-go2rtc.service
#   4. (可选 --https) 配置 tailscale serve --bg 8390, 解锁浏览器 HTTPS + WebCodecs + WakeLock
#
# 用法:
#   ./scripts/setup_webrtc.sh              # 安装并启动 go2rtc WebRTC 网关
#   ./scripts/setup_webrtc.sh --https      # 同时开启 tailscale serve HTTPS
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
BIN_DIR="$REPO_DIR/bin"
DATA_DIR="$REPO_DIR/console/data"
UNIT_DIR="${HOME}/.config/systemd/user"
GO2RTC_BIN="$BIN_DIR/go2rtc"
GO2RTC_CFG="$DATA_DIR/go2rtc.yaml"
ENABLE_HTTPS=0

for arg in "$@"; do
  [ "$arg" = "--https" ] && ENABLE_HTTPS=1
done

mkdir -p "$BIN_DIR" "$DATA_DIR" "$UNIT_DIR"

if [ ! -x "$GO2RTC_BIN" ]; then
  ARCH="$(uname -m)"
  case "$ARCH" in
    x86_64)  ASSET="go2rtc_linux_amd64" ;;
    aarch64) ASSET="go2rtc_linux_arm64" ;;
    *) echo "不支持的架构: $ARCH" >&2; exit 1 ;;
  esac
  URL="https://github.com/AlexxIT/go2rtc/releases/latest/download/${ASSET}"
  echo "==> 下载 go2rtc: $URL"
  curl -fsSL "$URL" -o "$GO2RTC_BIN.tmp"
  chmod +x "$GO2RTC_BIN.tmp"
  mv "$GO2RTC_BIN.tmp" "$GO2RTC_BIN"
else
  echo "==> 已存在 $GO2RTC_BIN"
fi

# 探测屏幕分辨率 (默认 2880x1920)
SCR_SIZE="$(DISPLAY=:0 xrandr 2>/dev/null | awk '/\*/{print $1; exit}')"
SCR_SIZE="${SCR_SIZE:-1920x1080}"
SRC_W="${SCR_SIZE%x*}"
SRC_H="${SCR_SIZE#*x}"
OUT_W=$(( (SRC_W * 3 / 4) / 2 * 2 ))
OUT_H=$(( (SRC_H * 3 / 4) / 2 * 2 ))

# 探测默认扬声器回环源
# 用 get-default-sink 而不是解析 pactl info: 后者会按 locale 本地化("默认音频入口"),
# 中文环境下匹配 "Default Sink" 会落空, 导致退回 default。
MONITOR_SRC="$(pactl get-default-sink 2>/dev/null | head -n 1 || true)"
if [ -z "$MONITOR_SRC" ]; then
  MONITOR_SRC="$(LC_ALL=C pactl info 2>/dev/null | awk -F': ' '/Default Sink/{print $2; exit}' || true)"
fi
if [ -n "$MONITOR_SRC" ]; then
  MONITOR_SRC="${MONITOR_SRC}.monitor"
else
  MONITOR_SRC="default"
fi

# 探测本机 Tailscale IPv4 与局域网 IPv4, 显式写入 ICE candidates(否则跨 4G/Tailscale 可能建连超时)
CANDIDATES=""
TS_IP="$(tailscale ip -4 2>/dev/null | head -n 1 || true)"
if [ -n "$TS_IP" ]; then
  CANDIDATES="${CANDIDATES}    - ${TS_IP}:8555\n"
fi
for ip in $(hostname -I 2>/dev/null || true); do
  case "$ip" in
    127.*|*:*) continue ;;
    "$TS_IP") continue ;;
    *) CANDIDATES="${CANDIDATES}    - ${ip}:8555\n" ;;
  esac
done

cat > "$GO2RTC_CFG" <<EOF
api:
  listen: "127.0.0.1:1984"

webrtc:
  listen: ":8555"
$( [ -n "$CANDIDATES" ] && printf "  candidates:\n%b" "$CANDIDATES" )

streams:
  meow_desktop:
    - "exec:/usr/bin/ffmpeg -hide_banner -loglevel error -vaapi_device /dev/dri/renderD128 -fflags nobuffer -flags low_delay -f x11grab -framerate 60 -draw_mouse 1 -video_size ${SRC_SIZE:-$SCR_SIZE} -i :0 -vf format=nv12,hwupload,scale_vaapi=w=${OUT_W}:h=${OUT_H} -c:v h264_vaapi -profile:v high -rc_mode VBR -quality 3 -sei 0 -bf 0 -g 180 -b:v 6M -maxrate 9M -bufsize 4M -f rtsp {output}"
    - "exec:/usr/bin/ffmpeg -hide_banner -loglevel error -fflags nobuffer -flags low_delay -f pulse -i ${MONITOR_SRC} -c:a libopus -b:a 64k -application lowdelay -f rtsp {output}"
EOF

cat > "$UNIT_DIR/meow-go2rtc.service" <<EOF
[Unit]
Description=MEOW WebRTC Gateway (go2rtc) - UDP/SRTP 超低延迟远程桌面
After=default.target

[Service]
Environment=DISPLAY=:0
ExecStart=$GO2RTC_BIN -c $GO2RTC_CFG
WorkingDirectory=$REPO_DIR
Restart=on-failure
RestartSec=3

[Install]
WantedBy=default.target
EOF

systemctl --user daemon-reload
systemctl --user enable --now meow-go2rtc.service
echo "==> go2rtc WebRTC 网关已启动 (127.0.0.1:1984, 媒体 UDP :8555)"

if [ "$ENABLE_HTTPS" = "1" ]; then
  echo "==> 开启 tailscale serve HTTPS (8390)..."
  tailscale serve --bg 8390
fi

echo "==> 完成！重启控制台或直接刷新页面，若检测到 go2rtc 将自动启用 WebRTC UDP 模式。"
