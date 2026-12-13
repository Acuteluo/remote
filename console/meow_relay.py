"""本机中继配置和网卡计数。只有命令行 deploy 会修改 ECS。"""
import argparse
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import threading
import time

DATA = Path(__file__).resolve().parent / "data"
_TRAFFIC_LOCK = threading.Lock()
_TRAFFIC_CACHE = {"at": 0.0, "val": None}


def validate(c):
    if not isinstance(c, dict):
        raise ValueError("配置必须为 JSON 对象")
    for field, pattern in (("host", r"[a-zA-Z0-9][a-zA-Z0-9.-]*"),
                           ("user", r"[a-zA-Z_][a-zA-Z0-9_.-]*"),
                           ("interface", r"[a-zA-Z0-9_][a-zA-Z0-9_.-]*")):
        if not re.fullmatch(pattern, c.get(field, "")):
            raise ValueError("无效字段 " + field)
    for name in ("port", "udp"):
        if type(c.get(name)) is not int or not 1 <= c[name] <= 65535:
            raise ValueError("端口应为 1 到 65535")
    price = c.get("price")
    if type(price) not in (int, float) or not 0 <= price <= 1000000:
        raise ValueError("单价应为非负有限数，最高 1000000")
    if type(c.get("enabled")) is not bool or not isinstance(c.get("key"), str) or not c["key"]:
        raise ValueError("请检查 enabled 和 key")
    return c


def load():
    try:
        c = json.loads((DATA / "relay.json").read_text())
    except FileNotFoundError:
        return None
    if isinstance(c, dict):
        c.setdefault("interface", "eth0")
        c.setdefault("udp", 40000)
    return validate(c)


def write_json(path, data):
    DATA.mkdir(mode=0o700, exist_ok=True)
    with tempfile.NamedTemporaryFile(dir=DATA, mode="w", delete=False) as f:
        json.dump(data, f, indent=2)
    os.replace(f.name, path)


def save(c):
    write_json(DATA / "relay.json", validate(c))


def identity(c):
    return hashlib.sha256(f"{c['user']}@{c['host']}:{c['port']}/{c['interface']}".encode()).hexdigest()[:20]


def state_path(c):
    # 本机迁移标记只在原服务器上沿用旧统计。
    if c.get("legacy_id") == identity(c):
        return DATA / "traffic.json"
    return DATA / ("traffic-" + identity(c) + ".json")


def ssh(c, admin=False, reuse=False):
    args = ["ssh", "-T", "-p", str(c["port"]), "-o", "ConnectTimeout=5",
            "-o", "ForwardAgent=no", "-o", "ClearAllForwardings=yes"]
    if reuse and not admin:
        # 设置面板每 5 秒刷新。仅复用同一服务器、同一统计密钥的连接。
        tag = hashlib.sha256(c["key"].encode()).hexdigest()[:12]
        socket = Path.home() / ".ssh" / f"meow-{identity(c)}-{tag}"
        args += ["-o", f"ControlPath={socket}", "-o", "ControlMaster=auto", "-o", "ControlPersist=120"]
    else:
        args += ["-o", "ControlPath=none"]
    if not admin:
        args += ["-F", "/dev/null", "-o", "StrictHostKeyChecking=yes", "-o", "BatchMode=yes",
                 "-o", "IdentitiesOnly=yes", "-o", "IdentityAgent=none", "-i", os.path.expanduser(c["key"])]
    return args + [c["user"] + "@" + c["host"]]


def counters(c, reuse=False):
    try:
        if not Path(c["key"]).expanduser().is_file():
            return None
        result = subprocess.run(ssh(c, reuse=reuse), stdin=subprocess.DEVNULL, capture_output=True,
                                timeout=8, check=True, text=True)
        rx, tx = result.stdout.split()[:2]
        if rx.isdecimal() and tx.isdecimal():
            return int(rx), int(tx)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    return None


def increment(current, previous):
    # 首次读数只建基线，之后网卡重置时从零重新计。
    if previous is None:
        return 0
    return current - previous if current >= previous else current


