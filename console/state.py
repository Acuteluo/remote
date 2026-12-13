"""进程级运行时状态 —— 全进程**唯一**的一份。

存在理由: 这些值在 `main()`/命令行里才最终确定(PORT/VNC_PORT/BIND), 或者要等
本地扩展模块加载完才有值(LOCAL_EXTRAS)。如果像以前那样让每个模块各自 `from
server import VNC_PORT` 拷一份, 命令行改端口后就会有一半代码还在用旧值 —— 这种
bug 极难查。

纪律: **读写一律走属性**(`state.VNC_PORT` / `state.VNC_PORT = ...`),
不要 `from state import VNC_PORT` 把它拷进别的模块的命名空间。
"""
import os

from conf import DEFAULT_BIND, DEFAULT_PORT, DEFAULT_VNC_PORT, _resolve_port

# 初值: 优先级 命令行(--port) > 环境变量(MEOW_PORT) > data/config.json > 默认值。
# 命令行与环境变量的最终解析在 main()/_apply_cli() 里回填到这里。
PORT = _resolve_port(None, "MEOW_PORT", "port", DEFAULT_PORT)
VNC_PORT = _resolve_port(None, "MEOW_VNC_PORT", "vncPort", DEFAULT_VNC_PORT)
BIND = (os.environ.get("MEOW_BIND") or "").strip() or DEFAULT_BIND

# 本地扩展模块(extras_local.py, 可选): 加载后才有值, 用来挂额外的端口/路由/面板。
# None 表示"没有本地扩展", 各处都按这个语义判空。
LOCAL_EXTRAS = None

# 命令行参数容器(main() 解析后保留一份, 供其它地方判断"用户显式指定了什么")。
CLI_ARGS = {}


def set_ports(port=None, vnc_port=None, bind=None):
    """main()/命令行统一改端口的入口(只改传进来的那些)。"""
    global PORT, VNC_PORT, BIND
    if port is not None:
        PORT = port
    if vnc_port is not None:
        VNC_PORT = vnc_port
    if bind is not None:
        BIND = bind
