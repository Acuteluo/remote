# MEOW Remote —— 手机远程控制 Linux 桌面

用手机（或任意浏览器）随时随地操控家里的 Ubuntu X11 桌面：**最高 120fps 的全屏远程桌面 + 超低延迟音视频 + 实时系统面板 + Web 终端**。
后端基于**纯 Python 标准库**（自研零依赖 WebSocket + Intel VAAPI HEVC/H.264 推流 + XTest 亚毫秒输入），前端资源全部本地化，配合 **Tailscale** 跨网，4G/5G 也能流畅使用。

---

## 项目特色

### 远程桌面：最高 120fps（全屏实测满帧）

- **`native120` 档**：2880×1920 @ 120fps、32Mbps，跑满这块 120Hz 面板。
  全屏实测（2026-12-14，直连）：**收 119 / 解 119 / 绘 113 / rAF 120 / 绘耗 0.3ms**，
  画面帧龄 5ms、图传往返 7ms；动态画面稳在 **118~121fps**，帧间隔 p95 12.1ms（60fps 档是 20.0ms）。
  代价是编码 CPU 7.9% → 13.2%、整包功耗 +1.7W；带宽不变（码率是 bit/s，帧率只影响每帧比特数）。
- **编码：HEVC 优先**。Intel VAAPI `hevc_vaapi` 为主、`h264_vaapi` 次之、无核显回退 `libx264`；
  HEVC 只走 WebCodecs 通道，MSE 通道固定 H.264（避免 fMP4 + hvc1 的兼容坑）。
- **解码双栈自动适配**：WebCodecs `VideoDecoder`（HTTPS，无容器缓冲，延迟最低 ~25–50ms）
  与 MSE（明文 HTTP 也能用，主动追直播边缘 ~60–120ms）；都不行一键回退 noVNC。
- **零拷贝采集**：KMS 从显存抓帧 → VAAPI 硬编，`-probesize 32` + 显式 `-r` 把首帧压到 ~90ms。
- **移动端输入**：XTest 亚毫秒鼠标/滚轮注入、全屏 1~4× 双指缩放与直接触控（自动忽略黑边）、
  XFixes 光标识别智能弹键盘、蓝牙/外接键盘免弹窗直输。
- **画质档位 8 档**（从 720×480@20/250k 到 2880×1920@120/32M），切档即刻生效并清理旧编码进程；
  自动行为只有「首次按链路定档」和「高刷档 4 秒无首帧退回同族 60fps」，出过画面后只认手选。

### 声音：~80ms，而不是 5 秒

- 系统声音与麦克风都走 **WebAudio PCM（`/ws/audio-low`）**，绕开浏览器 `<audio>` 的 ~5 秒直播缓冲，
  延迟 **~5000ms → ~80ms**（20ms 分包，48KB/s）。
- **Opus 可选通道**：64k ≈ 实测 72kbps（48kHz/20ms），带宽省 ~5×；客户端 `AudioDecoder`
  探测失败自动退回 PCM。

### 采集模块（`/cam`）：HEVC 可选 + 播放器级交互

- 摄像头复用同一套 H.264 核显推流（`/ws/cam-stream`），带宽比 CPU MJPEG 低 **5~8 倍**，
  最高 1080p/60fps（按设备上限自动适配），MJPEG 自动兜底。
- 服务端支持完整 HEVC 链路（`codec=hevc` → `hevc_vaapi` → 失败退回 h264），
  客户端默认不请求（见「已知问题」）。
- 点击画面唤出控制浮层（~1.2s 无操作自动隐去）、右下角全屏与音量条、进页自动扫麦并解除 PipeWire 静音。
- **历史图集**（`/cam` 底部入口 → `/cam/gallery`）：服务端按本地时钟每小时 **00 / 20 / 40 分**各拍一张
  （最多保留 100 张）；正在看实时画面时直接复用当前画面、不关闭摄像头，没开时才短暂开拍后立即关闭。
  图集页按天分组显示小缩略图，点开可放大、左右滑动或方向键切换。

### 实时面板、终端与运维

