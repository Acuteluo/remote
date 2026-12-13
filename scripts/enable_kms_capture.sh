#!/usr/bin/env bash
# 给 KMS 零拷贝采集开权限: 复制一份 ffmpeg 并 setcap cap_sys_admin+ep。
#
# 只提权 bin/ffmpeg-kms 这一个副本 —— 系统 /usr/bin/ffmpeg 不动, 摄像头/麦克风
# 那些解析外部数据的调用仍然跑在无特权的 ffmpeg 上。
#
# 用法:
#   ./scripts/enable_kms_capture.sh            # 开启(需要 sudo)
#   ./scripts/enable_kms_capture.sh --revert   # 撤销
# 开/关之后都要重启一次控制台: systemctl --user restart meow-console
set -euo pipefail
REPO="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
DST="$REPO/bin/ffmpeg-kms"
SRC="${MEOW_FFMPEG_SRC:-/usr/bin/ffmpeg}"

if [ "${1:-}" = "--revert" ]; then
  sudo setcap -r "$DST" 2>/dev/null || true
  rm -f "$DST"
  echo "已撤销: 删除了 $DST; 重启 meow-console 后回到 x11grab"
  exit 0
fi

# 仓库里如果放了新版 ffmpeg(bin/ffmpeg), 优先用它 —— 新版才能编 HEVC。
if [ -x "$REPO/bin/ffmpeg" ]; then SRC="$REPO/bin/ffmpeg"; fi
[ -x "$SRC" ] || { echo "找不到 ffmpeg: $SRC" >&2; exit 1; }

mkdir -p "$REPO/bin"
sudo cp -f "$SRC" "$DST"
sudo chmod 755 "$DST"
sudo setcap cap_sys_admin+ep "$DST"
echo "已就绪: $DST"
getcap "$DST" || true
echo
echo "重启控制台生效: systemctl --user restart meow-console"
echo "撤销: $0 --revert"
