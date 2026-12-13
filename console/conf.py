"""路径/端口/配置读写/审计日志 —— 全进程共享的地基。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
"""
import json
import os
import tempfile
import threading
import time

BASE_DIR = os.path.dirname(os.path.abspath(__file__))

STATIC_DIR = os.path.join(BASE_DIR, "static")

TEMPLATE_DIR = os.path.join(BASE_DIR, "templates")

DATA_DIR = os.path.join(BASE_DIR, "data")

DEFAULT_PORT = 8390

DEFAULT_VNC_PORT = 5900

DEFAULT_BIND = "127.0.0.1"      # 只听回环; 外网访问走 lan_forward.py 镜像

AUTH_FILE = os.path.join(DATA_DIR, "auth.json")

SECRET_FILE = os.path.join(DATA_DIR, ".secret")

AUDIT_FILE = os.path.join(DATA_DIR, "audit.log")

CONFIG_FILE = os.path.join(DATA_DIR, "config.json")

DEFAULT_CONFIG = {"typeMode": "auto", "typeBatch": 80, "typeDelayMs": 20,
                  "volume": 100, "brightness": 100, "themeAcc": "#4da3ff",
                  # 自定义背景: 面板透明度 / 底图暗化 / 模糊(见 render() 注入的 CSS)
                  "bgTrans": 35, "bgDim": 45, "bgBlur": 0,
                  # 声音去向: pc=电脑也响(默认) / silent=只发手机(电脑静音, 走虚拟输出)
                  "audioOut": "pc",
                  # 进"模拟输出"前的电脑音量, 切回来时恢复(见 _restore_pre_silent_volume)
                  "preSilentVol": None,
                  # 主页各信息面板的折叠状态: {卡片id: true=已折叠}。
                  # 存服务端(而不是 localStorage)是为了换设备也一致 —— 和主题色/
                  # 背景一样属于"这台电脑的偏好"。
                  "collapsed": {},
                  # 端口也归配置管(命令行 --port / 环境变量 MEOW_PORT 优先级更高):
                  # port = 控制台对外端口; vncPort = x11vnc 的内部 RFB 端口。
                  "port": DEFAULT_PORT, "vncPort": DEFAULT_VNC_PORT,
                  # 按窗口类名记住用户选过的投递方式。VSCode 这类"类名是 code、
                  # 但编辑器里 Ctrl+V 正常、集成终端里不行"的应用, 光看类名分不出来,
                  # 只能靠"用户手动选一次 -> 按类名记住"。
                  "modeByClass": {}}

_cfg_lock = threading.RLock()

_cfg_mtime = -1

_cfg_data = dict(DEFAULT_CONFIG)

def load_config():
    global _cfg_mtime, _cfg_data
    with _cfg_lock:
        try:
            mt = os.stat(CONFIG_FILE).st_mtime_ns
        except OSError:
            return dict(_cfg_data)
        if mt == _cfg_mtime:
            return dict(_cfg_data)
        try:
            with open(CONFIG_FILE) as f:
                d = json.load(f)
            if isinstance(d, dict):
                merged = dict(DEFAULT_CONFIG)
                for k in DEFAULT_CONFIG:
                    if k in d and d[k] is not None:
                        merged[k] = d[k]
                _cfg_data = merged
        except (OSError, ValueError) as e:
            audit("cfg", f"读取 config.json 失败(沿用旧值): {e}")
        _cfg_mtime = mt
        return dict(_cfg_data)

def save_config(patch):
    global _cfg_mtime, _cfg_data
    with _cfg_lock:
        d = load_config()
        for k, v in (patch or {}).items():
            if k in DEFAULT_CONFIG and v is not None:
                d[k] = v
        tmp_path = None
        try:
            fd, tmp_path = tempfile.mkstemp(
                prefix=".config.", suffix=".tmp", dir=os.path.dirname(CONFIG_FILE))
            with os.fdopen(fd, "w") as f:
                json.dump(d, f, ensure_ascii=False, indent=2)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp_path, CONFIG_FILE)
            tmp_path = None
        except OSError as e:
            return False, str(e), d
        finally:
            if tmp_path:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass
        # Read-modify-write is serialized, and replacement makes readers see either
        # the old complete JSON or the new complete JSON, never a partially written file.
        try:
            _cfg_mtime = os.stat(CONFIG_FILE).st_mtime_ns
        except OSError:
            _cfg_mtime = -1
        _cfg_data = d
        return True, "ok", d

def _resolve_port(cli, env_key, cfg_key, default, lo=1024, hi=65535):
    """端口: 命令行 > 环境变量 > config.json > 默认值。值不合法就退回默认。"""
    for v in (cli, os.environ.get(env_key, "")):
        v = (v or "").strip()
        if v:
            try:
                n = int(v)
                if lo <= n <= hi:
                    return n
            except ValueError:
                pass
    try:
        n = int(load_config().get(cfg_key))
        if lo <= n <= hi:
            return n
    except (TypeError, ValueError):
        pass
    return default

def audit(action, detail=""):
    line = f"{time.strftime('%Y-%m-%d %H:%M:%S')} {action} {detail}".rstrip()
    try:
        with open(AUDIT_FILE, "a") as f:
            f.write(line + "\n")
    except OSError:
        pass
    print(f"[audit] {line}", flush=True)

def ensure_config():
    """第一次启动时落一份带默认值的 config.json。

    不写的话要等"用户改了某个设置"才出现 —— 新机器上想改端口/看有哪些配置
    就得先猜文件名。写一份出来, 打开就能看懂有什么可调(注释在 README 里)。
    """
    if os.path.exists(CONFIG_FILE):
        return
    save_config({})

VENDOR_DIR = os.path.realpath(os.path.join(STATIC_DIR, "vendor")) + os.sep

BUILT_BUNDLE = os.path.realpath(
    os.path.join(STATIC_DIR, "vendor", "novnc-bundle.js"))

_GZIP_OK = ("text/", "application/json", "image/svg+xml")