- `/home`：每核 CPU（含大小核分组）与历史曲线、内存、温度、电池功率、Wi-Fi 信号、磁盘、核显、
  TOP 进程、窗口列表、Tailscale 节点；多端共享 0.8s 快照 + 前端 DOM 差量更新。
- `/term`：xterm.js + pty bash，手机快捷键条（Esc/Tab/Ctrl-C/方向键），4ms 突发合并 + `TCP_NOTSENT_LOWAT` 防刷屏卡死。
- **隐私与安全**：摄像头/麦克风默认关闭、离开页面即终止采集并熄灯；子进程 `PR_SET_PDEATHSIG(SIGKILL)`
  绝不残留孤儿 ffmpeg；服务仅监听 `127.0.0.1`，对外只经 `tailscale serve`（HTTPS）或 `lan_forward.py`，
  VNC 端口永不直接暴露。

### 实测效果

测试环境：Ubuntu 22.04 · Intel Core Ultra 5 125H（Arc 核显 `/dev/dri/renderD128`）· Tailscale 局域网 / 移动网络

| 指标 | 优化前（传统方案） | 当前方案（实测） | 提升 |
|---|---|---|---|
| **远程桌面帧率 / 编码** | noVNC CPU 抓屏 ~15–25fps | **VAAPI H.264/HEVC 稳定 60fps，高刷档 120fps**（60fps 单帧编码 ~9.3ms） | 帧率 2.5~5×，画质更清晰 |
| **音频延迟（系统/麦克风）** | `<audio>` HTTP MP3 ~5,000ms | **WebAudio PCM ~80ms**（20ms 分包，48KB/s） | 延迟降低 **~60×** |
| **音频带宽（Opus 可选）** | PCM 24kHz 单声道 16bit = 384kbps | **Opus 64k ≈ 实测 72kbps**（48kHz，20ms/帧） | 带宽省 **~5×** |
| **摄像头视频带宽** | CPU MJPEG（720p@30fps ~8–12Mbps） | **VAAPI H.264 ~1.5Mbps**（HEVC 可选） | 带宽节省 **5~8×** |
| **弱网抗缓冲膨胀** | 内核缓冲积压数秒旧帧 | `TCP_NOTSENT_LOWAT` + GOP 安全丢帧 | 卡顿后秒追最新帧 |
| **WebSocket 解码性能** | Python 逐字节 XOR | 大整数 C 速掩码解码 + `sendmsg` 零拷贝 | 解包提速 **50×** |
| **首帧延迟（切档/重连）** | kmsgrab 要等 400ms（24fps 档 1 秒） | **~90ms**（`-probesize 32` + 显式 `-r`） | 快 **4~10×** |

> 首帧延迟那条的坑：ffmpeg 的 analyze 阶段要读满 `probesize` 才肯产出第一帧，而 kmsgrab 的
> DRM_PRIME 包只带引用、不带像素，于是它会把 20 多帧全吞掉才开始干活。关掉分析后节拍也
> 一起丢了（kmsgrab 会空转到 400fps 硬编），所以必须用 `-r` 把输出帧率钉死——这两个参数
> 是一对，`console/tests/stream_cmd_latency_check.py` 守着它们。

> **高刷档的关键前提**：`-r` 钉死输出帧率（kmsgrab 自己的 `-framerate` 对 90 会跑到 428fps），
> 以及 codec Level 必须跟着抬到 6.1（`avc1.64003D` / `hvc1.1.6.L183.90`），否则浏览器会拒掉解码配置。
> 高刷档只在 WebCodecs 客户端显示，解不了会自动退回同族 60fps 档。

---

## 项目结构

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
  VAAPI H.264/HEVC     24kHz PCM ~80ms    VAAPI H.264 摄像头      pty bash 终端       1Hz 共享快照
  60/90/120fps         (系统音 / 麦克风)   (/ws/cam MJPEG 兜底)    (4ms 突发合并)      + /api/log
  + XTest / XFixes
       │
  (/ws/vnc ──▶ 127.0.0.1:5900 x11vnc 保底，仅回环永不对外)
