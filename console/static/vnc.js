// 远程桌面: noVNC <-> /ws/vnc (服务器侧桥接 x11vnc)
//
// ============================ 输入层设计说明 ============================
// 2026-09-14 重写。旧实现把触控板手势合成为 DOM MouseEvent 派发到 canvas, 复用
// noVNC 自己的鼠标管线。这条路径有两个致命问题:
//
// 1) noVNC 在 mousedown 时会调用 setCapture() (core/util/events.js), 往 body 里
//    插一张 position:fixed 覆盖全屏、z-index:10000 的透明层
//    (#noVNC_mouse_capture_elem)。它的"解除"只挂在 window 的 mouseup 上, 而画布
//    自己的 mouseup 处理器会先 stopPropagation() —— 于是"直接派发到画布"的合成
//    mouseup 永远到不了 window, 遮罩就永久留在页面上。表现为: 点一下触控板/按键
//    整个界面就卡死, 必须再点一次图传(那一下落在遮罩上, 冒泡到 window 才把遮罩
//    收掉)才能继续 —— 正是"点完都会卡住, 需要再点一次图传"。
// 2) 合成事件要经过 noVNC 的坐标换算 + 17ms 移动节流 + 50px 滚轮量化, 手感完全
//    不可控, 双指滚动基本等于没用。
//
// 现在改为**直接调用 RFB 协议层**写指针事件 (RFB.messages.pointerEvent), 全程不
// 产生任何 DOM 鼠标事件: 不触发 setCapture -> 不会有遮罩; 坐标/按键/滚轮完全自己
// 控制 -> 可以做动量滚动、灵敏度、方向切换。
// 另外保留一个"事后补救"看门狗 (releaseOverlay), 万一 noVNC 因为触摸事件又漏收了
// 遮罩, 也能在下一轮事件循环自动收掉。
// ======================================================================

import { RFB, releaseCapture } from '/static/vendor/novnc-bundle.js';
import { StreamClient, LowLatencyAudioPlayer, detectStreamMode } from '/static/stream.js?v=14';
import { WebRTCClient } from '/static/webrtc.js?v=2';
import { attachHardwareKeyboard, dispatchShortcutKey } from '/static/hw_keyboard.js?v=5';
import { createDesktopIme, resumesDesktopInput } from '/static/desktop_ime.js?v=2';
import { createSmartKeyboardToggle } from '/static/smart_kb.js?v=4';

const $ = (id) => document.getElementById(id);
const statusEl = $('vnc-status');
const overlayMsg = $('vnc-overlay-msg');
const overlay = $('vnc-overlay');
const kb = $('vnc-kb');
function inputPanelOpen() {
  return [$('clip-panel'), $('set-panel')].some(panel => panel && panel.style.display !== 'none');
}
const desktopIme = createDesktopIme(kb, () =>
  fsOn() && canSend() && !kbOpen && !inputPanelOpen());

// 顶栏状态文字统一从这里走。
// **连上以后不显示**"已连接": 那是默认状态, 顶栏位置紧张, 没必要一直占着
// (2026-09-16 用户要求)。只有"连接中/重连中/未连接/出错"才占位置 ——
// 那些才是需要你知道的信息。文字本身仍然写在 DOM 里(测试拿它当连接判据)。
function setStatus(text) {
  if (!statusEl) return;
  statusEl.textContent = text;
  statusEl.classList.toggle('ok', text === '已连接');
}

// ================= 设置(存 localStorage) =================
// scrollDir: 1 = 双指上滑 -> 内容上移(继续往下读文档); -1 = 反之
const DEFAULTS = { quality: 6, padH: 195, hints: true, scrollDir: 1, scrollSpeed: 1.0,
                   dataSaver: false,
                   edgeNudge: false, dockFixVer: 0, keybar: false, showPing: true,
                   // 输入: 投递方式 + 攒批时间(越大=每次请求带的字越多=越省流量, 但手感稍迟)
                   typeMode: 'auto', typeBatch: 80,
                   speed: 1,          // 触控板指针速度档位
                   keepAwake: true,   // 手机端屏幕常亮
                   bgKeep: false,     // 切后台时保持连接
                   fsWheel: false,    // 全屏右侧的半透明滚轮钮(下次进全屏自动恢复)
                   engine: 'stream',  // 默认硬件加速 H.264 极速流(不支持时自动回退 VNC)
                   // 未手动选择时按链路自动覆盖(直连原画120/中继移动60/DERP省流24)。
                   // 这里是"还不知道链路"时的安全兜底, 所以用中继档而不是原画档。
                   streamPreset: 'mobile60',
                   presetManual: false,  // 用户是否手动选过档位(选过就不再自动改)
                   fsTouch: true,     // 全屏直接触控交互模式(默认开: 进全屏即可直接点击/拖拽/缩放)
                   fsTouchVer: 0,
                   cursorSize: 2,     // 客户端光标大小: 0迷你/1小/2中/3大/4超大
                   drawCursor: true,  // 是否在画面上绘制客户端鼠标光标(未检测到外接键鼠时默认开)
                   drawCursorManual: false, // 用户是否手动切换过「绘制鼠标」
                   smartKb: true };   // 点同一位置二次轻点自动唤出/收回软键盘(默认开)
const S = Object.assign({}, DEFAULTS,
  JSON.parse(localStorage.getItem('meow_vnc') || '{}'));
// 旧版本默认 fsTouch: false(全屏只看), 一次性迁移为默认开启全屏直触; 之后用户手动切回只看会被记住
if ((S.fsTouchVer || 0) < 1) {
  S.fsTouch = true;
  S.fsTouchVer = 1;
  try { localStorage.setItem('meow_vnc', JSON.stringify(S)); } catch (e) {}
}
// 兼容旧版本存的 natural(语义与 scrollDir 相反)
if (S.scrollDir === undefined && typeof S.natural === 'boolean') {
  S.scrollDir = S.natural ? 1 : -1;
}
delete S.natural;
// 每次打开页面都重新按链路选档; 本页手动点选只在本页生效, 不写进本地存储。
S.presetManual = false;
// 旧版本可能存了已删除的档位(例如 mid60), 兜底成本档, 避免服务端按未知档位处理。
// native120 / ultra90 是实验高刷档(需要 120Hz 面板 + 能解高刷的浏览器)。
if (!['eco', 'cellular', 'lite60', 'mobile60', 'ultra', 'native',
      'native120', 'ultra90'].includes(S.streamPreset)) {
  S.streamPreset = 'mobile60';
}
const saveS = () => localStorage.setItem('meow_vnc', JSON.stringify(S));

const QUALITY_MAP = { 1: 4, 3: 3, 6: 2, 9: 1 };   // qualityLevel -> compressionLevel(省流靠降 JPEG 质量, 避免高 zlib 拖慢 x11vnc CPU)

// ================= 连接管理(自动重连) =================
let rfb = null;
let streamCli = null;
let streamRates = null;
// 高刷档解不了/降档时退回的同族 60fps 档
const HI_FALLBACK = { native120: 'native', ultra90: 'ultra' };
// ---- 档位策略: **只在"出不了帧"时才降档** ----
// 用户明确要求: 进入页面时按链路自动选一次档(见 PATH_PRESET / fetchLinkPath), 之后就
// 不许再自动降档/切档乱搞 —— 以前那套"帧龄超了就连环降档、网络好了再自动升档"实测只会
// 让画面在几个码率档之间来回跳, 每跳一次服务端就重启一次 ffmpeg, 观感是"一时清楚一时糊"。
//
// 现在允许的自动行为只有两个, 而且都只在**根本没出过画面**时:
//   1. fetchLinkPath(): 首次进入、还没连上过时按链路定档;
//   2. 高刷兜底(下方 4s 无首帧): 解码器解不了 90/120fps 时退回同族 60fps 档。
// 一旦出过帧(streamCli.lastDisplayAt 有值), 档位就只由用户点击决定。
// 拥塞不靠换档解决: 服务端会在 TCP 层按帧龄/在途预算做丢帧(见 stream_engine 的
// _eco_congested), 客户端不再参与"自动降档"这件事。

// ---- 链路类型: 直连 / peer relay / DERP ----
// 由服务端读 tailscale status 判定, 决定默认档位与播放缓冲。
let linkBufferMs = 60;
// 直连/本机默认**原画120**(2880×1920@120, 32M): 这台机器实测能稳跑 118~121fps,
// 手机端画到 ~90fps(客户端绘制瓶颈, 不影响观感), 描述见 README 的「高刷档」。
// 中继默认移动60; DERP 走省流24。手选过档位(presetManual)就不再被链路覆盖。
const PATH_PRESET = { direct: 'native120', 'peer-relay': 'mobile60', derp: 'cellular', local: 'native120' };
const PATH_BUFFER = { direct: 60, 'peer-relay': 160, derp: 220, local: 60 };
function fetchLinkPath() {
  return fetchAbort('/api/path', 6000).then((r) => r.json()).then((j) => {
    window.showLinkState?.(j?.path);
    const p = (j && j.path) || 'local';
    linkBufferMs = PATH_BUFFER[p] || 80;
    // 判定不出来(服务端刚起来/读不到 tailscale)时保留原档位: 以前会兜底成
    // 移动60 并写进本地存储, 下次进来就一直是低档。
    // 注意: 只在**还没连上过**时按链路定档。以前不看这个, /api/path 慢个两秒回来就把
    // 档位改回默认 -> applyQuality 又重启一次编码器 -> 用户看到"糊一下"。链路类型真正
    // 影响的是缓冲(bufferMs), 那个照常更新。
    if (!S.presetManual && !everConnected && PATH_PRESET[p]) {
      S.streamPreset = PATH_PRESET[p];
      saveS();
      syncEngineUI();
    }
    return p;
  }).catch(() => {
    window.showLinkState?.();
    linkBufferMs = 60;
    return 'local';
  });
}
let lastResyncAt = 0;      // 帧龄异常时重对时钟的节流时间戳
let streamMode = false;
let webrtcReady = false;
// HEVC: 只有 WebCodecs 能硬解才用(明文 HTTP 的 MSE 不走 HEVC, 避免兼容坑)
let hevcSupported = false, hevcFailed = false;
(function probeHevc() {
  if (typeof window.VideoDecoder !== 'function' || !VideoDecoder.isConfigSupported) return;
  try {
    VideoDecoder.isConfigSupported({
      codec: 'hvc1.1.6.L123.90', hardwareAcceleration: 'prefer-hardware',
    }).then((r) => { hevcSupported = !!(r && r.supported); }).catch(() => {});
  } catch (e) { /* 老浏览器没有这个 API */ }
})();
let streamMeta = null;
let streamCapLabel = '';
let streamLastBtnMask = 0;
let remoteTextCursor = false;
let connected = false;
let wantConnected = true;
let reconnectDelay = 1000;
let connectedAt = 0;
let discoTimer = 0;        // 断线后延迟弹提示的计时器(抖动已恢复就不弹)
let everConnected = false; // 连上过一次之后, 重连过程就不再弹中央提示
let reconnectTimer = 0;
let hideTimer = 0;
let autoSaver = false;
let autoSaverLevel = 0;    // 0=关闭, 1=轻度省流(q=3), 2=重度省流(q=1, 应对高延迟/DERP拥堵)
let slowSamples = 0, fastSamples = 0;
let viewerId = '', streamRtt = null;
let lastHbAt = 0;   // 上次给服务端发 hb 的时刻(见 tick 内说明)
// 进远程桌面的加载进度: 页面 -> 建立连接 -> 首帧画面(见 loadtip.js)
if (window.LoadTip) LoadTip.start(['页面', '样式', '建立连接', '首帧画面']);
let networkError = '';

// ---- 图传实际帧率/码率 ----
// 为什么要显示这个: "延迟 <50ms 但画面很卡"是很常见的情况 —— 延迟量的是
// HTTP 往返(几毫秒级), 而卡不卡取决于**每秒真正收到多少帧、多少数据**。
// 两者是完全不同的指标, 只显示延迟会让人误判。
// ---- 画面延时(帧龄) ----
// 服务端每推一块画面前会先发一条 {"t":"f","s":<服务端毫秒>} 的**文本**帧,
// s 是它**从 x11vnc 收到这块字节**的时刻。配合 /api/time 的时钟对齐,
// 就能算出"屏幕上这一帧是多少秒以前的"。
//
// 注意这和 noVNC 自己的协议无关: noVNC 只吃二进制 RFB 字节流, 文本帧会把协议
// 顶乱 —— 所以下面 CountingWS 里那层监听会把它拦掉(stopImmediatePropagation)。
let clockOff = 0, clockOk = false, frameSentAt = 0, frameArrivedAt = 0, streamBufMs = 0;
let curFrameAge = null;      // 最近一帧**到达时**的"年龄"(ms)

// 延时显示(约定): **<1s 用整数毫秒**(3ms / 999ms), **>=1s 用秒**
// (1.005s / 10.12s / 100.1s —— 秒这一档小数位随量级自适应, 宽度基本恒定)。
// 采集模块 / 远程桌面 / 一键自检三处同一套, 改的时候一起改。
const fmtLag = (ms) => {
if (ms == null || !isFinite(ms) || ms < 0) return '--';
if (ms < 1000) return Math.round(ms) + 'ms';
const sec = ms / 1000;
return sec.toFixed(sec < 10 ? 3 : sec < 100 ? 2 : 1) + 's';
};
// 红黄绿(自己定的门槛):
//   画面延时  绿 <0.3s   黄 <1s   红 >=1s
//   帧率      绿 >=15fps 黄 >=5fps 红 <5fps
//             帧率 0 不上色 —— 桌面没变化时 x11vnc 本来就不发帧, 那不是故障。
const lvLagVnc = (ms) => (ms == null ? '' : ms < 300 ? 'ok' : ms < 1000 ? 'warn' : 'bad');
const lvFpsVnc = (f) => (!f ? '' : f >= 15 ? 'ok' : f >= 5 ? 'warn' : 'bad');

async function syncClock() {
  const c0 = Date.now();
  const rs = await Promise.all([0, 1, 2].map(() =>
    fetch('/api/time', { cache: 'no-store' })
      .then((r) => r.json()).then((j) => ({ j, t: Date.now() }))
      .catch(() => null)));
  let best = null;
  for (const x of rs) {
    if (!x || typeof x.j.s !== 'number') continue;
    const rtt = x.t - c0;
    if (!best || rtt < best.rtt) best = { rtt, off: x.j.s - (c0 + rtt / 2) };
  }
  if (best) { clockOff = best.off; clockOk = true; }
}
syncClock();
setInterval(() => { if (!document.hidden) syncClock(); }, 30000);      // 手机网络会变, 定期重新对一次(后台暂停)

let wsRxBytes = 0;          // 收到的总字节(累加)
let fbFrames = 0;           // FramebufferUpdate 次数(累加)
let rateAt = 0, rateBytes0 = 0, rateFrames0 = 0;

// ---- 连接冷却: 防止"翻档 -> 重启 -> 再翻档"的抖动 ----
// 起因: 实测一秒内连了 ultra90 -> native -> native120 三路(见 audit.log)。每换一次档
// 服务端就重启一次 ffmpeg, 码控缓冲重新充能 + 分辨率也变了(1920 vs 2880) —— 用户看到的
// 就是"一时清楚一时糊"。所有**非用户触发**的重连(看门狗/高刷兜底/链路刷新)都要过这道闸;
// 用户手点档位用 connect(true) 直接放行, 保持"点了就换"的手感。
const CONNECT_COOLDOWN_MS = 1500;
let lastConnectAt = 0;
function connectAllowed(now, lastAt, force) {
  return !!force || !lastAt || (now - lastAt) >= CONNECT_COOLDOWN_MS;
}

function connect(force) {
  const _now = Date.now();
  if (!connectAllowed(_now, lastConnectAt, force)) return;   // 冷却中: 直接忽略
  lastConnectAt = _now;
  clearTimeout(reconnectTimer);
  resetDragLock(true);
  if (streamCli) { try { streamCli.disconnect(); } catch (e) {} streamCli = null; }
  if (rfb) { try { rfb.disconnect(); } catch (e) {} rfb = null; }
  streamMode = false;
  streamMeta = null;
  streamCapLabel = '';
  streamLastBtnMask = 0;
  remoteTextCursor = false;
  connected = false;
  desktopIme.release();
  networkError = '';
  if ((S.engine === 'stream' || S.engine === 'webrtc') && (webrtcReady || StreamClient.supported())) {
    connectStream();
    return;
  }
  if (!everConnected) {
    // 首次连接才在中央提示; 重连时不弹 —— 否则每次抖动都会闪一下中央文字
    overlay.style.display = 'flex';
    overlayMsg.className = '';
    overlayMsg.textContent = '正在连接远程桌面…';
  } else {
    overlay.style.display = 'none';
  }
  $('vnc-reconnect').style.display = 'none';
  setStatus(everConnected ? '重连中…' : '连接中…');
  releaseOverlay();

  const proto = location.protocol === 'https:' ? 'wss' : 'ws';
  viewerId = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
  streamRtt = null;
  // 统计码率: 临时包一层 WebSocket 数收到的字节数 —— noVNC 在构造 RFB 时
  // 就会建连, 所以只在这几行里替换, 建完立刻还原, 不影响别的地方。
  const NativeWS = window.WebSocket;
  function CountingWS(...a) {
    const w = new NativeWS(...a);
    w.addEventListener('message', (ev) => {
      const d = ev.data;
      if (typeof d === 'string') {
        wsRxBytes += d.length;
        // 服务端只在这条 RFB 流之外发错误提示; 画面时间戳走的是**旁路通道**
        // (见下面 openTimeChannel), 所以这里不再需要拦文本帧。
        try {
          const msg = JSON.parse(d);
          if (msg.t === 'err') {
            networkError = msg.d || '远程桌面连接失败';
            showInputAlert(networkError, 'network');
          }
        } catch (e) { /* 不是 JSON, 交给 noVNC */ }
      }
      else if (d && d.byteLength) wsRxBytes += d.byteLength;
    });
    return w;
  }
  CountingWS.prototype = NativeWS.prototype;
  CountingWS.CONNECTING = 0;
  CountingWS.OPEN = 1;
  CountingWS.CLOSING = 2;
  CountingWS.CLOSED = 3;
  let r;
  try {
    window.WebSocket = CountingWS;
    r = new RFB($('screen'), `${proto}://${location.host}/ws/vnc?viewer=${viewerId}`, { shared: true });
  } finally {
    window.WebSocket = NativeWS;
  }
  rfb = r;
  lastFbPointer = null;
  // 普通画布由 noVNC 直接发鼠标，触控板走 sendPointer；两条路径统一记录。
  const origMouse = r._sendMouse.bind(r);
  r._sendMouse = function (x, y, buttons) {
    if (rfb === r && r._rfbConnectionState === 'connected' && !r._viewOnly) {
      lastFbPointer = { x: r._display.absX(x), y: r._display.absY(y) };
    }
    return origMouse(x, y, buttons);
  };
  // 只计完整更新；分包时同一条更新会多次调用 _framebufferUpdate。
  // 属于内部方法, 版本换了可能失效 —— 所以套 try, 失效就只显示码率。
  try {
    const origFb = r._framebufferUpdate.bind(r);
    r._framebufferUpdate = function () {
      const complete = origFb();
      if (complete) {
        fbFrames++;
        if (window.LoadTip) LoadTip.step('首帧画面');   // 第一帧真的画出来才算加载完
        // 和采集模块同一个口径: 记的是**帧到达那一刻**, 延时在显示时才算。
        // 为什么要分开: /api/time 的时钟对齐是异步的, 首帧常常在它完成之前
        // 就到了 —— 那时算不了。桌面静止时又不会再来新帧, 于是那一栏会永远
        // 停在 "--"。先记到达时刻, 等时钟对齐好再回头算, 就没这个问题。
        frameArrivedAt = Date.now();
      }
      return complete;
    };
  } catch (e) { /* 无所谓 */ }
  r.scaleViewport = true;
  r.background = '#000000';
  // 由页面统一管理软键盘收起，避免 noVNC 再把焦点抢到 canvas。
  r.focusOnClick = false;
  applyQuality();

  r.addEventListener('connect', () => {
    if (rfb !== r) return;
    if (window.LoadTip) LoadTip.step('建立连接');
    connected = true;
    desktopIme.focus();
    // 先按真实鼠标位置摆好 ○; 拿不到再退回居中(virtInit)
    virtInitFromServer().then((ok) => { if (!ok && !virt.ok) virtInit(); });
    openTimeChannel();
    connectedAt = Date.now();
    everConnected = true;
    clearTimeout(discoTimer);          // 抖动已恢复, 不用弹提示了
    overlay.style.display = 'none';
    $('vnc-reconnect').style.display = 'none';
    setStatus('已连接');
    if ($('vnc-input-alert').dataset.kind === 'network') clearInputAlert();
    $('pad-cursor').style.display = S.drawCursor !== false ? 'block' : 'none';
    startPing();                       // 右上角实时延迟
  });

  r.addEventListener('disconnect', (e) => {
    if (rfb !== r) return;
    connected = false;
    desktopIme.release();
    resetDragLock(false);
    releaseHold();          // 断连时必须松开按住的 Alt, 否则远端修饰键卡死
    const clean = e.detail && e.detail.clean;
    // **先别弹中央提示**。手机锁屏/切网络/切后台常常只造成几秒抖动, 一断就在
    // 画面正中冒出"已断开"会一闪一闪的, 看着像故障(用户反馈)。
    // 只把小字状态改掉; 真的 5s 还没连上才在中央提示。
    clearTimeout(discoTimer);
    // 顺便把断开原因记在状态栏, 下次出问题能直接看出是哪一类
    const why = e.detail && e.detail.clean === false ? '异常断开' : '连接关闭';
    setStatus(`重连中…(${why})`);
    discoTimer = setTimeout(() => {
      if (connected) return;
      overlay.style.display = 'flex';
      overlayMsg.className = clean ? '' : 'err';
      overlayMsg.textContent = networkError || (navigator.onLine === false
        ? '本机网络不可用，等待网络恢复' : '连接中断，正在自动重连');
      $('vnc-reconnect').style.display = 'inline-block';
      setStatus('未连接');
    }, 5000);
    $('pad-cursor').style.display = 'none';
    closeTimeChannel();
    releaseOverlay();
    stopPing();
    renderPing(null);
    if (wantConnected && !document.hidden) scheduleReconnect();
  });

  // 远端剪贴板变化 -> 同步到面板
  r.addEventListener('clipboard', (e) => {
    if (rfb !== r) return;
    onRemoteClipboard((e.detail && e.detail.text) || '');
  });
}

function connectStream() {
  streamMode = true;
  streamRates = null;
  frameSentAt = frameArrivedAt = streamBufMs = 0;
  curFrameAge = null;
  rateAt = 0;
  if (!everConnected) {
    overlay.style.display = 'flex';
    overlayMsg.className = '';
    overlayMsg.textContent = '正在启动 H.264 极速视频流…';
  } else {
    overlay.style.display = 'none';
  }
  $('vnc-reconnect').style.display = 'none';
  setStatus(everConnected ? '重连中…' : '启动极速流…');
  releaseOverlay();

  viewerId = Date.now().toString(36) + '-' + Math.random().toString(36).slice(2);
  streamRtt = null;
  closeTimeChannel();

  // 仅当用户显式切到 webrtc 模式且网关就绪时走 go2rtc WebRTC;
  // 默认 stream 模式直连本机 /ws/stream (无 RTSP 中转、无冷启动等待、延迟最低)。
  const useWebrtc = (S.engine === 'webrtc') && webrtcReady && WebRTCClient.supported();
  const capMode = StreamClient.supported() ? detectStreamMode() : null;
  const wantHevc = !useWebrtc && !hevcFailed && hevcSupported &&
                   !!(capMode && capMode.mode === 'webcodecs');
  const ClientCtor = useWebrtc ? WebRTCClient : StreamClient;
  const cli = new ClientCtor($('screen'), {
    watchDisplay: !useWebrtc,
    bufferMs: linkBufferMs,   // 播放缓冲按链路固定: 直连 60ms / 中继 160ms / DERP 220ms
    onConnect(meta, cap) {
      if (streamCli !== cli) return;
      const firstConnect = !connected;
      streamMeta = meta;
      if (wantHevc && meta && meta.encoder && meta.encoder !== 'hevc_vaapi') {
        // 服务端没切成 HEVC(没探测到硬编/参数不对) —— 按 H.264 继续, 不用重连。
        hevcFailed = true;
      }
      streamCapLabel = (cap && cap.label ? cap.label : '')
        + (!useWebrtc && meta && meta.encoder === 'h264_vaapi' ? ' · VAAPI' : '');
      if (window.LoadTip) LoadTip.step('建立连接');
      connected = true;
      if (firstConnect) {
        desktopIme.focus();
        connectedAt = Date.now();
        everConnected = true;
        clearTimeout(discoTimer);
        overlay.style.display = 'none';
        $('vnc-reconnect').style.display = 'none';
        setStatus('已连接');
        if ($('vnc-input-alert').dataset.kind === 'network') clearInputAlert();
        invalidateRect();
        virtInitFromServer().then((ok) => { if (!ok && !virt.ok) virtInit(); });
        $('pad-cursor').style.display = 'none';
        applyCursorSize();               // 拿到画面宽度后按显示比例定光标大小
        if (virt.ok) placeCursor();      // 光标改由客户端画(箭头/工字), 见 #stream-cursor
        startCursorSync();
        startPing();
      }
      syncEngineUI();
      renderFsInfo();
    },
    onCursor(isText) {
      if (streamCli !== cli) return;
      remoteTextCursor = !!isText;
      streamCursor?.classList.toggle('text', remoteTextCursor);
      if (!remoteTextCursor && pendingKbCloseTimer) {
        cancelPendingKbClose();
        if (kbOpen && !kbPinned && S.smartKb !== false) {
          setKb(false);
          smartKb.reset();
        }
      }
    },
    onPointer(fx, fy) {
      if (streamCli !== cli) return;
      // 服务端的真实指针采样(60Hz, 高刷档 120Hz): 记下来, 由 placeCursor 决定用哪个源。
      remotePtr = { x: Math.max(0, Math.min(1, fx)), y: Math.max(0, Math.min(1, fy)) };
      // 自己刚动过就先跟手指走(否则回声会把箭头往回拽), 400ms 后再交回真实指针。
      if (Date.now() - lastVirtInputAt >= 400) placeCursor();
    },
    onFrame(tsMs, bytes, bufMs = 0) {
      if (streamCli !== cli) return;
      fbFrames++;
      wsRxBytes += bytes;
      frameSentAt = tsMs || 0;
      frameArrivedAt = Date.now();
      streamBufMs = typeof bufMs === 'number' && isFinite(bufMs) ? Math.max(0, bufMs) : 0;
      if (window.LoadTip) LoadTip.step('首帧画面');
    },
    onError(msg) {
      if (streamCli !== cli) return;
      if (wantHevc) {
        // HEVC 解码这条路走不通: 记住, 本页后面都用 H.264 重连。
        hevcFailed = true;
        showPadToast('HEVC 解码不可用，已切回 H.264');
        connect();
        return;
      }
      if (useWebrtc) {
        // WebRTC UDP 建连失败时自动回退到本机 H.264 WS 极速流, 不中断体验
        S.engine = 'stream';
        saveS();
        showPadToast('WebRTC 不可用，已自动切回 H.264 极速流');
        connectStream();
        return;
      }
      networkError = msg || '极速视频流异常';
      showInputAlert(networkError + '（可切回 VNC）', 'network');
    },
    onDisconnect(detail) {
      if (streamCli !== cli) return;
      const uptimeMs = connectedAt ? Date.now() - connectedAt : 0;
      connected = false;
      desktopIme.release();
      resetDragLock(false);
      releaseHold();
      clearTimeout(discoTimer);
      if (detail?.reason && !useWebrtc) {
        showPadToast(detail.reason + '，正在重连');
      }
      const why = detail?.reason || (detail && detail.clean === false ? '异常断开' : '连接关闭');
      setStatus(`重连中…(${why})`);
      discoTimer = setTimeout(() => {
        if (connected) return;
        overlay.style.display = 'flex';
        overlayMsg.className = detail && detail.clean ? '' : 'err';
        overlayMsg.textContent = networkError || '极速视频流中断，正在自动重连…';
        $('vnc-reconnect').style.display = 'inline-block';
        setStatus('未连接');
      }, 5000);
      $('pad-cursor').style.display = 'none';
      if (streamCursor) streamCursor.style.display = 'none';
      stopCursorSync();
      stopPing();
      renderPing(null);
      if (wantConnected && !document.hidden) scheduleReconnect();
    },
  });

  streamCli = cli;
  // 轻量 RFB 兼容垫片: 复用键盘快捷键、组合键、Alt+Tab 长按与生命周期管理
  rfb = {
    _rfbConnectionState: 'connected',
    _viewOnly: false,
    sendKey(ks, code, down) { if (streamCli === cli) cli.sendKey(ks, down); },
    sendCtrlAltDel() {
      if (streamCli !== cli) return;
      cli.sendKey(0xffe3, true); cli.sendKey(0xffe9, true); cli.sendKey(0xffff, true);
      cli.sendKey(0xffff, false); cli.sendKey(0xffe9, false); cli.sendKey(0xffe3, false);
    },
    disconnect() { cli.disconnect(); },
  };
  if (useWebrtc) {
    cli.connect(viewerId);
    // 若 5 秒内 UDP 未连通(如防火墙拦截 8555), 自动回退到 H.264 WS 极速流, 绝不卡死
    setTimeout(() => {
      if (streamCli === cli && !connected && !cli.closed) {
        S.engine = 'stream';
        saveS();
        showPadToast('WebRTC UDP 超时，已自动切回 H.264 极速流');
        connectStream();
      }
    }, 5000);
  } else {
    // 新连接绕开旧 TCP 积压，保留用户保存的档位。
    activeStreamPreset = S.streamPreset || 'ultra';
    cli.connect(viewerId, activeStreamPreset, null, wantHevc ? 'hevc' : '');
    if (wantHevc) {
      // 4 秒还没出图就当 HEVC 这条不行, 退回 H.264(首次出帧本来 <1s)。
      setTimeout(() => {
        if (streamCli === cli && !connected && !cli.closed && !hevcFailed) {
          hevcFailed = true;
          showPadToast('HEVC 起流超时，已切回 H.264');
          connect();
        }
      }, 4000);
    }
  }
  syncEngineUI();
}

