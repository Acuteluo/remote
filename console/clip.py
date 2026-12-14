"""系统剪贴板读写(xclip 子进程 + 临时文件 + 超时回收)。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import os
import shutil
import subprocess
import time

from conf import DATA_DIR, audit
from xenv import x_env

_clip_procs = []

def _reap_clip():
    _clip_procs[:] = [p for p in _clip_procs if p.poll() is None]

def _decode_clip(raw):
    """猜剪贴板字节流的编码。

    远端程序往剪贴板里塞什么的都有: 现代 GTK/Qt 用 UTF8_STRING, 但老程序、
    终端里复制的、或者 Wine/Java 应用可能给的是 STRING(Latin-1) 甚至 GBK。
    一律按 UTF-8 解就会出乱码/替换符 —— 这就是"剪贴板偶尔乱码"。
    策略: UTF-8 优先(绝大多数), 失败再试中文环境最常见的遗留编码, 最后 latin-1
    兜底(至少不会整段变问号)。
    """
    if not raw:
        return ""
    for enc in ("utf-8", "gb18030", "big5"):
        try:
            s = raw.decode(enc)
        except UnicodeDecodeError:
            continue
        if "\ufffd" not in s:          # 解出来了但不能有替换符
            if enc != "utf-8":
                audit("clip", f"剪贴板按 {enc} 解码(非 UTF-8), {len(s)} 字")
            return s
    return raw.decode("latin-1")

def clip_get(timeout=3, selection="clipboard"):
    """读 X 选区; 失败返回 None。"""
    if not shutil.which("xclip"):
        return None
    env = x_env()
    ran_ok = False
    # 先明确要 UTF8_STRING; 选区持有者不认这个靶子时再退回默认(让 xclip 自己挑)
    for args in (["-target", "UTF8_STRING", "-o"], ["-o"]):
        try:
            r = subprocess.run(["xclip", "-selection", selection, *args],
                               env=env, capture_output=True, timeout=timeout)
        except (OSError, subprocess.SubprocessError):
            continue
        if r.returncode != 0:
            continue
        ran_ok = True
        # 空输出可能是"这个靶子不支持", 换下一个再试; 不空就用它
        if r.stdout:
            return _decode_clip(r.stdout)
    return "" if ran_ok else None      # 跑通了但没内容 = 剪贴板是空的

def clip_set(text, selection="clipboard"):
    """把文本写进 X 选区, 轮询确认真的生效。

    xclip 会 fork 一个子进程常驻持有选区 —— 必须把 stdout/stderr 指向 DEVNULL
    且不 wait, 否则管道不关, HTTP 请求会一直挂着。
    """
    if not shutil.which("xclip"):
        return False, "xclip 未安装"
    try:
        path = CLIP_TMP if selection == "clipboard" else CLIP_TMP + ".primary"
        with open(path, "w", encoding="utf-8") as f:
            f.write(text)
    except OSError as e:
        return False, str(e)
    _reap_clip()
    try:
        p = subprocess.Popen(["xclip", "-selection", selection, "-i", path],
                             env=x_env(), stdin=subprocess.DEVNULL,
                             stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                             start_new_session=True)
    except OSError as e:
        return False, str(e)
    _clip_procs.append(p)
    # xclip 需要短暂时间向 X11 声明选区所有权: 先让出 15ms 再读回确认,
    # 比立刻读空后再睡 70ms 平均快 3~4 倍(实测约 15~25ms 确认生效)。
    time.sleep(0.015)
    for _ in range(20):
        if clip_get(timeout=0.6, selection=selection) == text:
            return True, "ok"
        time.sleep(0.025)
    return False, "写入后读回不一致(远端可能有程序占着选区)"

CLIP_TMP = os.path.join(DATA_DIR, ".clipboard.tmp")
