// MEOW 极速视频流前端解码器: WebCodecs (Annex-B) + 低延迟 MSE (fMP4) 双栈自动适配
//
// 优先级:
//   1. WebCodecs VideoDecoder (HTTPS / localhost): 硬件解码, 无容器缓冲, 延迟最低 (~25-50ms)
//   2. MSE / ManagedMediaSource (明文 HTTP Tailscale 100.x 也可用): 硬件解码 + 主动追赶直播边缘 (~60-120ms)
//   3. 都不支持时由调用方自动回退到 noVNC。

const FRAME_INIT = 1;
const FRAME_KEY = 2;
const FRAME_DELTA = 3;
// 离线单测的 vm 环境不一定有 performance.now, 模块加载时判一次避免 120Hz 热路径反复 typeof
const _perfNow = (typeof performance !== 'undefined' && typeof performance.now === 'function')
  ? () => performance.now() : null;

const MSE_MIME_CANDIDATES = [
  'video/mp4; codecs="avc1.640033"',
  'video/mp4; codecs="avc1.64002A"',
  'video/mp4; codecs="avc1.640028"',
  'video/mp4; codecs="avc1.64001F"',
  'video/mp4; codecs="avc1.4D401F"',
  'video/mp4; codecs="avc1.42E01F"',
];

export function detectStreamMode() {
  if (typeof window === 'undefined') return null;
  if (typeof window.VideoDecoder === 'function' && typeof window.EncodedVideoChunk === 'function') {
    return { mode: 'webcodecs', fmt: 'annexb', label: 'WebCodecs 硬解' };
  }
  const MS = window.MediaSource || window.ManagedMediaSource;
  if (MS && typeof MS.isTypeSupported === 'function') {
    const mime = MSE_MIME_CANDIDATES.find((m) => MS.isTypeSupported(m));
    if (mime) {
      return { mode: 'mse', fmt: 'fmp4', mime, MS, label: 'MSE 硬解' };
    }
  }
  return null;
}

/**
 * 计算 object-fit: contain 元素内部真实画面矩形(排除上下或左右黑边),
 * 确保全屏直触与触控板归一化坐标 [0, 1] 100% 精准对齐远端屏幕像素。
 */
export function computeContainRect(boxRect, mediaW, mediaH) {
  if (!boxRect || !boxRect.width || !boxRect.height) return null;
  if (!mediaW || !mediaH) {
    return {
      left: boxRect.left, top: boxRect.top,
      right: boxRect.right, bottom: boxRect.bottom,
      width: boxRect.width, height: boxRect.height,
    };
  }
  const boxRatio = boxRect.width / boxRect.height;
  const mediaRatio = mediaW / mediaH;
  let w, h, left, top;
  if (mediaRatio > boxRatio) {
    w = boxRect.width;
    h = w / mediaRatio;
    left = boxRect.left;
    top = boxRect.top + (boxRect.height - h) / 2;
  } else {
    h = boxRect.height;
    w = h * mediaRatio;
    top = boxRect.top;
    left = boxRect.left + (boxRect.width - w) / 2;
  }
  return { left, top, right: left + w, bottom: top + h, width: w, height: h };
}

export class StreamClient {
  constructor(container, opts = {}) {
    this.container = container;
    this.opts = opts;
    this.cap = detectStreamMode();
    this.ws = null;
    this.connected = false;
    this.closed = false;
    // 会话开始的时刻: 高刷兜底用它判断"本次连接". 以前用全局 connectedAt, 换档后可能
    // 还是上一轮的时间, 于是刚连上就立刻判"解不了高刷"-> 退档 -> 再连, 形成抖动.
    this.createdAt = Date.now();
    this.meta = null;
    this.el = null;
    this.ctx = null;
    this.decoder = null;
    this.needKey = true;
    this.pendingFrame = null;
    this.drawRaf = 0;
    this._boundPumpFrame = () => this._pumpFrame();
    this._cvW = 0;
    this._cvH = 0;
    this.frameSeq = 0;

    // ---- 诊断: 独立 rAF 探针 ----
    // 「绘」的计数点在 _pumpFrame 里, 一次 rAF 回调最多画一帧, 所以 **绘 ≈ min(解码帧率, rAF 帧率)**。
    // 这个探针不依赖任何视频帧, 单独数 rAF 回调次数, 用来把「浏览器不给帧」和「我们画不动」分开。
    // **rAF 不是面板刷新率**(2026-12-14 实测, 手机面板全程恒定 120Hz): 全屏 rAF 稳定 120~121、绘 100+;
    // 窗口态静止 rAF 60, 触摸/滚动才抬到 120。所以 rAF 低只说明浏览器在压帧, 面板和链路都正常。
    this.rafFps = 0;          // 最近 1 秒 rAF 回调次数(= 浏览器交付给页面的节拍, ≤ 面板刷新率)
    this.drawMs = 0;          // drawImage 单帧调用耗时(EMA, ms; 主线程侧, 不含 GPU 完成时间)
    this._rafId = 0; this._rafN = 0; this._rafT = 0;
    this._drawEma = 0;

    // MSE 状态
    this.ms = null;
    this.sb = null;
    this.msUrl = '';
    this.mseInit = null;
    this.mseInitAppended = false;
    this.mseQueue = [];
    this.mseNeedKey = true;
    this.mseStarted = false;
    this.chaseTimer = 0;
    this.lastFrameAt = 0;
    this.gotFirstFrame = false;
    this.stallTimer = 0;
    this.lastIdrAt = 0;
  }

