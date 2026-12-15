#!/usr/bin/env python3
"""MEOW Remote 从零开始一键引导安装与自检脚本。

面向刚拉取仓库的新用户：
  1. 环境自检（系统、X11 桌面、核显 VAAPI、音频、依赖工具、现有服务）
  2. 安装并启动核心服务（调用 install.sh，配置 systemd 用户服务与开机 linger）
  3. 可选性能增强（FFmpeg 7 硬编、KMS 零拷贝采集、go2rtc WebRTC）
  4. Tailscale 安装、设备绑定、开机自启（tailscaled）与 HTTPS（tailscale serve）
  5. 可选公网服务器 IP 引导：提示放行端口 -> 用户确认 -> 实测连通性（失败可重试或跳过）
  6. 输出手机/平板/电脑浏览器访问网址汇总

客户端（手机/iPad/电脑）无需任何配置，只需在浏览器打开输出的网址即可。
"""
import argparse
import http.client
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
CONSOLE_DIR = REPO_DIR / "console"
DATA_DIR = CONSOLE_DIR / "data"


class UI:
    """终端交互与彩色输出封装（支持测试替身注入）。"""

    def __init__(self, input_fn=input, print_fn=print, auto_yes=False):
        self._input = input_fn
        self._print = print_fn
        self.auto_yes = auto_yes

    def info(self, msg):
        self._print(f"\033[36m==>\033[0m {msg}")

    def ok(self, msg):
        self._print(f"  \033[32m✓\033[0m {msg}")

    def warn(self, msg):
        self._print(f"  \033[33m!\033[0m {msg}")

    def fail(self, msg):
        self._print(f"  \033[31m✗\033[0m {msg}")

    def section(self, title):
        self._print(f"\n\033[1;34m【{title}】\033[0m")

    def line(self, msg=""):
        self._print(msg)

    def ask(self, prompt, default=""):
        if self.auto_yes:
            return default
        suffix = f" [{default}]" if default else ""
        try:
            ans = self._input(f"{prompt}{suffix}: ").strip()
        except EOFError:
            return default
        return ans if ans else default

    def confirm(self, prompt, default=True):
        if self.auto_yes:
            return default
        hint = "Y/n" if default else "y/N"
        while True:
            try:
                ans = self._input(f"{prompt} [{hint}]: ").strip().lower()
            except EOFError:
                return default
            if not ans:
                return default
            if ans in ("y", "yes", "是", "1"):
                return True
            if ans in ("n", "no", "否", "0"):
                return False
            self._print("  请输入 y 或 n。")


def run_cmd(cmd, check=False, capture=True, timeout=30):
    """执行系统命令的统一封装。"""
    kwargs = {"text": True, "timeout": timeout}
    if capture:
        kwargs["stdout"] = subprocess.PIPE
        kwargs["stderr"] = subprocess.PIPE
    return subprocess.run(cmd, check=check, **kwargs)


def detect_lan_ips():
    """枚举本机非回环、非 Tailscale 的局域网 IPv4 地址。"""
    ips = []
    try:
        res = run_cmd(["hostname", "-I"], timeout=5)
        if res.returncode == 0:
            for token in res.stdout.split():
                if ":" in token or token.startswith("127.") or token.startswith("100."):
                    continue
                if token not in ips:
                    ips.append(token)
    except (OSError, subprocess.SubprocessError):
        pass
    return ips


