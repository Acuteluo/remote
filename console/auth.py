"""凭据(盐+sha256)、登录限速、会话 token(HMAC 签名)。

从 server.py 拆出, 文本与顺序原样保留, 行为不变。
注意: SECRET/AUTH 是本模块状态, 其它模块请读 auth.AUTH, 不要在 import 时拷走。
"""
import hashlib
import hmac
import json
import os
import secrets
import threading
import time

from conf import AUTH_FILE, SECRET_FILE, audit

SESSION_TTL = 90 * 86400          # 90 天滑动过期

def load_auth():
    """auth.json: {"user": "...", "salt": "...", "hash": "<sha256(salt+password)>"}"""
    try:
        with open(AUTH_FILE) as f:
            return json.load(f)
    except (OSError, ValueError):
        return None

def init_auth_and_secret():
    """准备好会话密钥; 凭据有没有, 决定要不要走"首次设置"。

    **不再自动生成随机密码**(2026-09-16 改): 新机器第一次打开网页时,
    由使用者自己在页面上设账号密码 —— 不需要先看日志找随机串, 也不会
    把密码明文写进任何文件。想无人值守部署时, 可以用环境变量/命令行:
      MEOW_USER / MEOW_PASSWORD 有值 -> 直接用它生成 auth.json(不进设置页)
    已经设过凭据的机器完全不受影响。
    """
    if not os.path.exists(SECRET_FILE):
        with open(SECRET_FILE, "w") as f:
            f.write(secrets.token_hex(32))
        os.chmod(SECRET_FILE, 0o600)
    if load_auth() is not None:
        return
    # 无人值守: 环境变量给了完整凭据就直接落盘, 跳过设置页
    user = (os.environ.get("MEOW_USER") or "").strip()
    pw = os.environ.get("MEOW_PASSWORD")
    if user and pw:
        set_credentials(user, pw)
        audit("init", "凭据已由环境变量生成(跳过首次设置页)")

def set_credentials(user, pw):
    """写入凭据: 随机盐 + sha256(盐+密码)。**不存明文密码**。"""
    salt = secrets.token_hex(8)
    auth = {"user": user, "salt": salt,
            "hash": hashlib.sha256((salt + pw).encode()).hexdigest()}
    with open(AUTH_FILE, "w") as f:
        json.dump(auth, f)
    os.chmod(AUTH_FILE, 0o600)
    global AUTH
    AUTH = auth
    return auth

_setup_lock = threading.Lock()

def need_setup():
    """还没有凭据 -> 必须先走一次"首次设置"。"""
    return AUTH is None

def setup_credentials(user, pw):
    with _setup_lock:
        if not need_setup():
            return False
        set_credentials(user, pw)
        return True

_login_fails = {}                  # ip -> [count, lock_until]

_login_lock = threading.Lock()

def check_login(user, pw):
    # 还没设凭据时(AUTH 为 None)一律拒绝 —— 设置页是唯一入口
    if not AUTH:
        return False
    ok = (user == AUTH.get("user") and isinstance(pw, str) and hmac.compare_digest(
        hashlib.sha256((AUTH.get("salt", "") + pw).encode()).hexdigest(),
        AUTH.get("hash", "")))
    return ok

def change_password(old_pw, new_pw):
    """校验旧密码后, 换新盐+哈希写回 auth.json。返回 (ok, msg)。"""
    global AUTH                    # 写回成功后要更新模块内缓存的 AUTH
    if not check_login(AUTH.get("user", ""), old_pw):
        return False, "原密码不正确"
    if not isinstance(new_pw, str) or len(new_pw) < 6:
        return False, "新密码至少 6 位"
    if len(new_pw) > 128:
        return False, "新密码太长(上限 128 位)"
    salt = secrets.token_hex(8)
    auth = {"user": AUTH.get("user", "user"), "salt": salt,
            "hash": hashlib.sha256((salt + new_pw).encode()).hexdigest()}
    try:
        with open(AUTH_FILE, "w") as f:
            json.dump(auth, f)
        os.chmod(AUTH_FILE, 0o600)
    except OSError as e:
        return False, f"写入 auth.json 失败: {e}"
    # 不踢已签发会话: token 是独立 HMAC+过期体系, 与密码无关;
    # 改密码的人就是持有者本人(要输原密码), 没必要让自己手机掉线。
    AUTH = auth
    return True, "ok"

def rate_limited(ip):
    with _login_lock:
        fails, lock_until = _login_fails.get(ip, [0, 0])
        return time.time() < lock_until

def record_login(ip, ok):
    with _login_lock:
        fails, lock_until = _login_fails.get(ip, [0, 0])
        if ok:
            _login_fails.pop(ip, None)
            return
        fails += 1
        if fails >= 8:
            lock_until = time.time() + 300   # 连错8次锁5分钟
            fails = 0
        _login_fails[ip] = [fails, lock_until]

def make_token():
    exp = int(time.time()) + SESSION_TTL
    msg = f"{AUTH['user']}|{exp}".encode()
    sig = hmac.new(SECRET, msg, hashlib.sha256).hexdigest()
    return f"{exp}.{sig}"

def parse_token(token):
    try:
        exp_s, sig = token.split(".", 1)
        exp = int(exp_s)
        msg = f"{AUTH['user']}|{exp}".encode()
        good = hmac.compare_digest(sig, hmac.new(SECRET, msg, hashlib.sha256).hexdigest())
        if good and exp > time.time():
            return AUTH["user"]
    except (ValueError, AttributeError):
        pass
    return None

# ---- 启动初始化(顺序与原来在 server.py 里完全一致) ----
init_auth_and_secret()
with open(SECRET_FILE) as f:
    SECRET = bytes.fromhex(f.read().strip())
AUTH = load_auth()
