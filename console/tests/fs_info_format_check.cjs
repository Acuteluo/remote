// 全屏信息区的排版契约(用户 2026-12-14 要求):
//   ① 编码/档位 + 收/解        ② 绘/rAF/绘耗 + 全屏/窗口(单独第二行)        ③ 帧龄/带宽/网络
// 第二行必须只放"手机这一端画得动吗"。注意 rAF **不是面板刷新率**:
// 实测面板恒定 120Hz 时, 全屏 rAF 120、窗口态静止只有 60(浏览器压帧), 所以第二行必须带状态,
// 否则两种状态的数字会被混着比较。这里把 vnc.js 里的几个纯函数抠出来跑, 不依赖浏览器。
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

// fs: true=全屏, false=窗口态, undefined=不提供(模拟没有 fsOn 的环境, 状态标签应自动省略)。
function runFsInfo(opts) {
  const {
    rates = null,
    connected = true,
    streamMode = true,
    meta = { preset: 'native', encoder: 'hevc_vaapi' },
    lastFps = 0, kbs = 3000, age = 30, ping = 12, rtt = 18, hint = '', fs: fsState,
  } = opts || {};
  const el = { textContent: '' };
  // 用参数把模块级变量喂进去, 再执行抠出来的函数。
  const factory = new Function(
    '__el', '__rates', '__connected', '__mode', '__meta',
    '__lastFps', '__kbs', '__age', '__ping', '__rtt', '__hint', '__fs',
    `
    let streamRates = __rates, connected = __connected, streamMode = __mode,
        streamMeta = __meta, lastFps = __lastFps, lastKbs = __kbs,
        curFrameAge = __age, pingEma = __ping, streamRtt = __rtt, tailnetHint = __hint;
    // 不传 __fs 时 fsOn 保持 undefined, 走 typeof 守卫(与浏览器里的降级路径一致)。
    var fsOn = (__fs === undefined) ? undefined : () => __fs;
    const $ = (id) => (id === 'vnc-fs-info' ? __el : null);
    const fmtLag = (ms) => (ms == null ? '--' : Math.round(ms) + 'ms');
    ${FN_SRC}
    return { renderFsInfo, rateDetails, rateDraw };
    `);
  const api = factory(el, rates, connected, streamMode, meta, lastFps, kbs, age, ping, rtt, hint, fsState);
  api.renderFsInfo();
  return { lines: el.textContent.split('\n'), api };
}

// 1. 没有 fsOn 的环境(老调用/离线): 三行, 第二行只有绘/rAF/绘耗, 不硬塞状态标签。
{
  const { lines, api } = runFsInfo({
    rates: { received: 120, decoded: 120, drawn: 85, raf: 90, drawMs: 11.4, kbps: 24000 },
  });
  assert.equal(lines.length, 3, `应为 3 行, 实际: ${JSON.stringify(lines)}`);
  assert.match(lines[0], /^H\.265硬编·原画60 · 收 120 · 解 120 fps$/,
    '编码器标签要照 encoder 走: hevc_vaapi 显示 H.265, 不能一律 H.264');
  assert.doesNotMatch(lines[0], /绘|rAF|绘耗/, '第一行不该再出现绘/rAF/绘耗');
  assert.equal(lines[1], '绘 85 fps · rAF 90 · 绘耗 11.4ms');
  assert.match(lines[2], /^画面 30ms 前 · /);
  // 单行版(设置面板/悬浮提示)仍然是完整的一句。
  assert.equal(api.rateDetails(), '收 120 · 解 120 fps · 绘 85 fps · rAF 90 · 绘耗 11.4ms');
}

// 2. 全屏实测: 收/解 119, 绘 113, rAF 120(已修掉 +1 偏差), 绘耗 0.3ms。
{
  const { lines } = runFsInfo({
    fs: true,
    rates: { received: 119, decoded: 119, drawn: 113, raf: 120, drawMs: 0.3, dropped: 6 },
  });
  assert.equal(lines[1], '绘 113 fps · rAF 120 · 绘耗 0.3ms · 全屏');
}

// 3. 窗口态静止: 面板同样 120Hz, 但浏览器把出帧压到 60 —— 标签要说明是"压帧",
//    不能让人以为面板降频了(2026-12-14 踩过这个坑)。
{
  const { lines } = runFsInfo({
    fs: false,
    rates: { received: 120, decoded: 120, drawn: 60, raf: 60, drawMs: 0.4 },
  });
  assert.equal(lines[1], '绘 60 fps · rAF 60 · 绘耗 0.4ms · 窗口·压帧');
}

// 4. 窗口态有交互时 rAF 会抬到 120: 只标"窗口", 不说压帧。
{
  const { lines } = runFsInfo({
    fs: false,
    rates: { received: 120, decoded: 120, drawn: 120, raf: 120, drawMs: 0.4 },
  });
  assert.equal(lines[1], '绘 120 fps · rAF 120 · 绘耗 0.4ms · 窗口');
}

// 5. 丢帧数只在真的丢了才出现(解释「绘 < 解」的差额)。
{
  const { api } = runFsInfo({
    fs: true,
    rates: { received: 120, decoded: 120, drawn: 113, raf: 120, drawMs: 0.3, dropped: 6.2 },
  });
  assert.match(api.rateDetails(), / · 丢 6$/);
  const clean = runFsInfo({
    fs: true,
    rates: { received: 120, decoded: 120, drawn: 119, raf: 120, drawMs: 0.3, dropped: 0.2 },
  });
  assert.doesNotMatch(clean.api.rateDetails(), /丢/);
}

// 6. MSE 老路径没有 rAF/绘耗 探针: 第二行只留绘, 不出现 "rAF —"。
{
  const { lines, api } = runFsInfo({
    rates: { received: 60, decoded: null, drawn: 60, raf: null, drawMs: null },
  });
  assert.equal(lines.length, 3);
  assert.equal(lines[1], '绘 60 fps');
  assert.equal(api.rateDraw(), '绘 60 fps');
}

// 7. 断开时不出绘制行(否则会留一行 0fps 误导)。
{
  const { lines, api } = runFsInfo({ rates: null, connected: false });
  // 断开时第一行仍保留编码/档位(重连前还看得见上次用的档位), 但**不能有绘制行**。
  assert.equal(lines.length, 2, `断开时不应有绘制行, 实际: ${JSON.stringify(lines)}`);
  for (const line of lines) assert.doesNotMatch(line, /绘|rAF/);
  assert.equal(api.rateDraw(), '');
}

console.log('PASS 全屏信息区三行排版(第二行 = 绘/rAF/绘耗 + 全屏/窗口, 丢帧可追溯)');