def self_check(ui, port=8390, exec_fn=run_cmd):
    """第 0 步：环境自检，返回检查结果字典。"""
    ui.section("1/6 环境自检")
    report = {
        "os_ok": sys.platform.startswith("linux"),
        "arch": os.uname().machine if hasattr(os, "uname") else "unknown",
        "x11": False,
        "wayland": os.environ.get("XDG_SESSION_TYPE", "").lower() == "wayland",
        "vaapi": os.path.exists("/dev/dri/renderD128"),
        "audio": False,
        "missing_tools": [],
        "has_tailscale": shutil.which("tailscale") is not None,
        "has_ffmpeg": shutil.which("ffmpeg") is not None or (REPO_DIR / "bin/ffmpeg").is_file(),
        "has_ffmpeg_kms": (REPO_DIR / "bin/ffmpeg-kms").is_file(),
        "has_go2rtc": (REPO_DIR / "bin/go2rtc").is_file(),
        "console_up": False,
    }

    if report["os_ok"]:
        ui.ok(f"操作系统: Linux ({report['arch']})")
    else:
        ui.fail(f"当前系统 {sys.platform} 非 Linux，服务端仅支持 Ubuntu/Linux X11 桌面")

    # X11 检查
    disp = os.environ.get("DISPLAY") or ":0"
    try:
        r = exec_fn(["xprop", "-display", disp, "-root", "_NET_SUPPORTING_WM_CHECK"], timeout=4)
        report["x11"] = (r.returncode == 0)
    except (OSError, subprocess.SubprocessError):
        report["x11"] = False

    if report["x11"]:
        ui.ok(f"X11 桌面会话正常 (DISPLAY={disp})")
    elif report["wayland"]:
        ui.warn("检测到当前为 Wayland 会话；远程桌面需要 X11（请在登录界面右下角选 Ubuntu on Xorg）")
    else:
        ui.warn(f"暂未检测到活动 X11 桌面 (DISPLAY={disp})；如刚开机未登录桌面，可先继续安装")

    # VAAPI 核显检查
    if report["vaapi"]:
        ui.ok("核显硬编设备就绪 (/dev/dri/renderD128)")
    else:
        ui.warn("未检测到 /dev/dri/renderD128，极速流将自动回退 CPU 软编 (libx264)")

    # 音频检查
    if shutil.which("pactl"):
        try:
            r = exec_fn(["pactl", "info"], timeout=4)
            report["audio"] = (r.returncode == 0)
        except (OSError, subprocess.SubprocessError):
            pass
    if report["audio"]:
        ui.ok("音频服务正常 (PulseAudio / PipeWire)")
    else:
        ui.warn("未检测到 pactl 音频服务（不影响远程桌面，音频功能可能受限）")

    # 基础工具检查
    for tool in ("x11vnc", "xdotool", "xclip", "xprop", "curl", "python3", "systemctl"):
        if shutil.which(tool) is None:
            report["missing_tools"].append(tool)
    if report["missing_tools"]:
        ui.warn(f"缺少系统工具: {', '.join(report['missing_tools'])}（下一步将自动引导安装）")
    else:
        ui.ok("基础依赖工具齐全 (x11vnc / xdotool / xclip / xprop / curl / python3 / systemctl)")

    # 可选二进制检查
    ui.ok("已安装 Tailscale" if report["has_tailscale"] else "未安装 Tailscale（第 4 步将引导安装与绑定）")
    if report["has_ffmpeg_kms"]:
        ui.ok("KMS 零拷贝采集已开启 (bin/ffmpeg-kms)")
    else:
        ui.warn("尚未开启 KMS 零拷贝采集（第 3 步可一键开启，解锁 60/120fps 低延迟）")

    # 探测控制台是否已在运行
    try:
        conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        resp.read()
        report["console_up"] = (resp.status == 200)
        conn.close()
    except OSError:
        report["console_up"] = False
    if report["console_up"]:
        ui.ok(f"控制台已在 127.0.0.1:{port} 运行")

    return report


def step_install_core(ui, port, exec_fn=run_cmd):
    """第 2 步：安装系统依赖并启动核心 systemd 服务。"""
    ui.section("2/6 安装依赖与核心服务")
    ui.info(f"即将运行 install.sh（控制台端口: {port}），自动安装缺少的 apt 依赖并注册开机自启服务。")
    if not ui.confirm("立即执行核心安装与服务启动？", default=True):
        ui.warn("已跳过核心安装（如服务尚未安装，后续步骤可能无法连接）")
        return False

    install_sh = REPO_DIR / "install.sh"
    if not install_sh.is_file():
        ui.fail(f"找不到 {install_sh}")
        return False

    try:
        res = exec_fn(["bash", str(install_sh), "--port", str(port)], capture=False, timeout=300)
        if res.returncode == 0:
            ui.ok("核心服务安装与自检完成")
            return True
        ui.fail(f"install.sh 退出码 {res.returncode}")
    except (OSError, subprocess.SubprocessError) as e:
        ui.fail(f"执行 install.sh 失败: {e}")
    return False