  static supported() {
    return !!detectStreamMode();
  }

  connect(viewerId, preset = 'hd', customUrl = null, codec = '') {
    this.disconnect();
    this.cap = detectStreamMode();
    if (!this.cap) {
      this.opts.onError?.('当前浏览器不支持 H.264 硬解');
      return false;
    }
    this.closed = false;
    this.meta = null;
    this.needKey = true;
    this.mseNeedKey = true;
    this.gotFirstFrame = false;
    this.frameSeq = 0;

    this._mountElement();

    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    let url;
    if (typeof customUrl === 'function') {
      url = customUrl(this.cap, proto);
    } else if (typeof customUrl === 'string' && customUrl) {
      url = customUrl.startsWith('ws')
        ? customUrl
        : `${proto}://${location.host}${customUrl}`;
    } else {
      url = `${proto}://${location.host}/ws/stream`
        + `?viewer=${encodeURIComponent(viewerId || '')}`
        + `&fmt=${encodeURIComponent(this.cap.fmt)}`
        + `&preset=${encodeURIComponent(preset || 'hd')}`
        + (codec ? `&codec=${encodeURIComponent(codec)}` : '');
    }

    const ws = new WebSocket(url);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;
    // 桌面独立监测握手、首帧和后续出图。摄像头保留原来的连接策略。
    if (this.opts.watchDisplay) {
      this.lastDisplayAt = 0;
      this.counts = { received: 0, decoded: 0, drawn: 0, bytes: 0, dropped: 0 };
      this._watchDisplay(ws);
    }

    ws.onopen = () => {
      if (this.ws !== ws) return;
      this.connected = true;
      this.lastFrameAt = Date.now();
      this._startRafProbe();          // 诊断: 数 rAF 节拍(与视频帧无关)
      if (!this.opts.watchDisplay) this._startStallWatchdog();
      if (this.cap.mode === 'mse') this._initMse();
    };

    ws.onmessage = (ev) => {
      if (this.ws !== ws) return;
      if (typeof ev.data === 'string') {
        this._onControl(ev.data);
        return;
      }
      if (ev.data instanceof ArrayBuffer) {
        this._onBinary(ev.data);
      }
    };

    ws.onerror = () => {
      if (this.ws !== ws) return;
      this.opts.onError?.('视频流连接出错');
    };

    ws.onclose = (ev) => {
      if (this.ws !== ws) return;
      const wasConnected = this.connected;
      this.connected = false;
      this.ws = null;
      this._teardownDecoder();
      if (!this.closed) {
        this.opts.onDisconnect?.({ clean: ev.wasClean, wasConnected });
      }
    };
    return true;
  }

  disconnect() {
    this.closed = true;
    this.connected = false;
    this.mseInit = null;
    this.mseInitAppended = false;
    if (this.ws) {
      const w = this.ws;
      this.ws = null;
      try { w.onclose = null; w.onerror = null; w.close(); } catch (e) {}
    }
    this._teardownDecoder();
    if (this.el && this.el.parentNode) {
      this.el.parentNode.removeChild(this.el);
    }
    this.el = null;
    this.ctx = null;
  }

  _mountElement() {
    this.container.innerHTML = '';
    if (this.cap.mode === 'webcodecs') {
      const cv = document.createElement('canvas');
      cv.className = 'stream-media';
      cv.style.cssText = 'width:100%;height:100%;object-fit:contain;display:block;background:#000;';
      this.container.appendChild(cv);
      this.el = cv;
      this.ctx = cv.getContext('2d', { alpha: false, desynchronized: true });
      this._cvW = cv.width || 0;
      this._cvH = cv.height || 0;
    } else {
      const v = document.createElement('video');
      v.className = 'stream-media';
      v.muted = true;
      v.autoplay = true;
      v.playsInline = true;
      v.disableRemotePlayback = true;
      v.style.cssText = 'width:100%;height:100%;object-fit:contain;display:block;background:#000;pointer-events:none;backface-visibility:hidden;will-change:transform;';
      this.container.appendChild(v);
      this.el = v;
    }
  }

  _onControl(text) {
    let msg;
    try { msg = JSON.parse(text); } catch (e) { return; }
    if (msg.t === 'err') {
      this.opts.onError?.(msg.d || '视频流服务异常');
      return;
    }
    if (msg.t === 'cur') {
      this.opts.onCursor?.(!!msg.text);
      return;
    }
    if (msg.t === 'ptr') {
      this.opts.onPointer?.(Number(msg.x) || 0, Number(msg.y) || 0);
      return;
    }
    if (msg.t === 'meta') {
      this.meta = msg;
      if (this.cap.mode === 'webcodecs') {
        if (this.el) {
          this._cvW = msg.w || 1280;
          this._cvH = msg.h || 720;
          this.el.width = this._cvW;
          this.el.height = this._cvH;
        }
        this._initWebCodecs(msg);
      }
      if (!this.opts.watchDisplay || this.lastDisplayAt) this.opts.onConnect?.(msg, this.cap);
      this.opts.onMeta?.(msg, this.cap);
    }
  }

