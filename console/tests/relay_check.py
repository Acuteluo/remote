"""离线回归：临时 HOME，模拟 ECS 和 Tailscale，不触碰真实网络。"""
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
    with patch("builtins.input", side_effect=["ecs.example", "", "2222", "0.45", "eth0", "41000"]):
        c = relay.configure(None, True)
    assert c["port"] == 2222 and c["price"] == 0.45
    assert "StrictHostKeyChecking=yes" in relay.ssh(c)
    fake = root / "tailscale"
    fake.write_text('#!/bin/sh\necho "$@" >> "$HOME/calls"\n')
    fake.chmod(0o700)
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
print("PASS relay")