def step_optional_media(ui, report, exec_fn=run_cmd):
    """第 3 步：可选性能增强（FFmpeg 7 / KMS 零拷贝 / WebRTC）。"""
    ui.section("3/6 性能增强（可选，推荐开启）")
    need_restart = False

    if not (REPO_DIR / "bin/ffmpeg").is_file():
        if ui.confirm("是否下载新版 FFmpeg 到 bin/ffmpeg（支持 HEVC 硬编，约 62MB）？", default=True):
            res = exec_fn(["bash", str(REPO_DIR / "scripts/install_ffmpeg7.sh")], capture=False, timeout=300)
            if res.returncode == 0:
                ui.ok("bin/ffmpeg 安装成功")
                need_restart = True
            else:
                ui.warn("bin/ffmpeg 下载失败，将继续使用系统 ffmpeg")

    if not (REPO_DIR / "bin/ffmpeg-kms").is_file():
        if ui.confirm("是否开启 KMS 零拷贝采集（需要 sudo，首帧延迟 ~90ms、支持 60/120fps）？", default=True):
            res = exec_fn(["bash", str(REPO_DIR / "scripts/enable_kms_capture.sh")], capture=False, timeout=120)
            if res.returncode == 0:
                ui.ok("KMS 零拷贝采集已开启")
                need_restart = True
            else:
                ui.warn("KMS 权限配置未完成，可在桌面会话中稍后运行 ./scripts/enable_kms_capture.sh")

    if not (REPO_DIR / "bin/go2rtc").is_file():
        if ui.confirm("是否额外安装 go2rtc WebRTC 网关（多数浏览器默认极速流已够用，按需可选）？", default=False):
            res = exec_fn(["bash", str(REPO_DIR / "scripts/setup_webrtc.sh")], capture=False, timeout=180)
            if res.returncode == 0:
                ui.ok("go2rtc WebRTC 网关已就绪")
            else:
                ui.warn("go2rtc 安装未完成，不影响主远程桌面使用")

    if need_restart:
        ui.info("重启 meow-console 以加载新编码器...")
        exec_fn(["systemctl", "--user", "restart", "meow-console.service"], timeout=30)


def parse_tailscale_status(raw_json):
    """从 `tailscale status --json` 解析绑定状态、IP、MagicDNS 与节点 ID。"""
    data = json.loads(raw_json)
    state = data.get("BackendState") or "Unknown"
    self_node = data.get("Self") or {}
    ips = [ip for ip in (self_node.get("TailscaleIPs") or []) if "." in ip]
    ts_ip = ips[0] if ips else ""
    dns = (self_node.get("DNSName") or "").rstrip(".")
    node_id = str(self_node.get("ID") or "")
    host = str(self_node.get("HostName") or "")
    return {
        "state": state,
        "running": state == "Running",
        "ip": ts_ip,
        "dns": dns,
        "node_id": node_id,
        "hostname": host,
    }