def traffic_snapshot():
    """服务器出/入流量与今日用量。计数器重启会归零, 用 last_* 做增量累加。"""
    with _TRAFFIC_LOCK:
        try:
            cfg = load()
        except (OSError, ValueError, TypeError):
            return {"ok": False, "err": "请检查 relay.json"}
        if not cfg or not cfg["enabled"]:
            return {"ok": False, "disabled": True}
        state = state_path(cfg)
        if _TRAFFIC_CACHE.get("cfg") != cfg:
            _TRAFFIC_CACHE.update(cfg=cfg, val=None)
        now = time.time()
        if _TRAFFIC_CACHE["val"] is not None and now - _TRAFFIC_CACHE["at"] < 3:
            return _TRAFFIC_CACHE["val"]
        cur = counters(cfg, reuse=True)
        if not cur:
            val = {"ok": False, "err": "无法读取服务器流量"}
            _TRAFFIC_CACHE.update({"at": now, "val": val})
            return val
        rx, tx = cur
        day = time.strftime("%Y-%m-%d", time.localtime(now))
        st = {"day": day, "day_tx": 0, "day_rx": 0, "total_tx": 0, "total_rx": 0,
              "last_tx": None, "last_rx": None, "last_seen": None}
        try:
            with open(state) as f:
                st.update(json.load(f) or {})
        except (OSError, ValueError):
            pass
        if st.get("day") != day:
            st["day"] = day
            st["day_tx"] = st["day_rx"] = 0
        dtx = increment(tx, st["last_tx"])
        drx = increment(rx, st["last_rx"])
        st["day_tx"] += dtx
        st["day_rx"] += drx
        st["total_tx"] += dtx
        st["total_rx"] += drx
        ls = st.get("last_seen")
        dt = (now - ls) if isinstance(ls, (int, float)) and now > ls else 0
        rate = (dtx * 8.0 / dt / 1000.0) if dt >= 1 else 0.0
        st["last_tx"], st["last_rx"], st["last_seen"] = tx, rx, now
        try:
            write_json(state, st)
        except OSError:
            pass
        val = {"ok": True, "day": day,
               "today_tx": st["day_tx"], "today_rx": st["day_rx"],
               "total_tx": st["total_tx"], "total_rx": st["total_rx"],
               "rate_kbps": round(rate, 1), "price": cfg["price"],
               "today_cost": round(st["day_tx"] / (1024 ** 3) * cfg["price"], 3)}
        _TRAFFIC_CACHE.update(at=now, val=val, raw=cur)
        return val


def sample_traffic():
    """采样线程独占计数读取。原始计数和配置仅在本机用于区分服务器与重置。"""
    snapshot = traffic_snapshot()
    if not snapshot.get("ok"):
        return None, snapshot, None
    return _TRAFFIC_CACHE["cfg"], snapshot, _TRAFFIC_CACHE["raw"]


def configure(old, deploy):
    """重新运行时保留原值。切换机器时不复用原来的部署密钥。"""
    c = dict(old or {})

    def ask(name, title, default, cast=str):
        value = input(f"{title} [{c.get(name, default)}]：").strip()
        c[name] = cast(value or c.get(name, default))

    ask("host", "ECS 公网 IPv4 或域名", "")
    ask("user", "SSH 用户", "root")
    ask("port", "SSH 端口", 22, int)
    ask("price", "出站单价（元/GiB）", 0.8, float)
    if deploy:
        ask("udp", "中继 UDP 端口", 40000, int)
    c.setdefault("interface", "eth0")
    c.setdefault("udp", 40000)
    if deploy:
        c["key"] = "~/.ssh/meow-relay-" + identity(c)
    else:
        if old and identity(old) != identity(c):
            c.pop("key", None)
        ask("key", "现有受限统计私钥", "~/.ssh/meow_traffic")
    c["enabled"] = True
    return validate(c)


