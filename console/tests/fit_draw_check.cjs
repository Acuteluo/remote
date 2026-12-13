// 回归: "按屏幕尺寸绘制"(fitToScreen) 这条渲染路径。
//
// 为什么要有它: 客户端原本把画布固定成码流尺寸(2880x1920), 再让浏览器 CSS 缩到手机屏幕。
// 浏览器对大画布的缩放质量一般(双线性), 细笔画被平均掉 —— 这就是"缩到最小发糊"的最后一段。
// 打开 fitToScreen 后: 背板 = 画布**实际占的设备像素**(含 DPR 与 #screen 的缩放, 上限是
// 码流尺寸), 由我们用 imageSmoothingQuality='high' 做那一次缩小, 并且自己算 contain 留边。
//
// 守住:
//   1. 背板尺寸来自 getBoundingClientRect()×DPR, 且必须 clamp 到码流尺寸(否则白烧内存/带宽);
//   2. 必须用高质量平滑, 并且自己处理留边(否则会变形);
//   3. 缩放/旋转/首帧到达时要重算背板(refit), 否则窗口一变就错位;
//   4. 默认关闭, 但支持 ?fit=1 / ?fit=0 一键覆盖(方便用户 A/B);
//   5. 关掉时必须保持原来的行为(画布 = 码流尺寸), 不能把老路径弄坏。
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const stream = fs.readFileSync(path.join(__dirname, '../static/stream.js'), 'utf8');
const vnc = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');
const html = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');

// 1) 背板计算: 设备像素 + clamp 到码流尺寸
const refit = /refit\(\) \{([\s\S]*?)\n  \}/.exec(stream);
assert(refit, '缺 refit()');
const rb = refit[1];
assert(/getBoundingClientRect\(\)/.test(rb), 'refit 应取画布实际占位(getBoundingClientRect)');
assert(/devicePixelRatio/.test(rb), 'refit 必须乘 DPR(否则高 DPR 手机等于没高清)');
assert(/Math\.min\(W, w\)/.test(rb) && /Math\.min\(H, h\)/.test(rb),
  'refit 必须把背板 clamp 到码流尺寸(否则无谓放大)');
assert(/this\.el\.width !== w/.test(rb) || /el\.width = w/.test(rb), 'refit 应只在尺寸变化时改画布');

// 2) 绘制: 高质量平滑 + 自己算留边(contain)
const paint = /_paintFit\(f\) \{([\s\S]*?)\n  \}/.exec(stream);
assert(paint, '缺 _paintFit()');
const pb = paint[1];
assert(/imageSmoothingQuality = 'high'/.test(pb), '按显示尺寸绘制必须用高质量平滑');
assert(/Math\.min\(cv\.width \/ W, cv\.height \/ H\)/.test(pb), '必须自己算 contain 缩放比');
assert(/fillRect/.test(pb), '留边要填黑, 否则看不清边界');
assert(/drawImage\(f, x, y, w, h\)/.test(pb), '应按留边后的矩形绘制');

// 3) 关掉时行为不变(画布=码流尺寸, 直接 drawImage)
assert(/if \(this\.fitToScreen\) \{\s*this\._paintFit\(f\);/.test(stream), 'fitToScreen 分支没接上');
assert(/this\.ctx\.drawImage\(f, 0, 0\);/.test(stream), '老路径(画布=码流尺寸)必须保留');

// 4) 重算时机: 首帧到达 + 视口/缩放变化
assert(/cli\.refit\?\.\(\)/.test(vnc), '首帧到达(知道码流尺寸)后应 refit');
assert(/streamCli\?\.refit\?\.\(\)/.test(vnc), '视口/缩放变化后应 refit');
assert(/let refitRaf = 0;/.test(vnc) && /cancelAnimationFrame\(refitRaf\)/.test(vnc),
  'refit 应合并到一帧里做(别在缩放过程中每帧都算布局)');

// 5) 默认关 + URL 覆盖 + 设置项
assert(/fitDraw: false/.test(vnc), '默认应关闭(未经真机确认前不动老路径)');
assert(/FIT_PARAM === '1' \? true : \(FIT_PARAM === '0' \? false : null\)/.test(vnc),
  'URL 开关应支持 ?fit=1 与 ?fit=0');
assert(/id="set-fitdraw"/.test(html), '设置面板缺开关');
assert(/S\.fitDraw = !!e\.target\.checked/.test(vnc), '设置项没绑定');

console.log('PASS: fit_draw_check (按显示尺寸重画/高质量平滑/clamp/默认关+可一键对比)');
