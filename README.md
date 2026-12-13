# MEOW Remote —— 手机远程控制 Linux 桌面

用手机（或任意浏览器）随时随地操控家里的 Ubuntu X11 桌面：**60fps 硬件编码远程桌面 + 超低延迟音视频采集 + 实时系统面板 + Web 终端**。  
后端基于**纯 Python 标准库**（自研零依赖 WebSocket + Intel VAAPI H.264 推流 + XTest 亚毫秒输入），前端资源全部本地化，配合 **Tailscale** 跨网、4G/5G 也能流畅使用。

---

## 核心特色

- **60fps 核显硬件编解码远程桌面（默认 H.264，VNC 保底）**
  - Intel VAAPI `h264_vaapi` 硬件编码 + `scale_vaapi` 硬件缩放，支持 **WebCodecs 硬解（HTTPS）** 与 **MSE 硬解（HTTP）** 双栈自动适配；无硬解或异常时一键回退 noVNC。
  - 提供 6 档画质预设（从 `极弱网 220kbps` / `4G省流 750kbps` 到 `极速 60fps` / `原画`），切档即刻生效且自动清理旧编码进程。
  - **移动端深度交互**：XTest 亚毫秒级鼠标/滚轮注入、全屏 1~4× 双指缩放与直接触控（自动忽略黑边）、**XFixes 光标识别智能弹键盘**（仅点击真实输入框才唤出输入面板，可关闭）、**蓝牙/外接键盘自动识别**免弹窗直输。
- **~80ms 超低延迟音频 & 硬件加速采集模块（`/cam`）**
  - **系统声音 & 麦克风均走 WebAudio PCM（`/ws/audio-low`）**：绕开浏览器 `<audio>` ~5 秒直播缓冲，延迟从 **~5000ms 降至 ~80ms**。
  - **摄像头复用 H.264 核显推流（`/ws/cam-stream`）**：带宽相比 CPU MJPEG 降低 **5~8 倍**，最高支持 `1080p / 60fps`（自动适配设备硬件上限），MJPEG 自动兜底。
  - **网页视频风格播放器交互**：点击画面唤出控制浮层（~1.2 秒无操作自动上下隐去），右下角集成全屏切换与横向音量拉条（默认满音量）；麦克风进页自动扫描（自动解除 PipeWire 默认静音）并支持下拉选麦与实时 dB 电平表。
- **实时状态面板（`/home`）与 Web 终端（`/term`）**
  - 每核 CPU（含大小核分组）与历史曲线、内存、温度、电池功率、Wi-Fi 信号、磁盘、核显、TOP 进程（支持结束）、窗口列表、Tailscale 节点；多端共享 0.8s 快照缓存 + 前端 DOM 差量更新。
  - xterm.js + pty bash，手机快捷键条（Esc / Tab / Ctrl-C / 方向键等），pty 突发输出 4ms 合并 + `TCP_NOTSENT_LOWAT` 防刷屏卡死。
- **隐私与安全优先**
  - 摄像头/麦克风默认关闭、离开页面或切后台立即终止采集进程并熄灭指示灯；子进程绑定 `PR_SET_PDEATHSIG(SIGKILL)` 绝不残留孤儿 `ffmpeg`。
  - 服务仅监听 `127.0.0.1`，对外经 `tailscale serve`（HTTPS）或 `lan_forward.py` 转发，VNC 端口永不直接暴露。

---

## 实测效果

测试环境：Ubuntu 22.04 · Intel Core Ultra 5 125H（Arc 核显 `/dev/dri/renderD128`）· Tailscale 局域网 / 移动网络

| 指标 | 优化前（传统方案） | 当前方案（实测） | 提升 |
|---|---|---|---|
| **远程桌面帧率 / 编码** | noVNC CPU 抓屏 ~15–25fps | **VAAPI H.264 稳定 60fps**（单帧编码 ~9.3ms） | 帧率 2.5~4×，画质更清晰 |
| **音频延迟（系统/麦克风）** | `<audio>` HTTP MP3 ~5,000ms | **WebAudio PCM ~80ms**（20ms 分包，48KB/s） | 延迟降低 **~60×** |
| **摄像头视频带宽** | CPU MJPEG（720p@30fps ~8–12Mbps） | **VAAPI H.264 ~1.5Mbps**（支持 1080p/60fps） | 带宽节省 **5~8×** |
| **弱网抗缓冲膨胀** | 内核缓冲积压数秒旧帧 | `TCP_NOTSENT_LOWAT` + GOP 安全丢帧 | 卡顿后秒追最新帧 |
| **WebSocket 解码性能** | Python 逐字节 XOR | 大整数 C 速掩码解码 + `sendmsg` 零拷贝 | 解包提速 **50×** |