  _onBinary(ab) {
    if (ab.byteLength <= 9) return;
    this.lastFrameAt = Date.now();
    const view = new DataView(ab);
    const ftype = view.getUint8(0);
    if (ftype === FRAME_KEY || ftype === FRAME_DELTA) {
      this.gotFirstFrame = true;
      if (this.counts) {
        this.counts.received++;
        this.counts.bytes += ab.byteLength;
      }
    }
    // 8 字节大端无符号毫秒时间戳 (safe within 53-bit JS Number)
    const hi = view.getUint32(1);
    const lo = view.getUint32(5);
    const tsMs = hi * 4294967296 + lo;
    const payload = new Uint8Array(ab, 9);

    if (this.cap.mode === 'webcodecs') {
      this._feedWebCodecs(ftype, tsMs, payload, ab.byteLength);
    } else {
      this._feedMse(ftype, tsMs, payload, ab.byteLength);
    }
  }

  // ---- WebCodecs 解码管线
  _initWebCodecs(meta) {
    this._teardownWebCodecs();
    this.needKey = true;
    try {
      const dec = new window.VideoDecoder({
        output: (frame) => {
          if (this.counts) this.counts.decoded++;
          // 排队按到达顺序绘制: 之前"只留最新一帧"会在 60fps 解码 + 60Hz rAF 的相位差下
          // 成批丢帧(表现就是 收/解=60 但 绘在 30~50 抖动)。短队列用于兜住突发,
          // 超出才丢最旧的, 保证延迟有界。
          if (!this.frameQ) this.frameQ = [];
          // 所有链路保留最近两帧，吸收短突发并限制绘制等待。
          if (this.frameQ.length >= 2) {
            // 丢帧要记账: 「绘 < 解」时能看出差额是这里丢的, 不至于被当成"画不动"。
            if (this.counts) this.counts.dropped = (this.counts.dropped || 0) + 1;
            try { this.frameQ.shift().close(); } catch (e) {}
          }
          this.frameQ.push(frame);
          if (!this.drawRaf) this.drawRaf = requestAnimationFrame(this._boundPumpFrame);
        },
        error: () => {
          this.needKey = true;
          this.wcErrors = (this.wcErrors || 0) + 1;
          if (!this.gotFirstFrame && this.wcErrors >= 2) {
            this.opts.onError?.('WebCodecs 硬解不兼容当前设备，请刷新或切 VNC');
            return;
          }
          this.requestKeyFrame();
        },
      });
      dec.configure({
        codec: (meta && meta.codec) || 'avc1.64002A',
        avc: { format: 'annexb' },
        optimizeForLatency: true,
      });
      this.decoder = dec;
    } catch (e) {
      this.opts.onError?.('WebCodecs 初始化失败: ' + e.message);
    }
  }

  _feedWebCodecs(ftype, tsMs, payload, totalBytes) {
    if (!this.decoder || this.decoder.state !== 'configured') return;
    const isKey = ftype === FRAME_KEY;
    if (this.needKey && !isKey) return;
    // 60fps 下 TCP 突发一次送来 3~8 帧属完全正常, 不能在 >2 时就丢 P 帧(那样会整段冻住等 4 秒关键帧)!
    // 仅在真正解码器积压 >24 帧时才跳到下一关键帧。
    if (!isKey && this.decoder.decodeQueueSize > 24) {
      // 解码器积压到只能等下一个关键帧, 这段丢的帧也记账(见 counts.dropped)。
      if (this.counts) this.counts.dropped = (this.counts.dropped || 0) + 1;
      this.needKey = true;
      return;
    }
    if (isKey) this.needKey = false;
    try {
      this.decoder.decode(new window.EncodedVideoChunk({
        type: isKey ? 'key' : 'delta',
        timestamp: (this.frameSeq++) * 16667,
        data: payload,
      }));
      this.opts.onFrame?.(tsMs, totalBytes, 0);
    } catch (e) {
      this.needKey = true;
    }
  }