function scheduleReconnect() {
  clearTimeout(reconnectTimer);
  if (navigator.onLine === false) { setStatus('网络已断开，等待恢复…'); return; }
  // 只有"连上并撑住 5 秒"才算成功, 才把间隔退回 1 秒。
  // 否则服务端一崩就是"连上->秒断->重置成1秒->再连"的死循环, 每秒轰炸一次
  // —— 手机看到的就是隔 1 秒闪一次重连, 桌面也被这些连接拖得更卡。
  if (connectedAt && Date.now() - connectedAt > 5000) reconnectDelay = 1000;
  connectedAt = 0;
  const base = reconnectDelay;
  // 加 ±15% 抖动, 避免多端同时断网恢复时一齐重连撞车
  const d = Math.max(500, Math.round(base * (0.85 + Math.random() * 0.3)));
  reconnectDelay = Math.min(Math.round(base * 1.8), 15000);
  overlayMsg.className = '';
  overlayMsg.textContent = `连接断开, ${Math.max(1, Math.round(d / 1000))} 秒后自动重连…`;
  reconnectTimer = setTimeout(connect, d);
}

$('vnc-reconnect').addEventListener('click', () => { wantConnected = true; connect(); });

// 切后台就主动断开: 手机锁屏/切走时 WebSocket 常常不干净地死掉, 会在 x11vnc 侧
// 留下僵尸客户端拖慢整个共享更新循环(这是"用一会儿就卡/连不上"的主因之一)。
document.addEventListener('visibilitychange', () => {
  if (document.hidden) {
    stopPing();
    clearTimeout(hideTimer);
    hideTimer = setTimeout(() => {
      if (S.bgKeep) return;             // 设置里选了"切后台仍保持连接"
      wantConnected = false;
      clearTimeout(reconnectTimer);
      if (rfb) { try { rfb.disconnect(); } catch (e) {} }
    }, 4000);
  } else {
    clearTimeout(hideTimer);
    wantConnected = true;
    if (!connected) connect(); else startPing();
  }
});
window.addEventListener('pagehide', () => {
  wantConnected = false;
  clearTimeout(reconnectTimer);
  closeTimeChannel();
  if (rfb) { try { rfb.disconnect(); } catch (e) {} }
});
window.addEventListener('offline', () => {
  clearTimeout(reconnectTimer);
  setStatus('网络已断开，等待恢复…');
});
document.addEventListener('visibilitychange', () => {
  // iOS/Android 切后台会把 AudioContext 挂起, 回来时得主动 resume。
  if (!document.hidden && lowAudio && lowAudio.ctx && lowAudio.ctx.state === 'suspended') {
    lowAudio.ctx.resume().catch(() => {});
  }
});
window.addEventListener('online', () => {
  if (!wantConnected || document.hidden) return;
  fetchLinkPath();
  // 切网后旧 TCP 可能仍显示 OPEN；直接重建，避免等待服务端超时。
  reconnectDelay = 1000;
  connect();
});

// ================= 右上角实时延迟 =================
// 用 /api/health 做一次极小请求测往返(HTTP RTT)。
// HTTP 测请求往返；服务端另外测 WebSocket 控制帧往返，不向 RFB 字节流塞消息。
// 5s 一次 + 指数平滑(避免数字乱跳); 点一下立刻重测。
let pingEma = 0, pingTimer = 0, pingBusy = false;

function renderPing(ms) {
  const el = $('vnc-ping');
  if (!el) return;
  if (ms == null) {
    el.textContent = '网络 --';
    el.className = 'ping bad';
  } else {
    // 这一栏量的是 **HTTP 往返(网络延迟)**, 不是画面延时 —— 标签写清楚,
    // 否则很容易以为"延迟 7ms"就等于画面延迟 7ms。
    el.textContent = '网络 ' + Math.round(ms) + 'ms';
    el.className = 'ping ' + (ms < 80 ? 'ok' : ms < 200 ? 'warn' : 'bad');
  }
  el.title = '网络数值为 HTTP 往返；旁边图传数值为画面连接的 WebSocket 心跳往返。';
  renderFsInfo();
}

// ---- 图传帧率 / 码率 / 通道往返 ----
// 每秒刷新一次。**卡不卡看帧率, 不看延迟**。
let lastKbs = 0, lastFps = 0;
let tailnetHint = '';

// 全屏信息区固定三行(空行自动省略):
//   ① 编码/档位 + 收/解        —— "流进来多少、解出来多少"
//   ② 绘/rAF/绘耗 + 状态        —— "手机这一端画得动吗"; 注意 rAF **不是面板刷新率**(见 rateDraw)
//   ③ 帧龄/带宽/网络/图传往返   —— 链路口径
function renderFsInfo() {
  const el = $('vnc-fs-info');
  if (!el) return;
  const video = [];
  if (streamMode) {
    // 高刷两档以前漏了映射, 信息行会直接显示 native120/ultra90 这种内部键名
    const pNames = { native120: '原画120', ultra90: '极速90', eco: '极弱20', cellular: '省流24', lite60: '省流60', mobile60: '移动60', ultra: '极速60', native: '原画60' };
    const pLabel = streamMeta && streamMeta.preset ? (pNames[streamMeta.preset] || streamMeta.preset) : '';
    const autoTag = streamMeta && streamMeta.autoScaled ? '(自动)' : '';
    // 编码器标签照服务端回报的来: HEVC 链路写 HEVC, 别一律写 H.264
    // (2026-12-14 修正: native120 实际跑的是 hevc_vaapi, 信息行却显示 H.264)。
    const enc = streamMeta && streamMeta.encoder;
    const codec = enc === 'hevc_vaapi' ? 'HEVC' : 'H.264';
    const hw = (enc === 'h264_vaapi' || enc === 'hevc_vaapi') ? '硬编' : '';
    video.push(codec + hw + (pLabel ? '·' + pLabel + autoTag : ''));
  }
  if (connected) video.push(rateCore());
  const draw = connected ? rateDraw() : '';
  const parts = [];
  if (connected) parts.push('画面 ' + fmtLag(curFrameAge) + ' 前');
  if (lastKbs) {
    parts.push(lastKbs >= 1024 ? (lastKbs / 1024).toFixed(1) + 'MB/s'
                               : lastKbs.toFixed(0) + 'KB/s');
  }
  parts.push(pingEma ? '网络 ' + Math.round(pingEma) + 'ms' : '网络 --');
  if (streamRtt != null) parts.push('图传往返 ' + Math.round(streamRtt) + 'ms');
  el.textContent = [video.join(' · '), draw, parts.join(' · '), tailnetHint]
    .filter(Boolean).join('\n');
}

// 用户要求这一栏显示**本地帧率**和**画面延时(=最新一帧是多少秒以前的)**。
// 以前显示的是 WebSocket 心跳往返 —— 那量的是控制帧 RTT, 不是画面有多旧
// (心跳很快但画面卡住的情况完全存在), 两回事。
// 帧率 0 不上色: 桌面静止时 x11vnc 本来就不发帧, 那不是故障。
let lastRateText = '', lastRateCls = '', lastRateTitle = '';
// 收/解: 链路与解码端。全屏信息区第一行用这个(与绘制分开, 见 renderFsInfo)。
function rateCore() {
  if (!streamRates) return lastFps.toFixed(0) + 'fps';
  const fmt = n => n == null ? '—' : n.toFixed(0);
  return `收 ${fmt(streamRates.received)} · 解 ${fmt(streamRates.decoded)} fps`;
}
// 绘/rAF/绘耗/状态: 手机这一端的绘制与浏览器出帧。全屏信息区**单独第二行**。
// rAF = requestAnimationFrame 每秒回调次数 = **浏览器交付给页面的节拍**, 不是面板刷新率。
//   2026-12-14 实测(手机面板全程恒定 120Hz): 全屏 rAF 稳 120、绘 100+;
//   窗口态(非全屏)静止 rAF 60, 触摸/滚动才抬到 120。所以 rAF=60 既不代表面板降频,
//   也不代表我们丢帧 —— 是浏览器在压帧。判断面板要看系统自带的"显示刷新率"。
// 绘 = 真正画到画布上的帧数, 一次 rAF 最多画一帧, 所以 rAF 一降绘必然跟着降;
// 绘耗 = 单帧 drawImage 的**调用**耗时(2880x1920 硬件加速实测 0.3~0.4ms, 不含 GPU 完成时间)。
function rateDraw() {
  if (!streamRates || streamRates.drawn == null) return '';
  const fmt = n => n == null ? '—' : n.toFixed(0);
  const out = [`绘 ${fmt(streamRates.drawn)} fps`];
  if (streamRates.raf) out.push(`rAF ${fmt(streamRates.raf)}`);
  if (streamRates.drawMs) out.push(`绘耗 ${streamRates.drawMs.toFixed(1)}ms`);
  // 状态不能省: 全屏 120 / 窗口 60 是同一台机器的两个量级, 混着比会得出完全错误的结论。
  // 单测里没有 fsOn, typeof 守卫让它自动跳过(不能捕获异常, 免得掩盖别的问题)。
  if (typeof fsOn === 'function') {
    out.push(fsOn() ? '全屏' : (streamRates.raf && streamRates.raf < 90 ? '窗口·压帧' : '窗口'));
  }
  return out.join(' · ');
}
// 单行版: 设置面板的 #stream-rates 与悬浮提示用(那里没有分行需求)。
// 丢帧数只在真的丢了才出现, 用来说明「绘 < 解」的差额去了哪。
function rateDetails() {
  const d = streamRates && streamRates.dropped;
  const drop = d >= 0.5 ? [`丢 ${d.toFixed(0)}`] : [];
  return [rateCore(), rateDraw(), ...drop].filter(Boolean).join(' · ');
}
function paintRate() {
  if (document.hidden) return;
  const el = $('vnc-rate');
  if (!el) return;
  // 帧龄 = 这一帧**到达时**有多旧(不含 noVNC 解码/绘制那几毫秒)。
  // 屏幕静止时没有新帧, 数字就停在上一次的值 —— 那正是"你看到的画面有多旧"。
  // 夹到 0 以上: 同采集模块 —— 画面延时和时钟对齐误差(±RTT/2)是同一个量级,
  // 直接相减经常是负数。负数表示"低于测量分辨率", 不是没数据。
  // 真实画面延时 = 网络传输帧龄 + 本地视频播放缓冲(MSE/WebRTC 抖动缓冲), 绝不虚报 0ms
  if (streamMode && !frameSentAt && frameArrivedAt) {
    curFrameAge = Math.max(0, streamBufMs);
  } else {
    const netAge = (clockOk && frameSentAt && frameArrivedAt)
      ? Math.max(0, frameArrivedAt + clockOff - frameSentAt) : null;
    curFrameAge = netAge == null ? null : netAge + (streamMode ? streamBufMs : 0);
  }
  let text, cls, title;
  if (!connected) {
    text = '画面 --';
    cls = 'ping bad';
    title = '';
  } else {
    text = `${streamRates && streamRates.drawn == null ? '收' : ''}${lastFps.toFixed(0)}fps · ${fmtLag(curFrameAge)} 前`;
    cls = 'ping ' + lvLagVnc(curFrameAge);
    const frames = streamRates ? rateDetails() : `更新 ${lastFps.toFixed(1)} fps`;
    title = `${frames} · ${lastKbs.toFixed(0)} KB/s · 估算帧龄 ${fmtLag(curFrameAge)}`;
    if (streamMode && streamRtt != null) title += ` · 图传往返 ${Math.round(streamRtt)} ms`;
  }
  if (text !== lastRateText) { el.textContent = text; lastRateText = text; }
  if (cls !== lastRateCls) { el.className = cls; lastRateCls = cls; }
  if (title && title !== lastRateTitle) { el.title = title; lastRateTitle = title; }
}

// 画面时间戳的旁路通道。
// 为什么不塞进 /ws/vnc: 那条是**纯 RFB 字节流**, 插文本帧会把 noVNC 顶乱,
// 而且裸 RFB 的测试客户端会直接报"不是 RFB 版本"。单独一条谁也不影响。
let timeWs = null;
function openTimeChannel() {
  closeTimeChannel();
  try {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const w = new WebSocket(`${proto}://${location.host}/ws/vnc-time?viewer=${encodeURIComponent(viewerId)}`);
    timeWs = w;
    w.onmessage = (ev) => {
      if (typeof ev.data !== 'string') return;
      try {
        const j = JSON.parse(ev.data);
        if (j.t === 'f') frameSentAt = j.s || 0;
      } catch (e) { /* 忽略 */ }
    };
    w.onclose = () => { if (timeWs === w) timeWs = null; };
  } catch (e) { timeWs = null; }
}
function closeTimeChannel() {
  if (!timeWs) return;
  const w = timeWs;
  timeWs = null;
  try { w.onclose = null; w.close(); } catch (e) { /* ignore */ }
}

function renderRate(fps, kbs) {
  lastFps = fps;
  lastKbs = kbs;
  paintRate();
  renderFsInfo();
}

// 帧率要 1 秒的窗口才准, 但延时数字没必要跟着等 —— 单独快刷一下,
// 手感跟采集模块那边(100ms)一致。
setInterval(paintRate, 300);

setInterval(() => {
  const now = Date.now();
  if (!rateAt) {
    rateAt = now; rateBytes0 = wsRxBytes; rateFrames0 = fbFrames;
    streamCli?.sampleRates?.(1);
    return;
  }
  const dt = (now - rateAt) / 1000;
  if (dt < 0.5) return;
  const fps = (fbFrames - rateFrames0) / dt;
  const kbs = (wsRxBytes - rateBytes0) / 1024 / dt;
  rateAt = now; rateBytes0 = wsRxBytes; rateFrames0 = fbFrames;
  streamRates = streamCli?.sampleRates?.(dt) ?? null;
  renderRate(streamRates?.drawn ?? fps, streamRates ? streamRates.kbps * 1000 / 8192 : kbs);
  const detail = $('stream-rates');
  if (detail) detail.textContent = streamRates && connected
    ? rateDetails() + ` · ${streamRates.kbps.toFixed(0)} kbps · RTT ${streamRtt == null ? '—' : Math.round(streamRtt) + ' ms'}`
    : '';
  // 高刷档(90/120fps)兜底: 解码器可能直接拒绝这个配置, 那第一帧永远等不到。
  // 4 秒还不出图就退回同族的 60fps 档(那几档是真机验过的), 不让用户对着黑屏猜。
  // 只在**本次会话**满 4 秒仍无首帧时才退回: 以前用全局 connectedAt, 换档后可能已经是
  // 上一轮的时间, 于是刚连上就立刻判"解不了" -> 退档 -> 再连, 形成抖动。
  const _sessAt = streamCli && streamCli.createdAt ? streamCli.createdAt : connectedAt;
  if (streamMode && connected && streamCli && !streamCli.lastDisplayAt && !hiFallbackDone &&
      HI_FALLBACK[S.streamPreset] && _sessAt && now - _sessAt >= 4000) {
    hiFallbackDone = true;
    const back = HI_FALLBACK[S.streamPreset];
    S.streamPreset = back;
      saveS();
    syncEngineUI();
    showPadToast('这台设备解不了高刷档，已退回 ' + back);
    connect();
  }
  // 每秒把手机实测的端到端画面年龄回报给服务端, 供弱网自适应迅速压低码率
  if (streamMode && streamCli && connected && typeof curFrameAge === 'number' && typeof streamCli.sendAge === 'function') {
    streamCli.sendAge(curFrameAge);
    // 显式心跳(5 秒一次): 服务端原来只靠 WS pong 判活, 而浏览器对服务端 ping 的 pong
    // 回执不可靠 -> 每 40 秒被误判为"客户端没了" -> 断流重连 -> 编码器重启 -> 画面一糊一清。
    // 这条 hb 是**我们自己的协议**, 只要页面活着就一定发得出来。
    if (now - lastHbAt >= 5000) { lastHbAt = now; try { streamCli.sendHeartbeat(); } catch (e) {} }
    // 档位不再由"帧龄/积压"驱动(见上方档位策略)。这里只做一件事: 帧龄大得不像话
    // (>10s)基本是对钟误差, 重新对一次时, 别让画面年龄读数一直错着。
    if (streamCli.opts?.watchDisplay && !document.hidden &&
        curFrameAge != null && curFrameAge > AGE_PLAUSIBLE_MAX_MS &&
        now - lastResyncAt > 10000) {
      lastResyncAt = now;
      syncClock();
    }
  }
}, 1000);

function fetchAbort(url, ms) {
  // 校园网/Tailscale 抖动时请求可能一直挂着 —— 挂住一次, pingBusy 就永远是 true,
  // 之后再也测不了(表现就是"画面 --"再也不恢复)。宁可这次算失败也别卡死。
  const ac = (typeof AbortController !== 'undefined') ? new AbortController() : null;
  const tm = ac ? setTimeout(() => ac.abort(), ms) : 0;
  return fetch(url, { cache: 'no-store', signal: ac ? ac.signal : undefined })
    .finally(() => { if (tm) clearTimeout(tm); });
}

async function pingOnce() {
  if (pingBusy) return;
  pingBusy = true;
  const t0 = performance.now();
  const viewer = viewerId;
  try {
    let response = await fetchAbort('/api/vnc/network?viewer=' + viewer, 10000);
    // 兼容尚未重载的服务端；前端补丁可先刷新使用。
    if (response.status === 404) response = await fetchAbort('/api/health?t=' + Date.now(), 10000);
    if (response.status === 401 || response.redirected) throw new Error('登录已失效，请重新登录');
    if (!response.ok) throw new Error(`连接检测失败（HTTP ${response.status}）`);
    const channel = await response.json();
    if (viewer !== viewerId) return;
    // 服务端只回"有几台活跃设备在直连/中继"(不回设备名/系统/DERP 区域), 这里只判有无。
    const tp = channel.tailnetPath || {};
    const direct = (tp.direct || 0) > 0;
    const relay = (tp.relay || 0) > 0;
    tailnetHint = direct || relay ? '活跃设备路径：' + (direct && relay ? '直连/中继' : direct ? '直连' : '中继') : '';
    const ms = performance.now() - t0;
    pingEma = pingEma ? pingEma * 0.6 + ms * 0.4 : ms;
    streamRtt = typeof channel.rttMs === 'number' ? channel.rttMs : null;
    const congestion = Math.max(ms, streamRtt ?? 0, channel.sendMs ?? 0);
    updateAutoSaver(congestion);
    if (connected && channel.active === false) {
      setStatus('画面连接失效，重连中…');
      connect();
      return;
    }
    if (connected) setStatus(congestion >= 1000
      ? (autoSaver ? '图传拥堵 · 自动省流' : '图传拥堵') : '已连接');
    if ($('vnc-input-alert').dataset.kind === 'network') clearInputAlert();
    renderPing(S.showPing ? pingEma : null);
  } catch (e) {
    if (viewer !== viewerId) return;
    updateAutoSaver(10000);
    const reason = e.name === 'AbortError' ? '网络请求超时（10秒）'
      : e instanceof TypeError ? '网络请求失败，请检查网络连接' : e.message;
    if (connected) setStatus(reason);
    showInputAlert(reason, 'network');
    renderPing(null);
  } finally {
    pingBusy = false;
  }
}

function startPing() {
  stopPing();
  // 自动画质需要持续测量；关闭延迟显示只影响显示。
  pingOnce();
  pingTimer = setInterval(pingOnce, 5000);
}
function stopPing() {
  if (pingTimer) { clearInterval(pingTimer); pingTimer = 0; }
}
// 顶栏那个「网络」胶囊已按用户要求去掉(只保留帧率+延时); 全屏信息行里还留着。
// 元素没了就别绑 —— 否则这一行会抛错, 后面的代码全不执行。
const pingEl = $('vnc-ping');
if (pingEl) pingEl.addEventListener('click', () => { pingEma = 0; pingOnce(); });

// ================= 键盘 =================
// 2026-09-14 修复的 5 个问题:
//   1. 没有修饰键: 手机上无法发 Ctrl+C/V/Z、Alt+Tab、Shift+方向键。现在有粘滞
//      修饰键(Ctrl/Alt/Shift/Super)+ 快捷键条, 软键盘输入也吃修饰键。
//   2. 没有 Tab/Esc/方向键: 手机软键盘根本没有这些键, 而 keydown 映射只有在
//      能按到物理键时才有效 —— 等于完全发不出去。现在快捷键条里有。
//   3. 输入法重复上屏: compositionend 里发了字符并把 composing 置回 false,
//      但浏览器紧接着还会再派发一次 input(此时 composing 已是 false), 于是同一批
//      字符被发两遍。改成按"文本 + 时间窗"去重, 与事件先后顺序无关。
//   4. enterkeyhint="done" 让软键盘回车键变成"完成", 通常只收起键盘而不产生回车。
//      已改为 enter。
//   5. 点图传会抢走焦点: noVNC 给 canvas 设了 tabindex=-1 并在 mousedown/touchstart
//      上 focus() 它, 于是隐藏输入框失焦、软键盘收起、再打字就没反应。
//      现在关闭 noVNC 的 focusOnClick, 焦点完全由"键盘"按钮掌控。
function canSend() { return rfb && connected; }

const MODS = [
  { key: 'ctrl', label: 'Ctrl', keysym: 0xffe3, code: 'ControlLeft' },
  { key: 'alt', label: 'Alt', keysym: 0xffe9, code: 'AltLeft' },
  { key: 'shift', label: 'Shift', keysym: 0xffe1, code: 'ShiftLeft' },
  { key: 'super', label: 'Super', keysym: 0xffeb, code: 'MetaLeft' },
];
const modsActive = { ctrl: false, alt: false, shift: false, super: false };

const SPECIAL = {
  esc: [0xff1b, 'Escape'], tab: [0xff09, 'Tab'], enter: [0xff0d, 'Enter'],
  backspace: [0xff08, 'BackSpace'], delete: [0xffff, 'Delete'],
  up: [0xff52, 'ArrowUp'], down: [0xff54, 'ArrowDown'],
  left: [0xff51, 'ArrowLeft'], right: [0xff53, 'ArrowRight'],
  home: [0xff50, 'Home'], end: [0xff57, 'End'],
  pgup: [0xff55, 'PageUp'], pgdn: [0xff56, 'PageDown'],
  prtsc: [0xff61, 'PrintScreen'], insert: [0xff63, 'Insert'],
};

// 粘滞修饰键: 按一次点亮, 下一次按键带上它, 用完自动熄灭
function clearMods() {
  for (const m of MODS) {
    if (modsActive[m.key]) {
      modsActive[m.key] = false;
      const b = document.querySelector(`#keybar [data-mod="${m.key}"]`);
      if (b) b.classList.remove('on');
    }
  }
}

function withMods(fn) {
  if (!canSend()) return;
  const held = MODS.filter((m) => modsActive[m.key]);
  for (const m of held) rfb.sendKey(m.keysym, m.code, true);
  fn();
  for (const m of held.slice().reverse()) rfb.sendKey(m.keysym, m.code, false);
  clearMods();
}

function tapKey(keysym, code) {
  withMods(() => {
    rfb.sendKey(keysym, code, true);
    rfb.sendKey(keysym, code, false);
  });
}

function keysymFor(cp) {
  if (cp === 10 || cp === 13) return 0xff0d;  // Return
  if (cp >= 0x20 && cp <= 0xff) return cp;    // Latin-1 直接映射
  if (cp < 0x20) return 0;                    // 其它控制字符无法映射
  return 0x01000000 | cp;                     // Unicode keysym 区段
}

function cleanText(s) { return String(s).replace(/[\r\n]/g, ''); }