---

## 架构与模块结构

### 系统架构图

```text
                    ┌─▶ Tailscale Serve (HTTPS) ──▶ 解锁 WebCodecs 超低延迟硬解（推荐）
手机 / 浏览器 ──────┤
                    └─▶ http://<LAN/TS IP>:8390 ──▶ lan_forward.py（端口镜像 + TCP 调优）
                                                            │
                                                            ▼
                                           127.0.0.1:8390  meow-console
                                                            │
       ┌────────────────────┬───────────────────┬───────────┴──────────┬──────────────────┐
       ▼                    ▼                   ▼                      ▼                  ▼
  /ws/stream           /ws/audio-low      /ws/cam-stream          /ws/term           /ws/status
  VAAPI H.264 60fps    24kHz PCM ~80ms    VAAPI H.264 摄像头      pty bash 终端       1Hz 共享快照
  + XTest / XFixes     (系统音 / 麦克风)   (/ws/cam MJPEG 兜底)    (4ms 突发合并)      + /api/log
       │
  (/ws/vnc ──▶ 127.0.0.1:5900 x11vnc 保底，仅回环永不对外)
```

### 目录结构

```text
.
├── install.sh                    # 一键安装脚本（幂等，配置 systemd 用户服务）
├── lan_forward.py                # 网卡 IP → 127.0.0.1 镜像转发（低延迟 TCP 参数调优）
├── console/
│   ├── server.py                 # 主服务（纯标准库 HTTP/WS、路由、状态采集、权限与审计）
│   ├── stream_engine.py          # 核心流媒体引擎（VAAPI H.264、XTest/XFixes、低延迟音频、H.264 摄像头）
│   ├── pty_shell.py              # Web 终端独立 pty 包装器
│   ├── templates/                # 页面模板（vnc / cam / home / term / log / login / theme）
│   ├── static/
│   │   ├── stream.js             # WebCodecs + MSE 双栈解码器 & LowLatencyAudioPlayer
│   │   ├── vnc.js                # 远程桌面交互（触控板、全屏缩放直触、画质切换、VNC 回退）
│   │   ├── smart_kb.js           # 智能输入框检测（点击输入框自动唤出/收回软键盘）
│   │   ├── hw_keyboard.js        # 蓝牙/外接硬件键盘自动识别直输
│   │   ├── cam.js                # 采集模块（H.264/MJPEG、自动扫麦选麦、视频浮层控制栏）
│   │   ├── home.js / term.js / log.js
│   │   └── vendor/               # 本地化前端依赖（noVNC / xterm.js，断网可用）
│   ├── data/                     # 运行时数据（auth.json / config.json / audit.log，不入库）
│   └── tests/                    # 离线单测与链路自检（preflight / stream / cam / 前端 .cjs）
└── docs/
    ├── 排查记录.md                # 踩坑与性能调优记录
    └── 组件细节.md                # 各模块协议与运行细节
```

---

## 快速开始

### 前置条件

- **Ubuntu 22.04**（其他 systemd + X11 发行版兼容）
- **X11 图形会话**（Wayland 无法抓屏；推荐 Intel 核显开启 VAAPI 硬编，无核显自动回退 `libx264`）
- **Tailscale**（跨网访问用；同一局域网可不装）

### 安装与启动

```bash
git clone <你的仓库> ~/remote && cd ~/remote
./install.sh                    # 默认端口 8390（可加 --port 9000）
```

如需无人值守直接写入账号密码：

```bash
MEOW_USER=你的账号 MEOW_PASSWORD=你的密码 ./install.sh
```

首次访问 `http://<本机IP>:8390` 会引导设置登录账号和密码（仅保存随机盐 + SHA-256 哈希于 `console/data/auth.json`）。

### 推荐：开启 Tailscale HTTPS 直连（解锁 WebCodecs）

现代手机浏览器仅在 **HTTPS** 环境下开放 `WebCodecs VideoDecoder`。在宿主机执行一次即可永久获得合法 TLS 证书域名：

```bash
tailscale serve --bg 8390
```

随后直接用手机访问 `https://<你的主机名>.<你的tailnet>.ts.net/`，即可自动启用 WebCodecs 最低延迟硬解（也可继续使用 `http://<Tailscale IP>:8390` 走 MSE 硬解）。

---

## 安全与运维

- **安全防护**：HMAC 签名随机会话令牌（90 天滑动过期）；登录失败 8 次锁定 5 分钟；WebSocket 严格校验 `Origin` 防止 CSWSH；危险电源操作（睡眠/重启/关机）二次确认；`console/data/` 已加入 `.gitignore`。
- **备份与重置**：备份 = 拷贝 `console/data/`；重置 = 删除 `console/data/` 后重启服务即可重新初始化。

