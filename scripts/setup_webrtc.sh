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

# 探测当前 X11 显示 (:0 / :1 ...)。登录会话的编号不固定, 写死 :0 会在 :1 的会话上直接失败。
MEOW_DISPLAY="${MEOW_DISPLAY:-}"
if [ -z "$MEOW_DISPLAY" ]; then
  for d in "${DISPLAY:-}" :0 :1 :2; do
    [ -n "$d" ] || continue
    if DISPLAY="$d" xrandr >/dev/null 2>&1; then MEOW_DISPLAY="$d"; break; fi
  done
fi
MEOW_DISPLAY="${MEOW_DISPLAY:-:0}"
MEOW_XAUTH="${XAUTHORITY:-/run/user/$(id -u)/gdm/Xauthority}"

# 探测抓屏尺寸。**必须用 framebuffer 尺寸, 不能用 xrandr 的 mode**:
# 开了分数缩放(scale-monitor-framebuffer)时, X 的 framebuffer 比 mode 大,
# 例如 mode=2560x1600 而 framebuffer=3408x2130(×1.33125)。x11grab 抓的是
# framebuffer 坐标, 若按 mode 给 -video_size, 只会抓到左上角一块 —— 表现就是
# "画面被向右下放大、右边和下边看不到", 同时鼠标映射错位(前端以为画布是整屏)。
# xdotool getdisplaygeometry / xdpyinfo 给的都是 framebuffer 尺寸, 与 x11grab 一致。
# 主程序 console/xenv.py 的 screen_size() 用的也是 xdotool, 这里必须对齐。
_geom="$(DISPLAY="$MEOW_DISPLAY" xdotool getdisplaygeometry 2>/dev/null || true)"
SCR_SIZE="$(printf '%s' "$_geom" | awk 'NF==2 {print $1 "x" $2}')"
if [ -z "$SCR_SIZE" ]; then
  SCR_SIZE="$(DISPLAY="$MEOW_DISPLAY" xdpyinfo 2>/dev/null | awk '/dimensions:/{print $2; exit}' || true)"
fi
SCR_SIZE="${SCR_SIZE:-1920x1080}"
SRC_W="${SCR_SIZE%x*}"
SRC_H="${SCR_SIZE#*x}"
# 输出按 3/4 缩放, 且保证是偶数(硬编要求)
OUT_W=$(( (SRC_W * 3 / 4) / 2 * 2 ))
OUT_H=$(( (SRC_H * 3 / 4) / 2 * 2 ))
# 再按屏幕宽高比校正 OUT_H: 直接 3/4 取整会让比例偏一点点, 播放端拉伸后
# 会和鼠标坐标对不上。按 OUT_W 反算高度, 误差最小。
OUT_H=$(( (OUT_W * SRC_H / SRC_W) / 2 * 2 ))

# 探测默认扬声器回环源。用 get-default-sink 而不是解析 pactl info:
# 后者会按 locale 本地化 ("默认音频入口"), 在中文环境下 awk 匹配 "Default Sink" 抓不到。
MONITOR_SRC="$(pactl get-default-sink 2>/dev/null | head -n 1 || true)"
if [ -z "$MONITOR_SRC" ]; then
  MONITOR_SRC="$(LC_ALL=C pactl info 2>/dev/null | awk -F': ' '/Default Sink/{print $2; exit}' || true)"
fi
# 非空时补 .monitor 后缀(回环源), 空则退回 default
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
    # 排除 docker 网桥: br-* / docker0 常年 NO-CARRIER(DOWN), 浏览器会把它们
    # 当合法 candidate 去试, 每个都要等到超时才放弃, 直接拖垮 ICE 建连。
    # 172.17.0.1(docker0) / 172.18.0.1(br-*) 就是这类地址。
    172.17.*|172.18.*|172.19.*|172.20.*|172.21.*|172.22.*|172.23.*|172.24.*|172.25.*|172.26.*|172.27.*|172.28.*|172.29.*|172.30.*|172.31.*) continue ;;
    *) CANDIDATES="${CANDIDATES}    - ${ip}:8555\n" ;;
  esac
done

cat > "$GO2RTC_CFG" <<EOF
api:
  listen: "127.0.0.1:1984"

# RTSP 只给本机 ffmpeg 回推用, 必须锁回环: 默认 :8554 会对整个局域网开放,
# 而 RTSP 本身没有鉴权, 等于把桌面画面裸奔给同网段任意设备。
rtsp:
  listen: "127.0.0.1:8554"

webrtc:
  listen: ":8555"
$( [ -n "$CANDIDATES" ] && printf "  candidates:\n%b" "$CANDIDATES" )

streams:
  meow_desktop:
    - "exec:/usr/bin/ffmpeg -hide_banner -loglevel error -vaapi_device /dev/dri/renderD128 -fflags nobuffer -flags low_delay -f x11grab -framerate 60 -draw_mouse 1 -video_size ${SRC_SIZE:-$SCR_SIZE} -i $MEOW_DISPLAY -vf format=nv12,hwupload,scale_vaapi=w=${OUT_W}:h=${OUT_H} -c:v h264_vaapi -profile:v constrained_baseline -rc_mode VBR -quality 3 -sei 0 -bf 0 -g 180 -b:v 6M -maxrate 9M -bufsize 4M -f rtsp {output}"
    - "exec:/usr/bin/ffmpeg -hide_banner -loglevel error -fflags nobuffer -flags low_delay -f pulse -i ${MONITOR_SRC} -c:a libopus -b:a 64k -application lowdelay -f rtsp {output}"
EOF

cat > "$UNIT_DIR/meow-go2rtc.service" <<EOF
[Unit]
Description=MEOW WebRTC Gateway (go2rtc) - UDP/SRTP 超低延迟远程桌面
After=default.target

[Service]
Environment=DISPLAY=$MEOW_DISPLAY
Environment=XAUTHORITY=$MEOW_XAUTH
Environment=PULSE_SERVER=unix:/run/user/$(id -u)/pulse/native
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
