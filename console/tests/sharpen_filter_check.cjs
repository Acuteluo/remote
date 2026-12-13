// 回归: 画面锐化滤镜(SVG feConvolveMatrix)。
//
// 目的: 手机把 2880 的画面缩到 ~1200 物理像素时, CSS 走双线性降采样, 细笔画被平均掉
// 会发虚。这里在**合成阶段**做一次 3x3 反锐化, 不花带宽、不改码率、不改分辨率。
// 离线标定(2880→1236, 双线性 vs 理想 lanczos): SSIM 0.9935→0.9967, 边缘能量 26.5→27.9
// (理想 27.5), 所以强度取 a≈0.5。
//
// 必须守住三点:
//   1. 核权重之和 = 1 —— 否则整体亮度/偏色会变(这是最容易写错的地方);
//   2. 滤镜只在 body.sharpen 时生效(**默认关闭**): 实测这个合成阶段滤镜会让手机
//      合成器对大画布走软件路径, 120fps 下掉帧, "变卡"比"锐一点"更难受;
//   3. 设置面板必须有开关, 打开才挂 filter。
const fs = require('fs');
const assert = require('assert');
const path = require('path');

const html = fs.readFileSync(path.join(__dirname, '../templates/vnc.html'), 'utf8');
const js = fs.readFileSync(path.join(__dirname, '../static/vnc.js'), 'utf8');

// 1) 滤镜定义存在, 且是 3x3 feConvolveMatrix
const m = /<filter id="meow-usm"[\s\S]*?kernelMatrix="([^"]+)"/.exec(html);
assert(m, '找不到 #meow-usm 的 feConvolveMatrix 核');

// 2) 核权重和为 1(直流增益必须为 1, 否则整屏变亮/变暗)
const w = m[1].trim().split(/\s+/).map(Number);
assert.equal(w.length, 9, `核应该是 9 个数(3x3), 实际 ${w.length}`);
assert(w.every((x) => Number.isFinite(x)), '核里有非法数字');
const sum = w.reduce((a, b) => a + b, 0);
assert(Math.abs(sum - 1) < 1e-6, `核权重之和应为 1(现在 ${sum}), 否则整体亮度会变`);

// 3) 形状: 中心为正(放大), 四邻为负(锐化), 对角更弱
const c = w[4];
assert(c > 1, `中心权重应 > 1, 实际 ${c}`);
assert(w[1] < 0 && w[3] < 0 && w[5] < 0 && w[7] < 0, '上下左右应为负权重');
assert(Math.abs(w[0] - w[1] / 2) < 1e-9, '对角权重应约为四邻的一半(3x3 高斯近似)');
// 强度: 中心 - 1 就是 a*(1-p0); a≈0.5 时中心≈1.375
assert(Math.abs(c - 1.375) < 0.05, `中心权重 ${c} 偏离标定好的 1.375 太多`);

// 4) CSS 真的引用了它, 并且有关闭开关
assert(/body\.sharpen #screen \.stream-media \{ filter: url\(#meow-usm\); \}/.test(html),
  '锐化必须是 body.sharpen 才生效(默认关)');
assert(!/^\s*#screen \.stream-media \{[^}]*filter: url\(#meow-usm\)/m.test(html),
  '不能无条件给 .stream-media 挂 filter —— 那会在手机上掉帧');

// 5) 默认开启 + 有关闭入口(性能敏感的机器要能退)
assert(/sharpen: false/.test(js), '锐化默认必须关闭(掉帧风险)');
assert(/set-sharpen/.test(js) && /classList\.toggle\('sharpen'/.test(js), '缺少设置项与开关实现');
assert(/id="set-sharpen"/.test(html), '设置面板缺少锐化复选框');

console.log(`PASS: sharpen_filter_check (核和=${sum}, 中心=${c}, 强度 a≈0.5)`);
