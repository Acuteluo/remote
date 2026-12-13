// 回归: 画质档位的「稀有度」动效。
//
// 设计意图: 档位越高(码率越大)越炫, **顶档是全彩彩虹**; 所有档位都有动画(未选中也有很淡
// 的彩色描边在慢转), 选中态才变亮变快。像"模型思考强度"那种分级。
//
// 必须守住(都是踩过的坑):
//   1. 只有选中态跑"满速"动画; 未选中只允许很淡的慢转(8 颗一起全速转会白烧 GPU);
//   2. 必须 prefers-reduced-motion 兜底;
//   3. 不许用 filter —— 大图层滤镜会让手机合成器走软件路径掉帧(之前锐化滤镜就是这么翻车的),
//      所以彩色一律用 hsl(calc(var(--sp-hue) * 1deg + Ndeg)) 算出来;
//   4. 等级由位置推导(HTML 已按码率降序, 有 preset_ladder_check 守着), 不在两处手写;
//   5. 顶档必须是真彩色(彩虹描边 + 彩虹文字), 不能只是"更亮"。
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');
const js = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

// 只取动效那一段, 避免误判页面其它地方的 filter/background
const fxStart = html.indexOf('画质档位「稀有度」动效');
const fxEnd = html.indexOf('prefers-reduced-motion: reduce');
assert(fxStart > 0 && fxEnd > fxStart, '找不到动效块');
const fx = html.slice(fxStart, fxEnd);

// 1) 每颗按钮的文字都包 .sp-label(文字渐变/扫光需要独立一层)
const btns = [...html.matchAll(/<button data-sp="([a-z0-9]+)"[^>]*>([\s\S]*?)<\/button>/g)];
assert.equal(btns.length, 8, `档位按钮应为 8 颗, 实际 ${btns.length}`);
for (const [, id, inner] of btns) {
  assert(/class="sp-label"/.test(inner), `${id} 的文字没有包 .sp-label`);
}

// 2) 描边流光: mask 抠边框 + 两个可动画的自定义属性
assert(/@property --sp-angle/.test(fx), '缺少 @property --sp-angle');
assert(/@property --sp-hue/.test(fx), '缺少 @property --sp-hue(彩虹需要它)');
assert(/-webkit-mask-composite: xor/.test(fx) && /mask-composite: exclude/.test(fx),
  '描边必须用 mask-composite 抠成边框');
assert(/@keyframes sp-spin/.test(fx) && /@keyframes sp-hue/.test(fx), '缺旋转/色相关键帧');