// 非 ASCII(中文/emoji 等)**不能**走 RFB 的 keysym 通道。
// 实测定位: 打 64 个中文, 前端确实发出了 128 条 keyEvent, 但 X(xev) 只收到 16 个,
// 而且 keysym 全乱。原因是 x11vnc 收到 Unicode keysym 时必须临时重映射一个 keycode
// 才能落到 X, 连发时它跟不上, 就丢/串了 —— 这正是"输入长度有限制 / 打一半就没了"。
// 纯 ASCII 不受影响(实测 144/144 全到)。
// 所以非 ASCII 改走服务端 xdotool type(它自己做重映射且带间隔), 实测 9/9 全到。
let typeBuf = [], typeTimer = 0;
// 同一时刻只允许一个 /api/type 在飞。
// 服务端虽然已经把 xdotool 串行化了, 但前端若不自律, 后一批请求会在前一批
// 还没被处理时就入队 —— 队列里堆着的批次越多, 屏幕上出现得越晚, 手感就是
// "卡一下然后突出来一串"。这里卡住不发, 反而更快也更连贯。
let typeBusy = false;

// 我们自己改动过剪贴板后, x11vnc 会把变更广播回来。这段时间内一律忽略 ——
// 否则每敲一批字都会冒一条"剪贴板已变化", 纯噪音。
let selfClipUntil = 0;

// 键入失败一定要让用户看见。否则他以为自己没打上, 会反复重打, 越打越乱;
// 更糟的是旧代码会偷偷改走 RFB, 产出"上辈子打的字", 完全无法归因。
let typeErrTimer = 0;
function showInputAlert(msg, kind = 'input') {
  $('vnc-input-alert-text').textContent = msg;
  $('vnc-input-alert').classList.add('show');
  $('vnc-input-alert').dataset.kind = kind;
}
function clearInputAlert() { $('vnc-input-alert').classList.remove('show'); }
$('vnc-input-alert-close').addEventListener('click', clearInputAlert);
function showTypeErr(msg) {
  const text = '键入失败: ' + msg;
  showInputAlert(text);
  try { setStatus(text); } catch (e) { /* 页面还没初始化 */ }
  if (typeof clipStatus === 'function') clipStatus(text, true);
  clearTimeout(typeErrTimer);
  typeErrTimer = setTimeout(() => {
    try { setStatus(connected ? '已连接' : '未连接'); } catch (e) {}
  }, 4000);
}

function flushType() {
  clearTimeout(typeTimer);
  if (typeBusy) return;                  // 上一批还没落地; 回来时 .finally 会续上
  // 文本和特殊按键共用顺序队列，回车不能抢在 HTTP 文本前抵达。
  while (typeof typeBuf[0] === 'function') {
    try {
      const pending = typeBuf.shift()();
      if (pending && typeof pending.then === 'function') {
        typeBusy = true;
        Promise.resolve(pending).catch((e) => {
          releaseHold(); typeBuf = []; showTypeErr(e.message);
        }).finally(() => {
          typeBusy = false;
          if (typeBuf.length) flushType();
        });
        return;
      }
    }
    catch (e) { typeBuf = []; showTypeErr(e.message); return; }
  }
  // 合并本次要发的一批文本(若队首是“原子替换”对象 {bs, text}, 先带上退格数再把后续纯文本并进来)
  let bs = 0;
  const text = [];
  if (typeBuf.length && typeBuf[0] && typeof typeBuf[0] === 'object') {
    const item = typeBuf.shift();
    bs = item.bs || 0;
    if (item.text) text.push(item.text);
  }
  while (typeBuf.length && typeof typeBuf[0] === 'string') text.push(typeBuf.shift());
  const s = text.join('');
  if (!s && !bs) return;
  releaseHold();                         // 切窗后再键入时不能仍按着 Alt
  typeBusy = true;
  const ac = new AbortController();
  // 15 秒足够本地 xdotool 敲完 normal 批次(5000 字约 10 秒)。别设太长 ——
  // 一次卡住期间 typeBuf 会一直攒, 攒够了再一次性发出去, 就是"上次的内容"。
  const to = setTimeout(() => ac.abort(), 15e3);
  const payload = bs ? { text: s, mode: S.typeMode || 'auto', backspaces: bs }
    : { text: s, mode: S.typeMode || 'auto' };
  fetch('/api/type', {
    method: 'POST', headers: { 'Content-Type': 'application/json' },
    body: JSON.stringify(payload), signal: ac.signal,
  }).then((r) => r.json().then((j) => [r.status, j]).catch(() => [r.status, null]))
    .then(([st, j]) => {
      if (j && j.ok) { clearInputAlert(); return; }
      typeBuf = [];
      // **绝不再静默回退到 RFB 直发。**
      // 那条路送出去的按键会被远端 fcitx 收进预编辑缓冲: 屏幕上什么都不显示,
      // 攒到某次提交时一次性冒出来 —— 用户看到的就是"打这个出来的是上次的内容"。
      // 中文回退过去更是直接变乱码。宁可明确报错, 也不要产出这种鬼影文字。
      const err = (j && (j.err || j.msg)) || `HTTP ${st}`;
      showTypeErr(err + '；后续排队输入已停止');
    }).catch(() => {
      // 断网/超时后无法知道服务端是否已经处理。直接重发会让文字重复。
      typeBuf = [];
      showTypeErr('网络异常，送达状态未知；后续排队输入已停止，请检查远端窗口后再重试');
    }).finally(() => {
    clearTimeout(to);
    typeBusy = false;
    // /api/type 在 GUI 应用里是走剪贴板投递的, 等于我们改了剪贴板
    selfClipUntil = Date.now() + 2500;
    if (typeBuf.length) flushType();      // 排队期间又攒了新字, 接着发
  });
}

function queueType(s) {
  typeBuf.push(s);
  clearTimeout(typeTimer);
  // 攒一下, 一句话一次请求。间隔由设置面板的「输入响应」控制。
  typeTimer = setTimeout(flushType, Number(S.typeBatch) || 80);
}

// 原子“退格 + 写入”入队: 专门解决手机输入法自动配对 “” / () / 【】 或英文纠错时
// 需要删掉右侧符号再写入新字的问题 —— 退格与文本放进同一次 /api/type, 不再跨 WS/HTTP 竞态。
function queueReplace(bs, s) {
  typeBuf.push({ bs, text: s || '' });
  clearTimeout(typeTimer);
  typeTimer = setTimeout(flushType, Number(S.typeBatch) || 80);
}

// **所有文本一律走服务端 /api/type, 不再走 RFB 直发。**
// 原因: RFB 直发(tapKey/keysymFor)送出去的按键和真人敲键盘走同一条路, 会先被
// 远端 fcitx 截胡 —— 中文态下英文字母全进拼音候选框, 表现为"打错字/字被吞掉"。
// 服务端的 xdotool 通道会先用 fcitx-remote 把输入法捏成英文态再敲、打完还原,
// 是唯一可靠的路径。代价是每批多一次 HTTP 往返 + 80ms 攒批, 但正确 >> 快。
function sendText(s) {
  // **刻意不检查 canSend()**: 键入走的是 HTTP(/api/type -> 服务端 xdotool),
  // 本来就不需要 VNC 连着。而 VNC 一断就把输入静默丢掉, 是"打着打着没反应"的
  // 直接原因; 更糟的是重连后积攒的内容会一次性蹦出来, 看着像"打这个出上次的内容"。
  if (!s) return;
  queueType(s);
}

// ================= 隐藏输入框 -> 远端 (增量差分) =================
// 不再靠"哪个事件先来/内容一不一样"去猜, 而是**只认输入框里现在是什么**,
// 跟上次见到的做公共前缀差分: 被改掉的部分补退格, 新增的部分才发出去。
//
// 为什么必须这样: 手机输入法的事件顺序千变万化, 靠事件去重必漏。实测踩到的两次:
//   1) 打英文 recover -> compositionend 给 "recover"、紧接 input 给 "recover "
//      (多个尾随空格), 按整串比对就判成"没发过" -> recoverrecover
//   2) 打 refresh -> 字母先被逐条发出(r/e/f/l/e/r/e), 最后整个单词又被提交一次
// 差分天然幂等: 同样的内容再来一遍, 差出来是空的, 一个字都不会多发。
// 也不会吞重复字符(敲 `ll` / `-----` 每次都是纯新增, 照发)。
let composing = false;
let kbLast = '';                       // 上次同步时输入框的内容
let compGuardTimer = 0;
let emptyResetTimer = 0;

const DELETE_INPUT_TYPES = new Set([
  'deleteContentBackward',
  'deleteWordBackward',
  'deleteSoftLineBackward',
  'deleteByCut',
]);

function kbSync(opts) {
  opts = opts || {};
  const cur = cleanText(kb.value);
  if (cur && typeof emptyResetTimer !== 'undefined' && emptyResetTimer) {
    clearTimeout(emptyResetTimer);
    emptyResetTimer = 0;
  }
  if (cur === kbLast) return;          // 幂等: 内容没变就什么都不做
  const prev = Array.from(kbLast);
  if (!cur) {
    if (opts.allowDeleteEmpty && prev.length > 0) {
      kbLast = '';
      queueReplace(prev.length, '');
      return;
    }
    // 手机输入法在替换词/纠错前常先发一次清空再写入新词。
    // 若立刻把 kbLast 归零会丢掉退格, 导致新词直接拼在旧词后面(如 tailscscale)。
    // 延迟一个极短窗口再重置: 若下一拍立刻写入新词, 仍可基于旧 kbLast 做原子替换。
    clearTimeout(emptyResetTimer);
    emptyResetTimer = setTimeout(() => {
      emptyResetTimer = 0;
      if (!cleanText(kb.value) && !composing) kbLast = '';
    }, 24);
    return;
  }
  kbLast = cur;
  let i = 0;
  const chars = Array.from(cur);
  const n = Math.min(prev.length, chars.length);
  while (i < n && prev[i] === chars[i]) i++;
  const removed = prev.length - i;
  const added = chars.slice(i).join('');
  if (removed > 0) {
    queueReplace(removed, added);
  } else if (added) {
    sendText(added);
  }
  // 词尾空白处安全归零: 避免整段历史文本长期留在 textarea 里污染输入法后续预测与差分
  const hasPos = typeof kb.selectionStart === 'number';
  const atEnd = !hasPos || (kb.selectionStart === kb.value.length && kb.selectionEnd === kb.value.length);
  if ((typeof composing === 'undefined' || !composing) && atEnd && /\s$/.test(cur)) {
    kb.value = '';
    kbLast = '';
  }
}

kb.addEventListener('compositionstart', () => {
  composing = true;
  // 手机保留原有的超时保护，桌面端由下一次明确的非组合事件恢复。
  clearTimeout(compGuardTimer);
  clearTimeout(emptyResetTimer);
  emptyResetTimer = 0;
  // 桌面输入法选词可以停留很久，不能把未确认的拼音当成最终文本。
  if (desktopIme.enabled) return;
  compGuardTimer = setTimeout(() => {
    if (!composing) return;
    composing = false;
    kbSync();
  }, 4000);
});

kb.addEventListener('compositionend', () => {
  clearTimeout(compGuardTimer);
  clearTimeout(emptyResetTimer);
  emptyResetTimer = 0;
  composing = false;
  // 不读 e.data: 它和输入框实际内容可能不一致(尤其自动更正时), 一律以 kb.value 为准
  kbSync();
});

// 浏览器已结束选词，页面却没收到 compositionend。先同步已确认的文本，
// 再处理本次按键，避免方向键或回车先于文字抵达远端。
// 覆盖所有设备(含触屏/iPad 外接蓝牙键盘)，避免输入法异常中断后 composing 卡死。
function recoverDesktopComposition(e) {
  if (!composing || !resumesDesktopInput(e)) return;
  clearTimeout(compGuardTimer);
  composing = false;
  if (e.type === 'keydown') kbSync();
}

kb.addEventListener('input', (e) => {
  recoverDesktopComposition(e);
  if (composing || (e && (e.isComposing || e.inputType === 'insertCompositionText'))) return;
  kbSync({ allowDeleteEmpty: !!(e && DELETE_INPUT_TYPES.has(e.inputType)) });
});
kb.addEventListener('keydown', (e) => {
  recoverDesktopComposition(e);
  const hasMod = !!(e.ctrlKey || e.altKey || e.metaKey);
  if (!hasMod && (composing || e.isComposing || e.keyCode === 229)) return;
  if (!desktopIme.active && e.key === 'Escape' && fsOn()) fsKbGuardUntil = Math.max(fsKbGuardUntil, performance.now() + 1500);
  // 蓝牙键盘在「键盘锁定」状态下按 Ctrl+C/V/A、Alt+Tab、Shift+方向键、F1-F12 等快捷键直接转发
  // 即使中文输入法激活(keyCode=229/composing), 带 Ctrl/Alt/Meta 修饰键的组合仍优先转发
  if (canSend()) {
    const evs = [];
    if (dispatchShortcutKey(e, (ks, code, down) => evs.push([ks, code, down]))) {
      if (!composing && kb.value) { kb.value = ''; kbLast = ''; }
      sendOrderedKeys(evs);
      return;
    }
  }
  if (composing || e.isComposing || e.keyCode === 229) return;
  const map = { Enter: 'enter', Backspace: 'backspace', Escape: 'esc', Tab: 'tab',
    ArrowUp: 'up', ArrowDown: 'down', ArrowLeft: 'left', ArrowRight: 'right',
    Delete: 'delete', Home: 'home', End: 'end', PageUp: 'pgup', PageDown: 'pgdn',
    PrintScreen: 'prtsc', Insert: 'insert' };
  const name = map[e.key];
  if (name) {
    const hasPos = typeof kb.selectionStart === 'number';
    const atEnd = !hasPos || (kb.selectionStart === kb.value.length && kb.selectionEnd === kb.value.length);
    if (name === 'backspace' && kb.value && atEnd) {
      return;
    }
    e.preventDefault();                // 阻止软键盘再插入字符, 否则会发两遍
    // 这些功能键已由远端接管(光标移动/换行/删字), 但上面 preventDefault 导致本地隐藏输入框
    // 没跟着变 —— 立刻清零避免下次打字拿过期的 kbLast 做差分把符号删错。
    clearTimeout(emptyResetTimer);
    emptyResetTimer = 0;
    if (kb.value) { kb.value = ''; kbLast = ''; }
    sendSpecial(name);
  }
});

// 严格保序发送按键/快捷键序列:
//   - 若 /api/type 文本队列为空且不忙: 零延迟直发 WS(亚毫秒响应);
//   - 若队列里还有刚敲的文字没发完(80ms 攒批中或请求在途): 立刻刷出队列并把快捷键排在后面,
//     彻底杜绝 "打完命令立刻按 Enter / Backspace / Ctrl+C 时按键反超文本" 的乱序与吞字问题。
function sendOrderedKeys(evs) {
  if (!evs || !evs.length || !canSend()) return;
  const target = rfb;
  if (!typeBusy && !typeBuf.length) {
    releaseHold();
    for (const [ks, code, down] of evs) target.sendKey(ks, code, down);
    return;
  }
  typeBuf.push(() => {
    if (!canSend() || rfb !== target) return;
    releaseHold();
    for (const [ks, code, down] of evs) target.sendKey(ks, code, down);
  });
  flushType();
}

function sendSpecial(name) {
  const t = SPECIAL[name];
  if (!t) return;
  const target = rfb;
  const held = MODS.filter((m) => modsActive[m.key]);
  clearMods();
  typeBuf.push(() => {
    if (!canSend() || rfb !== target) throw new Error('按键未发送：画面连接已改变');
    releaseHold();
    for (const m of held) target.sendKey(m.keysym, m.code, true);
    target.sendKey(t[0], t[1], true);
    target.sendKey(t[0], t[1], false);
    for (const m of held.slice().reverse()) target.sendKey(m.keysym, m.code, false);
  });
  flushType();
}

// 快捷键条
document.querySelectorAll('#keybar [data-mod]').forEach((b) => {
  b.addEventListener('click', () => {
    const k = b.dataset.mod;
    modsActive[k] = !modsActive[k];
    b.classList.toggle('on', modsActive[k]);
  });
});
document.querySelectorAll('#keybar [data-key]').forEach((b) => {
  b.addEventListener('click', () => sendSpecial(b.dataset.key));
});
// 需要**按住**修饰键才成立的 combo, 值是"多久没动静就松手"(ms)。
// Alt+Tab 是典型: GNOME 的窗口切换器只在 Alt 保持按下期间存在, 松开 Alt 才提交。
// 旧实现 Alt↓ Tab↓ Tab↑ Alt↑ 一股脑连发, 切换器常常还没被抓住就结束了 ——
// 表现就是"点 Alt+Tab 没反应, 或者闪一下就没了"。
const HOLD_COMBO = { 'alt+tab': 900 };
const holdState = { combo: null, timer: 0, target: null, token: 0, key: null };
const sleep = (ms) => new Promise((r) => setTimeout(r, ms));

function releaseHold() {
  const st = holdState;
  if (!st.combo) return;
  clearTimeout(st.timer);
  const [modk] = st.combo.split('+');
  const m = MODS.find((x) => x.key === modk);
  const target = st.target;
  const key = st.key;
  st.combo = null;
  st.target = null;
  st.key = null;
  st.token++;
  if (canSend() && rfb === target) {
    if (key) target.sendKey(key[0], key[1], false);
    if (m) target.sendKey(m.keysym, m.code, false);
  }
}

document.querySelectorAll('#keybar [data-combo]').forEach((b) => {
  b.addEventListener('click', async () => {
    if (!canSend()) return;
    const combo = b.dataset.combo;
    const parts = combo.split('+');
    const key = parts.pop();
    const held = parts.map((mod) => MODS.find((x) => x.key === mod));
    if (!held.length || held.some((m) => !m)) return;
    let ks, code;
    if (SPECIAL[key]) { [ks, code] = SPECIAL[key]; }   // alt+tab / ctrl+esc 这类
    else { ks = keysymFor(key.codePointAt(0)); code = 'VoidSymbol'; }
    if (!ks) return;

    const hold = HOLD_COMBO[combo];
    if (!hold) {                                   // 普通 combo: 快按快放即可
      const target = rfb;
      clearMods();
      typeBuf.push(() => {
        if (!canSend() || rfb !== target) throw new Error('快捷键未发送：画面连接已改变');
        releaseHold();
        for (const m of held) target.sendKey(m.keysym, m.code, true);
        target.sendKey(ks, code, true);
        target.sendKey(ks, code, false);
        for (const m of held.slice().reverse()) target.sendKey(m.keysym, m.code, false);
      });
      flushType();
      return;
    }

    const m = held[0];
    const target = rfb;
    clearMods();                                   // 别让粘滞修饰键混进来
    typeBuf.push(async () => {
    if (!canSend() || rfb !== target) throw new Error('切窗键未发送：画面连接已改变');
    if (holdState.combo !== combo || holdState.target !== target) {
      if (holdState.combo) releaseHold();
      holdState.combo = combo;
      holdState.target = target;
      target.sendKey(m.keysym, m.code, true);
      const token = holdState.token;
      await sleep(50);                             // 让 X 先认下 Alt
      if (!canSend() || rfb !== target || holdState.token !== token) throw new Error('切窗操作已取消：连接或页面状态已改变');
    }
    const token = holdState.token;
    holdState.key = [ks, code];
    target.sendKey(ks, code, true);                   // 再点一次就再往后切一个
    await sleep(60);
    if (!canSend() || rfb !== target || holdState.token !== token) throw new Error('切窗操作已取消：连接或页面状态已改变');
    target.sendKey(ks, code, false);
    holdState.key = null;
    clearTimeout(holdState.timer);
    holdState.timer = setTimeout(releaseHold, hold);
    });
    flushType();
  });
});

// 断连/切后台时必须把按住的键放掉, 否则远端 Alt 一直卡在按下状态
window.addEventListener('pagehide', releaseHold);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) releaseHold();
});

// Ctrl+Alt+Del
$('vnc-cad').addEventListener('click', () => { if (canSend()) rfb.sendCtrlAltDel(); });

// 所有按钮都不许抢焦点。
// 手机上一个 <button> 被点时, 默认行为是先把焦点从隐藏输入框挪到按钮上 ——
// 软键盘立刻收起。于是"点一下 Esc/Tab/Ctrl, 键盘就没了", 想连着输就得反复点开,
// 用起来就像"输入有长度上限"; 而且"键盘"按钮自己也会因为焦点已经不在输入框上,
// 而永远判断成"要打开", 点不掉。
// 在 mousedown 上 preventDefault 能阻止焦点转移, 且不影响 click 事件
// (在 pointerdown 上拦会把 click 一起吞掉, 这是踩过的坑)。
function noFocusSteal() {
  document.querySelectorAll('button').forEach((el) => {
    if (el.dataset.nofocus) return;
    el.dataset.nofocus = '1';
    el.addEventListener('mousedown', (e) => e.preventDefault());
  });
}

// 键盘按钮 = 显式开关软键盘。用显式状态而不是看 activeElement:
// 点按钮那一刻 activeElement 已经被浏览器挪走了, 靠它判断必然"关不掉"。
let kbOpen = false;
let kbPinned = false; // 用户主动点「键盘」按钮开启时锁定: 点画面/用蓝牙鼠标点输入框绝不自动关掉
let vvKbShown = false; // 观测到系统软键盘真实顶起了 visualViewport
function syncKbBtn() {
  $('vnc-kbbtn').classList.toggle('on', kbOpen);
  if ($('vnc-fs-kb')) $('vnc-fs-kb').classList.toggle('on', kbOpen);
}
function focusKbNow() {
  if (fsOn()) fsKbGuardUntil = Math.max(fsKbGuardUntil, performance.now() + 2500);
  // 部分移动端浏览器用系统"收起键盘"按钮关闭面板时不会触发 textarea blur,
  // 此时 activeElement 仍是 #vnc-kb, 直接 focus() 不会重新弹出面板, 必须先 blur 再 focus。
  // 若 vvKbShown=true(软键盘确实还在屏幕上)则不 blur, 避免闪烁或打断输入。
  if (document.activeElement === kb && !vvKbShown && !composing) {
    kb.blur();
  }
  if (document.activeElement !== kb) {
    try { kb.focus({ preventScroll: true }); } catch (err) { kb.focus(); }
  }
}
function discardDesktopDraft() {
  // blur 可能同步触发 compositionend，先清空本地草稿和差分基准。
  composing = false;
  kb.value = '';
  kbLast = '';
  clearTimeout(emptyResetTimer);
  emptyResetTimer = 0;
}
function setKb(open, pinned = false) {
  desktopIme.detach();
  if (!open) cancelPendingKbClose();
  kbOpen = open;
  kbPinned = open ? !!pinned : false;
  // iPadOS Safari 在原生全屏下聚焦 #vnc-kb 会触发系统退出原生全屏;
  // 在 focus() 前提前打开 2.5s 保护窗口, 让 fsSync() 无缝降级为 CSS 全屏而不把用户踢出全屏。
  if (open && fsOn()) fsKbGuardUntil = Math.max(fsKbGuardUntil, performance.now() + 2500);
  if (open) {
    try { kb.focus({ preventScroll: true }); } catch (e) { kb.focus(); }
  } else {
    if (desktopIme.enabled) discardDesktopDraft();
    kb.blur();
  }
  syncKbBtn();
}
$('vnc-kbbtn').addEventListener('click', () => setKb(!kbOpen, !kbOpen));
// 按钮会阻止自然失焦，因此触控板、滚轮和画面操作要显式收起软键盘。
const smartKb = createSmartKeyboardToggle();
let pendingKbCloseTimer = 0;
function cancelPendingKbClose() {
  if (pendingKbCloseTimer) {
    clearTimeout(pendingKbCloseTimer);
    pendingKbCloseTimer = 0;
  }
}
function handleSmartKbTap(x, y, wasKbOpen) {
  cancelPendingKbClose();
  const act = smartKb.onTap(x, y, Date.now(), wasKbOpen, remoteTextCursor);
  if (act === 'open') {
    setKb(true, false);
  } else if (act === 'close') {
    setKb(false);
  } else if (act === 'keep') {
    if (!kbOpen) setKb(true, false);
    else focusKbNow();
    if (streamMode) {
      pendingKbCloseTimer = setTimeout(() => {
        pendingKbCloseTimer = 0;
        if (kbOpen && !kbPinned && S.smartKb !== false && !remoteTextCursor) {
          setKb(false);
          smartKb.reset();
        }
      }, 450);
    }
  }
}
function dismissKbForInteraction(e) {
  if (!kbOpen) return;
  const target = e.target;
  // 画面直触和全屏直触由 smartKb 自行决定"再点一次收回键盘", 不在 pointerdown 抢先关闭;
  // 用户手动点「键盘」锁定(kbPinned)时, 在画面/全屏内操作也保持开启(支持 iPad 蓝牙键盘中英文输入)
  if (target === kb || target?.closest?.('#vnc-kbbtn, #keybar, #vnc-fs-kb, #vnc-fs-tap, #screen')) return;
  if (kbPinned && target?.closest?.('#screen-wrap') && !target?.closest?.('#set-panel, #clip-panel')) return;
  setKb(false);
}
document.addEventListener('pointerdown', dismissKbForInteraction, { capture: true });
document.addEventListener('wheel', (e) => { if (!kbPinned) dismissKbForInteraction(e); }, { capture: true, passive: true });
kb.addEventListener('focus', () => {
  if (desktopIme.active) return;
  kbOpen = true;
  syncKbBtn();
});
kb.addEventListener('blur', () => {
  // 切换应用时浏览器仍可能保留元素焦点，回来后继续使用自动输入模式，但先清掉残留组合态。
  if (desktopIme.enabled && document.activeElement === kb) {
    if (composing) discardDesktopDraft();
    return;
  }
  if (desktopIme.enabled && composing) discardDesktopDraft();
  desktopIme.detach();
  const inFsKbGuard = !desktopIme.enabled && fsOn() && performance.now() < fsKbGuardUntil;
  if (kbPinned || inFsKbGuard) {
    // 蓝牙鼠标/点画面偶发抢走焦点, 或 iPadOS 退出原生全屏过渡动画短暂失焦时,
    // 立刻把焦点拉回 #vnc-kb, 防止 iPad 蓝牙键盘断输入; 若失焦时正处于组合态则先收尾。
    if (!inputPanelOpen() && !document.hidden) {
      if (composing) {
        clearTimeout(compGuardTimer);
        clearTimeout(emptyResetTimer);
        emptyResetTimer = 0;
        composing = false;
        kbSync();
        kb.value = '';
        kbLast = '';
      }
      setTimeout(() => {
        if (document.hidden || inputPanelOpen()) return;
        if ((kbPinned || (kbOpen && performance.now() < fsKbGuardUntil)) && document.activeElement !== kb) {
          try { kb.focus({ preventScroll: true }); } catch (e) { kb.focus(); }
        }
      }, 0);
      return;
    }
  }
  kbOpen = false;
  kbPinned = false;
  vvKbShown = false;
  syncKbBtn();
  clearMods();
  // 输入法组合中途失焦 => 不会再收到 compositionend, 必须在这里收尾。
  // 之后把输入框清空, kbLast 也要跟着归零 —— 否则下次聚焦时差分会把整段旧内容
  // 当成"被删掉", 补发一大串退格。
  clearTimeout(compGuardTimer);
  clearTimeout(emptyResetTimer);
  emptyResetTimer = 0;
  if (composing) {
    composing = false;
    kbSync();
  }
  kb.value = '';
  kbLast = '';
});

// 窗口失焦或切后台时清理残留组合态, 防止切回页面后 composing 永久卡在 true
function resetStuckCompositionOnLeave() {
  if (!composing) return;
  clearTimeout(compGuardTimer);
  discardDesktopDraft();
}
window.addEventListener('blur', resetStuckCompositionOnLeave);
document.addEventListener('visibilitychange', () => {
  if (document.hidden) resetStuckCompositionOnLeave();
});

