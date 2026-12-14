// 全屏信息区的排版契约(用户 2026-12-14 要求):
//   ① 编码/档位 + 收/解        ② 绘/rAF/绘耗(单独第二行)        ③ 帧龄/带宽/网络
// 第二行必须只放"手机这一端画得动吗", 这样 rAF 一掉到 60 就能一眼看出是屏幕降频,
// 而不是服务端/链路丢帧。这里把 vnc.js 里的几个纯函数抠出来跑, 不依赖浏览器。
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');

const vncJs = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

// 按大括号配对抠出 `function xxx(...) {...}` 的整段源码。
function extractFn(src, name) {
  const start = src.indexOf(`function ${name}(`);
  assert(start >= 0, `vnc.js 里找不到 function ${name}`);
  const brace = src.indexOf('{', start);
  let depth = 0;
  for (let i = brace; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  assert.fail(`function ${name} 的大括号没配平`);
}

const FN_NAMES = ['rateCore', 'rateDraw', 'rateDetails', 'renderFsInfo'];
const FN_SRC = FN_NAMES.map((n) => extractFn(vncJs, n)).join('\n');

function runFsInfo(opts) {
  const {
    rates = null,
    connected = true,
    streamMode = true,
    meta = { preset: 'native', encoder: 'hevc_vaapi' },
    lastFps = 0, kbs = 3000, age = 30, ping = 12, rtt = 18, hint = '',
  } = opts || {};
  const el = { textContent: '' };
  // 用参数把模块级变量喂进去, 再执行抠出来的函数。
  const factory = new Function(
    '__el', '__rates', '__connected', '__mode', '__meta',
    '__lastFps', '__kbs', '__age', '__ping', '__rtt', '__hint',
    `
    let streamRates = __rates, connected = __connected, streamMode = __mode,
        streamMeta = __meta, lastFps = __lastFps, lastKbs = __kbs,
        curFrameAge = __age, pingEma = __ping, streamRtt = __rtt, tailnetHint = __hint;
    const $ = (id) => (id === 'vnc-fs-info' ? __el : null);
    const fmtLag = (ms) => (ms == null ? '--' : Math.round(ms) + 'ms');
    ${FN_SRC}
    return { renderFsInfo, rateDetails, rateDraw };
    `);
  const api = factory(el, rates, connected, streamMode, meta, lastFps, kbs, age, ping, rtt, hint);
  api.renderFsInfo();
  return { lines: el.textContent.split('\n'), api };
}

// 1. 正常高刷会话: 三行, 第二行只有绘/rAF/绘耗。
{
  const { lines, api } = runFsInfo({
    rates: { received: 120, decoded: 120, drawn: 85, raf: 90, drawMs: 11.4, kbps: 24000 },
  });
  assert.equal(lines.length, 3, `应为 3 行, 实际: ${JSON.stringify(lines)}`);
  assert.match(lines[0], /^H\.264·原画60 · 收 120 · 解 120 fps$/);
  assert.doesNotMatch(lines[0], /绘|rAF|绘耗/, '第一行不该再出现绘/rAF/绘耗');
  assert.equal(lines[1], '绘 85 fps · rAF 90 · 绘耗 11.4ms');
  assert.match(lines[2], /^画面 30ms 前 · /);
  // 单行版(设置面板/悬浮提示)仍然是完整的一句。
  assert.equal(api.rateDetails(), '收 120 · 解 120 fps · 绘 85 fps · rAF 90 · 绘耗 11.4ms');
}

// 2. 手机降频: 画幅没变但 rAF 掉到 60 —— 第二行要如实反映(这就是排查时看的那个状态)。
{
  const { lines } = runFsInfo({
    rates: { received: 120, decoded: 120, drawn: 60, raf: 60, drawMs: 9.1 },
  });
  assert.equal(lines[1], '绘 60 fps · rAF 60 · 绘耗 9.1ms');
}

// 3. MSE 老路径没有 rAF/绘耗 探针: 第二行只留绘, 不出现 "rAF —"。
{
  const { lines, api } = runFsInfo({
    rates: { received: 60, decoded: null, drawn: 60, raf: null, drawMs: null },
  });
  assert.equal(lines.length, 3);
  assert.equal(lines[1], '绘 60 fps');
  assert.equal(api.rateDraw(), '绘 60 fps');
}

// 4. 断开时不出绘制行(否则会留一行 0fps 误导)。
{
  const { lines, api } = runFsInfo({ rates: null, connected: false });
  // 断开时第一行仍保留编码/档位(重连前还看得见上次用的档位), 但**不能有绘制行**。
  assert.equal(lines.length, 2, `断开时不应有绘制行, 实际: ${JSON.stringify(lines)}`);
  for (const line of lines) assert.doesNotMatch(line, /绘|rAF/);
  assert.equal(api.rateDraw(), '');
}

console.log('PASS 全屏信息区三行排版(第二行 = 绘/rAF/绘耗)');