def node(status, label):
    version = status.get("Version", "").split("-")[0]
    if not re.fullmatch(r"\d+\.\d+(?:\.\d+)?", version) or tuple(map(int, version.split("."))) < (1, 86):
        raise ValueError(f"{label}需安装 Tailscale 1.86 或更新版本")
    tailnet = (status.get("CurrentTailnet") or {}).get("Name")
    ip = next((v for v in status.get("TailscaleIPs") or [] if "." in v), None)
    if status.get("BackendState") != "Running" or not tailnet or not ip or (status.get("Self") or {}).get("Online") is False:
        raise ValueError(f"{label}请启动 Tailscale 并完成登录")
    return str(ipaddress.IPv4Address(ip)), tailnet, version


def remote(c, script):
    return subprocess.check_output(ssh(c, admin=True) + ["sh -se"], input=script, text=True).strip()


def inspect_nodes(c):
    if not shutil.which("tailscale"):
        raise ValueError("电脑未安装 Tailscale")
    local = json.loads(subprocess.check_output(["tailscale", "status", "--json"], text=True))
    src, network, version = node(local, "电脑")
    # 第一行固定为出口网卡，iproute2 不可用时留空，允许手填。
    result = remote(c, r"""
command -v tailscale >/dev/null || { echo 'ECS 未安装 Tailscale' >&2; exit 1; }
iface=$(ip -4 route get 1.1.1.1 2>/dev/null | awk '{for(i=1;i<NF;i++) if($i=="dev") {print $(i+1);exit}}')
printf 'interface=%s\n' "$iface"
tailscale status --json
""")
    first, _, status = result.partition("\n")
    server = json.loads(status)
    dst, other, remote_version = node(server, "ECS")
    # 新版本优先比较稳定标识，兼容只有 Name 的旧客户端。
    ids = [item["CurrentTailnet"].get("StableID") for item in (local, server)]
    if all(ids):
        network, other = ids
    if network != other or src == dst:
        raise ValueError("电脑与 ECS 必须是同一 Tailscale 网络中的两个不同节点")
    print(f"Tailscale 已登录同一网络：电脑 {version} ({src})，ECS {remote_version} ({dst})")
    detected = first.partition("interface=")[2]
    if detected in ("lo", "tailscale0"):
        detected = ""
    c["interface"] = input(f"统计网卡 [{detected or '未识别，请填写'}]：").strip() or detected
    validate(c)
    c["key"] = "~/.ssh/meow-relay-" + identity(c)
    return {"src": [src], "dst": [dst], "app": {"tailscale.com/cap/relay": []}}


def firewall(c):
    """只处理已启用的管理器，不启动防火墙，不重载其他规则。"""
    prefix = "" if c["user"] == "root" else "sudo -n "
    iface, port = c["interface"], c["udp"]
    probe = remote(c, f"""
export LC_ALL=C
if {prefix}firewall-cmd --state 2>/dev/null | grep -qx running; then
    zone=$({prefix}firewall-cmd --get-zone-of-interface={iface} 2>/dev/null || true)
    case "$zone" in ''|'no zone') zone=$({prefix}firewall-cmd --get-default-zone);; esac
    echo "firewalld $zone"
elif {prefix}ufw status 2>/dev/null | grep -qx 'Status: active'; then
    echo ufw
else
    echo unknown
fi
""")
    if probe == "ufw":
        command = f"{prefix}ufw allow in on {iface} to any port {port} proto udp"
        target = f"UFW 网卡 {iface}"
    elif re.fullmatch(r"firewalld [a-zA-Z0-9_.-]+", probe):
        zone = probe.split()[1]
        target = f"firewalld 区域 {zone}"
        command = ""
        for mode in ("", "--permanent "):
            cmd = f"{prefix}firewall-cmd {mode}--zone={zone}"
            command += f"{cmd} --query-port={port}/udp || {cmd} --add-port={port}/udp\n"
    else:
        print(f"未发现可管理的活动防火墙，未修改规则。请核对 ECS 入站 UDP {port}。")
        return
    if input(f"允许在 {target} 对所有来源放行 UDP {port}（已有规则不重复添加）？[y/N] ").lower() != "y":
        print("未修改系统防火墙，请自行核对。")
        return
    print(remote(c, command))
    print(f"{target} 已处理 UDP {port}，仍需核对云安全组。")


