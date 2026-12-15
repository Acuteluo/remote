// 回归: 缩放/平移后, 客户端画的光标必须按新矩形重算位置。
//
// 以前的 bug: zApply() 只调用了 applyCursorSize() —— 光标大小会变, 但位置不动,
// 而 #screen 的矩形已经变了, 于是光标停在缩放前的像素位置, 看着就是"指针跑偏"。
// 更隐蔽的是 canvasRect() 有 400ms 缓存, 缩放后不失效, 于是 virtToNorm() 用旧矩形
// 换算触控坐标, 缩放后头 400ms 的点击也会落错地方。
//
// 这里把 vnc.js 里真实的 canvasRect/placeCursor/applyCursorSize/zApply 抽出来跑,
// 不依赖浏览器: 只模拟「#screen 的 getBoundingClientRect 会随 transform 变」。
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const vncPath = process.env.CURSOR_TEST_VNC || path.join(__dirname, '../static/vnc.js');
const vncSrc = fs.readFileSync(vncPath, 'utf8');
const streamSrc = fs.readFileSync(path.join(__dirname, '../static/stream.js'), 'utf8');

// 抽取一个完整的 function 声明(含签名), 按花括号配对收尾
function fn(src, name) {
  const start = src.indexOf(`function ${name}(`);
  assert(start >= 0, `source marker missing: function ${name}`);
  const open = src.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`unterminated body: ${name}`);
}

const pieces = [
  // 只取 computeContainRect(纯数学, 决定"画面在容器里的实际矩形")
  (() => {
    const s = streamSrc.indexOf('export function computeContainRect');
    assert(s >= 0, 'computeContainRect missing');
    const open = streamSrc.indexOf('{', s);
    let depth = 1;
    for (let i = open + 1; i < streamSrc.length; i++) {
      if (streamSrc[i] === '{') depth++;
      else if (streamSrc[i] === '}' && --depth === 0) {
        return streamSrc.slice(s, i + 1).replace('export function', 'function');
      }
    }
    throw new Error('computeContainRect unterminated');
  })(),
  'function invalidateRect() { cRect = null; }',
  fn(vncSrc, 'canvasRect'),
  fn(vncSrc, 'placeCursor'),
  fn(vncSrc, 'applyCursorSize'),
  fn(vncSrc, 'virtRescale'),
  fn(vncSrc, 'syncViewport'),
  fn(vncSrc, 'zApply'),
];

// ---- 模拟环境 ----
// box: #screen 的 getBoundingClientRect 结果(缩放会改变它), 由场景切换
let box = { left: 0, top: 0, right: 400, bottom: 300, width: 400, height: 300 };
const cssVars = {};
const screenEl = { style: {}, offsetWidth: 400, offsetHeight: 300 };
const ctxSrc = `
  // 这些必须是 var: let/const 在 vm 里只是词法绑定, 不会挂到 context 对象上,
  // 测试就没法从外面读写它们了。
  var cRect = null, cRectAt = -1e9;
  var streamMode = true;
  var streamCli = { getMediaRect: () => computeContainRect(box, 2880, 1920) };
  var streamMeta = { w: 2880, h: 1920, srcW: 2880, srcH: 1920 };
  var S = { cursorSize: 2 };
  var CURSOR_SIZES = [[16, 22], [24, 32], [32, 43], [44, 59], [60, 80]];
  var virt = { x: 0, y: 0, ok: true, nx: null, ny: null };
  var remotePtr = null;
  var lastVirtInputAt = 0;
  var padCursor = { style: { display: 'none' } };
  var streamCursor = {
    style: {
      display: 'none',
      setProperty(k, v) { cssVars[k] = v; },
    },
  };
  var zScale = 1, zTx = 0, zTy = 0;
  var cursorPxKey = '', cursorIdxKey = -1;
  var canvasEl = () => null;
  var document = { querySelectorAll: () => [] };
  var $ = (id) => (id === 'screen' ? screenEl : null);
`;

const c = { isFinite, box, cssVars, screenEl, Math, Number, String, performance };
vm.createContext(c);
vm.runInContext(ctxSrc, c);
vm.runInContext(pieces.join('\n'), c);