def step_tailscale(ui, port, exec_fn=run_cmd):
    """第 4 步：Tailscale 安装、设备绑定、开机自启与 HTTPS Serve。"""
    ui.section("4/6 Tailscale 组网、设备绑定与开机自启")
    ts_info = {"state": "NotInstalled", "running": False, "ip": "", "dns": "", "node_id": "", "hostname": ""}

    if shutil.which("tailscale") is None:
        ui.warn("本机尚未安装 Tailscale（用于手机 4G/5G 跨网安全访问家中电脑）。")
        if ui.confirm("是否立即通过官方脚本安装 Tailscale（需要 sudo）？", default=True):
            res = exec_fn(["sh", "-c", "curl -fsSL https://tailscale.com/install.sh | sh"], capture=False, timeout=300)
            if res.returncode != 0:
                ui.fail("Tailscale 安装失败，可稍后手动安装：curl -fsSL https://tailscale.com/install.sh | sh")
                return ts_info
            ui.ok("Tailscale 安装完成")
        else:
            ui.warn("已跳过 Tailscale 安装（仅支持同局域网 Wi-Fi 访问）")
            return ts_info

    # 确保 tailscaled 开机自启
    ui.info("配置 tailscaled 系统服务开机自启...")
    en = exec_fn(["systemctl", "is-enabled", "tailscaled"], timeout=10)
    ac = exec_fn(["systemctl", "is-active", "tailscaled"], timeout=10)
    if en.returncode != 0 or ac.returncode != 0:
        res = exec_fn(["sudo", "systemctl", "enable", "--now", "tailscaled"], capture=False, timeout=30)
        if res.returncode == 0:
            ui.ok("已写入并启动 tailscaled 开机自启服务")
        else:
            ui.warn("自动启用 tailscaled 失败，请手动执行: sudo systemctl enable --now tailscaled")
    else:
        ui.ok("tailscaled 开机自启服务已处于启用并运行状态")

    # 检查绑定状态
    def read_ts():
        r = exec_fn(["tailscale", "status", "--json"], timeout=10)
        if r.returncode == 0 and r.stdout.strip():
            return parse_tailscale_status(r.stdout)
        return dict(ts_info)

    ts_info = read_ts()
    if not ts_info["running"]:
        ui.warn(f"Tailscale 当前状态: {ts_info['state']}（尚未绑定账号/设备）")
        ui.line("  即将执行 `sudo tailscale up`：终端会输出一个 https://login.tailscale.com/... 绑定链接，")
        ui.line("  请在浏览器打开该链接并登录（手机端也需安装 Tailscale App 并登录同一账号）。")
        if ui.confirm("现在开始绑定 Tailscale 设备？", default=True):
            while True:
                exec_fn(["sudo", "tailscale", "up"], capture=False, timeout=180)
                ts_info = read_ts()
                if ts_info["running"]:
                    break
                ui.warn(f"仍未检测到连接成功（状态: {ts_info['state']}）")
                choice = ui.ask("输入 r 重试绑定，或输入 s 跳过", default="r").lower()
                if choice == "s":
                    return ts_info
        else:
            return ts_info

    if ts_info["running"]:
        ui.ok(f"Tailscale 已连接 ✓  节点名: {ts_info['hostname']}  绑定号(NodeID): {ts_info['node_id'] or '未知'}")
        if ts_info["ip"]:
            ui.ok(f"Tailscale IPv4: {ts_info['ip']}")
        if ts_info["dns"]:
            ui.ok(f"MagicDNS 域名: {ts_info['dns']}")

        # 写入服务自启确认 + 可选开启 tailscale serve HTTPS
        if ui.confirm(f"是否开启 Tailscale Serve HTTPS（推荐，解锁浏览器 WebCodecs 超低延迟与屏幕常亮）？", default=True):
            res = exec_fn(["sudo", "tailscale", "serve", "--bg", str(port)], capture=False, timeout=30)
            if res.returncode == 0:
                ui.ok(f"已开启 HTTPS 代理 -> 127.0.0.1:{port}（重启后由 tailscaled 自动保持）")
            else:
                ui.warn("开启 tailscale serve 失败（可能需在 Tailscale 后台启用 HTTPS/MagicDNS），不影响 HTTP IP 访问")

    return ts_info