```

### 目录结构

```text
.
├── install.sh                    # 一键安装（幂等，配置 systemd 用户服务）
├── lan_forward.py                # 网卡 IP → 127.0.0.1 镜像转发（低延迟 TCP 参数调优）
├── bin/                          # 不分发的本机二进制（ffmpeg 7 / ffmpeg-kms / go2rtc / filebrowser）
├── console/
│   ├── server.py                 # 主服务（纯标准库 HTTP/WS、路由、权限、审计）
│   ├── stream_engine.py          # 流媒体引擎（VAAPI 编码、KMS 采集、XTest/XFixes、低延迟音频）
│   ├── stream_frames.py          # 帧头解析 + 发送队列（桌面/摄像头共用）
│   ├── stream_input.py           # X11 输入与光标识别（桌面/WebRTC 共用）
│   ├── vncproxy.py               # noVNC ↔ x11vnc 桥（RFB 保底通道）
│   ├── media.py                  # 相机与系统音频（设备枚举/低延迟会话/多路复用）
│   ├── collector.py              # 系统状态采集（CPU/内存/温度/电池/Wi-Fi/进程/窗口）
│   ├── cam_history.py            # 历史图集：00/20/40 分定时拍摄（复用实时画面或短暂开拍）、最多 100 张
│   ├── meow_relay.py             # 个人中继配置与网卡计数（deploy 由 install.sh 调）
│   ├── traffic_history.py        # 流量历史（sqlite，按服务器/网卡隔离）
│   ├── netinfo.py / conf.py / auth.py / state.py / clip.py / term.py
│   ├── xinput.py / xenv.py / pty_shell.py / wsproto.py / webrtc_gateway.py
│   ├── templates/                # 页面模板（vnc / cam / home / term / log / login / theme）
│   ├── static/
│   │   ├── stream.js             # WebCodecs + MSE 双栈解码器 & 低延迟音频播放
│   │   ├── vnc.js                # 远程桌面交互（触控板、全屏缩放直触、画质切换、VNC 回退）
│   │   ├── cam.js                # 采集模块（H.264/MJPEG、自动扫麦选麦、浮层控制栏）
│   │   ├── gallery.js            # 历史图集（缩略图按天分组、大图查看/滑动切换）
│   │   ├── smart_kb.js           # 智能输入框检测（点输入框才弹键盘）
│   │   ├── hw_keyboard.js        # 蓝牙/外接硬件键盘识别直输
│   │   ├── link-state.js         # 直连/中继/DERP 路径标签
│   │   ├── home.js / term.js / log.js / theme.js / traffic.js / webrtc.js
│   │   └── vendor/               # 本地化前端依赖（noVNC / xterm.js，断网可用）
│   ├── data/                     # 运行时数据（auth.json / config.json / audit.log，不入库）
│   └── tests/                    # 离线单测与链路自检（Python + Node .cjs）
├── docs/
│   ├── 组件细节.md                # 各模块协议与运行细节
│   ├── 排查记录.md                # 踩坑与性能调优记录
│   ├── 2026-10-08代码排查.md
│   └── 2026-12-14原画120清晰基线.md
└── scripts/                      # KMS 采集/ffmpeg7/WebRTC 网关的准备脚本
```

---

## 快速开始

### 前置条件

- **Ubuntu 22.04**（其他 systemd + X11 发行版兼容）
- **X11 图形会话**（Wayland 无法抓屏；推荐 Intel 核显开启 VAAPI 硬编，无核显自动回退 `libx264`）
- **Tailscale**（跨网访问用；同一局域网可不装）

### 安装与启动（只需在被控电脑运行，手机/平板免安装）

**新手推荐（全自动引导，从零自检到 Tailscale 绑定、公网端口验证及输出访问网址）：**

```bash
git clone <你的仓库> ~/remote && cd ~/remote
./setup.sh                      # 交互式从零引导（只做自检可加 --check-only）
```

**仅安装核心服务（幂等脚本）：**

```bash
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