### 常用命令

```bash
# 查看服务状态与实时日志
systemctl --user status meow-console meow-vnc meow-forward
journalctl --user -u meow-console -f

# 修改代码后发布前自检（零影响线上服务）
python3 console/tests/preflight.py              # Python 语法与未定义符号静态检查
python3 console/tests/stream_engine_check.py    # VAAPI / Annex-B / fMP4 / XTest 自检
python3 console/tests/cam_check.py              # 隔离实例摄像头与音频链路自检
for f in console/tests/*.cjs; do node "$f"; done
```

---

## 许可证

MIT（见 [LICENSE](LICENSE)）。

## 可选个人中继与流量统计

**普通更新无需重装。** 更新代码后按原流程重启控制台并刷新网页。每台电脑的
`console/data/relay.json` 和统计文件都由 Git 忽略，更新不会覆盖。默认不连接任何
ECS，也不显示流量。旧版只在源码写过地址的用户执行一次 `./install.sh --relay configure`，
填写自己的地址和已有受限密钥即可，不用重新部署。后续改价也用这条命令，回车保留原值。
检测到旧统计时，确认属于同一台服务器即可沿用。

### 第一次用自己的阿里云 ECS

1. 在 Linux ECS 上[安装并登录 Tailscale](https://tailscale.com/download/linux)，与电脑、手机使用同一网络，三端使用 1.86 或更新版本。
   电脑须能通过 OpenSSH 登录 ECS，首次连接核对主机指纹。使用 root 或允许免交互
   `sudo tailscale set` 的用户。自动管理防火墙还需相应的管理权限。
2. 在电脑运行 **`./install.sh --relay deploy`**，填写 ECS 地址，其余按需回车使用默认值。
   脚本检查两端版本、登录和所属网络，探测出口网卡（多网卡时可改），确认后追加受限统计公钥并启用中继。
   同一公钥不会重复添加，能读到相同中继端口时跳过设置。统计读取成功才保存个人配置。
   检测到活动 UFW 或 firewalld 后会单独询问，默认跳过。确认后允许所有来源访问指定 UDP 端口，
   UFW 限所选网卡，firewalld 作用于所示区域（运行时和永久）。其他防火墙或权限不足时请自行核对。
3. 在阿里云安全组放行该 UDP 端口（默认 40000），将脚本生成的 JSON 对象追加到
   [Tailscale 策略](https://tailscale.com/docs/features/peer-relay) 的 `grants` 数组。
   已配置的项目跳过即可。脚本不会修改云安全组或覆盖网络策略。

4. 手机用移动网络打开桌面时，在电脑运行 `./install.sh --relay check`，查看对应手机那一行。
   `direct` 优先直连，`peer-relay` 后的端点可核对是否为自己的 ECS，`relay` 为 DERP。
   统计读取成功只说明 SSH 正常。多个中继可用时由 Tailscale 选路，需在策略中只授权希望使用的中继。

统计是网卡全部流量的估算，非云账单。换主机、用户、SSH 端口或网卡会单独计数。
统计配置变更重新打开设置面板生效。

关闭本机统计用 `./install.sh --relay disable`。撤销部署需在 ECS 恢复之前的中继端口
（原来未启用时执行 `sudo tailscale set --relay-server-port=""`），从对应账户
`~/.ssh/authorized_keys` 移除本次新增的 meow-traffic 公钥，并撤回新增的授权及防火墙规则。
部署中途失败可能已写入公钥或端口，可核对后重试。不要分享 data 目录或 SSH 私钥。

### 首页流量历史

配置统计后，控制台服务约每 5 秒通过受限 SSH 读取一次服务器网卡累计字节，关闭网页后仍记录。
网页只读取登录后的本机接口。SSH 断开时会延长重试间隔，重新连接后从新基线继续。
不需要持续采样时使用 `./install.sh --relay disable`，恢复可运行 `./install.sh --relay configure`。

首页下方的「服务器流量」卡片支持切换出站、入站。近一小时显示含当前分钟的最近 60 个分钟桶累计量，
按小时和近七天分别显示每小时、每天用量。点选柱子后用「查看分时」或「查看分钟」下钻，
可拖动查看时间点。费用按当前出站单价估算，包含同一网卡上的其他流量。
数据保存在本机 `console/data/usage-*.sqlite3`，按服务器和网卡隔离。采样时保留控制台本地
今天和前六天。首条读数、重启、断采和计数重置不推算缺失区间，跨分钟的相邻采样按时间比例拆分。
因此图表与旧版累计统计可能不同，旧累计值不会回填到图表中。