def probe_tcp_http(host, port, timeout=4.0):
    """检测公网 IP 的指定端口是否连通（先 TCP，再尝试 HTTP /api/health）。"""
    sock = socket.socket(socket.AF_INET6 if ":" in host else socket.AF_INET, socket.SOCK_STREAM)
    sock.settimeout(timeout)
    try:
        sock.connect((host, port))
    except OSError as e:
        return False, f"TCP 端口 {port} 无法连接 ({e})"
    finally:
        sock.close()

    try:
        conn = http.client.HTTPConnection(host, port, timeout=timeout)
        conn.request("GET", "/api/health")
        resp = conn.getresponse()
        resp.read()
        conn.close()
        return True, f"端口 {port} 连通正常 (HTTP {resp.status})"
    except OSError:
        # TCP 通但不是 HTTP（例如 SSH 或其他转发）也视为端口已放行
        return True, f"TCP 端口 {port} 已放行并可连通"


def validate_public_ip(raw):
    """校验用户输入的是否为合法 IPv4/IPv6 或域名。"""
    s = (raw or "").strip()
    if not s:
        return None
    try:
        ipaddress.ip_address(s)
        return s
    except ValueError:
        if re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9.-]{0,252}", s):
            return s
    return None


def step_public_server(ui, port, probe_fn=probe_tcp_http, exec_fn=run_cmd):
    """第 5 步：可选公网服务器引导（仅输公网 IP -> 提示放行端口 -> 确认后检测 -> 失败可重试或跳过）。"""
    ui.section("5/6 公网服务器配置（可选）")
    if not ui.confirm("你是否有带公网 IP 的服务器（用于公网直连或 Tailscale 个人中继）？", default=False):
        ui.ok("已跳过公网服务器配置（使用 Tailscale 与局域网即可正常访问）")
        return {"public_ip": "", "verified": False}

    public_ip = ""
    while not public_ip:
        raw = ui.ask("请输入服务器的公网 IP（或域名）")
        public_ip = validate_public_ip(raw)
        if not public_ip:
            ui.fail("IP 或域名格式无效，请重新输入")

    ui.line("")
    ui.line("请选择用途：")
    ui.line(f"  [1] 直接通过公网 IP 访问控制台（需放行 TCP 端口 {port}）")
    ui.line("  [2] 作为 Tailscale 个人中继节点（需放行 UDP 40000 与 SSH 端口，安全不暴露桌面）")
    mode = ui.ask("选择模式", default="1")

    if mode == "2":
        ui.line("")
        ui.info("请在云服务器安全组与系统防火墙放行: UDP 40000（以及管理 SSH 端口，通常 TCP 22）")
        ui.ask("放行完成后按回车继续（将调用个人中继部署向导）")
        while True:
            ok, msg = probe_fn(public_ip, 22)
            if ok:
                ui.ok(f"服务器 {public_ip} 可达 ({msg})")
                if ui.confirm("是否立即运行 `./install.sh --relay deploy` 完成中继部署？", default=True):
                    exec_fn(["bash", str(REPO_DIR / "install.sh"), "--relay", "deploy"], capture=False, timeout=300)
                return {"public_ip": public_ip, "verified": True, "mode": "relay"}
            ui.fail(f"目前检测不行：{msg}")
            choice = ui.ask("要不要重试检测？输入 r 重试 / s 跳过", default="r").lower()
            if choice == "s":
                ui.warn("已跳过公网服务器检测，可随时运行 ./install.sh --relay deploy")
                return {"public_ip": public_ip, "verified": False, "mode": "relay"}
            ui.ask("请检查安全组/防火墙放行后按回车重试")

    # 模式 1：公网 TCP 端口放行检测
    ui.line("")
    ui.info(f"请在云服务器安全组（以及系统防火墙 ufw/firewalld）放行入站 TCP 端口: {port}")
    ui.ask(f"确认已在云端放行 TCP {port} 后，按回车开始实时检测")

    while True:
        ok, msg = probe_fn(public_ip, port)
        if ok:
            ui.ok(f"公网检测通过：{msg}")
            return {"public_ip": public_ip, "verified": True, "mode": "direct"}
        ui.fail(f"目前检测不行：{msg}")
        ui.line("  常见原因：云厂商安全组未放行、服务器本机防火墙未放行，或公网端口未转发到本机。")
        choice = ui.ask("要不要重试检测？输入 r 重试 / s 跳过", default="r").lower()
        if choice == "s":
            ui.warn("已跳过公网端口检测，稍后放行端口即可直接访问")
            return {"public_ip": public_ip, "verified": False, "mode": "direct"}
        ui.ask("调整放行规则后按回车再次检测")