## 细节与踩坑记录

### 摄像头采集：HEVC + Opus（能 HEVC 就 HEVC）

`/cam` 的高清通道（`/ws/cam-stream`）原来固定 H.264，现在跟远程桌面用同一套判断：

- **视频**：服务端支持完整的 HEVC 链路（`codec=hevc` → `hevc_vaapi` → 失败退回 h264），
  但客户端**默认不请求**（`CAM_TRY_HEVC = false`）：实测 Android Chrome 上
  `isConfigSupported` 可能返回 true，真播却解不出来，结果比 h264 更慢。摄像头
  1280×720@30 只要 ~2.6Mbps，本来不缺带宽。想试就把那个常量改成 true 看日志确认。
  回退链 **HEVC(vaapi) → H.264(vaapi) → libx264**，任何一环失败都不会黑屏。
  软件兜底**不碰 HEVC**——libx265 在 1080p/30 追不上实时，加了只会每轮多等 4 秒超时。
- **音频**：麦克风同样探测 Opus（64k vs PCM 384k），解不了/服务端没 libopus 自动退回 PCM。
- fMP4 通道下 HEVC 必须打 `hvc1` 标签，否则浏览器不认；codec Level 复用桌面那条规则。

实测：`hevc_vaapi` 在 `/dev/video0` 上 2 秒出 39 帧（含关键帧），正常。
`console/tests/cam_codec_check.py` 守住命令构造与前端协商。

### 「一时糊一时清晰」的真凶：40 秒一次的心跳误判

服务端每 5 秒发 WS ping，存活判据是「40 秒没收到 pong 就断流」。但**浏览器对服务端 ping 的
pong 回执并不可靠**（Android Chrome 实测经常收不到），于是：

```
每 40~45 秒服务端主动断流 → 客户端重连 → ffmpeg 重启 → 码控缓冲重新充能
                          → 头几秒质量偏低 → 用户看到"糊一下" → 又清楚
```

`audit.log` 里能看到 `stream 启动` 就是按这个节奏重复的。修法两处：

1. **判据改成「任何往来都算活着」**：收到任何帧（pong/输入/心跳）或本端发送成功都会刷新
   `last_activity`，只有 **60 秒完全没有任何往来**才判死，并写一条审计说明原因；
2. **客户端桌面页补上自己的 hb**：`sendHeartbeat()`（`{"t":"hb"}`，每 5 秒）原来只有 `/cam`
   页面在调，远程桌面页从来没发过 —— 这条是我们自己的协议，只要页面活着就一定发得出来。

修复后实测：编码进程连续运行 **274 秒**（此前每 40~45 秒被断一次），期间零重启、零判死、零错误。

顺带修掉同一环节的另一个竞态：拆除函数原来杀的是**全局** `state["proc"]`，而淘汰旧会话的
`_teardown` 是异步线程，可能在新会话**已经登记自己的 ffmpeg 之后**才跑，于是把新会话的进程
杀掉 → 新流秒断 → 客户端再连一次（表现为刷新页面后 2 秒内连两次，每次都重启编码器）。
现在每个会话只杀**自己拉起过**的进程（`owned` 列表 + 身份比对）。

### 音频 Opus（可选通道，默认仍是 PCM）

PCM 是 24kHz 单声道 16bit = **384kbps**；语音用 Opus 64k 就够，弱网下差 5 倍。
但 Opus 需要客户端用 WebCodecs `AudioDecoder` 解码，所以它做成**可选通道**：

- 客户端先 `AudioDecoder.isConfigSupported({codec:'opus'})`（400ms 超时兜底），通过才向
  服务端要 `?codec=opus`；
- 服务端没有 libopus（`probe_libopus` 真编一帧探测）时**直接给 PCM**，桥内自动退回；
- 客户端解码报错 → 记住这台设备不行 → 下次重连走 PCM。

实现要点：ffmpeg 没有裸 Opus 输出，Ogg 又要攒页，所以用 **RTP 走回环 UDP** 拿包边界——
一个 RTP 包正好是一个 20ms 帧（实测 48.5 包/秒、包长 174~313B、约 72kbps）。
`console/tests/audio_opus_check.py` 验 RTP 头解析（CSRC/扩展/padding）+ 真跑一遍编码收包。

