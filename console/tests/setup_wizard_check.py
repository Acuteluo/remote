#!/usr/bin/env python3
"""模拟测试 scripts/setup_wizard.py 的全流程（从零自检、Tailscale 绑定自启、公网端口检测重试/跳过、网址汇总）。"""
import http.server
import json
import os
import socket
import subprocess
import sys
import threading
from types import SimpleNamespace

REPO_DIR = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(REPO_DIR, "scripts"))

import setup_wizard as sw  # noqa: E402


class FakeUI(sw.UI):
    def __init__(self, answers):
        self._answers = list(answers)
        self.logs = []
        super().__init__(
            input_fn=self._next_input,
            print_fn=lambda m="": self.logs.append(m),
            auto_yes=False,
        )

    def _next_input(self, prompt=""):
        self.logs.append(prompt)
        if not self._answers:
            raise EOFError("no more scripted answers")
        return self._answers.pop(0)


def test_parse_tailscale_status():
    raw = json.dumps({
        "BackendState": "Running",
        "Self": {
            "ID": "n1234567890",
            "HostName": "ubuntu-pc",
            "DNSName": "ubuntu-pc.tailnet.ts.net.",
            "TailscaleIPs": ["100.88.77.66", "fd7a:115c:a1e0::1"],
        },
    })
    info = sw.parse_tailscale_status(raw)
    assert info["running"] is True
    assert info["ip"] == "100.88.77.66"
    assert info["dns"] == "ubuntu-pc.tailnet.ts.net"
    assert info["node_id"] == "n1234567890"
    assert info["hostname"] == "ubuntu-pc"


def test_tailscale_bind_and_autostart():
    calls = []
    status_calls = [0]

    def fake_exec(cmd, check=False, capture=True, timeout=30):
        calls.append(cmd)
        if cmd[:2] == ["systemctl", "is-enabled"]:
            return SimpleNamespace(returncode=1, stdout="disabled", stderr="")
        if cmd[:2] == ["systemctl", "is-active"]:
            return SimpleNamespace(returncode=3, stdout="inactive", stderr="")
        if cmd[:3] == ["tailscale", "status", "--json"]:
            status_calls[0] += 1
            if status_calls[0] == 1:
                return SimpleNamespace(returncode=0, stdout=json.dumps({"BackendState": "NeedsLogin", "Self": {}}), stderr="")
            return SimpleNamespace(
                returncode=0,
                stdout=json.dumps({
                    "BackendState": "Running",
                    "Self": {
                        "ID": "node-abc123",
                        "HostName": "my-host",
                        "DNSName": "my-host.tail123.ts.net.",
                        "TailscaleIPs": ["100.64.0.10"],
                    },
                }),
                stderr="",
            )
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    orig_which = sw.shutil.which
    sw.shutil.which = lambda name: "/usr/bin/tailscale" if name == "tailscale" else orig_which(name)
    try:
        ui = FakeUI(["y", "y"])  # 确认绑定、确认开启 tailscale serve
        info = sw.step_tailscale(ui, 8390, exec_fn=fake_exec)
    finally:
        sw.shutil.which = orig_which

    assert info["running"] is True
    assert info["node_id"] == "node-abc123"
    assert ["sudo", "systemctl", "enable", "--now", "tailscaled"] in calls
    assert ["sudo", "tailscale", "up"] in calls
    assert ["sudo", "tailscale", "serve", "--bg", "8390"] in calls


def test_public_server_retry_and_skip():
    # 场景1: 输入非法 IP -> 重输合法 IP -> 选模式1 -> 确认放行 -> 第1次失败 -> 选 r 重试 -> 第2次通过
    probes = [(False, "连接超时"), (True, "端口 8390 连通正常 (HTTP 200)")]
    ui = FakeUI(["y", "bad ip!", "1.2.3.4", "1", "", "r", ""])
    res = sw.step_public_server(ui, 8390, probe_fn=lambda h, p: probes.pop(0))
    assert res == {"public_ip": "1.2.3.4", "verified": True, "mode": "direct"}

    # 场景2: 第1次失败 -> 选 s 跳过
    ui2 = FakeUI(["y", "5.6.7.8", "1", "", "s"])
    res2 = sw.step_public_server(ui2, 8390, probe_fn=lambda h, p: (False, "Connection refused"))
    assert res2 == {"public_ip": "5.6.7.8", "verified": False, "mode": "direct"}


def test_real_tcp_http_probe():
    class HealthHandler(http.server.BaseHTTPRequestHandler):
        def do_GET(self):
            self.send_response(200 if self.path == "/api/health" else 404)
            self.end_headers()
            self.wfile.write(b"ok")

        def log_message(self, *args):
            pass

    srv = http.server.HTTPServer(("127.0.0.1", 0), HealthHandler)
    port = srv.server_address[1]
    t = threading.Thread(target=srv.serve_forever, daemon=True)
    t.start()
    try:
        ok, msg = sw.probe_tcp_http("127.0.0.1", port, timeout=2.0)
        assert ok is True and "HTTP 200" in msg, (ok, msg)

        # 关闭的端口应失败
        s = socket.socket()
        s.bind(("127.0.0.1", 0))
        closed_port = s.getsockname()[1]
        s.close()
        ok2, _ = sw.probe_tcp_http("127.0.0.1", closed_port, timeout=1.0)
        assert ok2 is False
    finally:
        srv.shutdown()
        srv.server_close()


def test_client_urls():
    urls = sw.build_client_urls(
        8390,
        ["192.168.1.10"],
        {"running": True, "ip": "100.64.0.10", "dns": "pc.tail.ts.net"},
        {"public_ip": "1.2.3.4", "mode": "direct", "verified": True},
    )
    flat = [u for _, u in urls]
    assert "https://pc.tail.ts.net/" in flat
    assert "http://100.64.0.10:8390/" in flat
    assert "http://192.168.1.10:8390/" in flat
    assert "http://1.2.3.4:8390/" in flat
    assert "http://127.0.0.1:8390/" in flat


def test_launcher_check_only():
    r = subprocess.run(
        ["bash", os.path.join(REPO_DIR, "setup.sh"), "--check-only"],
        capture_output=True, text=True, timeout=20,
    )
    assert r.returncode == 0, r.stderr
    assert "环境自检" in r.stdout


def main():
    test_parse_tailscale_status()
    test_tailscale_bind_and_autostart()
    test_public_server_retry_and_skip()
    test_real_tcp_http_probe()
    test_client_urls()
    test_launcher_check_only()
    print("PASS setup_wizard_check: self-check, Tailscale bind/autostart, public IP retry/skip, and URLs")
    return 0


if __name__ == "__main__":
    sys.exit(main())