  _pumpFrame() {
    this.drawRaf = 0;
    const q = this.frameQ;
    if (!q || !q.length) return;
    const f = q.shift();
    try {
      if (this.ctx && this.el) {
        // 画布 = 码流尺寸, 缩小交给浏览器(CSS + object-fit: contain)。
        // 试过"客户端按显示尺寸重画 + imageSmoothingQuality=high", 实测**更糊** ——
        // 浏览器的降采样路径比 drawImage 好, 别再改成自己缩放(见 README 的死路清单)。
        if (this._cvW !== f.displayWidth || this._cvH !== f.displayHeight) {
          this._cvW = f.displayWidth;
          this._cvH = f.displayHeight;
          this.el.width = this._cvW;
          this.el.height = this._cvH;
        }
        // 单帧绘制耗时(诊断): 硬件加速 canvas 下 2880×1920 实测 0.3~0.4ms, 120Hz 的 8.3ms 预算绰绰有余。
        // 旧记录里的 11~12ms 属于软件绘制路径, 别再用那个数推"画不动"——实测 rAF 120 时绘也能 100+。
        const now = _perfNow ? _perfNow() : 0;
        this.ctx.drawImage(f, 0, 0);
        if (now) {
          const dt = _perfNow() - now;
          this._drawEma = this._drawEma ? this._drawEma * 0.9 + dt * 0.1 : dt;
          this.drawMs = this._drawEma;
        }
        if (this.counts) this.counts.drawn++;
        this._displayed();
      }
    } catch (e) {
      /* 单帧绘制失败不打断解码 */
    } finally {
      try { f.close(); } catch (e) {}
    }
    if (q.length) this.drawRaf = requestAnimationFrame(this._boundPumpFrame);
  }

  // 独立 rAF 探针: 只数 rAF 回调, 不碰视频帧。连上时启动, 断开时停。
  _startRafProbe() {
    if (this._rafId) return;
    this._rafN = 0; this._rafT = 0;
    const step = (t) => {
      this._rafId = 0;
      if (!this.connected) return;
      this._rafN++;
      if (!this._rafT) {
        this._rafT = t;
      } else if (t - this._rafT >= 1000) {
        // 减 1: _rafN 次回调之间只有 _rafN-1 个间隔, 不减少数会多算一帧
        // (120Hz 面板曾稳定显示 121, 就是这么来的)。
        const n = this._rafN - 1;
        this.rafFps = n > 0 ? n * 1000 / (t - this._rafT) : 0;
        this._rafN = 0; this._rafT = t;
      }
      this._rafId = requestAnimationFrame(step);
    };
    this._rafId = requestAnimationFrame(step);
  }

  _stopRafProbe() {
    if (this._rafId) { cancelAnimationFrame(this._rafId); this._rafId = 0; }
    this.rafFps = 0;
    this._rafN = 0; this._rafT = 0;
  }

  _teardownWebCodecs() {
    if (this.drawRaf) { cancelAnimationFrame(this.drawRaf); this.drawRaf = 0; }
    if (this.frameQ) {
      for (const f of this.frameQ) { try { f.close(); } catch (e) {} }
      this.frameQ = [];
    }
    if (this.pendingFrame) {
      try { this.pendingFrame.close(); } catch (e) {}
      this.pendingFrame = null;
    }
    if (this.decoder) {
      try { this.decoder.close(); } catch (e) {}
      this.decoder = null;
    }
  }

  // ---- 低延迟 MSE 解码管线 (明文 HTTP 可用)
  _initMse() {
    this._teardownMse();
    const { MS, mime } = this.cap;
    const ms = new MS();
    this.ms = ms;
    this.mseInitAppended = false;
    this.mseQueue = [];
    this.mseNeedKey = true;
    this.mseStarted = false;
    this.msUrl = URL.createObjectURL(ms);
    if (this.el) {
      this.el.src = this.msUrl;
      const v = this.el;
      if (this.counts && v.requestVideoFrameCallback) {
        const presented = () => {
          if (this.ms !== ms) return;
          this.counts.drawn++;
          this._displayed();
          this.videoFrameId = v.requestVideoFrameCallback(presented);
        };
        this.videoFrameId = v.requestVideoFrameCallback(presented);
      }
      const p = this.el.play();
      if (p && p.catch) p.catch(() => {});
    }
    ms.addEventListener('sourceopen', () => {
      if (this.ms !== ms) return;
      try {
        const sb = ms.addSourceBuffer(mime);
        sb.mode = 'segments';
        this.sb = sb;
        sb.addEventListener('updateend', () => {
          this._trimMse();
          this._chaseLiveEdge();
          this._pumpMse();
        });
        this._pumpMse();
      } catch (e) {
        this.opts.onError?.('MSE 初始化失败: ' + e.message);
      }
    }, { once: true });

    // 主动追赶直播边缘(50ms 周期 + 每帧 updateend 触发): 把 MSE 缓冲压到 ~40-70ms
    this.chaseTimer = setInterval(() => this._chaseLiveEdge(), 50);
  }

  _feedMse(ftype, tsMs, payload, totalBytes) {
    if (ftype === FRAME_INIT) {
      // 独立保存 init segment (ftyp+moov), 绝不会被后续帧队列裁剪覆盖!
      this.mseInit = payload;
      this.mseNeedKey = true;
      // 如果已有旧流在播, 重建 MediaSource 无缝切换新分辨率/码率, 无需手动刷新页面
      if (this.mseInitAppended) {
        this._initMse();
      } else {
        this.mseQueue = [];
        this._pumpMse();
      }
      return;
    }
    if (!this.mseInit) return;
    const isKey = ftype === FRAME_KEY;
    if (this.mseNeedKey && !isKey) return;
    if (isKey) this.mseNeedKey = false;

    // 队列积压过多时只丢中间 delta(保留关键帧, mseInit 独立存放绝不丢失)
    if (this.mseQueue.length > 6) {
      if (isKey) {
        this.mseQueue = [payload];
      } else {
        if (this.counts) this.counts.dropped = (this.counts.dropped || 0) + 1;
        this.mseNeedKey = true;
        return;
      }
    } else {
      this.mseQueue.push(payload);
    }
    this._pumpMse();
    let bufMs = 0;
    const v = this.el;
    if (v && v.buffered && v.buffered.length) {
      bufMs = Math.max(0, (v.buffered.end(v.buffered.length - 1) - (v.currentTime || 0)) * 1000);
    }
    this.opts.onFrame?.(tsMs, totalBytes, bufMs);
  }

