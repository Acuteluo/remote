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
// 关键: 必须**保持码流宽高比**(否则画面会变形/被拉伸), 且不允许超过码流尺寸
assert(/const s = Math\.min\(1, \(rectW \* dpr\) \/ W, \(rectH \* dpr\) \/ H\)/.test(rb),
  'refit 必须按同一比例缩放(保持码流宽高比, 避免变形), 且不超过 1');
assert(/Math\.round\(W \* s\)/.test(rb) && /Math\.round\(H \* s\)/.test(rb),
  '背板宽高都要从同一个比例 s 算出来');
// 量不到尺寸时必须"什么都不做"(上一版兜底成 16px -> 画面糊成一团)
assert(/if \(!\(rectW > 32\) \|\| !\(rectH > 32\)\) return;/.test(rb),
  '量不到显示尺寸时必须直接返回, 不能兜底成极小背板');
assert(/if \(!\(W > 0\) \|\| !\(H > 0\)\) return;/.test(rb), '还没拿到码流尺寸时应直接返回');
assert(/this\.el\.width !== w/.test(rb) || /el\.width = w/.test(rb), 'refit 应只在尺寸变化时改画布');

// 2) 绘制: 高质量平滑 + 自己算留边(contain)
const paint = /_paintFit\(f\) \{([\s\S]*?)\n  \}/.exec(stream);
assert(paint, '缺 _paintFit()');
const pb = paint[1];
assert(/imageSmoothingQuality = 'high'/.test(pb), '按显示尺寸绘制必须用高质量平滑');
// 绘制: 直接铺满背板(比例已一致, 留边交给 CSS 的 object-fit: contain)
assert(/drawImage\(f, 0, 0, cv\.width, cv\.height\)/.test(pb), '应按背板尺寸铺满绘制');
assert(/imageSmoothingQuality = 'high'/.test(pb), '必须用高质量平滑');
// 兜底: 量不到尺寸时退回"画布=码流尺寸", 宁可高分辨率也不糊
assert(/cv\.width = f\.displayWidth; cv\.height = f\.displayHeight;/.test(pb),
  '量不到尺寸时应退回码流尺寸(而不是画小)');

// 3) 关掉时行为不变(画布=码流尺寸, 直接 drawImage)
assert(/if \(this\.fitToScreen\) \{\s*this\._paintFit\(f\);/.test(stream), 'fitToScreen 分支没接上');
assert(/this\.ctx\.drawImage\(f, 0, 0\);/.test(stream), '老路径(画布=码流尺寸)必须保留');

// 4) 重算时机: 首帧到达 + 视口/缩放变化
assert(/cli\.refit\?\.\(\)/.test(vnc), '首帧到达(知道码流尺寸)后应 refit');
assert(/streamCli\?\.refit\?\.\(\)/.test(vnc), '视口/缩放变化后应 refit');
// 缩放过程中不能每帧改画布(会连续清空 -> 闪), 必须防抖
assert(/function scheduleRefit\(\)/.test(vnc) && /clearTimeout\(refitTimer\)/.test(vnc),
  '缺 scheduleRefit 防抖');
assert(/\}, 150\);/.test(vnc), 'refit 防抖应在手势停下后再算');
assert(!/requestAnimationFrame\(\(\) => \{ refitRaf/.test(vnc), '不应在每帧 rAF 里改画布尺寸');

// 5) 默认关 + URL 覆盖 + 设置项
assert(/fitDraw: false/.test(vnc), '默认应关闭(未经真机确认前不动老路径)');
assert(/FIT_PARAM === '1' \? true : \(FIT_PARAM === '0' \? false : null\)/.test(vnc),
  'URL 开关应支持 ?fit=1 与 ?fit=0');
assert(/id="set-fitdraw"/.test(html), '设置面板缺开关');
assert(/S\.fitDraw = !!e\.target\.checked/.test(vnc), '设置项没绑定');

console.log('PASS: fit_draw_check (按显示尺寸重画/高质量平滑/clamp/默认关+可一键对比)');