def build_client_urls(port, lan_ips, ts_info, pub_info):
    """生成客户端（手机/平板/电脑）浏览器访问网址列表。"""
    urls = []
    if ts_info.get("running") and ts_info.get("dns"):
        urls.append(("Tailscale HTTPS（最推荐，解锁 120fps WebCodecs 与屏幕常亮）", f"https://{ts_info['dns']}/"))
    if ts_info.get("running") and ts_info.get("ip"):
        urls.append(("Tailscale IP 直连（外网/4G/5G）", f"http://{ts_info['ip']}:{port}/"))
    for ip in lan_ips:
        urls.append(("局域网 Wi-Fi 直连", f"http://{ip}:{port}/"))
    if pub_info.get("public_ip") and pub_info.get("mode") == "direct":
        tag = "公网 IP 直连（已验证）" if pub_info.get("verified") else "公网 IP 直连（未验证）"
        urls.append((tag, f"http://{pub_info['public_ip']}:{port}/"))
    urls.append(("本机回环测试", f"http://127.0.0.1:{port}/"))
    return urls


def step_summary(ui, port, ts_info, pub_info, exec_fn=run_cmd):
    """第 6 步：打印客户端访问网址与自检状态。"""
    ui.section("6/6 配置完成 · 客户端访问方式")
    ui.line("  服务端已就绪；手机 / iPad / 另一台电脑【无需安装任何客户端】，")
    ui.line("  只需在浏览器中打开以下任意网址即可（首次访问会引导设置登录账号密码）：\n")

    lan_ips = detect_lan_ips()
    for label, url in build_client_urls(port, lan_ips, ts_info, pub_info):
        ui.line(f"    • {label}:")
        ui.line(f"      \033[1;32m{url}\033[0m")

    ui.line("")
    ui.info("小贴士：手机/平板若连了蓝牙键鼠或用电脑浏览器访问，会自动识别并默认隐藏双重鼠标光标。")
    if ts_info.get("running"):
        ui.info("手机/外网访问时，请确保手机端已打开 Tailscale 并登录同一账号。")

    # 跑一次整体巡检（不阻断输出）
    guard = CONSOLE_DIR / "tests/stack_guard.py"
    if guard.is_file():
        ui.line("")
        ui.info("运行一次全栈连通性自检 (stack_guard.py)...")
        res = exec_fn([sys.executable, str(guard)], capture=False, timeout=45)
        if res.returncode == 0:
            ui.ok("全栈自检全部通过 ✓")
        else:
            ui.warn("部分巡检项未通过，可查看上方日志或运行 `systemctl --user status meow-console meow-vnc meow-forward`")


def main(argv=None):
    parser = argparse.ArgumentParser(description="MEOW Remote 新手从零引导安装向导")
    parser.add_argument("--port", type=int, default=int(os.environ.get("MEOW_PORT", 8390)), help="控制台端口（默认 8390）")
    parser.add_argument("--check-only", action="store_true", help="只做环境自检，不修改系统")
    parser.add_argument("-y", "--yes", action="store_true", help="非交互模式（自动选默认项）")
    args = parser.parse_args(argv)

    ui = UI(auto_yes=args.yes)
    ui.line("\033[1;36m=== MEOW Remote 一键安装与配置向导 ===\033[0m")
    ui.line("只有被控电脑（服务端）需要运行本向导；手机/平板/另一台电脑只需浏览器打开网址。")

    report = self_check(ui, port=args.port)
    if args.check_only:
        return 0

    step_install_core(ui, port=args.port)
    step_optional_media(ui, report)
    ts_info = step_tailscale(ui, port=args.port)
    pub_info = step_public_server(ui, port=args.port)
    step_summary(ui, port=args.port, ts_info=ts_info, pub_info=pub_info)
    return 0


if __name__ == "__main__":
    sys.exit(main())
