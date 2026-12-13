// 回归: 默认档位必须按"屏幕物理像素"选, 否则手机上会把 2880 的桌面缩到 1200 物理像素,
// 浏览器做一次双线性缩小 -> 细笔画被平均掉, 字"莫名很糊"。
//
// 规则: 在"缩小比例 <= 1.7 倍"的档位里, 选每像素比特最高的那档
// (实测 2880x1920 源: 极速60 0.095 > 原画60 0.072 > 移动60 0.049 > 原画120 0.048),
// 同时受链路码率上限约束(弱网别自动跳到高码率档)。
// 整屏档(原画/原画120)没有 max_w, 不参与自动选择 —— 大屏需要就手选。
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function fn(name) {
  const start = src.indexOf(`function ${name}(`);
  assert(start >= 0, `missing ${name}`);
  const open = src.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`unterminated ${name}`);
}

// 与服务端 PRESETS 对齐的档位表(只取其结构: fps/scale/max_w/kbps)
const PRESETS = {
  eco: { fps: 20, scale: 0.5, max_w: 720, kbps: 250 },
  cellular: { fps: 24, scale: 0.5, max_w: 1152, kbps: 900 },
  lite60: { fps: 60, scale: 0.75, max_w: 960, kbps: 2400 },
  mobile60: { fps: 60, scale: 0.75, max_w: 1600, kbps: 5000 },
  ultra: { fps: 60, scale: 0.75, max_w: 1920, kbps: 14000 },
  ultra90: { fps: 90, scale: 0.75, max_w: 1920, kbps: 16000 },
  native: { fps: 60, scale: 1, kbps: 24000 },
  native120: { fps: 120, scale: 1, kbps: 32000 },
};

function pick(cssW, dpr, link = 'direct') {
  const ctx = {
    window: { innerWidth: cssW, devicePixelRatio: dpr },
    document: { documentElement: { clientWidth: cssW } },
    PATH_PRESET: { direct: 'native120', local: 'native120', 'peer-relay': 'mobile60', derp: 'cellular' },
    Math, Object,
  };
  vm.createContext(ctx);
  vm.runInContext(fn('pickPresetForScreen'), ctx);
  return ctx.pickPresetForScreen(PRESETS, link);
}

// 1) 手机竖屏 390 CSS px × 3 DPR = 1170 物理像素 -> 1920 宽(缩小 1.64 倍)可接受, 且 bpp 最高
assert.equal(pick(390, 3), 'ultra', `手机竖屏应选极速60, 实际 ${pick(390, 3)}`);
// 2) 小屏 360×2 = 720 -> 预算 1224, 只能到 960/1152 档; lite60 的 bpp 更高
assert.equal(pick(360, 2), 'lite60', `小屏应选省流60, 实际 ${pick(360, 2)}`);
// 3) 桌面 1920×1 = 1920 -> 极速60 正好 1:1, 不缩小
assert.equal(pick(1920, 1), 'ultra', `桌面应选极速60, 实际 ${pick(1920, 1)}`);
// 4) 弱网(DERP)要受码率上限约束, 不能自动跳到 14M
assert.equal(pick(390, 3, 'derp'), 'lite60', `DERP 应压低码率, 实际 ${pick(390, 3, 'derp')}`);
// 5) 中继(默认移动60 = 5M, 上限 10M): 极速60(14M) 被排除
assert.equal(pick(390, 3, 'peer-relay'), 'lite60', `中继应压在 10M 内, 实际 ${pick(390, 3, 'peer-relay')}`);
// 6) 超大屏(4K 物理)也只到 ultra —— 整屏档不自动选, 要手选
assert.equal(pick(3840, 1), 'ultra', `4K 屏自动选择仍是极速60(整屏档要手选), 实际 ${pick(3840, 1)}`);
// 7) 永远不能选出 120fps 档: 同码率下它每帧比特最少, 文字更软
for (const w of [360, 390, 768, 1280, 1920, 3840]) {
  for (const link of ['direct', 'peer-relay', 'derp']) {
    const got = pick(w, 2, link);
    assert.notEqual(got, 'native120', `不该自动选原画120 (w=${w} link=${link})`);
    assert.notEqual(got, 'ultra90', `不该自动选极速90 (w=${w} link=${link})`);
  }
}
// 8) 缺表/缺屏幕信息时返回 null(调用方会退回链路默认档)
assert.equal(pick(0, 3), null);
console.log('PASS: display_preset_check');