  _pumpMse() {
    if (!this.sb || this.sb.updating) return;
    // 确保新 SourceBuffer 第一个塞进去的一定是 init segment (ftyp+moov)
    if (!this.mseInitAppended) {
      if (!this.mseInit) return;
      try {
        this.sb.appendBuffer(this.mseInit);
        this.mseInitAppended = true;
      } catch (e) {
        this._initMse();
      }
      return;
    }
    if (!this.mseQueue.length) return;
    const chunk = this.mseQueue.shift();
    try {
      this.sb.appendBuffer(chunk);
    } catch (e) {
      if (e && e.name === 'QuotaExceededError') {
        this._trimMse(true);
      } else {
        this._initMse();
        this.requestKeyFrame();
      }
    }
  }

  _trimMse(aggressive = false) {
    if (!this.sb || this.sb.updating || !this.el) return;
    const b = this.sb.buffered;
    if (!b || !b.length) return;
    const ct = this.el.currentTime || 0;
    const keepBack = aggressive ? 0.5 : 3.0;
    if (ct - b.start(0) > keepBack + 2.0) {
      try { this.sb.remove(b.start(0), ct - keepBack); } catch (e) {}
    }
  }

  _chaseLiveEdge() {
    const v = this.el;
    if (!v || !v.buffered || !v.buffered.length) return;
    const end = v.buffered.end(v.buffered.length - 1);
    const lag = end - v.currentTime;
    // 目标缓冲由链路决定: 直连 60ms / 中继 160ms / DERP 220ms。抖动被缓冲吸收,
    // 直连仍保持原来的低延迟, 不会因为改这一处而变慢。
    const want = Math.max(0.03, (this.opts.bufferMs || 60) / 1000);
    // 首帧起播: 保留目标缓冲, 不再一律拉到直播边缘(中继链路才不会一开局就抖)
    if (!this.mseStarted && end > 0.05) {
      this.mseStarted = true;
      if (lag > want + 0.05) {
        try { v.currentTime = Math.max(0, end - want); } catch (e) {}
        v.playbackRate = 1.0;
        return;
      }
    }
    // 追帧阈值按目标缓冲等比缩放: 60ms 时与旧行为基本一致
    if (lag > want * 7.5) {
      try { v.currentTime = Math.max(0, end - want); } catch (e) {}
      v.playbackRate = 1.0;
    } else if (lag > want * 3.3) {
      v.playbackRate = 1.35;
    } else if (lag > want * 1.7) {
      v.playbackRate = 1.18;
    } else if (lag > want) {
      v.playbackRate = 1.06;
    } else if (v.playbackRate !== 1.0) {
      v.playbackRate = 1.0;
    }
    if (v.paused && v.readyState >= 2) {
      const p = v.play();
      if (p && p.catch) p.catch(() => {});
    }
  }

  _teardownMse() {
    if (this.videoFrameId != null) {
      this.el?.cancelVideoFrameCallback?.(this.videoFrameId);
      this.videoFrameId = null;
    }
    if (this.chaseTimer) { clearInterval(this.chaseTimer); this.chaseTimer = 0; }
    this.mseQueue = [];
    this.sb = null;
    if (this.ms) {
      try { if (this.ms.readyState === 'open') this.ms.endOfStream(); } catch (e) {}
      this.ms = null;
    }
    if (this.el && this.el.tagName === 'VIDEO') {
      try { this.el.pause(); this.el.removeAttribute('src'); this.el.load(); } catch (e) {}
    }
    if (this.msUrl) {
      try { URL.revokeObjectURL(this.msUrl); } catch (e) {}
      this.msUrl = '';
    }
  }

  // 每秒取一次增量。MSE 没有解码输出回调，不拿分片数冒充解码帧率。
  sampleRates(dt) {
    const c = this.counts;
    if (!c) return null;
    const wc = this.cap.mode === 'webcodecs';
    const rates = {
      received: c.received / dt, kbps: c.bytes * 8 / dt / 1000,
      decoded: wc ? c.decoded / dt : null,
      drawn: wc || this.el?.requestVideoFrameCallback ? c.drawn / dt : null,
      // 丢帧(队列满/解码积压跳过): 「绘 < 解」的差额应该 ≈ 这里, 不是"画不动"。
      dropped: (c.dropped || 0) / dt,
      // 诊断: rAF 节拍(浏览器交付给页面的帧率, 不等于面板刷新率) 与单帧绘制耗时。
      // 「绘」掉到 60 而 raf 也是 60 -> 浏览器在压帧(窗口态静止就是这样), 不是我们丢帧。
      raf: this.rafFps || null,
      drawMs: this.drawMs || null,
    };
    c.received = c.decoded = c.drawn = c.bytes = 0; c.dropped = 0;
    return rates;
  }

