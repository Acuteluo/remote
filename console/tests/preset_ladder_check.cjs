// 回归: 停帧/积压时的降档目标。
//
// 以前的实现(`retryPreset='eco'; return '极弱20'`)无视当前档位, 一次拥塞就从
// 原画120(32M)掉到极弱20(250k) —— 130 倍的落差, 画面直接糊掉。
// 现在按界面上的码率阶梯退: 高刷档先回同族 60fps, 高清档一步落到移动60,
// 其余往下一级。阶梯顺序取自界面按钮(按码率从高到低), 不另存一份名单。
const fs = require('fs');
const vm = require('vm');
const assert = require('assert');
const path = require('path');

const src = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

function fnBody(name) {
  const start = src.indexOf(`function ${name}(`);
  assert(start >= 0, `missing function ${name}`);
  const open = src.indexOf('{', start);
  let depth = 1;
  for (let i = open + 1; i < src.length; i++) {
    if (src[i] === '{') depth++;
    else if (src[i] === '}' && --depth === 0) return src.slice(start, i + 1);
  }
  throw new Error(`unterminated ${name}`);
}

// 按真实界面顺序(码率从高到低), 高刷档带 data-hi
const PRESETS = [
  ['native120', '原画120 · 32M · 2880×1920', true],
  ['native', '原画60 · 24M · 2880×1920', false],
  ['ultra90', '极速90 · 16M · 1920×1280', true],
  ['ultra', '极速60 · 14M · 1920×1280', false],
  ['mobile60', '移动60 · 7M · 1920×1280', false],
  ['lite60', '省流60 · 2.4M · 960×640', false],
  ['cellular', '省流24 · 900k · 1152×768', false],
  ['eco', '极弱20 · 250k · 720×480', false],
];
const buttons = PRESETS.map(([sp, text, hi]) => ({
  dataset: { sp },
  textContent: text,
  hasAttribute: (n) => n === 'data-hi' && hi,
}));

const ctx = {
  document: { querySelectorAll: () => buttons },
  S: { streamPreset: 'native120' },
  retryPreset: '',
  HI_FALLBACK: { native120: 'native', ultra90: 'ultra' },
};
vm.createContext(ctx);
vm.runInContext(fnBody('lowerStreamPreset'), ctx);

function step(from, expectNext, expectLabel) {
  ctx.retryPreset = '';
  ctx.S.streamPreset = from;
  const label = ctx.lowerStreamPreset();
  assert.equal(ctx.retryPreset, expectNext,
    `从 ${from} 降档应到 ${expectNext}, 实际 ${ctx.retryPreset}`);
  assert.ok(label.includes(expectLabel),
    `从 ${from} 降档提示文案应是「${expectLabel}」, 实际「${label}」`);
  return label;
}

// 高清档(含高刷档): 一步落到移动档, 不做"32M -> 24M -> 16M -> 14M"这种磨蹭
step('native120', 'mobile60', '移动60');
step('ultra90', 'mobile60', '移动60');
step('native', 'mobile60', '移动60');
step('ultra', 'mobile60', '移动60');
// 中低档: 逐级往下
step('mobile60', 'lite60', '省流60');
step('lite60', 'cellular', '省流24');
step('cellular', 'eco', '极弱20');
// 已经在最低档: 停在原地, 不能再往下崩
step('eco', 'eco', '极弱20');
// 未知档位(旧版本存下来的): 落到移动档兜底
step('mid60', 'mobile60', '移动60');

// 已经是"重试档"时, 继续降档要基于重试档, 而不是用户手选的档
ctx.retryPreset = 'mobile60';
ctx.S.streamPreset = 'native120';
ctx.lowerStreamPreset();
assert.equal(ctx.retryPreset, 'lite60', '连续降档应从当前重试档继续往下, 实际 ' + ctx.retryPreset);

console.log('PASS: preset_ladder_check');
