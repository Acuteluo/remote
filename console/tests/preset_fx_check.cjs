// 回归: 画质档位的「稀有度」动效。
//
// 设计意图: 档位越高(码率越大)越炫, 像"模型思考强度"那样分级 —— 原画120 是最高级。
// 但这是**设置面板里的小按钮**, 不是画面: 必须守住下面几条, 否则会变成"好看但掉帧":
//   1. 动画只挂在选中(.on)的那一颗上(8 个同时转 = 白烧 GPU);
//   2. 必须有 prefers-reduced-motion 兜底(系统开了减弱动效就全静止);
//   3. 等级由位置推导(HTML 已按码率降序, 有 preset_ladder_check 守着), 不在两处手写;
//   4. 低档保持安静(tier 0/1 不转), 免得最弱档看起来最抢眼。
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');
const js = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

// 1) 每颗按钮的文字都要包在 .sp-label 里(文字渐变/扫光需要独立一层, 否则要动 background-clip
//    就会连按钮底色一起裁掉)
const btns = [...html.matchAll(/<button data-sp="([a-z0-9]+)"[^>]*>([\s\S]*?)<\/button>/g)];
assert.equal(btns.length, 8, `档位按钮应为 8 颗, 实际 ${btns.length}`);
for (const [, id, inner] of btns) {
  assert(/class="sp-label"/.test(inner), `${id} 的文字没有包 .sp-label`);
}

// 2) 描边流光用 mask 抠边框(而不是给按钮加 border), 且角度靠 @property 动
assert(/@property --sp-angle/.test(html), '缺少 @property --sp-angle 角度动画声明');
assert(/-webkit-mask-composite: xor/.test(html) && /mask-composite: exclude/.test(html),
  '描边流光必须用 mask-composite 抠成边框');
assert(/animation: sp-spin var\(--fx-spin/.test(html), '描边旋转动画没挂上');

// 3) **只有选中态才动** —— 这是性能底线
const spinRule = /#set-stream-preset button\.on::before[\s\S]{0,200}?animation: sp-spin/.exec(html);
assert(spinRule, 'sp-spin 必须只在 button.on::before 上');
assert(!/#set-stream-preset button::before[\s\S]{0,200}?animation: sp-spin/.test(html),
  '不能在未选中的按钮上跑旋转动画(8 颗一起转会掉帧)');

// 4) 分级: 7 级必须有最完整的一套(呼吸 + 星点 + 文字扫光), 低档要安静
for (const t of [0, 1, 2, 3, 4, 5, 6, 7]) {
  assert(new RegExp(`data-tier="${t}"\\]`).test(html), `缺少 tier ${t} 的配色规则`);
}
assert(/button\.on\[data-tier="7"\] \{ animation: sp-breathe/.test(html), '顶档缺呼吸外发光');
assert(/button\.on\[data-tier="7"\]::after/.test(html), '顶档缺星点层');
assert(/button\[data-tier="0"\]\.on::before[\s\S]{0,120}?animation: none/.test(html),
  '最低档不该转(越弱越安静)');

// 5) 减弱动效兜底
assert(/@media \(prefers-reduced-motion: reduce\)/.test(html), '缺少 prefers-reduced-motion 兜底');
assert(/prefers-reduced-motion: reduce\)[\s\S]{0,400}?animation: none !important/.test(html),
  '减弱动效时没有把动画关掉');

// 6) 等级由 JS 按位置推导, 不在 HTML 手写
// 只查 <button ...> 标签本身: CSS 里当然有 data-tier 选择器
const btnTags = [...html.matchAll(/<button[^>]*>/g)].map((m) => m[0]);
assert(btnTags.length >= 8, '按钮标签没解析到');
assert(!btnTags.some((t) => /data-tier=/.test(t)),
  '按钮上不该手写 data-tier(等级由 initPresetFx 按顺序推导)');
assert(/function initPresetFx\(\)/.test(js), '缺少 initPresetFx()');
assert(/b\.dataset\.tier = String\(Math\.max\(0, top - i\)\)/.test(js),
  '等级应 = 总数-1-下标(第一颗=最高级)');
assert(/^initPresetFx\(\);$/m.test(js), 'initPresetFx 没有被调用');

console.log('PASS: preset_fx_check (8 档 / 只动选中态 / 减弱动效兜底 / 等级自动推导)');