// 蓝牙 / 物理外接键盘自动识别: 无需点「键盘」按钮(不弹出手机软键盘), 直接敲键即达远端
let imeHandoffHintShown = false;
attachHardwareKeyboard({
  isConnected: () => canSend(),
  isBlocked: inputPanelOpen,
  sendKey: (ks, code, down) => { if (canSend()) rfb.sendKey(ks, code, down); },
  sendKeySequence: (evs, e) => {
    if (e && e.key === 'Escape' && fsOn()) fsKbGuardUntil = Math.max(fsKbGuardUntil, performance.now() + 1500);
    sendOrderedKeys(evs);
  },
  sendText: (text) => sendText(text),
  onImeKey: () => {
    // 无可编辑焦点时收到本机输入法事件(keyCode=229/Process), 必来自物理/外接键盘;
    // 自动把焦点切到 #vnc-kb 承接本机输入法, 避免后续按键全部被静默吞掉。
    if (desktopIme.focus()) return;
    if (!kbOpen) {
      setKb(true, true);
      if (!imeHandoffHintShown) {
        imeHandoffHintShown = true;
        showPadToast('检测到本机输入法，已自动接管外接键盘输入');
      }
    } else if (document.activeElement !== kb) {
      focusKbNow();
    }
  },
  onDetected: () => {
    extKbSeen = true;
    const autoHid = syncAutoDrawCursor();
    showPadToast(autoHid ? '已自动识别外接/蓝牙键盘，已默认关闭绘制鼠标' : '已自动识别外接/蓝牙键盘，可直接输入');
  },
});

// 快捷键条显示/隐藏
$('vnc-keybtn').addEventListener('click', () => {
  S.keybar = !S.keybar;
  saveS();
  applyKeybar();
});

// ================= 指针注入原语 =================
// RFB 按钮位: bit0 左 / bit2 右 / bit3 滚轮上 / bit4 滚轮下 / bit5 滚轮左 / bit6 滚轮右
const BTN_LEFT = 0x1, BTN_RIGHT = 0x4;
const WHEEL_UP = 0x8, WHEEL_DOWN = 0x10, WHEEL_LEFT = 0x20, WHEEL_RIGHT = 0x40;

let mask = 0;                    // 当前按住的按钮(不含滚轮瞬时位)
let lastFbPointer = null;        // 远端坐标，不受全屏/缩放/旋转后的 CSS 布局影响
let lastVirtInputAt = 0;         // 上一次本机操作指针的时刻(避免服务端回声把箭头拽回去)
let remotePtr = null;            // 服务端采样的真实指针(归一化; 60Hz, 高刷档 120Hz)
// 客户端光标尺寸(宽, 高) px: 小/中/大/超大
// 5 档光标: 迷你/小/中/大/超大。单位是**原图像素** —— 光标本来就是画面的一部分,
// 屏幕上多大完全由"画面显示宽度 ÷ 原图宽度"决定: 捏合放大画面时它跟着一起变大,
// 和以前烤进画面里的光标一模一样, 只是换成客户端画。
const CURSOR_SIZES = [[16, 22], [24, 32], [32, 43], [44, 59], [60, 80]];

const padPanel = $('pad-panel');
const padArea = $('pad-area');
const padCursor = $('pad-cursor');
const streamCursor = $('stream-cursor');   // 极速流: 光标由客户端画(服务端 -draw_mouse 0)

function canvasEl() { return document.querySelector('#screen canvas'); }

// 画布矩形做缓存。
// 原来每次指针移动都要 getBoundingClientRect() 两三次, 而 placeCursor() 刚写过
// pad-cursor 的 style —— 读-写-读交替会强制同步重排(forced synchronous layout),
// 手机上每帧几十微秒到几百微秒, 是"手感发涩"的隐形来源。
// 现在只在真正会改变布局的时机失效重算, 并最多 400ms 兜底刷新一次
// (手机地址栏收放会改变视口高度, 光靠 resize 事件不一定抓得住)。
let cRect = null, cRectAt = 0;

function invalidateRect() { cRect = null; }

// 等布局落地再重新适配。window.resize 本身不会调用 noVNC 的缩放逻辑。
let screenFitFrame = 0;
function scheduleScreenFit() {
  invalidateRect();
  if (screenFitFrame) return;
  screenFitFrame = requestAnimationFrame(() => {
    screenFitFrame = 0;
    if (!rfb || !connected) return;
    const screen = $('screen');
    const transform = screen.style.transform;
    try {
      // 全屏捏合是视觉放大，不能把 transform 后的尺寸再当作适配尺寸。
      screen.style.transform = '';
      rfb.scaleViewport = true;   // 公共 setter 会按当前容器重新 autoscale
    } finally {
      screen.style.transform = transform;
    }
    zClamp(); zApply();
    syncViewport(true); edgeUpdate();
  });
}

function canvasRect() {
  const now = performance.now();
  if (cRect && now - cRectAt < 400) return cRect;
  if (streamMode && streamCli) {
    cRect = streamCli.getMediaRect();
    cRectAt = now;
    return cRect;
  }
  const c = canvasEl();
  if (!c) return null;
  cRect = c.getBoundingClientRect();
  cRectAt = now;
  return cRect;
}

function ready() {
  if (streamMode) return !!(streamCli && connected);
  return rfb && connected && rfb._sock && rfb._display &&
         rfb._rfbConnectionState === 'connected';
}

// 虚拟光标(client CSS 坐标, 允许越出画布 12px 以便触到真实屏幕最边缘) -> 帧缓冲坐标
function toFb() {
  const d = rfb && rfb._display;
  const r = canvasRect();
  if (!d || !r) return null;
  const w = d.width, h = d.height;
  if (!w || !h) return null;
  let x = Math.round(d.absX(virt.x - r.left));
  let y = Math.round(d.absY(virt.y - r.top));
  // 关键: 上限放宽到 w/h(允许"越过帧缓冲一行/一列"), 而不是 w-1/h-1。
  // x11vnc 用 -scale 1/2 缩放时不会先夹客户端坐标, 而是按比例换算后交给 X 夹到
  // 屏幕范围内。实测: 客户端 y=960(帧缓冲高 960) -> 真实 y=1920 -> X 夹成 1919,
  // 正好是 Ubuntu Dock "驻留弹出"要求的最后一行像素; 而 y=959 只能到 1918, 差一像素
  // 就永远弹不出来。横向同理(x=1440 -> 2879)。
  // 所以贴边时多送一格, 远端就能真正触到屏幕最边缘 —— 不需要服务端帮忙。
  x = Math.max(0, Math.min(w, x));
  y = Math.max(0, Math.min(h, y));
  // 贴边锁(带滞回): 指针进入边缘 6px 就锁死到最边缘那一行/列, 退回 18px 才解锁。
  // 为什么需要锁: 远端 Dock 的弹出判定是"指针严格等于屏幕最后一行像素"
  // (docking.js: y == monitor.y + monitor.height - 1), 差一像素就永远不弹; 而且
  // "驻留"机制要求指针连续 250ms 不动, 期间任何位置变化都会取消(_cancelDockDwell)。
  // 手指停在边缘时不可避免会轻微抖动, 一抖就发出 1918 把刚建立的驻留打断 ——
  // 表现就是"得用力顶住才弹"。锁死之后边缘区内一律发最边缘坐标。
  // 贴边锁**只用于底边**, 顶/左/右边一律不吸附。
  // 它本来就是为 Ubuntu Dock 的驻留弹出做的(要求指针严格等于屏幕最后一行像素,
  // 手指抖动会打断驻留, 所以要把边缘区内的坐标锁死成那一行)。
  // 但推广到四条边会出大事: 最大化窗口的关闭按钮在**右上角**, 手指一进边缘区
  // 指针就被强行吸到 (x=w, y=0) 这个角, 而按钮实际在它下方几十像素 ——
  // 表现就是"窗口最大化后左键怎么点都关不掉"。顶/左/右边保持所见即所得的精度。
  if (virt.y < r.bottom - EDGE_EXIT) edgeLatch &= ~1;
  else if (virt.y >= r.bottom - EDGE_ENTER) edgeLatch |= 1;

  if (edgeLatch & 1) y = h;
  return { x, y };
}

function virtToNorm() {
  const r = canvasRect();
  if (!r || !r.width || !r.height) return null;
  let fx = Math.max(0, Math.min(1, (virt.x - r.left) / r.width));
  let fy = Math.max(0, Math.min(1, (virt.y - r.top) / r.height));
  if (virt.y < r.bottom - EDGE_EXIT) edgeLatch &= ~1;
  else if (virt.y >= r.bottom - EDGE_ENTER) edgeLatch |= 1;
  if (edgeLatch & 1) fy = 1;
  return { fx, fy };
}

function sendPointer(m) {
  if (!ready()) return;
  if (streamMode && streamCli) {
    lastVirtInputAt = Date.now();
    const n = virtToNorm();
    if (!n) return;
    lastFbPointer = n;
    const prev = streamLastBtnMask;
    const cur = m & 0x7;
    streamLastBtnMask = cur;
    if (cur !== prev) {
      // 同步变化的左/中/右键状态 (X11: 1=左, 2=中, 3=右)
      for (const [bit, xbtn] of [[BTN_LEFT, 1], [0x2, 2], [BTN_RIGHT, 3]]) {
        if ((cur & bit) !== (prev & bit)) {
          streamCli.sendButton(xbtn, !!(cur & bit), n.fx, n.fy);
        }
      }
    } else {
      streamCli.sendMove(n.fx, n.fy);
    }
    return;
  }
  const p = toFb();
  if (!p) return;
  lastFbPointer = p;
  RFB.messages.pointerEvent(rfb._sock, p.x, p.y, m & 0xff);
}

// 移动节流: 一帧最多发一次, 触摸屏 pointermove 可达 120Hz, 全发会白占带宽
let moveQueued = false;
function queueMove() {
  if (moveQueued) return;
  moveQueued = true;
  requestAnimationFrame(() => { moveQueued = false; sendPointer(mask); });
}

function press(b) { mask |= b; sendPointer(mask); }
function release(b) { mask &= ~b; sendPointer(mask); }
function click(b) {
  // 点击与持续锁定同一键时不发送“松开”，避免触控板点按解除拖动锁。
  if (dragLock === b) return;
  press(b); release(b);
}

function wheelStep(dirY, dirX) {
  if (!ready()) return;
  if (typeof streamMode !== 'undefined' && streamMode && streamCli) {
    const pos = fsOn() ? lastFbPointer : virtToNorm();
    const fx = pos && pos.fx != null ? pos.fx : null;
    const fy = pos && pos.fy != null ? pos.fy : null;
    streamCli.sendWheel(dirX || 0, dirY || 0, fx, fy);
    return;
  }
  let bit = 0;
  if (dirY < 0) bit = WHEEL_UP; else if (dirY > 0) bit = WHEEL_DOWN;
  else if (dirX < 0) bit = WHEEL_LEFT; else if (dirX > 0) bit = WHEEL_RIGHT;
  if (!bit) return;
  if (fsOn()) {
    // RFB 滚轮包也带坐标；重新换算普通视图 virt 会把鼠标送到错误窗口。
    const p = lastFbPointer;
    if (!p) return;
    RFB.messages.pointerEvent(rfb._sock, p.x, p.y, mask | bit);
    RFB.messages.pointerEvent(rfb._sock, p.x, p.y, mask);
    return;
  }
  sendPointer(mask | bit);
  sendPointer(mask);
}

// ================= noVNC 遮罩看门狗 =================
// 延迟到本轮事件派发结束之后才清理: 正常路径下 noVNC 自己已经收掉了(这里是空操作),
// 只有它漏收时才会兜底。用 setTimeout 而不是直接清理, 是为了不抢在 noVNC 的
// _captureProxy 之前把 window 监听摘掉 —— 那样反而会让按键抬起事件发不出去。
function releaseOverlay() {
  const el = document.getElementById('noVNC_mouse_capture_elem');
  if (document.captureElement) {
    try { releaseCapture(); } catch (e) {}
  }
  if (el && el.style.display !== 'none') el.style.display = 'none';
}
const overlayWatchdog = () => setTimeout(releaseOverlay, 0);
for (const t of ['pointerup', 'pointercancel', 'mouseup', 'touchend', 'touchcancel']) {
  window.addEventListener(t, overlayWatchdog, true);
}
window.addEventListener('blur', releaseOverlay);

// ================= 虚拟光标 =================
const SPEEDS = [1.0, 1.5, 2.1, 2.8];       // 低/中/高/极高(基准增益, 再叠加速度加速)
const SPEED_NAMES = ['低', '中', '高', '极高'];
let speedIdx = (Number.isInteger(S.speed) && S.speed >= 0 && S.speed < SPEEDS.length) ? S.speed : 1;   // 从设置恢复, 之前每次刷新都回到默认值
let lastMoveAt = 0;                        // 上一次单指移动的时间, 用来算滑动速度
const TAP_MAX_MOVE = 12;                   // 轻点判定: 累计位移(px)
const TAP_MAX_MS = 450;
const DBLTAP_MS = 350;                     // 双击间隔(第二击按住=拖拽)
const EDGE_M = 12;                         // 允许越出画布的距离, 保证能触到远端屏幕边缘
const EDGE_ENTER = 6;                      // 进入边缘区(px) -> 锁死到最边缘坐标
const EDGE_EXIT = 18;                      // 退出边缘区(px) -> 解锁(滞回, 防止抖动打断)
let edgeLatch = 0;                         // 边缘锁 位掩码: 1=下 2=上 4=左 8=右
const virt = { x: 0, y: 0, ok: false };
let dragLock = 0;                          // 0=关闭, BTN_LEFT/BTN_RIGHT=持续按住
let dragButton = BTN_LEFT, dragClickTimer = 0;
let padButtonPress = null;                 // pad-l/r: pointerId + 0.5s lock timer
let tapDrag = false;                       // 双击后按住拖拽(手势, 自动释放)
let lastTapAt = 0;

function syncDragLockUI() {
  const btn = $('pad-drag');
  const side = dragButton === BTN_LEFT ? '左键' : '右键';
  btn.textContent = `按住${side}`;
  const modeHeld = dragLock === dragButton;
  btn.classList.toggle('on', modeHeld);
  btn.setAttribute('aria-pressed', modeHeld ? 'true' : 'false');
  btn.setAttribute('aria-label', `${side}模式；单击按住或松开，双击切换左右键`);
  for (const [id, bit, label] of [['pad-l', BTN_LEFT, '左键'], ['pad-r', BTN_RIGHT, '右键']]) {
    const padBtn = $(id);
    const held = dragLock === bit;
    padBtn.textContent = held ? `按住${label}` : label;
    padBtn.classList.toggle('on', held);
    padBtn.setAttribute('aria-pressed', held ? 'true' : 'false');
  }
}

function resetDragLock(sendRelease) {
  clearTimeout(dragClickTimer); dragClickTimer = 0;
  cancelPadButtonHold();
  cancelPadGesture();
  if (sendRelease && mask) sendPointer(0);
  mask = 0;
  tapDrag = false;
  dragLock = 0;
  lastTapAt = 0;
  syncDragLockUI();
}

// 进页面时把虚拟光标定位到**电脑上鼠标的真实位置**(用户要求)。
// 服务端给的是 0~1 的比例, 乘画布宽高就行 —— 这样不用知道 x11vnc 用了什么缩放。
async function virtInitFromServer() {
  try {
    const j = await (await fetch('/api/activity', { cache: 'no-store' })).json();
    const m = j && j.mouse;
    const d = rfb && rfb._display;
    const r = canvasRect();
    if (!m || m.fx == null || !r) return false;
    if (!streamMode && (!d || !d.width)) return false;
    virt.x = r.left + m.fx * r.width;
    virt.y = r.top + m.fy * r.height;
    virt.ok = true;
    virtClamp(); placeCursor();
    return true;
  } catch (e) { return false; }
}

function virtInit() {
  invalidateRect();
  const r = canvasRect();
  if (!r) return;
  virt.x = r.left + r.width / 2;
  virt.y = r.top + r.height / 2;
  virt.ok = true;
  placeCursor();
}

// 直接点/拖画面时, 把虚拟光标同步到手指/鼠标的位置。
// 不做这个的话: noVNC 会把远端鼠标真的移过去, 而那个 ○ 还停在原地 ——
// 用户报的就是"圆圈不会移动"。
function syncVirtFromEvent(e) {
  virt.ok = true;
  virt.x = e.clientX; virt.y = e.clientY;
  lastVirtInputAt = Date.now();
  virtClamp(); placeCursor();
}
['pointerdown', 'pointermove'].forEach((t) => {
  const el = $('screen');
  if (el) el.addEventListener(t, syncVirtFromEvent, { passive: true });
});
// 普通视图直接点击画面: 第 1 次点聚焦输入框, 第 2 次再点同一位置自动唤出软键盘, 第 3 次收回
(() => {
  const el = $('screen');
  if (!el) return;
  let tapDown = null;
  el.addEventListener('pointerdown', (e) => {
    if (fsOn() || streamMode) return;
    tapDown = { x: e.clientX, y: e.clientY, t0: Date.now(), wasKb: kbOpen };
  }, { passive: true });
  el.addEventListener('pointerup', (e) => {
    if (!tapDown || fsOn() || streamMode) { tapDown = null; return; }
    const d = Math.hypot(e.clientX - tapDown.x, e.clientY - tapDown.y);
    const dt = Date.now() - tapDown.t0;
    const wasKb = tapDown.wasKb;
    tapDown = null;
    if (d < 12 && dt < 450) {
      if (kbPinned) {
        // 用户手动点了「键盘」锁定模式: 点画面切换远端输入框时不自动关键盘
        focusKbNow();
      } else if (S.smartKb !== false) {
        handleSmartKbTap(e.clientX, e.clientY, wasKb);
      } else if (wasKb) {
        setKb(false);
      }
    } else {
      cancelPendingKbClose();
      smartKb.reset();
    }
  }, { passive: true });
})();

function virtClamp() {
  const r = canvasRect();
  if (!r) return;
  virt.x = Math.min(r.right + EDGE_M, Math.max(r.left - EDGE_M, virt.x));
  virt.y = Math.min(r.bottom + EDGE_M, Math.max(r.top - EDGE_M, virt.y));
}

function placeCursor() {
  if (!virt.ok) return;
  if (S.drawCursor === false) {
    if (padCursor.style.display !== 'none') padCursor.style.display = 'none';
    if (streamCursor && streamCursor.style.display !== 'none') streamCursor.style.display = 'none';
    return;
  }
  const r = canvasRect();
  if (!r) return;
  let cx = Math.min(r.right, Math.max(r.left, virt.x));
  let cy = Math.min(r.bottom, Math.max(r.top, virt.y));
  // 极速流: 只要不是正在操作, 就用服务端采样的**真实**指针位置(60Hz, 高刷档 120Hz) ——
  // 电脑上另有鼠标/输入映射有偏差时, 这里会自己纠回来。
  const useRemote = !dockPeeking && streamMode && remotePtr && Date.now() - lastVirtInputAt >= 400;
  if (useRemote && r.width && r.height) {
    cx = r.left + remotePtr.x * r.width;
    cy = r.top + remotePtr.y * r.height;
  }
  // 记住归一化位置: 进全屏/旋转后画面矩形会变, 按比例摆回去才不会跑偏。
  if (r.width && r.height) {
    virt.nx = (cx - r.left) / r.width;
    virt.ny = (cy - r.top) / r.height;
  }
  const draw = S.drawCursor !== false;
  padCursor.style.transform = `translate3d(${cx}px, ${cy}px, 0)`;
  if (!streamCursor) return;
  if (streamMode) {
    applyCursorSize();          // 画面矩形变了(缩放/旋转)就按新比例重算大小
    if (padCursor.style.display !== 'none') padCursor.style.display = 'none';
    streamCursor.style.transform = `translate3d(${cx}px, ${cy}px, 0)`;
    if (streamCursor.style.display !== 'block') streamCursor.style.display = 'block';
  } else if (streamCursor.style.display !== 'none') {
    streamCursor.style.display = 'none';
  }
}

// 光标大小四档: 改 CSS 变量, 箭头和工字一起缩放。
let cursorPxKey = '', cursorIdxKey = -1;
function applyCursorSize() {
  if (!streamCursor) return;
  const i = Math.max(0, Math.min(CURSOR_SIZES.length - 1, Number(S.cursorSize) | 0));
  const [bw, bh] = CURSOR_SIZES[i];
  // 原图像素 -> 屏幕像素: 唯一依据就是"画面在屏幕上显示多宽 / **源屏幕**多宽"。
  // 注意分母必须是 srcW(源屏幕像素), 不能是 w(编码后宽度): 极速60 会把 2880 宽的
  // 桌面压到 1920 再编码, 用 w 当分母会让光标相对桌面大出 1.5 倍, 换个档位光标就
  // 忽大忽小 —— 而真实光标在桌面上占的比例是固定的。缩放画面(捏合)时 r.width 变,
  // 这个比例跟着变, 光标就和画面一起放大。
  const r = canvasRect();
  const srcW = (streamMeta && (streamMeta.srcW || streamMeta.w)) || 1600;
  const sc = (r && r.width && srcW) ? (r.width / srcW) : 0.2;
  const w = Math.max(2, (bw * sc).toFixed(1)) + 'px';
  const h = Math.max(3, (bh * sc).toFixed(1)) + 'px';
  const key = w + 'x' + h;
  if (key !== cursorPxKey) {           // 这个函数每帧都会被叫, 值没变就别碰样式
    cursorPxKey = key;
    streamCursor.style.setProperty('--cw', w);
    streamCursor.style.setProperty('--ch', h);
  }
  if (i !== cursorIdxKey) {
    cursorIdxKey = i;
    document.querySelectorAll('#set-cursor-size button').forEach((b) => {
      b.classList.toggle('on', Number(b.dataset.cs) === i);
    });
  }
}

// 画面矩形变了(全屏/旋转/捏合缩放/平移): 这四件事必须一起做, 少一步光标就错。
//   1. 扔掉 canvasRect() 的 400ms 缓存 —— 触控输入换算(virtToNorm)和光标共用它,
//      缓存不失效的话缩放后头 400ms 的点击会落到旧矩形换算出来的位置;
//   2. 按归一化坐标把虚拟指针摆到新矩形上(光标跟着画面内容走, 不是跟着屏幕走);
//   3. 按新显示比例重算光标大小;
//   4. 重新摆放光标。
// 以前 zApply 只做了第 3 步, 所以缩放后指针一直停在缩放前的像素位置 —— 看起来就是"跑偏"。
function syncViewport(clamp) {
  invalidateRect();
  virtRescale();
  if (clamp) virtClamp();
  applyCursorSize();
  placeCursor();
}

// 画面矩形变了(全屏/旋转/地址栏收放): 按归一化位置把虚拟光标摆回去。
function virtRescale() {
  if (!virt.ok || virt.nx == null) return;
  const r = canvasRect();
  if (!r || !r.width || !r.height) return;
  virt.x = r.left + virt.nx * r.width;
  virt.y = r.top + virt.ny * r.height;
}

// 电脑上直接用鼠标挪了指针时, 手机这边画的箭头也要跟上(2.5 秒对一次)。
let cursorSyncTimer = 0;
function startCursorSync() {
  stopCursorSync();
  cursorSyncTimer = setInterval(() => {
    if (!streamMode) { stopCursorSync(); return; }
    if (document.hidden || !connected) return;
    virtInitFromServer();
  }, 10000);
}
function stopCursorSync() {
  if (cursorSyncTimer) { clearInterval(cursorSyncTimer); cursorSyncTimer = 0; }
}

window.addEventListener('resize', () => {
  scheduleScreenFit();
});
window.addEventListener('orientationchange', () => {
  scheduleScreenFit(); setTimeout(scheduleScreenFit, 300);
});
// 观察真正占用画面空间的外层容器，覆盖按键栏、触控板及提示条等显隐。
if (typeof ResizeObserver !== 'undefined') {
  new ResizeObserver(scheduleScreenFit).observe($('screen-wrap'));
}
let vvMaxH = window.visualViewport
  ? Math.max(window.visualViewport.height, window.innerHeight || 0)
  : 0;
if (window.visualViewport) {
  window.visualViewport.addEventListener('resize', () => {
    const h = window.visualViewport.height;
    if (!kbOpen) {
      vvKbShown = false;
      vvMaxH = Math.max(h, window.innerHeight || 0);
    } else {
      const refH = Math.max(vvMaxH, window.innerHeight || 0);
      if (refH - h >= 100) {
        vvKbShown = true;
      } else if (vvKbShown && refH - h <= 50) {
        vvKbShown = false;
        if (!kbPinned) {
          setKb(false);
          smartKb.reset();
        }
      }
      if (h > vvMaxH) vvMaxH = h;
    }
    scheduleScreenFit();
  });
  window.visualViewport.addEventListener('scroll', scheduleScreenFit);
  window.addEventListener('orientationchange', () => { vvMaxH = 0; vvKbShown = false; });
}

$('vnc-padbtn').addEventListener('click', () => {
  // 触控板常驻(默认开); 收起后重新适配增加的画面空间。
  const hide = padPanel.classList.toggle('hide');
  $('vnc-padbtn').classList.toggle('on', !hide);
  scheduleScreenFit();
  if (!hide) virtInit();
});

// ================= 滚动(带惯性) =================
// 远端只认"滚轮档位", 没有连续滚动量。所以自己做累加器 + 动量:
//   手指位移 -> 换算成档位 -> 抬手后按末速度继续衰减发射, 得到笔记本触控板的惯性手感。
const BASE_STEP = 20;                      // 1.0 倍速时: 20px 手指位移 = 1 档
const SCROLL = { acc: 0, accX: 0, vel: 0, velX: 0, lastT: 0, raf: 0 };

function scrollStepPx() { return BASE_STEP / Math.max(0.3, S.scrollSpeed); }

function drainScroll() {
  const step = scrollStepPx();
  // 每帧每个方向最多发 4 档(每档 2 条消息)。一帧灌几十条小消息会让手机端
  // WebSocket 发送队列反复堆积再清空, 表现就是滑动时一顿一顿。
  const CAP = 4;
  let n = 0;
  while (SCROLL.acc >= step && n < CAP) { wheelStep(1, 0); SCROLL.acc -= step; n++; }
  while (SCROLL.acc <= -step && n < CAP) { wheelStep(-1, 0); SCROLL.acc += step; n++; }
  n = 0;
  while (SCROLL.accX >= step && n < CAP) { wheelStep(0, 1); SCROLL.accX -= step; n++; }
  while (SCROLL.accX <= -step && n < CAP) { wheelStep(0, -1); SCROLL.accX += step; n++; }
  // 累加器封顶, 免得手指停下后还在继续滚(拖尾太长会像"失控")
  const lim = step * 6;
  SCROLL.acc = Math.max(-lim, Math.min(lim, SCROLL.acc));
  SCROLL.accX = Math.max(-lim, Math.min(lim, SCROLL.accX));
}