### 画质档位与流量（实测，动态内容）

锐度只由码率决定：VAAPI 的 `-quality`（1~7）在固定码率下对成片大小**毫无影响**（实测
25.66M vs 25.68M），所以调锐度就是调 `-b:v`。VBR 会用到 maxrate（1.5×）的余量，实测
比标称高 8~15%。

| 档位 | 分辨率 | 帧率 | 标称码率 | 实测 | 每帧 | 流量/小时 |
|---|---|---|---|---|---|---|
| 原画120 | 2880×1920 | 120 | 32M | 36.7M | 37KB | 16.1GB |
| 原画60 | 2880×1920 | 60 | 24M | 25.9M | 53KB | 11.4GB |
| 极速90 | 1920×1280 | 90 | 16M | 18.2M | 25KB | 8.0GB |
| 极速60 | 1920×1280 | 60 | 14M | 16.2M | 33KB | 7.1GB |
| 移动60 | 1600×1066 | 60 | 5M | 5.6M | 11KB | 2.4GB |
| 省流60 | 960×640 | 60 | 2.4M | — | — | ~1.1GB |
| 省流24 | 1152×768 | 24 | 900k | — | — | ~0.4GB |
| 极弱20 | 720×480 | 20 | 250k | — | — | ~0.1GB |

> 界面按**码率从高到低**排，按钮文案是「名称 · 码率 · 画面宽度」三段。
> 默认档位按链路走：**直连/本机 → 原画120**（2880×1920@120，32M），中继 → 移动60，DERP → 省流24。
> 手选过档位就不再自动改。
>
> **档位策略（重要）**：自动行为只有两个，且都只在「从来没出过画面」时发生——
> ① 首次进入按链路定一次档；② 高刷档 4 秒没首帧就退回同族 60fps 档。
> **一旦出过帧，档位只由用户点击决定**：不再有"帧龄超了就连环降档、网络好了自动升档"。
> 原因是那套逻辑会让画面在几个码率档之间来回跳，每跳一次服务端就重启一次 ffmpeg
> （码控缓冲重新充能）、分辨率还在 1920/2880 之间变，用户看到的就是"一时清楚一时糊"。
> 拥塞不靠换档解决：服务端在 TCP 层按帧龄/在途预算丢帧（`_eco_congested`）。

> 实测过的死路（都别再做）：
> 1. **加码率**：同一帧 14M 和 48M 编出来一模一样（SSIM 都 0.9996），界面对 HEVC 太好压。
> 2. **降分辨率**（以为小屏上每像素比特更高会更清楚）：1920 档要先被 `scale_vaapi` 预缩放一次，
>    笔画在编码前就软了，浏览器再缩一次，两次重采样反而更糊。
> 3. **改编码参数**（quality 1/3/7、CBR/AVBR、GOP 240/60、bf 0/3、h264 vs hevc）：
>    SSIM 全部相同（0.9831）。
> 4. **显示阶段锐化**（SVG `feConvolveMatrix` 叠在画面上）：标定有效（SSIM 0.9935→0.9967），
>    但手机上会让合成器对大画布走软件路径 → 掉帧，还会给笔画加光晕。**已删除**。
> 5. **客户端按显示尺寸重画**（`drawImage` + `imageSmoothingQuality='high'`）：以为能替掉浏览器
>    对大画布的降采样，实测**比默认更糊**——浏览器（`object-fit: contain`）的降采样路径比
>    手动 drawImage 好。**已删除**。画布保持码流尺寸、缩小交给浏览器，这就是最清楚的版本。
> 6. **窗口态强行提帧率**（1px 合成器动画 / 1px 隐藏 `<video>` + 120fps canvas 流）：两种都
>    试过，rAF 仍是 60。**已删除**（见「已知问题」）。
>
> 真要说"更清楚"只有两条：**捏合放大到 1:1**（原画的真实像素），以及**别在远端把字变小**。
> 码率确实有影响，但只在放大到 1:1 时（SSIM 3M→0.9752 / 24M→0.9848，拐点 12~16M）。