  _displayed() {
    if (!this.opts.watchDisplay || !this.connected || !this.meta) return;
    const first = !this.lastDisplayAt;
    this.lastDisplayAt = Date.now();
    if (first) this.opts.onConnect?.(this.meta, this.cap);
  }

  _watchDisplay(ws) {
    let since = Date.now(), opened = false, videoTime = -1;
    this.stallTimer = setInterval(() => {
      if (this.ws !== ws) return;
      const now = Date.now();
      if (document.hidden) { since = now; return; }
      if (this.connected && !opened) {
        opened = true;
        since = now;
      }
      // MSE 以播放器实际推进为准，收到分片或入解码队列都不算出图。
      const v = this.el;
      if (opened && this.cap.mode === 'mse' && v && v.readyState >= 2 &&
          !v.paused && v.currentTime !== videoTime) {
        videoTime = v.currentTime;
        this._displayed();
      }
      const gap = now - Math.max(since, this.lastDisplayAt);
      if (gap >= 15000) {
        const reason = !opened ? '视频握手超时' : !this.lastDisplayAt ? '首帧超时' : '画面停滞';
        this.disconnect();
        this.opts.onDisconnect?.({ clean: false, reason, wasConnected: opened });
      } else if (this.lastDisplayAt && gap > 6000 && now - this.lastIdrAt > 8000) {
        this.lastIdrAt = now;
        this.requestKeyFrame();
      }
    }, 1000);
  }

  _startStallWatchdog() {
    this._stopStallWatchdog();
    // 首帧到达前绝不触发 idr 重启(弱网加载首帧慢是正常的, 半路杀编码器反而永远出不了图);
    // 正常出图后若超过 6 秒断流(冷却 8 秒)再触发自愈。
    this.stallTimer = setInterval(() => {
      if (!this.connected || !this.gotFirstFrame || !this.lastFrameAt) return;
      const now = Date.now();
      const gap = now - this.lastFrameAt;
      if (gap > 6000 && now - this.lastIdrAt > 8000) {
        this.lastIdrAt = now;
        this.requestKeyFrame();
        if (gap > 9000 && this.cap && this.cap.mode === 'mse') {
          this._initMse();
        }
      }
    }, 1500);
  }

  _stopStallWatchdog() {
    if (this.stallTimer) { clearInterval(this.stallTimer); this.stallTimer = 0; }
  }

  _teardownDecoder() {
    this._stopStallWatchdog();
    this._stopRafProbe();
    this._teardownWebCodecs();
    this._teardownMse();
  }

  // ---- 几何与截图
  getMediaRect() {
    if (!this.el) return null;
    const box = this.el.getBoundingClientRect();
    const mw = (this.el.tagName === 'VIDEO' ? this.el.videoWidth : this.el.width)
      || (this.meta && this.meta.w) || 0;
    const mh = (this.el.tagName === 'VIDEO' ? this.el.videoHeight : this.el.height)
      || (this.meta && this.meta.h) || 0;
    return computeContainRect(box, mw, mh);
  }

  capturePngBlob(cb) {
    if (!this.el) { cb(null); return; }
    if (this.el.tagName === 'CANVAS') {
      if (!this.el.width) { cb(null); return; }
      this.el.toBlob(cb, 'image/png');
      return;
    }
    const vw = this.el.videoWidth, vh = this.el.videoHeight;
    if (!vw || !vh) { cb(null); return; }
    const tmp = document.createElement('canvas');
    tmp.width = vw; tmp.height = vh;
    tmp.getContext('2d').drawImage(this.el, 0, 0, vw, vh);
    tmp.toBlob(cb, 'image/png');
  }

  // ---- 低延迟直通输入 (复用同一条 WebSocket)
  _sendJson(obj) {
    if (!this.ws || this.ws.readyState !== 1) return false;
    try { this.ws.send(JSON.stringify(obj)); return true; } catch (e) { return false; }
  }

  sendMove(fx, fy) {
    return this._sendJson({ t: 'm', x: clamp01(fx), y: clamp01(fy) });
  }

  sendButton(btn, down, fx, fy) {
    const msg = { t: 'b', btn, down: down ? 1 : 0 };
    if (fx != null && fy != null) { msg.x = clamp01(fx); msg.y = clamp01(fy); }
    return this._sendJson(msg);
  }

  sendClick(btn, fx, fy) {
    return this._sendJson({ t: 'c', btn, x: clamp01(fx), y: clamp01(fy) });
  }

  sendWheel(dx, dy, fx, fy) {
    const msg = { t: 'w', dx, dy };
    if (fx != null && fy != null) { msg.x = clamp01(fx); msg.y = clamp01(fy); }
    return this._sendJson(msg);
  }

  sendKey(ks, down) {
    return this._sendJson({ t: 'k', ks, down: down ? 1 : 0 });
  }

