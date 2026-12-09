// MEOW WebRTC (WHEP) 客户端模块
//
// 职责单一:
//   - 通过已鉴权的 POST /api/webrtc/whep 与本机 go2rtc 完成 SDP 交换
//   - 媒体流(H.264 + Opus)直走 UDP/SRTP + GCC 拥塞控制(4G/5G 零 TCP 队头阻塞)
//   - 键鼠控制复用独立的 /ws/input (XTest 直通), 接口与 StreamClient 完全一致

import { computeContainRect } from '/static/stream.js';

export class WebRTCClient {
  constructor(container, opts = {}) {
    this.container = container;
    this.opts = opts;
    this.pc = null;
    this.inputWs = null;
    this.el = null;
    this.connected = false;
    this.closed = false;
    this.statsTimer = 0;
    this._lastFrames = 0;
    this._lastBytes = 0;
  }

  static supported() {
    return typeof window !== 'undefined' && typeof window.RTCPeerConnection === 'function';
  }

  async connect(viewerId = '') {
    this.disconnect();
    if (!WebRTCClient.supported()) {
      this.opts.onError?.('当前浏览器不支持 WebRTC');
      return false;
    }
    this.closed = false;
    this._mountVideo();
    this._openInputWs(viewerId);

    const pc = new RTCPeerConnection({ iceServers: [] });
    this.pc = pc;
    pc.addTransceiver('video', { direction: 'recvonly' });
    pc.addTransceiver('audio', { direction: 'recvonly' });

    pc.ontrack = (ev) => {
      if (this.pc !== pc || !this.el) return;
      // W3C WebRTC 低延迟扩展: 默认会议抖动缓冲约 150~300ms, 压到 15ms 显著降低操控延迟
      const rx = ev.receiver;
      if (rx) {
        try {
          if ('jitterBufferTarget' in rx) rx.jitterBufferTarget = ev.track.kind === 'video' ? 15 : 30;
          else if ('playoutDelayHint' in rx) rx.playoutDelayHint = ev.track.kind === 'video' ? 0.015 : 0.03;
        } catch (e) {}
      }
      if (ev.streams && ev.streams[0]) {
        this.el.srcObject = ev.streams[0];
      } else {
        if (!this.el.srcObject) this.el.srcObject = new MediaStream();
        this.el.srcObject.addTrack(ev.track);
      }
      const p = this.el.play();
      if (p && p.catch) p.catch(() => {});
    };

    pc.onconnectionstatechange = () => {
      if (this.pc !== pc) return;
      const st = pc.connectionState;
      if (st === 'connected') {
        this.connected = true;
        this._startStats();
        this.opts.onConnect?.({
          encoder: 'h264_vaapi',
          preset: 'webrtc',
          w: this.el?.videoWidth || 0,
          h: this.el?.videoHeight || 0,
        }, { mode: 'webrtc', label: 'WebRTC UDP' });
      } else if (st === 'failed' || st === 'disconnected' || st === 'closed') {
        const was = this.connected;
        this.connected = false;
        this._stopStats();
        if (!this.closed) {
          this.opts.onDisconnect?.({ clean: st === 'closed', wasConnected: was });
        }
      }
    };

    try {
      const offer = await pc.createOffer();
      await pc.setLocalDescription(offer);
      // 等待 ICE 候选收集完成(最多 1.2s, Tailscale/LAN 通常 <50ms)
      await new Promise((resolve) => {
        if (pc.iceGatheringState === 'complete') { resolve(); return; }
        const tm = setTimeout(resolve, 1200);
        pc.addEventListener('icegatheringstatechange', () => {
          if (pc.iceGatheringState === 'complete') { clearTimeout(tm); resolve(); }
        });
      });
      if (this.closed || this.pc !== pc) return false;

      const resp = await fetch('/api/webrtc/whep', {
        method: 'POST',
        headers: { 'Content-Type': 'application/sdp' },
        body: pc.localDescription.sdp,
      });
      if (!resp.ok) {
        const txt = await resp.text().catch(() => '');
        throw new Error(txt || `HTTP ${resp.status}`);
      }
      const answerSdp = await resp.text();
      if (this.closed || this.pc !== pc) return false;
      await pc.setRemoteDescription({ type: 'answer', sdp: answerSdp });
      return true;
    } catch (e) {
      if (!this.closed) {
        this.opts.onError?.('WebRTC 建连失败: ' + (e.message || e));
      }
      this.disconnect();
      return false;
    }
  }

  disconnect() {
    this.closed = true;
    this.connected = false;
    this._stopStats();
    if (this.pc) {
      try { this.pc.onconnectionstatechange = null; this.pc.close(); } catch (e) {}
      this.pc = null;
    }
    if (this.inputWs) {
      try { this.inputWs.onclose = null; this.inputWs.close(); } catch (e) {}
      this.inputWs = null;
    }
    if (this.el) {
      try { this.el.pause(); this.el.srcObject = null; } catch (e) {}
      if (this.el.parentNode) this.el.parentNode.removeChild(this.el);
      this.el = null;
    }
  }

