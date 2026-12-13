#!/usr/bin/env python3
"""X11 启动晚于控制台时，输入环境必须能自动恢复。"""
import importlib.util
import os
from types import SimpleNamespace
from unittest.mock import patch

SERVER = os.path.join(os.path.dirname(__file__), "..", "server.py")
spec = importlib.util.spec_from_file_location("meow_console", SERVER)
server = importlib.util.module_from_spec(spec)
spec.loader.exec_module(server)

# 环境探测已拆到 xenv.py: 状态(_session_env)和 glob 都在那个模块里, 所以要 patch 它。
import xenv
xenv._session_env = {"DBUS_SESSION_BUS_ADDRESS": "unix:path=/run/user/1000/bus"}
with patch.object(xenv.subprocess, "run", return_value=SimpleNamespace(stdout="")), \
     patch.object(xenv.os.path, "isdir", return_value=True), \
     patch.object(xenv.glob, "glob", side_effect=[[], ["/tmp/.X11-unix/X0"]]):
    first = server.session_env()
    assert not first.get("DISPLAY")
    assert not xenv._session_env.get("DISPLAY")
    second = server.session_env()
    assert second["DISPLAY"] == ":0"
    assert server.x_env()["DISPLAY"] == ":0"

print("PASS: X11 就绪后重新探测 DISPLAY，输入环境自动恢复")