// 滚轮档位也按帧合并发送。
// 双指滑动时 pointermove 能到 120Hz, 每个事件又要发好几档(每档 2 条 RFB 消息),
// 直接就地 drain 会在极短时间内灌进几十条小消息 —— 手机端 WebSocket 发送队列
// 反复堆积再清空, 表现出来就是"双指滑动一顿一顿的"。合并到每帧一次就平顺了。
let drainQueued = false;
function scheduleDrain() {
  if (drainQueued) return;
  drainQueued = true;
  requestAnimationFrame(() => { drainQueued = false; drainScroll(); });
}

function cancelMomentum() {
  if (SCROLL.raf) { cancelAnimationFrame(SCROLL.raf); SCROLL.raf = 0; }
  SCROLL.vel = 0; SCROLL.velX = 0;
}

function startMomentum() {
  cancelMomentumKeepAcc();
  if (Math.abs(SCROLL.vel) < 0.12 && Math.abs(SCROLL.velX) < 0.12) { SCROLL.acc = 0; SCROLL.accX = 0; return; }
  let last = performance.now();
  const tick = (now) => {
    const dt = Math.min(now - last, 40); last = now;
    SCROLL.acc += SCROLL.vel * dt;
    SCROLL.accX += SCROLL.velX * dt;
    drainScroll();
    SCROLL.vel *= Math.pow(0.93, dt / 16.7);
    SCROLL.velX *= Math.pow(0.93, dt / 16.7);
    if (Math.abs(SCROLL.vel) >= 0.03 || Math.abs(SCROLL.velX) >= 0.03) {
      SCROLL.raf = requestAnimationFrame(tick);
    } else {
      SCROLL.raf = 0; SCROLL.vel = 0; SCROLL.velX = 0;
      SCROLL.acc = 0; SCROLL.accX = 0;
    }
  };
  SCROLL.raf = requestAnimationFrame(tick);
}
function cancelMomentumKeepAcc() {
  if (SCROLL.raf) { cancelAnimationFrame(SCROLL.raf); SCROLL.raf = 0; }
}

// ================= 触控板手势 =================
// 1 指: 移动 / 轻点=左键 / 双击后按住=拖拽
// 2 指: 上下滑=滚轮 / 左右滑=横向滚轮 / 双指点按=右键
const pts = new Map();            // pointerId -> {x, y}
let gesture = null;               // {maxPts, move, t0, scrolled}
let scrollFrame = 0, scrollDX = 0, scrollDY = 0;
function flushPadScroll() {
  if (scrollFrame) { cancelAnimationFrame(scrollFrame); scrollFrame = 0; }
  if (!scrollDX && !scrollDY) return;
  const now = performance.now(), dt = Math.max(8, now - SCROLL.lastT);
  SCROLL.lastT = now;
  const dx = scrollDX, dy = scrollDY;
  scrollDX = 0; scrollDY = 0;
  if (!gesture) return;
  gesture.scrollMove = (gesture.scrollMove || 0) + Math.hypot(dx, dy);
  if (!gesture.scrolled && gesture.scrollMove < 3) return;
  gesture.scrolled = true;
  const y = -dy * S.scrollDir, x = -dx * S.scrollDir;
  SCROLL.acc += y; SCROLL.accX += x;
  const blend = 1 - Math.exp(-dt / 35);
  SCROLL.vel += (y / dt - SCROLL.vel) * blend;
  SCROLL.velX += (x / dt - SCROLL.velX) * blend;
  drainScroll();
}

padArea.addEventListener('pointerdown', (e) => {
  if (padPanel.classList.contains('hide')) return;
  try { padArea.setPointerCapture(e.pointerId); } catch (err) {}
  pts.set(e.pointerId, { x: e.clientX, y: e.clientY });
  if (!gesture) gesture = { maxPts: 1, move: 0, t0: Date.now(), scrolled: false };
  gesture.maxPts = Math.max(gesture.maxPts, pts.size);

  if (pts.size === 1) {
    cancelMomentum();
    SCROLL.acc = 0; SCROLL.accX = 0;
    SCROLL.vel = 0; SCROLL.velX = 0; SCROLL.lastT = performance.now();
    lastMoveAt = 0;
    // 笔记本触控板式"双击后按住=拖拽": 第二击落下时按住左键
    if (!dragLock && Date.now() - lastTapAt < DBLTAP_MS) {
      tapDrag = true;
      press(BTN_LEFT);
    }
  } else if (pts.size === 2) {
    // 第二根手指落下 => 这是滚动, 不是拖拽
    if (tapDrag) { tapDrag = false; lastTapAt = 0; release(BTN_LEFT); }
    gesture.move = 0;
    SCROLL.lastT = performance.now();
  }
  e.preventDefault();
});

padArea.addEventListener('pointermove', (e) => {
  const p = pts.get(e.pointerId);
  if (!p) return;
  const dx = e.clientX - p.x, dy = e.clientY - p.y;
  p.x = e.clientX; p.y = e.clientY;
  if (!gesture) return;

  if (pts.size >= 2) {
    // 两指中心位移：每根手指贡献一半，不依赖哪根先落下。
    scrollDX += dx / pts.size; scrollDY += dy / pts.size;
    gesture.move += (Math.abs(dx) + Math.abs(dy)) / pts.size;
    cancelMomentumKeepAcc();
    if (!scrollFrame) scrollFrame = requestAnimationFrame(() => {
      scrollFrame = 0; flushPadScroll();
    });
  } else {
    if (gesture.maxPts >= 2) return; // 双指结束前不把剩余手指变成鼠标移动
    gesture.move += Math.abs(dx) + Math.abs(dy);
    // 双击第二击在轻点死区内不移动光标，避免手指微抖把双击变成微距拖拽
    if (tapDrag && gesture.move < TAP_MAX_MOVE) return;
    if (!virt.ok) virtInit();
    // 指针加速: 慢速微调用基准增益, 快速甩动按比例放大。
    // 这是笔记本触控板手感的关键 —— 没有它只能二选一: 要么增益低到够不到屏幕
    // 角落, 要么增益高到轻轻一碰指针就飞。
    const now = performance.now();
    const dt = Math.max(4, now - (lastMoveAt || now));
    lastMoveAt = now;
    const sp = Math.hypot(dx, dy) / dt;               // px/ms
    const acc = 1 + Math.min(1.9, sp * 0.55);         // 最快约 2.9 倍
    virt.x += dx * SPEEDS[speedIdx] * acc;
    virt.y += dy * SPEEDS[speedIdx] * acc;
    virtClamp();
    placeCursor();
    queueMove();
    edgeUpdate();
  }
});

function padUp(e) {
  if (!pts.has(e.pointerId)) return;
  flushPadScroll();
  pts.delete(e.pointerId);
  if (pts.size > 0) {
    // 等到所有手指抬起；保留最后移动时间以识别停顿后松手。
    return;
  }
  if (!gesture) return;
  const g = gesture;
  gesture = null;
  const quick = Date.now() - g.t0 < TAP_MAX_MS;

  if (tapDrag) {                          // 双击拖拽结束: 松开左键, 不产生点击
    tapDrag = false;
    lastTapAt = 0;
    release(BTN_LEFT);
  } else if (g.scrolled) {
    if (performance.now() - SCROLL.lastT > 80) cancelMomentum();
    startMomentum();                      // 双指滚动抬手 -> 惯性继续
  } else if (g.maxPts === 1 && g.move < TAP_MAX_MOVE && quick && !dragLock) {
    click(BTN_LEFT);                      // 轻点=左键
    lastTapAt = Date.now();
  } else if (g.maxPts === 2 && g.move < TAP_MAX_MOVE && quick) {
    click(BTN_RIGHT);                     // 双指点按=右键
  } else if (g.maxPts === 1) {
    cancelMomentum(); SCROLL.acc = 0; SCROLL.accX = 0;
  }
}
padArea.addEventListener('pointerup', padUp);
function cancelPadGesture() {
  if (scrollFrame) cancelAnimationFrame(scrollFrame);
  scrollFrame = 0; scrollDX = 0; scrollDY = 0;
  pts.clear(); gesture = null; lastTapAt = 0;
  cancelMomentum(); SCROLL.acc = 0; SCROLL.accX = 0;
  if (tapDrag) { tapDrag = false; release(BTN_LEFT); }
}
padArea.addEventListener('pointercancel', cancelPadGesture);
window.addEventListener('blur', () => resetDragLock(true));

// ================= 触控板下方按键 =================
function cancelPadButtonHold(pointerId = null) {
  if (!padButtonPress || (pointerId !== null && padButtonPress.pointerId !== pointerId)) return;
  if (padButtonPress.timer) clearTimeout(padButtonPress.timer);
  padButtonPress = null;
}

function beginPadButtonHold(button, pointerId) {
  cancelPadButtonHold();
  const pressState = { button, pointerId, timer: 0, fired: false };
  padButtonPress = pressState;
  pressState.timer = setTimeout(() => {
    if (padButtonPress !== pressState) return;
    pressState.timer = 0;
    pressState.fired = true;
    if (!ready()) return;
    clearTimeout(dragClickTimer); dragClickTimer = 0;
    if (tapDrag) { tapDrag = false; release(BTN_LEFT); }
    lastTapAt = 0;
    if (dragLock !== button) {
      if (dragLock) release(dragLock);
      dragLock = button;
      press(button);
    }
    dragButton = button;
    syncDragLockUI();
    showPadToast(`已按住${button === BTN_LEFT ? '左键' : '右键'}`);
  }, 500);
}

function endPadButtonHold(pointerId, canceled = false) {
  const pressState = padButtonPress;
  if (!pressState || pressState.pointerId !== pointerId) return;
  cancelPadButtonHold(pointerId);
  if (canceled || pressState.fired) return;
  if (dragLock === pressState.button) {
    release(pressState.button);
    dragLock = 0;
    syncDragLockUI();
    showPadToast(`已松开${pressState.button === BTN_LEFT ? '左键' : '右键'}`);
  } else {
    click(pressState.button);
  }
}

for (const [id, button] of [['pad-l', BTN_LEFT], ['pad-r', BTN_RIGHT]]) {
  const padBtn = $(id);
  padBtn.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    try { padBtn.setPointerCapture(e.pointerId); } catch (err) {}
    beginPadButtonHold(button, e.pointerId);
  });
  for (const ev of ['pointerup', 'pointercancel', 'pointerleave']) {
    padBtn.addEventListener(ev, (e) => endPadButtonHold(e.pointerId, ev !== 'pointerup'));
  }
}

// 滚轮键支持长按连发(翻长文档不用一直戳)
function holdRepeat(el, fn) {
  let t = 0, iv = 0;
  const stop = () => { clearTimeout(t); clearInterval(iv); t = 0; iv = 0; };
  el.addEventListener('pointerdown', (e) => {
    e.preventDefault();
    fn();
    t = setTimeout(() => { iv = setInterval(fn, 80); }, 400);
  });
  for (const ev of ['pointerup', 'pointercancel', 'pointerleave']) {
    el.addEventListener(ev, stop);
  }
  window.addEventListener('blur', stop);
}
holdRepeat($('pad-wu'), () => wheelStep(-1, 0));
holdRepeat($('pad-wd'), () => wheelStep(1, 0));

function toggleDragLock() {
  if (tapDrag) { tapDrag = false; release(BTN_LEFT); }
  lastTapAt = 0;
  if (dragLock) { release(dragLock); dragLock = 0; }
  else if (ready()) { dragLock = dragButton; press(dragLock); }
  syncDragLockUI();
}
function switchDragButton() {
  if (tapDrag) { tapDrag = false; release(BTN_LEFT); }
  if (dragLock) release(dragLock);
  dragLock = 0; lastTapAt = 0;
  dragButton = dragButton === BTN_LEFT ? BTN_RIGHT : BTN_LEFT;
  syncDragLockUI();
  showPadToast((dragButton === BTN_LEFT ? '左键' : '右键') + '模式：单击按住 / 松开');
}
function showPadToast(msg) {
  const toast = $('pad-mode-toast');
  toast.textContent = msg;
  toast.classList.remove('show');
  void toast.offsetWidth;
  toast.classList.add('show');
}
$('pad-drag').addEventListener('click', () => {
  if (dragClickTimer) {
    clearTimeout(dragClickTimer); dragClickTimer = 0;
    switchDragButton();
  } else {
    dragClickTimer = setTimeout(() => {
      dragClickTimer = 0; toggleDragLock();
    }, DBLTAP_MS);
  }
});
syncDragLockUI();
$('pad-speed').addEventListener('click', () => {
  speedIdx = (speedIdx + 1) % SPEEDS.length;
  S.speed = speedIdx; saveS();
  $('pad-speed').textContent = '速度 ' + SPEED_NAMES[speedIdx];
});

// ================= 边缘助弹(Dock / 热区) =================
// 为什么要服务端帮忙: x11vnc 用 -scale 1/2 缩放帧缓冲, 客户端能寻址的最后一行
// 反算回真实屏幕差 1~2px; 而 Ubuntu Dock 的"驻留弹出"判定是**严格等于**屏幕最后
// 一行 (docking.js: y == monitor.y + monitor.height - 1)。差一个像素就永远弹不出来。
// 所以指针贴边时让服务端用 xdotool 把真实指针钉到精确的最后一行像素。
let edgeTimer = 0, edgeSince = 0, edgeName = null;

function edgeUpdate() {
  if (!S.edgeNudge || !ready() || !virt.ok) return stopEdge();
  const r = canvasRect();
  if (!r) return stopEdge();
  let edge = null;
  if (virt.y >= r.bottom - 1.5) edge = 'bottom';
  else if (virt.y <= r.top + 1.5) edge = 'top';
  else if (virt.x <= r.left + 1.5) edge = 'left';
  else if (virt.x >= r.right - 1.5) edge = 'right';
  if (!edge) return stopEdge();

  if (edgeTimer && edgeName === edge) return;
  stopEdge();
  edgeName = edge;
  edgeSince = Date.now();
  const tick = () => {
    if (!ready()) return stopEdge();
    if (Date.now() - edgeSince > 5000) return stopEdge();   // 贴太久就别一直钉了
    if (dragLock || tapDrag || (mask & 0xff)) return;       // 正在拖拽/按住, 不抢指针
    const p = toFb();
    if (!p) return;
    fetch('/api/edge', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ edge, fx: p.x, fy: p.y, fbw: rfb._display.width,
                             fbh: rfb._display.height }),
    }).catch(() => {});
  };
  tick();
  edgeTimer = setInterval(tick, 300);
}

function stopEdge() {
  if (edgeTimer) { clearInterval(edgeTimer); edgeTimer = 0; }
  edgeName = null;
}

// ================= 剪贴板面板 =================
// 2026-09-14 修复:
//   1. 中文变问号 —— noVNC 的 clipboardPasteFrom 普通路径只支持 ISO 8859-1
//      (core/rfb.js 写死 `if (code > 0xff) code = 0x3f`), x11vnc 又不支持扩展
//      剪贴板协议, 所以走这条路中文必然全是 '?'。现在改为服务端用 xclip 直接设
//      X 选区, 与 VNC 协议无关, 任意 Unicode 都正确。
//   2. 粘贴粘出旧内容 —— 旧代码先 rfb.clipboardPasteFrom() 再立刻 fetch
//      /api/paste, 两条路异步, Ctrl+V 常在选区换过来之前就按下去了。
//      现在"设剪贴板 + 按 Ctrl+V"由服务端一次做完(读回确认后才按键)。
//   3. 只能写不能读 —— 新增"读取远程剪贴板", 并监听 noVNC 的 clipboard 事件自动同步。
//   4. 终端类程序(xterm)不响应 Ctrl+V, 新增"直接键入"(xdotool type)。
const clipText = $('clip-text');
const clipMsg = $('clip-msg');

function clipStatus(msg, bad) {
  clipMsg.textContent = msg;
  clipMsg.style.color = bad ? 'var(--bad)' : 'var(--dim)';
  if (bad) showInputAlert(msg);
}

async function clipApi(path, body) {
  const opt = body === undefined
    ? { method: 'GET' }
    : { method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(body) };
  // 必须带超时。fetch 默认永不超时: 手机锁屏/网络一断, 请求就一直挂着,
  // 界面永远停在"粘贴中…", 看着跟卡死一样 —— 实测到的"粘贴卡死"就是这个。
  const ac = new AbortController();
  const to = setTimeout(() => ac.abort(), 30e3);
  if (path === '/api/paste' || (path === '/api/clipboard' && body)) {
    selfClipUntil = Date.now() + 2500;      // 这次改动是我们引起的, 别再广播回来
  }
  try {
    opt.signal = ac.signal;
    const res = await fetch(path, opt);
    const txt = await res.text();
    try { return JSON.parse(txt); } catch (e) {
      return { ok: false, err: '服务返回异常(可能已登出)' };
    }
  } finally {
    clearTimeout(to);
  }
}

async function clipRun(label, path, body, done) {
  clipStatus(label + '…');
  try {
    const j = await clipApi(path, body);
    clipStatus(j.ok ? done : ('失败: ' + (j.err || j.msg || '未知错误')), !j.ok);
    if (j.ok) clearInputAlert();
  } catch (e) {
    clipStatus('服务未响应，操作状态未知；请检查远端窗口后再重试', true);
  }
}

// 面板按钮和面板内的关闭键共用同一套焦点切换。另一个面板还开着时不会抢焦点。
function blurPanelFocus(panel) {
  const active = document.activeElement;
  if (panel && active && panel.contains(active) && typeof active.blur === 'function') {
    active.blur();
  }
}
function setInputPanel(panel, button, show) {
  if (!show) blurPanelFocus(panel);
  panel.style.display = show ? 'block' : 'none';
  button.classList.toggle('on', show);
  if (show) desktopIme.release();
  else desktopIme.focus();
}

$('vnc-clipbtn').addEventListener('click', () => {
  const panel = $('clip-panel');
  const show = panel.style.display === 'none';
  setInputPanel(panel, $('vnc-clipbtn'), show);
  if (show) clipStatus('可读取/写入远端剪贴板');
});
$('clip-close').addEventListener('click', () => {
  setInputPanel($('clip-panel'), $('vnc-clipbtn'), false);
});

$('clip-get').addEventListener('click', async () => {
  clipStatus('读取中…');
  try {
    const j = await clipApi('/api/clipboard');
    if (!j.ok) { clipStatus('读取失败: ' + (j.err || ''), true); return; }
    clipText.value = j.text || '';
    if (j.text) { clipText.focus(); clipText.select(); }
    clipStatus(j.text ? `已读取 ${j.text.length} 字(长按可复制到手机)` : '远端剪贴板为空');
  } catch (e) { clipStatus('读取失败: 服务未响应', true); }
});

$('clip-set').addEventListener('click', () => {
  const text = clipText.value;
  if (!text) { clipStatus('内容为空', true); return; }
  clipRun('写入中', '/api/clipboard', { text }, '已写入远端剪贴板');
});

$('clip-paste').addEventListener('click', () => {
  const text = clipText.value;
  clipRun('粘贴中', '/api/paste', text ? { text } : {}, '已发送粘贴快捷键');
});

$('clip-type').addEventListener('click', () => {
  const text = clipText.value;
  if (!text) { clipStatus('内容为空', true); return; }
  clipRun('键入中', '/api/type', { text }, '已直接键入(终端推荐)');
});

// 远端剪贴板变化时自动同步(noVNC 的 clipboard 事件, 来自 ServerCutText)
// 远端剪贴板变化。**不能直接用 noVNC 带来的 text 填面板**: 它走 RFB ServerCutText,
// 而 noVNC 只支持 ISO 8859-1(非拉丁字符一律变 '?'), x11vnc 又不支持扩展剪贴板
// 协议 —— 直接拿来用就是"剪贴板乱码"的源头。
// 这里只把它当"变化通知"; 要内容就点『读取』, 那条路走服务端 xclip 直读选区,
// 是完整 UTF-8。不自动拉取是刻意的: 我们自己每敲一批字都会改一次剪贴板,
// 自动拉取会变成"自己触发自己"的高频请求。
function onRemoteClipboard(text) {
  if (!text) return;
  if (Date.now() < selfClipUntil) return;
  if (clipText.value && document.activeElement === clipText) return;  // 用户正编辑, 别打扰
  clipStatus('远端剪贴板已变化, 点『读取』获取完整内容');
}

var trafficTimer = 0;
var trafficBusy = false;
function fmtBytes(b) {
  if (b >= 1073741824) return (b / 1073741824).toFixed(2) + ' GB';
  if (b >= 1048576) return (b / 1048576).toFixed(1) + ' MB';
  return (b / 1024).toFixed(0) + ' KB';
}
function fmtRate(k) {
  return k >= 1000 ? (k / 1000).toFixed(2) + ' Mbps' : Math.round(k) + ' kbps';
}
async function refreshTraffic() {
  var el = $('traffic-info');
  if (!el || trafficBusy) return;
  trafficBusy = true;
  try {
    var r = await fetchAbort('/api/traffic', 10000);
    var j = await r.json();
    el.hidden = !!(j && j.disabled);
    if (el.hidden) { trafficStop(); return; }
    if (!j || !j.ok) { el.textContent = '流量: 读取失败（' + ((j && j.err) || '网络错误') + '）'; return; }
    el.textContent = '流量: 今日出站 ' + fmtBytes(j.today_tx) + '（约 ¥' + (j.today_cost || 0).toFixed(2) + '）'
      + ' · 累计出站 ' + fmtBytes(j.total_tx)
      + ' · 入站 ' + fmtBytes(j.today_rx)
      + ' · 当前 ' + fmtRate(j.rate_kbps)
      + ' · 按整张网卡出站 ' + j.price + ' 元/GiB 估算';
  } catch (e) {
    el.hidden = false;
    el.textContent = '流量: 读取超时';
  } finally {
    trafficBusy = false;
  }
}
function trafficStart() {
  refreshTraffic();
  clearInterval(trafficTimer);
  trafficTimer = setInterval(refreshTraffic, 5000);
}
function trafficStop() {
  clearInterval(trafficTimer);
  trafficTimer = 0;
}

// ================= 设置面板 =================
let activeStreamPreset = '';
function applyQuality() {
  if (typeof streamMode !== 'undefined' && streamMode && streamCli) {
    // 档位只由「链路首次选定 / 用户手选」决定: 出过帧之后不再自动降档/切档。
    // 旧的省流开关也不暗中改档, 否则会在用户没点任何按钮时重启编码器(表现为突然黑一下)。
    const want = S.streamPreset || 'mobile60';
    if (want !== activeStreamPreset) {
      activeStreamPreset = want;
      streamCli.setPreset(want);
    }
    return;
  }
  if (!rfb) return;
  let q = S.quality;
  if (S.dataSaver) q = Math.min(q, 3);
  if (autoSaverLevel >= 2) q = Math.min(q, 1);
  else if (autoSaverLevel === 1 || autoSaver) q = Math.min(q, 3);
  rfb.qualityLevel = q;
  rfb.compressionLevel = QUALITY_MAP[q] ?? 2;
}
function updateAutoSaver(ms) {
  // 图传模式下**不做任何自动升降档**(见上方档位策略)。这里只在 VNC(noVNC)模式下
  // 根据延迟调 JPEG 质量, 那是渲染质量不是档位。
  if (typeof streamMode !== 'undefined' && streamMode) return;
  const age = (lastFps > 0 && typeof curFrameAge === 'number') ? curFrameAge : 0;
  const metric = Math.max(ms, age);
  slowSamples = metric >= 400 ? slowSamples + 1 : 0;
  fastSamples = metric <= 220 ? fastSamples + 1 : 0;
  let nextLevel = autoSaverLevel;
  if (metric >= 900) nextLevel = 2;
  else if (slowSamples >= 2) nextLevel = Math.max(nextLevel, 1);
  else if (fastSamples >= 3 && nextLevel > 0) {
    nextLevel -= 1;
    fastSamples = 0;
  }
  const next = nextLevel > 0;
  if (nextLevel === autoSaverLevel && next === autoSaver) return;
  autoSaverLevel = nextLevel;
  autoSaver = next;
  applyQuality();
}
function applyPadH() {
  $('pad-area').style.height = S.padH + 'px';
  $('set-padh-v').textContent = S.padH + 'px';
  scheduleScreenFit();
}
function applyHints() {
  document.querySelector('#pad-area .hint').style.display = S.hints ? '' : 'none';
}
function applyKeybar() {
  $('keybar').classList.toggle('hide', !S.keybar);
  $('vnc-keybtn').classList.toggle('on', S.keybar);
  scheduleScreenFit();
}
function applyScrollUI() {
  $('set-scroll').value = Math.round(S.scrollSpeed * 10);
  $('set-scroll-v').textContent = S.scrollSpeed.toFixed(1) + 'x';
  document.querySelectorAll('#set-scrolldir button').forEach((b) =>
    b.classList.toggle('on', Number(b.dataset.d) === S.scrollDir));
}

applyPadH();
applyHints();
applyScrollUI();
applyKeybar();
$('set-padh').value = S.padH;
$('set-hints').checked = S.hints;
$('set-smartkb').checked = S.smartKb !== false;
$('set-awake').checked = S.keepAwake;
$('set-bgkeep').checked = S.bgKeep;
applyTypeUI();

// ---- 极速视频流(H.264)引擎切换与画质预设 ----
// 高刷档(90/120fps) + 解不了时的自动回落档(退回同族 60fps 档)。(常量定义见文件上方)
let hiFallbackDone = false;    // 本轮连接已经为高刷档回退过一次, 别来回折腾

// 只有 WebCodecs 客户端才显示高刷档: MSE 走 fMP4 高刷没验过, 不给。
// 顺带把"当前选中的高刷档在这台设备上不可用"的情况立刻退回同族 60fps 档。
function syncHiPresets() {
  const cap = StreamClient.supported() ? detectStreamMode() : null;
  const ok = !!(cap && cap.mode === 'webcodecs');
  document.querySelectorAll('#set-stream-preset button[data-hi]').forEach((b) => {
    b.hidden = !ok;
  });
  if (!ok && HI_FALLBACK[S.streamPreset]) S.streamPreset = HI_FALLBACK[S.streamPreset];
}

// ---- 画质档位的"稀有度"分级(纯视觉) ----
// HTML 里按钮已按码率从高到低排好(有 preset_ladder_check 守着), 这里直接按位置分级:
// 第一颗(原画120)= 最高级。这样不用在 HTML 里重复写一遍等级, 加档位也不用改两处。
// 只在**选中**的那颗上跑动画(见 vnc.html 的 CSS), 低档刻意保持安静。
function initPresetFx() {
  const box = $('set-stream-preset');
  if (!box) return;
  const btns = [...box.querySelectorAll('button[data-sp]')];
  const top = btns.length - 1;
  btns.forEach((b, i) => { b.dataset.tier = String(Math.max(0, top - i)); });
}