  setPreset(preset) {
    return this._sendJson({ t: 'cfg', preset });
  }

  sendAge(ms) {
    if (typeof ms !== 'number' || !isFinite(ms)) return false;
    return this._sendJson({ t: 'age', ms: Math.max(0, Math.round(ms)) });
  }

  requestKeyFrame() {
    return this._sendJson({ t: 'idr' });
  }

  sendHeartbeat() {
    return this._sendJson({ t: 'hb' });
  }

  snapshotDataUrl(quality = 0.92) {
    if (!this.el) return '';
    try {
      if (this.el.tagName === 'CANVAS') {
        if (!this.el.width || !this.el.height) return '';
        return this.el.toDataURL('image/jpeg', quality);
      }
      if (this.el.tagName === 'VIDEO' && this.el.videoWidth && this.el.videoHeight) {
        const c = document.createElement('canvas');
        c.width = this.el.videoWidth;
        c.height = this.el.videoHeight;
        c.getContext('2d').drawImage(this.el, 0, 0, c.width, c.height);
        return c.toDataURL('image/jpeg', quality);
      }
    } catch (e) {}
    return '';
  }
}

function clamp01(v) {
  return v < 0 ? 0 : v > 1 ? 1 : v;
}


/**
 * 超低延迟 WebAudio PCM 播放器 (/ws/audio-low):
 *   绕开浏览器 <audio> 的 ~5 秒缓冲, 维护 60~140ms 自适应抖动缓冲,
 *   Android / Desktop / iOS Safari 明文 HTTP 均可稳定 ~80ms 延迟。
 */
export class LowLatencyAudioPlayer {
  constructor(opts = {}) {
    this.opts = opts;
    this.ws = null;
    this.ctx = null;
    this.gain = null;
    this.analyser = null;
    this.volume = typeof opts.volume === 'number' ? opts.volume : 1.0;
    this.sampleRate = 24000;
    this.channels = 1;
    this.nextPlayTime = 0;
    this.readyFired = false;
    this.stopped = false;
    this.lastAt = 0;          // 最近一次收到音频包的时刻(看门狗用)
    this.opus = false;        // 当前是不是 Opus 通道(解不了会自动退回 PCM)
    this.dec = null;          // WebCodecs AudioDecoder
  }

  sinceLastPcm() {
    return this.lastAt ? Date.now() - this.lastAt : 99999;
  }

  static supported() {
    return typeof window !== 'undefined' && !!(window.AudioContext || window.webkitAudioContext);
  }

  setVolume(v) {
    const clamped = Math.max(0, Math.min(1, Number(v) || 0));
    this.volume = clamped;
    if (this.gain && this.ctx) {
      try { this.gain.gain.setValueAtTime(clamped, this.ctx.currentTime); } catch (e) {
        this.gain.gain.value = clamped;
      }
    }
  }

  getAnalyser() {
    return this.analyser;
  }

  getLagMs() {
    if (!this.ctx || !this.readyFired || this.stopped) return null;
    const queued = (this.nextPlayTime - this.ctx.currentTime) * 1000;
    if (!isFinite(queued) || queued < -50) return null;
    // 播放队列缓冲 + 20ms 采集帧长 + ~5ms 音频子系统搬运
    return Math.max(25, Math.round(Math.max(0, queued) + 25));
  }

  sendHeartbeat() {
    if (this.ws && this.ws.readyState === 1) {
      try { this.ws.send('{"t":"hb"}'); } catch (e) {}
    }
  }

  start(src = 'sys', extraParams = null) {
    this.stop();
    if (!LowLatencyAudioPlayer.supported()) {
      this.opts.onError?.('当前浏览器不支持 WebAudio');
      return false;
    }
    this.stopped = false;
    this.readyFired = false;
    const AC = window.AudioContext || window.webkitAudioContext;
    try {
      this.ctx = new AC({ latencyHint: 'interactive' });
      this.analyser = this.ctx.createAnalyser();
      this.analyser.fftSize = 512;
      this.gain = this.ctx.createGain();
      this.gain.gain.value = this.volume;
      // BufferSource -> Analyser -> Gain -> Destination:
      // 调低手机外放音量时, 收音电平表仍准确反映麦克风真实电平
      this.analyser.connect(this.gain);
      this.gain.connect(this.ctx.destination);
      if (this.ctx.state === 'suspended') {
        const p = this.ctx.resume();
        if (p && p.catch) p.catch(() => {});
      }
    } catch (e) {
      this.opts.onError?.(e.message || 'AudioContext 初始化失败');
      return false;
    }
    this.nextPlayTime = 0;

    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const qs = new URLSearchParams({ src });
    if (extraParams && typeof extraParams === 'object') {
      for (const [k, v] of Object.entries(extraParams)) {
        if (v != null && v !== '') qs.set(k, String(v));
      }
    }
    const ws = new WebSocket(`${proto}://${location.host}/ws/audio-low?${qs}`);
    ws.binaryType = 'arraybuffer';
    this.ws = ws;

    ws.onmessage = (ev) => {
      if (this.ws !== ws || this.stopped || !this.ctx) return;
      if (typeof ev.data === 'string') {
        try {
          const msg = JSON.parse(ev.data);
          if (msg.t === 'meta') {
            this.sampleRate = msg.sampleRate || 24000;
            this.channels = msg.channels || 1;
            if (msg.codec === 'opus') this._initOpusDecoder();
          } else if (msg.t === 'err') {
            this.opts.onError?.(msg.d || '音频流错误');
          }
        } catch (e) {}
        return;
      }
      if (ev.data instanceof ArrayBuffer && ev.data.byteLength >= 2) {
        if (!this.readyFired) {
          this.readyFired = true;
          this.opts.onReady?.();
        }
        if (this.opus && this.dec) {
          // 一个 WS 帧 = 一个 Opus 帧(20ms)。时间戳用到达时刻: 抖动缓冲自己按
          // nextPlayTime 排序, 这里不需要媒体时间轴。
          this.lastAt = Date.now();
          try {
            this.dec.decode(new window.EncodedAudioChunk({
              type: 'key',
              timestamp: Math.round(performance.now() * 1000),
              data: ev.data,
            }));
          } catch (e) {
            this._dropOpus();
            this._schedulePcmFallbackHint();
          }
          return;
        }
        this._schedulePcm(ev.data);
      }
    };
    ws.onerror = () => {
      if (this.ws !== ws || this.stopped) return;
      this.opts.onError?.('低延迟音频连接失败');
    };
    ws.onclose = () => {
      if (this.ws !== ws || this.stopped) return;
      this.ws = null;
      this.opts.onClose?.();
    };
    return true;
  }

