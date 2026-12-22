#!/usr/bin/env python3
"""输入排队超时与重试语义回归检查；不调用 X11 或真实输入工具。"""
import importlib.util
import os
import sys
import threading
import time
from unittest.mock import patch

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, ROOT)
spec = importlib.util.spec_from_file_location('queue_check_server', os.path.join(ROOT, 'server.py'))
s = importlib.util.module_from_spec(spec)
spec.loader.exec_module(s)

# 输入排队/剪贴板恢复已经拆到 xinput.py(剪贴板实现在 clip.py)。**补丁必须打在状态真正
# 所在的模块上** —— 打在 server 上只是给它加了个同名影子副本, 被测代码根本不会读到,
# 这种"假通过"比测试失败更危险。
import xinput  # noqa: E402

started, release, late = threading.Event(), threading.Event(), []
def slow():
    started.set()
    release.wait(2)
    return True, 'ok'

with patch.object(xinput, '_XIN_MAX_WAIT', 0.05):
    first = threading.Thread(target=lambda: xinput._xin_submit(slow, 1))
    first.start()
    assert started.wait(1)
    result = xinput._xin_submit(lambda: late.append('unexpected'), 1)
    assert not result[0] and '取消' in result[1], result
    release.set()
    first.join(1)
    done = xinput._xin_submit(lambda: (True, 'barrier'), 1)
    assert done[0] and not late
print('PASS expired pending input never executes later')

# deliver_text/type_text 仍在 server.py, 它们按模块全局查找 _resolve_mode/_paste_raw
# (这两个名字是从 xinput 导入到 server 命名空间的), 所以这里 patch server 是对的。
with patch.object(s, '_resolve_mode', return_value='paste'), patch.object(s, 'type_text', return_value=(True, 'ok')) as fallback:
    with patch.object(s, '_paste_raw', return_value=xinput.InputResult(False, '送达状态未知')):
        assert not s.deliver_text('test')[0]
        fallback.assert_not_called()
    with patch.object(s, '_paste_raw', return_value=xinput.InputResult(False, 'clipboard unavailable', retry_safe=True)):
        assert s.deliver_text('test')[0]
        fallback.assert_called_once_with('test')
print('PASS uncertain delivery is not duplicated; pre-delivery failure can fall back')

with patch.object(xinput, '_clip_original', ''), patch.object(xinput, 'clip_set', return_value=(True, 'ok')) as put:
    assert xinput._restore_clip_job()[0]
    put.assert_called_once_with('')
print('PASS empty clipboard is restored')
with patch.object(xinput, '_clip_generation', 2), patch.object(xinput, '_clip_original', 'original'), patch.object(xinput, 'clip_set') as put:
    assert xinput._restore_clip_job(1)[0]
    put.assert_not_called()
    assert xinput._clip_original == 'original'
print('PASS stale clipboard restore does not replace newer input')
with patch.object(xinput, '_clip_restore_timer') as timer, patch.object(xinput, 'clip_set', return_value=(True, 'ok')) as put:
    old_generation = xinput._clip_generation
    assert xinput._set_clip_persistent('chosen')[0]
    timer.cancel.assert_called_once()
    assert xinput._clip_generation == old_generation + 1
    put.assert_called_once_with('chosen')
print('PASS explicit clipboard write cancels pending automatic restore')

# 短纯 ASCII 在 auto/term 模式下直走 type, 绝不在 IDE 内置终端/网页终端/未识别终端里发 Ctrl+V(^V)
with patch.object(xinput, 'load_config', return_value={'modeByClass': {'gnome-terminal': 'term'}}):
    with patch.object(xinput, '_focus_info', return_value=('antigravity', 'antigravity', 'terminal')):
        assert xinput._resolve_mode('auto', 'ls -la') == 'type'
        assert xinput._resolve_mode('auto', '你好') == 'term'
    with patch.object(xinput, '_focus_info', return_value=('antigravity', 'antigravity', 'editor')):
        assert xinput._resolve_mode('auto', 'ls -la') == 'type'
        assert xinput._resolve_mode('auto', '你好') == 'paste'
        assert xinput._resolve_mode('paste', 'ls -la') == 'paste'
    with patch.object(xinput, '_focus_info', return_value=('gnome-terminal', 'gnome-terminal-', 'bash')):
        assert xinput._resolve_mode('auto', 'git status') == 'type'
        assert xinput._resolve_mode('auto', '你好') == 'term'
    with patch.object(xinput, '_focus_info', return_value=('com.mitchellh.ghostty', 'ghostty', 'zsh')):
        assert xinput._resolve_mode('auto', '你好') == 'term'
    with patch.object(xinput, '_focus_info', return_value=('custom', 'custom', '终端')):
        assert xinput._resolve_mode('auto', '你好') == 'term'
print('PASS plain ASCII uses direct typing without Ctrl+V and modern terminals are detected')
xinput._XIN_Q.put(None)
