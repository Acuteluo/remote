"""离线回归：临时 HOME，模拟 ECS 和 Tailscale，不触碰真实网络。"""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import meow_relay as relay

with tempfile.TemporaryDirectory() as tmp, patch.dict(os.environ, HOME=tmp):
    root = Path(tmp)
    relay.DATA = root / "data"
    with patch.object(relay, "counters", side_effect=AssertionError):
        assert relay.traffic_snapshot()["disabled"]
    with patch("builtins.input", side_effect=["ecs.example", "", "2222", "0.45", "41000"]):
        c = relay.configure(None, True)
    assert c["port"] == 2222 and c["price"] == 0.45
    assert c["udp"] == 41000
    assert "StrictHostKeyChecking=yes" in relay.ssh(c)
    fake = root / "tailscale"
    fake.write_text('''#!/bin/sh
echo "$@" >> "$HOME/calls"
if [ "$1" = debug ] && [ "$2" = prefs ]; then
    cat "$HOME/prefs"
fi
''')
    fake.chmod(0o700)
    (root / "prefs").write_text('{"RelayServerPort":0}')
    run = subprocess.run

    def local(args, **kw):
        if args[0] == "ssh":
            assert args[-1] == "sh -se"
            kw["input"] = kw["input"].replace("/sys/class/net/eth0/", "/sys/class/net/lo/")
            return run(["sh", "-se"], env=dict(os.environ, PATH=tmp + ":" + os.environ["PATH"]), **kw)
        return run(args, **kw)

    with patch.object(subprocess, "run", local):
        relay.provision(c)
        relay.provision(c)
    auth = (root / ".ssh/authorized_keys").read_text().strip()
    assert auth.startswith('restrict,command="cat ') and auth.count("ssh-ed25519") == 1
    assert "set --relay-server-port=41000" in (root / "calls").read_text()
    (root / "calls").write_text("")
    (root / "prefs").write_text('{"RelayServerPort":41000}')
    with patch.object(subprocess, "run", local):
        relay.provision(c)
    assert "set --relay-server-port=41000" not in (root / "calls").read_text()
    (root / "calls").write_text("")
    (root / "prefs").write_text('{"RelayServerPort":12345}')
    with patch.object(subprocess, "run", local):
        relay.provision(c)
    assert "set --relay-server-port=41000" in (root / "calls").read_text()
    relay.save(c)
    assert relay.load() == c
    with patch.object(relay, "counters", return_value=(100, 200)):
        assert relay.traffic_snapshot()["today_tx"] == 0
        relay.save(dict(c, host="other.example"))
        assert relay.traffic_snapshot()["total_tx"] == 0
        assert len(list(relay.DATA.glob("traffic-*.json"))) == 2
        relay.save(dict(c, enabled=False))
        assert relay.traffic_snapshot()["disabled"]
    for invalid in (dict(port=0), dict(host="-oProxyCommand"), dict(interface="eth0;echo")):
        try:
            relay.validate(dict(c, **invalid))
        except ValueError:
            continue
        raise AssertionError(invalid)
status = {
    "Version": "1.86.0",
    "BackendState": "Running",
    "CurrentTailnet": {"Name": "example.ts.net"},
    "TailscaleIPs": ["100.64.0.2"],
}
assert relay.node(status, "test-node") == ("100.64.0.2", "example.ts.net", "1.86.0")
for invalid_status in (
    dict(status, Version="1.85.9"),
    dict(status, BackendState="NeedsLogin"),
):
    try:
        relay.node(invalid_status, "test-node")
    except ValueError:
        continue
    raise AssertionError(invalid_status)
desktop = dict(status, TailscaleIPs=["100.64.0.1"])
with patch("shutil.which", return_value="/mock/tailscale"), patch.object(
    subprocess, "check_output", return_value=json.dumps(desktop)
), patch.object(relay, "remote", return_value="interface=ens3\n" + json.dumps(status)), patch(
    "builtins.input", return_value=""
):
    grant = relay.inspect_nodes(c)
    assert c["interface"] == "ens3" and c["key"].endswith(relay.identity(c))
    assert grant == {"src": ["100.64.0.1"], "dst": ["100.64.0.2"], "app": {"tailscale.com/cap/relay": []}}
    with patch.object(relay, "remote", return_value="interface=ens3\n" + json.dumps(
        dict(status, CurrentTailnet={"Name": "another"})
    )):
        try:
            relay.inspect_nodes(c)
        except ValueError:
            pass
        else:
            raise AssertionError("跨网络应拒绝部署")

for manager, choice, expected in [
    ("unknown", "y", None), ("ufw", "", None), ("ufw", "y", "ufw allow in on ens3"),
    ("firewalld public", "y", "--permanent --zone=public"),
]:
    with patch.object(relay, "remote", side_effect=[manager, "ok"]) as remote, patch(
        "builtins.input", return_value=choice
    ):
        relay.firewall(c)
        assert remote.call_count == (2 if expected else 1)
        if expected:
            command = remote.call_args[0][1]
            assert expected in command and "41000" in command and "reload" not in command
print("PASS relay")
