// Web 终端: xterm.js <-> /ws/term
'use strict';
const statusEl = document.getElementById('term-status');
if (window.LoadTip) LoadTip.start(['页面', '样式', '终端就绪']);
const FONT_KEY = 'meow_term_font';
// 主题色: 终端的光标、以及 ANSI 蓝, 都跟着它走(原来写死成默认蓝 #4da3ff)。
// 页面里 render() 注入的 :root{--acc} 已经生效, 所以这里读得到。
// 主题色只在浅/亮范围里取, 所以拿来当 ANSI 蓝也不会看不清。
const ACC = (getComputedStyle(document.documentElement)
  .getPropertyValue('--acc').trim()) || '#4da3ff';
const term = new Terminal({
  fontSize: Math.min(22, Math.max(10, Number(localStorage.getItem(FONT_KEY)) || 14)),
  fontFamily: '"Cascadia Mono", "JetBrains Mono", Menlo, Consolas, monospace',
  cursorBlink: true,
  scrollback: 5000,
  // 背景跟着全局的自定义背景走(原来是写死的 #0b0f14 -> 整屏全黑)。
  // 画布透明 + 页面那层半透明面板(#terminal, 见 app.css) = 底图透出来,
  // 文字又不会被照片晃得看不清; 透出多少由设置里"背景透明度"统一控制。
  // allowTransparency 是 xterm 允许画布透明的开关, 不开的话某些渲染器仍会
  // 自己铺一层不透明底色。
  allowTransparency: true,
  theme: {
    background: 'rgba(0,0,0,0)', foreground: '#dce6f2', cursor: ACC,
    selectionBackground: '#264f78',
    black: '#5a6a7d', red: '#ff6b6b', green: '#3ecf8e', yellow: '#ffb454',
    blue: ACC, magenta: '#c792ea', cyan: '#56d4dd', white: '#dce6f2',
  },
});
const fit = new FitAddon.FitAddon();
term.loadAddon(fit);
term.open(document.getElementById('terminal'));

let ws = null, reconnectTimer = 0;
let lastCols = 0, lastRows = 0, fitTimer = 0;

function wsSend(obj) { if (ws && ws.readyState === 1) ws.send(JSON.stringify(obj)); }

function connect() {
  clearTimeout(reconnectTimer);
  if (connect._leaving || document.hidden) return;
  if (ws && ws.readyState < 2) {
    ws.onclose = null;
    try { ws.close(); } catch (e) {}
  }
  statusEl.className = 'host';
  statusEl.textContent = '连接中…';
  const socket = new WebSocket(`${location.protocol === 'https:' ? 'wss' : 'ws'}://${location.host}/ws/term`);
  ws = socket;
  socket.binaryType = 'arraybuffer';
  socket.onopen = () => {
    if (ws !== socket) return;
    connect._retry = 0;
    // 不写死家目录: 换台机器/换个用户就错了。bash 起来后自己会打印提示符, 这里不用多说。
    statusEl.className = 'host ok';
    statusEl.textContent = '已连接';
    doFit(true);
    term.focus();
  };
  socket.onmessage = (e) => {
    if (ws !== socket) return;
    if (e.data instanceof ArrayBuffer) {
      term.write(new Uint8Array(e.data));
      // 第一坨输出到了 = shell 提示符出来了, 才算真的能用(WS onopen 只是连上)
      if (window.LoadTip) LoadTip.step('终端就绪');
    }
    else {
      try {
        const msg = JSON.parse(e.data);
        if (msg.t === 'err') {
          if (window.LoadTip) LoadTip.fail('终端就绪', msg.d || '终端启动失败');
          statusEl.className = 'host bad';
          statusEl.textContent = msg.d || '终端启动失败';
          term.write('\r\n' + statusEl.textContent + '\r\n');
          return;
        }
      } catch (e) { /* 普通文字原样显示 */ }
      term.write(e.data);
    }
  };
  socket.onclose = () => {
    if (ws !== socket) return;
    ws = null;
    if (connect._leaving) return;
    statusEl.className = 'host bad';
    statusEl.textContent = '连接断开';
    if (!document.hidden) {
      const n = connect._retry || 0;
      connect._retry = n + 1;
      const delay = Math.min(8000, Math.round(1000 * Math.pow(1.8, n) + Math.random() * 400));
      reconnectTimer = setTimeout(connect, delay);
    }
  };
  socket.onerror = () => {
    if (ws !== socket) return;
    statusEl.className = 'host bad';
    statusEl.textContent = '连接出错';
  };
}

function doFit(force = false) {
  try {
    fit.fit();
    if (force || term.cols !== lastCols || term.rows !== lastRows) {
      lastCols = term.cols;
      lastRows = term.rows;
      wsSend({ t: 'r', c: term.cols, r: term.rows });
    }
  } catch (e) {}
}

function scheduleFit() {
  clearTimeout(fitTimer);
  fitTimer = setTimeout(() => {
    requestAnimationFrame(() => doFit(false));
  }, 80);
}

term.onData((d) => wsSend({ t: 'i', d }));
window.addEventListener('resize', scheduleFit);
document.addEventListener('visibilitychange', () => {
  if (!document.hidden) {
    if (!ws || ws.readyState > 1) { connect._retry = 0; connect(); }
    else scheduleFit();
  }
});
window.addEventListener('pagehide', () => {
  connect._leaving = true;
  clearTimeout(reconnectTimer);
  if (ws) { const old = ws; ws = null; try { old.onclose = null; old.close(); } catch (e) {} }
});

const SEQ = {
  esc: '\x1b', tab: '\t', 'ctrl-c': '\x03', 'ctrl-d': '\x04', 'ctrl-u': '\x15',
  up: '\x1b[A', down: '\x1b[B', left: '\x1b[D', right: '\x1b[C',
  pipe: '|', slash: '/', dash: '--',
};
document.querySelectorAll('.qkbar button').forEach((b) => {
  b.addEventListener('click', (ev) => {
    ev.preventDefault();
    const s = b.dataset.seq;
    if (s === 'kb') { term.focus(); return; }
    if (SEQ[s] != null) { wsSend({ t: 'i', d: SEQ[s] }); term.focus(); }
  });
});
document.getElementById('term-reconnect').addEventListener('click', () => {
  clearTimeout(reconnectTimer);
  term.reset();
  connect();
});

// 终端字号调节(持久化)
function changeFont(delta) {
  const n = Math.min(22, Math.max(10, term.options.fontSize + delta));
  term.options.fontSize = n;
  localStorage.setItem(FONT_KEY, String(n));
  doFit();
}
document.getElementById('qk-fontd').addEventListener('click', () => { changeFont(-1); term.focus(); });
document.getElementById('qk-fonti').addEventListener('click', () => { changeFont(1); term.focus(); });

connect();