> 注：分辨率相同时，帧率越高每帧分到的比特越少（原画120 每帧 37KB vs 原画60 的 53KB），
> 所以「高刷」和「锐度」在同等码率下是对立的；这里把原画120 提到 32M，就是让它每帧的
> 比特数不低于原来原画60 的水平。移动60 保持 1600×1066/5M（约 2.4GB/小时）——实测升到
> 1920×1280 要 7M 才能维持同等锐度，但流量会涨到 3.5GB/小时，对中继/移动网络不划算。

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

配置统计后，控制台服务约每 1 分钟通过受限 SSH 读取一次服务器网卡累计字节，关闭网页后仍记录。
网页只读取登录后的本机接口。SSH 断开时会延长重试间隔，重新连接后从新基线继续。
不需要持续采样时使用 `./install.sh --relay disable`，恢复可运行 `./install.sh --relay configure`。

首页下方的「服务器流量」卡片支持切换出站、入站。近一小时显示含当前分钟的最近 60 个分钟桶累计量，
按小时和近七天分别显示每小时、每天用量。点选柱子后用「查看分时」或「查看分钟」下钻，
可拖动查看时间点。费用按当前出站单价估算，包含同一网卡上的其他流量。
数据保存在本机 `console/data/usage-*.sqlite3`，按服务器和网卡隔离。采样时保留控制台本地
今天和前六天。首条读数、重启、断采和计数重置不推算缺失区间，跨分钟的相邻采样按时间比例拆分。
因此图表与旧版累计统计可能不同，旧累计值不会回填到图表中。

---

## 已知问题

### 窗口态（非全屏）被浏览器压帧 —— 目前唯一影响体验的已知问题

- **现象**：非全屏时画面只有 60fps。全屏信息区第二行会显示 `绘 60 · rAF 60 · 窗口·压帧`，
  而第一行的 `收/解` 仍是 120 —— 等于**丢了一半帧**。
- **交互会临时解除**：触摸/滚动/操作时 rAF 会逐渐升到 120、`绘` 跟着上去；
  **停手两三秒又降回 60**。
- **全屏不受影响**：`绘` 稳定 100~110+，`rAF` 稳定 120，长时间不掉。
- **不是面板**：系统「显示刷新率」叠加层全程 120Hz，锁 120Hz 也没用（锁的是面板模式，
  不是浏览器的出帧节奏）。
- **不是管线**：`绘耗` 0.3~0.4ms，收/解都是 120，链路和硬件解码都跟得上。
- **原因**：Edge / Chromium 在窗口态按「有没有交互」调度出帧，页面 JS 没有 API 能要求更高帧率。
- **试过无效**（已从代码中撤掉）：1px 合成器动画、1px 隐藏 `<video>` + 120fps canvas 流。
- **绕法**：想看满帧就全屏——全屏信息区的按钮（触控中/键盘/PrtSc/滚轮）都在，够用。

### 其他已知限制

- **摄像头 HEVC 默认关闭**（`CAM_TRY_HEVC = false`）：Android Chrome 上 `isConfigSupported`
  可能谎报支持，实播反而更慢；想试改常量并看日志。
- **MSE 通道没有解码回调**：拿不到「解」的帧率，信息行只显示「绘」——这是设计限制，不是故障。
- **只支持 X11 抓屏**：Wayland 会话下 kmsgrab 不可用（会退到 VNC 保底，帧率明显更低）。
- **无核显时回退 `libx264`**：软件编码撑不住 2880×1920@120，高刷档会明显掉帧，建议换 60fps 档。
- **高刷档只在 WebCodecs 客户端出现**：明文 HTTP（MSE）看不到「原画120 / 极速90」两档，
  这是刻意的（MSE 不解 HEVC，硬塞只会黑屏）。

---

## 许可证

MIT（见 [LICENSE](LICENSE)）。