function syncEngineUI() {
  syncHiPresets();
  const btn = $('vnc-engine');
  if (btn) {
    const isRtc = S.engine === 'webrtc' && webrtcReady && WebRTCClient.supported();
    const isStream = !isRtc && S.engine === 'stream' && StreamClient.supported();
    btn.classList.toggle('on', isStream || isRtc);
    btn.textContent = isRtc ? 'WebRTC' : isStream ? 'H.264' : 'VNC';
    btn.title = isRtc
      ? '当前: WebRTC UDP，点击切换引擎'
      : isStream
        ? `当前: H.264 极速流 (${streamCapLabel || '硬件解码'})，点击切换引擎`
        : '当前: VNC 备用模式，点击切换回 H.264 极速流';
  }
  document.querySelectorAll('#set-stream-preset button').forEach((b) => {
    b.classList.toggle('on', b.dataset.sp === (S.streamPreset || 'native120'));

  });
}
if ($('vnc-engine')) {
  $('vnc-engine').addEventListener('click', () => {
    // H.264(默认最低延迟) -> WebRTC(若网关就绪) -> VNC(兜底) 循环切换
    if (S.engine === 'stream') {
      if (webrtcReady && WebRTCClient.supported()) {
        S.engine = 'webrtc';
        showPadToast('已切换到 WebRTC UDP 模式');
      } else {
        S.engine = 'vnc';
        showPadToast('已切回 VNC 备用模式');
      }
    } else if (S.engine === 'webrtc') {
      S.engine = 'vnc';
      showPadToast('已切回 VNC 备用模式');
    } else {
      if (!StreamClient.supported()) {
        showInputAlert('当前浏览器不支持 H.264 硬件解码，将继续使用 VNC', 'network');
        return;
      }
      S.engine = 'stream';
      showPadToast('已切换到 H.264 极速流');
    }
    saveS();
    syncEngineUI();
    connect();
  });
}
const finePtrMq = typeof window.matchMedia === 'function' ? window.matchMedia('(any-pointer: fine)') : null;
let extMouseSeen = false;
let extKbSeen = false;
function hasExternalInputDevice() {
  return !!(finePtrMq && finePtrMq.matches) || extMouseSeen || extKbSeen;
}
function syncAutoDrawCursor() {
  if (S.drawCursorManual) return false;
  const wantDraw = !hasExternalInputDevice();
  const changed = S.drawCursor !== wantDraw;
  S.drawCursor = wantDraw;
  applyDrawCursor();
  return changed && !wantDraw;
}
function applyDrawCursor() {
  const draw = S.drawCursor !== false;
  document.body.classList.toggle('no-client-cursor', !draw);
  document.querySelectorAll('#set-draw-cursor button').forEach((b) => {
    b.classList.toggle('on', (b.dataset.dc === '1') === draw);
  });
  const sizeRow = $('set-cursor-size-row');
  if (sizeRow) sizeRow.classList.toggle('off', !draw);
  if (!draw) {
    if (streamCursor) streamCursor.style.display = 'none';
    if (padCursor) padCursor.style.display = 'none';
  } else if (streamMode) {
    if (virt.ok) placeCursor();
  } else if (connected && !fsOn()) {
    if (padCursor) padCursor.style.display = 'block';
  }
}
document.querySelectorAll('#set-draw-cursor button').forEach((b) => {
  b.addEventListener('click', () => {
    S.drawCursor = b.dataset.dc === '1';
    S.drawCursorManual = true;
    saveS();
    applyDrawCursor();
  });
});
if (finePtrMq) {
  const onFinePtrChange = () => {
    if (!finePtrMq.matches) extMouseSeen = false;
    syncAutoDrawCursor();
  };
  if (typeof finePtrMq.addEventListener === 'function') finePtrMq.addEventListener('change', onFinePtrChange);
  else if (typeof finePtrMq.addListener === 'function') finePtrMq.addListener(onFinePtrChange);
}
{
  const onExtMouse = (e) => {
    if (extMouseSeen || e.pointerType !== 'mouse') return;
    extMouseSeen = true;
    syncAutoDrawCursor();
  };
  document.addEventListener('pointerdown', onExtMouse, { capture: true, passive: true });
  document.addEventListener('pointermove', onExtMouse, { capture: true, passive: true });
}
document.querySelectorAll('#set-cursor-size button').forEach((b) => {
  b.addEventListener('click', () => {
    S.cursorSize = Number(b.dataset.cs) | 0;
    saveS();
    applyCursorSize();
  });
});
applyCursorSize();
if (!S.drawCursorManual) syncAutoDrawCursor();
else applyDrawCursor();

document.querySelectorAll('#set-stream-preset button').forEach((b) => {
  b.addEventListener('click', () => {
    const preset = b.dataset.sp;
      S.streamPreset = preset;
    hiFallbackDone = false;
    S.presetManual = true;   // 手动选择后不再按链路自动改档
    saveS();
    syncEngineUI();
    if (streamMode && streamCli) {
      // 直接干净重建视频流连接: 自动杀旧 ffmpeg + 重建解码器, 无需手动刷新页面
      showPadToast('正在切换画质: ' + b.textContent + '…');
      connect(true);
    }
  });
});
// 打开设置面板时顺带探测服务端硬编信息, 显示给用户确认
function refreshStreamInfo() {
  const note = $('stream-info-note');
  return fetchAbort('/api/stream/info', 8000).then((r) => r.json()).then((j) => {
    if (!j || !j.ok) return;

    webrtcReady = !!(j.webrtc && j.webrtc.ready);
    if (note) {
      const cap = detectStreamMode();
      const rt = j.runtime || {};
      const ff = typeof rt.ffmpegProcs === 'number' ? rt.ffmpegProcs : '-';
      const ss = typeof rt.activeSessions === 'number' ? rt.activeSessions : '-';
      const warn = typeof rt.ffmpegProcs === 'number' && rt.ffmpegProcs > 1;
      note.style.color = warn ? 'var(--bad)' : '';
      const enc = j.hwaccel ? 'Intel VAAPI' : 'libx264';
      const hevc = j.hevc && j.hevc.ok ? ' / HEVC' : '';
      const src = j.kms && j.kms.ok ? 'KMS 零拷贝' : 'x11grab';
      note.textContent = `编码: ${enc}${hevc}（${src}） · 解码: ${cap ? cap.label : 'VNC'}`
        + ` · 活跃流 ${ss} / 编码进程 ${ff}${warn ? '（异常偏多，可点底部重启控制台清理）' : ''}`;
    }
    return j.presets;
  }).catch(() => null);
}
initPresetFx();
syncEngineUI();
const initialPresets = refreshStreamInfo();

$('vnc-setbtn').addEventListener('click', () => {
  const p = $('set-panel');
  const show = p.style.display === 'none';
  setInputPanel(p, $('vnc-setbtn'), show);
  if (show) {
    refreshDockState(); refreshVolume(); refreshBrightness(); refreshStreamInfo();
    trafficStart();
  } else {
    trafficStop();
  }
});

// ---- 连接维护: 看当前有几个客户端, 一键清理并重启 ----
// x11vnc 是 -shared, 客户端越多共享更新循环越慢 -> "延迟正常但画面一直重连"。
// 手机锁屏/切网留下的半死连接要等 90s 读超时才消失, 这期间就一直在拖慢画面。
const elReset = $('vnc-reset');

if (elReset) {
  elReset.addEventListener('click', async () => {
    elReset.disabled = true;
    elReset.textContent = '重启中…';
    // 关键: **不能"探到 200 就 reload"**。服务是延迟 ~1.2s 才重启的, 700ms 时
    // 探到的 200 是**旧进程**在应答, 这时 reload 正好撞进重启窗口 —— 页面直接
    // 打不开, 只能硬刷新(用户报的 bug)。
    // 正确做法: 拿响应里的 boot 标识, 等 /api/health 报出**另一个** boot,
    // 那才说明新进程起来了。同时兼容拿不到 boot 的情况(退化成"先下去再上来")。
    let oldBoot = null;
    try {
      const r = await fetch('/api/vnc/reset', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: '{}',
      });
      const j = await r.json().catch(() => null);
      if (j && j.boot) oldBoot = j.boot;
    } catch (e) { /* 服务已经重启了, 请求被掐断属正常 */ }

    let wentDown = false;
    for (let i = 0; i < 100; i++) {              // 最多等 50 秒
      await new Promise((r) => setTimeout(r, 500));
      let j = null;
      try {
        const r = await fetch('/api/health', { cache: 'no-store' });
        if (r.ok) j = await r.json().catch(() => null);
      } catch (e) { /* 还没起来 */ }
      if (!j) { wentDown = true; continue; }     // 服务已经下去了
      if (oldBoot) {
        if (j.boot && j.boot !== oldBoot) { location.reload(); return; }
        continue;                                // 还是旧进程, 继续等
      }
      if (wentDown) { location.reload(); return; }   // 拿不到 boot 时的兜底
    }
    elReset.disabled = false;
    elReset.textContent = '重启超时, 点此重试';
  });
}
$('set-close').addEventListener('click', () => {
  setInputPanel($('set-panel'), $('vnc-setbtn'), false);
  trafficStop();
});

document.querySelectorAll('#set-panel .seg.q button').forEach((b) => {
  b.addEventListener('click', () => {
    S.quality = Number(b.dataset.q);
    S.dataSaver = false;
    saveS(); applyQuality();
    document.querySelectorAll('#set-panel .seg.q button').forEach((x) =>
      x.classList.toggle('on', x === b));
  });
});
document.querySelectorAll('#set-scrolldir button').forEach((b) => {
  b.addEventListener('click', () => {
    S.scrollDir = Number(b.dataset.d);
    saveS(); applyScrollUI();
  });
});
$('set-padh').addEventListener('input', (e) => {
  S.padH = Number(e.target.value);
  $('set-padh-v').textContent = S.padH + 'px';
  applyPadH();
  saveS();
});
$('set-scroll').addEventListener('input', (e) => {
  S.scrollSpeed = Number(e.target.value) / 10;
  $('set-scroll-v').textContent = S.scrollSpeed.toFixed(1) + 'x';
  saveS();
});

// ---- 电脑音量滑块(替代原来画面上的静音圆按钮) ----
// 值直接读写**电脑**的默认输出音量(pactl), 并持久化到服务端 config.json ——
// 所以换手机打开还是同一个值, 跟"输入方式"一样是电脑级设置。
// 超过 100% 显示红色(accent-color 重染滑块轨道+thumb, 标签也变红)。
const elVol = $('set-vol');
const elVolV = $('set-vol-v');
let volTimer = null;
let volRevision = 0;

function volLabel(pct) {
  const over = pct > 100;
  elVolV.textContent = pct + '%';
  elVolV.style.color = over ? 'var(--bad)' : '';
  if (elVol) elVol.style.accentColor = over ? 'var(--bad)' : '';
}

async function refreshVolume() {
  if (!elVol) return;
  const revision = volRevision;
  try {
    const r = await fetch('/api/volume', { cache: 'no-store' });
    const j = await r.json();
    if (revision === volRevision && j && j.ok && typeof j.vol === 'number') {
      elVol.value = String(Math.max(0, Math.min(150, j.vol)));
      volLabel(Number(elVol.value));
    }
  } catch (e) { /* 服务没起就不动滑块 */ }
}

if (elVol) {
  elVol.addEventListener('input', (e) => {
    volRevision++;
    const pct = Number(e.target.value);
    volLabel(pct);
    // 滑动中别每个 tick 都发包 —— 攒 250ms 再发(手感更跟手, 请求也更少)
    if (volTimer) clearTimeout(volTimer);
    volTimer = setTimeout(() => {
      saveSetting('电脑音量', '/api/volume', { vol: pct });
    }, 250);
  });
}
// ---- 屏幕亮度滑块(紧跟在电脑音量下面, 一套做法) ----
// 值经服务端 xrandr 软件调光落到**电脑那块屏幕**上: 不需要权限, 外接屏也管用。
// 和音量一样存在服务端 config.json —— 换手机打开还是同一个值。
const elBri = $('set-bri');
const elBriV = $('set-bri-v');
let briTimer = null;
let briRevision = 0;

function briLabel(pct) {
  if (elBriV) elBriV.textContent = pct + '%';
}

async function refreshBrightness() {
  if (!elBri) return;
  const revision = briRevision;
  try {
    const r = await fetch('/api/brightness', { cache: 'no-store' });
    const j = await r.json();
    if (revision === briRevision && j && j.ok && typeof j.pct === 'number') {
      elBri.value = String(Math.max(5, Math.min(100, j.pct)));
      briLabel(Number(elBri.value));
    }
  } catch (e) { /* 服务没起就不动滑块 */ }
}

if (elBri) {
  elBri.addEventListener('input', (e) => {
    briRevision++;
    const pct = Number(e.target.value);
    briLabel(pct);
    // 和音量一样攒 250ms 再发: 拖动过程中别把请求打满(每次都要起一个 xrandr)
    if (briTimer) clearTimeout(briTimer);
    briTimer = setTimeout(() => {
      saveSetting('屏幕亮度', '/api/brightness', { pct });
    }, 250);
  });
}
$('set-hints').addEventListener('change', (e) => { S.hints = e.target.checked; applyHints(); saveS(); });
$('set-smartkb').addEventListener('change', (e) => {
  S.smartKb = e.target.checked; saveS(); cancelPendingKbClose(); smartKb.reset();
});

// ---------------- 输入方式 / 输入响应 ----------------
function applyTypeUI() {
  const m = S.typeMode || 'auto', b = Number(S.typeBatch) || 80;
  document.querySelectorAll('#set-typemode button').forEach((x) =>
    x.classList.toggle('on', x.dataset.m === m));
  document.querySelectorAll('#set-typebatch button').forEach((x) =>
    x.classList.toggle('on', Number(x.dataset.b) === b));
}
// 「输入方式 / 输入响应」是**跟电脑有关**的设置(切的是电脑上的投递方式),
// 换手机也该一样, 所以真正的家是电脑上的 config.json, localStorage 只当本地缓存。
// 开机先拉服务端的为准; 改的时候两边都写。
const settingQueues = new Map();
function saveSetting(label, path, patch) {
  // 同一设置按点击顺序保存，避免弱网下旧请求后完成覆盖新值。
  const pending = (settingQueues.get(path) || Promise.resolve()).then(async () => {
    try {
      const j = await clipApi(path, patch);
      if (!j || !j.ok) throw new Error(j?.err || j?.msg || '服务未确认保存');
      return j;
    } catch (e) {
      showInputAlert(label + '保存失败：' + (e.name === 'AbortError'
        ? '请求超时，结果未知；请重新读取确认' : e.message), 'setting');
      return null;
    }
  });
  settingQueues.set(path, pending);
  return pending;
}
let inputCfgRevision = 0;
function saveCfg(patch) {
  inputCfgRevision++;
  return saveSetting('输入设置', '/api/config', patch);
}

async function loadServerConfig() {
  const revision = inputCfgRevision;
  try {
    const j = await clipApi('/api/config');
    if (revision === inputCfgRevision && j && j.ok && j.config) {
      if (j.config.typeMode) S.typeMode = j.config.typeMode;
      if (j.config.typeBatch) S.typeBatch = Number(j.config.typeBatch);
      saveS(); applyTypeUI();
    }
  } catch (e) { /* 读不到就用本地缓存的, 不耽误用 */ }
}
loadServerConfig();

document.querySelectorAll('#set-typemode button').forEach((b) => {
  b.addEventListener('click', () => {
    S.typeMode = b.dataset.m; saveS(); applyTypeUI(); saveCfg({ typeMode: S.typeMode });
  });
});
document.querySelectorAll('#set-typebatch button').forEach((b) => {
  b.addEventListener('click', () => {
    S.typeBatch = Number(b.dataset.b); saveS(); applyTypeUI();
    saveCfg({ typeBatch: S.typeBatch, typeDelayMs: 20 });
  });
});

// ---------------- 手机屏幕常亮 ----------------
// 用手机控电脑时屏幕动不动就熄, 非常烦。Wake Lock API 只在 HTTPS / localhost 下
// 可用, 且切后台会被系统自动释放 —— 所以每次回到前台都要重新申请。
let wakeLock = null;
let wakeRequest = null;
async function applyAwake(notify = false) {
  if (!('wakeLock' in navigator)) {
    if (notify && S.keepAwake) showInputAlert('当前浏览器或连接不支持屏幕常亮；请使用支持此功能的浏览器和 HTTPS', 'setting');
    return;
  }
  try {
    if (S.keepAwake && document.visibilityState === 'visible') {
      if (!wakeLock) {
        if (wakeRequest) { await wakeRequest; return; }
        wakeRequest = (async () => {
          const acquired = await navigator.wakeLock.request('screen');
          // 申请期间可能关开关或切后台；迟到的锁不能重新开启常亮。
          if (!S.keepAwake || document.visibilityState !== 'visible') {
            await acquired.release();
            return;
          }
          wakeLock = acquired;
          acquired.addEventListener('release', () => {
            if (wakeLock === acquired) wakeLock = null;
          });
        })();
        try { await wakeRequest; } finally { wakeRequest = null; }
      }
    } else if (wakeLock) {
      const previous = wakeLock;
      wakeLock = null;
      await previous.release();
    }
  } catch (e) {
    if (notify) showInputAlert('屏幕常亮申请失败：' + e.message, 'setting');
  }
}
applyAwake();
$('set-awake').addEventListener('change', (e) => {
  S.keepAwake = e.target.checked; saveS(); applyAwake(true);
});
document.addEventListener('visibilitychange', () => {
  if (document.visibilityState === 'visible') applyAwake();
});

// ---------------- 切后台是否保持连接 ----------------
$('set-bgkeep').addEventListener('change', (e) => { S.bgKeep = e.target.checked; saveS(); });

// Dock 弹出: Ubuntu Dock 有两套机制, 由 "require-pressure-to-show" 决定走哪套。
//   =true (Ubuntu 默认) -> Mutter 压力屏障: 要求指针"顶住"屏幕边缘产生压力事件。
//     实测(console/tests/dock_ab2.py): xdotool 与 VNC(RFB) 注入的指针**都触发不了**,
//     而它同时会关掉下面的驻留机制 —— 于是远程桌面下 Dock 完全不弹。
//   =false -> 驻留(dwelling): 指针停在最后一行像素上并保持一小会儿就弹出。
//     合成指针可以正常触发, 这是远程桌面下唯一可行的路径。
// 所以这里把它关掉, 再配合 toFb() 的贴边锁(保证落在最后一行且不被手指抖动打断)。
let dockEdge = 'bottom';
let dockPeeking = false;
let dockPeekTimer = 0;

async function refreshDockState() {
  const el = $('dock-state');
  try {
    const j = await (await fetch('/api/dock')).json();
    document.body.classList.toggle('has-dock', !!j.ok);
    if (j.ok && j.position) dockEdge = j.position;
    $('set-dock').disabled = false;
    $('set-dock').checked = !j.pressure;
    // 标出当前延迟档位(系统里可能是别的值, 那就都不高亮, 不撒谎)
    document.querySelectorAll('#set-dockdelay button').forEach((b) => {
      b.classList.toggle('on', j.show_delay != null
        && Math.abs(Number(b.dataset.sd) - j.show_delay) < 0.011);
    });
    el.textContent = j.ok
      ? `系统当前: Ubuntu"需顶住边缘"=${j.pressure ? '开 → 远程弹不出' : '关 → 正常'}` +
        ` · 自动隐藏=${j.autohide} · 弹出延迟=${j.show_delay}s · 收起延迟=${j.hide_delay}s`
      : '读取失败: ' + (j.err || '');
  } catch (e) {
    $('set-dock').disabled = true;
    el.textContent = '读取失败(服务未响应)';
  }
}

$('set-dock').addEventListener('change', async (e) => {
  const pressure = !e.target.checked;      // 勾选 = 关掉 Ubuntu 的"需顶住边缘"
  e.target.disabled = true;
  try {
    const j = await (await fetch('/api/dock', {
      method: 'POST', headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ pressure }),
    })).json();
    if (!j.ok) e.target.checked = !e.target.checked;
  } catch (err) { e.target.checked = !e.target.checked; }
  e.target.disabled = false;
  refreshDockState();
});

// Dock 弹出延迟。远程指针被"锁"在边缘, 延迟大点更稳; 但电脑上真实鼠标是**划过去**,
// 停不了那么久 —— 延迟一大就表现为"拉到底边不弹, 偶尔才弹"。
document.querySelectorAll('#set-dockdelay button').forEach((b) => {
  b.addEventListener('click', async () => {
    const v = Number(b.dataset.sd);
    document.querySelectorAll('#set-dockdelay button').forEach((x) =>
      x.classList.toggle('on', x === b));
    try {
      const j = await (await fetch('/api/dock', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ showDelay: v }),
      })).json();
      if (!j.ok) $('dock-state').textContent = '设置失败: ' + (j.err || '未知');
    } catch (err) {
      $('dock-state').textContent = '设置失败(服务未响应)';
    }
    refreshDockState();
  });
});

// 一次性校正(版本 3): 确保 Ubuntu 的"需顶住边缘才弹出"处于**关闭**状态。
// 开着它 = 走压力屏障, 而远程注入的指针永远触发不了(dock_ab2.py 实测), 等于把
// Dock 彻底关死。只在没校正过时执行一次, 之后完全听用户/系统的。
(async function fixDockSetting() {
  if ((S.dockFixVer || 0) >= 3) {
    refreshDockState();
    return;
  }
  try {
    const j = await (await fetch('/api/dock')).json();
    if (j.ok && j.pressure) {
      await fetch('/api/dock', {
        method: 'POST', headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify({ pressure: false }),
      });
    }
    if (j.ok) { S.dockFixVer = 3; saveS(); }
  } catch (e) {}
  refreshDockState();
})();

noFocusSteal();   // 所有按钮都不抢焦点(否则点一下键, 软键盘就收起)
// connect() 成功后会启动 startPing(); 避免页面刚打开时连发两次 /api/vnc/network

// 静态资源刷新即生效，server.py 必须重启。用输入能力版本明确区分新旧进程。
(async function checkServerVersion() {
  try {
    const r = await fetch('/api/health', { cache: 'no-store' });
    const j = await r.json();
    if (Number(j.inputVersion) >= 2) return;
    const el = $('vnc-banner');
    el.classList.add('show');
    el.textContent = '控制台服务仍是旧进程：终端自动粘贴和输入修复尚未生效。'
      + '请在合适时机执行 systemctl --user restart meow-console，再刷新本页。';
  } catch (e) {}
})();

// 先按链路选档(直连/中继/DERP)再建连; 接口慢也不阻塞, 最多等 1.5 秒。
Promise.race([
  Promise.all([initialPresets, fetchLinkPath()]),
  new Promise((r) => setTimeout(r, 2500)),
]).then(() => {
  if (!rfb && wantConnected && !document.hidden) connect();
});

// ================= 电脑声音转发 =================
// 采集的是**扬声器回环(monitor)**, 所以手机听到的是"电脑正在放的声音"
// (视频/音乐/系统提示音), 不是麦克风的环境音。
// 默认关闭, 点了才采; 关掉/切后台立刻停(见 server.py _serve_audio)。
const audioEl = $('vnc-audio-el');
const audioBtn = $('vnc-audio');
let audioOn = false;

// 播放音量恒为 100%, 响度交给**手机自己的音量键**; 电平条已去掉(2026-09-16)。
// 电脑本机音量改由设置面板滑块(#set-vol)控制, 画面上不再浮任何声音控件。
// 顺带的好处: 不再需要 AudioContext + analyser —— 声音少走一道音频图,
// 也少了一个每 0.5 秒跑一次的定时器(手机上白烧 CPU)。

function syncAudioUI() {
  if (!audioBtn) return;
  audioBtn.textContent = audioOn ? '🔊' : '🔕';
  audioBtn.classList.toggle('on', audioOn);
  audioBtn.title = audioOn ? '关闭电脑声音转发' : '把电脑正在放的声音转发到手机';
  const fsBtn = $('vnc-fs-audio');           // 全屏里那个声音按钮跟着同步
  if (fsBtn) {
    fsBtn.textContent = audioOn ? '🔊' : '🔕';
    fsBtn.title = audioOn ? '关闭声音' : '开启声音';
  }
}

// ---- 低延迟声音播放(MSE) ----
// 直接用 <audio src=...> 时, 浏览器为了"不断流"会自己先攒 1~3 秒缓冲再开始播,
// 这段延迟服务端控制不了(实测页面上"声音延迟"一直是 2 秒上下)。
// 改用 MediaSource 自己喂数据, 就能把缓冲压在 0.35 秒左右。
// Android Chrome 支持 audio/mpeg 的 MSE; **iOS Safari 不支持** → 自动退回 <audio>。
const MSE_TARGET = 0.35;        // 目标缓冲(秒)。太小会卡顿, 太大延迟高。
let mse = null;

function mseSupported() {
  // ★ 2026-09-22 停用 MSE, 走原生 <audio> 流(src=/api/audio)。
  // 原因: MSE 那条路的 appendBuffer 一旦抛异常就置 pumping=false 静默停摆,
  // 只能靠前端重连恢复 —— 表现就是"播几秒后没声音, 要反复开关"。
  // 而服务端把采集粒度压到 21ms/包(fragment_size, 修卡顿用的)之后, 碎包更频繁地
  // 命中它的缓冲/裁剪逻辑, 这个停摆就变成必然。原生流由浏览器自己缓冲, 稳得多
  // (代价是 1~3 秒延迟, iOS 一直这么用)。要低延迟再单独优化 MSE, 别拿稳定性换。
  return false;

}

function stopMse() {
  if (!mse) return;
  const cur = mse;
  mse = null;
  cur.stopped = true;
  try { if (cur.reader) cur.reader.cancel(); } catch (e) { /* ignore */ }
}

async function startMse() {
  const ms = new MediaSource();
  const st = {ms: ms, sb: null, reader: null, stopped: false};
  mse = st;
  audioEl.src = URL.createObjectURL(ms);
  await new Promise((res, rej) => {
    ms.addEventListener('sourceopen', res, {once: true});
    ms.addEventListener('error', rej, {once: true});
  });
  const sb = ms.addSourceBuffer('audio/mpeg');
  st.sb = sb;

  const res = await fetch('/api/audio?src=sys&_=' + Date.now());
  if (!res.ok || !res.body) throw new Error('HTTP ' + res.status);
  const reader = res.body.getReader();
  st.reader = reader;

  const q = [];
  let pumping = false;

  const ahead = () => {
    const b = sb.buffered;
    return b.length ? b.end(b.length - 1) - (audioEl.currentTime || 0) : 0;
  };
  const trim = () => {
    // 丢掉已经播过的部分, 别让内存一直涨(留 5 秒余量再删, 免得反复触发)
    const b = sb.buffered;
    if (b.length > 1 && b.start(1) > 5) {
      try { sb.remove(b.start(0), b.start(1)); } catch (e) { /* ignore */ }
    }
  };
  const pump = () => {
    if (!mse || st.stopped || pumping || !q.length || sb.updating) return;
    if (ahead() > MSE_TARGET) return;          // 缓冲够了就先不喂, 延迟才压得住
    pumping = true;
    try { sb.appendBuffer(q.shift()); } catch (e) { pumping = false; }
  };

  sb.addEventListener('updateend', () => {
    pumping = false;
    trim();
    // 第一次拿到数据时跳到"直播边缘", 别从头慢慢放
    if (!audioEl.currentTime && sb.buffered.length) {
      try {
        audioEl.currentTime = Math.max(0, sb.buffered.end(0) - 0.12);
      } catch (e) { /* ignore */ }
    }
    pump();
  });

  const pr = audioEl.play();
  if (pr && pr.catch) pr.catch(() => { /* 交给外面的兜底 */ });

  (async () => {
    try {
      while (mse === st && !st.stopped) {
        const {value, done} = await reader.read();
        if (done) break;
        if (value && value.length) q.push(value);
        pump();
        // 缓冲堆太多就等一等, 让网络和播放都喘口气(也是压延迟的关键)
        let guard = 0;
        while (mse === st && !st.stopped && ahead() > MSE_TARGET * 2 && guard++ < 200) {
          await new Promise((r) => setTimeout(r, 80));
          pump();
        }
      }
    } catch (e) { /* 用户关掉/切页面了 */ }
  })();
}