// 3) 性能底线: 不许用 filter; 满速动画只在 .on 上; 未选中只有很淡的慢转
assert(!/filter:/.test(fx), '动效里不许用 filter(会让手机合成器掉帧, 改成 hsl 算色)');
assert(/button\.on::before[\s\S]{0,160}?animation: sp-spin var\(--fx-spin/.test(fx),
  '满速旋转必须挂在 .on::before 上');
assert(/button::before[\s\S]{0,800}?opacity: var\(--fx-amb/.test(fx),
  '未选中态的描边应该是 --fx-amb 控制的"很淡"');
assert(/button:not\(\.on\):hover::before \{ opacity: \.55/.test(fx), 'hover 应该让描边变亮');

// 4) 全部 8 档都有动画参数(--fx-amb / --fx-amb-spin), 且越高越快
const amb = [];
for (let t = 0; t <= 7; t++) {
  const rule = new RegExp(`button\\[data-tier="${t}"\\] \\{([^}]*)\\}`).exec(fx);
  assert(rule, `缺少 tier ${t} 的规则`);
  const body = rule[1];
  assert(/--fx-amb: \./.test(body), `tier ${t} 缺 --fx-amb(未选中也要有动画)`);
  assert(/--fx-amb-spin: \d+s/.test(body), `tier ${t} 缺 --fx-amb-spin`);
  amb.push(Number(/--fx-amb-spin: (\d+)s/.exec(body)[1]));
}
for (let i = 1; i < amb.length; i++) {
  assert(amb[i] < amb[i - 1],
    `档位越高环境动效应越快: tier ${i} (${amb[i]}s) 应快于 tier ${i - 1} (${amb[i - 1]}s)`);
}

// 5) 顶档必须是真彩色: 彩虹描边 + **彩虹字**(颜色做在字上, 不是字后面铺一层)
const t7border = /button\[data-tier="7"\]::before \{([\s\S]*?)\n  \}\n/.exec(fx);
assert(t7border, '缺顶档描边规则');
assert(/hsl\(calc\(var\(--sp-hue\) \* 1deg \+ 0deg\)/.test(t7border[1]),
  '顶档描边应为彩虹(hsl + --sp-hue)');
assert(/sp-hue/.test(t7border[1]), '顶档描边要同时转色相');
const t7label = /button\.on\[data-tier="7"\] \.sp-label \{([\s\S]*?)\n  \}\n/.exec(fx);
assert(t7label, '缺顶档文字规则');
const lab = t7label[1];
// 必须真的"把颜色做到字上", 而不是给文字加一层彩色背景
assert(/-webkit-background-clip: text/.test(lab) && /background-clip: text/.test(lab),
  '彩虹字必须用 background-clip: text(颜色做在字形上)');
assert(/color: transparent/.test(lab), '彩虹字需要 color: transparent 才能露出渐变');
// 七段色环: 至少 7 个 hsl 停靠点, 且色相覆盖整圈
const hues = [...lab.matchAll(/hsl\((\d+) 9[0-9]% /g)].map((m) => Number(m[1]));
assert(hues.length >= 7, `顶档彩虹至少 7 段, 实际 ${hues.length}`);
assert(Math.max(...hues) - Math.min(...hues) >= 300, `色相跨度要覆盖整圈, 实际 ${hues}`);
// 流动: 位移循环(参考 rainbow-text 的做法)
assert(/background-size: 200% auto/.test(lab), '彩虹字要 background-size: 200% auto 才能流动');
assert(/animation: sp-rainbow/.test(lab), '缺彩虹流动动画');
assert(/@keyframes sp-rainbow \{ to \{ background-position: 200% 0; \} \}/.test(fx),
  'sp-rainbow 关键帧应为 background-position 位移');
// 霓虹描边随色相走(看起来是"彩色的光")
assert(/text-shadow: 0 0 10px hsla\(calc\(var\(--sp-hue\)/.test(lab),
  '顶档文字应有随色相变化的霓虹光');

// 5b) 字后面不许铺彩色层(用户明确说"不是加字体背景")
assert(!/::after/.test(fx), '动效里不该再有 ::after 极光层(那是"字体背景", 不是彩虹字)');
assert(!/sp-drift|sp-sweep/.test(fx), '旧的扫光/极光关键帧应已删除');

// 6) 中高档要有增强(呼吸外发光), 且是"光"不是"底"
assert(/sp-breathe/.test(fx) && /@keyframes sp-breathe/.test(fx), '缺呼吸外发光');
assert(/--fx-glow-a/.test(fx), '呼吸发光缺少光晕色变量');

// 7) 减弱动效兜底
assert(/@media \(prefers-reduced-motion: reduce\)/.test(html), '缺少 prefers-reduced-motion 兜底');
assert(/prefers-reduced-motion: reduce\)[\s\S]{0,600}?animation: none !important/.test(html),
  '减弱动效时没有把动画关掉');

// 8) 等级由 JS 按位置推导, 不在 HTML 手写
const btnTags = [...html.matchAll(/<button[^>]*>/g)].map((m) => m[0]);
assert(!btnTags.some((t) => /data-tier=/.test(t)),
  '按钮上不该手写 data-tier(等级由 initPresetFx 按顺序推导)');
assert(/b\.dataset\.tier = String\(Math\.max\(0, top - i\)\)/.test(js), '等级推导逻辑不对');
assert(/^initPresetFx\(\);$/m.test(js), 'initPresetFx 没有被调用');

// 9) 已删除的"显示阶段锐化"不许回来(默认关的死功能, 而且会掉帧)
assert(!/meow-usm/.test(html) && !/feConvolveMatrix/.test(html), '锐化滤镜应已删除');
assert(!/sharpen/.test(js), 'JS 里不该残留 sharpen 设置');

console.log('PASS: preset_fx_check (8 档全有动画 / 顶档彩虹 / 无 filter / 减弱动效兜底)');
