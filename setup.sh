#!/usr/bin/env bash
# MEOW Remote 新手一键引导入口（从零开始：自检 -> 安装服务 -> Tailscale 绑定与自启 -> 公网端口验证 -> 输出访问网址）
set -euo pipefail

REPO_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"

if ! command -v python3 >/dev/null 2>&1; then
  echo "==> 未检测到 python3，正在安装 (需要 sudo)..."
  sudo apt-get update -qq
  sudo apt-get install -y python3
fi

exec python3 "$REPO_DIR/scripts/setup_wizard.py" "$@"