function startPlainAudio() {
  audioEl.removeAttribute('src');
  audioEl.src = '/api/audio?src=sys&_=' + Date.now();   // src=sys -> 扬声器回环
  const pr = audioEl.play();
  if (pr && pr.catch) {
    pr.catch((e) => {
      audioOn = false;
      syncAudioUI();
      if (statusEl) {
        setStatus('声音播放失败: ' + (e && e.message ? e.message : e));
      }
    });
  }
}

// 音频开着的时候定期报一次"这个页面还活着"。
//
// 为什么需要: 服务端 /api/audio 有个判据 —— 开流那一刻如果最近有页面心跳过,
// 就把这条流**绑到那个心跳**上, 之后 20 秒收不到心跳就停(没人听就别占着设备)。
// 采集模块一直在发这个心跳, 远程桌面原来**从来不发** —— 于是"刚在采集模块用过
// 麦克风, 20 秒内切到远程桌面开声音"会被误判成"人走了", 声音播着播着就断。
let audioHbTimer = 0;
function audioHb() {
  if (!audioOn) return;
  fetch('/api/audio/hb', { cache: 'no-store' }).catch(() => {});
}

let lowAudio = null;
let audioRestartTimer = 0, audioRestartDelay = 500, audioRestarts = 0;

// 低延迟音频断了要自己接回来。
// 现象: 放着放着突然没声, 手动开关一下静音键又好了 —— 因为那条 WebSocket 被
// 服务端(页面心跳超时)或网络掐了, 而客户端原来没有 onClose 处理, 静默收场。
function scheduleAudioRestart(why) {
  if (!audioOn || !streamMode) return;
  audioRestarts++;
  if (audioRestarts > 40) return;            // 别无限重连轰炸
  clearTimeout(audioRestartTimer);
  audioRestartTimer = setTimeout(() => {
    if (!audioOn) return;
    startLowAudio();
  }, audioRestartDelay);
  audioRestartDelay = Math.min(5000, audioRestartDelay * 2);
  if (audioRestarts <= 3) console.warn('[audio] 重连:', why);
}

function startLowAudio() {
  if (lowAudio) { lowAudio.stop(); lowAudio = null; }
  if (!LowLatencyAudioPlayer.supported()) return false;
  const player = new LowLatencyAudioPlayer({
    onError: () => {
      // 低延迟 WebAudio 通道不可用时, 自动无感回退到传统 <audio> MP3 流
      if (lowAudio === player) {
        lowAudio.stop();
        lowAudio = null;
        if (audioOn) startPlainAudio();
      }
    },
    onReady: () => { audioRestartDelay = 500; audioRestarts = 0; },
    onClose: () => {
      if (lowAudio !== player) return;
      lowAudio = null;
      scheduleAudioRestart('WebSocket 被关闭');
    },
    onOpusFailed: () => {
      // 解不了就别再要 opus, 下次重连走 PCM(正常 PCM 通路一直没动过)
      opusSupported = 'no';
      if (lowAudio === player) scheduleAudioRestart('Opus 解码失败, 改回 PCM');
    },
    onPcmFallback: () => {
      opusSupported = 'no';
      if (lowAudio === player) scheduleAudioRestart('Opus 通道不可用, 改回 PCM');
    },
  });
  lowAudio = player;
  // Opus 是可选通道: 只有这台设备能解才向服务端要 opus, 否则照旧要 PCM。
  // 探一次缓存住(能力不会变), 避免每次重连都问。
  const begin = (extra) => {
    if (lowAudio !== player) return false;
    if (!player.start('sys', extra)) { lowAudio = null; return false; }
    return true;
  };
  if (opusSupported) return begin(opusSupported === 'yes' ? { codec: 'opus' } : null);
  // 第一次: 先探测(通常 1~2ms), 再**只连一次** —— 先连 PCM 再切 Opus 会有一次断音。
  // 探测带 400ms 超时: 宁可要 PCM, 也不能因为探测卡住而没有声音。
  opusProbe(400).then((ok) => {
    opusSupported = ok ? 'yes' : 'no';
    begin(ok ? { codec: 'opus' } : null);
  });
  return true;
}

// 当前浏览器/这台设备能不能解 Opus(WebCodecs AudioDecoder)
let opusSupported = '';        // ''=还没探过, 'yes'/'no'
function opusProbe(timeoutMs = 0) {
  if (opusSupported) return Promise.resolve(opusSupported === 'yes');
  if (typeof window === 'undefined' || !window.AudioDecoder ||
      typeof window.AudioDecoder.isConfigSupported !== 'function') {
    return Promise.resolve(false);
  }
  const probe = window.AudioDecoder.isConfigSupported({
    codec: 'opus', sampleRate: 48000, numberOfChannels: 1,
  }).then((r) => !!(r && r.supported)).catch(() => false);
  if (!timeoutMs) return probe;
  return Promise.race([
    probe,
    new Promise((r) => setTimeout(() => r(false), timeoutMs)),
  ]);
}

// 看门狗: 有声音在放但 5 秒没收到 PCM -> 主动重连(覆盖"半死连接"的情况)。
setInterval(() => {
  if (!audioOn || !lowAudio || document.hidden) return;
  if (lowAudio.sinceLastPcm && lowAudio.sinceLastPcm() > 5000) scheduleAudioRestart('5s 没有 PCM');
}, 2000);

function setAudio(on) {
  audioOn = on;
  clearInterval(audioHbTimer);
  audioHbTimer = 0;
  clearTimeout(audioRestartTimer);
  audioRestartTimer = 0;
  audioRestartDelay = 500;
  audioRestarts = 0;
  if (lowAudio) { lowAudio.stop(); lowAudio = null; }
  if (on) {
    audioHb();                          // 立刻报一次(要早于服务端开流判断)
    audioHbTimer = setInterval(audioHb, 5000);
    audioEl.volume = 1;                 // 音量交给手机音量键(见文件上方说明)
    audioEl.pause();
    if (streamMode && streamCli && typeof streamCli.setMuted === 'function') {
      // WebRTC 模式下直接解除视频流的原生 Opus 音轨静音, 零额外带宽、音画严格同步
      streamCli.setMuted(false);
    } else if (LowLatencyAudioPlayer.supported()) {
      if (!startLowAudio()) startPlainAudio();
    } else if (mseSupported()) {
      startMse().catch(() => {
        // MSE 万一不被支持/报错, 退回普通播放, 保证一定有声音
        stopMse();
        startPlainAudio();
      });
    } else {
      startPlainAudio();
    }
  } else {
    if (streamMode && streamCli && typeof streamCli.setMuted === 'function') {
      streamCli.setMuted(true);
    }
    stopMse();
    audioEl.pause();
    audioEl.removeAttribute('src');
    audioEl.load();          // 断开连接 -> 服务端检测到就停止采集
  }
  syncAudioUI();
}

if (audioBtn) audioBtn.addEventListener('click', () => setAudio(!audioOn));

// ---- 一键截图: 把 noVNC 画布(原始帧缓冲分辨率, 不受屏幕缩放影响)存成 PNG 下载 ----
// 帧是 WS 二进制数据画进画布的, 画布**没被跨源污染**, toBlob 可用。
// 文件命名带时间戳, 免得连截几张互相覆盖。
const shotBtn = $('vnc-shot');
if (shotBtn) {
  shotBtn.addEventListener('click', () => {
    const saveBlob = (b) => {
      if (!b) { shotBtn.textContent = '无画面'; setTimeout(() => { shotBtn.textContent = '截图'; }, 1200); return; }
      const ts = new Date();
      const pad = (n) => String(n).padStart(2, '0');
      const name = `meow-${ts.getFullYear()}${pad(ts.getMonth() + 1)}${pad(ts.getDate())}-`
                 + `${pad(ts.getHours())}${pad(ts.getMinutes())}${pad(ts.getSeconds())}.png`;
      const a = document.createElement('a');
      a.href = URL.createObjectURL(b);
      a.download = name;
      document.body.appendChild(a);
      a.click();
      a.remove();
      setTimeout(() => URL.revokeObjectURL(a.href), 10000);
      shotBtn.textContent = '已保存';
      setTimeout(() => { shotBtn.textContent = '截图'; }, 1200);
    };
    if (streamMode && streamCli) {
      streamCli.capturePngBlob(saveBlob);
      return;
    }
    const cv = document.querySelector('#screen canvas');
    if (!cv || !cv.width) { saveBlob(null); return; }
    cv.toBlob(saveBlob, 'image/png');
  });
}

syncAudioUI();
fsWheelApply();   // 初始化「滚轮」开关的点亮态(容器本身要进全屏才会显示)

// 离开页面时主动断开声音流 —— 别指望浏览器一定发 close 帧,
// 否则服务端要等超时才发现, 回环/麦克风会白开一段。
let byeSent = false;
function sayBye() {
  if (byeSent) return;
  byeSent = true;
  if (audioOn) setAudio(false);
  closeTimeChannel();
  try { if (rfb) rfb.disconnect(); } catch (e) { /* ignore */ }
}
window.addEventListener('pagehide', sayBye);
window.addEventListener('beforeunload', sayBye);

// ================= 全屏(横屏)模式 =================
// 像视频播放器: 只展示画面 + 声音, **完全不响应远程触控**(透明层接住所有触摸,
// noVNC 的 canvas 收不到事件)。
// 点屏幕 → 控件(‹ / 声音 / 信息)淡入, 3.5 秒无操作自动收起; **再点不会退出**,
// 退出全屏只有 ‹ 一个入口。
// 摄像头页已经踩过"iPhone Safari 不支持任意元素全屏"的坑, 这里复用同一套降级。
let fsFake = false;        // 浏览器不支持元素全屏(或 iPad 全屏下开键盘被系统退出原生全屏)时的 CSS 伪全屏
let fsKbGuardUntil = 0;    // 全屏下刚点「键盘」时的保护窗口, 防止 iPadOS 退出原生全屏把用户踢出全屏
let fsHideTimer = 0;

function fsFocusWrap() {
  const wrap = $('screen-wrap');
  if (kbOpen || kbPinned || !wrap || desktopIme.focus()) return;
  if (!wrap.hasAttribute('tabindex')) wrap.setAttribute('tabindex', '-1');
  try { wrap.focus({ preventScroll: true }); } catch (e) {}
}

function fsLockKeyboard() {
  try {
    if (navigator.keyboard && typeof navigator.keyboard.lock === 'function') {
      navigator.keyboard.lock().catch(() => {});
    }
  } catch (e) {}
}

function fsUnlockKeyboard() {
  try {
    if (navigator.keyboard && typeof navigator.keyboard.unlock === 'function') {
      navigator.keyboard.unlock();
    }
  } catch (e) {}
}

const FS_ENTER_UI_MS = 1200; // 进入全屏时顶部栏短留后尽快收起
const FS_UI_MS = 3500;

function fsOn() { return document.body.classList.contains('vnc-fs'); }

function fsHideUi() {
  const ui = $('vnc-fs-ui');
  if (ui) ui.classList.remove('show');
  clearTimeout(fsHideTimer);
  fsHideTimer = 0;
}

function fsShowUi(ms = FS_UI_MS) {
  const ui = $('vnc-fs-ui');
  if (!ui) return;
  ui.classList.add('show');
  clearTimeout(fsHideTimer);
  fsHideTimer = setTimeout(() => ui.classList.remove('show'), ms);
}

// 全屏切换后按实际容器重新适配，并更新放大状态的平移范围。
function fsResize() {
  scheduleScreenFit();
  // 画布重新适配容器之后, 放大状态的平移范围也要跟着更新(转屏 / 进出全屏)
  zClamp(); zApply();
}

async function fsEnter() {
  const wrap = $('screen-wrap');
  // 进全屏前先收起浮层: 设置/剪贴板面板在 #screen-wrap 内部, 不收起会一直盖在全屏画面上,
  // 看上去就像"卡在全屏里出不来"。
  const sp0 = $('set-panel'), cp0 = $('clip-panel');
  blurPanelFocus(sp0);
  blurPanelFocus(cp0);
  if (sp0) sp0.style.display = 'none';
  if (cp0) cp0.style.display = 'none';
  if ($('vnc-setbtn')) $('vnc-setbtn').classList.remove('on');
  if ($('vnc-clipbtn')) $('vnc-clipbtn').classList.remove('on');
  if (!lastFbPointer && ready()) lastFbPointer = toFb();
  fsFake = false;
  if (kbOpen || kbPinned) fsKbGuardUntil = Math.max(fsKbGuardUntil, performance.now() + 2500);
  try {
    if (wrap.requestFullscreen) {
      await wrap.requestFullscreen({ navigationUI: 'hide' });
    } else if (wrap.webkitRequestFullscreen) {
      wrap.webkitRequestFullscreen(typeof Element !== 'undefined' && Element.ALLOW_KEYBOARD_INPUT ? Element.ALLOW_KEYBOARD_INPUT : undefined);
    } else {
      throw new Error('no fullscreen api');
    }
  } catch (e) {
    fsFake = true;                  // iPhone Safari 之类: 退化成 CSS 伪全屏
  }
  document.body.classList.add('vnc-fs');
  // iPadOS / 桌面全屏下确保容器可获焦 + 锁定浏览器快捷键, 让蓝牙/外接键盘快捷键直达远端
  fsFocusWrap();
  fsLockKeyboard();
  fsTouchApply();
  $('vnc-fs-tap').classList.remove('hide');
  $('vnc-fs-ui').classList.remove('hide');
  fsWheelApply();                   // 上次开着滚轮钮的话, 进全屏就自动挂上
  try {                             // 只有真全屏下才允许锁方向
    if (screen.orientation && screen.orientation.lock) {
      await screen.orientation.lock('landscape');
    }
  } catch (e) { /* 不支持就算了, 用户自己把手机横过来 */ }
  setTimeout(() => { fsResize(); fsShowUi(FS_ENTER_UI_MS); }, 120);
  auditFs('进入全屏');
}

function fsExit() {
  desktopIme.release();
  fsFake = false;
  fsKbGuardUntil = 0;
  fsUnlockKeyboard();
  document.body.classList.remove('vnc-fs');
  document.body.classList.remove('fs-touch');
  $('vnc-fs-tap').classList.add('hide');
  $('vnc-fs-ui').classList.remove('show');
  $('vnc-fs-ui').classList.add('hide');
  fsWheelApply();                   // 滚轮钮只在全屏挂载, 退出即收回(开关状态仍记住)
  clearTimeout(fsHideTimer);
  zReset();                       // 放大状态不带出去(普通视图不能有变化)
  try {
    if (screen.orientation && screen.orientation.unlock) screen.orientation.unlock();
  } catch (e) { /* ignore */ }
  try {
    if (document.fullscreenElement || document.webkitFullscreenElement) {
      (document.exitFullscreen || document.webkitExitFullscreen).call(document);
    }
  } catch (e) { /* ignore */ }
  setTimeout(fsResize, 120);
}

function auditFs(what) { /* 只在前端记录, 不打扰服务端 */ }

// 兜底: 任何途径进入全屏(含系统手势/键盘)都把浮层收起来, 避免浮层卡在全屏画面里。
function hideFloatPanels() {
  trafficStop();
  const sp = $('set-panel'), cp = $('clip-panel');
  blurPanelFocus(sp);
  blurPanelFocus(cp);
  if (sp && sp.style.display !== 'none') sp.style.display = 'none';
  if (cp && cp.style.display !== 'none') cp.style.display = 'none';
  if ($('vnc-setbtn')) $('vnc-setbtn').classList.remove('on');
  if ($('vnc-clipbtn')) $('vnc-clipbtn').classList.remove('on');
}
document.addEventListener('fullscreenchange', () => {
  if (document.fullscreenElement) {
    hideFloatPanels();
    fsFocusWrap();
    fsLockKeyboard();
  }
});
document.addEventListener('webkitfullscreenchange', () => {
  if (document.webkitFullscreenElement) {
    hideFloatPanels();
    fsFocusWrap();
    fsLockKeyboard();
  }
});

if ($('vnc-fs')) {
  $('vnc-fs').addEventListener('click', () => { if (!fsOn()) fsEnter(); });
}
if ($('vnc-fs-exit')) {
  $('vnc-fs-exit').addEventListener('click', fsExit);
}
// 点屏幕: 「只看」模式下淡入顶部控件; 「触控」模式下触摸直达远端桌面(右上角 ☰ 呼出控件)
// 蓝牙鼠标 / 触控笔(mouse/pen)在全屏下始终直达远端桌面, 不被「只看」模式拦住
if ($('vnc-fs-tap')) {
  $('vnc-fs-tap').addEventListener('pointerdown', (e) => {
    if (e.pointerType === 'mouse' || e.pointerType === 'pen') return;
    if (S.fsTouch) return;
    e.preventDefault();
    e.stopPropagation();
    fsShowUi();
  });
}
// ---- 全屏直触交互模式 (只看 <-> 触控) ----
// 支持 H.264 极速流与 VNC 双引擎:
//   - 单指轻点: 精确点击(即使放大 4x 也按真实渲染矩形换算)
//   - 单指长按(450ms): 右键菜单
//   - 单指拖动: 按住左键拖拽(选文字/拖窗口/拉滑块)
//   - 双指上下/左右滑: 滚轮滚动; 双指捏合: 缩放; 双指轻点: 右键
function fsTouchApply() {
  const on = !!S.fsTouch && fsOn();
  document.body.classList.toggle('fs-touch', on);
  const btn = $('vnc-fs-touch');
  if (btn) {
    btn.classList.toggle('on', !!S.fsTouch);
    btn.textContent = S.fsTouch ? '触控中' : '触控';
    btn.title = S.fsTouch ? '当前: 全屏直接触控(点此切回只看模式)' : '开启全屏直接触控交互';
  }
}
if ($('vnc-fs-touch')) {
  $('vnc-fs-touch').addEventListener('click', (e) => {
    e.stopPropagation();
    S.fsTouch = !S.fsTouch;
    saveS();
    fsTouchApply();
    showPadToast(S.fsTouch ? '全屏直触已开启：点击/拖拽/长按右键，右上角 ☰ 呼出菜单' : '已切回全屏只看模式');
    fsShowUi();
  });
}
if ($('vnc-fs-menu')) {
  $('vnc-fs-menu').addEventListener('click', (e) => {
    e.stopPropagation();
    const ui = $('vnc-fs-ui');
    if (ui && ui.classList.contains('show')) {
      fsHideUi();
    } else {
      fsShowUi();
    }
  });
}
if ($('vnc-fs-dock')) {
  const dockBtn = $('vnc-fs-dock');
  let dockBtnTimer = 0;
  const clearDockUi = () => {
    clearTimeout(dockPeekTimer);
    clearTimeout(dockBtnTimer);
    dockPeeking = false;
    dockBtn.classList.remove('on');
  };
  dockBtn.addEventListener('pointerdown', (e) => { e.stopPropagation(); });
  dockBtn.addEventListener('touchstart', (e) => { e.stopPropagation(); }, { passive: true });
  dockBtn.addEventListener('click', async (e) => {
    e.stopPropagation();
    const hiding = dockBtn.classList.contains('on');
    const durSec = 2.5;
    clearTimeout(dockPeekTimer);
    clearTimeout(dockBtnTimer);
    if (!hiding) {
      dockPeeking = true;
      dockBtn.classList.add('on');
      dockPeekTimer = setTimeout(() => { dockPeeking = false; }, durSec * 1000 + 200);
      dockBtnTimer = setTimeout(() => { dockBtn.classList.remove('on'); }, durSec * 1000);
    } else {
      dockPeeking = false;
      dockBtn.classList.remove('on');
    }
    try {
      const res = await fetch('/api/dock/peek', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(hiding
          ? { action: 'hide', edge: dockEdge }
          : { action: 'peek', edge: dockEdge, duration: durSec }),
      });
      const j = await res.json();
      if (!j.ok) {
        clearDockUi();
        if (typeof showPadToast === 'function') showPadToast(j.msg || '边栏呼出失败');
      }
    } catch (err) {
      clearDockUi();
    }
  });
}
if ($('vnc-fs-kb')) {
  $('vnc-fs-kb').addEventListener('click', (e) => {
    e.stopPropagation();
    setKb(!kbOpen, !kbOpen);
    fsShowUi();
  });
}
if ($('vnc-fs-prtsc')) {
  $('vnc-fs-prtsc').addEventListener('click', (e) => {
    e.stopPropagation();
    sendSpecial('prtsc');
    fsShowUi();
  });
}
function fsRipple(x, y, isRight) {
  const d = document.createElement('div');
  d.className = 'fs-ripple' + (isRight ? ' right' : '');
  d.style.left = x + 'px';
  d.style.top = y + 'px';
  document.body.appendChild(d);
  setTimeout(() => d.remove(), 420);
}
let mouseBottomLatch = false;
function fsClientToRemote(clientX, clientY, allowClamp = false, withDockLatch = false) {
  // canvasRect() 内部已含 400ms 缓存并在缩放/平移/旋转/resize 时自动失效, 避免 120Hz+ 鼠标移动反复触发布局查询
  const r = canvasRect();
  if (!r || !r.width || !r.height) return null;
  // 底边 Dock 吸附(滞回): 蓝牙鼠标滑到画面底边 6px 内(含滑出到底部黑边),
  // 锁死 fy=1.0(远端屏幕最底像素行)以稳定触发 Ubuntu Dock 驻留弹出, 退回 18px 解锁。
  if (withDockLatch) {
    if (clientY < r.bottom - EDGE_EXIT) mouseBottomLatch = false;
    else if (clientY >= r.bottom - EDGE_ENTER && clientX >= r.left - 8 && clientX <= r.right + 8) {
      mouseBottomLatch = true;
    }
  }
  // 点击画面外的黑边区域不接受输入, 不再把光标吸到屏幕边缘(底边 Dock 吸附除外)
  if (!allowClamp && !mouseBottomLatch && (clientX < r.left || clientX > r.right || clientY < r.top || clientY > r.bottom)) {
    return null;
  }
  const fx = Math.max(0, Math.min(1, (clientX - r.left) / r.width));
  let fy = Math.max(0, Math.min(1, (clientY - r.top) / r.height));
  if (withDockLatch && mouseBottomLatch) fy = 1;
  return { fx, fy };
}
function fsSendMove(pt) {
  if (!ready() || !pt) return;
  if (streamMode && streamCli) {
    lastFbPointer = pt;
    streamCli.sendMove(pt.fx, pt.fy);
  } else {
    const d = rfb._display;
    const x = Math.round(pt.fx * d.width);
    const y = Math.round(pt.fy * d.height);
    lastFbPointer = { x, y };
    RFB.messages.pointerEvent(rfb._sock, x, y, mask & 0xff);
  }
}
function fsSendButton(btn, down, pt) {
  if (!ready() || !pt) return;
  if (streamMode && streamCli) {
    lastFbPointer = pt;
    const xbtn = btn === BTN_RIGHT ? 3 : (btn === 0x2 ? 2 : 1);
    streamCli.sendButton(xbtn, down, pt.fx, pt.fy);
  } else {
    const d = rfb._display;
    const x = Math.round(pt.fx * d.width);
    const y = Math.round(pt.fy * d.height);
    lastFbPointer = { x, y };
    if (down) mask |= btn; else mask &= ~btn;
    RFB.messages.pointerEvent(rfb._sock, x, y, mask & 0xff);
  }
}
function fsSendWheel(dx, dy, pt) {
  if (!ready() || !pt) return;
  if (streamMode && streamCli) {
    lastFbPointer = pt;
    streamCli.sendWheel(dx, dy, pt.fx, pt.fy);
  } else {
    const d = rfb._display;
    lastFbPointer = { x: Math.round(pt.fx * d.width), y: Math.round(pt.fy * d.height) };
    if (dy) wheelStep(dy > 0 ? 1 : -1, 0);
    if (dx) wheelStep(0, dx > 0 ? 1 : -1);
  }
}
let fsMoveRaf = 0, fsPendingPt = null;
function fsQueueMove(pt) {
  fsPendingPt = pt;
  if (fsMoveRaf) return;
  fsMoveRaf = requestAnimationFrame(() => {
    fsMoveRaf = 0;
    if (fsPendingPt) {
      const p = fsPendingPt;
      fsPendingPt = null;
      fsSendMove(p);
    }
  });
}
function fsFlushMove() {
  if (fsMoveRaf) { cancelAnimationFrame(fsMoveRaf); fsMoveRaf = 0; }
  if (fsPendingPt) {
    const p = fsPendingPt;
    fsPendingPt = null;
    fsSendMove(p);
  }
}
function fsSendClick(btn, pt) {
  if (!ready() || !pt) return;
  if (streamMode && streamCli) {
    lastFbPointer = pt;
    // 原子点击: 单包发完 move+down+up, 减少一半网络往返与序列化开销
    streamCli.sendClick(btn === BTN_RIGHT ? 3 : 1, pt.fx, pt.fy);
  } else {
    fsSendButton(btn, true, pt);
    fsSendButton(btn, false, pt);
  }
}
if ($('vnc-fs-zoom')) {
  $('vnc-fs-zoom').addEventListener('click', (e) => {
    e.stopPropagation();
    zReset();
  });
}
fsTouchApply();
// 全屏里也能开关声音(音量拉条复用下面那条浮层, 开启后它自己会显示)
if ($('vnc-fs-audio')) {
  $('vnc-fs-audio').addEventListener('click', (e) => {
    e.stopPropagation();
    setAudio(!audioOn);
    fsShowUi();
  });
}
// ---- 全屏滚轮按钮(2026-09-16 加) ----
// 全屏是"完全只看"模式, 想翻文档就得退出全屏去触控板划两下。这两个半透明圆钮
// 只发滚轮档位(复用触控板的 wheelStep, 支持长按连发), 不带指针移动/点击等
// 任何其它输入; 开关和声音按钮并排放在全屏右上角, 状态记进 localStorage,
// 下次进全屏自动恢复。圆钮压在 #vnc-fs-tap 上方: 点它只滚轮, 不会晃出顶部控件。
function fsWheelApply() {
  const box = $('vnc-fs-wheelbtns');
  if (!box) return;
  // body.vnc-fs 不在时 CSS 也不会显示它, 这里同步收掉 .show 保持状态一致
  box.classList.toggle('show', !!S.fsWheel && fsOn());
  const btn = $('vnc-fs-wheel');
  if (btn) {
    btn.classList.toggle('on', !!S.fsWheel);
    btn.title = S.fsWheel ? '收起右侧的滚轮按钮' : '在画面右侧显示滚轮按钮(翻文档用)';
  }
}
if ($('vnc-fs-wheel')) {
  $('vnc-fs-wheel').addEventListener('click', (e) => {
    e.stopPropagation();
    S.fsWheel = !S.fsWheel;
    saveS();
    fsWheelApply();
    fsShowUi();                       // 重新计时, 让用户看清开关结果再淡出
  });
}
holdRepeat($('vnc-fs-wup'), () => wheelStep(-1, 0));
holdRepeat($('vnc-fs-wdn'), () => wheelStep(1, 0));
// ---- 全屏里的双指缩放 / 拖动平移(2026-09-16 加) ----
// 和摄像头页**同一套手感**(那套你已经验收过): 双指捏合缩放、放大后单指拖动平移、
// 双击复位。只给 `#screen` 加 CSS transform ——
//   * 不碰 noVNC 的输入通道, 所以"全屏不响应远程触控"这个行为**一点没变**;
//   * 不触发画布重画(纯合成), 对延迟和帧率没有影响;
//   * 放大本质是"放大已有像素": 手机竖屏看 1440 宽的桌面, 放到 3~4 倍刚好接近
//     原始分辨率, 再往上就只是把像素拉大了(那属于"让服务端按新分辨率重画", 是另一回事)。
const ZMIN = 1, ZMAX = 4;
let zScale = 1, zTx = 0, zTy = 0, zGesture = null, zLastTap = 0;