def provision(c):
    """只接受专用新密钥，避免把已有管理员公钥误当作只读密钥。"""
    key = Path(c["key"]).expanduser()
    key.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if not key.exists():
        subprocess.run(["ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-f", str(key)], check=True)
    public = subprocess.check_output(["ssh-keygen", "-y", "-f", str(key)], text=True).split()
    if public[0] != "ssh-ed25519" or not re.fullmatch(r"[A-Za-z0-9+/=]+", public[1]):
        raise ValueError("需要 Ed25519 专用密钥")
    base = "/sys/class/net/" + c["interface"] + "/statistics/"
    command = f"cat {base}rx_bytes {base}tx_bytes"
    line = f'restrict,command="{command}" ssh-ed25519 {public[1]} meow-traffic'
    # 配置值已按白名单校验。管理员登录只用于这次部署，不保存密码。
    sudo = "" if c["user"] == "root" else "sudo -n "
    script = f"""set -eu
umask 077
{command} >/dev/null
tailscale status >/dev/null
mkdir -p "$HOME/.ssh"
cd "$HOME/.ssh"
if [ -f authorized_keys ] && grep -Fq '{public[1]}' authorized_keys; then
    grep -Fxq '{line}' authorized_keys || {{ echo '公钥已有其他用途，停止部署' >&2; exit 1; }}
else
    printf '\n%s\n' '{line}' >> authorized_keys
fi
if tailscale debug prefs 2>/dev/null | grep -Eq '"RelayServerPort"[[:space:]]*:[[:space:]]*{c['udp']}([^0-9]|$)'; then
    echo '中继端口已配置，跳过'
else
    {sudo}tailscale set --relay-server-port={c['udp']}
    echo '已设置中继端口'
fi
"""
    subprocess.run(ssh(c, admin=True) + ["sh -se"], input=script, text=True, check=True)


def main():
    parser = argparse.ArgumentParser(description="个人中继和服务器流量配置")
    parser.add_argument("action", choices=["deploy", "configure", "check", "disable"])
    action = parser.parse_args().action
    old = load()
    if action == "disable":
        if old:
            save(dict(old, enabled=False))
        print("已关闭本机流量统计，中继配置不变。")
        return
    if action == "check":
        failed = old and old["enabled"] and counters(old) is None
        if old and old["enabled"]:
            print("统计读取失败，请检查 SSH 主机指纹和受限密钥" if failed else "统计读取成功")
        else:
            print("未启用统计")
        print("查看目标设备当前路径：direct 直连，peer-relay 自建中继，relay 公共中继", flush=True)
        subprocess.run(["tailscale", "status"], check=True)
        if failed:
            raise SystemExit(1)
        return
    deploy = action == "deploy"
    c = configure(old, deploy)
    if deploy:
        grant = inspect_nodes(c)
        print(f"将在 {c['user']}@{c['host']}:{c['port']} 添加受限统计公钥并设置 UDP {c['udp']} 中继。")
        if input("确认以上操作？[y/N] ").lower() != "y":
            return
        provision(c)
        print(f"请在云安全组放行 UDP {c['udp']}，将以下对象追加到 Tailscale 策略 grants 数组（已有则跳过）：")
        print(json.dumps(grant))
    sample = counters(c)
    if sample is None:
        raise SystemExit("读取网卡计数失败，本机原配置未变。请核对主机指纹和密钥；已执行的远端操作不会自动撤销。")
    if not old and (DATA / "traffic.json").exists() and not state_path(c).exists():
        if input("检测到旧统计。确定属于这台服务器并沿用？[y/N] ").lower() == "y":
            c["legacy_id"] = identity(c)
    if not state_path(c).exists():
        write_json(state_path(c), dict(last_rx=sample[0], last_tx=sample[1], last_seen=time.time()))
    if old != c:
        save(c)
    print("统计读取成功，个人配置已就绪。重新打开设置面板即可。")
    if deploy:
        firewall(c)
        print("手机用移动网络连接桌面后运行 ./install.sh --relay check，核对 peer-relay 端点。")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, TypeError, OSError, subprocess.SubprocessError, EOFError) as exc:
        raise SystemExit(f"操作失败：{exc}。如已部署，请核对远端公钥和中继端口。") from None