  _initOpusDecoder() {
    if (this.dec || typeof window === 'undefined' || !window.AudioDecoder) {
      this.opus = false;
      return;
    }
    try {
      const dec = new window.AudioDecoder({
        output: (data) => this._onAudioData(data),
        error: () => {
          // 解码器报错(设备不支持/流不对): 放弃 Opus, 由调用方重连回 PCM
          if (this.dec === dec) this._dropOpus();
          this.opts.onOpusFailed?.();
        },
      });
      dec.configure({
        codec: 'opus',
        sampleRate: this.sampleRate || 48000,
        numberOfChannels: 1,
      });
      this.dec = dec;
      this.opus = true;
    } catch (e) {
      this.opus = false;
      this.dec = null;
    }
  }

  _dropOpus() {
    this.opus = false;
    const d = this.dec;
    this.dec = null;
    if (d) { try { d.close(); } catch (e) {} }
  }

  // 提示上层重连(它会改用 PCM 地址再来一次; 服务端不认 opus 时本来就直接给 PCM)
  _schedulePcmFallbackHint() {
    this.opts.onPcmFallback?.();
  }

  _onAudioData(data) {
    try {
      const frames = data.numberOfFrames;
      const rate = data.sampleRate || this.sampleRate || 48000;
      if (frames) {
        const f32 = new Float32Array(frames);
        try {
          data.copyTo(f32, { planeIndex: 0, format: 'f32-planar' });
        } catch (e) {
          data.copyTo(f32, { planeIndex: 0 });
        }
        this._enqueue(f32, rate);
      }
    } finally {
      try { data.close(); } catch (e) {}
    }
  }

  _schedulePcm(ab) {
    const samples = ab.byteLength >> 1;
    if (!samples) return;
    const i16 = new Int16Array(ab, 0, samples);
    const f32 = new Float32Array(samples);
    for (let i = 0; i < samples; i++) f32[i] = i16[i] / 32768;
    this._enqueue(f32, this.sampleRate);
  }

  // PCM / Opus 解出来的 Float32 都从这里进抖动缓冲
  _enqueue(samples, rate) {
    this.lastAt = Date.now();
    const ctx = this.ctx;
    if (!ctx || ctx.state === 'closed' || !samples.length) return;
    if (ctx.state === 'suspended') {
      const p = ctx.resume();
      if (p && p.catch) p.catch(() => {});
    }
    const buf = ctx.createBuffer(1, samples.length, rate || this.sampleRate);
    buf.getChannelData(0).set(samples);

    const now = ctx.currentTime;
    // 目标缓冲 65ms; 落伍或积压超过 220ms 时直接拉齐到 65ms, 永不累积延迟
    if (this.nextPlayTime < now + 0.01 || this.nextPlayTime > now + 0.22) {
      this.nextPlayTime = now + 0.065;
    }
    const node = ctx.createBufferSource();
    node.buffer = buf;
    node.connect(this.analyser || this.gain || ctx.destination);
    node.start(this.nextPlayTime);
    this.nextPlayTime += buf.duration;
  }

  stop() {
    this.stopped = true;
    this.readyFired = false;
    this._dropOpus();
    if (this.ws) {
      const w = this.ws;
      this.ws = null;
      try { w.onclose = null; w.onerror = null; w.close(); } catch (e) {}
    }
    this.analyser = null;
    this.gain = null;
    if (this.ctx) {
      const c = this.ctx;
      this.ctx = null;
      try { c.close(); } catch (e) {}
    }
    this.nextPlayTime = 0;
  }
}