function cursorPos() {
  const m = /translate3d\(([-\d.]+)px, ([-\d.]+)px/.exec(c.streamCursor.style.transform || '');
  assert(m, `光标还没被摆放过: ${c.streamCursor.style.transform}`);
  return { x: Number(m[1]), y: Number(m[2]) };
}

// 期望值一律从"源画面归一化坐标 x 当前实际矩形"独立算一遍, 不复用被测公式。
function expectPoint(b, nx, ny) {
  const r = c.computeContainRect(b, 2880, 1920);
  return { x: r.left + nx * r.width, y: r.top + ny * r.height };
}

function near(actual, want, msg) {
  assert(Math.abs(actual - want) < 0.01, `${msg}: 实际 ${actual}, 期望 ${want}`);
}

// ---- 1) 基准: 未缩放, 远端指针在源画面 (0.25, 0.25) ----
c.remotePtr = { x: 0.25, y: 0.25 };
c.lastVirtInputAt = 0;                    // 早已超过 400ms -> 用服务端真实指针
c.invalidateRect();
c.placeCursor();
const p1 = cursorPos();
const want1 = expectPoint(box, 0.25, 0.25);
near(p1.x, want1.x, '未缩放 光标 x');
near(p1.y, want1.y, '未缩放 光标 y');
assert(c.canvasRect().width === 400, '未缩放 矩形宽应为 400');

// ---- 2) 2 倍缩放(绕中心) : 只调 zApply, 不加任何指针事件 ----
// 视觉矩形会变成 800x600 且以原中心(200,150)为中心
c.box.left = -200; c.box.top = -150;
c.box.right = 600; c.box.bottom = 450;
c.box.width = 800; c.box.height = 600;
c.zScale = 2;
c.zApply();

const p2 = cursorPos();
const want2 = expectPoint(c.box, 0.25, 0.25);
// 关键断言: 缩放后光标必须自己动, 且落在"同一个源画面点"上
assert(p2.x !== p1.x || p2.y !== p1.y,
  'BUG: 缩放后光标位置没变 —— zApply 必须重算光标(以前只改了大小)');
near(p2.x, want2.x, '2x 缩放 光标 x');
near(p2.y, want2.y, '2x 缩放 光标 y');

// 缓存必须失效, 否则触控输入头 400ms 用旧矩形换算
assert(c.canvasRect().width === 800,
  `BUG: 矩形缓存没失效(仍是 ${c.canvasRect().width}), 缩放后头 400ms 点击会落错位置`);

// 光标大小也要按新比例放大: 32 * (800/2880) = 8.9px
assert(c.cssVars['--cw'] === '8.9px', `2x 缩放 光标宽应为 8.9px, 实际 ${c.cssVars['--cw']}`);

// ---- 3) 平移(同缩放, 只改 translate): 光标要跟着画面一起移 ----
c.box.left = -100; c.box.top = -50;
c.box.right = 700; c.box.bottom = 550;
c.zTx = 100; c.zTy = 100;
c.zApply();
const p3 = cursorPos();
const want3 = expectPoint(c.box, 0.25, 0.25);
near(p3.x, want3.x, '平移后 光标 x');
near(p3.y, want3.y, '平移后 光标 y');
near(p3.x - p2.x, 100, '平移 100px, 光标也应平移 100px');

// ---- 4) 复位: 退出缩放, 光标回到未缩放时的位置 ----
c.box.left = 0; c.box.top = 0;
c.box.right = 400; c.box.bottom = 300;
c.box.width = 400; c.box.height = 300;
c.zScale = 1; c.zTx = 0; c.zTy = 0;
c.zApply();
const p4 = cursorPos();
near(p4.x, want1.x, '复位 光标 x');
near(p4.y, want1.y, '复位 光标 y');

// ---- 5) 非原画档位: 分母必须是"源屏幕宽度", 否则光标相对桌面会偏大 ----
// 极速60: 2880 的桌面压到 1920 再编码; 真实光标在桌面上占的比例不应随档位变。
c.streamMeta.w = 1920;
c.invalidateRect();
c.applyCursorSize();
// 32 * (400/2880) = 4.4px; 若错用编码宽 1920 会得到 6.7px(偏大 1.5 倍)
assert(c.cssVars['--cw'] === '4.4px',
  `非原画档位 光标宽应为 4.4px(按源屏幕 2880 算), 实际 ${c.cssVars['--cw']}`);

// ---- 6) 关闭「绘制鼠标」开关后应隐藏光标, 重新打开后恢复显示 ----
c.S.drawCursor = false;
c.placeCursor();
assert.strictEqual(c.streamCursor.style.display, 'none', '关闭绘制鼠标后 streamCursor 应隐藏');
assert.strictEqual(c.padCursor.style.display, 'none', '关闭绘制鼠标后 padCursor 应隐藏');
c.S.drawCursor = true;
c.placeCursor();
assert.strictEqual(c.streamCursor.style.display, 'block', '重新开启绘制鼠标后 streamCursor 应恢复显示');

console.log('光标位置随缩放/平移重算: PASS');
console.log('PASS: cursor_zoom_check');