function zApply() {
  const el = $('screen');
  if (!el) return;
  el.style.transform = (zScale <= 1.0001) ? ''
    : `translate(${zTx}px, ${zTy}px) scale(${zScale})`;
  // 缩放/平移改的是 #screen 的视觉矩形: 光标位置、光标大小、以及触控输入换算用的
  // 矩形缓存全都要按新矩形重算。这里必须放在 transform 之后 —— 读矩形才会是新值。
  syncViewport(false);
  const zb = $('vnc-fs-zoom');
  if (zb) {
    const zoomed = zScale > 1.05;
    zb.classList.toggle('show', zoomed);
    if (zoomed) zb.textContent = zScale.toFixed(1) + '× ↺';
  }
}

function zClamp() {
  const el = $('screen');
  if (!el) return;
  const w = el.offsetWidth || 1, h = el.offsetHeight || 1;
  const mx = Math.max(0, (w * (zScale - 1)) / 2);
  const my = Math.max(0, (h * (zScale - 1)) / 2);
  zTx = Math.max(-mx, Math.min(mx, zTx));
  zTy = Math.max(-my, Math.min(my, zTy));
}

// 退出全屏一定要复位, 否则放大的状态会带到普通视图里(普通视图不该有任何变化)
function zReset() { zScale = 1; zTx = 0; zTy = 0; zApply(); }

if ($('vnc-fs-tap')) {
  const tapEl = $('vnc-fs-tap');
  let fsTouchSt = null;
  let lastFsTap = null;
  const clearFsLong = () => {
    if (fsTouchSt && fsTouchSt.longTimer) {
      clearTimeout(fsTouchSt.longTimer);
      fsTouchSt.longTimer = 0;
    }
  };
  tapEl.addEventListener('touchstart', (e) => {
    if (S.fsTouch && fsOn()) {
      if (typeof fsHideUi === 'function') fsHideUi();
      e.preventDefault();
      if (typeof dockPeeking !== 'undefined' && dockPeeking) {
        dockPeeking = false;
        clearTimeout(dockPeekTimer);
        lastVirtInputAt = 0;
      }
      clearFsLong();
      if (e.touches.length === 1) {
        const t = e.touches[0];
        const now = Date.now();
        // 手机端两次轻点常有几像素落点偏差，放大到远端分辨率会超出系统双击距离阈值；
        // 短时间内在附近再次轻点时吸附到第一击的远端坐标，保证稳定触发双击。
        const isDblTap = !!(
          lastFsTap &&
          now - lastFsTap.t < 400 &&
          Math.hypot(t.clientX - lastFsTap.x, t.clientY - lastFsTap.y) < 24
        );
        const pt = isDblTap ? lastFsTap.pt : fsClientToRemote(t.clientX, t.clientY, false);
        if (!pt) {
          // 落在全屏画面外的黑边区域: 忽略输入, 不移动远端光标
          fsTouchSt = null;
          lastFsTap = null;
          return;
        }
        fsTouchSt = {
          mode: 'one', x0: t.clientX, y0: t.clientY, x: t.clientX, y: t.clientY,
          t0: now, dragging: false, rightFired: false, isDblTap, pt, longTimer: 0,
          wasKbOpen: typeof kbOpen !== 'undefined' ? kbOpen : false,
        };
        fsSendMove(pt);
        fsTouchSt.longTimer = setTimeout(() => {
          if (!fsTouchSt || fsTouchSt.mode !== 'one' || fsTouchSt.dragging) return;
          fsTouchSt.rightFired = true;
          lastFsTap = null;
          const curPt = fsClientToRemote(fsTouchSt.x, fsTouchSt.y);
          if (curPt) {
            fsSendClick(BTN_RIGHT, curPt);
            fsRipple(fsTouchSt.x, fsTouchSt.y, true);
          }
        }, 450);
      } else if (e.touches.length === 2) {
        lastFsTap = null;
        fsFlushMove();
        if (fsTouchSt && fsTouchSt.dragging) {
          const curPt = fsClientToRemote(fsTouchSt.x, fsTouchSt.y);
          fsSendButton(BTN_LEFT, false, curPt || fsTouchSt.pt);
        }
        const [a, b] = e.touches;
        const r = tapEl.getBoundingClientRect();
        const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
        fsTouchSt = {
          mode: 'two', sub: '', t0: Date.now(),
          cx, cy, lastCx: cx, lastCy: cy, accX: 0, accY: 0, moved: 0,
          dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
          scale: zScale, tx: zTx, ty: zTy,
          ax: cx - r.left - r.width / 2, ay: cy - r.top - r.height / 2,
          longTimer: 0,
        };
      } else if (e.touches.length >= 3) {
        lastFsTap = null;
        // 三指拖动: 放大状态下平移画布视口, 不触发远端拖拽或滚轮
        fsFlushMove();
        if (fsTouchSt && fsTouchSt.dragging) {
          const curPt = fsClientToRemote(fsTouchSt.x, fsTouchSt.y);
          fsSendButton(BTN_LEFT, false, curPt || fsTouchSt.pt);
        }
        let cx = 0, cy = 0;
        for (let i = 0; i < e.touches.length; i++) {
          cx += e.touches[i].clientX; cy += e.touches[i].clientY;
        }
        cx /= e.touches.length; cy /= e.touches.length;
        fsTouchSt = { mode: 'pan3', x: cx, y: cy, tx: zTx, ty: zTy, longTimer: 0 };
      }
      return;
    }
    const r = tapEl.getBoundingClientRect();
    if (e.touches.length === 1) {
      zGesture = {mode: 'pan', x: e.touches[0].clientX, y: e.touches[0].clientY,
                  tx: zTx, ty: zTy, moved: 0};
    } else if (e.touches.length === 2) {
      const [a, b] = e.touches;
      const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
      zGesture = {
        mode: 'pinch',
        dist: Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1,
        scale: zScale, tx: zTx, ty: zTy,
        // 锚点: 双指初始中点(相对容器中心), 缩放时让它跟着手指走
        ax: cx - r.left - r.width / 2, ay: cy - r.top - r.height / 2,
      };
      e.preventDefault();              // 拦住浏览器自己的页面缩放
    }
  }, {passive: false});

  tapEl.addEventListener('touchmove', (e) => {
    if (S.fsTouch && fsOn() && fsTouchSt) {
      e.preventDefault();
      if (fsTouchSt.mode === 'one' && e.touches.length === 1) {
        const t = e.touches[0];
        fsTouchSt.x = t.clientX; fsTouchSt.y = t.clientY;
        const dist = Math.hypot(t.clientX - fsTouchSt.x0, t.clientY - fsTouchSt.y0);
        if (!fsTouchSt.dragging && !fsTouchSt.rightFired && dist >= 10) {
          clearFsLong();
          fsTouchSt.dragging = true;
          if (fsTouchSt.pt) fsSendButton(BTN_LEFT, true, fsTouchSt.pt);
        }
        if (fsTouchSt.dragging) {
          const pt = fsClientToRemote(t.clientX, t.clientY, true);
          if (pt) fsQueueMove(pt);
        }
      } else if (fsTouchSt.mode === 'pan3' && e.touches.length >= 3) {
        if (zScale > 1.01) {
          let cx = 0, cy = 0;
          for (let i = 0; i < e.touches.length; i++) {
            cx += e.touches[i].clientX; cy += e.touches[i].clientY;
          }
          cx /= e.touches.length; cy /= e.touches.length;
          zTx = fsTouchSt.tx + (cx - fsTouchSt.x);
          zTy = fsTouchSt.ty + (cy - fsTouchSt.y);
          zClamp(); zApply();
        }
      } else if (fsTouchSt.mode === 'two' && e.touches.length === 2) {
        const [a, b] = e.touches;
        const d = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1;
        const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
        const dDist = Math.abs(d - fsTouchSt.dist);
        const dx = cx - fsTouchSt.lastCx, dy = cy - fsTouchSt.lastCy;
        fsTouchSt.lastCx = cx; fsTouchSt.lastCy = cy;
        fsTouchSt.moved += Math.hypot(dx, dy);
        if (!fsTouchSt.sub) {
          if (dDist > 18) fsTouchSt.sub = 'pinch';
          else if (fsTouchSt.moved > 12) fsTouchSt.sub = 'scroll';
        }
        if (fsTouchSt.sub === 'pinch') {
          const r = tapEl.getBoundingClientRect();
          const ns = Math.max(ZMIN, Math.min(ZMAX, fsTouchSt.scale * (d / fsTouchSt.dist)));
          const k = ns / fsTouchSt.scale;
          zScale = ns;
          zTx = (cx - r.left - r.width / 2) - (fsTouchSt.ax - fsTouchSt.tx) * k;
          zTy = (cy - r.top - r.height / 2) - (fsTouchSt.ay - fsTouchSt.ty) * k;
          zClamp(); zApply();
        } else if (fsTouchSt.sub === 'scroll') {
          const step = scrollStepPx();
          fsTouchSt.accY += -dy * S.scrollDir;
          fsTouchSt.accX += -dx * S.scrollDir;
          const pt = fsClientToRemote(cx, cy);
          while (fsTouchSt.accY >= step) { fsSendWheel(0, 1, pt); fsTouchSt.accY -= step; }
          while (fsTouchSt.accY <= -step) { fsSendWheel(0, -1, pt); fsTouchSt.accY += step; }
          while (fsTouchSt.accX >= step) { fsSendWheel(1, 0, pt); fsTouchSt.accX -= step; }
          while (fsTouchSt.accX <= -step) { fsSendWheel(-1, 0, pt); fsTouchSt.accX += step; }
        }
      }
      return;
    }
    if (!zGesture) return;
    e.preventDefault();
    const r = tapEl.getBoundingClientRect();
    if (zGesture.mode === 'pan' && e.touches.length === 1) {
      if (zScale <= 1) return;         // 没放大就没什么可拖的
      const dx = e.touches[0].clientX - zGesture.x;
      const dy = e.touches[0].clientY - zGesture.y;
      zGesture.moved = Math.max(zGesture.moved, Math.abs(dx) + Math.abs(dy));
      zTx = zGesture.tx + dx;
      zTy = zGesture.ty + dy;
      zClamp(); zApply();
    } else if (zGesture.mode === 'pinch' && e.touches.length === 2) {
      const [a, b] = e.touches;
      const d = Math.hypot(a.clientX - b.clientX, a.clientY - b.clientY) || 1;
      const ns = Math.max(ZMIN, Math.min(ZMAX, zGesture.scale * (d / zGesture.dist)));
      const k = ns / zGesture.scale;
      const cx = (a.clientX + b.clientX) / 2, cy = (a.clientY + b.clientY) / 2;
      // 让"初始中点对应的那个画面点"跟着手指移动到当前中点
      zScale = ns;
      zTx = (cx - r.left - r.width / 2) - (zGesture.ax - zGesture.tx) * k;
      zTy = (cy - r.top - r.height / 2) - (zGesture.ay - zGesture.ty) * k;
      zClamp(); zApply();
    }
  }, {passive: false});

  tapEl.addEventListener('touchend', (e) => {
    if (S.fsTouch && fsOn() && fsTouchSt) {
      clearFsLong();
      if (e.touches.length === 0) {
        fsFlushMove();
        if (fsTouchSt.mode === 'one') {
          const curPt = fsTouchSt.dragging
            ? (fsClientToRemote(fsTouchSt.x, fsTouchSt.y) || fsTouchSt.pt)
            : (fsTouchSt.isDblTap ? fsTouchSt.pt : (fsClientToRemote(fsTouchSt.x, fsTouchSt.y) || fsTouchSt.pt));
          if (fsTouchSt.dragging) {
            lastFsTap = null;
            fsSendButton(BTN_LEFT, false, curPt);
            if (typeof smartKb !== 'undefined') smartKb.reset();
          } else if (!fsTouchSt.rightFired && Date.now() - fsTouchSt.t0 < 400 && curPt) {
            lastFsTap = fsTouchSt.isDblTap ? null : { x: fsTouchSt.x, y: fsTouchSt.y, pt: curPt, t: Date.now() };
            fsSendClick(BTN_LEFT, curPt);
            fsRipple(fsTouchSt.x, fsTouchSt.y, false);
            if (typeof smartKb !== 'undefined' && typeof setKb === 'function') {
              if (kbPinned) {
                focusKbNow();
              } else if (S.smartKb !== false) {
                handleSmartKbTap(fsTouchSt.x, fsTouchSt.y, !!fsTouchSt.wasKbOpen);
              } else if (fsTouchSt.wasKbOpen) {
                setKb(false);
              }
            }
          } else {
            lastFsTap = null;
            if (typeof smartKb !== 'undefined') smartKb.reset();
          }
        } else {
          lastFsTap = null;
          if (typeof smartKb !== 'undefined') smartKb.reset();
          if (fsTouchSt.mode === 'two' && !fsTouchSt.sub && Date.now() - fsTouchSt.t0 < 380) {
            const pt = fsClientToRemote(fsTouchSt.cx, fsTouchSt.cy);
            if (pt) {
              fsSendClick(BTN_RIGHT, pt);
              fsRipple(fsTouchSt.cx, fsTouchSt.cy, true);
            }
          }
        }
        fsTouchSt = null;
      }
      return;
    }
    if (e.touches.length === 0) {
      // 双击复位(没放大时它是空操作, 不影响原来的"点一下淡入控件")
      if (zGesture && zGesture.mode === 'pan' && zGesture.moved < 10) {
        const now = Date.now();
        if (now - zLastTap < 300) { zReset(); zLastTap = 0; }
        else zLastTap = now;
      }
      zGesture = null;
    } else if (e.touches.length === 1 && zGesture && zGesture.mode === 'pinch') {
      // 双指松掉一根 → 无缝接回单指拖动
      zGesture = {mode: 'pan', x: e.touches[0].clientX, y: e.touches[0].clientY,
                  tx: zTx, ty: zTy, moved: 99};
    }
  });
  tapEl.addEventListener('touchcancel', () => {
    clearFsLong();
    lastFsTap = null;
    if (fsTouchSt && fsTouchSt.dragging) {
      fsSendButton(BTN_LEFT, false, fsTouchSt.pt);
    }
    fsTouchSt = null;
    zGesture = null;
  });
}

// ---- 蓝牙 / 外接鼠标(与触控笔)全屏 & 非全屏直控 + 底边 Dock 吸附 ----
// 仅响应 mouse / pen(不碰 touch, 绝不影响手机触屏手势):
//   1. H.264 默认模式下的非全屏 #screen 与全屏 #vnc-fs-tap 完整支持鼠标移动/左中右键/拖拽/滚轮;
//   2. 无论全屏还是非全屏、H.264 还是 VNC, 鼠标滑到画面底边(含底部黑边)自动吸附到 fy=1.0,
//      稳定触发 Ubuntu Dock 驻留滑出;
//   3. 键盘锁定(kbPinned)时鼠标点击画面不抢焦点, 保证 iPad 蓝牙键盘持续输入不中断。
(() => {
  const isMouseLike = (e) => e.pointerType === 'mouse' || e.pointerType === 'pen';
  const btnBit = (b) => (b === 2 ? BTN_RIGHT : (b === 1 ? 0x2 : BTN_LEFT));
  const eventMods = (e) => {
    const mods = [];
    if (e.ctrlKey) mods.push([0xffe3, 'ControlLeft']);
    if (e.altKey) mods.push([0xffe9, 'AltLeft']);
    if (e.shiftKey) mods.push([0xffe1, 'ShiftLeft']);
    if (e.metaKey) mods.push([0xffeb, 'MetaLeft']);
    return mods;
  };
  const sendMods = (mods, down) => {
    if (!canSend() || !mods.length) return;
    if (down) {
      for (const [ks, code] of mods) rfb.sendKey(ks, code, true);
    } else {
      for (let i = mods.length - 1; i >= 0; i--) rfb.sendKey(mods[i][0], mods[i][1], false);
    }
  };

  function bindMouseSurface(el, isFsLayer) {
    if (!el) return;
    let activeBtn = 0;
    let activePid = null;
    let activeMods = [];
    let wheelAccX = 0, wheelAccY = 0, wheelLastAt = 0;
    const clearActiveMods = () => {
      if (!activeMods.length) return;
      const mods = activeMods;
      activeMods = [];
      sendMods(mods, false);
    };
    window.addEventListener('blur', clearActiveMods);
    document.addEventListener('visibilitychange', () => {
      if (document.hidden) clearActiveMods();
    });

    // 蓝牙鼠标点击画面时若键盘处于手动锁定状态, 阻止浏览器把焦点从 #vnc-kb 移走;
    // 全屏点击恢复输入焦点，触屏设备仍聚焦画面容器以免弹出软键盘。
    // 同时拦住外接鼠标侧键(3/4 后退前进)防止误触发浏览器页面跳转。
    el.addEventListener('mousedown', (e) => {
      if (e.button === 3 || e.button === 4) { e.preventDefault(); return; }
      if (kbPinned) e.preventDefault();
      else if (isFsLayer && fsOn()) fsFocusWrap();
    });
    el.addEventListener('auxclick', (e) => {
      if ((isFsLayer && fsOn()) || (!isFsLayer && streamMode)) e.preventDefault();
    });

    el.addEventListener('pointermove', (e) => {
      if (!isMouseLike(e) || !ready()) return;
      if (isFsLayer && !fsOn()) return;
      if (!isFsLayer && fsOn()) return;
      const pt = fsClientToRemote(e.clientX, e.clientY, activeBtn !== 0, true);
      if (!pt) return;
      if (streamMode || isFsLayer) {
        if (dockPeeking) {
          dockPeeking = false;
          clearTimeout(dockPeekTimer);
        }
        fsQueueMove(pt);
        // 全屏和非全屏下移动外接/蓝牙鼠标都即时同步本地光标位置, 避免全屏下光标滞后
        virt.ok = true; virt.x = e.clientX; virt.y = e.clientY;
        lastVirtInputAt = Date.now();
        virtClamp(); placeCursor();
        if (!isFsLayer) edgeUpdate();
      } else if (mouseBottomLatch) {
        // 非全屏 VNC 保底模式下, 鼠标贴底边时补发真实最底行坐标以滑出 Ubuntu Dock
        fsQueueMove(pt);
        edgeUpdate();
      }
    });

    el.addEventListener('pointerdown', (e) => {
      if (!isMouseLike(e) || !ready()) return;
      if (isFsLayer && !fsOn()) return;
      if (!isFsLayer && fsOn()) return;
      if (e.button === 3 || e.button === 4) { e.preventDefault(); return; }
      if (isFsLayer && typeof fsHideUi === 'function') fsHideUi();
      if (!streamMode && !isFsLayer) return; // 非全屏 VNC 由 noVNC 自身处理点击
      if (dockPeeking) {
        dockPeeking = false;
        clearTimeout(dockPeekTimer);
      }
      const pt = fsClientToRemote(e.clientX, e.clientY, false, true);
      if (!pt) return;
      e.preventDefault();
      // pointerdown 已阻止默认行为，浏览器可能不再派发 mousedown。
      if (isFsLayer && e.pointerType === 'mouse') desktopIme.focus();
      activeBtn = btnBit(e.button);
      activePid = e.pointerId;
      activeMods = eventMods(e);
      try { el.setPointerCapture(e.pointerId); } catch (err) {}
      fsFlushMove();
      // 支持外接/蓝牙键盘按住 Ctrl/Shift/Alt/Meta 配合鼠标点击(如 Ctrl+点击链接、Shift+框选)
      sendMods(activeMods, true);
      fsSendButton(activeBtn, true, pt);
    });

    const releaseMouse = (e) => {
      if (activePid === null || e.pointerId !== activePid) return;
      const b = activeBtn;
      const mods = activeMods;
      activeBtn = 0;
      activePid = null;
      activeMods = [];
      try { el.releasePointerCapture(e.pointerId); } catch (err) {}
      const pt = fsClientToRemote(e.clientX, e.clientY, true, true);
      fsFlushMove();
      if (pt) fsSendButton(b, false, pt);
      sendMods(mods, false);
    };
    el.addEventListener('pointerup', releaseMouse);
    el.addEventListener('pointercancel', releaseMouse);

    el.addEventListener('wheel', (e) => {
      if (!ready()) return;
      if (isFsLayer && !fsOn()) return;
      if (!isFsLayer && fsOn()) return;
      if (!streamMode && !isFsLayer) return;
      const pt = fsClientToRemote(e.clientX, e.clientY, true, false);
      if (!pt) return;
      e.preventDefault();
      const now = performance.now();
      if (now - wheelLastAt > 160) { wheelAccX = 0; wheelAccY = 0; }
      wheelLastAt = now;
      let dx = 0, dy = 0;
      if (e.deltaMode !== 0) {
        // 标准机械滚轮(按行/页): 零延迟 1:1 立即触发
        dy = e.deltaY ? (e.deltaY > 0 ? 1 : -1) : 0;
        dx = e.deltaX ? (e.deltaX > 0 ? 1 : -1) : 0;
      } else {
        // 像素模式(iPad 妙控键盘触控板 / 高精度鼠标): 小增量累加到 24px 再发一格, 防飞屏;
        // 常规桌面鼠标单格 deltaY>=24 则立即触发无延迟
        wheelAccY += e.deltaY || 0;
        wheelAccX += e.deltaX || 0;
        const TH = 24;
        if (Math.abs(wheelAccY) >= TH) {
          dy = Math.trunc(wheelAccY / TH);
          wheelAccY -= dy * TH;
          dy = Math.max(-4, Math.min(4, dy));
        }
        if (Math.abs(wheelAccX) >= TH) {
          dx = Math.trunc(wheelAccX / TH);
          wheelAccX -= dx * TH;
          dx = Math.max(-4, Math.min(4, dx));
        }
      }
      if (dx || dy) {
        // 支持 Ctrl+滚轮缩放、Shift+滚轮横向滚动等组合操作
        const mods = eventMods(e);
        sendMods(mods, true);
        fsSendWheel(dx, dy, pt);
        sendMods(mods, false);
      }
    }, { passive: false });

    el.addEventListener('contextmenu', (e) => {
      if (isFsLayer && fsOn()) e.preventDefault();
      else if (!isFsLayer && streamMode) e.preventDefault();
    });
  }

  bindMouseSurface($('screen'), false);
  bindMouseSurface($('vnc-fs-tap'), true);
})();

// 系统层面退出全屏(按 ESC / 手势返回)时把样式一起收掉;
// 但若正处于全屏开键盘状态(例如 iPadOS Safari 聚焦 #vnc-kb 被系统强退原生全屏),
// 则无缝降级为 CSS 伪全屏(fsFake=true)并保住键盘焦点, 绝不把用户踢出全屏。
function fsSync() {
  if (!document.fullscreenElement && !document.webkitFullscreenElement && !fsFake) {
    if (fsOn()) {
      if (kbOpen || kbPinned || performance.now() < fsKbGuardUntil) {
        fsFake = true;
        fsResize();
        setTimeout(fsResize, 120);
        if (kbOpen || kbPinned) {
          setTimeout(() => {
            if ((kbOpen || kbPinned) && document.activeElement !== kb) {
              try { kb.focus({ preventScroll: true }); } catch (e) { kb.focus(); }
            }
          }, 60);
        }
        return;
      }
      fsExit();
    }
  }
}
document.addEventListener('fullscreenchange', fsSync);
document.addEventListener('webkitfullscreenchange', fsSync);

// ---- 声音去向: 电脑也响 / 只发手机(虚拟输出, 电脑静音) ----
// 放在设置面板的音量下面, 和「画质」那些用同一套 .seg 分段按钮。
// 这是**电脑级设置**(存服务端 config.json), 两个页面都照它走, 不用各自加按钮。
(function bindAudioOut() {
  const seg = document.querySelector('.seg.ao');
  if (!seg) return;
  const btns = Array.prototype.slice.call(seg.querySelectorAll('button'));
  // 标签跟着模式走: 模拟输出时它调的是"发给手机的音量"(二级控制), 不再是电脑音量
  function labels(mode) {
    const silent = mode === 'silent';
    const l = document.getElementById('vol-label');
    const n = document.getElementById('vol-note');
    if (l) l.textContent = silent ? '输出音量' : '电脑音量';
    if (n) n.textContent = silent
      ? '模拟输出: 电脑音量被钉在 1%, 听不见但转发仍是满幅信号; 锁定不可调以免拖到 0。手机上用你自己的音量键调, 切回电脑输出即可解锁。'
      : '调的是电脑本机的扬声器音量(不限于这次远程会话), 换手机打开也是同一个值; 超过 100% 会变红(软件放大, 可能失真), 拖到 0 即静音。';
  }
  function mark(mode) {
    btns.forEach((b) => b.classList.toggle('on', b.dataset.ao === mode));
    labels(mode);
  }
  let revision = 0;
  fetch('/api/audio/out', { cache: 'no-store' })
    .then((r) => r.json())
    .then((j) => { if (!revision && j && j.ok) mark(j.mode); })
    .catch(() => {});
  btns.forEach((b) => b.addEventListener('click', async () => {
    revision++;
    btns.forEach((x) => { x.disabled = true; });
    const j = await saveSetting('声音去向', '/api/audio/out', { mode: b.dataset.ao });
    if (j) mark(j.mode || b.dataset.ao);
    btns.forEach((x) => { x.disabled = false; });
    if (typeof refreshVolume === 'function') refreshVolume();
  }));
})();

// ---- 分辨率: 手机上画面卡时最有效的一档 ----
(function bindScreenMode() {
  const sel = document.getElementById('set-mode');
  if (!sel) return;
  let confirmedMode = '';
  fetch('/api/screen/modes', { cache: 'no-store' }).then((r) => r.json()).then((j) => {
    if (!j || !j.ok || !j.modes) return;
    confirmedMode = j.current;
    sel.innerHTML = j.modes.map((m) =>
      '<option value="' + m.name + '"' + (m.name === j.current ? ' selected' : '') + '>'
      + m.name + ' @' + m.hz + 'Hz</option>').join('');
  }).catch(() => {});
  sel.addEventListener('change', async () => {
    const mode = sel.value;
    sel.disabled = true;
    const j = await saveSetting('分辨率', '/api/screen/mode', { mode });
    if (j) confirmedMode = mode;
    else if (confirmedMode) sel.value = confirmedMode;
    sel.disabled = false;
  });
})();