  setMuted(muted) {
    if (this.el) this.el.muted = !!muted;
  }

  _mountVideo() {
    this.container.innerHTML = '';
    const v = document.createElement('video');
    v.className = 'stream-media';
    v.muted = true;   // 浏览器自动播放策略要求默认静音, 点声音键解除静音
    v.autoplay = true;
    v.playsInline = true;
    v.disableRemotePlayback = true;
    v.style.cssText = 'width:100%;height:100%;object-fit:contain;display:block;background:#000;pointer-events:none;backface-visibility:hidden;will-change:transform;';
    this.container.appendChild(v);
    this.el = v;
  }

  _openInputWs(viewerId = '') {
    const proto = location.protocol === 'https:' ? 'wss' : 'ws';
    const q = viewerId ? `?viewer=${encodeURIComponent(viewerId)}` : '';
    const ws = new WebSocket(`${proto}://${location.host}/ws/input${q}`);
    this.inputWs = ws;
    ws.onclose = () => {
      if (this.inputWs === ws) this.inputWs = null;
    };
  }

  _startStats() {
    this._stopStats();
    this._lastFrames = 0;
    this._lastBytes = 0;
    this.statsTimer = setInterval(async () => {
      if (!this.pc || !this.connected) return;
      try {
        const stats = await this.pc.getStats();
        let rttMs = 0, jbMs = 0, df = 0, db = 0;
        stats.forEach((r) => {
          if (r.type === 'candidate-pair' && r.state === 'succeeded' && typeof r.currentRoundTripTime === 'number') {
            rttMs = r.currentRoundTripTime * 1000;
          }
          if (r.type === 'inbound-rtp' && r.kind === 'video') {
            df = (r.framesDecoded || 0) - this._lastFrames;
            db = (r.bytesReceived || 0) - this._lastBytes;
            this._lastFrames = r.framesDecoded || 0;
            this._lastBytes = r.bytesReceived || 0;
            if (r.jitterBufferEmittedCount > 0 && typeof r.jitterBufferDelay === 'number') {
              jbMs = (r.jitterBufferDelay / r.jitterBufferEmittedCount) * 1000;
            }
          }
        });
        if (df > 0) {
          // 真实 WebRTC 端到端估算延迟 = 抖动缓冲均时 + 单向网络 RTT/2
          const estLagMs = Math.round(jbMs + rttMs / 2);
          for (let i = 0; i < df; i++) {
            this.opts.onFrame?.(0, i === 0 ? Math.max(0, db) : 0, estLagMs);
          }
        }
      } catch (e) {}
    }, 500);
  }

  _stopStats() {
    if (this.statsTimer) { clearInterval(this.statsTimer); this.statsTimer = 0; }
  }

  getMediaRect() {
    if (!this.el) return null;
    const box = this.el.getBoundingClientRect();
    return computeContainRect(box, this.el.videoWidth || 0, this.el.videoHeight || 0);
  }

  capturePngBlob(cb) {
    if (!this.el || !this.el.videoWidth || !this.el.videoHeight) { cb(null); return; }
    const tmp = document.createElement('canvas');
    tmp.width = this.el.videoWidth; tmp.height = this.el.videoHeight;
    tmp.getContext('2d').drawImage(this.el, 0, 0, tmp.width, tmp.height);
    tmp.toBlob(cb, 'image/png');
  }

  _send(obj) {
    if (!this.inputWs || this.inputWs.readyState !== 1) return false;
    try { this.inputWs.send(JSON.stringify(obj)); return true; } catch (e) { return false; }
  }

  sendMove(fx, fy) { return this._send({ t: 'm', x: clamp01(fx), y: clamp01(fy) }); }
  sendButton(btn, down, fx, fy) {
    const m = { t: 'b', btn, down: down ? 1 : 0 };
    if (fx != null && fy != null) { m.x = clamp01(fx); m.y = clamp01(fy); }
    return this._send(m);
  }
  sendClick(btn, fx, fy) { return this._send({ t: 'c', btn, x: clamp01(fx), y: clamp01(fy) }); }
  sendWheel(dx, dy, fx, fy) {
    const m = { t: 'w', dx, dy };
    if (fx != null && fy != null) { m.x = clamp01(fx); m.y = clamp01(fy); }
    return this._send(m);
  }
  sendKey(ks, down) { return this._send({ t: 'k', ks, down: down ? 1 : 0 }); }
  setPreset() {}
  requestKeyFrame() {}
}

function clamp01(v) { return v < 0 ? 0 : v > 1 ? 1 : v; }
